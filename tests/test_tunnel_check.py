"""Tunnel health check (lib/alerts.py _check_tunnel_units). Hermetic: ALERTS_DIR in tmp, systemctl faked.

2026-11-30: a disabled 'cloudflared' unit (the tunnel runs as 'clanker-tunnel') raised a critical
'cloudflared-down' for 20 days. `systemctl is-active` says "inactive" for a missing unit too, so the
"absent" branch never ran. Only an enabled unit that is not active is an outage."""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import alerts  # noqa: E402


@pytest.fixture
def adir(tmp_path, monkeypatch):
    d = tmp_path / "alerts"
    d.mkdir()
    monkeypatch.setattr(alerts, "ALERTS_DIR", str(d))
    return d


def fake_systemctl(monkeypatch, units):
    """units: name -> (LoadState, UnitFileState, ActiveState). Printed in systemd's own order
    (Load, Active, UnitFile), not the order the properties were asked for."""
    def run(cmd, **kw):
        assert cmd[:2] == ["systemctl", "show"]
        load, filestate, active = units.get(cmd[2], ("not-found", "", "inactive"))
        out = f"LoadState={load}\nActiveState={active}\nUnitFileState={filestate}\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
    monkeypatch.setattr(alerts.subprocess, "run", run)


def test_disabled_inactive_unit_is_absent_and_clears_old_alert(adir, monkeypatch):
    alerts._create_alert("cloudflared-down", "critical", "tunnel-check", "old false alarm")
    fake_systemctl(monkeypatch, {"clanker-tunnel": ("loaded", "enabled", "active"),
                                 "cloudflared": ("loaded", "disabled", "inactive")})
    results = {}
    alerts._check_tunnel_units(results)
    assert results == {"clanker-tunnel": {"status": "ok"}, "cloudflared": {"status": "absent"}}
    assert not (adir / "cloudflared-down.json").exists()


def test_missing_unit_is_absent(adir, monkeypatch):
    fake_systemctl(monkeypatch, {"clanker-tunnel": ("loaded", "enabled", "active")})
    results = {}
    alerts._check_tunnel_units(results)
    assert results["cloudflared"] == {"status": "absent"}
    assert not (adir / "cloudflared-down.json").exists()


@pytest.mark.parametrize("active", ["inactive", "failed", "activating"])
def test_enabled_unit_not_active_is_critical(adir, monkeypatch, active):
    fake_systemctl(monkeypatch, {"clanker-tunnel": ("loaded", "enabled", active)})
    results = {}
    alerts._check_tunnel_units(results, units=("clanker-tunnel",))
    assert results["clanker-tunnel"] == {"status": "critical"}
    assert (adir / "clanker-tunnel-down.json").exists()
