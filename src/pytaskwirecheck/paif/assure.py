"""Run an assurance workflow and turn its PAIF documents into one report.

``run_assurance`` is what ``pytaskwirecheck assure`` calls. It:

1. starts (or continues) a W3C trace and exposes it to every task as
   ``TRACEPARENT`` and ``PAIF_CORRELATION_ID``;
2. runs the tasks that declare ``paif_report`` (and their dependencies), in
   whatever order the graph allows: tool tasks need no fixed sequence;
3. reads every PAIF document, validates it, and reports a task that failed or
   wrote no valid document as a PyTaskWireCheck finding instead of dropping it;
4. merges, applies the baseline and history, gates on ``fail_on``;
5. writes JSON/SARIF/HTML, archives the report, exports OTel spans and sends
   the outbound webhook, all best-effort.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from pytaskwirecheck import __version__, _family
from pytaskwirecheck.config.schema import WorkflowConfig
from pytaskwirecheck.engine.scheduler import RunResult
from pytaskwirecheck.paif.model import (
    PAIF_VERSION,
    Document,
    Finding,
    InputRef,
    PaifError,
    Provenance,
    Resource,
    Trace,
    fingerprint,
)
from pytaskwirecheck.paif.otel import (
    MAX_FINDING_EVENTS,
    OtlpExporter,
    Span,
    TraceContext,
    finding_event,
    new_span_id,
    start_trace,
)
from pytaskwirecheck.paif.report import (
    History,
    build_report,
    gate,
    load_baseline,
    load_document,
)

TOOL = "PyTaskWireCheck"

# Findings that say evidence is missing. While one is open the gate has no
# verdict, whatever --fail-on is, unless the baseline accepts it.
GAP_RULES = frozenset(
    {
        "TASKWIRE.PAIF.INVALID",
        "TASKWIRE.PAIF.MISSING",
        "TASKWIRE.INBOX.MISSING",
        "TASKWIRE.TASK.NOT_SUCCEEDED",
    }
)


def count_gaps(report: Mapping[str, Any]) -> int:
    """Unsuppressed findings that say a tool's evidence is missing."""
    return sum(
        1
        for f in report["findings"]
        if f["tool"]["name"] == TOOL
        and f["rule_id"] in GAP_RULES
        and not f.get("suppressed")
        # Exit code 1 is a gate tool's verdict: it ran to the end and found
        # something. If it wrote no report, PAIF.MISSING says so.
        and not (
            f["rule_id"] == "TASKWIRE.TASK.NOT_SUCCEEDED"
            and (f.get("evidence") or {}).get("status") == "failed"
            and (f.get("evidence") or {}).get("exit_code") == 1
        )
    )


@dataclass
class AssuranceResult:
    report: Dict[str, Any]
    passed: bool
    failing: int
    fail_on: Optional[str]
    outputs: Dict[str, str] = field(default_factory=dict)
    run: Optional[RunResult] = None
    warnings: List[str] = field(default_factory=list)
    # Reports that are missing or unreadable; ``passed`` is False when any are.
    incomplete: int = 0

    @property
    def trace_id(self) -> str:
        return str(self.report.get("trace", {}).get("trace_id", ""))


@contextmanager
def _env(values: Mapping[str, str]) -> Iterator[None]:
    saved = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, old in saved.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


def paif_tasks(config: WorkflowConfig) -> List[str]:
    return sorted(t for t, task in config.tasks.items() if task.paif_reports)


def _own_finding(
    rule_id: str,
    severity: str,
    task_id: str,
    message: str,
    *,
    evidence: Mapping[str, Any],
    recommendation: str,
    trace: Trace,
    discriminator: str = "",
) -> Finding:
    rid = "pytaskwirecheck.task:%s" % task_id
    return Finding(
        tool=TOOL,
        tool_version=__version__,
        rule_id=rule_id,
        severity=severity,
        category="execution",
        resource=Resource(id=rid, type="pytaskwirecheck.task", name=task_id),
        message=message,
        fingerprint=fingerprint(TOOL, rule_id, rid, discriminator),
        evidence=dict(evidence),
        recommendation=recommendation,
        correlation_id=trace.trace_id,
        trace=trace,
    )


def _sha256(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def collect(
    config: WorkflowConfig,
    task_ids: Sequence[str],
    run: Optional[RunResult],
    trace: Trace,
    *,
    extra: Sequence[Path] = (),
) -> List[Document]:
    """Load each task's PAIF files, turning gaps into PyTaskWireCheck findings."""
    root = config.project.root
    docs: List[Document] = []
    own: List[Finding] = []
    for task_id in sorted(task_ids):
        task = config.tasks[task_id]
        record = run.records.get(task_id) if run is not None else None
        if record is not None and record.status.value not in ("succeeded", "cached"):
            own.append(
                _own_finding(
                    "TASKWIRE.TASK.NOT_SUCCEEDED",
                    "high",
                    task_id,
                    "Assurance task '%s' ended %s; its findings may be incomplete"
                    % (task_id, record.status.value),
                    evidence={
                        "status": record.status.value,
                        "exit_code": record.exit_code,
                        "attempts": record.attempt,
                        "message": record.message,
                    },
                    recommendation="Run `pytaskwirecheck explain %s`." % task_id,
                    trace=trace,
                )
            )
        for rel in task.paif_reports:
            path = root / rel
            if not path.is_file():
                own.append(
                    _own_finding(
                        "TASKWIRE.PAIF.MISSING",
                        "high",
                        task_id,
                        "Task '%s' did not write its PAIF document %s" % (task_id, rel),
                        evidence={"path": rel},
                        recommendation="Make the task write PAIF to this path.",
                        trace=trace,
                        discriminator=rel,
                    )
                )
                continue
            try:
                docs.append(load_document(path))
            except PaifError as exc:
                own.append(
                    _own_finding(
                        "TASKWIRE.PAIF.INVALID",
                        "high",
                        task_id,
                        "Task '%s' wrote an invalid PAIF document" % task_id,
                        evidence={"path": rel, "error": str(exc)},
                        recommendation="Run `pytaskwirecheck assure validate`.",
                        trace=trace,
                        discriminator=rel,
                    )
                )
    for path in extra:
        docs.append(
            load_document(path)
        )  # explicit inputs: errors are the caller's to see

    config_path = Path(config.project.config_path)
    docs.append(
        Document(
            tool=TOOL,
            tool_version=__version__,
            generated_at=_now(),
            findings=tuple(own),
            correlation_id=trace.trace_id,
            trace=trace,
            provenance=Provenance(
                command=("pytaskwirecheck", "assure"),
                inputs=(InputRef(config_path.name, _sha256(config_path)),),
                config_sha256=_sha256(config_path),
                run_id=run.run_id if run is not None else None,
                family=_family.provenance_block(TOOL),
            ),
            source="pytaskwirecheck",
        )
    )
    return docs


def _merge_inbox(
    docs: List[Document], inbox: Any, trace: Trace, warnings: List[str]
) -> Tuple[List[Document], List[Dict[str, Any]]]:
    """Add the inbox's latest reports for tools this run did not produce.

    A tool that ran now replaces its own inbox report for the same scope;
    every other tool's latest report is merged as it is (stale ones flagged).
    """
    from pytaskwirecheck.paif.inbox import read_inbox, report_identity

    result = read_inbox(
        inbox.dirs,
        max_age_seconds=inbox.max_age_seconds,
        expect=inbox.expect,
        trace=trace,
    )
    fresh = {report_identity(d) for d in docs}
    fresh_tools = {d.tool for d in docs}
    merged = list(docs)
    entries = []
    for path, doc, entry in zip(result.paths, result.documents, result.entries):
        key = report_identity(doc)
        entry = dict(entry, used=key not in fresh)
        entries.append(entry)
        if key not in fresh:
            merged.append(doc)
    own = [
        f
        for f in result.findings
        # a tool that just ran is neither stale nor missing
        if f.resource.name not in fresh_tools
    ]
    for path, error in result.unreadable:
        warnings.append("inbox: skipped %s (%s)" % (path, error))
        own.append(
            _own_finding(
                "TASKWIRE.PAIF.INVALID",
                "high",
                "inbox",
                "Inbox file %s could not be merged: %s" % (path, error),
                evidence={"path": path, "error": error},
                recommendation="Re-run the tool that wrote it; its findings are "
                "missing from this report until then.",
                trace=trace,
                discriminator=path,
            )
        )
    if own:
        merged.append(
            Document(
                tool=TOOL,
                tool_version=__version__,
                generated_at=_now(),
                findings=tuple(own),
                correlation_id=trace.trace_id,
                trace=trace,
                source="pytaskwirecheck",
            )
        )
    return merged, entries


def run_assurance(
    workflow: Any,
    *,
    tasks: Optional[Sequence[str]] = None,
    execute: bool = True,
    extra_documents: Sequence[Path] = (),
    fail_on: Optional[str] = "__config__",
    baseline: Optional[str] = "__config__",
    formats: Optional[Sequence[str]] = None,
    output_dir: Optional[str] = None,
    use_cache: bool = True,
    environ: Optional[Mapping[str, str]] = None,
    traceparent: Optional[str] = None,
    record_history: bool = True,
    send_webhook: bool = True,
    export_traces: bool = True,
    window_start: Optional[str] = None,
    window_end: Optional[str] = None,
    watermark: Optional[str] = None,
    allowed_lateness_seconds: Optional[int] = None,
    final_only: bool = False,
    enforce: Optional[Sequence[str]] = None,
) -> AssuranceResult:
    """Run (or just collect) an assurance pass. ``workflow`` is a ``Workflow``."""
    config: WorkflowConfig = workflow.config
    settings = config.assurance
    root = config.project.root
    env = dict(os.environ if environ is None else environ)
    if traceparent:
        env["TRACEPARENT"] = traceparent
    root_ctx, parent_span = start_trace(env)
    trace = Trace(root_ctx.trace_id, root_ctx.span_id, parent_span)
    warnings: List[str] = []

    from pytaskwirecheck.paif.model import parse_time

    ws, we = parse_time(window_start), parse_time(window_end)
    if (window_start and ws is None) or (window_end and we is None):
        raise PaifError("window times must be ISO-8601")
    if ws is not None and we is not None and ws > we:
        raise PaifError(
            "window start %s is after window end %s" % (window_start, window_end)
        )
    selected = list(tasks) if tasks else paif_tasks(config)
    if not selected and not extra_documents:
        raise PaifError(
            'no task declares paif_report; add `paif_report = "..."` to the tool tasks '
            "or pass PAIF files to collect"
        )

    wall_start = time.time()
    mono_start = time.monotonic()
    run: Optional[RunResult] = None
    unknown = [t for t in selected if t not in config.tasks]
    if unknown:
        raise PaifError("unknown task: %s" % ", ".join(unknown))
    if execute and selected:
        for task_id in selected:
            for rel in config.tasks[task_id].paif_reports:
                stale = root / rel
                if stale.is_file():
                    stale.unlink()  # a stale document must never pass for a fresh one
        shared = {
            "TRACEPARENT": root_ctx.traceparent,
            "PAIF_CORRELATION_ID": trace.trace_id,
        }
        # One window for every tool, so incremental and streaming checks all
        # judge the same slice whatever order they run in.
        for name, value in (
            ("PAIF_WINDOW_START", window_start),
            ("PAIF_WINDOW_END", window_end),
            ("PAIF_WATERMARK", watermark),
            (
                "PAIF_ALLOWED_LATENESS",
                str(allowed_lateness_seconds)
                if allowed_lateness_seconds is not None
                else None,
            ),
        ):
            if value:
                shared[name] = value
        with _env(shared):
            run = workflow.run(selected, use_cache=use_cache, notify=False)
    wall_end = time.time()

    docs = collect(
        config, selected, run, trace, extra=[Path(p) for p in extra_documents]
    )
    inbox_entries: List[Dict[str, Any]] = []
    if settings.inbox.dirs:
        docs, inbox_entries = _merge_inbox(docs, settings.inbox, trace, warnings)

    gate_on = settings.fail_on if fail_on == "__config__" else fail_on
    base_rel = settings.baseline if baseline == "__config__" else baseline
    suppressions: Dict[str, str] = {}
    if base_rel:
        base_path = Path(base_rel) if Path(base_rel).is_absolute() else root / base_rel
        if base_path.is_file():
            suppressions = load_baseline(base_path)
        else:
            warnings.append(
                "baseline %s does not exist yet; nothing suppressed" % base_rel
            )

    out_dir = root / (output_dir or settings.output_dir)
    history = History(out_dir / "history") if record_history else None
    report = build_report(
        docs,
        correlation_id=trace.trace_id,
        baseline=suppressions,
        history=history,
        trace=trace.to_dict(),
        enforce=tuple(enforce) if enforce is not None else settings.enforce,
        count_rules=settings.count_rules,
        freshness=settings.freshness,
        run=(
            {
                "run_id": run.run_id,
                "succeeded": run.succeeded,
                "tasks": sorted(run.records),
            }
            if run is not None
            else None
        ),
    )
    from pytaskwirecheck.paif.redact import redact_report

    redactions = redact_report(report)
    if inbox_entries:
        report["inbox"] = inbox_entries
    report["redactions"] = redactions
    if redactions:
        warnings.append(
            "redacted personal data from findings (%s); fix the emitting tool"
            % ", ".join("%s=%d" % kv for kv in sorted(redactions.items()))
        )
    passed, failing = gate(report, gate_on, final_only=final_only)
    incomplete = count_gaps(report)
    passed = passed and not incomplete
    report["gate"] = {
        "fail_on": gate_on or "never",
        "final_only": final_only,
        "passed": passed,
        "failing": failing,
    }
    if incomplete:
        report["gate"]["incomplete"] = incomplete

    result = AssuranceResult(
        report,
        passed,
        failing,
        gate_on,
        run=run,
        warnings=warnings,
        incomplete=incomplete,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    for fmt in formats if formats is not None else settings.formats:
        result.outputs[fmt] = str(write_format(report, fmt, out_dir))
    if history is not None:
        result.outputs["archive"] = str(history.record(report))

    if export_traces:
        exporter = OtlpExporter.from_env(env, service_version=__version__)
        if exporter is not None:
            spans = build_spans(
                report, root_ctx, parent_span, run, wall_start, wall_end, mono_start
            )
            if not exporter.export(spans):
                warnings.extend(exporter.errors)

    if send_webhook and settings.webhook.url:
        from pytaskwirecheck.paif.webhooks import ReportWebhook, report_summary

        secret = (
            env.get(settings.webhook.secret_env)
            if settings.webhook.secret_env
            else None
        )
        if settings.webhook.secret_env and not secret:
            warnings.append(
                "webhook secret variable %s is not set; sending unsigned"
                % settings.webhook.secret_env
            )
        hook = ReportWebhook(
            settings.webhook.url,
            secret=secret,
            on=settings.webhook.on,
            timeout_seconds=settings.webhook.timeout_seconds,
            max_attempts=settings.webhook.max_attempts,
        )
        new = report["summary"]["new"]
        if hook.wants(passed=passed, new_findings=new):
            payload = report_summary(
                report,
                passed=passed,
                new_fingerprints=[
                    f["fingerprint"]
                    for f in report["findings"]
                    if f.get("status") == "new"
                ],
            )
            if not hook.send(payload, traceparent=root_ctx.traceparent):
                warnings.extend(hook.errors)
    return result


def write_format(report: Mapping[str, Any], fmt: str, out_dir: Path) -> Path:
    if fmt == "json":
        path, text = (
            out_dir / "report.paif.json",
            json.dumps(report, indent=2, sort_keys=True) + "\n",
        )
    elif fmt == "sarif":
        from pytaskwirecheck.paif.sarif import to_sarif

        path, text = (
            out_dir / "report.sarif",
            json.dumps(to_sarif(report), indent=2) + "\n",
        )
    elif fmt == "html":
        from pytaskwirecheck.paif.html import to_html

        path, text = out_dir / "report.html", to_html(report)
    else:
        raise PaifError("unknown format '%s'" % fmt)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    return path


def build_spans(
    report: Mapping[str, Any],
    root_ctx: TraceContext,
    parent_span: Optional[str],
    run: Optional[RunResult],
    wall_start: float,
    wall_end: float,
    mono_start: float,
) -> List[Span]:
    """The run as one root span, one child span per task, findings as events."""
    to_ns = lambda wall: int(wall * 1e9)  # noqa: E731
    offset = wall_start - mono_start
    summary = report["summary"]
    root = Span(
        name="pytaskwirecheck.assure",
        context=root_ctx,
        parent_span_id=parent_span,
        start_ns=to_ns(wall_start),
        end_ns=to_ns(time.time()),
        attributes={
            "paif.version": PAIF_VERSION,
            "paif.findings.total": summary["total"],
            "paif.findings.suppressed": summary["suppressed"],
            "paif.findings.new": summary["new"],
            "paif.findings.resolved": summary["resolved"],
            **(
                {"paif.freshness.score": float(summary["freshness_score"])}
                if summary.get("freshness_score") is not None
                else {}
            ),
            "paif.gate.fail_on": report["gate"]["fail_on"],
            "paif.gate.passed": report["gate"]["passed"],
            "paif.tools": sorted({s["tool"] for s in report["sources"]}),
            **{"paif.findings.%s" % k: v for k, v in summary["by_severity"].items()},
        },
        events=[],
        error=not report["gate"]["passed"],
    )
    for f in report["findings"][:MAX_FINDING_EVENTS]:
        root.events.append(finding_event(f, root.end_ns))
    spans = [root]
    if run is not None:
        for task_id, record in sorted(run.records.items()):
            start = record.started_at + offset if record.started_at else wall_start
            end = record.finished_at + offset if record.finished_at else wall_end
            spans.append(
                Span(
                    name="pytaskwirecheck.task %s" % task_id,
                    context=TraceContext(root_ctx.trace_id, new_span_id()),
                    parent_span_id=root_ctx.span_id,
                    start_ns=to_ns(start),
                    end_ns=to_ns(end),
                    attributes={
                        "pytaskwirecheck.task.id": task_id,
                        "pytaskwirecheck.task.status": record.status.value,
                        "pytaskwirecheck.task.attempts": record.attempt,
                        "pytaskwirecheck.task.cache_hit": record.cache_hit,
                        "pytaskwirecheck.run.id": run.run_id,
                        **(
                            {"process.exit.code": record.exit_code}
                            if record.exit_code is not None
                            else {}
                        ),
                    },
                    events=[],
                    error=record.status.value not in ("succeeded", "cached"),
                )
            )
    return spans


def trace_finding(
    report: Mapping[str, Any], query: str, history_dir: Optional[Path] = None
) -> Dict[str, Any]:
    """Everything known about findings matching a fingerprint or resource."""
    matches = [
        f
        for f in report["findings"]
        if f["fingerprint"] == query
        or f["fingerprint"].startswith(
            query if query.startswith("sha256:") else "sha256:" + query
        )
        or f["resource"]["id"] == query
        or any(r["id"] == query for r in f.get("related_resources", []))
    ]
    sources = {s.get("path"): s for s in report["sources"]}
    out: List[Dict[str, Any]] = []
    for f in matches:
        keys = {f["resource"]["id"], *(r["id"] for r in f.get("related_resources", []))}
        timeline = []
        if history_dir is not None and history_dir.is_dir():
            for path in sorted(history_dir.glob("report-*.json")):
                try:
                    old = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                hit = next(
                    (
                        g
                        for g in old.get("findings", [])
                        if g["fingerprint"] == f["fingerprint"]
                    ),
                    None,
                )
                timeline.append(
                    {
                        "report": path.name,
                        "generated_at": old.get("generated_at"),
                        "trace_id": (old.get("trace") or {}).get("trace_id"),
                        "present": hit is not None,
                        "severity": hit["severity"] if hit else None,
                    }
                )
        out.append(
            {
                "finding": f,
                "source": sources.get(f.get("source")),
                "correlated_with": [
                    g["fingerprint"]
                    for g in report["findings"]
                    if g["fingerprint"] != f["fingerprint"]
                    and g["tool"]["name"] != f["tool"]["name"]
                    and keys
                    & {
                        g["resource"]["id"],
                        *(r["id"] for r in g.get("related_resources", [])),
                    }
                ],
                "timeline": timeline,
            }
        )
    return {"query": query, "trace": report.get("trace"), "matches": out}


def _now() -> str:
    import datetime as _dt

    return (
        _dt.datetime.now(_dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
