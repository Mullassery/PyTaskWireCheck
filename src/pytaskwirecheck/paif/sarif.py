"""Render a PAIF report as SARIF 2.1.0 (one SARIF run per tool)."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"

_LEVEL = {
    "critical": "error",
    "high": "error",
    "medium": "warning",
    "low": "note",
    "info": "note",
}
# GitHub code scanning reads this property to rank security-style alerts.
_SECURITY_SEVERITY = {
    "critical": "9.5",
    "high": "8.0",
    "medium": "5.5",
    "low": "3.0",
    "info": "0.0",
}


def to_sarif(report: Mapping[str, Any]) -> Dict[str, Any]:
    runs: Dict[str, Dict[str, Any]] = {}
    for finding in report["findings"]:
        tool = finding["tool"]
        run = runs.setdefault(
            tool["name"],
            {
                "tool": {
                    "driver": {
                        "name": tool["name"],
                        "version": tool["version"],
                        "informationUri": "https://github.com/Mullassery/%s"
                        % tool["name"],
                        "rules": [],
                    }
                },
                "results": [],
                "_rules": {},
            },
        )
        rules: Dict[str, int] = run["_rules"]
        if finding["rule_id"] not in rules:
            rules[finding["rule_id"]] = len(rules)
            run["tool"]["driver"]["rules"].append(
                {
                    "id": finding["rule_id"],
                    "properties": {
                        "category": finding["category"],
                        "security-severity": _SECURITY_SEVERITY[finding["severity"]],
                    },
                }
            )
        result: Dict[str, Any] = {
            "ruleId": finding["rule_id"],
            "ruleIndex": rules[finding["rule_id"]],
            "level": _LEVEL[finding["severity"]],
            "message": {"text": finding["message"]},
            "partialFingerprints": {"paif/v1": finding["fingerprint"]},
            "properties": {
                "paif.severity": finding["severity"],
                "paif.category": finding["category"],
                "paif.resource": finding["resource"]["id"],
            },
        }
        location = finding["resource"].get("location")
        if location:
            physical: Dict[str, Any] = {"artifactLocation": {"uri": location["path"]}}
            if location.get("line"):
                physical["region"] = {"startLine": location["line"]}
            result["locations"] = [{"physicalLocation": physical}]
        else:
            result["locations"] = [
                {
                    "logicalLocations": [
                        {"fullyQualifiedName": finding["resource"]["id"]}
                    ]
                }
            ]
        if finding.get("suppressed"):
            result["suppressions"] = [
                {
                    "kind": "external",
                    "justification": finding.get("suppression_reason") or "",
                }
            ]
        run["results"].append(result)

    out_runs: List[Dict[str, Any]] = []
    for name in sorted(runs):
        run = runs[name]
        del run["_rules"]
        out_runs.append(run)
    return {"$schema": SARIF_SCHEMA, "version": "2.1.0", "runs": out_runs}
