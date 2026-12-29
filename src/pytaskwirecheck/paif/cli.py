"""``pytaskwirecheck assure``: run, collect, gate, trace and serve PAIF assurance.

Exit codes follow the family convention:

* ``0``: the gate passed (no unsuppressed finding at or above ``--fail-on``)
* ``1``: the gate failed
* ``2``: no verdict: a usage or configuration error, or an expected report that
  is missing or cannot be read. This wins over ``1``, and ``--fail-on never``
  does not turn it off (accept a known gap with a baseline instead)
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sys
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pytaskwirecheck.paif.model import SEVERITIES, PaifError

EXIT_OK = 0
EXIT_GATE = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130

_INTERVAL_RE = re.compile(r"^(\d+)([smhd])$")
_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_interval(text: str) -> int:
    match = _INTERVAL_RE.match(text.strip())
    if not match or int(match.group(1)) == 0:
        raise PaifError("interval must look like 30s, 15m, 1h or 1d, got '%s'" % text)
    return int(match.group(1)) * _UNIT[match.group(2)]


def parse_window(text: Optional[str]) -> tuple:
    if not text:
        return None, None
    start, sep, end = text.partition("/")
    if not sep or not start or not end:
        raise PaifError("--window must be START/END (ISO-8601), got '%s'" % text)
    from pytaskwirecheck.paif.model import parse_time

    a, b = parse_time(start), parse_time(end)
    if a is None or b is None:
        raise PaifError("--window times must be ISO-8601")
    if a > b:
        raise PaifError("--window start is after its end")
    return start, end


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "assure",
        help="run assurance tools and merge their PAIF findings",
        description="Pipeline assurance over PAIF documents. See docs/paif.md.",
    )
    asub = p.add_subparsers(dest="assure_command", metavar="ACTION")
    asub.required = True

    def gate_opts(q: argparse.ArgumentParser) -> None:
        q.add_argument(
            "--fail-on",
            choices=list(SEVERITIES) + ["never"],
            default=None,
            help="fail when an unsuppressed finding is at least this severe "
            "(default: [assurance] fail_on for run, high for collect)",
        )
        q.add_argument("--baseline", default=None, help="PAIF baseline file")
        q.add_argument(
            "--format",
            dest="formats",
            action="append",
            choices=["json", "sarif", "html"],
            help="report format (repeatable; default from [assurance])",
        )
        q.add_argument("--out-dir", default=None, help="report directory")
        q.add_argument("--json", action="store_true", help="print the report as JSON")

    r = asub.add_parser("run", help="run the PAIF tasks, then merge and gate")
    r.add_argument(
        "tasks", nargs="*", help="tasks to run (default: every paif_report task)"
    )
    gate_opts(r)
    r.add_argument(
        "--no-run", action="store_true", help="collect existing PAIF files only"
    )
    r.add_argument("--no-cache", action="store_true")
    r.add_argument("--window", default=None, help="START/END passed to every tool")
    r.add_argument(
        "--watermark", default=None, help="event-time watermark for every tool"
    )
    r.add_argument(
        "--allowed-lateness", default=None, help="how late events may arrive (e.g. 15m)"
    )
    r.add_argument(
        "--final-only",
        action="store_true",
        help="gate only on final windows (ignore provisional findings)",
    )
    r.add_argument(
        "--enforce",
        action="append",
        default=None,
        help="require this check kind on every data resource (repeatable)",
    )
    r.add_argument(
        "--every", default=None, help="repeat every interval (30s, 15m, 1h, 1d)"
    )
    r.add_argument("--max-runs", type=int, default=0, help="stop --every after N runs")
    r.add_argument(
        "--no-history", action="store_true", help="do not archive or diff history"
    )
    r.set_defaults(func=cmd_run)

    c = asub.add_parser(
        "collect", help="merge PAIF files produced anywhere, in any order"
    )
    c.add_argument("files", nargs="*", help="PAIF files (optional with --inbox)")
    gate_opts(c)
    c.add_argument(
        "--enforce",
        action="append",
        default=None,
        help="require this check kind (e.g. datatypes, counts, freshness) on every "
        "data resource (repeatable)",
    )
    c.add_argument(
        "--inbox",
        action="append",
        default=[],
        metavar="DIR",
        help="findings inbox (the tools' PAIF_OUTPUT_DIR); the latest report per "
        "tool and scope counts (repeatable)",
    )
    c.add_argument(
        "--max-age",
        default=None,
        metavar="DURATION",
        help="flag inbox reports older than this, e.g. 26h (TASKWIRE.INBOX.STALE)",
    )
    c.add_argument(
        "--expect",
        action="append",
        default=[],
        metavar="TOOL",
        help="tool that must have reported, e.g. StatGuardian (TASKWIRE.INBOX.MISSING)",
    )
    c.set_defaults(func=cmd_collect)

    v = asub.add_parser("validate", help="validate PAIF documents")
    v.add_argument("files", nargs="+")
    v.set_defaults(func=cmd_validate)

    b = asub.add_parser(
        "baseline", help="write a baseline that suppresses a report's findings"
    )
    b.add_argument(
        "--report", default=None, help="report (default: latest report.paif.json)"
    )
    b.add_argument("--reason", default="accepted at baseline")
    b.add_argument(
        "--output", default=None, help="baseline path (default from [assurance])"
    )
    b.set_defaults(func=cmd_baseline)

    t = asub.add_parser(
        "trace", help="explain a finding: source, inputs, trace, history"
    )
    t.add_argument("query", help="fingerprint (or prefix) or resource id")
    t.add_argument("--report", default=None)
    t.add_argument("--json", action="store_true")
    t.set_defaults(func=cmd_trace)

    bu = asub.add_parser("bundle", help="zip a reproducible diagnostic bundle")
    bu.add_argument("--output", default=None)
    bu.set_defaults(func=cmd_bundle)

    s = asub.add_parser("serve", help="accept signed webhooks that trigger runs")
    s.add_argument("--host", default=None)
    s.add_argument("--port", type=int, default=None)
    s.set_defaults(func=cmd_serve)

    sc = asub.add_parser(
        "schedule", help="print a scheduler definition for assurance runs"
    )
    sc.add_argument(
        "--target", choices=["cron", "launchd", "systemd", "github"], default="cron"
    )
    sc.add_argument("--cron", default="0 * * * *", help="5-field cron expression")
    sc.add_argument(
        "--every", default=None, help="interval for launchd/systemd (e.g. 1h)"
    )
    sc.add_argument(
        "--window-lag",
        default=None,
        help="also pass a trailing --window of this length ending at run time (e.g. 1h)",
    )
    sc.set_defaults(func=cmd_schedule)


# -- helpers -----------------------------------------------------------------


def _workflow(args: argparse.Namespace) -> Any:
    from pytaskwirecheck.api import Workflow

    return Workflow.from_file(args.config, root=args.root)


def _verdict(passed: bool, incomplete: int) -> int:
    if incomplete:
        return EXIT_USAGE
    return EXIT_OK if passed else EXIT_GATE


def _fail_on(args: argparse.Namespace) -> Any:
    if args.fail_on is None:
        return "__config__"
    return None if args.fail_on == "never" else args.fail_on


def _ago(seconds: int) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return "%d%s" % (seconds // size, unit)
    return "%ds" % seconds


def _print_summary(
    report: Dict[str, Any], outputs: Dict[str, str], warnings: Sequence[str]
) -> None:
    s = report["summary"]
    gate = report.get("gate", {})
    print(
        "assure %s: %d finding(s) [%s], %d suppressed, %d new, %d resolved, %d not evaluated"
        % (
            "INCOMPLETE (%d report(s) missing or unreadable)" % gate["incomplete"]
            if gate.get("incomplete")
            else "passed"
            if gate.get("passed", True)
            else "FAILED",
            s["total"],
            ", ".join("%s=%d" % (k, v) for k, v in s["by_severity"].items() if v),
            s["suppressed"],
            s.get("new", 0),
            s.get("resolved", 0),
            s.get("not_evaluated", 0),
        )
    )
    trace = report.get("trace") or {}
    if trace.get("trace_id"):
        print("  trace %s" % trace["trace_id"])
    for e in report.get("inbox", []):
        print(
            "  inbox %-18s %-24s %s ago%s, %d finding(s)%s"
            % (
                e["tool"],
                "%s %s" % (e.get("command") or "", e["scope_key"]),
                _ago(e["age_seconds"]),
                " STALE" if e["stale"] else "",
                e["findings"],
                ", %d older superseded" % e["superseded"] if e["superseded"] else "",
            )
        )
    for c in report.get("correlations", [])[:10]:
        print(
            "  correlated %s <- %s (%s)"
            % (c["resource"], ", ".join(c["tools"]), c["highest_severity"])
        )
    for e in report.get("erasure_scope", [])[:10]:
        if e["reaches"]:
            print(
                "  personal data %s reaches %s"
                % (e["resource"], ", ".join(e["reaches"]))
            )
    if report.get("summary", {}).get("ranked_by") == "severity_then_blast_radius":
        print("  fix first (severity, then blast radius from PyBlastRadius):")
        for p in report.get("priorities", [])[:15]:
            print(
                "  %2d. %-8s %-16s %-34s %s"
                % (
                    p["rank"],
                    p["severity"],
                    p["tool"],
                    p["rule_id"],
                    p.get("why") or p["resource"],
                )
            )
    else:
        for f in [f for f in report["findings"] if not f.get("suppressed")][:15]:
            print(
                "  %-8s %-18s %-36s %s"
                % (f["severity"], f["tool"]["name"], f["rule_id"], f["resource"]["id"])
            )
    for kind, path in sorted(outputs.items()):
        print("  wrote %s: %s" % (kind, path))
    for w in warnings:
        print("  warning: %s" % w, file=sys.stderr)


# -- commands ----------------------------------------------------------------


def cmd_run(args: argparse.Namespace) -> int:
    from pytaskwirecheck.paif.assure import run_assurance

    workflow = _workflow(args)
    start, end = parse_window(args.window)
    interval = parse_interval(args.every) if args.every else None
    count = 0
    code = EXIT_OK
    while True:
        result = run_assurance(
            workflow,
            tasks=args.tasks or None,
            execute=not args.no_run,
            fail_on=_fail_on(args),
            baseline=args.baseline if args.baseline is not None else "__config__",
            formats=args.formats,
            output_dir=args.out_dir,
            use_cache=not args.no_cache,
            record_history=not args.no_history,
            window_start=start,
            window_end=end,
            watermark=args.watermark,
            allowed_lateness_seconds=(
                parse_interval(args.allowed_lateness) if args.allowed_lateness else None
            ),
            final_only=args.final_only,
            enforce=args.enforce,
        )
        count += 1
        if args.json:
            print(json.dumps(result.report, indent=2, sort_keys=True))
        else:
            _print_summary(result.report, result.outputs, result.warnings)
        code = _verdict(result.passed, result.incomplete)
        if interval is None or (args.max_runs and count >= args.max_runs):
            return code
        sys.stdout.flush()
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            return EXIT_INTERRUPTED


def _load_all(paths: Sequence[str]) -> Tuple[list, List[Tuple[str, str]]]:
    """Load every PAIF file; one bad file must not hide the others' findings."""
    from pytaskwirecheck.paif.report import load_document

    docs, bad = [], []
    for path in paths:
        try:
            docs.append(load_document(path))
        except (PaifError, OSError, ValueError) as exc:
            bad.append((path, str(exc)))
            reason = str(exc)
            if reason.startswith(str(path)):
                reason = reason[len(str(path)) :].lstrip(": ")
            print(
                "warning: skipped %s (%s). The other files were still merged; "
                "check this one with `pytaskwirecheck assure validate %s`."
                % (path, reason, path),
                file=sys.stderr,
            )
    return docs, bad


def _unreadable_document(
    bad: Sequence[Tuple[str, str]], trace: Any, extra: Sequence[Any] = ()
) -> Any:
    """A PyTaskWireCheck document with one TASKWIRE.PAIF.INVALID per bad file."""
    from pytaskwirecheck import __version__
    from pytaskwirecheck.paif.model import (
        Document,
        Finding,
        Resource,
        Trace,
        fingerprint,
    )

    own = Trace(trace.trace_id, trace.span_id)
    findings = []
    for path, error in bad:
        rid = "file:%s" % path
        findings.append(
            Finding(
                tool="PyTaskWireCheck",
                tool_version=__version__,
                rule_id="TASKWIRE.PAIF.INVALID",
                severity="high",
                category="execution",
                resource=Resource(id=rid, type="file", name=Path(path).name),
                message="%s could not be merged: %s" % (path, error),
                fingerprint=fingerprint(
                    "PyTaskWireCheck", "TASKWIRE.PAIF.INVALID", rid, ""
                ),
                evidence={"path": path, "error": error},
                recommendation=(
                    "Re-run the tool that wrote it, or check it with "
                    "`pytaskwirecheck assure validate`. Its findings are missing "
                    "from this report until then."
                ),
                correlation_id=trace.trace_id,
                trace=own,
            )
        )
    findings.extend(extra)
    return Document(
        tool="PyTaskWireCheck",
        tool_version=__version__,
        generated_at=_dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        findings=tuple(findings),
        correlation_id=trace.trace_id,
        trace=own,
        source="pytaskwirecheck",
    )


def cmd_collect(args: argparse.Namespace) -> int:
    from pytaskwirecheck.paif.assure import count_gaps, write_format
    from pytaskwirecheck.paif.redact import redact_report
    from pytaskwirecheck.paif.report import (
        build_report,
        gate,
        load_baseline,
    )

    if not args.files and not args.inbox:
        print(
            "error: nothing to collect. Pass PAIF files, or --inbox DIR (the "
            "directory the tools write to via PAIF_OUTPUT_DIR).",
            file=sys.stderr,
        )
        return EXIT_USAGE
    docs, unreadable = _load_all(args.files)
    suppressions = load_baseline(args.baseline) if args.baseline else {}
    correlation = None
    ids = sorted({d.correlation_id for d in docs if d.correlation_id})
    if len(ids) == 1:
        correlation = ids[0]
    # The merged report joins the tools' trace when they shared one (they ran
    # under one TRACEPARENT); otherwise it continues TRACEPARENT or starts one.
    from pytaskwirecheck.paif.otel import TraceContext, new_span_id, start_trace

    trace_ids = sorted({d.trace.trace_id for d in docs if d.trace})
    if len(trace_ids) == 1:
        trace = TraceContext(trace_ids[0], new_span_id())
    else:
        trace, _ = start_trace()
    inbox_entries: List[Dict[str, Any]] = []
    extra_findings: list = []
    if args.inbox:
        from pytaskwirecheck.paif.inbox import read_inbox
        from pytaskwirecheck.paif.model import Trace

        max_age = parse_interval(args.max_age) if args.max_age else None
        inbox = read_inbox(
            args.inbox,
            max_age_seconds=int(max_age) if max_age is not None else None,
            expect=args.expect,
            trace=Trace(trace.trace_id, trace.span_id),
        )
        explicit = {str(Path(f).resolve()) for f in args.files}
        for path, doc in zip(inbox.paths, inbox.documents):
            if str(Path(path).resolve()) not in explicit:
                docs.append(doc)
        for path, error in inbox.unreadable:
            unreadable.append((path, error))
            print(
                "warning: skipped %s (%s). The rest of the inbox was still merged."
                % (path, error),
                file=sys.stderr,
            )
        inbox_entries = inbox.entries
        extra_findings = inbox.findings
    if not docs and not unreadable and not extra_findings:
        print(
            "error: no PAIF reports (*.paif.json) in %s, so there is nothing to "
            "gate on. Run the tools with PAIF_OUTPUT_DIR set to that directory."
            % ", ".join(args.inbox),
            file=sys.stderr,
        )
        return EXIT_USAGE
    if unreadable or extra_findings:
        docs.append(_unreadable_document(unreadable, trace, extra_findings))
    report = build_report(
        docs,
        correlation_id=correlation,
        baseline=suppressions,
        trace={"trace_id": trace.trace_id, "span_id": trace.span_id},
        enforce=tuple(args.enforce or ()),
    )
    if args.inbox:
        report["inbox"] = inbox_entries
    report["redactions"] = redact_report(report)
    # Same default as `assure run` without a config: fail on high or worse.
    fail_on_arg = args.fail_on or "high"
    fail_on = None if fail_on_arg == "never" else fail_on_arg
    passed, failing = gate(report, fail_on)
    incomplete = count_gaps(report)
    passed = passed and not incomplete
    report["gate"] = {
        "fail_on": fail_on or "never",
        "passed": passed,
        "failing": failing,
    }
    if incomplete:
        report["gate"]["incomplete"] = incomplete
    outputs: Dict[str, str] = {}
    if args.formats or args.out_dir:
        out = Path(args.out_dir or ".")
        out.mkdir(parents=True, exist_ok=True)
        for fmt in args.formats or ["json"]:
            outputs[fmt] = str(write_format(report, fmt, out))
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        _print_summary(report, outputs, [])
    return _verdict(passed, incomplete)


def cmd_validate(args: argparse.Namespace) -> int:
    from pytaskwirecheck.paif.report import load_document

    bad = 0
    for path in args.files:
        try:
            doc = load_document(path)
        except PaifError as exc:
            bad += 1
            print("invalid %s: %s" % (path, exc))
            continue
        print(
            "valid   %s: %s %s, %d finding(s)%s"
            % (
                path,
                doc.tool,
                doc.tool_version,
                len(doc.findings),
                ", trace %s" % doc.trace.trace_id if doc.trace else "",
            )
        )
    return EXIT_USAGE if bad else EXIT_OK


def _report_path(args: argparse.Namespace, explicit: Optional[str]) -> Path:
    if explicit:
        return Path(explicit)
    workflow = _workflow(args)
    cfg = workflow.config
    return cfg.project.root / cfg.assurance.output_dir / "report.paif.json"


def _read_report(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PaifError(
            "cannot read report %s: %s" % (path, exc.strerror or exc)
        ) from exc
    except ValueError as exc:
        raise PaifError("report %s is not JSON: %s" % (path, exc)) from exc
    if not isinstance(data, dict) or data.get("kind") != "report":
        raise PaifError("%s is not a PAIF report" % path)
    return data


def cmd_baseline(args: argparse.Namespace) -> int:
    from pytaskwirecheck.paif.model import parse_finding
    from pytaskwirecheck.paif.report import (  # noqa: F401
        baseline_from_findings,
        load_document,
    )

    path = _report_path(args, args.report)
    report = _read_report(path)
    findings = [parse_finding(f, "finding") for f in report["findings"]]
    data = baseline_from_findings(findings, args.reason)
    if args.output:
        out = Path(args.output)
    else:
        cfg = _workflow(args).config
        out = cfg.project.root / (cfg.assurance.baseline or "paif-baseline.json")
    out.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print("wrote %s (%d suppression(s))" % (out, len(data["suppressions"])))
    return EXIT_OK


def cmd_trace(args: argparse.Namespace) -> int:
    from pytaskwirecheck.paif.assure import trace_finding

    path = _report_path(args, args.report)
    report = _read_report(path)
    result = trace_finding(report, args.query, path.parent / "history")
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return EXIT_OK if result["matches"] else EXIT_USAGE
    if not result["matches"]:
        print("no finding matches %s" % args.query)
        return EXIT_USAGE
    trace = result.get("trace") or {}
    for m in result["matches"]:
        f = m["finding"]
        print("%s  %s  %s" % (f["fingerprint"], f["severity"], f["rule_id"]))
        print("  tool      %s %s" % (f["tool"]["name"], f["tool"]["version"]))
        print("  resource  %s" % f["resource"]["id"])
        print("  message   %s" % f["message"])
        if f.get("scope"):
            print("  scope     %s" % json.dumps(f["scope"], sort_keys=True))
        if f.get("privacy"):
            print("  privacy   %s" % json.dumps(f["privacy"], sort_keys=True))
        ft = f.get("trace") or {}
        print(
            "  trace     %s span %s (assurance trace %s)"
            % (
                ft.get("trace_id", "-"),
                ft.get("span_id", "-"),
                trace.get("trace_id", "-"),
            )
        )
        src = m.get("source") or {}
        prov = src.get("provenance") or {}
        if prov:
            print("  command   %s" % " ".join(prov.get("command", [])))
            for item in prov.get("inputs", []):
                print("  input     %s %s" % (item.get("sha256", "")[:16], item["path"]))
        for rel in f.get("related_resources", []):
            print("  lineage   %s %s" % (rel.get("relation"), rel["id"]))
        for fp in m["correlated_with"]:
            print("  linked    %s" % fp)
        if f.get("first_seen"):
            print("  first     %s (%s)" % (f["first_seen"], f.get("status", "")))
        for point in m["timeline"]:
            print(
                "  history   %s %s"
                % (
                    point["generated_at"],
                    point["severity"] if point["present"] else "absent",
                )
            )
    return EXIT_OK


def cmd_bundle(args: argparse.Namespace) -> int:
    workflow = _workflow(args)
    cfg = workflow.config
    root = cfg.project.root
    out_dir = root / cfg.assurance.output_dir
    report_path = out_dir / "report.paif.json"
    report = _read_report(report_path)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    target = Path(args.output) if args.output else out_dir / ("bundle-%s.zip" % stamp)
    members: List[tuple] = [
        (report_path, "report.paif.json"),
        (Path(cfg.project.config_path), "pytaskwirecheck.toml"),
    ]
    for fmt_name in ("report.sarif", "report.html"):
        if (out_dir / fmt_name).is_file():
            members.append((out_dir / fmt_name, fmt_name))
    for src in report.get("sources", []):
        p = src.get("path")
        if p and p != "pytaskwirecheck" and Path(p).is_file():
            members.append((Path(p), "documents/%s" % Path(p).name))
    if cfg.assurance.baseline and (root / cfg.assurance.baseline).is_file():
        members.append((root / cfg.assurance.baseline, "baseline.json"))
    manifest = {
        "kind": "paif.bundle",
        "paif_version": report["paif_version"],
        "created_at": stamp,
        "trace": report.get("trace"),
        "run": report.get("run"),
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "sources": report.get("sources"),
        "files": [name for _p, name in members],
    }
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, name in members:
            zf.write(path, name)
        zf.writestr(
            "MANIFEST.json", json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        )
    print("wrote %s (%d file(s))" % (target, len(members) + 1))
    return EXIT_OK


def cmd_serve(args: argparse.Namespace) -> int:
    from pytaskwirecheck.paif.assure import run_assurance
    from pytaskwirecheck.paif.webhooks import TriggerQueue, make_server

    workflow = _workflow(args)
    cfg = workflow.config.assurance.serve
    secret = os.environ.get(cfg.secret_env, "")
    if not secret:
        print(
            "pytaskwirecheck: error: set %s to the shared webhook secret"
            % cfg.secret_env,
            file=sys.stderr,
        )
        return EXIT_USAGE

    def trigger(request: Dict[str, Any], traceparent: Optional[str]) -> Dict[str, Any]:
        result = run_assurance(
            workflow, tasks=request.get("tasks"), traceparent=traceparent
        )
        return {
            "passed": result.passed,
            "incomplete": result.incomplete,
            "failing": result.failing,
            "trace_id": result.trace_id,
            "summary": result.report["summary"],
        }

    host = args.host or cfg.host
    port = args.port or cfg.port
    server = make_server(
        host, port, secret=secret, trigger_queue=TriggerQueue(trigger), path=cfg.path
    )
    print(
        "listening on http://%s:%d%s (Ctrl-C to stop)"
        % (host, server.server_address[1], cfg.path)
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return EXIT_OK


def cmd_schedule(args: argparse.Namespace) -> int:
    workflow = _workflow(args)
    root = workflow.config.project.root
    config_path = workflow.config.project.config_path
    window = ""
    if args.window_lag:
        seconds = parse_interval(args.window_lag)
        # Computed by the shell at run time so each run gets a fresh window.
        window = (
            " --window \"$(python3 -c 'import datetime as d;n=d.datetime.now(d.timezone.utc)"
            '.replace(microsecond=0);print((n-d.timedelta(seconds=%d)).isoformat()+"/"+n.isoformat())\')"'
            % seconds
        )
    command = "pytaskwirecheck --config %s assure run%s" % (config_path, window)
    if args.target == "cron":
        fields = args.cron.split()
        if len(fields) != 5:
            raise PaifError("--cron needs 5 fields")
        print(
            "%s cd %s && %s >> %s/.pytaskwirecheck/assure-cron.log 2>&1"
            % (args.cron, root, command, root)
        )
    elif args.target == "github":
        print(
            "name: pipeline-assurance\n"
            "on:\n"
            "  schedule:\n"
            "    - cron: '%s'\n"
            "  workflow_dispatch: {}\n"
            "  repository_dispatch:\n"
            "    types: [paif-assure]\n"
            "permissions:\n"
            "  contents: read\n"
            "  security-events: write\n"
            "jobs:\n"
            "  assure:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "      - uses: actions/setup-python@v5\n"
            "        with: {python-version: '3.12'}\n"
            "      - run: pip install PyTaskWireCheck pyairflowtester pydbtguard statguardian\n"
            "      - run: pytaskwirecheck assure run%s\n"
            "      - if: always()\n"
            "        uses: github/codeql-action/upload-sarif@v3\n"
            "        with: {sarif_file: .pytaskwirecheck/assurance/report.sarif}\n"
            "      - if: always()\n"
            "        uses: actions/upload-artifact@v4\n"
            "        with: {name: assurance-report, path: .pytaskwirecheck/assurance/}\n"
            % (args.cron, window)
        )
    else:
        seconds = parse_interval(args.every or "1h")
        if args.target == "launchd":
            print(
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                '<plist version="1.0"><dict>\n'
                "  <key>Label</key><string>com.pytaskwirecheck.assure</string>\n"
                "  <key>ProgramArguments</key><array><string>/bin/sh</string><string>-c</string>"
                "<string>%s</string></array>\n"
                "  <key>WorkingDirectory</key><string>%s</string>\n"
                "  <key>StartInterval</key><integer>%d</integer>\n"
                "  <key>StandardOutPath</key><string>%s/.pytaskwirecheck/assure-launchd.log</string>\n"
                "  <key>StandardErrorPath</key><string>%s/.pytaskwirecheck/assure-launchd.log</string>\n"
                "</dict></plist>"
                % (
                    _xml(command),
                    _xml(str(root)),
                    seconds,
                    _xml(str(root)),
                    _xml(str(root)),
                )
            )
        else:
            print(
                "# pytaskwirecheck-assure.service\n"
                "[Unit]\nDescription=Pipeline assurance run\n\n"
                "[Service]\nType=oneshot\nWorkingDirectory=%s\nExecStart=/bin/sh -c '%s'\n\n"
                "# pytaskwirecheck-assure.timer\n"
                "[Unit]\nDescription=Run pipeline assurance every %ds\n\n"
                "[Timer]\nOnBootSec=%ds\nOnUnitActiveSec=%ds\nPersistent=true\n\n"
                "[Install]\nWantedBy=timers.target"
                % (root, command.replace("'", "'\\''"), seconds, seconds, seconds)
            )
    return EXIT_OK


def _xml(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
