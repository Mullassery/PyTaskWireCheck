"""Signed webhooks for assurance runs.

Outbound: :class:`ReportWebhook` posts a compact report summary after a run.
Inbound: :func:`serve` accepts signed POSTs that trigger an assurance run.

Both use the same signature scheme so one secret works in both directions::

    X-PAIF-Timestamp: <unix seconds>
    X-PAIF-Signature: sha256=<hex HMAC-SHA256(secret, "<timestamp>.<raw body>")>

The timestamp is inside the MAC, and inbound requests older than five minutes
are refused, so a captured request cannot be replayed later. ``traceparent``
travels as the standard W3C header in both directions.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import queue
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

SIGNATURE_HEADER = "X-PAIF-Signature"
TIMESTAMP_HEADER = "X-PAIF-Timestamp"
MAX_SKEW_SECONDS = 300
MAX_BODY_BYTES = 1_048_576
WEBHOOK_EVENTS = ("always", "failure", "new_findings")


def sign(secret: str, timestamp: str, body: bytes) -> str:
    mac = hmac.new(
        secret.encode("utf-8"), timestamp.encode("ascii") + b"." + body, hashlib.sha256
    )
    return "sha256=" + mac.hexdigest()


def verify(
    secret: str,
    timestamp: Optional[str],
    signature: Optional[str],
    body: bytes,
    *,
    now: Optional[float] = None,
) -> Tuple[bool, str]:
    if not timestamp or not signature:
        return False, "missing signature headers"
    try:
        ts = int(timestamp)
    except ValueError:
        return False, "bad timestamp"
    current = time.time() if now is None else now
    if abs(current - ts) > MAX_SKEW_SECONDS:
        return False, "timestamp outside the allowed window"
    expected = sign(secret, timestamp, body)
    if not hmac.compare_digest(expected, signature.strip()):
        return False, "signature mismatch"
    return True, ""


def report_summary(
    report: Mapping[str, Any], *, passed: bool, new_fingerprints: Sequence[str]
) -> Dict[str, Any]:
    """The outbound payload: counts and the worst findings, never evidence."""
    active = [f for f in report["findings"] if not f.get("suppressed")]
    return {
        "paif_version": report["paif_version"],
        "kind": "report.summary",
        "generated_at": report["generated_at"],
        "correlation_id": report.get("correlation_id"),
        "passed": passed,
        "summary": report["summary"],
        "new_findings": len(new_fingerprints),
        "freshness": {
            k: v for k, v in (report.get("freshness") or {}).items() if k != "resources"
        },
        "correlations": report["correlations"],
        "top_findings": [
            {
                "tool": f["tool"]["name"],
                "rule_id": f["rule_id"],
                "severity": f["severity"],
                "resource": f["resource"]["id"],
                "message": f["message"],
                "fingerprint": f["fingerprint"],
            }
            for f in active[:20]
        ],
    }


class ReportWebhook:
    """Posts a signed report summary; bounded retries; never raises."""

    def __init__(
        self,
        url: str,
        *,
        secret: Optional[str] = None,
        on: Sequence[str] = ("failure",),
        timeout_seconds: float = 5.0,
        max_attempts: int = 2,
        retry_delay_seconds: float = 0.5,
    ) -> None:
        if not url:
            raise ValueError("webhook url must not be empty")
        bad = [e for e in on if e not in WEBHOOK_EVENTS]
        if bad:
            raise ValueError("unknown webhook event(s): %s" % ", ".join(bad))
        self.url = url
        self.secret = secret
        self.on = tuple(on)
        self.timeout = timeout_seconds
        self.max_attempts = max(1, max_attempts)
        self.retry_delay = retry_delay_seconds
        self.errors: List[str] = []

    def wants(self, *, passed: bool, new_findings: int) -> bool:
        return (
            "always" in self.on
            or ("failure" in self.on and not passed)
            or ("new_findings" in self.on and new_findings > 0)
        )

    def send(
        self, payload: Mapping[str, Any], *, traceparent: Optional[str] = None
    ) -> bool:
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        last_error = ""
        for attempt in range(1, self.max_attempts + 1):
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "pytaskwirecheck-paif",
            }
            if self.secret:
                ts = str(int(time.time()))
                headers[TIMESTAMP_HEADER] = ts
                headers[SIGNATURE_HEADER] = sign(self.secret, ts, body)
            if traceparent:
                headers["traceparent"] = traceparent
            request = urllib.request.Request(
                self.url, data=body, headers=headers, method="POST"
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    status = getattr(response, "status", 200)
                    if 200 <= status < 300:
                        return True
                    last_error = "HTTP %s" % status
            except urllib.error.HTTPError as exc:
                last_error = "HTTP %s" % exc.code
            except urllib.error.URLError as exc:
                last_error = "network error: %s" % exc.reason
            except (TimeoutError, OSError) as exc:
                last_error = "network error: %s" % type(exc).__name__
            if attempt < self.max_attempts:
                time.sleep(self.retry_delay)
        self.errors.append("webhook: %s" % last_error)
        return False


# -- inbound -----------------------------------------------------------------

TriggerFn = Callable[[Dict[str, Any], Optional[str]], Dict[str, Any]]


class TriggerQueue:
    """Runs triggered assurances one at a time, in arrival order.

    A webhook burst never starts overlapping runs: requests are queued and the
    HTTP handler returns ``202`` immediately with a ticket id.
    """

    def __init__(self, trigger: TriggerFn, *, max_pending: int = 16) -> None:
        self._trigger = trigger
        self._queue: "queue.Queue[Tuple[str, Dict[str, Any], Optional[str]]]" = (
            queue.Queue(maxsize=max_pending)
        )
        self._results: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._counter = 0
        self._worker = threading.Thread(
            target=self._loop, name="paif-trigger", daemon=True
        )
        self._worker.start()

    def submit(
        self, request: Dict[str, Any], traceparent: Optional[str]
    ) -> Optional[str]:
        with self._lock:
            self._counter += 1
            ticket = "t%06d" % self._counter
            self._results[ticket] = {"state": "queued"}
        try:
            self._queue.put_nowait((ticket, request, traceparent))
        except queue.Full:
            with self._lock:
                del self._results[ticket]
            return None
        return ticket

    def status(self, ticket: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            result = self._results.get(ticket)
            return dict(result) if result is not None else None

    def join(self) -> None:
        self._queue.join()

    def _loop(self) -> None:
        while True:
            ticket, request, traceparent = self._queue.get()
            with self._lock:
                self._results[ticket] = {"state": "running"}
            try:
                outcome = self._trigger(request, traceparent)
                state = {"state": "done", **outcome}
            except Exception as exc:  # report, never kill the worker
                state = {
                    "state": "error",
                    "error": "%s: %s" % (type(exc).__name__, exc),
                }
            with self._lock:
                self._results[ticket] = state
                # Bound memory: keep the newest 256 results.
                if len(self._results) > 256:
                    for old in sorted(self._results)[: len(self._results) - 256]:
                        del self._results[old]
            self._queue.task_done()


def make_server(
    host: str,
    port: int,
    *,
    secret: str,
    trigger_queue: TriggerQueue,
    path: str = "/paif/trigger",
) -> ThreadingHTTPServer:
    """Build (but do not start) the inbound trigger server.

    ``POST <path>`` with a signed JSON body ``{"tasks": [...]}`` (optional)
    queues a run and returns ``202 {"ticket": ...}``. ``GET <path>/<ticket>``
    reports its state. ``GET /healthz`` is unauthenticated and returns ``ok``.
    """
    if not secret:
        raise ValueError("an inbound webhook secret is required")

    class Handler(BaseHTTPRequestHandler):
        server_version = "pytaskwirecheck-paif"

        def log_message(self, fmt: str, *args: Any) -> None:  # quiet by default
            return

        def _send(self, code: int, payload: Mapping[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/healthz":
                self._send(200, {"status": "ok"})
                return
            prefix = path.rstrip("/") + "/"
            if self.path.startswith(prefix):
                # Status reads are signed too: a ticket can reveal pass/fail.
                ok, why = verify(
                    secret,
                    self.headers.get(TIMESTAMP_HEADER),
                    self.headers.get(SIGNATURE_HEADER),
                    self.path.encode("utf-8"),
                )
                if not ok:
                    self._send(401, {"error": why})
                    return
                result = trigger_queue.status(self.path[len(prefix) :])
                if result is None:
                    self._send(404, {"error": "unknown ticket"})
                else:
                    self._send(200, result)
                return
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != path:
                self._send(404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send(400, {"error": "bad Content-Length"})
                return
            if length < 0 or length > MAX_BODY_BYTES:
                self._send(413, {"error": "body too large"})
                return
            body = self.rfile.read(length)
            ok, why = verify(
                secret,
                self.headers.get(TIMESTAMP_HEADER),
                self.headers.get(SIGNATURE_HEADER),
                body,
            )
            if not ok:
                self._send(401, {"error": why})
                return
            try:
                request = json.loads(body.decode("utf-8")) if body else {}
            except ValueError:
                self._send(400, {"error": "body is not JSON"})
                return
            if not isinstance(request, dict):
                self._send(400, {"error": "body must be a JSON object"})
                return
            tasks = request.get("tasks")
            if tasks is not None and (
                not isinstance(tasks, list)
                or not all(isinstance(t, str) for t in tasks)
            ):
                self._send(400, {"error": "'tasks' must be a list of task ids"})
                return
            ticket = trigger_queue.submit(
                {"tasks": tasks}, self.headers.get("traceparent")
            )
            if ticket is None:
                self._send(503, {"error": "too many queued runs"})
                return
            self._send(
                202, {"ticket": ticket, "status": path.rstrip("/") + "/" + ticket}
            )

    return ThreadingHTTPServer((host, port), Handler)
