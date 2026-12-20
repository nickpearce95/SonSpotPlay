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
    monkeypatch.setenv("SOLOIST_STATE", str(tmp_path / "state.json"))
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
    assert su.main(["rollback"]) == 0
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


# --- updater: backoff, safe ensure, health-gated rollback --------------------

def _installed(su, root, version="1.0", left_days=60.0, etag="e1", name="aaa"):
    rel = root / "releases" / name
    rel.mkdir(parents=True, exist_ok=True)
    (rel / "soloist").write_text("bin")
    meta = {"version": version, "etag": etag, "sha256": name,
            "build_timestamp": time.time() - (90 - left_days) * 86400}
    (rel / "metadata.json").write_text(json.dumps(meta))
    su.swap_link("current", rel)
    (root / "metadata.json").write_text(json.dumps(meta))
    return meta


def test_failed_download_backs_off(monkeypatch, tmp_path):
    su = load_tool("soloist-update", monkeypatch, tmp_path)
    calls = []

    def bad_install(_allow_avx=False):
        calls.append(1)
        raise SystemExit("this build uses 12 AVX instructions")

    monkeypatch.setattr(su, "install", bad_install)
    assert su.main(["ensure"]) == 2  # nothing installed and nothing to fall back on
    state = su.load_state()
    assert state["failures"] == 1 and "AVX" in state["last_error"]
    assert 14 * 60 < su.cooling_down() <= 15 * 60
    assert su.main(["ensure"]) == 2 and len(calls) == 1  # no second download
    # force ignores the backoff
    assert su.main(["force"]) == 2 and len(calls) == 2
    assert su.load_state()["failures"] == 2


def test_backoff_doubles_and_caps(monkeypatch, tmp_path):
    su = load_tool("soloist-update", monkeypatch, tmp_path)
    waits = [su.record_failure("x") for _ in range(10)]
    assert waits[:3] == [900, 1800, 3600] and waits[-1] == 6 * 3600


def test_success_clears_backoff_but_keeps_bad_builds(monkeypatch, tmp_path):
    su = load_tool("soloist-update", monkeypatch, tmp_path)
    su.record_failure("x")
    su.remember_bad_build({"etag": "bad1", "sha256": "s", "version": "9"})
    su.record_success()
    assert su.cooling_down() == 0 and su.bad_etags() == {"bad1"}


def test_ensure_never_blocks_a_build_that_still_runs(monkeypatch, tmp_path):
    su = load_tool("soloist-update", monkeypatch, tmp_path)
    root = Path(os.environ["SOLOIST_ROOT"])
    _installed(su, root, left_days=0.5)  # due for replacement, but it still runs
    monkeypatch.setattr(su, "run_version", lambda _b: (0, "soloist 1.0"))
    monkeypatch.setattr(su, "install", lambda _a=False: (_ for _ in ()).throw(OSError("offline")))
    assert su.main(["ensure"]) == 0
    assert su.load_state()["failures"] == 1


def test_ensure_with_a_healthy_build_downloads_nothing(monkeypatch, tmp_path):
    su = load_tool("soloist-update", monkeypatch, tmp_path)
    root = Path(os.environ["SOLOIST_ROOT"])
    _installed(su, root, left_days=40)
    monkeypatch.setattr(su, "run_version", lambda _b: (0, "soloist 1.0"))
    monkeypatch.setattr(su, "install", lambda _a=False: pytest.fail("should not download"))
    assert su.main(["ensure"]) == 0


def test_expired_build_and_failed_download_means_no_start(monkeypatch, tmp_path):
    su = load_tool("soloist-update", monkeypatch, tmp_path)
    root = Path(os.environ["SOLOIST_ROOT"])
    _installed(su, root, left_days=-1)
    monkeypatch.setattr(su, "run_version", lambda _b: (su.EXIT_EXPIRED, "expired"))
    monkeypatch.setattr(su, "install", lambda _a=False: (_ for _ in ()).throw(OSError("offline")))
    assert su.main(["ensure"]) == 1


def test_install_refuses_with_an_unset_clock(monkeypatch, tmp_path):
    su = load_tool("soloist-update", monkeypatch, tmp_path)
    (tmp_path / "consent").write_text("ok")
    monkeypatch.setattr(su.time, "time", lambda: 1_000_000_000.0)  # 2001
    monkeypatch.setattr(su, "download", lambda *a: pytest.fail("should not download"))
    with pytest.raises(SystemExit, match="clock"):
        su.install()


def _refresh_setup(monkeypatch, tmp_path, remote="e2", healthy_after=False):
    su = load_tool("soloist-update", monkeypatch, tmp_path)
    root = Path(os.environ["SOLOIST_ROOT"])
    _installed(su, root, version="1.0", etag="e1", name="aaa")
    events = []

    def fake_install(_allow_avx=False):
        events.append("install")
        su.swap_link("previous", root / "releases" / "aaa")
        return _installed(su, root, version="2.0", etag=remote, name="bbb")

    checks = []

    def connected():
        checks.append(1)
        return True if len(checks) == 1 else healthy_after  # healthy before the update

    monkeypatch.setattr(su, "remote_etag", lambda _a: remote)
    monkeypatch.setattr(su, "arch", lambda: "x86_64")
    monkeypatch.setattr(su, "install", fake_install)
    monkeypatch.setattr(su, "restart_services", lambda: events.append("restart"))
    monkeypatch.setattr(su, "soloist_connected", connected)
    monkeypatch.setattr(su.time, "sleep", lambda _s: None)
    monkeypatch.setattr(su, "HEALTH_WAIT_S", 0.05)
    return su, root, events


def test_refresh_keeps_a_new_build_that_connects(monkeypatch, tmp_path):
    su, root, events = _refresh_setup(monkeypatch, tmp_path, healthy_after=True)
    assert su.main(["refresh", "--restart"]) == 0
    assert events == ["install", "restart"]
    assert (root / "current").resolve().name == "bbb"


def test_refresh_rolls_back_a_build_that_never_connects(monkeypatch, tmp_path):
    su, root, events = _refresh_setup(monkeypatch, tmp_path, healthy_after=False)
    assert su.main(["refresh", "--restart"]) == 1
    assert events == ["install", "restart", "restart"]
    assert (root / "current").resolve().name == "aaa"
    assert json.loads((root / "metadata.json").read_text())["version"] == "1.0"
    assert su.bad_etags() == {"e2"}
    # the next day Spotify still serves it: nothing is downloaded
    events.clear()
    assert su.main(["refresh", "--restart"]) == 0
    assert events == []


def test_health_system_rules(monkeypatch, tmp_path):
    from collections import namedtuple

    hc = load_tool("sonspotplay-health", monkeypatch, tmp_path)
    Usage = namedtuple("Usage", "total used free")
    gb = 1024 ** 3
    fine = dict(disk=lambda: Usage(8 * gb, 2 * gb, 6 * gb), synced=lambda: True,
                uptime=lambda: 7200.0, update_state=lambda: {})
    assert hc.system_problems(**fine) == []
    full = dict(fine, disk=lambda: Usage(8 * gb, 8 * gb - 100 * 1024 ** 2, 100 * 1024 ** 2))
    assert "disk nearly full" in hc.system_problems(**full)[0]
    assert hc.system_problems(**dict(fine, synced=lambda: False)) == [
        "clock not synced to network time"]
    # just booted: give NTP time
    assert hc.system_problems(**dict(fine, synced=lambda: False, uptime=lambda: 60.0)) == []
    failing = dict(fine, update_state=lambda: {"failures": 3, "last_error": "offline"})
    assert "failed 3 times" in hc.system_problems(**failing)[0]
    assert hc.system_problems(**dict(fine, update_state=lambda: {"failures": 2})) == []


def test_health_reads_env_from_credentials(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    (creds / "health.env").write_text("HC_URL=https://hc-ping.example/abc\n")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(creds))
    hc = load_tool("sonspotplay-health", monkeypatch, tmp_path)
    assert hc.load_env(hc.ENV_FILE)["HC_URL"] == "https://hc-ping.example/abc"


def test_report_redacts_secrets(tmp_path):
    import subprocess
    import sys

    script = (TOOLS / "sonspotplay-report").read_text()
    snippet = script.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    (tmp_path / "redact.py").write_text(snippet)
    key = tmp_path / "key"
    key.write_text("sk_live_abcdefgh12345\n")
    env = tmp_path / "health.env"
    env.write_text("# comment\nHC_URL=https://hc-ping.example/uuid-1234\n")
    report = tmp_path / "report.txt"
    report.write_text(
        "key sk_live_abcdefgh12345 here\nping https://hc-ping.example/uuid-1234/fail\n"
        "ExecStart=/usr/bin/cloudflared tunnel run --token eyJhIjoiYWJjZGVmZ2hpams\n"
    )
    subprocess.run([sys.executable, "-I", str(tmp_path / "redact.py"), str(key), str(env),
                    str(report)], check=True)
    text = report.read_text()
    assert "sk_live" not in text and "uuid-1234" not in text and "eyJh" not in text
    assert "[REDACTED API KEY]" in text and "[REDACTED HEALTH URL]" in text


def test_soloist_cache_meets_soloist_minimum_and_lives_on_disk():
    # Soloist exits with "--cache-size must be 0 (no limit) or >= 100" otherwise
    import re
    run = (TOOLS / "soloist-run").read_text()
    default = int(re.search(r'SOLOIST_CACHE_MB:-(\d+)', run).group(1))
    assert default >= 100
    assert "/run/" not in re.search(r'^CACHE_DIR=.*$', run, re.M).group(0)
    unit = (TOOLS.parent / "deploy/systemd/soloist.service").read_text()
    assert "CacheDirectory=sonspotplay" in unit


def test_start_limit_settings_are_in_the_unit_section():
    # systemd ignores StartLimitIntervalSec under [Service] (and logs a warning)
    for unit in (TOOLS.parent / "deploy").rglob("*.service"):
        section = None
        for line in unit.read_text().splitlines():
            if line.startswith("["):
                section = line
            elif line.startswith("StartLimit"):
                assert section == "[Unit]", unit.name


def test_soloist_restarts_with_its_pulseaudio():
    unit = (TOOLS.parent / "deploy/systemd/soloist.service").read_text()
    assert "PartOf=sonspotplay-pulse.service" in unit
