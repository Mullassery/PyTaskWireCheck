"""Merge PAIF documents into one assurance report.

Merging is order-independent: the same set of documents gives the same report
whatever order they are read in, and whatever order the tools ran in. Findings
are de-duplicated by fingerprint, sorted by a total key, and linked across
tools by resource id rather than by when each tool ran.
"""

from __future__ import annotations

import datetime as _dt
import json
from dataclasses import replace
from pathlib import Path
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from pytaskwirecheck.paif.model import (
    PAIF_VERSION,
    SEVERITIES,
    SEVERITY_RANK,
    Document,
    Finding,
    PaifError,
    check_version,
    parse_document,
    severity_at_least,
    sort_findings,
)

PathLike = Union[str, Path]


def load_document(path: PathLike) -> Document:
    """Read and validate one PAIF document from disk."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise PaifError(
            "%s: cannot read PAIF document: %s" % (p, exc.strerror or exc)
        ) from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise PaifError("%s: not valid JSON: %s" % (p, exc)) from exc
    return parse_document(data, source=str(p))


# -- baselines --------------------------------------------------------------


def load_baseline(path: PathLike) -> Dict[str, str]:
    """Return ``{fingerprint: reason}`` from a PAIF baseline file.

    A baseline is ``{"paif_version": "1.0", "kind": "baseline",
    "suppressions": [{"fingerprint": ..., "reason": ...}]}``. A missing file is
    an error: silently ignoring a baseline would un-suppress everything.
    """
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PaifError(
            "%s: cannot read baseline: %s" % (p, exc.strerror or exc)
        ) from exc
    except ValueError as exc:
        raise PaifError("%s: baseline is not valid JSON: %s" % (p, exc)) from exc
    if not isinstance(data, Mapping) or data.get("kind") != "baseline":
        raise PaifError("%s: not a PAIF baseline (kind must be 'baseline')" % p)
    check_version(data.get("paif_version"), "%s.paif_version" % p)
    entries = data.get("suppressions")
    if not isinstance(entries, list):
        raise PaifError("%s.suppressions: expected a list" % p)
    out: Dict[str, str] = {}
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping) or not isinstance(
            entry.get("fingerprint"), str
        ):
            raise PaifError(
                "%s.suppressions[%d]: needs a 'fingerprint' string" % (p, index)
            )
        out[entry["fingerprint"]] = str(entry.get("reason") or "baseline")
    return out


def baseline_from_findings(findings: Iterable[Finding], reason: str) -> Dict[str, Any]:
    """Build a baseline that suppresses every given finding."""
    unique = {f.fingerprint: f for f in findings}
    return {
        "paif_version": PAIF_VERSION,
        "kind": "baseline",
        "suppressions": [
            {
                "fingerprint": fp,
                "rule_id": unique[fp].rule_id,
                "resource": unique[fp].resource.id,
                "tool": unique[fp].tool,
                "reason": reason,
            }
            for fp in sorted(unique)
        ],
    }


# -- report -----------------------------------------------------------------


#: The tool whose BLAST.IMPACT findings rank everyone else's.
_IMPACT_TOOL = "PyBlastRadius"
#: Relations through which a finding takes its resource's impact.
_INHERIT = ("same_as", "part_of")


def _resource_keys(finding: Finding) -> Set[str]:
    return {finding.resource.id, *finding.related_ids}


def _correlate(findings: Sequence[Finding]) -> List[Dict[str, Any]]:
    """Group findings from two or more tools that touch the same resource.

    A finding touches its own resource and every id in ``related_resources``.
    This is what lets a data-quality failure on ``dataset:stg_payments`` line
    up with a dbt blast-radius finding whose related resources name the same
    dataset, without either tool knowing about the other.
    """
    by_key: Dict[str, List[Finding]] = {}
    for finding in findings:
        if finding.tool == _IMPACT_TOOL:
            # PyBlastRadius reports on every node it knows; its impact ranks
            # findings (see priorities) instead of counting as a second tool.
            continue
        for key in _resource_keys(finding):
            by_key.setdefault(key, []).append(finding)
    groups = []
    for key in sorted(by_key):
        members = by_key[key]
        tools = sorted({f.tool for f in members})
        if len(tools) < 2:
            continue
        worst = max(members, key=lambda f: SEVERITY_RANK[f.severity]).severity
        groups.append(
            {
                "resource": key,
                "tools": tools,
                "highest_severity": worst,
                "fingerprints": sorted({f.fingerprint for f in members}),
            }
        )
    return groups


def _impact_map(findings: Sequence[Finding]) -> Dict[str, Dict[str, Any]]:
    """Impact per resource id, from PyBlastRadius's BLAST.IMPACT findings.

    Each impact covers its resource and every ``same_as`` name of it, so
    ``dbt.model:orders`` gets the impact PyBlastRadius reported for
    ``dataset:orders``.
    """
    impacts: Dict[str, Dict[str, Any]] = {}
    for f in findings:
        if f.tool != _IMPACT_TOOL or f.rule_id != "BLAST.IMPACT":
            continue
        ev = f.evidence or {}
        entry = {
            "resource": f.resource.id,
            "criticality": float(ev.get("criticality") or 0.0),
            "blast_radius": float(ev.get("blast_radius_score") or 0.0),
            "reaches": int(ev.get("total_impacted") or 0),
            # Nodes for which this resource is the only input.
            "sole_input_of": len(ev.get("sole_input_of") or []),
            "reached": [
                r.resource for r in f.related_resources if r.relation == "downstream"
            ][:10],
        }
        names = {f.resource.id, *(str(x) for x in ev.get("resources") or [])}
        names.update(r.resource for r in f.related_resources if r.relation == "same_as")
        for name in names:
            impacts[name] = entry
    return impacts


def _prioritize(findings: Sequence[Finding]) -> Tuple[List[Dict[str, Any]], str]:
    """Active findings in fix-first order.

    With PyBlastRadius's impact in the run, a finding ranks by severity, then
    by how critical its resource is (its own, a ``same_as`` name's, or the
    resource it is ``part_of``), then by how far a failure there reaches.
    Severity is never changed: an info finding on a hub still ranks below a
    high finding on a leaf. Without impact the order is severity alone.
    """
    impacts = _impact_map(findings)
    rows: List[Tuple[Tuple[Any, ...], Dict[str, Any]]] = []
    for f in findings:
        if f.tool == _IMPACT_TOOL:
            continue
        candidates = [f.resource.id] + [
            r.resource for r in f.related_resources if r.relation in _INHERIT
        ]
        impact = next((impacts[c] for c in candidates if c in impacts), None)
        row: Dict[str, Any] = {
            "fingerprint": f.fingerprint,
            "tool": f.tool,
            "rule_id": f.rule_id,
            "severity": f.severity,
            "resource": f.resource.id,
            "impact": impact,
        }
        if impact:
            where = (
                impact["resource"]
                if impact["resource"] == f.resource.id
                else "%s (via %s)" % (f.resource.id, impact["resource"])
            )
            row["why"] = (
                "%s on %s: a failure there reaches %d node(s)%s (criticality %.0f%%)"
                % (
                    f.severity,
                    where,
                    impact["reaches"],
                    (
                        ", the only input of %d of them" % impact["sole_input_of"]
                        if impact["sole_input_of"]
                        else ""
                    ),
                    impact["criticality"] * 100,
                )
            )
        key = (
            -SEVERITY_RANK[f.severity],
            -(impact["criticality"] if impact else -1.0),
            -(impact["reaches"] if impact else -1),
            f.tool,
            f.rule_id,
            f.resource.id,
        )
        rows.append((key, row))
    rows.sort(key=lambda kv: kv[0])
    ranked = []
    for rank, (_, row) in enumerate(rows, start=1):
        row["rank"] = rank
        ranked.append(row)
    return ranked, ("severity_then_blast_radius" if impacts else "severity")


def _erasure_scope(findings: Sequence[Finding]) -> List[Dict[str, Any]]:
    """Resources holding personal data and everything lineage says they feed.

    Lineage edges come from every tool's ``related_resources`` (downstream,
    exposure, same_as), so the scope spans tools: a dbt model flagged as PII
    whose blast radius names a dashboard puts that dashboard in scope.
    """
    personal: Dict[str, Set[str]] = {}
    edges: Dict[str, Set[str]] = {}
    for f in findings:
        if f.privacy is not None and f.privacy.personal_data:
            personal.setdefault(f.resource.id, set()).update(f.privacy.categories)
        for rel in f.related_resources:
            if rel.relation in ("downstream", "exposure", "contains"):
                edges.setdefault(f.resource.id, set()).add(rel.resource)
            elif rel.relation == "upstream":
                edges.setdefault(rel.resource, set()).add(f.resource.id)
            elif rel.relation == "same_as":
                edges.setdefault(f.resource.id, set()).add(rel.resource)
                edges.setdefault(rel.resource, set()).add(f.resource.id)
    out = []
    for origin in sorted(personal):
        seen: Set[str] = set()
        stack = [origin]
        while stack:
            node = stack.pop()
            for nxt in edges.get(node, ()):
                if nxt not in seen and nxt != origin:
                    seen.add(nxt)
                    stack.append(nxt)
        out.append(
            {
                "resource": origin,
                "categories": sorted(personal[origin]),
                "reaches": sorted(seen),
            }
        )
    return out


DATA_RESOURCE_TYPES = (
    "dataset",
    "table",
    "stream",
    "dbt.model",
    "dbt.snapshot",
    "dbt.source",
)


def _is_data(resource_id: str) -> bool:
    return resource_id.split(":", 1)[0] in DATA_RESOURCE_TYPES


def _enforce(
    docs: Sequence[Document], findings: Sequence[Finding], kinds: Sequence[str]
) -> Tuple[List[Finding], List[Dict[str, Any]]]:
    """Findings for data resources missing (or failing) a required check kind.

    The universe is every data resource any tool mentioned: in a finding, its
    lineage, or a check. ``same_as`` links merge identities, so a datatypes
    check on ``dataset:orders`` covers ``dbt.model:shop.orders`` when a tool
    said the two are the same.
    """
    from pytaskwirecheck import __version__
    from pytaskwirecheck.paif.model import Resource, Trace, fingerprint

    parent: Dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    universe: Set[str] = set()
    for f in findings:
        for rid in (f.resource.id, *f.related_ids):
            if _is_data(rid):
                universe.add(rid)
        for rel in f.related_resources:
            if rel.relation == "same_as":
                union(f.resource.id, rel.resource)
    checks = [c for d in docs for c in d.checks]
    for c in checks:
        if _is_data(c.resource):
            universe.add(c.resource)

    trace = next(
        (d.trace for d in docs if d.tool == "PyTaskWireCheck" and d.trace), None
    )
    out: List[Finding] = []
    table: List[Dict[str, Any]] = []
    for kind in kinds:
        results: Dict[str, List[bool]] = {}
        for c in checks:
            if c.kind == kind:
                results.setdefault(find(c.resource), []).append(c.passed)
        # One verdict per identity: ids linked by same_as are one resource.
        groups: Dict[str, List[str]] = {}
        for rid in sorted(universe):
            groups.setdefault(find(rid), []).append(rid)
        for root, members in sorted(groups.items()):
            got = results.get(root)
            state = "unchecked" if not got else ("passed" if all(got) else "failed")
            rid = next((m for m in members if m.startswith("dataset:")), members[0])
            table.append(
                {"kind": kind, "resource": rid, "aliases": members, "state": state}
            )
            if state == "passed":
                continue
            rule = "TASKWIRE.ENFORCE.%s" % (
                "UNCHECKED" if state == "unchecked" else "FAILED"
            )
            out.append(
                Finding(
                    tool="PyTaskWireCheck",
                    tool_version=__version__,
                    rule_id=rule,
                    severity="high",
                    category="data_quality" if kind != "consent" else "consent",
                    resource=Resource(id=rid, type=rid.split(":", 1)[0]),
                    message=(
                        "No tool ran a required '%s' check on %s" % (kind, rid)
                        if state == "unchecked"
                        else "Required '%s' check failed on %s" % (kind, rid)
                    ),
                    fingerprint=fingerprint("PyTaskWireCheck", rule, rid, kind),
                    evidence={"kind": kind, "state": state, "aliases": members},
                    recommendation=(
                        "Add a tool task that checks %s for this resource" % kind
                        if state == "unchecked"
                        else "Fix the failing %s check reported by the tool" % kind
                    ),
                    trace=Trace(trace.trace_id, trace.span_id) if trace else None,
                    correlation_id=trace.trace_id if trace else None,
                )
            )
    return out, table


def _reconcile_counts(
    docs: Sequence[Document], rules: Sequence[Any]
) -> Tuple[List[Finding], List[Dict[str, Any]]]:
    """Check row counts: tools must agree, and every count rule must hold.

    Counts are keyed by ``(ref, scope key)``. Two tools reporting different
    counts for the same ref and scope is a ``TASKWIRE.COUNT.CONFLICT``; a rule
    whose refs have no count is ``TASKWIRE.COUNT.MISSING``; a rule that does
    not hold is ``TASKWIRE.COUNT.MISMATCH``.
    """
    from pytaskwirecheck import __version__
    from pytaskwirecheck.paif.model import Resource, Trace, fingerprint

    trace = next(
        (d.trace for d in docs if d.tool == "PyTaskWireCheck" and d.trace), None
    )
    observed: Dict[str, Dict[str, int]] = {}
    for d in docs:
        key = d.scope.key if d.scope else "full"
        for c in d.counts:
            ref = c.ref if key == "full" else "%s@%s" % (c.ref, key)
            observed.setdefault(ref, {})[d.tool] = c.count

    def make(
        rule_id: str,
        severity: str,
        ref: str,
        message: str,
        evidence: Dict[str, Any],
        why: str,
    ) -> Finding:
        rid = ref.split("#", 1)[0].split("@", 1)[0]
        return Finding(
            tool="PyTaskWireCheck",
            tool_version=__version__,
            rule_id=rule_id,
            severity=severity,
            category="data_quality",
            resource=Resource(id=rid, type=rid.split(":", 1)[0]),
            message=message,
            fingerprint=fingerprint("PyTaskWireCheck", rule_id, rid, why),
            evidence=evidence,
            recommendation=(
                "Compare the counts in the cited documents and fix the stage "
                "that lost or added rows."
            ),
            trace=Trace(trace.trace_id, trace.span_id) if trace else None,
            correlation_id=trace.trace_id if trace else None,
        )

    out: List[Finding] = []
    results: List[Dict[str, Any]] = []
    for ref, by_tool in sorted(observed.items()):
        if len(set(by_tool.values())) > 1:
            out.append(
                make(
                    "TASKWIRE.COUNT.CONFLICT",
                    "critical",
                    ref,
                    "Tools disagree on the row count of %s: %s"
                    % (ref, ", ".join("%s=%d" % kv for kv in sorted(by_tool.items()))),
                    {"ref": ref, "counts": dict(sorted(by_tool.items()))},
                    "conflict:" + ref,
                )
            )

    def value(ref: str) -> Optional[int]:
        got = observed.get(ref)
        if not got:
            return None
        return min(got.values())  # conflicts are reported above; be conservative

    for rule in rules:
        refs = [rule.target, *rule.minus] + ([rule.source] if rule.source else [])
        missing = [r for r in refs if value(r) is None]
        entry: Dict[str, Any] = {
            "rule": rule.name,
            "target": rule.target,
            "compare": rule.compare,
        }
        if missing:
            entry["state"] = "missing"
            entry["missing"] = missing
            results.append(entry)
            out.append(
                make(
                    "TASKWIRE.COUNT.MISSING",
                    "high",
                    rule.target,
                    "Count rule '%s' cannot be checked: no count for %s"
                    % (rule.name, ", ".join(missing)),
                    {"rule": rule.name, "missing": missing},
                    "missing:" + rule.name,
                )
            )
            continue
        target = value(rule.target) or 0
        adjusted = target + sum(value(r) or 0 for r in rule.minus)
        expected = rule.expected if rule.expected is not None else value(rule.source)
        assert expected is not None
        if rule.compare == "equal":
            ok = adjusted == expected
        elif rule.compare == "target_le_source":
            ok = adjusted <= expected
        elif rule.compare == "target_ge_source":
            ok = adjusted >= expected
        else:  # within
            ok = abs(adjusted - expected) <= rule.tolerance * max(expected, 1)
        entry.update(
            {
                "state": "passed" if ok else "mismatch",
                "target_count": target,
                "adjusted": adjusted,
                "expected": expected,
                "source": rule.source,
                "minus": list(rule.minus),
                "tolerance": rule.tolerance,
            }
        )
        results.append(entry)
        if not ok:
            out.append(
                make(
                    "TASKWIRE.COUNT.MISMATCH",
                    rule.severity,
                    rule.target,
                    "Count rule '%s' failed: %s has %d (%d adjusted), expected %s %d"
                    % (
                        rule.name,
                        rule.target,
                        target,
                        adjusted,
                        {
                            "equal": "=",
                            "target_le_source": "<=",
                            "target_ge_source": ">=",
                            "within": "~",
                        }[rule.compare],
                        expected,
                    ),
                    {k: v for k, v in entry.items() if k != "state"},
                    "mismatch:" + rule.name,
                )
            )
    return out, results


def _score_freshness(
    docs: Sequence[Document], settings: Any, stamp: str
) -> Tuple[List[Finding], Dict[str, Any]]:
    """Per-resource freshness score, overall score and stale/expired findings.

    The SLA comes from configuration first (per resource, then the default),
    then from the tool. The newest ``last_updated`` any tool saw wins, since
    data that one tool saw arrive has arrived. Without an SLA a resource is
    listed with its age but not scored.
    """
    from pytaskwirecheck import __version__
    from pytaskwirecheck.paif.model import (
        Resource,
        Trace,
        fingerprint,
        freshness_score,
        parse_time,
    )

    trace = next(
        (d.trace for d in docs if d.tool == "PyTaskWireCheck" and d.trace), None
    )
    latest: Dict[str, Tuple[_dt.datetime, _dt.datetime, Optional[int], List[str]]] = {}
    for d in docs:
        for fr in d.freshness:
            last = parse_time(fr.last_updated)
            observed = (
                parse_time(fr.observed_at)
                or parse_time(d.generated_at)
                or parse_time(stamp)
            )
            if last is None or observed is None:
                raise PaifError(
                    "%s: freshness times must be ISO-8601 (from %s)"
                    % (fr.resource, d.tool)
                )
            prev = latest.get(fr.resource)
            tools = (prev[3] if prev else []) + [d.tool]
            if prev is None or last > prev[0]:
                latest[fr.resource] = (last, observed, fr.sla_seconds, tools)
            else:
                latest[fr.resource] = (
                    prev[0],
                    max(prev[1], observed),
                    prev[2] or fr.sla_seconds,
                    tools,
                )

    slas = dict(getattr(settings, "slas", {}) or {})
    default = getattr(settings, "default_sla_seconds", None)
    min_score = getattr(settings, "min_score", None)
    resources = []
    out: List[Finding] = []
    for rid in sorted(latest):
        last, observed, tool_sla, tools = latest[rid]
        age = max(0.0, (observed - last).total_seconds())
        sla = slas.get(rid, default if default is not None else tool_sla)
        entry: Dict[str, Any] = {
            "resource": rid,
            "last_updated": last.isoformat().replace("+00:00", "Z"),
            "observed_at": observed.isoformat().replace("+00:00", "Z"),
            "age_seconds": int(age),
            "sla_seconds": sla,
            "tools": sorted(set(tools)),
        }
        if sla is None:
            entry.update({"score": None, "status": "no_sla"})
            resources.append(entry)
            continue
        score = freshness_score(age, sla)
        status = "fresh" if age <= sla else ("stale" if score > 0 else "expired")
        entry.update({"score": score, "status": status})
        resources.append(entry)
        if status != "fresh":
            rule = "TASKWIRE.FRESHNESS.%s" % status.upper()
            out.append(
                Finding(
                    tool="PyTaskWireCheck",
                    tool_version=__version__,
                    rule_id=rule,
                    severity="high" if status == "expired" else "medium",
                    category="freshness",
                    resource=Resource(id=rid, type=rid.split(":", 1)[0]),
                    message="%s is %s: last data %s ago, SLA %s (score %.1f)"
                    % (rid, status, _human(age), _human(sla), score),
                    fingerprint=fingerprint("PyTaskWireCheck", rule, rid, ""),
                    evidence={k: v for k, v in entry.items() if k != "tools"},
                    recommendation="Check the upstream load or its schedule.",
                    trace=Trace(trace.trace_id, trace.span_id) if trace else None,
                    correlation_id=trace.trace_id if trace else None,
                )
            )
    scored = [r["score"] for r in resources if r["score"] is not None]
    overall = min(scored) if scored else None
    if min_score is not None and overall is not None and overall < min_score:
        worst = min(
            (r for r in resources if r["score"] is not None), key=lambda r: r["score"]
        )
        out.append(
            Finding(
                tool="PyTaskWireCheck",
                tool_version=__version__,
                rule_id="TASKWIRE.FRESHNESS.BELOW_MIN",
                severity="high",
                category="freshness",
                resource=Resource(
                    id=worst["resource"], type=worst["resource"].split(":", 1)[0]
                ),
                message="Freshness score %.1f is below the minimum %.1f (worst: %s)"
                % (overall, min_score, worst["resource"]),
                fingerprint=fingerprint(
                    "PyTaskWireCheck", "TASKWIRE.FRESHNESS.BELOW_MIN", "freshness", ""
                ),
                evidence={
                    "score": overall,
                    "min_score": min_score,
                    "worst": worst["resource"],
                },
                recommendation="Restore the stalest feeds first.",
                trace=Trace(trace.trace_id, trace.span_id) if trace else None,
                correlation_id=trace.trace_id if trace else None,
            )
        )
    summary = {
        "score": overall,
        "min_score": min_score,
        "scored": len(scored),
        "fresh": sum(1 for r in resources if r["status"] == "fresh"),
        "stale": sum(1 for r in resources if r["status"] == "stale"),
        "expired": sum(1 for r in resources if r["status"] == "expired"),
        "no_sla": sum(1 for r in resources if r["status"] == "no_sla"),
        "resources": resources,
    }
    return out, summary


def _human(seconds: float) -> str:
    """``95`` -> ``1m35s``; ``7500`` -> ``2h5m``; ``90000`` -> ``1d1h``."""
    seconds = int(seconds)
    parts: List[str] = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if seconds >= size or (unit == "s" and not parts):
            parts.append("%d%s" % (seconds // size, unit))
            seconds %= size
        if len(parts) == 2:
            break
    return "".join(parts)


def build_report(
    documents: Iterable[Document],
    *,
    correlation_id: Optional[str] = None,
    baseline: Optional[Mapping[str, str]] = None,
    generated_at: Optional[str] = None,
    history: Optional["History"] = None,
    trace: Optional[Mapping[str, Any]] = None,
    run: Optional[Mapping[str, Any]] = None,
    enforce: Sequence[str] = (),
    count_rules: Sequence[Any] = (),
    freshness: Any = None,
) -> Dict[str, Any]:
    """Merge documents into a report dict (see ``schemas/paif-report-1.0.schema.json``).

    ``history`` adds ``status``/``first_seen`` to each finding and lists the
    findings that disappeared since the previous report as ``resolved``.
    """
    docs = sorted(documents, key=lambda d: (d.tool, d.source or "", d.generated_at))
    baseline = baseline or {}
    stamp = generated_at or _now()

    merged: Dict[str, Finding] = {}
    for doc in docs:
        for finding in doc.findings:
            # Same fingerprint from two documents is the same problem; keep
            # the more severe copy so a duplicate can never hide severity.
            current = merged.get(finding.fingerprint)
            if (
                current is None
                or SEVERITY_RANK[finding.severity] > SEVERITY_RANK[current.severity]
            ):
                merged[finding.fingerprint] = finding

    enforcement: List[Dict[str, Any]] = []
    if enforce:
        extra, enforcement = _enforce(docs, list(merged.values()), enforce)
        for finding in extra:
            merged.setdefault(finding.fingerprint, finding)

    extra_fresh, fresh_summary = _score_freshness(docs, freshness, stamp)
    for finding in extra_fresh:
        merged.setdefault(finding.fingerprint, finding)
    extra_counts, count_results = _reconcile_counts(docs, count_rules)
    for finding in extra_counts:
        merged.setdefault(finding.fingerprint, finding)

    findings: List[Finding] = []
    for finding in sort_findings(list(merged.values())):
        reason = baseline.get(finding.fingerprint)
        if reason is not None:
            finding = replace(finding, suppressed=True, suppression_reason=reason)
        if history is not None:
            first = history.first_seen.get(finding.fingerprint)
            finding = replace(
                finding,
                status="recurring" if first else "new",
                first_seen=first or stamp,
            )
        findings.append(finding)

    active = [f for f in findings if not f.suppressed]
    by_severity = {s: sum(1 for f in active if f.severity == s) for s in SEVERITIES}
    by_tool: Dict[str, int] = {}
    for f in active:
        by_tool[f.tool] = by_tool.get(f.tool, 0) + 1

    active_fps = {f.fingerprint for f in active}
    # (tool, scope key) pairs this report actually evaluated. A finding from
    # an earlier report is only resolved if its tool looked at its scope
    # again; an incremental run over a different partition, or a tool that
    # did not run this time, says nothing about it.
    evaluated = {(d.tool, (d.scope.key if d.scope else "full")) for d in docs}
    resolved: List[Dict[str, Any]] = []
    carried: List[Dict[str, Any]] = []
    if history is not None:
        for fp, entry in sorted(history.last_active.items()):
            if fp in active_fps or fp in baseline:
                continue
            if (entry["tool"], entry.get("scope_key", "full")) in evaluated:
                resolved.append(dict(entry, status="resolved"))
            else:
                carried.append(dict(entry, status="not_evaluated"))

    priorities, ranked_by = _prioritize(active)

    report: Dict[str, Any] = {
        "paif_version": PAIF_VERSION,
        "kind": "report",
        "generated_at": stamp,
        "correlation_id": correlation_id,
        "sources": [
            {
                "tool": doc.tool,
                "version": doc.tool_version,
                "rule_set_version": doc.rule_set_version,
                "path": doc.source,
                "generated_at": doc.generated_at,
                "correlation_id": doc.correlation_id,
                "findings": len(doc.findings),
                "trace": doc.trace.to_dict() if doc.trace else None,
                "provenance": doc.provenance.to_dict() if doc.provenance else None,
            }
            for doc in docs
        ],
        "summary": {
            "total": len(active),
            "suppressed": len(findings) - len(active),
            "by_severity": by_severity,
            "by_tool": dict(sorted(by_tool.items())),
            "new": sum(1 for f in active if f.status == "new"),
            "resolved": len(resolved),
            "not_evaluated": len(carried),
            "freshness_score": fresh_summary["score"],
            "provisional": sum(
                1 for f in active if f.scope is not None and f.scope.provisional
            ),
            "ranked_by": ranked_by,
        },
        "priorities": priorities,
        "correlations": _correlate(active),
        "erasure_scope": _erasure_scope(findings),
        "checks": sorted(
            (dict(c.to_dict(), tool=d.tool) for d in docs for c in d.checks),
            key=lambda c: (c["kind"], c["resource"], c["tool"]),
        ),
        "enforcement": {"kinds": list(enforce), "resources": enforcement},
        "freshness": fresh_summary,
        "counts": {
            "observed": sorted(
                (
                    dict(
                        c.to_dict(),
                        tool=d.tool,
                        scope=d.scope.key if d.scope else "full",
                    )
                    for d in docs
                    for c in d.counts
                ),
                key=lambda c: (c["resource"], c["stage"], c["tool"]),
            ),
            "rules": count_results,
        },
        "findings": [f.to_dict() for f in findings],
        "resolved": resolved,
        "not_evaluated": carried,
        "scopes": sorted(
            (
                {
                    "tool": d.tool,
                    **(
                        d.scope.to_dict()
                        if d.scope
                        else {"mode": "batch", "key": "full"}
                    ),
                }
                for d in docs
            ),
            key=lambda s: (s["tool"], s["key"]),
        ),
    }
    if trace is not None:
        report["trace"] = dict(trace)
    if run is not None:
        report["run"] = dict(run)
    return report


# -- history ----------------------------------------------------------------


class History:
    """What earlier reports saw, read from an archive directory.

    ``first_seen`` maps every fingerprint ever reported to the first report
    time; ``last_active`` holds the previous report's active findings, so the
    next report can say which ones were resolved.
    """

    INDEX = "index.json"

    def __init__(self, directory: PathLike) -> None:
        self.directory = Path(directory)
        self.first_seen: Dict[str, str] = {}
        self.last_active: Dict[str, Dict[str, Any]] = {}
        index = self.directory / self.INDEX
        if index.is_file():
            try:
                data = json.loads(index.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise PaifError(
                    "%s: unreadable history index: %s" % (index, exc)
                ) from exc
            if not isinstance(data, Mapping):
                raise PaifError("%s: history index must be an object" % index)
            self.first_seen = dict(data.get("first_seen", {}))
            self.last_active = dict(data.get("last_active", {}))

    def record(self, report: Mapping[str, Any], *, keep: int = 50) -> Path:
        """Archive ``report`` and update the index. Returns the archived path.

        Findings the report could not evaluate stay open in ``last_active``.
        """
        self.directory.mkdir(parents=True, exist_ok=True)
        stamp = str(report["generated_at"]).replace(":", "").replace("-", "")
        name = "report-%s-%s.json" % (
            stamp,
            (report.get("correlation_id") or "none")[:12],
        )
        path = self.directory / name
        _atomic_write(path, json.dumps(report, indent=2, sort_keys=True) + "\n")
        for f in report["findings"]:
            self.first_seen.setdefault(
                f["fingerprint"], f.get("first_seen") or report["generated_at"]
            )
        self.last_active = {
            f["fingerprint"]: {
                "fingerprint": f["fingerprint"],
                "tool": f["tool"]["name"],
                "rule_id": f["rule_id"],
                "severity": f["severity"],
                "resource": f["resource"]["id"],
                "message": f["message"],
                "first_seen": self.first_seen.get(f["fingerprint"]),
                "last_seen": report["generated_at"],
                "scope_key": (f.get("scope") or {}).get("key", "full"),
            }
            for f in report["findings"]
            if not f.get("suppressed")
        }
        for entry in report.get("not_evaluated", []):
            kept = {k: v for k, v in entry.items() if k != "status"}
            self.last_active.setdefault(entry["fingerprint"], kept)
        index = {
            "paif_version": PAIF_VERSION,
            "kind": "history",
            "first_seen": dict(sorted(self.first_seen.items())),
            "last_active": self.last_active,
        }
        _atomic_write(
            self.directory / self.INDEX,
            json.dumps(index, indent=2, sort_keys=True) + "\n",
        )
        archived = sorted(self.directory.glob("report-*.json"))
        for old in archived[: max(0, len(archived) - keep)]:
            old.unlink()
        return path

    def reports(self) -> List[Path]:
        return sorted(self.directory.glob("report-*.json"))


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def gate(
    report: Mapping[str, Any], fail_on: Optional[str], *, final_only: bool = False
) -> Tuple[bool, int]:
    """Return ``(passed, count)`` for findings at or above ``fail_on``.

    ``fail_on=None`` never fails. Suppressed findings never count; with
    ``final_only``, neither do provisional ones (windows late data can still
    change).
    """
    if fail_on is None:
        return True, 0
    if fail_on not in SEVERITIES:
        raise PaifError("fail_on must be one of %s" % ", ".join(SEVERITIES))
    count = sum(
        1
        for f in report["findings"]
        if not f.get("suppressed")
        and severity_at_least(f["severity"], fail_on)
        and not (final_only and (f.get("scope") or {}).get("provisional"))
    )
    return count == 0, count


def _now() -> str:
    return (
        _dt.datetime.now(_dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
