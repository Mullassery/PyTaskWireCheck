"""End-to-end `assure`: config, runs, trace propagation, webhooks, OTel, CLI."""

from __future__ import annotations

import hashlib
import http.server
import json
import sys
import textwrap
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Dict, List

import pytest

from pytaskwirecheck.api import Workflow
from pytaskwirecheck.cli import main
from pytaskwirecheck.config.loader import load_config
from pytaskwirecheck.diagnostics.errors import ConfigError
from pytaskwirecheck.paif.assure import run_assurance
from pytaskwirecheck.paif.otel import OtlpExporter, parse_traceparent, start_trace
from pytaskwirecheck.paif.webhooks import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    TriggerQueue,
    make_server,
    sign,
    verify,
)

PY = sys.executable

# A fake "tool": writes a PAIF document that echoes the environment the
# orchestrator gave it, so tests can see trace/window propagation.
TOOL = textwrap.dedent(
    """
    import json, os, sys
    out, name, severity = sys.argv[1], sys.argv[2], sys.argv[3]
    tp = os.environ.get("TRACEPARENT", "")
    trace = {"trace_id": tp.split("-")[1], "span_id": "1111111111111111"} if tp else None
    scope = {"mode": "incremental", "key": "full"}
    if os.environ.get("PAIF_WINDOW_START"):
        scope["window"] = {"start": os.environ["PAIF_WINDOW_START"], "end": os.environ["PAIF_WINDOW_END"]}
    if os.environ.get("PAIF_WATERMARK"):
        scope["watermark"] = os.environ["PAIF_WATERMARK"]
    if os.environ.get("PAIF_ALLOWED_LATENESS"):
        scope["allowed_lateness_seconds"] = int(os.environ["PAIF_ALLOWED_LATENESS"])
    findings = []
    if severity != "none":
        findings.append({
            "rule_id": name.upper() + ".R1", "severity": severity, "category": "data_quality",
            "resource": {"id": "dataset:orders", "type": "dataset"},
            "message": name + " found a problem",
        })
    doc = {
        "paif_version": "1.0", "tool": {"name": name, "version": "0.0.1"},
        "generated_at": "2026-12-14T00:00:00Z", "findings": findings, "scope": scope,
        "counts": [{"resource": "dataset:orders", "count": 10}],
        "checks": [{"kind": "datatypes", "resource": "dataset:orders", "passed": True}],
    }
    if trace:
        doc["trace"] = trace
    os.makedirs(os.path.dirname(out), exist_ok=True)
    json.dump(doc, open(out, "w"))
    """
)


def _project(tmp_path: Path, *, extra: str = "", b_severity: str = "low") -> Path:
    (tmp_path / "tool.py").write_text(TOOL)
    (tmp_path / "pytaskwirecheck.toml").write_text(
        textwrap.dedent(
            f'''
            [project]
            name = "assurance-demo"
            version = 1

            [execution]
            max_workers = 4

            [tasks.tool_a]
            command = ["{PY}", "tool.py", "out/a.paif.json", "ToolA", "high"]
            paif_report = "out/a.paif.json"
            cache = false

            [tasks.tool_b]
            command = ["{PY}", "tool.py", "out/b.paif.json", "ToolB", "{b_severity}"]
            paif_report = "out/b.paif.json"
            cache = false

            [tasks.broken]
            command = ["{PY}", "-c", "raise SystemExit(3)"]
            paif_report = "out/broken.paif.json"
            cache = false

            [assurance]
            fail_on = "critical"
            formats = ["json", "sarif", "html"]
            enforce = ["datatypes"]
            {extra}
            '''
        )
    )
    return tmp_path


def test_assure_runs_tools_in_parallel_merges_and_reports_gaps(tmp_path):
    root = _project(tmp_path)
    wf = Workflow.from_file(root / "pytaskwirecheck.toml")
    result = run_assurance(
        wf, window_start="2026-12-13T00:00:00Z", window_end="2026-12-14T00:00:00Z"
    )
    report = result.report
    tools = {s["tool"] for s in report["sources"]}
    assert tools == {"ToolA", "ToolB", "PyTaskWireCheck"}
    rules = {f["rule_id"] for f in report["findings"]}
    # The failing task and its missing document become findings, not silence.
    assert {"TASKWIRE.TASK.NOT_SUCCEEDED", "TASKWIRE.PAIF.MISSING"} <= rules
    # Every tool got the same trace and window.
    trace_id = report["trace"]["trace_id"]
    for f in report["findings"]:
        if f["tool"]["name"] in ("ToolA", "ToolB"):
            assert f["trace"]["trace_id"] == trace_id
            assert f["scope"]["window"]["start"] == "2026-12-13T00:00:00Z"
    assert report["correlations"][0]["resource"] == "dataset:orders"
    # Nothing is critical, but the broken tool's evidence is missing: no pass.
    assert report["gate"]["fail_on"] == "critical" and report["gate"]["failing"] == 0
    assert not result.passed and result.incomplete == 2
    for name in ("report.paif.json", "report.sarif", "report.html"):
        assert (root / ".pytaskwirecheck/assurance" / name).is_file()
    assert report["enforcement"]["resources"] == [
        {
            "kind": "datatypes",
            "resource": "dataset:orders",
            "aliases": ["dataset:orders"],
            "state": "passed",
        }
    ]


def test_stale_documents_are_removed_before_a_run(tmp_path):
    root = _project(tmp_path)
    (root / "out").mkdir()
    (root / "out/broken.paif.json").write_text('{"stale": true}')
    wf = Workflow.from_file(root / "pytaskwirecheck.toml")
    report = run_assurance(wf).report
    assert not (root / "out/broken.paif.json").exists()
    assert "TASKWIRE.PAIF.MISSING" in {f["rule_id"] for f in report["findings"]}


def test_existing_traceparent_is_continued(tmp_path):
    root = _project(tmp_path)
    wf = Workflow.from_file(root / "pytaskwirecheck.toml")
    parent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    report = run_assurance(wf, traceparent=parent).report
    assert report["trace"]["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert report["trace"]["parent_span_id"] == "00f067aa0ba902b7"


def test_history_across_runs_and_trace_command(tmp_path, capsys):
    root = _project(tmp_path)
    cfg = str(root / "pytaskwirecheck.toml")
    assert main(["--config", cfg, "assure", "run", "tool_a", "tool_b"]) == 0
    assert main(["--config", cfg, "assure", "run", "tool_a", "tool_b"]) == 0
    report = json.loads(
        (root / ".pytaskwirecheck/assurance/report.paif.json").read_text()
    )
    statuses = {f["rule_id"]: f.get("status") for f in report["findings"]}
    assert statuses["TOOLA.R1"] == "recurring"
    capsys.readouterr()
    fp = next(
        f["fingerprint"] for f in report["findings"] if f["rule_id"] == "TOOLA.R1"
    )
    assert main(["--config", cfg, "assure", "trace", fp[7:19]]) == 0
    out = capsys.readouterr().out
    assert "ToolA 0.0.1" in out and "dataset:orders" in out and "history" in out


def test_cli_gate_exit_codes_and_baseline(tmp_path):
    root = _project(tmp_path, extra='baseline = "paif-baseline.json"')
    cfg = str(root / "pytaskwirecheck.toml")
    assert main(["--config", cfg, "assure", "run", "--fail-on", "high"]) == 2
    tools = ["tool_a", "tool_b"]  # without the broken task the result is complete
    assert main(["--config", cfg, "assure", "run", *tools, "--fail-on", "high"]) == 1
    assert main(["--config", cfg, "assure", "run", "--fail-on", "never"]) == 2
    # A baseline is how a known gap is accepted.
    assert main(["--config", cfg, "assure", "baseline"]) == 0
    assert (root / "paif-baseline.json").is_file()
    assert main(["--config", cfg, "assure", "run", "--fail-on", "high"]) == 0
    assert main(["--config", cfg, "assure", "run", "--fail-on", "never"]) == 0


def test_count_rules_and_freshness_from_config(tmp_path):
    root = _project(
        tmp_path,
        extra=textwrap.dedent(
            """
            [[assurance.count_rules]]
            name = "orders-expected"
            target = "dataset:orders"
            expected = 11
            """
        ),
    )
    wf = Workflow.from_file(root / "pytaskwirecheck.toml")
    result = run_assurance(wf, tasks=["tool_a", "tool_b"])
    assert not result.passed  # count mismatch is critical
    assert result.report["counts"]["rules"][0]["state"] == "mismatch"


def test_collect_merges_files_from_anywhere(tmp_path, capsys):
    root = _project(tmp_path)
    wf = Workflow.from_file(root / "pytaskwirecheck.toml")
    run_assurance(wf, tasks=["tool_a", "tool_b"])
    files = [str(root / "out/b.paif.json"), str(root / "out/a.paif.json")]
    assert main(["assure", "validate", *files]) == 0
    capsys.readouterr()
    assert main(["assure", "collect", *files, "--fail-on", "high", "--json"]) == 1
    collected = json.loads(capsys.readouterr().out)
    assert collected["gate"] == {"fail_on": "high", "passed": False, "failing": 1}
    assert (
        main(
            [
                "assure",
                "collect",
                *reversed(files),
                "--format",
                "sarif",
                "--out-dir",
                str(root / "c"),
                "--fail-on",
                "never",
            ]
        )
        == 0
    )
    assert (root / "c/report.sarif").is_file()
    # with no --fail-on, collect gates like `assure run` does: high or worse fails
    assert main(["assure", "collect", *files]) == 1
    (root / "bad.json").write_text('{"paif_version": "1.0"}')
    assert main(["assure", "validate", str(root / "bad.json")]) == 2


def test_bundle_contains_report_documents_and_manifest(tmp_path):
    root = _project(tmp_path)
    cfg = str(root / "pytaskwirecheck.toml")
    main(["--config", cfg, "assure", "run", "tool_a", "tool_b"])
    out = root / "bundle.zip"
    assert main(["--config", cfg, "assure", "bundle", "--output", str(out)]) == 0
    names = set(zipfile.ZipFile(out).namelist())
    assert {
        "report.paif.json",
        "pytaskwirecheck.toml",
        "MANIFEST.json",
        "documents/a.paif.json",
    } <= names


@pytest.mark.parametrize("target", ["cron", "launchd", "systemd", "github"])
def test_schedule_definitions(tmp_path, capsys, target):
    root = _project(tmp_path)
    args = [
        "--config",
        str(root / "pytaskwirecheck.toml"),
        "assure",
        "schedule",
        "--target",
        target,
        "--window-lag",
        "1h",
    ]
    assert main(args) == 0
    out = capsys.readouterr().out
    assert "assure run" in out and "--window" in out


@pytest.mark.parametrize(
    "extra,needle",
    [
        ('fail_on = "urgent"', "fail_on"),
        ('enforce = ["vibes"]', "check kind"),
        ('[[assurance.count_rules]]\ntarget = "dataset:x"', "exactly one"),
        ('[[assurance.count_rules]]\ntarget = "orders"\nexpected = 1', "<type>:<name>"),
        ('[assurance.freshness]\ndefault_sla = "soon"', "duration"),
        ("[assurance.freshness]\nmin_score = 101", "0-100"),
        ('[assurance.webhook]\non = ["sometimes"]', "webhook event"),
        ('baseline = "../outside.json"', "escapes"),
    ],
)
def test_assurance_config_is_validated(tmp_path, extra, needle):
    path = tmp_path / "pytaskwirecheck.toml"
    path.write_text(
        '[project]\nname = "x"\nversion = 1\n\n'
        '[tasks.t]\ncommand = ["true"]\n\n[assurance]\n' + extra + "\n"
    )
    with pytest.raises(ConfigError, match=needle):
        Workflow.from_file(path)


# -- trace context & OTLP ----------------------------------------------------


def test_traceparent_parsing():
    assert parse_traceparent(
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    ).sampled
    for bad in (
        "",
        "garbage",
        "00-" + "0" * 32 + "-00f067aa0ba902b7-01",
        "00-4bf92f3577b34da6a3ce929d0e0e4736-" + "0" * 16 + "-01",
    ):
        assert parse_traceparent(bad) is None
    ctx, parent = start_trace({})
    assert parent is None and len(ctx.trace_id) == 32


def test_otlp_exporter_honours_standard_env():
    assert OtlpExporter.from_env({}) is None
    assert (
        OtlpExporter.from_env(
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://x", "OTEL_SDK_DISABLED": "true"}
        )
        is None
    )
    assert (
        OtlpExporter.from_env(
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://x", "OTEL_TRACES_EXPORTER": "none"}
        )
        is None
    )
    assert (
        OtlpExporter.from_env(
            {
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://x",
                "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc",
            }
        )
        is None
    )
    exp = OtlpExporter.from_env(
        {
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318/",
            "OTEL_EXPORTER_OTLP_HEADERS": "api-key=abc%3D,x=1",
            "OTEL_SERVICE_NAME": "assure-prod",
            "OTEL_EXPORTER_OTLP_TIMEOUT": "2500",
        }
    )
    assert exp is not None
    assert exp.endpoint == "http://collector:4318/v1/traces"
    assert exp.headers == {"api-key": "abc=", "x": "1"}
    assert exp.timeout == 2.5 and exp.service_name == "assure-prod"


class _Collector(http.server.BaseHTTPRequestHandler):
    received: List[Dict[str, Any]] = []

    def log_message(self, *a):  # pragma: no cover
        pass

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).received.append(
            {
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": json.loads(body),
            }
        )
        self.send_response(200)
        self.end_headers()


@pytest.fixture
def collector():
    _Collector.received = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Collector)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield "http://127.0.0.1:%d" % server.server_address[1], _Collector.received
    server.shutdown()
    server.server_close()


def test_assure_exports_spans_and_sends_signed_webhook(
    tmp_path, collector, monkeypatch
):
    url, received = collector
    root = _project(
        tmp_path,
        extra=textwrap.dedent(
            f'''
            [assurance.webhook]
            url = "{url}/hook"
            secret_env = "HOOK_SECRET"
            on = ["always"]
            '''
        ),
    )
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", url)
    monkeypatch.setenv("HOOK_SECRET", "s3cret")
    wf = Workflow.from_file(root / "pytaskwirecheck.toml")
    result = run_assurance(wf, tasks=["tool_a", "tool_b"])
    assert result.warnings == []
    by_path = {r["path"]: r for r in received}
    spans = by_path["/v1/traces"]["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"]
    root_span = next(s for s in spans if s["name"] == "pytaskwirecheck.assure")
    assert root_span["traceId"] == result.trace_id
    task_spans = [s for s in spans if s["name"].startswith("pytaskwirecheck.task ")]
    assert {s["parentSpanId"] for s in task_spans} == {root_span["spanId"]}
    assert any(e["name"] == "paif.finding" for e in root_span["events"])
    hook = by_path["/hook"]
    body = json.dumps(hook["body"], sort_keys=True).encode()
    ok, why = verify(
        "s3cret",
        hook["headers"][TIMESTAMP_HEADER.lower()],
        hook["headers"][SIGNATURE_HEADER.lower()],
        body,
    )
    assert ok, why
    assert hook["headers"]["traceparent"].split("-")[1] == result.trace_id
    assert hook["body"]["kind"] == "report.summary"


# -- inbound webhooks --------------------------------------------------------


def test_verify_rejects_tampering_and_replay():
    now = time.time()
    ts = str(int(now))
    sig = sign("k", ts, b"{}")
    assert verify("k", ts, sig, b"{}", now=now) == (True, "")
    assert not verify("k", ts, sig, b"{ }", now=now)[0]
    assert not verify("other", ts, sig, b"{}", now=now)[0]
    assert not verify("k", ts, sig, b"{}", now=now + 3600)[0]
    assert not verify("k", None, sig, b"{}")[0]


def test_inbound_server_queues_signed_triggers():
    calls = []

    def trigger(request, traceparent):
        calls.append((request, traceparent))
        return {"passed": True}

    queue = TriggerQueue(trigger)
    server = make_server("127.0.0.1", 0, secret="k", trigger_queue=queue)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % server.server_address[1]
    try:

        def post(body: bytes, secret: str = "k"):
            ts = str(int(time.time()))
            req = urllib.request.Request(
                base + "/paif/trigger",
                data=body,
                method="POST",
                headers={
                    TIMESTAMP_HEADER: ts,
                    SIGNATURE_HEADER: sign(secret, ts, body),
                    "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read())

        assert post(b'{"tasks": ["a"]}', secret="wrong")[0] == 401
        assert post(b'{"tasks": "a"}')[0] == 400
        status, body = post(b'{"tasks": ["a"]}')
        assert status == 202
        queue.join()
        assert calls == [
            (
                {"tasks": ["a"]},
                "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
            )
        ]
        path = "/paif/trigger/" + body["ticket"]
        ts = str(int(time.time()))
        req = urllib.request.Request(
            base + path,
            headers={
                TIMESTAMP_HEADER: ts,
                SIGNATURE_HEADER: sign("k", ts, path.encode()),
            },
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert json.loads(resp.read()) == {"state": "done", "passed": True}
        with urllib.request.urlopen(base + "/healthz", timeout=5) as resp:
            assert resp.status == 200
    finally:
        server.shutdown()
        server.server_close()


def test_serve_requires_a_secret(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path)
    monkeypatch.delenv("PAIF_WEBHOOK_SECRET", raising=False)
    assert (
        main(["--config", str(root / "pytaskwirecheck.toml"), "assure", "serve"]) == 2
    )
    assert "PAIF_WEBHOOK_SECRET" in capsys.readouterr().err


def test_collect_survives_a_bad_file(tmp_path, capsys):
    good = tmp_path / "good.paif.json"
    doc = {
        "paif_version": "1.0",
        "tool": {"name": "ToolA", "version": "1"},
        "generated_at": "2026-12-13T00:00:00Z",
        "findings": [
            {
                "rule_id": "A.1",
                "severity": "low",
                "category": "data_quality",
                "resource": {"id": "dataset:a", "type": "dataset"},
                "message": "m",
                "fingerprint": "sha256:" + "a" * 64,
            }
        ],
    }
    good.write_text(json.dumps(doc))
    (tmp_path / "broken.paif.json").write_text("{not json")
    code = main(
        [
            "assure",
            "collect",
            str(good),
            str(tmp_path / "broken.paif.json"),
            str(tmp_path / "missing.paif.json"),
            "--json",
        ]
    )
    report = json.loads(capsys.readouterr().out)
    rules = sorted((f["rule_id"], f["resource"]["id"]) for f in report["findings"])
    assert ("A.1", "dataset:a") in rules  # the good file still counts
    invalid = [r for r in rules if r[0] == "TASKWIRE.PAIF.INVALID"]
    assert len(invalid) == 2
    assert code == 2  # a missing tool report is no verdict, never a silent pass


def _inbox_doc(tool, generated_at, rule, scope_key=None):
    doc = {
        "paif_version": "1.0",
        "tool": {"name": tool, "version": "1"},
        "generated_at": generated_at,
        "findings": [
            {
                "rule_id": rule,
                "severity": "low",
                "category": "data_quality",
                "resource": {"id": "dataset:orders", "type": "dataset"},
                "message": rule,
                "fingerprint": "sha256:" + hashlib.sha256(rule.encode()).hexdigest(),
            }
        ],
    }
    if scope_key:
        doc["scope"] = {"mode": "incremental", "key": scope_key}
    return doc


def test_inbox_keeps_latest_per_tool_and_scope_and_flags_stale_and_missing(
    tmp_path, capsys
):
    import datetime as dt

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    now = dt.datetime.now(dt.timezone.utc)
    old = (now - dt.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    new = (now - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    files = {
        "statguardian-1.paif.json": _inbox_doc("StatGuardian", old, "SG.OLD"),
        "statguardian-2.paif.json": _inbox_doc("StatGuardian", new, "SG.NEW"),
        "pydbtguard-1.paif.json": _inbox_doc("PyDBTGuard", old, "DBT.X"),
        "sg-eu.paif.json": _inbox_doc(
            "StatGuardian", old, "SG.EU", scope_key="region=eu"
        ),
        "half.paif.json": None,
        "ignored.paif.json.tmp": _inbox_doc("StatGuardian", new, "SG.TMP"),
    }
    for name, doc in files.items():
        (inbox / name).write_text("{oops" if doc is None else json.dumps(doc))
    code = main(
        [
            "assure",
            "collect",
            "--inbox",
            str(inbox),
            "--max-age",
            "1d",
            "--expect",
            "PyAirflowTester",
            "--json",
        ]
    )
    report = json.loads(capsys.readouterr().out)
    rules = {f["rule_id"] for f in report["findings"]}
    assert (
        "SG.NEW" in rules and "SG.OLD" not in rules
    )  # newer run of the same slice wins
    assert "SG.EU" in rules  # another scope is a different slice, kept
    assert "SG.TMP" not in rules  # half-written temp files are never read
    stale = {
        (f["resource"]["id"], f["evidence"]["scope_key"])
        for f in report["findings"]
        if f["rule_id"] == "TASKWIRE.INBOX.STALE"
    }
    assert stale == {
        ("pytaskwirecheck.tool:PyDBTGuard", "full"),
        ("pytaskwirecheck.tool:StatGuardian", "region=eu"),
    }
    assert "TASKWIRE.INBOX.MISSING" in rules
    assert "TASKWIRE.PAIF.INVALID" in rules
    sg = next(
        e
        for e in report["inbox"]
        if e["tool"] == "StatGuardian" and e["scope_key"] == "full"
    )
    assert sg["superseded"] == 1 and not sg["stale"]
    assert code == 2  # a tool never reported and a file is unreadable


def test_collect_with_nothing_is_a_usage_error(capsys):
    assert main(["assure", "collect"]) == 2
    assert "--inbox" in capsys.readouterr().err


def test_assure_run_merges_inbox_reports_of_tools_it_did_not_run(tmp_path, capsys):
    import datetime as dt

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    recent = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    # ToolA's old report is replaced by this run; ToolC only ever reports here.
    (inbox / "toola.paif.json").write_text(
        json.dumps(_inbox_doc("ToolA", recent, "A.OLD"))
    )
    (inbox / "toolc.paif.json").write_text(
        json.dumps(_inbox_doc("ToolC", recent, "C.NIGHTLY"))
    )
    root = _project(
        tmp_path,
        extra=textwrap.dedent(
            """
            [assurance.inbox]
            dirs = ["inbox"]
            max_age = "1d"
            expect = ["ToolA", "ToolC", "ToolD"]
            """
        ),
    )
    cfg = str(root / "pytaskwirecheck.toml")
    main(["--config", cfg, "assure", "run", "tool_a", "--json", "--no-history"])
    report = json.loads(capsys.readouterr().out)
    rules = {f["rule_id"] for f in report["findings"]}
    assert "C.NIGHTLY" in rules  # merged from the inbox
    assert "A.OLD" not in rules and "TOOLA.R1" in rules  # this run's ToolA wins
    missing = [
        f["resource"]["name"]
        for f in report["findings"]
        if f["rule_id"] == "TASKWIRE.INBOX.MISSING"
    ]
    assert missing == ["ToolD"]
    used = {e["tool"]: e["used"] for e in report["inbox"]}
    assert used == {"ToolA": False, "ToolC": True}


def test_inbox_keeps_each_command_of_a_tool(tmp_path):
    """PyAPICheck discover and diff answer different questions: a newer diff
    must not replace the discover findings (it did, before the inbox keyed on
    the command)."""
    from pytaskwirecheck.paif.inbox import read_inbox

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    for name, when, rule, command in (
        (
            "a.paif.json",
            "2026-12-14T10:00:00Z",
            "API.RISK.NO_AUTH",
            ["pyapicheck", "discover", "s.yaml"],
        ),
        (
            "b.paif.json",
            "2026-12-14T11:00:00Z",
            "API.DRIFT.REMOVED",
            ["pyapicheck", "diff", "a", "b"],
        ),
        (
            "c.paif.json",
            "2026-12-14T12:00:00Z",
            "API.DRIFT.NEW",
            ["pyapicheck", "--x", "diff", "a", "c"],
        ),
    ):
        doc = _inbox_doc("PyAPICheck", when, rule)
        doc["provenance"] = {"command": command, "inputs": []}
        (inbox / name).write_text(json.dumps(doc))
    result = read_inbox([str(inbox)])
    rules = sorted(d.findings[0].rule_id for d in result.documents)
    assert rules == ["API.DRIFT.NEW", "API.RISK.NO_AUTH"]
    commands = {e["command"]: e["superseded"] for e in result.entries}
    assert commands == {"diff": 1, "discover": 0}


def test_inbox_config_is_validated(tmp_path):
    root = _project(tmp_path, extra='[assurance.inbox]\nexpect = "StatGuardian"\n')
    with pytest.raises(ConfigError, match="expect must be a list"):
        load_config(root / "pytaskwirecheck.toml")
