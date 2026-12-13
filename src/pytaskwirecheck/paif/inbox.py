"""The findings inbox: PAIF documents dropped by tools that run at any time.

Every tool in the family writes a copy of its PAIF document to
``PAIF_OUTPUT_DIR`` when that variable is set. Tools run on different
timelines (a CI job, a nightly schedule, a webhook, by hand), so the inbox
holds many documents per tool. Reading it means:

* the **latest** document per ``(tool, scope key)`` counts; older ones are
  superseded, because a newer run of the same tool over the same slice
  replaces its findings (this is also what lets findings *resolve*);
* a document older than ``max_age`` is **stale**: its findings still count
  (dropping them would hide problems), but a ``TASKWIRE.INBOX.STALE`` finding
  says that tool has not reported recently;
* an **expected** tool with no document at all is ``TASKWIRE.INBOX.MISSING``,
  so the gate cannot pass on evidence that never arrived;
* a file that cannot be read is skipped with a warning and reported as
  ``TASKWIRE.PAIF.INVALID``; the rest of the inbox still merges.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pytaskwirecheck.paif.model import (
    Document,
    Finding,
    PaifError,
    Resource,
    Trace,
    fingerprint,
    parse_time,
)

TOOL = "PyTaskWireCheck"


@dataclass
class InboxResult:
    documents: List[Document] = field(default_factory=list)
    paths: List[str] = field(default_factory=list)
    entries: List[Dict[str, Any]] = field(default_factory=list)
    unreadable: List[Tuple[str, str]] = field(default_factory=list)
    findings: List[Finding] = field(default_factory=list)


def _scope_key(doc: Document) -> str:
    return doc.scope.key if doc.scope is not None else "full"


def _subcommand(doc: Document) -> str:
    """The tool's command (``diff``, ``discover``, ``check``), from provenance."""
    if doc.provenance is None:
        return ""
    for arg in doc.provenance.command[1:]:
        if not arg.startswith("-"):
            return Path(arg).name if "/" in arg else arg
    return ""


def report_identity(doc: Document) -> Tuple[str, str, str]:
    """What a newer inbox report replaces: the same tool, command and scope.

    Two commands of one tool (PyAPICheck ``discover`` and ``diff``) answer
    different questions, so neither replaces the other's findings.
    """
    return (doc.tool, _subcommand(doc), _scope_key(doc))


def _finding(
    rule: str,
    severity: str,
    tool: str,
    message: str,
    *,
    evidence: Dict[str, Any],
    recommendation: str,
    discriminator: str,
    trace: Optional[Trace],
) -> Finding:
    from pytaskwirecheck import __version__

    rid = "pytaskwirecheck.tool:%s" % tool
    return Finding(
        tool=TOOL,
        tool_version=__version__,
        rule_id=rule,
        severity=severity,
        category="execution",
        resource=Resource(id=rid, type="pytaskwirecheck.tool", name=tool),
        message=message,
        fingerprint=fingerprint(TOOL, rule, rid, discriminator),
        evidence=evidence,
        recommendation=recommendation,
        correlation_id=trace.trace_id if trace else None,
        trace=trace,
    )


def _age(seconds: float) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return "%.1f%s" % (seconds / size, unit)
    return "%ds" % seconds


def read_inbox(
    directories: Sequence[str],
    *,
    max_age_seconds: Optional[int] = None,
    expect: Sequence[str] = (),
    now: Optional[_dt.datetime] = None,
    trace: Optional[Trace] = None,
) -> InboxResult:
    """Latest document per (tool, scope key) from one or more inbox directories."""
    from pytaskwirecheck.paif.report import load_document

    now = now or _dt.datetime.now(_dt.timezone.utc)
    result = InboxResult()
    latest: Dict[Tuple[str, str, str], Tuple[_dt.datetime, str, Document]] = {}
    superseded: Dict[Tuple[str, str, str], int] = {}
    for directory in directories:
        root = Path(directory)
        if not root.is_dir():
            result.unreadable.append(
                (
                    str(root),
                    "inbox directory does not exist (set PAIF_OUTPUT_DIR "
                    "for the tools and pass the same path here)",
                )
            )
            continue
        for path in sorted(root.glob("*.paif.json")):
            try:
                doc = load_document(str(path))
            except (PaifError, OSError, ValueError) as exc:
                result.unreadable.append((str(path), str(exc)))
                continue
            when = parse_time(doc.generated_at) or _dt.datetime.fromtimestamp(
                path.stat().st_mtime, _dt.timezone.utc
            )
            key = report_identity(doc)
            current = latest.get(key)
            if current is None or (when, str(path)) > (current[0], current[1]):
                if current is not None:
                    superseded[key] = superseded.get(key, 0) + 1
                latest[key] = (when, str(path), doc)
            else:
                superseded[key] = superseded.get(key, 0) + 1

    seen_tools = set()
    for (tool, command, scope_key), (when, doc_path, doc) in sorted(latest.items()):
        seen_tools.add(tool)
        age = max(0.0, (now - when).total_seconds())
        stale = max_age_seconds is not None and age > max_age_seconds
        result.documents.append(doc)
        result.paths.append(doc_path)
        result.entries.append(
            {
                "tool": tool,
                "command": command,
                "scope_key": scope_key,
                "path": doc_path,
                "generated_at": doc.generated_at,
                "age_seconds": int(age),
                "stale": stale,
                "superseded": superseded.get((tool, command, scope_key), 0),
                "findings": len(doc.findings),
            }
        )
        if stale:
            result.findings.append(
                _finding(
                    "TASKWIRE.INBOX.STALE",
                    "medium",
                    tool,
                    "%s %slast reported %s ago (scope %s), older than the allowed %s; "
                    "its findings are included but may be out of date"
                    % (
                        tool,
                        "%s " % command if command else "",
                        _age(age),
                        scope_key,
                        _age(max_age_seconds or 0),
                    ),
                    evidence={
                        "generated_at": doc.generated_at,
                        "age_seconds": int(age),
                        "max_age_seconds": max_age_seconds,
                        "scope_key": scope_key,
                        "command": command,
                        "path": doc_path,
                    },
                    recommendation="Run %s again (or check its schedule) so this "
                    "report reflects the current pipeline." % tool,
                    discriminator="%s|%s" % (command, scope_key)
                    if command
                    else scope_key,
                    trace=trace,
                )
            )
    for tool in sorted(set(expect) - seen_tools):
        result.findings.append(
            _finding(
                "TASKWIRE.INBOX.MISSING",
                "high",
                tool,
                "No report from %s in the inbox, so nothing it checks is covered"
                % tool,
                evidence={"inbox": list(directories)},
                recommendation="Run %s with PAIF_OUTPUT_DIR pointing at the inbox."
                % tool,
                discriminator="",
                trace=trace,
            )
        )
    return result
