"""PAIF 1.0 data model, validation and fingerprints.

PAIF (Pipeline Assurance Interchange Format) is the contract the data-pipeline
tools in this family use to exchange findings. Each tool writes a *document*
(one run of one tool); PyTaskWireCheck merges documents into a *report*.

The validator is hand-written so this module keeps PyTaskWireCheck's
zero-dependency promise. ``schemas/paif-1.0.schema.json`` is the normative,
machine-readable form of the same rules, and the test suite checks that the
two agree.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import re
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

PAIF_VERSION = "1.0"
SUPPORTED_MAJOR = 1

SEVERITIES: Tuple[str, ...] = ("critical", "high", "medium", "low", "info")
SEVERITY_RANK: Dict[str, int] = {
    name: rank for rank, name in enumerate(reversed(SEVERITIES))
}

CATEGORIES: Tuple[str, ...] = (
    "orchestration",
    "deployment_risk",
    "test_reliability",
    "test_coverage",
    "blast_radius",
    "data_quality",
    "data_drift",
    "performance",
    "cost",
    "security",
    "supply_chain",
    "execution",
    "configuration",
    "freshness",
    "late_data",
    "schema_evolution",
    "scd_integrity",
    "idempotency",
    "privacy",
    "consent",
    "dsr",
    "retention",
)

CHECK_KINDS: Tuple[str, ...] = (
    "datatypes",
    "nullability",
    "uniqueness",
    "freshness",
    "consent",
    "pii",
    "late_data",
    "scd_integrity",
    "counts",
)

COUNT_STAGES: Tuple[str, ...] = (
    "input",
    "output",
    "rejected",
    "deduplicated",
    "dropped_late",
    "late",
    "updated",
    "deleted",
)

SCOPE_MODES: Tuple[str, ...] = ("batch", "snapshot", "incremental", "streaming")

RELATIONS: Tuple[str, ...] = (
    "upstream",
    "downstream",
    "exposure",
    "same_as",
    "contains",
    "part_of",
)

_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_FINGERPRINT_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_RULE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")
_RESOURCE_ID_RE = re.compile(r"^[a-z][a-z0-9_.\-]*:.+$")


class PaifError(ValueError):
    """A PAIF document or report failed validation."""


def fingerprint(
    tool: str, rule_id: str, resource_id: str, discriminator: str = ""
) -> str:
    """Return the PAIF 1.0 fingerprint for a finding.

    The inputs are joined with the ASCII unit separator so no two different
    tuples can produce the same pre-image. ``discriminator`` separates two
    findings of one rule on one resource (a column name, a check name); it must
    be stable across runs, so never put counts or timestamps in it.
    """
    parts = (tool, rule_id, resource_id, discriminator)
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return "sha256:" + digest


def severity_at_least(severity: str, threshold: str) -> bool:
    return SEVERITY_RANK[severity] >= SEVERITY_RANK[threshold]


@dataclass(frozen=True)
class Resource:
    id: str
    type: str
    name: str = ""
    path: Optional[str] = None
    line: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"id": self.id, "type": self.type}
        if self.name:
            out["name"] = self.name
        if self.path is not None:
            location: Dict[str, Any] = {"path": self.path}
            if self.line is not None:
                location["line"] = self.line
            out["location"] = location
        return out


@dataclass(frozen=True)
class Relation:
    """A typed lineage link from a finding's resource to another resource."""

    resource: str
    relation: str = "same_as"
    distance: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"id": self.resource, "relation": self.relation}
        if self.distance is not None:
            out["distance"] = self.distance
        return out


@dataclass(frozen=True)
class Scope:
    """Which slice of data a document or finding judged.

    ``key`` identifies the slice for history: a finding is only *resolved*
    when the same tool re-evaluates the same key. Batch and snapshot runs
    default to the key ``"full"``; incremental and streaming runs default to a
    key built from the partition (never from the window, which moves).
    """

    mode: str = "batch"
    window_start: Optional[str] = None
    window_end: Optional[str] = None
    watermark: Optional[str] = None
    partition: Mapping[str, str] = field(default_factory=dict)
    offsets: Tuple[Mapping[str, Any], ...] = ()
    key: str = "full"
    allowed_lateness_seconds: Optional[int] = None

    @property
    def windowed(self) -> bool:
        return self.mode in ("incremental", "streaming")

    @property
    def provisional(self) -> bool:
        """True while late events may still change this window's result.

        A window is final once the watermark has passed its end plus the
        allowed lateness. Without a window end or a watermark nothing is
        known about finality, so the result is treated as final.
        """
        if not self.window_end or not self.watermark:
            return False
        end = parse_time(self.window_end)
        mark = parse_time(self.watermark)
        if end is None or mark is None:
            return False
        lateness = self.allowed_lateness_seconds or 0
        return mark.timestamp() < end.timestamp() + lateness

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"mode": self.mode, "key": self.key}
        if self.window_start or self.window_end:
            out["window"] = {"start": self.window_start, "end": self.window_end}
        if self.watermark:
            out["watermark"] = self.watermark
        if self.partition:
            out["partition"] = dict(self.partition)
        if self.offsets:
            out["offsets"] = [dict(o) for o in self.offsets]
        if self.allowed_lateness_seconds is not None:
            out["allowed_lateness_seconds"] = self.allowed_lateness_seconds
        if self.provisional:
            out["provisional"] = True
        return out


@dataclass(frozen=True)
class Privacy:
    """Personal-data context of a finding's resource (never the data itself)."""

    personal_data: bool = False
    categories: Tuple[str, ...] = ()
    special_category: bool = False
    subject_categories: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "personal_data": self.personal_data,
            "categories": list(self.categories),
            "special_category": self.special_category,
        }
        if self.subject_categories:
            out["subject_categories"] = list(self.subject_categories)
        return out


@dataclass(frozen=True)
class Trace:
    """W3C trace context of the tool run (and, optionally, the finding's span)."""

    trace_id: str
    span_id: Optional[str] = None
    parent_span_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"trace_id": self.trace_id}
        if self.span_id:
            out["span_id"] = self.span_id
        if self.parent_span_id:
            out["parent_span_id"] = self.parent_span_id
        return out


@dataclass(frozen=True)
class InputRef:
    path: str
    sha256: Optional[str] = None
    size: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"path": self.path}
        if self.sha256:
            out["sha256"] = self.sha256
        if self.size is not None:
            out["size"] = self.size
        return out


@dataclass(frozen=True)
class Provenance:
    """What a document was computed from, so a finding can be reproduced."""

    command: Tuple[str, ...] = ()
    inputs: Tuple[InputRef, ...] = ()
    config_sha256: Optional[str] = None
    run_id: Optional[str] = None
    # Which family tools are installed and what they last reported
    # (``pytaskwirecheck._family.provenance_block``).
    family: Optional[Mapping[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "command": list(self.command),
            "inputs": [i.to_dict() for i in self.inputs],
        }
        if self.config_sha256:
            out["config_sha256"] = self.config_sha256
        if self.run_id:
            out["run_id"] = self.run_id
        if self.family is not None:
            out["family"] = dict(self.family)
        return out


@dataclass(frozen=True)
class Finding:
    tool: str
    tool_version: str
    rule_id: str
    severity: str
    category: str
    resource: Resource
    message: str
    fingerprint: str
    evidence: Mapping[str, Any] = field(default_factory=dict)
    recommendation: Optional[str] = None
    related_resources: Tuple[Relation, ...] = ()
    correlation_id: Optional[str] = None
    timestamp: Optional[str] = None
    trace: Optional[Trace] = None
    scope: Optional[Scope] = None
    privacy: Optional[Privacy] = None
    suppressed: bool = False
    suppression_reason: Optional[str] = None
    #: Set by the report from its history: "new", "recurring".
    status: Optional[str] = None
    first_seen: Optional[str] = None
    source: Optional[str] = None

    @property
    def related_ids(self) -> Tuple[str, ...]:
        return tuple(r.resource for r in self.related_resources)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "tool": {"name": self.tool, "version": self.tool_version},
            "rule_id": self.rule_id,
            "severity": self.severity,
            "category": self.category,
            "resource": self.resource.to_dict(),
            "message": self.message,
            "evidence": dict(self.evidence),
            "recommendation": self.recommendation,
            "related_resources": [r.to_dict() for r in self.related_resources],
            "fingerprint": self.fingerprint,
        }
        if self.correlation_id:
            out["correlation_id"] = self.correlation_id
        if self.timestamp:
            out["timestamp"] = self.timestamp
        if self.trace is not None:
            out["trace"] = self.trace.to_dict()
        if self.scope is not None:
            out["scope"] = self.scope.to_dict()
        if self.privacy is not None:
            out["privacy"] = self.privacy.to_dict()
        if self.status:
            out["status"] = self.status
        if self.first_seen:
            out["first_seen"] = self.first_seen
        if self.source:
            out["source"] = self.source
        if self.suppressed:
            out["suppressed"] = True
            if self.suppression_reason:
                out["suppression_reason"] = self.suppression_reason
        return out


@dataclass(frozen=True)
class Check:
    """An attestation that a tool ran a kind of check on a resource."""

    kind: str
    resource: str
    passed: bool
    detail: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "kind": self.kind,
            "resource": self.resource,
            "passed": self.passed,
        }
        if self.detail:
            out["detail"] = self.detail
        return out


@dataclass(frozen=True)
class Count:
    """An observed row count for a resource at a stage (``output`` by default)."""

    resource: str
    count: int
    stage: str = "output"

    @property
    def ref(self) -> str:
        return (
            self.resource
            if self.stage == "output"
            else "%s#%s" % (self.resource, self.stage)
        )

    def to_dict(self) -> Dict[str, Any]:
        return {"resource": self.resource, "count": self.count, "stage": self.stage}


@dataclass(frozen=True)
class Freshness:
    """When a resource last received data, and how stale it may get."""

    resource: str
    last_updated: str
    observed_at: Optional[str] = None
    sla_seconds: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "resource": self.resource,
            "last_updated": self.last_updated,
        }
        if self.observed_at:
            out["observed_at"] = self.observed_at
        if self.sla_seconds is not None:
            out["sla_seconds"] = self.sla_seconds
        return out


def freshness_score(age_seconds: float, sla_seconds: int) -> float:
    """100 while ``age <= sla``, then linear to 0 at twice the SLA."""
    if sla_seconds <= 0:
        return 100.0 if age_seconds <= 0 else 0.0
    if age_seconds <= sla_seconds:
        return 100.0
    return round(max(0.0, 100.0 * (1.0 - (age_seconds - sla_seconds) / sla_seconds)), 1)


@dataclass(frozen=True)
class Document:
    """One tool's PAIF output for one run."""

    tool: str
    tool_version: str
    generated_at: str
    findings: Tuple[Finding, ...]
    correlation_id: Optional[str] = None
    rule_set_version: Optional[str] = None
    source: Optional[str] = None
    trace: Optional[Trace] = None
    provenance: Optional[Provenance] = None
    scope: Optional[Scope] = None
    checks: Tuple[Check, ...] = ()
    counts: Tuple[Count, ...] = ()
    freshness: Tuple[Freshness, ...] = ()


# -- validation -------------------------------------------------------------


def _require(obj: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in obj:
        raise PaifError("%s: missing required field '%s'" % (where, key))
    return obj[key]


def _str(value: Any, where: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        raise PaifError("%s: expected a non-empty string" % where)
    return value


def _opt_str(value: Any, where: str) -> Optional[str]:
    if value is None:
        return None
    return _str(value, where, allow_empty=True)


def _tool(obj: Any, where: str) -> Tuple[str, str, Optional[str]]:
    if not isinstance(obj, Mapping):
        raise PaifError("%s: expected an object" % where)
    name = _str(_require(obj, "name", where), where + ".name")
    version = _str(_require(obj, "version", where), where + ".version")
    rules = _opt_str(obj.get("rule_set_version"), where + ".rule_set_version")
    return name, version, rules


def _resource(obj: Any, where: str) -> Resource:
    if not isinstance(obj, Mapping):
        raise PaifError("%s: expected an object" % where)
    rid = _str(_require(obj, "id", where), where + ".id")
    if not _RESOURCE_ID_RE.match(rid):
        raise PaifError("%s.id: '%s' is not '<type>:<name>'" % (where, rid))
    rtype = _str(_require(obj, "type", where), where + ".type")
    if not rid.startswith(rtype + ":"):
        raise PaifError(
            "%s.id: '%s' must start with its type '%s:'" % (where, rid, rtype)
        )
    name = _opt_str(obj.get("name"), where + ".name") or ""
    path: Optional[str] = None
    line: Optional[int] = None
    location = obj.get("location")
    if location is not None:
        if not isinstance(location, Mapping):
            raise PaifError("%s.location: expected an object" % where)
        path = _str(
            _require(location, "path", where + ".location"), where + ".location.path"
        )
        raw_line = location.get("line")
        if raw_line is not None:
            if (
                isinstance(raw_line, bool)
                or not isinstance(raw_line, int)
                or raw_line < 1
            ):
                raise PaifError("%s.location.line: expected a positive integer" % where)
            line = raw_line
    return Resource(id=rid, type=rtype, name=name, path=path, line=line)


def _trace(obj: Any, where: str) -> Optional[Trace]:
    if obj is None:
        return None
    if not isinstance(obj, Mapping):
        raise PaifError("%s: expected an object" % where)
    trace_id = _require(obj, "trace_id", where)
    if (
        not isinstance(trace_id, str)
        or not _HEX32_RE.match(trace_id)
        or trace_id == "0" * 32
    ):
        raise PaifError("%s.trace_id: expected 32 lowercase hex characters" % where)
    ids = {}
    for key in ("span_id", "parent_span_id"):
        value = obj.get(key)
        if value is not None and (
            not isinstance(value, str)
            or not _HEX16_RE.match(value)
            or value == "0" * 16
        ):
            raise PaifError(
                "%s.%s: expected 16 lowercase hex characters" % (where, key)
            )
        ids[key] = value
    return Trace(trace_id=trace_id, **ids)


def parse_time(value: Optional[str]) -> Optional["_dt.datetime"]:
    """Parse ISO-8601 (``Z`` allowed); naive times are taken as UTC."""
    if not value:
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed


def _scope(obj: Any, where: str) -> Optional[Scope]:
    if obj is None:
        return None
    if not isinstance(obj, Mapping):
        raise PaifError("%s: expected an object" % where)
    mode = obj.get("mode", "batch")
    if mode not in SCOPE_MODES:
        raise PaifError(
            "%s.mode: '%s' is not one of %s" % (where, mode, ", ".join(SCOPE_MODES))
        )
    window = obj.get("window") or {}
    if not isinstance(window, Mapping):
        raise PaifError("%s.window: expected an object" % where)
    start = _opt_str(window.get("start"), where + ".window.start")
    end = _opt_str(window.get("end"), where + ".window.end")
    for name, value in (("start", start), ("end", end)):
        if value and parse_time(value) is None:
            raise PaifError("%s.window.%s: not an ISO-8601 time" % (where, name))
    if start and end and parse_time(start) > parse_time(end):  # type: ignore[operator]
        raise PaifError("%s.window: start is after end" % where)
    watermark = _opt_str(obj.get("watermark"), where + ".watermark")
    if watermark and parse_time(watermark) is None:
        raise PaifError("%s.watermark: not an ISO-8601 time" % where)
    lateness = obj.get("allowed_lateness_seconds")
    if lateness is not None and (
        isinstance(lateness, bool) or not isinstance(lateness, int) or lateness < 0
    ):
        raise PaifError(
            "%s.allowed_lateness_seconds: expected a non-negative integer" % where
        )
    partition = obj.get("partition", {})
    if not isinstance(partition, Mapping) or not all(
        isinstance(k, str) and isinstance(v, (str, int)) for k, v in partition.items()
    ):
        raise PaifError(
            "%s.partition: expected an object of string/integer values" % where
        )
    partition = {k: str(v) for k, v in partition.items()}
    offsets = obj.get("offsets", [])
    if not isinstance(offsets, list):
        raise PaifError("%s.offsets: expected a list" % where)
    for index, item in enumerate(offsets):
        here = "%s.offsets[%d]" % (where, index)
        if not isinstance(item, Mapping) or not isinstance(item.get("source"), str):
            raise PaifError("%s: needs a 'source' string" % here)
        lo, hi = item.get("from"), item.get("to")
        for name, value in (("from", lo), ("to", hi)):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, (int, str))
            ):
                raise PaifError(
                    "%s.%s: expected an integer or string offset" % (here, name)
                )
        if isinstance(lo, int) and isinstance(hi, int) and lo > hi:
            raise PaifError("%s: 'from' is after 'to'" % here)
    key = obj.get("key")
    if key is None:
        key = (
            "full"
            if mode in ("batch", "snapshot") or not partition
            else ",".join("%s=%s" % kv for kv in sorted(partition.items()))
        )
    key = _str(key, where + ".key")
    return Scope(
        mode=mode,
        window_start=start,
        window_end=end,
        watermark=watermark,
        partition=partition,
        offsets=tuple(dict(o) for o in offsets),
        key=key,
        allowed_lateness_seconds=lateness,
    )


def _str_list(value: Any, where: str) -> Tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise PaifError("%s: expected a list of non-empty strings" % where)
    return tuple(value)


def _privacy(obj: Any, where: str) -> Optional[Privacy]:
    if obj is None:
        return None
    if not isinstance(obj, Mapping):
        raise PaifError("%s: expected an object" % where)
    personal = obj.get("personal_data", False)
    special = obj.get("special_category", False)
    if not isinstance(personal, bool) or not isinstance(special, bool):
        raise PaifError(
            "%s: personal_data and special_category must be booleans" % where
        )
    categories = _str_list(obj.get("categories", []), where + ".categories")
    if special and not personal:
        raise PaifError("%s: special_category data is personal data" % where)
    return Privacy(
        personal_data=personal or bool(categories),
        categories=categories,
        special_category=special,
        subject_categories=_str_list(
            obj.get("subject_categories", []), where + ".subject_categories"
        ),
    )


def _relations(raw: Any, where: str) -> Tuple[Relation, ...]:
    if not isinstance(raw, list):
        raise PaifError("%s: expected a list" % where)
    out = []
    for index, item in enumerate(raw):
        here = "%s[%d]" % (where, index)
        if isinstance(item, str):
            item = {"id": item}
        if not isinstance(item, Mapping):
            raise PaifError("%s: expected a resource id or an object" % here)
        rid = item.get("id")
        if not isinstance(rid, str) or not _RESOURCE_ID_RE.match(rid):
            raise PaifError("%s.id: not a resource id" % here)
        relation = item.get("relation", "same_as")
        if relation not in RELATIONS:
            raise PaifError(
                "%s.relation: '%s' is not one of %s"
                % (here, relation, ", ".join(RELATIONS))
            )
        distance = item.get("distance")
        if distance is not None and (
            isinstance(distance, bool) or not isinstance(distance, int) or distance < 0
        ):
            raise PaifError("%s.distance: expected a non-negative integer" % here)
        out.append(Relation(rid, relation, distance))
    return tuple(out)


def _provenance(obj: Any, where: str) -> Optional[Provenance]:
    if obj is None:
        return None
    if not isinstance(obj, Mapping):
        raise PaifError("%s: expected an object" % where)
    command = obj.get("command", [])
    if not isinstance(command, list) or not all(isinstance(c, str) for c in command):
        raise PaifError("%s.command: expected a list of strings" % where)
    raw_inputs = obj.get("inputs", [])
    if not isinstance(raw_inputs, list):
        raise PaifError("%s.inputs: expected a list" % where)
    inputs = []
    for index, item in enumerate(raw_inputs):
        here = "%s.inputs[%d]" % (where, index)
        if not isinstance(item, Mapping):
            raise PaifError("%s: expected an object" % here)
        path = _str(_require(item, "path", here), here + ".path")
        digest = item.get("sha256")
        if digest is not None and (
            not isinstance(digest, str) or not _SHA256_RE.match(digest)
        ):
            raise PaifError("%s.sha256: expected 64 lowercase hex characters" % here)
        size = item.get("size")
        if size is not None and (
            isinstance(size, bool) or not isinstance(size, int) or size < 0
        ):
            raise PaifError("%s.size: expected a non-negative integer" % here)
        inputs.append(InputRef(path, digest, size))
    config = obj.get("config_sha256")
    if config is not None and (
        not isinstance(config, str) or not _SHA256_RE.match(config)
    ):
        raise PaifError(
            "%s.config_sha256: expected 64 lowercase hex characters" % where
        )
    family = obj.get("family")
    if family is not None and not isinstance(family, dict):
        raise PaifError("%s.family: expected an object" % where)
    return Provenance(
        command=tuple(command),
        inputs=tuple(inputs),
        config_sha256=config,
        run_id=_opt_str(obj.get("run_id"), where + ".run_id"),
        family=family,
    )


def parse_finding(
    obj: Any,
    where: str,
    *,
    default_tool: Optional[Tuple[str, str]] = None,
    default_correlation: Optional[str] = None,
    default_trace: Optional[Trace] = None,
    default_scope: Optional[Scope] = None,
) -> Finding:
    if not isinstance(obj, Mapping):
        raise PaifError("%s: expected an object" % where)
    if "tool" in obj:
        tool, tool_version, _ = _tool(obj["tool"], where + ".tool")
    elif default_tool is not None:
        tool, tool_version = default_tool
    else:
        raise PaifError("%s: missing required field 'tool'" % where)
    rule_id = _str(_require(obj, "rule_id", where), where + ".rule_id")
    if not _RULE_ID_RE.match(rule_id):
        raise PaifError(
            "%s.rule_id: '%s' has unsupported characters" % (where, rule_id)
        )
    severity = _require(obj, "severity", where)
    if severity not in SEVERITIES:
        raise PaifError(
            "%s.severity: '%s' is not one of %s"
            % (where, severity, ", ".join(SEVERITIES))
        )
    category = _require(obj, "category", where)
    if category not in CATEGORIES:
        raise PaifError(
            "%s.category: '%s' is not one of %s"
            % (where, category, ", ".join(CATEGORIES))
        )
    resource = _resource(_require(obj, "resource", where), where + ".resource")
    message = _str(_require(obj, "message", where), where + ".message")
    evidence = obj.get("evidence", {})
    if not isinstance(evidence, Mapping):
        raise PaifError("%s.evidence: expected an object" % where)
    recommendation = _opt_str(obj.get("recommendation"), where + ".recommendation")
    related = _relations(obj.get("related_resources", []), where + ".related_resources")
    trace = _trace(obj.get("trace"), where + ".trace") or default_trace
    scope = _scope(obj.get("scope"), where + ".scope") or default_scope
    privacy = _privacy(obj.get("privacy"), where + ".privacy")
    fp = obj.get("fingerprint")
    if fp is None:
        fp = fingerprint(tool, rule_id, resource.id, "")
    elif not isinstance(fp, str) or not _FINGERPRINT_RE.match(fp):
        raise PaifError("%s.fingerprint: expected 'sha256:<64 hex>'" % where)
    correlation = _opt_str(obj.get("correlation_id"), where + ".correlation_id")
    return Finding(
        tool=tool,
        tool_version=tool_version,
        rule_id=rule_id,
        severity=severity,
        category=category,
        resource=resource,
        message=message,
        fingerprint=fp,
        evidence=dict(evidence),
        recommendation=recommendation,
        related_resources=related,
        correlation_id=correlation
        or default_correlation
        or (trace.trace_id if trace else None),
        timestamp=_opt_str(obj.get("timestamp"), where + ".timestamp"),
        trace=trace,
        scope=scope,
        privacy=privacy,
        source=None,
    )


def check_version(value: Any, where: str) -> str:
    version = _str(value, where)
    major, _, _minor = version.partition(".")
    if not major.isdigit() or int(major) != SUPPORTED_MAJOR:
        raise PaifError(
            "%s: PAIF version '%s' is not supported (this reader handles %d.x)"
            % (where, version, SUPPORTED_MAJOR)
        )
    return version


def _checks(raw: Any, where: str) -> Tuple[Check, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise PaifError("%s: expected a list" % where)
    out = []
    for index, item in enumerate(raw):
        here = "%s[%d]" % (where, index)
        if not isinstance(item, Mapping):
            raise PaifError("%s: expected an object" % here)
        kind = item.get("kind")
        if kind not in CHECK_KINDS:
            raise PaifError(
                "%s.kind: '%s' is not one of %s" % (here, kind, ", ".join(CHECK_KINDS))
            )
        rid = item.get("resource")
        if not isinstance(rid, str) or not _RESOURCE_ID_RE.match(rid):
            raise PaifError("%s.resource: not a resource id" % here)
        passed = item.get("passed")
        if not isinstance(passed, bool):
            raise PaifError("%s.passed: expected a boolean" % here)
        out.append(
            Check(kind, rid, passed, _opt_str(item.get("detail"), here + ".detail"))
        )
    return tuple(out)


def _counts(raw: Any, where: str) -> Tuple[Count, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise PaifError("%s: expected a list" % where)
    out = []
    for index, item in enumerate(raw):
        here = "%s[%d]" % (where, index)
        if not isinstance(item, Mapping):
            raise PaifError("%s: expected an object" % here)
        rid = item.get("resource")
        if not isinstance(rid, str) or not _RESOURCE_ID_RE.match(rid):
            raise PaifError("%s.resource: not a resource id" % here)
        count = item.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise PaifError("%s.count: expected a non-negative integer" % here)
        stage = item.get("stage", "output")
        if stage not in COUNT_STAGES:
            raise PaifError(
                "%s.stage: '%s' is not one of %s"
                % (here, stage, ", ".join(COUNT_STAGES))
            )
        out.append(Count(rid, count, stage))
    return tuple(out)


def _freshness(raw: Any, where: str) -> Tuple[Freshness, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise PaifError("%s: expected a list" % where)
    out = []
    for index, item in enumerate(raw):
        here = "%s[%d]" % (where, index)
        if not isinstance(item, Mapping):
            raise PaifError("%s: expected an object" % here)
        rid = item.get("resource")
        if not isinstance(rid, str) or not _RESOURCE_ID_RE.match(rid):
            raise PaifError("%s.resource: not a resource id" % here)
        last = item.get("last_updated")
        if not isinstance(last, str) or parse_time(last) is None:
            raise PaifError("%s.last_updated: expected an ISO-8601 time" % here)
        observed = item.get("observed_at")
        if observed is not None and (
            not isinstance(observed, str) or parse_time(observed) is None
        ):
            raise PaifError("%s.observed_at: expected an ISO-8601 time" % here)
        sla = item.get("sla_seconds")
        if sla is not None and (
            isinstance(sla, bool) or not isinstance(sla, int) or sla < 0
        ):
            raise PaifError("%s.sla_seconds: expected a non-negative integer" % here)
        out.append(Freshness(rid, last, observed, sla))
    return tuple(out)


def parse_document(obj: Any, source: Optional[str] = None) -> Document:
    """Validate a decoded PAIF document and return it as a :class:`Document`."""
    where = source or "document"
    if not isinstance(obj, Mapping):
        raise PaifError("%s: a PAIF document must be a JSON object" % where)
    check_version(_require(obj, "paif_version", where), where + ".paif_version")
    tool, tool_version, rules = _tool(_require(obj, "tool", where), where + ".tool")
    generated_at = _str(_require(obj, "generated_at", where), where + ".generated_at")
    correlation = _opt_str(obj.get("correlation_id"), where + ".correlation_id")
    trace = _trace(obj.get("trace"), where + ".trace")
    provenance = _provenance(obj.get("provenance"), where + ".provenance")
    scope = _scope(obj.get("scope"), where + ".scope")
    checks = _checks(obj.get("checks"), where + ".checks")
    counts = _counts(obj.get("counts"), where + ".counts")
    freshness = _freshness(obj.get("freshness"), where + ".freshness")
    if correlation is None and trace is not None:
        correlation = trace.trace_id
    raw = _require(obj, "findings", where)
    if not isinstance(raw, list):
        raise PaifError("%s.findings: expected a list" % where)
    findings = tuple(
        parse_finding(
            item,
            "%s.findings[%d]" % (where, index),
            default_tool=(tool, tool_version),
            default_correlation=correlation,
            default_trace=trace,
            default_scope=scope,
        )
        for index, item in enumerate(raw)
    )
    if source is not None:
        findings = tuple(replace(f, source=source) for f in findings)
    return Document(
        tool=tool,
        tool_version=tool_version,
        generated_at=generated_at,
        findings=findings,
        correlation_id=correlation,
        rule_set_version=rules,
        source=source,
        trace=trace,
        provenance=provenance,
        scope=scope,
        checks=checks,
        counts=counts,
        freshness=freshness,
    )


def sort_findings(findings: Sequence[Finding]) -> List[Finding]:
    """Most severe first, then by tool, resource and rule for stable output."""
    return sorted(
        findings,
        key=lambda f: (
            -SEVERITY_RANK[f.severity],
            f.tool,
            f.resource.id,
            f.rule_id,
            f.fingerprint,
        ),
    )
