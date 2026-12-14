"""Copy the family tool list, its module and the PAIF writer into the tools.

``family/registry.json`` (the tool list) and ``family/_family.py`` (the
module that reads it) are kept here. Each tool ships them inside its package
as ``_family.json`` and ``_family.py``, so it can answer ``family`` and fill
``provenance.family`` without any other tool installed.

Two tools take only the data file:

* PyDeepMesh's repository rules forbid copying another repository's source,
  so it has its own reader (``pydeepmesh/family.py``) for the same file and
  the same report format.
* PyPerfGuard is a Rust binary; it compiles the file in with ``include_str!``.

``family/_paif.py`` is the PAIF writer the Python tools without a PAIF module
of their own ship as ``_paif.py`` (``WRITER_TARGETS``). The shared files are
written so that ruff and black leave them unchanged at any line length the
tools use, so each tool's formatter check passes on its copy.

Usage, from a checkout where the tools sit side by side::

    python family/sync.py            # copy, and list what changed
    python family/sync.py --check    # exit 1 if any copy differs (for CI)
    python family/sync.py --root DIR # the directory that holds the checkouts
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REGISTRY = HERE / "registry.json"
MODULE = HERE / "_family.py"
WRITER = HERE / "_paif.py"

# Repository -> package directory, relative to the repository root.
TARGETS = {
    "CodeAtlas": "python/codeatlas_rs",
    "PyAirflowTester": "python/pyairflowtester",
    "PyDBTGuard": "pydbtguard",
    "PyBeamGuard": "src/pybeamguard",
    "PyAPICheck": "python/pyapicheck",
    "StatGuardian": "python/statguardian",
    "PyPerfGuard": "python/pyperfguard",
    "PyTaskWireCheck": "src/pytaskwirecheck",
    "PyBlastRadius": "python/pyblastradius",
    "PyDependencyCheck": "python/pydependencycheck",
    "PyDeepMesh": "src/pydeepmesh",
    "PyNetworkIntel": "pynetworkintel",
    "PySynthData": "python/pysynthdata",
    "PyStreamXL": "python/pystreamxl",
    "PyWeatherEnriched": "python/pyweatherenriched",
    "PyReverseETL": "python/pyreverseetl",
}
DATA_ONLY = {"PyDeepMesh", "PyPerfGuard"}
# Tools that ship the shared PAIF writer as ``_paif.py``. StatGuardian,
# PyTaskWireCheck, PyDeepMesh and PyPerfGuard have their own PAIF code.
WRITER_TARGETS = {
    "CodeAtlas",
    "PyAirflowTester",
    "PyDBTGuard",
    "PyBeamGuard",
    "PyAPICheck",
    "PyBlastRadius",
    "PyDependencyCheck",
    "PyNetworkIntel",
    "PySynthData",
    "PyStreamXL",
    "PyWeatherEnriched",
    "PyReverseETL",
}


def plan(root: Path) -> list[tuple[str, Path, bytes]]:
    registry = REGISTRY.read_bytes()
    names = {t["name"] for t in json.loads(registry)["tools"]}
    if names != set(TARGETS):
        raise SystemExit(
            "registry.json and TARGETS disagree: only in the registry "
            f"{sorted(names - set(TARGETS))}; only in TARGETS "
            f"{sorted(set(TARGETS) - names)}"
        )
    module = MODULE.read_bytes()
    writer = WRITER.read_bytes()
    out = []
    for repo, package in TARGETS.items():
        base = root / repo / package
        out.append((repo, base / "_family.json", registry))
        if repo not in DATA_ONLY:
            out.append((repo, base / "_family.py", module))
        if repo in WRITER_TARGETS:
            out.append((repo, base / "_paif.py", writer))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=HERE.parent.parent)
    parser.add_argument(
        "--check", action="store_true", help="report differences; change nothing"
    )
    args = parser.parse_args(argv)
    missing_repos = sorted({r for r in TARGETS if not (args.root / r).is_dir()})
    if missing_repos:
        print(
            "error: no checkout of {} under {}".format(
                ", ".join(missing_repos), args.root
            ),
            file=sys.stderr,
        )
        return 2
    stale = []
    for repo, path, content in plan(args.root):
        if not path.parent.is_dir():
            print(
                f"error: {repo} has no package directory {path.parent}",
                file=sys.stderr,
            )
            return 2
        if path.is_file() and path.read_bytes() == content:
            continue
        stale.append(path)
        if not args.check:
            path.write_bytes(content)
    verb = "differs" if args.check else "updated"
    for path in stale:
        print(f"{verb} {path.relative_to(args.root)}")
    if not stale:
        print(f"all {len(plan(args.root))} copies match")
    return 1 if (args.check and stale) else 0


if __name__ == "__main__":
    raise SystemExit(main())
