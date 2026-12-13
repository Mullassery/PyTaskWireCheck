"""PAIF: the Pipeline Assurance Interchange Format.

PyTaskWireCheck owns the PAIF specification (``docs/paif.md``), its JSON
Schemas (``schemas/paif-*.schema.json``) and the reference reader in this
package. Each tool in the family writes PAIF documents itself, without
importing this package; PyTaskWireCheck validates and merges them.
"""

from pytaskwirecheck.paif.model import (
    CATEGORIES,
    PAIF_VERSION,
    SEVERITIES,
    Document,
    Finding,
    PaifError,
    Resource,
    fingerprint,
    parse_document,
    severity_at_least,
)
from pytaskwirecheck.paif.report import (
    baseline_from_findings,
    build_report,
    gate,
    load_baseline,
    load_document,
)

__all__ = [
    "CATEGORIES",
    "PAIF_VERSION",
    "SEVERITIES",
    "Document",
    "Finding",
    "PaifError",
    "Resource",
    "baseline_from_findings",
    "build_report",
    "fingerprint",
    "gate",
    "load_baseline",
    "load_document",
    "parse_document",
    "severity_at_least",
]
