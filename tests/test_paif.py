"""PAIF model, report, history, enforcement, counts, freshness and exports."""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any, Dict, List

import jsonschema
import pytest

from pytaskwirecheck.paif import (
    PaifError,
    build_report,
    fingerprint,
    gate,
    load_baseline,
    parse_document,
)
from pytaskwirecheck.paif.html import to_html
from pytaskwirecheck.paif.model import freshness_score, parse_time
from pytaskwirecheck.paif.redact import redact_report
from pytaskwirecheck.paif.report import History, baseline_from_findings
from pytaskwirecheck.paif.sarif import to_sarif

SCHEMA = json.loads(
    (
        Path(__file__).resolve().parents[1] / "schemas" / "paif-1.0.schema.json"
    ).read_text()
)
TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
SPAN = "00f067aa0ba902b7"


def finding(
    rule: str = "R.1", resource: str = "dataset:orders", **extra: Any
) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "rule_id": rule,
        "severity": "high",
        "category": "data_quality",
        "resource": {"id": resource, "type": resource.split(":", 1)[0]},
        "message": "something is wrong",
        "fingerprint": fingerprint("ToolA", rule, resource, ""),
    }
    out.update(extra)
    return out


def doc(
    tool: str = "ToolA", findings: List[Dict[str, Any]] = (), **extra: Any
) -> Dict[str, Any]:  # type: ignore[assignment]
    out: Dict[str, Any] = {
        "paif_version": "1.0",
        "tool": {"name": tool, "version": "1.2.3"},
        "generated_at": "2026-12-14T00:00:00Z",
        "findings": list(findings),
    }
    out.update(extra)
    return out


# -- model & schema ----------------------------------------------------------


def test_minimal_document_round_trips_and_matches_schema():
    raw = doc(findings=[finding()])
    jsonschema.validate(raw, SCHEMA)
    parsed = parse_document(raw)
    assert parsed.tool == "ToolA"
    assert parsed.findings[0].tool == "ToolA"  # inherited from the document
    assert parsed.findings[0].severity == "high"


def test_full_document_matches_schema_and_parses():
    raw = doc(
        findings=[
            finding(
                related_resources=[
                    "dataset:x",
                    {"id": "dbt.model:shop.orders", "relation": "same_as"},
                    {"id": "dashboard:revenue", "relation": "exposure", "distance": 2},
                ],
                privacy={"personal_data": True, "categories": ["contact"]},
                scope={"mode": "streaming", "partition": {"region": "eu"}},
                evidence={"rows": 3},
            )
        ],
        trace={"trace_id": TRACE, "span_id": SPAN},
        scope={
            "mode": "incremental",
            "window": {"start": "2026-12-13T00:00:00Z", "end": "2026-12-14T00:00:00Z"},
            "watermark": "2026-12-13T23:00:00Z",
            "allowed_lateness_seconds": 3600,
            "offsets": [{"source": "kafka:orders/0", "from": 10, "to": 20}],
        },
        provenance={
            "command": ["tool", "scan"],
            "inputs": [{"path": "a.csv", "sha256": "a" * 64, "size": 3}],
        },
        checks=[{"kind": "datatypes", "resource": "dataset:orders", "passed": True}],
        counts=[{"resource": "dataset:orders", "count": 5}],
        freshness=[
            {
                "resource": "dataset:orders",
                "last_updated": "2026-12-13T22:00:00Z",
                "sla_seconds": 7200,
            }
        ],
    )
    jsonschema.validate(raw, SCHEMA)
    parsed = parse_document(raw)
    f = parsed.findings[0]
    assert f.correlation_id == TRACE  # trace id doubles as correlation id
    assert f.trace is not None and f.trace.trace_id == TRACE
    assert [r.relation for r in f.related_resources] == [
        "same_as",
        "same_as",
        "exposure",
    ]
    assert f.scope is not None and f.scope.key == "region=eu"
    assert (
        parsed.scope is not None and parsed.scope.provisional
    )  # watermark < end + lateness
    assert parsed.checks[0].kind == "datatypes"
    assert parsed.counts[0].count == 5


@pytest.mark.parametrize(
    "mutate,needle",
    [
        (lambda d: d.update(paif_version="2.0"), "not supported"),
        (lambda d: d["findings"][0].update(severity="urgent"), "severity"),
        (lambda d: d["findings"][0].update(category="vibes"), "category"),
        (lambda d: d["findings"][0]["resource"].update(id="orders"), "<type>:<name>"),
        (
            lambda d: d["findings"][0]["resource"].update(type="table"),
            "must start with",
        ),
        (lambda d: d["findings"][0].update(fingerprint="md5:abc"), "fingerprint"),
        (lambda d: d.update(trace={"trace_id": "0" * 32}), "trace_id"),
        (
            lambda d: d.update(
                scope={
                    "window": {
                        "start": "2026-12-14T00:00:00Z",
                        "end": "2026-12-13T00:00:00Z",
                    }
                }
            ),
            "start is after end",
        ),
        (lambda d: d.update(scope={"mode": "lambda"}), "mode"),
        (lambda d: d.update(scope={"watermark": "yesterday"}), "watermark"),
        (lambda d: d.update(counts=[{"resource": "dataset:x", "count": -1}]), "count"),
        (
            lambda d: d.update(
                counts=[{"resource": "dataset:x", "count": 1, "stage": "magic"}]
            ),
            "stage",
        ),
        (
            lambda d: d.update(
                checks=[{"kind": "vibes", "resource": "dataset:x", "passed": True}]
            ),
            "kind",
        ),
        (
            lambda d: d.update(
                freshness=[{"resource": "dataset:x", "last_updated": "soon"}]
            ),
            "last_updated",
        ),
        (
            lambda d: d["findings"][0].update(privacy={"special_category": True}),
            "special_category",
        ),
        (
            lambda d: d["findings"][0].update(
                related_resources=[{"id": "dataset:y", "relation": "cousin"}]
            ),
            "relation",
        ),
    ],
)
def test_invalid_documents_are_rejected_by_reader(mutate, needle):
    raw = doc(findings=[finding()])
    mutate(raw)
    with pytest.raises(PaifError, match=needle):
        parse_document(raw)


def test_missing_fingerprint_is_derived_stably():
    raw = finding()
    del raw["fingerprint"]
    a = parse_document(doc(findings=[raw])).findings[0].fingerprint
    b = parse_document(doc(findings=[raw])).findings[0].fingerprint
    assert a == b == fingerprint("ToolA", "R.1", "dataset:orders", "")


def test_fingerprint_separator_prevents_collisions():
    assert fingerprint("a", "b", "c:d", "") != fingerprint("a", "b", "c", ":d")


def test_parse_time_accepts_z_and_naive():
    assert parse_time("2026-12-14T00:00:00Z") == parse_time("2026-12-14T00:00:00")
    assert parse_time("nope") is None


# -- report ------------------------------------------------------------------


def _docs():
    a = parse_document(
        doc("ToolA", [finding("A.1", "dataset:orders")]), source="a.json"
    )
    b = parse_document(
        doc(
            "ToolB",
            [
                finding(
                    "B.1",
                    "dbt.model:shop.stg_orders",
                    fingerprint=fingerprint(
                        "ToolB", "B.1", "dbt.model:shop.stg_orders", ""
                    ),
                    severity="critical",
                    related_resources=[{"id": "dataset:orders", "relation": "same_as"}],
                )
            ],
        ),
        source="b.json",
    )
    c = parse_document(
        doc("ToolC", [], counts=[{"resource": "dataset:orders", "count": 9}]),
        source="c.json",
    )
    return [a, b, c]


def _impact(
    resource: str, criticality: float, reaches: int, *aliases: str
) -> Dict[str, Any]:
    return finding(
        "BLAST.IMPACT",
        resource,
        severity="info",
        category="blast_radius",
        fingerprint=fingerprint("PyBlastRadius", "BLAST.IMPACT", resource, "impact"),
        evidence={"criticality": criticality, "total_impacted": reaches},
        related_resources=[{"id": a, "relation": "same_as"} for a in aliases],
    )


def test_priorities_rank_same_severity_by_blast_radius():
    leaf = finding("A.LEAF", "dataset:leaf")
    hub = finding(
        "A.HUB",
        "dbt.model:hub",
        fingerprint=fingerprint("ToolA", "A.HUB", "dbt.model:hub", ""),
    )
    perf = finding(
        "P.1",
        "benchmark:load",
        fingerprint=fingerprint("ToolP", "P.1", "benchmark:load", ""),
        severity="medium",
        related_resources=[{"id": "dataset:hub", "relation": "part_of"}],
    )
    docs = [
        parse_document(doc("ToolA", [leaf, hub]), source="a.json"),
        parse_document(doc("ToolP", [perf]), source="p.json"),
        parse_document(
            doc(
                "PyBlastRadius",
                [
                    _impact("dataset:hub", 0.6, 9, "dbt.model:hub"),
                    _impact("dataset:leaf", 0.1, 0),
                ],
            ),
            source="b.json",
        ),
    ]
    report = build_report(docs, generated_at="2026-12-14T01:00:00Z")
    assert report["summary"]["ranked_by"] == "severity_then_blast_radius"
    order = [p["rule_id"] for p in report["priorities"]]
    # high on the hub (via its same_as name) before high on the leaf; the
    # medium finding inherits the hub's impact through part_of but stays below
    # every high one; PyBlastRadius's own findings are not ranked.
    assert order == ["A.HUB", "A.LEAF", "P.1"]
    hub_row = report["priorities"][0]
    assert hub_row["impact"]["reaches"] == 9
    assert "via dataset:hub" in hub_row["why"]
    assert report["priorities"][2]["impact"]["resource"] == "dataset:hub"
    # impact is not a second opinion: no correlation from PyBlastRadius alone
    assert all("PyBlastRadius" not in c["tools"] for c in report["correlations"])


def test_priorities_fall_back_to_severity_without_impact():
    report = build_report(_docs(), generated_at="2026-12-14T01:00:00Z")
    assert report["summary"]["ranked_by"] == "severity"
    assert report["priorities"][0]["severity"] == "critical"
    assert report["priorities"][0]["impact"] is None


def test_report_is_identical_for_every_input_order():
    docs = _docs()
    reports = {
        json.dumps(
            build_report(list(p), generated_at="2026-12-14T01:00:00Z"), sort_keys=True
        )
        for p in itertools.permutations(docs)
    }
    assert len(reports) == 1


def test_correlations_link_tools_by_shared_resource():
    report = build_report(_docs(), generated_at="2026-12-14T01:00:00Z")
    corr = {c["resource"]: c for c in report["correlations"]}
    assert corr["dataset:orders"]["tools"] == ["ToolA", "ToolB"]
    assert corr["dataset:orders"]["highest_severity"] == "critical"
    assert report["findings"][0]["severity"] == "critical"  # most severe first


def test_duplicate_fingerprint_keeps_most_severe_copy():
    low = finding(severity="low")
    high = finding(severity="high")
    report = build_report(
        [
            parse_document(doc(findings=[low]), source="1"),
            parse_document(doc(findings=[high]), source="2"),
        ]
    )
    assert len(report["findings"]) == 1 and report["findings"][0]["severity"] == "high"


def test_gate_counts_only_unsuppressed_at_or_above_threshold():
    report = build_report(_docs())
    assert gate(report, None) == (True, 0)
    assert gate(report, "critical") == (False, 1)
    assert gate(report, "high") == (False, 2)
    with pytest.raises(PaifError):
        gate(report, "severe")


def test_baseline_round_trip_suppresses(tmp_path):
    docs = _docs()
    report = build_report(docs)
    findings = [f for d in docs for f in d.findings]
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps(baseline_from_findings(findings, "known")))
    suppressed = build_report(docs, baseline=load_baseline(path))
    assert suppressed["summary"]["total"] == 0
    assert suppressed["summary"]["suppressed"] == report["summary"]["total"]
    assert gate(suppressed, "info") == (True, 0)


def test_baseline_must_be_a_baseline(tmp_path):
    path = tmp_path / "b.json"
    path.write_text("{}")
    with pytest.raises(PaifError, match="kind"):
        load_baseline(path)


# -- history, scope, late data ----------------------------------------------


def _scoped(tool: str, rule: str, key: str, present: bool):
    f = (
        [finding(rule, fingerprint=fingerprint(tool, rule, "dataset:orders", ""))]
        if present
        else []
    )
    return parse_document(
        doc(tool, f, scope={"mode": "incremental", "key": key}), source=tool + key
    )


def test_history_marks_new_recurring_resolved_and_not_evaluated(tmp_path):
    hist = History(tmp_path / "h")
    first = build_report(
        [_scoped("T", "R.A", "p=1", True), _scoped("U", "R.B", "p=1", True)],
        history=hist,
        generated_at="2026-12-14T01:00:00Z",
    )
    assert {f["status"] for f in first["findings"]} == {"new"}
    hist.record(first)

    hist = History(tmp_path / "h")
    # T re-checks partition p=1 and the finding is gone: resolved.
    # U only looked at p=2: its p=1 finding was not evaluated, so it stays open.
    second = build_report(
        [_scoped("T", "R.A", "p=1", False), _scoped("U", "R.B", "p=2", False)],
        history=hist,
        generated_at="2026-12-14T02:00:00Z",
    )
    assert [e["rule_id"] for e in second["resolved"]] == ["R.A"]
    assert [e["rule_id"] for e in second["not_evaluated"]] == ["R.B"]
    hist.record(second)

    hist = History(tmp_path / "h")
    third = build_report(
        [_scoped("U", "R.B", "p=1", True)],
        history=hist,
        generated_at="2026-12-14T03:00:00Z",
    )
    assert third["findings"][0]["status"] == "recurring"
    assert third["findings"][0]["first_seen"] == "2026-12-14T01:00:00Z"


def test_provisional_findings_can_be_excluded_from_the_gate():
    scope = {
        "mode": "streaming",
        "window": {"start": "2026-12-14T00:00:00Z", "end": "2026-12-14T01:00:00Z"},
        "watermark": "2026-12-14T01:10:00Z",
        "allowed_lateness_seconds": 1800,
    }
    report = build_report([parse_document(doc(findings=[finding()], scope=scope))])
    assert report["findings"][0]["scope"]["provisional"] is True
    assert report["summary"]["provisional"] == 1
    assert gate(report, "high") == (False, 1)
    assert gate(report, "high", final_only=True) == (True, 0)
    scope["watermark"] = "2026-12-14T02:00:00Z"  # past end + lateness: final
    report = build_report([parse_document(doc(findings=[finding()], scope=scope))])
    assert "provisional" not in report["findings"][0]["scope"]
    assert gate(report, "high", final_only=True) == (False, 1)


# -- enforcement, counts, freshness -----------------------------------------


def test_enforce_flags_unchecked_and_failed_resources_across_same_as():
    docs = [
        parse_document(
            doc(
                "Dbt",
                [
                    finding(
                        "D.1",
                        "dbt.model:shop.orders",
                        severity="low",
                        related_resources=[
                            {"id": "dataset:orders", "relation": "same_as"}
                        ],
                    ),
                    finding("D.2", "dbt.model:shop.users", severity="low"),
                ],
            )
        ),
        parse_document(
            doc(
                "Stat",
                [],
                checks=[
                    {"kind": "datatypes", "resource": "dataset:orders", "passed": True},
                    {
                        "kind": "datatypes",
                        "resource": "dataset:payments",
                        "passed": False,
                    },
                ],
            )
        ),
    ]
    report = build_report(docs, enforce=("datatypes",))
    states = {
        alias: r["state"]
        for r in report["enforcement"]["resources"]
        for alias in r["aliases"]
    }
    assert states["dbt.model:shop.orders"] == "passed"  # covered via same_as
    # one row per identity: dbt.model:shop.orders and dataset:orders are one table
    rows = [
        r
        for r in report["enforcement"]["resources"]
        if "dataset:orders" in r["aliases"]
    ]
    assert len(rows) == 1 and rows[0]["resource"] == "dataset:orders"
    assert states["dbt.model:shop.users"] == "unchecked"
    assert states["dataset:payments"] == "failed"
    rules = {(f["rule_id"], f["resource"]["id"]) for f in report["findings"]}
    assert ("TASKWIRE.ENFORCE.UNCHECKED", "dbt.model:shop.users") in rules
    assert ("TASKWIRE.ENFORCE.FAILED", "dataset:payments") in rules
    assert gate(report, "high")[0] is False


class _Rule:
    def __init__(self, **kw: Any) -> None:
        self.name = kw.get("name", "r")
        self.target = kw["target"]
        self.source = kw.get("source")
        self.expected = kw.get("expected")
        self.compare = kw.get("compare", "equal")
        self.tolerance = kw.get("tolerance", 0.0)
        self.minus = tuple(kw.get("minus", ()))
        self.severity = kw.get("severity", "critical")


def _count_docs(raw: int, staged: int, dropped: int, other: int = None):  # type: ignore[assignment]
    docs = [
        parse_document(
            doc(
                "Stat",
                [],
                counts=[
                    {"resource": "dataset:raw", "count": raw},
                    {"resource": "dataset:stg", "count": staged},
                    {
                        "resource": "dataset:stg",
                        "count": dropped,
                        "stage": "dropped_late",
                    },
                ],
            ),
            source="s",
        )
    ]
    if other is not None:
        docs.append(
            parse_document(
                doc("Dbt", [], counts=[{"resource": "dataset:stg", "count": other}]),
                source="d",
            )
        )
    return docs


def test_count_rules_pass_mismatch_missing_and_conflict():
    rule = _Rule(
        source="dataset:raw", target="dataset:stg", minus=["dataset:stg#dropped_late"]
    )
    ok = build_report(_count_docs(100, 97, 3), count_rules=[rule])
    assert ok["counts"]["rules"][0]["state"] == "passed"
    assert gate(ok, "high") == (True, 0)

    bad = build_report(_count_docs(100, 95, 3), count_rules=[rule])
    assert bad["counts"]["rules"][0]["state"] == "mismatch"
    mismatch = [f for f in bad["findings"] if f["rule_id"] == "TASKWIRE.COUNT.MISMATCH"]
    assert mismatch and mismatch[0]["severity"] == "critical"
    assert "expected = 100" in mismatch[0]["message"]

    missing = build_report(
        _count_docs(100, 97, 3),
        count_rules=[_Rule(source="dataset:nope", target="dataset:stg")],
    )
    assert missing["counts"]["rules"][0]["state"] == "missing"

    conflict = build_report(_count_docs(100, 97, 3, other=96), count_rules=[])
    assert any(f["rule_id"] == "TASKWIRE.COUNT.CONFLICT" for f in conflict["findings"])


def test_count_rule_expected_and_tolerance():
    within = _Rule(expected=100, target="dataset:stg", compare="within", tolerance=0.05)
    assert (
        build_report(_count_docs(0, 96, 0), count_rules=[within])["counts"]["rules"][0][
            "state"
        ]
        == "passed"
    )
    assert (
        build_report(_count_docs(0, 90, 0), count_rules=[within])["counts"]["rules"][0][
            "state"
        ]
        == "mismatch"
    )


@pytest.mark.parametrize(
    "age,sla,score",
    [
        (0, 3600, 100.0),
        (3600, 3600, 100.0),
        (5400, 3600, 50.0),
        (7200, 3600, 0.0),
        (99999, 3600, 0.0),
    ],
)
def test_freshness_score_curve(age, sla, score):
    assert freshness_score(age, sla) == score


class _Fresh:
    def __init__(self, default=None, slas=None, min_score=None):
        self.default_sla_seconds = default
        self.slas = slas or {}
        self.min_score = min_score


def test_freshness_scores_resources_and_gates_on_minimum():
    docs = [
        parse_document(
            doc(
                "Stat",
                [],
                generated_at="2026-12-14T12:00:00Z",
                freshness=[
                    {
                        "resource": "dataset:fresh",
                        "last_updated": "2026-12-14T11:30:00Z",
                    },
                    {
                        "resource": "dataset:stale",
                        "last_updated": "2026-12-14T10:30:00Z",
                    },
                    {
                        "resource": "dataset:dead",
                        "last_updated": "2026-12-13T00:00:00Z",
                    },
                    {
                        "resource": "dataset:nosla",
                        "last_updated": "2026-12-14T00:00:00Z",
                        "sla_seconds": None,
                    },
                ],
            )
        ),
        # A later sighting by another tool wins: data that arrived, arrived.
        parse_document(
            doc(
                "Dbt",
                [],
                generated_at="2026-12-14T12:00:00Z",
                freshness=[
                    {
                        "resource": "dataset:stale",
                        "last_updated": "2026-12-14T10:00:00Z",
                    }
                ],
            )
        ),
    ]
    settings = _Fresh(default=3600, min_score=80)
    report = build_report(docs, freshness=settings)
    fresh = {r["resource"]: r for r in report["freshness"]["resources"]}
    assert (
        fresh["dataset:fresh"]["status"] == "fresh"
        and fresh["dataset:fresh"]["score"] == 100.0
    )
    assert (
        fresh["dataset:stale"]["status"] == "stale"
        and fresh["dataset:stale"]["score"] == 50.0
    )
    assert fresh["dataset:dead"]["status"] == "expired"
    assert report["freshness"]["score"] == 0.0 == report["summary"]["freshness_score"]
    rules = {f["rule_id"] for f in report["findings"]}
    assert {
        "TASKWIRE.FRESHNESS.STALE",
        "TASKWIRE.FRESHNESS.EXPIRED",
        "TASKWIRE.FRESHNESS.BELOW_MIN",
    } <= rules
    assert sorted(fresh["dataset:stale"]["tools"]) == ["Dbt", "Stat"]


def test_freshness_without_sla_is_listed_not_scored():
    report = build_report(
        [
            parse_document(
                doc(
                    freshness=[
                        {
                            "resource": "dataset:x",
                            "last_updated": "2026-12-13T00:00:00Z",
                        }
                    ]
                )
            )
        ],
        freshness=_Fresh(),
    )
    assert report["freshness"]["resources"][0]["status"] == "no_sla"
    assert report["freshness"]["score"] is None


# -- privacy -----------------------------------------------------------------


def test_erasure_scope_follows_lineage_across_tools():
    docs = [
        parse_document(
            doc(
                "Stat",
                [
                    finding(
                        "P.1",
                        "dataset:customers",
                        category="privacy",
                        privacy={"personal_data": True, "categories": ["contact"]},
                    )
                ],
            )
        ),
        parse_document(
            doc(
                "Dbt",
                [
                    finding(
                        "B.1",
                        "dataset:customers",
                        fingerprint=fingerprint("Dbt", "B.1", "dataset:customers", ""),
                        related_resources=[
                            {
                                "id": "dbt.model:shop.customer_360",
                                "relation": "downstream",
                            }
                        ],
                    ),
                    finding(
                        "B.2",
                        "dbt.model:shop.customer_360",
                        fingerprint=fingerprint(
                            "Dbt", "B.2", "dbt.model:shop.customer_360", ""
                        ),
                        related_resources=[
                            {"id": "dashboard:churn", "relation": "exposure"}
                        ],
                    ),
                ],
            )
        ),
    ]
    scope = build_report(docs)["erasure_scope"]
    assert scope == [
        {
            "resource": "dataset:customers",
            "categories": ["contact"],
            "reaches": ["dashboard:churn", "dbt.model:shop.customer_360"],
        }
    ]


def test_redaction_removes_personal_data_but_keeps_identifiers():
    leaky = finding(
        message="row with jane.doe@example.com failed",
        evidence={
            "sample": ["4111 1111 1111 1111", "+44 20 7946 0958", "123-45-6789"],
            "model": "model.jaffle_shop.orders",
            "ip": "10.1.2.3",
        },
    )
    report = build_report([parse_document(doc(findings=[leaky]))])
    counts = redact_report(report)
    text = json.dumps(report)
    for secret in (
        "jane.doe@example.com",
        "4111 1111 1111 1111",
        "+44 20 7946 0958",
        "123-45-6789",
        "10.1.2.3",
    ):
        assert secret not in text
    assert "model.jaffle_shop.orders" in text
    assert counts == {"email": 1, "card": 1, "phone": 1, "us_ssn": 1, "ipv4": 1}


def test_redaction_ignores_non_luhn_digit_runs():
    report = build_report(
        [parse_document(doc(findings=[finding(evidence={"order": "1234567890123"})]))]
    )
    assert redact_report(report) == {}


# -- exports -----------------------------------------------------------------


def test_sarif_has_one_run_per_tool_and_stable_fingerprints():
    report = build_report(_docs())
    sarif = to_sarif(report)
    assert sarif["version"] == "2.1.0"
    assert [r["tool"]["driver"]["name"] for r in sarif["runs"]] == ["ToolA", "ToolB"]
    result = sarif["runs"][1]["results"][0]
    assert result["level"] == "error"
    assert result["partialFingerprints"]["paif/v1"].startswith("sha256:")


def test_html_escapes_and_renders_sections():
    hostile = finding(message="<script>alert(1)</script>")
    report = build_report(
        [
            parse_document(
                doc(
                    findings=[hostile],
                    counts=[{"resource": "dataset:orders", "count": 1}],
                    freshness=[
                        {
                            "resource": "dataset:orders",
                            "last_updated": "2026-12-13T23:00:00Z",
                            "sla_seconds": 7200,
                        }
                    ],
                )
            )
        ],
        freshness=_Fresh(),
    )
    html = to_html(report)
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "Data freshness" in html and "Row counts" in html
