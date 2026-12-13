"""Render a PAIF report as one self-contained HTML page (no external assets)."""

from __future__ import annotations

import html
from typing import Any, Mapping

from pytaskwirecheck.paif.model import SEVERITIES

_CSS = """
body{font:14px/1.5 system-ui,sans-serif;margin:2rem auto;max-width:72rem;padding:0 1rem;color:#1f2328}
h1{font-size:1.4rem}h2{font-size:1.1rem;margin-top:2rem}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:.4rem .6rem;border-bottom:1px solid #d8dee4;vertical-align:top}
th{background:#f6f8fa}.sev{font-weight:600;text-transform:uppercase;font-size:.75rem}
.critical{color:#a40e26}.high{color:#bc4c00}.medium{color:#9a6700}.low{color:#0969da}.info{color:#57606a}
.muted{color:#57606a}.sup{opacity:.55}code{font-size:.85em}
"""


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def to_html(report: Mapping[str, Any]) -> str:
    summary = report["summary"]
    rows = []
    for f in report["findings"]:
        cls = "sup" if f.get("suppressed") else ""
        rows.append(
            "<tr class='%s'><td class='sev %s'>%s</td><td>%s</td><td><code>%s</code></td>"
            "<td><code>%s</code></td><td>%s%s</td></tr>"
            % (
                cls,
                _e(f["severity"]),
                _e(f["severity"]),
                _e(f["tool"]["name"]),
                _e(f["rule_id"]),
                _e(f["resource"]["id"]),
                _e(f["message"]),
                (
                    "<br><span class='muted'>%s</span>" % _e(f["recommendation"])
                    if f.get("recommendation")
                    else ""
                ),
            )
        )
    corr = "".join(
        "<tr><td><code>%s</code></td><td>%s</td><td class='sev %s'>%s</td><td>%d</td></tr>"
        % (
            _e(c["resource"]),
            _e(", ".join(c["tools"])),
            _e(c["highest_severity"]),
            _e(c["highest_severity"]),
            len(c["fingerprints"]),
        )
        for c in report["correlations"]
    )
    ranked = report.get("summary", {}).get("ranked_by") == "severity_then_blast_radius"
    prio = "".join(
        "<tr><td>%d</td><td class='sev %s'>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>"
        % (
            p["rank"],
            _e(p["severity"]),
            _e(p["severity"]),
            _e(p["tool"]),
            _e(p["rule_id"]),
            _e(p.get("why") or p["resource"]),
        )
        for p in report.get("priorities", [])[:25]
    )
    prio_html = (
        "<h2>Fix first</h2><p class='muted'>Severity, then how critical the resource is "
        "and how far a failure there reaches (PyBlastRadius).</p>"
        "<table><tr><th>#</th><th>Severity</th><th>Tool</th><th>Rule</th><th>Why</th></tr>%s</table>"
        % prio
        if ranked
        else ""
    )
    sources = "".join(
        "<tr><td>%s</td><td>%s</td><td>%d</td><td class='muted'>%s</td></tr>"
        % (_e(s["tool"]), _e(s["version"]), s["findings"], _e(s.get("path")))
        for s in report["sources"]
    )
    counts = " · ".join(
        "<span class='sev %s'>%s</span> %d" % (s, s, summary["by_severity"][s])
        for s in SEVERITIES
    )
    return (
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
        "<title>Pipeline assurance report</title><style>%s</style></head><body>"
        "<h1>Pipeline assurance report</h1>"
        "<p class='muted'>PAIF %s · generated %s · correlation %s</p>"
        "<p><strong>%d</strong> active finding(s), %d suppressed. %s</p>"
        "%s<h2>Cross-tool correlations</h2>%s"
        "<h2>Findings</h2><table><tr><th>Severity</th><th>Tool</th><th>Rule</th>"
        "<th>Resource</th><th>Message</th></tr>%s</table>"
        "<h2>Sources</h2><table><tr><th>Tool</th><th>Version</th><th>Findings</th>"
        "<th>File</th></tr>%s</table>%s</body></html>\n"
    ) % (
        _CSS,
        _e(report["paif_version"]),
        _e(report["generated_at"]),
        _e(report.get("correlation_id") or "none"),
        summary["total"],
        summary["suppressed"],
        counts,
        prio_html,
        (
            "<table><tr><th>Resource</th><th>Tools</th><th>Highest</th><th>Findings</th></tr>%s</table>"
            % corr
            if corr
            else "<p class='muted'>No resource was flagged by more than one tool.</p>"
        ),
        "".join(rows) or "<tr><td colspan='5' class='muted'>No findings.</td></tr>",
        sources,
        _extras(report),
    )


def _table(headers: Any, rows: Any) -> str:
    head = "".join("<th>%s</th>" % _e(h) for h in headers)
    body = "".join(
        "<tr>%s</tr>" % "".join("<td>%s</td>" % _e(c) for c in row) for row in rows
    )
    return "<table><tr>%s</tr>%s</table>" % (head, body)


def _extras(report: Mapping[str, Any]) -> str:
    """Freshness, counts, enforcement, privacy and lifecycle sections."""
    parts = []
    fresh = report.get("freshness") or {}
    if fresh.get("resources"):
        score = fresh.get("score")
        parts.append(
            "<h2>Data freshness</h2><p>Score <strong>%s</strong>%s · %d fresh, %d stale, %d expired, %d without SLA</p>"
            % (
                "n/a" if score is None else "%.1f" % score,
                ""
                if fresh.get("min_score") is None
                else " (minimum %.1f)" % fresh["min_score"],
                fresh.get("fresh", 0),
                fresh.get("stale", 0),
                fresh.get("expired", 0),
                fresh.get("no_sla", 0),
            )
        )
        parts.append(
            _table(
                [
                    "Resource",
                    "Status",
                    "Score",
                    "Age (s)",
                    "SLA (s)",
                    "Last data",
                    "Tools",
                ],
                [
                    [
                        r["resource"],
                        r["status"],
                        "" if r["score"] is None else r["score"],
                        r["age_seconds"],
                        "" if r["sla_seconds"] is None else r["sla_seconds"],
                        r["last_updated"],
                        ", ".join(r["tools"]),
                    ]
                    for r in fresh["resources"]
                ],
            )
        )
    counts = report.get("counts") or {}
    if counts.get("rules") or counts.get("observed"):
        parts.append("<h2>Row counts</h2>")
        if counts.get("rules"):
            parts.append(
                _table(
                    ["Rule", "State", "Target", "Adjusted", "Expected", "Compare"],
                    [
                        [
                            r["rule"],
                            r["state"],
                            r["target"],
                            r.get("adjusted", ""),
                            r.get("expected", ""),
                            r["compare"],
                        ]
                        for r in counts["rules"]
                    ],
                )
            )
        parts.append(
            _table(
                ["Resource", "Stage", "Count", "Tool", "Scope"],
                [
                    [c["resource"], c["stage"], c["count"], c["tool"], c["scope"]]
                    for c in counts.get("observed", [])
                ],
            )
        )
    enforcement = report.get("enforcement") or {}
    if enforcement.get("kinds"):
        parts.append(
            "<h2>Enforced checks: %s</h2>" % _e(", ".join(enforcement["kinds"]))
        )
        parts.append(
            _table(
                ["Check", "Resource", "State"],
                [
                    [r["kind"], r["resource"], r["state"]]
                    for r in enforcement.get("resources", [])
                ],
            )
        )
    erasure = [e for e in report.get("erasure_scope", []) if e]
    if erasure:
        parts.append("<h2>Personal data and erasure scope</h2>")
        parts.append(
            _table(
                ["Resource", "Categories", "Reaches downstream"],
                [
                    [
                        e["resource"],
                        ", ".join(e["categories"]),
                        ", ".join(e["reaches"]) or "-",
                    ]
                    for e in erasure
                ],
            )
        )
    lifecycle = report.get("resolved", []) + report.get("not_evaluated", [])
    if lifecycle:
        parts.append("<h2>Resolved and not re-evaluated</h2>")
        parts.append(
            _table(
                ["Status", "Tool", "Rule", "Resource", "First seen", "Last seen"],
                [
                    [
                        e["status"],
                        e["tool"],
                        e["rule_id"],
                        e["resource"],
                        e.get("first_seen", ""),
                        e.get("last_seen", ""),
                    ]
                    for e in lifecycle
                ],
            )
        )
    redactions = report.get("redactions") or {}
    if redactions:
        parts.append(
            "<p class='muted'>Redacted personal data from findings: %s</p>"
            % _e(", ".join("%s=%d" % kv for kv in sorted(redactions.items())))
        )
    return "".join(parts)
