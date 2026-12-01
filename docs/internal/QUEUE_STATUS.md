# Queue status — 2026-10-19

This file records what was shipped, what is blocked/failed, and what is rejected for this repository. It complements `AUDIT_FINDINGS.md`.

## Shipped
- Remote cache, fingerprint diff, affected-task selection (0.3.0).
- Universal `py3-none-any` wheel on PyPI (0.3.0): Linux/macOS/Windows install
  from one artifact; no platform-specific wheel is required.
- `pytaskwirecheck watch` via the optional Rust-backed `watchfiles` extra.

## Blocked / failed
- None currently. The old "Linux/Windows wheels" gap was false — the universal
  wheel already covers both.

## Rejected / deferred
- A server/daemon.

## Policy

Any future feature or upgrade must check `AUDIT_FINDINGS.md` and this file before implementation. A blocked item is retried only when its external dependency is available; a rejected item needs new user evidence or a design change to reopen.
