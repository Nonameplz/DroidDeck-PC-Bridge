"""Unit tests for ADB output parsing and phantom process status helpers."""

from __future__ import annotations

from ddbg.adb import PhantomStatus, parse_devices_output


def test_parse_devices_output_real_samples() -> None:
    sample = """* daemon not running; starting now at tcp:5037
* daemon started successfully
List of devices attached
f53690d7               device product:zorn model:24117RK2CC device:zorn transport_id:1
emulator-5554          unauthorized transport_id:2
"""
    devices = parse_devices_output(sample)
    assert len(devices) == 2
    assert devices[0].serial == "f53690d7"
    assert devices[0].state == "device"
    assert devices[0].model == "24117RK2CC"
    assert devices[0].device == "zorn"
    assert devices[1].serial == "emulator-5554"
    assert devices[1].state == "unauthorized"


def test_phantom_status_flags() -> None:
    assert PhantomStatus("2147483647", None).limit_relaxed is True
    assert PhantomStatus("2147483647", None).monitor_disabled is False
    assert PhantomStatus("2147483647", "false").monitor_disabled is True
    assert PhantomStatus(None, None).limit_relaxed is False
    assert PhantomStatus("32", "true").limit_relaxed is False
