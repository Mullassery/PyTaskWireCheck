"""The CI exit-code contract: 0 pass, 1 policy violation, 2 no verdict.

See "CI Exit Codes & Failure Modes" in the README. Missing or unreadable
evidence has to be 2; it must never look like a pass.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from pytaskwirecheck import cli
from pytaskwirecheck.cli import main

PY = sys.executable


def _config(tmp_path, monkeypatch, text):
    (tmp_path / "pytaskwirecheck.toml").write_text(text)
    monkeypatch.chdir(tmp_path)


def _doc(path, severity="low"):
    path.write_text(
        json.dumps(
            {
                "paif_version": "1.0",
                "tool": {"name": "ToolA", "version": "1"},
                "generated_at": "2026-12-13T00:00:00Z",
                "findings": [
                    {
                        "rule_id": "A.1",
                        "severity": severity,
                        "category": "data_quality",
                        "resource": {"id": "dataset:a", "type": "dataset"},
                        "message": "m",
                        "fingerprint": "sha256:" + "a" * 64,
                    }
                ],
            }
        )
    )
    return str(path)


def test_collect_pass_and_violation(tmp_path):
    assert main(["assure", "collect", _doc(tmp_path / "a.paif.json")]) == 0
    assert main(["assure", "collect", _doc(tmp_path / "b.paif.json", "high")]) == 1


@pytest.mark.parametrize("fail_on", ["never", "critical", "high"])
@pytest.mark.parametrize("gap", ["invalid", "missing"])
def test_collect_with_a_gap_is_2_at_every_threshold(tmp_path, fail_on, gap):
    """2 also wins over a violation: 1 promises a complete result."""
    good = _doc(tmp_path / "good.paif.json", "critical")
    bad = tmp_path / "bad.paif.json"
    if gap == "invalid":
        bad.write_text("{not json")
    assert main(["assure", "collect", good, str(bad), "--fail-on", fail_on]) == 2


@pytest.mark.parametrize("fail_on", ["never", "critical", "high"])
def test_expected_tool_that_never_reported_is_2(tmp_path, fail_on):
    _doc(tmp_path / "a.paif.json")
    args = ["assure", "collect", "--inbox", str(tmp_path), "--expect", "ToolB"]
    assert main([*args, "--fail-on", fail_on]) == 2


def test_empty_or_absent_inbox_is_2(tmp_path, capsys):
    assert main(["assure", "collect", "--inbox", str(tmp_path)]) == 2
    assert "nothing to gate on" in capsys.readouterr().err
    missing = str(tmp_path / "nope")
    assert main(["assure", "collect", "--inbox", missing, "--fail-on", "never"]) == 2


@pytest.mark.parametrize("tool_exit,expected", [(1, 0), (2, 2)])
def test_a_tools_own_exit_code_is_read_by_the_contract(
    tmp_path, monkeypatch, tool_exit, expected
):
    """A tool that exits 1 finished and reported; one that exits 2 did not."""
    _doc(tmp_path / "src.json")
    script = (
        "import shutil,sys; shutil.copy('src.json','a.paif.json'); sys.exit(%d)"
        % tool_exit
    )
    _config(
        tmp_path,
        monkeypatch,
        f'[tasks.a]\ncommand = ["{PY}", "-c", "{script}"]\n'
        'paif_report = "a.paif.json"\ncache = false\n',
    )
    assert main(["assure", "run", "--fail-on", "critical"]) == expected


def test_assure_run_unknown_task_is_2(tmp_path, monkeypatch, capsys):
    _config(tmp_path, monkeypatch, f'[tasks.a]\ncommand = ["{PY}", "-c", "pass"]\n')
    assert main(["assure", "run", "ghost"]) == 2
    assert "unknown task: ghost" in capsys.readouterr().err


CYCLE = (
    '[tasks.a]\ncommand = ["true"]\ndepends_on = ["b"]\n'
    '[tasks.b]\ncommand = ["true"]\ndepends_on = ["a"]\n'
)


@pytest.mark.parametrize("text", [CYCLE, "[tasks.a\n", "[tasks.a]\ncommand = 1\n"])
@pytest.mark.parametrize("command", ["validate", "run", "plan", "graph"])
def test_bad_config_or_graph_is_2(tmp_path, monkeypatch, text, command):
    _config(tmp_path, monkeypatch, text)
    assert main([command]) == 2


def test_history_does_not_hide_a_broken_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["history"]) == 0  # no configuration: the documented fallback
    assert main(["--config", "nope.toml", "history"]) == 2
    _config(tmp_path, monkeypatch, "[tasks.a\n")
    assert main(["history"]) == 2


def test_fail_fast_is_a_failure_not_an_interruption(tmp_path, monkeypatch):
    _config(
        tmp_path,
        monkeypatch,
        f'[tasks.a]\ncommand = ["{PY}", "-c", "raise SystemExit(1)"]\n'
        f'[tasks.b]\ncommand = ["{PY}", "-c", "pass"]\ndepends_on = ["a"]\n',
    )
    assert main(["run", "--quiet", "--fail-fast"]) == 1


@pytest.mark.parametrize(
    "error,expected",
    [(RuntimeError("x"), 2), (OSError("disk"), 2), (KeyboardInterrupt(), 130)],
)
def test_crash_is_2_and_interrupt_is_130(monkeypatch, error, expected):
    def boom(args):
        raise error

    monkeypatch.setattr(cli, "cmd_validate", boom)
    assert main(["validate"]) == expected


@pytest.mark.skipif(os.name == "nt", reason="POSIX pipes")
def test_closed_pipe_is_not_a_pass(tmp_path):
    read_end, write_end = os.pipe()
    os.close(read_end)
    path = _doc(tmp_path / "a.paif.json", "high")
    try:
        done = subprocess.run(
            [PY, "-u", "-m", "pytaskwirecheck", "assure", "collect", path, "--json"],
            stdout=write_end,
            stderr=subprocess.PIPE,
            timeout=60,
        )
    finally:
        os.close(write_end)
    assert done.returncode == 2, done.stderr
