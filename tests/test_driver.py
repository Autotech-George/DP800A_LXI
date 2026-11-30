import pytest

from dp800a.driver import DP800ADriver, DriverError
from dp800a.models import AppConfig, ChannelLimits

from fake_visa import fake_opener


def make_driver(raw_enabled: bool = False) -> DP800ADriver:
    cfg = AppConfig(
        limits={
            "1": ChannelLimits(max_voltage=10.0, max_current=2.0),
            "2": ChannelLimits(max_voltage=30.0, max_current=2.0),
            "3": ChannelLimits(max_voltage=30.0, max_current=2.0),
        },
        raw_scpi_enabled=raw_enabled,
    )
    return DP800ADriver(cfg, opener=fake_opener())


def test_connect_and_idn():
    d = make_driver()
    idn = d.connect("TCPIP0::FAKE::INSTR")
    assert "RIGOL" in idn
    assert d.is_connected()
    d.disconnect()
    assert not d.is_connected()


def test_apply_and_measure_roundtrip():
    d = make_driver()
    d.connect("FAKE")
    d.apply(1, 5.0, 1.0)
    d.set_output(1, True)
    m = d.measure(1)
    assert m.voltage == pytest.approx(5.0)
    assert m.current == pytest.approx(1.0)
    assert m.power == pytest.approx(5.0)
    sv, si = d.get_setpoint(1)
    assert sv == pytest.approx(5.0) and si == pytest.approx(1.0)
    assert d.get_output(1) is True


def test_safety_caps_enforced():
    d = make_driver()
    d.connect("FAKE")
    with pytest.raises(DriverError):
        d.apply(1, 11.0, 1.0)  # exceeds max_voltage=10.0
    with pytest.raises(DriverError):
        d.apply(1, 5.0, 2.5)  # exceeds max_current=2.0


def test_invalid_channel():
    d = make_driver()
    d.connect("FAKE")
    with pytest.raises(DriverError):
        d.apply(7, 1.0, 1.0)


def test_ovp_ocp_roundtrip():
    d = make_driver()
    d.connect("FAKE")
    d.set_ovp(2, 12.5)
    d.set_ovp_enabled(2, True)
    val, en = d.get_ovp(2)
    assert val == pytest.approx(12.5) and en is True
    d.set_ocp(2, 1.5)
    d.set_ocp_enabled(2, True)
    val, en = d.get_ocp(2)
    assert val == pytest.approx(1.5) and en is True


def test_tracking_toggle():
    d = make_driver()
    d.connect("FAKE")
    d.set_tracking(True)
    assert d.get_tracking() is True
    d.set_tracking(False)
    assert d.get_tracking() is False


def test_save_recall():
    d = make_driver()
    d.connect("FAKE")
    d.apply(1, 3.3, 0.5)
    d.save(1)
    d.apply(1, 1.0, 0.1)
    d.recall(1)
    sv, si = d.get_setpoint(1)
    assert sv == pytest.approx(3.3) and si == pytest.approx(0.5)


def test_raw_scpi_disabled_by_default():
    d = make_driver(raw_enabled=False)
    d.connect("FAKE")
    with pytest.raises(DriverError):
        d.raw_write("APPL CH1,1.0,0.1")


def test_raw_scpi_enabled():
    d = make_driver(raw_enabled=True)
    d.connect("FAKE")
    d.raw_write("APPL CH1,2.0,0.2")
    sv, si = d.get_setpoint(1)
    assert sv == pytest.approx(2.0) and si == pytest.approx(0.2)


def test_snapshot_when_disconnected():
    d = make_driver()
    snap = d.snapshot()
    assert snap.connected is False
    assert snap.channels == []


def test_snapshot_when_connected():
    d = make_driver()
    d.connect("FAKE")
    d.apply(1, 5.0, 1.0)
    d.set_output(1, True)
    snap = d.snapshot()
    assert snap.connected is True
    assert len(snap.channels) == 3
    ch1 = next(c for c in snap.channels if c.channel == 1)
    assert ch1.output_on is True
    assert ch1.measurement.voltage == pytest.approx(5.0)


def test_snapshot_drops_dead_session():
    """If every channel query fails (e.g. the VISA session handle was closed
    underneath us), snapshot must report disconnected instead of a frozen
    connected-with-no-channels state."""
    d = make_driver()
    d.connect("FAKE")

    def dead(_cmd):
        raise RuntimeError("Invalid session handle. The resource might be closed.")

    d._inst.query = dead  # type: ignore[union-attr]
    d._inst.write = dead  # type: ignore[union-attr]
    snap = d.snapshot()
    assert snap.connected is False
    assert not d.is_connected()


def test_snapshot_keeps_session_when_only_ch3_missing():
    """2-channel models: CH3 failing alone must not drop the connection."""
    d = make_driver()
    d.connect("FAKE")
    inst = d._inst
    real_query = inst.query

    def no_ch3(cmd):
        if "CH3" in cmd:
            raise RuntimeError("timeout")
        return real_query(cmd)

    inst.query = no_ch3  # type: ignore[union-attr]
    snap = d.snapshot()
    assert snap.connected is True
    assert [c.channel for c in snap.channels] == [1, 2]
    assert d.is_connected()


def test_open_resource_sets_open_timeout(monkeypatch):
    import sys
    import types

    from dp800a import driver as drvmod

    seen = {}

    class _RM:
        def __init__(self, *_a):
            pass

        def open_resource(self, resource, open_timeout=0):
            seen["open_timeout"] = open_timeout
            return types.SimpleNamespace()

    monkeypatch.setitem(sys.modules, "pyvisa", types.SimpleNamespace(ResourceManager=_RM))
    drvmod._open_resource("TCPIP0::x::INSTR")
    assert seen["open_timeout"] == drvmod.OPEN_TIMEOUT_MS > 0


def _count_queries(d):
    inst = d._inst
    real = inst.query
    log = []

    def counting(cmd):
        log.append(cmd)
        return real(cmd)

    inst.query = counting
    return log


def test_fast_snapshot_uses_few_queries_and_cache():
    d = make_driver()
    d.connect("FAKE")
    d.apply(2, 12.0, 0.5)
    d.set_output(2, True)
    log = _count_queries(d)

    first = d.snapshot(fast=True)  # cold cache: reads everything once
    assert len(first.channels) == 3
    log.clear()
    snap = d.snapshot(fast=True)  # warm cache: OUTP? + MEAS:ALL? per channel
    assert sorted(log) == sorted(
        [f"OUTP? CH{c}" for c in (1, 2, 3)] + [f"MEAS:ALL? CH{c}" for c in (1, 2, 3)]
    )
    ch2 = next(c for c in snap.channels if c.channel == 2)
    assert ch2.output_on is True
    assert ch2.set_voltage == pytest.approx(12.0)
    assert ch2.measurement.voltage == pytest.approx(12.0)
    assert ch2.measurement.power == pytest.approx(6.0)

    # Full snapshot (REST / MCP status) still re-reads everything.
    log.clear()
    d.snapshot()
    assert any(cmd.startswith("APPL?") for cmd in log)


def test_fast_snapshot_reflects_writes_immediately():
    d = make_driver()
    d.connect("FAKE")
    d.snapshot(fast=True)
    d.apply(1, 3.3, 0.1)
    d.set_ovp(1, 4.0)
    snap = d.snapshot(fast=True)
    ch1 = next(c for c in snap.channels if c.channel == 1)
    assert ch1.set_voltage == pytest.approx(3.3)
    assert ch1.ovp_value == pytest.approx(4.0)


def test_fast_snapshot_refreshes_one_stale_channel_per_call(monkeypatch):
    from dp800a import driver as drvmod

    d = make_driver()
    d.connect("FAKE")
    d.snapshot(fast=True)
    log = _count_queries(d)
    monkeypatch.setattr(drvmod, "SLOW_FIELDS_MAX_AGE_S", -1.0)  # everything stale
    d.snapshot(fast=True)
    assert sum(cmd.startswith("APPL?") for cmd in log) == 1


def test_fast_snapshot_falls_back_without_meas_all():
    d = make_driver()
    d.connect("FAKE")
    inst = d._inst
    real = inst.query
    inst.query = lambda cmd: "" if cmd.startswith("MEAS:ALL?") else real(cmd)
    d.apply(1, 5.0, 1.0)
    d.set_output(1, True)
    snap = d.snapshot(fast=True)
    ch1 = next(c for c in snap.channels if c.channel == 1)
    assert ch1.measurement.voltage == pytest.approx(5.0)
    assert d._meas_all_ok is False
