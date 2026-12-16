import importlib.util
import json
import os
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

TOOLS = Path(__file__).parent.parent / "tools"


def load_tool(name, monkeypatch, tmp_path):
    monkeypatch.setenv("SOLOIST_ROOT", str(tmp_path / "opt"))
    monkeypatch.setenv("SOLOIST_CONSENT", str(tmp_path / "consent"))
    loader = SourceFileLoader(name.replace("-", "_"), str(TOOLS / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_parse_version_real_output(monkeypatch, tmp_path):
    su = load_tool("soloist-update", monkeypatch, tmp_path)
    version, build = su.parse_version(
        "soloist 1.3.7.345 build 1787077868 (20260818) (gb24005ef46) (linux/aarch64)"
    )
    assert version == "1.3.7.345" and build == 1787077868.0
    version, build = su.parse_version("soloist 2.0.0 (20261201)")
    assert version == "2.0.0" and build is not None
    assert su.parse_version("nothing useful") == (None, None)


def test_days_left(monkeypatch, tmp_path):
    su = load_tool("soloist-update", monkeypatch, tmp_path)
    assert su.days_left(None) is None
    assert 59.9 < su.days_left(time.time() - 30 * 86400) < 60.1


def test_check_elf(monkeypatch, tmp_path):
    su = load_tool("soloist-update", monkeypatch, tmp_path)
    good = tmp_path / "good"
    good.write_bytes(b"\x7fELF\x02\x01\x01" + b"\0" * 11 + (0x3E).to_bytes(2, "little"))
    su.check_elf(good, "x86_64")
    with pytest.raises(ValueError, match="machine"):
        su.check_elf(good, "arm64")
    bad = tmp_path / "bad"
    bad.write_bytes(b"#!/bin/sh\necho hi\n" + b"\0" * 10)
    with pytest.raises(ValueError, match="ELF"):
        su.check_elf(bad, "x86_64")


def test_install_requires_consent(monkeypatch, tmp_path):
    su = load_tool("soloist-update", monkeypatch, tmp_path)
    with pytest.raises(SystemExit, match="consent"):
        su.install()


def test_rollback_swaps_current_and_previous(monkeypatch, tmp_path):
    su = load_tool("soloist-update", monkeypatch, tmp_path)
    root = Path(os.environ["SOLOIST_ROOT"])
    for name, version in (("aaa", "1.0"), ("bbb", "2.0")):
        rel = root / "releases" / name
        rel.mkdir(parents=True)
        (rel / "soloist").write_text("bin")
        (rel / "metadata.json").write_text(json.dumps({"version": version}))
    su.swap_link("current", root / "releases" / "bbb")
    su.swap_link("previous", root / "releases" / "aaa")
    monkeypatch.setattr("sys.argv", ["soloist-update", "rollback"])
    assert su.main() == 0
    assert (root / "current").resolve().name == "aaa"
    assert (root / "previous").resolve().name == "bbb"
    assert json.loads((root / "metadata.json").read_text())["version"] == "1.0"


def test_health_check_rules(monkeypatch, tmp_path):
    hc = load_tool("sonspotplay-health", monkeypatch, tmp_path)
    now = time.time()
    healthy = {"soloist_connected": True, "sonos_last_ok": now - 60,
               "soloist_build": {"installed": True, "days_left": 60}}
    assert hc.check(healthy) == []
    assert hc.check(None) == ["bridge not answering on :8097"]
    sick = dict(healthy, soloist_connected=False, sonos_last_ok=now - 3600,
                soloist_build={"installed": True, "days_left": 5})
    problems = " | ".join(hc.check(sick))
    assert "soloist" in problems and "expires in 5" in problems and "Sonos" in problems


def test_report_script_is_valid_shell():
    import shutil
    import subprocess

    script = Path(__file__).parent.parent / "tools" / "sonspotplay-report"
    if shutil.which("sh") is None:
        pytest.skip("no sh")
    assert subprocess.run(["sh", "-n", str(script)], check=False).returncode == 0
    assert "REDACTED" in script.read_text()
