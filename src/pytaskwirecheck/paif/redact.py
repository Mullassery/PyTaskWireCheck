"""Keep personal data out of assurance reports.

PAIF requires tools to report counts, column names and hashed subject
references rather than values. This module is the backstop: before a report is
written, posted or exported, every string in ``evidence`` and every message is
scanned for common personal-data shapes and the matches are replaced with a
typed placeholder. A redaction is counted, so a tool that leaks values is
visible in the report rather than silently cleaned.

Patterns are deliberately conservative (few false positives on identifiers
such as ``model.jaffle_shop.orders``). They are a safety net, not a classifier.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Mapping, Tuple

_PATTERNS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("email", re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")),
    ("card", re.compile(r"\b(?:\d[ \-]?){13,19}\b")),
    ("us_ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("phone", re.compile(r"(?<![\w.])\+\d[\d \-().]{7,}\d\b")),
    (
        "ipv4",
        re.compile(
            r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b"
        ),
    ),
    ("iban", re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")),
)


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = ord(ch) - 48
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def redact_text(text: str, counts: Dict[str, int]) -> str:
    for kind, pattern in _PATTERNS:

        def _sub(match: "re.Match[str]", kind: str = kind) -> str:
            value = match.group(0)
            if kind == "card":
                digits = re.sub(r"\D", "", value)
                if not 13 <= len(digits) <= 19 or not _luhn_ok(digits):
                    return value
            counts[kind] = counts.get(kind, 0) + 1
            return "[REDACTED:%s]" % kind

        text = pattern.sub(_sub, text)
    return text


def _redact(value: Any, counts: Dict[str, int]) -> Any:
    if isinstance(value, str):
        return redact_text(value, counts)
    if isinstance(value, Mapping):
        return {k: _redact(v, counts) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v, counts) for v in value]
    return value


def redact_report(report: Dict[str, Any]) -> Dict[str, int]:
    """Redact messages, evidence and recommendations in place; return counts."""
    counts: Dict[str, int] = {}
    for finding in report.get("findings", []):
        for key in ("message", "recommendation"):
            if isinstance(finding.get(key), str):
                finding[key] = redact_text(finding[key], counts)
        finding["evidence"] = _redact(finding.get("evidence", {}), counts)
    for entry in report.get("resolved", []) + report.get("not_evaluated", []):
        if isinstance(entry.get("message"), str):
            entry["message"] = redact_text(entry["message"], counts)
    return counts
