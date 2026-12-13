"""OpenTelemetry interop for assurance runs, with no third-party dependencies.

Two things live here:

* **W3C Trace Context.** An assurance run is one trace. Its ``traceparent`` is
  handed to every tool through the ``TRACEPARENT`` environment variable (the
  OpenTelemetry environment-carrier convention), and the trace id doubles as
  the PAIF ``correlation_id``.
* **OTLP/HTTP JSON export.** When an OTLP endpoint is configured through the
  standard ``OTEL_*`` variables, the run, each task and each finding are sent
  as spans and span events. Export is best-effort: it has a timeout, never
  raises into the run, and is off unless configured.

Honoured variables: ``OTEL_SDK_DISABLED``, ``OTEL_TRACES_EXPORTER``,
``OTEL_EXPORTER_OTLP_ENDPOINT``, ``OTEL_EXPORTER_OTLP_TRACES_ENDPOINT``,
``OTEL_EXPORTER_OTLP_HEADERS``, ``OTEL_EXPORTER_OTLP_TRACES_HEADERS``,
``OTEL_EXPORTER_OTLP_TIMEOUT``, ``OTEL_SERVICE_NAME`` and
``OTEL_RESOURCE_ATTRIBUTES``. Only the ``http/json`` protocol is produced.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_TRACEPARENT_RE = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
MAX_FINDING_EVENTS = 1000

_SEVERITY_NUMBER = {"critical": 21, "high": 17, "medium": 13, "low": 9, "info": 9}


@dataclass(frozen=True)
class TraceContext:
    trace_id: str
    span_id: str
    sampled: bool = True

    @property
    def traceparent(self) -> str:
        return "00-%s-%s-%s" % (
            self.trace_id,
            self.span_id,
            "01" if self.sampled else "00",
        )

    def child(self) -> "TraceContext":
        return TraceContext(self.trace_id, new_span_id(), self.sampled)


def new_trace_id() -> str:
    while True:
        value = secrets.token_hex(16)
        if value != "0" * 32:
            return value


def new_span_id() -> str:
    while True:
        value = secrets.token_hex(8)
        if value != "0" * 16:
            return value


def parse_traceparent(value: Optional[str]) -> Optional[TraceContext]:
    """Parse a version-00 ``traceparent``; return None for anything invalid."""
    if not value:
        return None
    match = _TRACEPARENT_RE.match(value.strip().lower())
    if not match:
        return None
    trace_id, span_id, flags = match.groups()
    if trace_id == "0" * 32 or span_id == "0" * 16:
        return None
    return TraceContext(trace_id, span_id, bool(int(flags, 16) & 1))


def start_trace(
    environ: Optional[Mapping[str, str]] = None,
) -> Tuple[TraceContext, Optional[str]]:
    """Return ``(root_span_context, parent_span_id)``.

    A ``TRACEPARENT`` already in the environment (from CI, a scheduler or an
    inbound webhook) is continued; otherwise a new trace starts.
    """
    env = os.environ if environ is None else environ
    parent = parse_traceparent(env.get("TRACEPARENT"))
    if parent is not None:
        return parent.child(), parent.span_id
    return TraceContext(new_trace_id(), new_span_id()), None


# -- export -----------------------------------------------------------------


def _parse_kv_list(raw: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for item in raw.split(","):
        if "=" not in item:
            continue
        key, _, value = item.partition("=")
        key = urllib.parse.unquote(key.strip())
        if key:
            out[key] = urllib.parse.unquote(value.strip())
    return out


def _attr(key: str, value: Any) -> Dict[str, Any]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    if isinstance(value, (list, tuple)):
        return {
            "key": key,
            "value": {
                "arrayValue": {"values": [{"stringValue": str(v)} for v in value]}
            },
        }
    return {"key": key, "value": {"stringValue": "" if value is None else str(value)}}


@dataclass
class Span:
    name: str
    context: TraceContext
    parent_span_id: Optional[str]
    start_ns: int
    end_ns: int
    attributes: Dict[str, Any]
    events: List[Tuple[str, int, Dict[str, Any]]]
    error: bool = False
    kind: int = 1  # SPAN_KIND_INTERNAL

    def to_otlp(self) -> Dict[str, Any]:
        span: Dict[str, Any] = {
            "traceId": self.context.trace_id,
            "spanId": self.context.span_id,
            "name": self.name,
            "kind": self.kind,
            "startTimeUnixNano": str(self.start_ns),
            "endTimeUnixNano": str(max(self.end_ns, self.start_ns)),
            "attributes": [_attr(k, v) for k, v in sorted(self.attributes.items())],
            "events": [
                {
                    "name": name,
                    "timeUnixNano": str(ts),
                    "attributes": [_attr(k, v) for k, v in sorted(attrs.items())],
                }
                for name, ts, attrs in self.events
            ],
            "status": {"code": 2 if self.error else 1},
        }
        if self.parent_span_id:
            span["parentSpanId"] = self.parent_span_id
        return span


class OtlpExporter:
    """Posts spans as OTLP/HTTP JSON. Construct with :meth:`from_env`."""

    def __init__(
        self,
        endpoint: str,
        *,
        headers: Optional[Mapping[str, str]] = None,
        timeout_seconds: float = 10.0,
        service_name: str = "pytaskwirecheck",
        resource_attributes: Optional[Mapping[str, str]] = None,
        service_version: str = "",
    ) -> None:
        self.endpoint = endpoint
        self.headers = dict(headers or {})
        self.timeout = timeout_seconds
        self.service_name = service_name
        self.service_version = service_version
        self.resource_attributes = dict(resource_attributes or {})
        self.errors: List[str] = []

    @classmethod
    def from_env(
        cls, environ: Optional[Mapping[str, str]] = None, *, service_version: str = ""
    ) -> Optional["OtlpExporter"]:
        env = os.environ if environ is None else environ
        if env.get("OTEL_SDK_DISABLED", "").strip().lower() == "true":
            return None
        exporters = [
            e.strip().lower()
            for e in env.get("OTEL_TRACES_EXPORTER", "otlp").split(",")
        ]
        if "otlp" not in exporters:
            return None
        protocol = env.get(
            "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
            env.get("OTEL_EXPORTER_OTLP_PROTOCOL", ""),
        ).strip()
        if protocol and protocol != "http/json":
            # grpc and http/protobuf need generated stubs; refuse rather than
            # send JSON to an endpoint that expects something else.
            return None
        endpoint = env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "").strip()
        if not endpoint:
            base = env.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
            if not base:
                return None
            endpoint = base.rstrip("/") + "/v1/traces"
        headers = _parse_kv_list(env.get("OTEL_EXPORTER_OTLP_HEADERS", ""))
        headers.update(_parse_kv_list(env.get("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "")))
        try:
            timeout = (
                float(
                    env.get(
                        "OTEL_EXPORTER_OTLP_TRACES_TIMEOUT",
                        env.get("OTEL_EXPORTER_OTLP_TIMEOUT", "10000"),
                    )
                )
                / 1000.0
            )
        except ValueError:
            timeout = 10.0
        resource = _parse_kv_list(env.get("OTEL_RESOURCE_ATTRIBUTES", ""))
        service = env.get("OTEL_SERVICE_NAME", "").strip() or resource.get(
            "service.name", "pytaskwirecheck"
        )
        return cls(
            endpoint,
            headers=headers,
            timeout_seconds=timeout,
            service_name=service,
            resource_attributes=resource,
            service_version=service_version,
        )

    def payload(self, spans: Sequence[Span]) -> Dict[str, Any]:
        resource = dict(self.resource_attributes)
        resource["service.name"] = self.service_name
        if self.service_version:
            resource.setdefault("service.version", self.service_version)
        return {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [_attr(k, v) for k, v in sorted(resource.items())]
                    },
                    "scopeSpans": [
                        {
                            "scope": {
                                "name": "pytaskwirecheck.assure",
                                "version": self.service_version,
                            },
                            "spans": [s.to_otlp() for s in spans],
                        }
                    ],
                }
            ]
        }

    def export(self, spans: Sequence[Span]) -> bool:
        body = json.dumps(self.payload(spans)).encode("utf-8")
        headers = {"Content-Type": "application/json", **self.headers}
        request = urllib.request.Request(
            self.endpoint, data=body, headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status = getattr(response, "status", 200)
                if 200 <= status < 300:
                    return True
                self.errors.append("OTLP export: HTTP %s" % status)
        except urllib.error.HTTPError as exc:
            self.errors.append("OTLP export: HTTP %s" % exc.code)
        except urllib.error.URLError as exc:
            self.errors.append("OTLP export: network error: %s" % exc.reason)
        except (TimeoutError, OSError) as exc:
            self.errors.append("OTLP export: %s" % type(exc).__name__)
        return False


def finding_event(
    finding: Mapping[str, Any], ts_ns: int
) -> Tuple[str, int, Dict[str, Any]]:
    """A PAIF finding as a span event named ``paif.finding``."""
    attrs: Dict[str, Any] = {
        "paif.tool": finding["tool"]["name"],
        "paif.rule_id": finding["rule_id"],
        "paif.severity": finding["severity"],
        "paif.category": finding["category"],
        "paif.resource": finding["resource"]["id"],
        "paif.fingerprint": finding["fingerprint"],
        "paif.suppressed": bool(finding.get("suppressed")),
        "severity_number": _SEVERITY_NUMBER[finding["severity"]],
        "message": finding["message"],
    }
    return "paif.finding", ts_ns, attrs
