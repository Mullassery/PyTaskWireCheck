"""The family scan: tool list, detection, inbox, report, PAIF block, command.

Detection runs against real executables on a temporary PATH and real
distributions in this environment; the inbox is a real directory of PAIF
files. Nothing is mocked.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from pytaskwirecheck import _family
from pytaskwirecheck.cli import main as cli_main

REPO = Path(__file__).resolve().parents[1]
NOW = dt.datetime(2026, 12, 14, 12, 0, tzinfo=dt.timezone.utc)


def registry(*tools):
    return {
        "family": "Test family",
        "registry_version": "1",
        "phases": [
            {"id": "build", "name": "Build", "question": "?"},
            {"id": "run", "name": "Run", "question": "?"},
            {"id": "test", "name": "Test", "question": "?"},
        ],
        "tools": list(tools),
    }


def tool(name, distribution, command, phases, **extra):
    return dict(
        name=name,
        distribution=distribution,
        commands=[command],
        phases=phases,
        owns=f"{name} things",
        **extra,
    )


def executable(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


@pytest.fixture
def path_dir(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    return bin_dir


def paif(tool_name, generated_at, severities, command=("tool", "scan", "--x")):
    return {
        "paif_version": "1.0",
        "tool": {"name": tool_name, "version": "1.0"},
        "generated_at": generated_at,
        "provenance": {"command": list(command)},
        "scope": {"mode": "batch", "key": "k"},
        "findings": [{"severity": s} for s in severities],
    }


# -- the shipped tool list --------------------------------------------------


def test_shipped_registry_is_valid_and_matches_the_canonical_copy():
    shipped = _family.load_registry()
    canonical = REPO / "family" / "registry.json"
    assert shipped == json.loads(canonical.read_text())
    assert len(shipped["tools"]) == 16
    assert _family.find_tool(shipped, "pytaskwirecheck")["name"] == "PyTaskWireCheck"


def test_shipped_module_is_the_canonical_copy():
    shipped = Path(_family.__file__).read_bytes()
    assert shipped == (REPO / "family" / "_family.py").read_bytes()


def test_package_data_includes_the_tool_list():
    # A wheel without _family.json would fail every family command.
    from importlib import resources

    names = {p.name for p in resources.files("pytaskwirecheck").iterdir()}
    assert {"_family.py", "_family.json"} <= names


# -- registry errors ---------------------------------------------------------


def test_missing_registry_says_reinstall(tmp_path):
    with pytest.raises(_family.FamilyError, match="Reinstall the package"):
        _family.load_registry(tmp_path / "nope.json")


def test_invalid_registry_lists_every_problem(tmp_path):
    bad = registry(
        {"name": "A", "distribution": "a", "commands": ["a"], "phases": ["fly"]},
        tool("a", "a2", "a2", ["run"]),
    )
    del bad["family"]
    path = tmp_path / "r.json"
    path.write_text(json.dumps(bad))
    with pytest.raises(_family.FamilyError) as err:
        _family.load_registry(path)
    message = str(err.value)
    assert "'family' is missing" in message
    assert "has no 'owns'" in message
    assert "unknown phases fly" in message
    assert "listed twice" in message


def test_unreadable_registry(tmp_path):
    path = tmp_path / "r.json"
    path.write_text("{not json")
    with pytest.raises(_family.FamilyError, match="could not read"):
        _family.load_registry(path)


# -- detection ---------------------------------------------------------------


def test_installed_distribution_is_found_with_its_version(path_dir):
    found = _family.detect(tool("Pytest", "pytest", "no-such-cmd", ["test"]))
    assert found["how"] == "distribution"
    assert found["version"] == pytest.__version__


def test_command_on_path_is_probed_for_its_version(path_dir):
    executable(path_dir, "fake-tool", "#!/bin/sh\necho 'fake-tool 4.5.6'\n")
    entry = tool("Fake", "no-such-dist-xyz", "fake-tool", ["run"])
    assert _family.detect(entry)["version"] is None  # no probe by default
    found = _family.detect(entry, probe=True)
    assert found == {
        "installed": True,
        "how": "path",
        "version": "4.5.6",
        "path": str(path_dir / "fake-tool"),
    }


def test_stale_install_with_a_missing_interpreter_is_broken(path_dir):
    executable(path_dir, "stale", "#!/nowhere/python3.11\nprint('x')\n")
    found = _family.detect(tool("S", "no-such-dist-xyz", "stale", ["run"]), probe=True)
    assert found["installed"] is False
    assert "interpreter /nowhere/python3.11 no longer exists" in found["error"]


def test_command_that_fails_is_broken_with_its_last_line(path_dir):
    executable(path_dir, "crashy", "#!/bin/sh\necho boom >&2\nexit 3\n")
    found = _family.detect(tool("C", "no-such-dist-xyz", "crashy", ["run"]), probe=True)
    assert found["error"].endswith("exited 3: boom")


def test_absent_tool(path_dir):
    found = _family.detect(tool("N", "no-such-dist-xyz", "no-such-cmd", ["run"]))
    assert found == {"installed": False, "how": None, "version": None, "path": None}


# -- inbox -------------------------------------------------------------------


def write(inbox: Path, name: str, doc) -> None:
    (inbox / name).write_text(doc if isinstance(doc, str) else json.dumps(doc))


def test_inbox_reads_the_newest_report_of_each_tool(tmp_path):
    reg = registry(tool("Alpha", "a", "a", ["run"]), tool("Beta", "b", "b", ["test"]))
    write(
        tmp_path,
        "alpha-20261214T100000Z-1.paif.json",
        paif("Alpha", "2026-12-14T10:00:00Z", ["low"]),
    )
    write(
        tmp_path,
        "alpha-20261214T110000Z-2.paif.json",
        paif("Alpha", "2026-12-14T11:00:00.123456789Z", ["high", "high", "info"]),
    )
    write(tmp_path, "beta-20261214T110000Z-3.paif.json", "{broken")
    write(
        tmp_path,
        "beta-20261214T090000Z-4.paif.json",
        paif("Beta", "2026-12-14T09:00:00Z", []),
    )
    write(tmp_path, "gamma-20261214T090000Z-5.paif.json", paif("Gamma", "x", []))
    write(tmp_path, "notes.txt", "ignored")
    view = _family.read_inbox(tmp_path, reg, NOW)
    alpha = view["reports"]["Alpha"]
    assert alpha["reports"] == 2
    assert alpha["latest"]["by_severity"] == {"high": 2, "info": 1}
    assert alpha["latest"]["worst"] == "high"
    assert alpha["latest"]["command"] == "scan"
    # nine fractional digits parse; the age is whole seconds, rounded down
    assert alpha["latest"]["age_seconds"] == 3599
    # Beta's newest file is unreadable, so the next one is used and the
    # broken one is reported.
    assert view["reports"]["Beta"]["latest"]["findings"] == 0
    assert view["unreadable"][0]["file"] == "beta-20261214T110000Z-3.paif.json"
    assert view["other_tools"] == {"gamma": 1}


def test_missing_inbox_is_an_error_naming_the_fix(tmp_path):
    with pytest.raises(_family.FamilyError, match="PAIF_OUTPUT_DIR"):
        _family.read_inbox(tmp_path / "nope", registry(), NOW)


# -- report ------------------------------------------------------------------


def test_report_shows_coverage_and_what_would_fill_the_gaps(path_dir):
    executable(path_dir, "runner", "#!/bin/sh\necho 2.0\n")
    executable(path_dir, "stale", "#!/nowhere/python\n")
    reg = registry(
        tool("Me", "no-such-dist-me", "me", ["build"]),
        tool("Runner", "no-such-dist-r", "runner", ["run"]),
        tool("Stale", "no-such-dist-s", "stale", ["test"]),
    )
    report = _family.build_report("me", version="9.9", registry=reg, env={}, now=NOW)
    status = {t["name"]: t["status"] for t in report["tools"]}
    assert status == {"Me": "this_tool", "Runner": "on_path", "Stale": "broken"}
    assert report["self"] == {"name": "Me", "version": "9.9"}
    assert report["installed"] == 2
    assert report["uncovered_phases"] == ["test"]
    test_phase = report["phases"][2]
    assert test_phase["would_cover"] == ["Stale"]
    assert report["inbox"]["path"] is None
    text = _family.render_text(report)
    assert "Found but not working: 1" in text
    assert "NOT COVERED (install Stale)" in text
    assert "set PAIF_OUTPUT_DIR" in text


def test_unknown_tool_is_an_error():
    with pytest.raises(_family.FamilyError, match="not in the family tool list"):
        _family.build_report("Nobody", registry=registry(), env={})


# -- PAIF block --------------------------------------------------------------


def test_provenance_block_is_compact_and_reads_the_inbox(tmp_path, path_dir):
    reg = registry(
        tool("Me", "no-such-dist-me", "me", ["build"]),
        tool("Other", "no-such-dist-o", "other", ["run"]),
    )
    write(
        tmp_path,
        "other-20261214T110000Z-1.paif.json",
        paif("Other", "2026-12-14T11:00:00Z", ["medium"]),
    )
    block = _family.provenance_block(
        "Me", env={"PAIF_OUTPUT_DIR": str(tmp_path)}, registry=reg
    )
    assert block == {
        "registry_version": "1",
        "installed": [{"name": "Me", "version": None, "phases": ["build"]}],
        "uncovered_phases": ["run", "test"],
        "inbox": {
            "Other": {
                "generated_at": "2026-12-14T11:00:00Z",
                "command": "scan",
                "findings": 1,
                "worst": "medium",
            }
        },
    }


def test_provenance_block_can_be_turned_off_and_never_raises(tmp_path):
    assert _family.provenance_block("Me", env={"PAIF_FAMILY": "off"}) is None
    not_a_dir = tmp_path / "file"
    not_a_dir.write_text("x")
    block = _family.provenance_block(
        "Me",
        env={"PAIF_OUTPUT_DIR": str(not_a_dir)},
        registry=registry(tool("Me", "x", "me", ["build"])),
    )
    assert block["error"].startswith("family scan failed: the findings inbox")


def test_paif_output_dir_not_created_yet_means_no_reports(tmp_path):
    later = tmp_path / "later"
    report = _family.build_report(
        "Me",
        registry=registry(tool("Me", "x", "me", ["build"])),
        env={"PAIF_OUTPUT_DIR": str(later)},
        probe=False,
    )
    assert report["inbox"]["reports"] == {}
    assert "does not exist yet" in report["inbox"]["note"]
    assert "does not exist yet" in _family.render_text(report)
    # An explicit --inbox that does not exist is still an error.
    with pytest.raises(_family.FamilyError):
        _family.build_report(
            "Me",
            registry=registry(tool("Me", "x", "me", ["build"])),
            inbox=str(later),
            env={},
        )


# -- the command -------------------------------------------------------------


def test_family_command_json(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("PAIF_OUTPUT_DIR", raising=False)
    assert cli_main(["family", "--json", "--no-probe", "--inbox", str(tmp_path)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["format"] == "family-report/1"
    assert report["self"]["name"] == "PyTaskWireCheck"
    assert report["inbox"]["source"] == "--inbox"


def test_family_command_missing_inbox_exits_2(tmp_path, capsys):
    assert cli_main(["family", "--inbox", str(tmp_path / "nope")]) == 2
    assert "does not exist" in capsys.readouterr().err


def test_run_writes_text(tmp_path, monkeypatch):
    monkeypatch.setenv("PAIF_OUTPUT_DIR", str(tmp_path))
    out = io.StringIO()
    assert _family.run("PyTaskWireCheck", probe=False, stream=out) == 0
    assert "seen from PyTaskWireCheck" in out.getvalue()
    assert f"({'PAIF_OUTPUT_DIR'})" in out.getvalue()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shebang scripts")
def test_sync_check_passes_for_this_checkout():
    root = REPO.parent
    if not all((root / name).is_dir() for name in ("PyDeepMesh", "StatGuardian")):
        pytest.skip("sibling checkouts are not next to this one")
    import subprocess

    done = subprocess.run(
        [sys.executable, str(REPO / "family" / "sync.py"), "--check"],
        capture_output=True,
        text=True,
        env=dict(os.environ),
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_assure_report_carries_the_family_block_and_parsing_keeps_it(
    tmp_path, monkeypatch
):
    from pytaskwirecheck.paif.model import PaifError, parse_document

    monkeypatch.delenv("PAIF_FAMILY", raising=False)
    monkeypatch.delenv("PAIF_OUTPUT_DIR", raising=False)
    from test_paif_assure import _project

    from pytaskwirecheck.api import Workflow
    from pytaskwirecheck.paif.assure import run_assurance

    root = _project(tmp_path)
    report = run_assurance(Workflow.from_file(root / "pytaskwirecheck.toml")).report
    own = next(s for s in report["sources"] if s["tool"] == "PyTaskWireCheck")
    family = own["provenance"]["family"]
    assert family["registry_version"] == "1"
    assert "PyTaskWireCheck" in {t["name"] for t in family["installed"]}

    doc = {
        "paif_version": "1.0",
        "tool": {"name": "ToolA", "version": "1"},
        "generated_at": "2026-12-14T00:00:00Z",
        "findings": [],
        "provenance": {"command": ["toola"], "inputs": [], "family": {"x": 1}},
    }
    assert parse_document(doc).provenance.family == {"x": 1}
    doc["provenance"]["family"] = ["not", "an", "object"]
    with pytest.raises(PaifError, match="family: expected an object"):
        parse_document(doc)


@pytest.mark.parametrize(
    ("output", "version"),
    [
        ("tool 1.2.3", "1.2.3"),
        ("v0.5.0-rc1 (abc)", "0.5.0-rc1"),
        ("PyStreamXL 6.3.0\n", "6.3.0"),
        ("build abc1.2 then 3.4", "3.4"),
        ("no version here 7", None),
    ],
)
def test_version_is_read_from_version_output(output, version):
    match = _family._VERSION_RE.search(output)
    assert (match.group(1) if match else None) == version
