"""The Monitoring tile's endpoint: owner-only, serves a background loop's latest reading (app/monitor.py) so
the request path never does a live sensor read (nvidia-smi's subprocess spawn) and always returns instantly."""
from app.monitor import Monitor, SMOOTH_WINDOW, _collect

BASE = "/api/owner"


def test_monitoring_is_owner_only(guest_client):
    assert guest_client.get(f"{BASE}/monitoring").status_code == 403


def test_monitoring_shape(owner_client):
    r = owner_client.get(f"{BASE}/monitoring")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"cpu", "gpu", "mem", "load"}
    assert "percent" in body["cpu"] and "per_core" in body["cpu"] and "temp" in body["cpu"]
    assert "package" in body["cpu"]["temp"] and "chiplets" in body["cpu"]["temp"]
    assert set(body["mem"]) == {"total", "used", "available", "swap_total", "swap_used", "buffers", "cached"}
    assert len(body["load"]) == 3
    # gpu is None on a machine without nvidia-smi — either is valid, but if present it must be fully shaped
    if body["gpu"] is not None:
        assert set(body["gpu"]) == {"name", "percent", "temp", "mem_used_mb", "mem_total_mb",
                                     "power_w", "power_limit_w", "clock_sm_mhz", "clock_mem_mhz", "fan_percent"}


def test_cpu_percent_needs_a_second_reading():
    """The very first read of /proc/stat has no prior sample to diff against, so percent is None until a
    second read — a fresh service start briefly shows '—' on the tile, by design, not a bug. Exercised at the
    collection function directly, not the endpoint: the background loop is already running for the whole
    test (started by the app's own lifespan), which makes the endpoint's exact timing non-deterministic."""
    from app import monitor
    monitor._prev_cpu.clear()
    first = _collect()
    assert first["cpu"]["percent"] is None
    second = _collect()
    assert second["cpu"]["percent"] is not None


def test_endpoint_falls_back_to_a_direct_read_when_the_background_loop_hasnt_populated_yet(owner_client):
    """Covers the startup window before the loop's first tick — the endpoint must still return something
    usable, not block forever or error."""
    mon = owner_client.app.state.monitor
    prior = mon.latest
    mon.latest = None
    try:
        body = owner_client.get(f"{BASE}/monitoring").json()
        assert set(body) == {"cpu", "gpu", "mem", "load"}
    finally:
        mon.latest = prior


def test_endpoint_serves_the_cached_reading_as_is(owner_client):
    """Once the background loop has a reading, the endpoint must serve it verbatim — no live read in the
    request path — even though a fresh collection would look completely different from this sentinel."""
    mon = owner_client.app.state.monitor
    prior = mon.latest
    mon.latest = {"cpu": "sentinel", "gpu": None, "mem": "sentinel", "load": [0, 0, 0]}
    try:
        assert owner_client.get(f"{BASE}/monitoring").json() == mon.latest
    finally:
        mon.latest = prior


def test_background_loop_populates_latest_on_its_own(owner_client):
    """The whole point of the background loop: without any request ever calling snapshot() directly, `latest`
    should fill in by itself shortly after startup."""
    import time
    mon = owner_client.app.state.monitor
    for _ in range(100):                      # up to ~2s — well over the loop's 1s interval
        if mon.latest is not None:
            break
        time.sleep(0.02)
    assert mon.latest is not None


def _fake_reading(cpu_pct, per_core, gpu_pct, cpu_temp=55.0, gpu_temp=48.0, power_w=120.0):
    return {
        "cpu": {"percent": cpu_pct, "per_core": per_core, "temp": {"package": cpu_temp, "chiplets": []}},
        "gpu": None if gpu_pct is False else {
            "name": "RTX 3080 Ti", "percent": gpu_pct, "temp": gpu_temp,
            "mem_used_mb": 2000.0, "mem_total_mb": 12288.0,
            "power_w": power_w, "power_limit_w": 350.0,
            "clock_sm_mhz": 2010.0, "clock_mem_mhz": 9501.0, "fan_percent": 30.0,
        },
        "mem": {"total": 1000, "used": 400, "available": 600, "swap_total": 0, "swap_used": 0, "buffers": 10, "cached": 20},
        "load": [0.5, 0.4, 0.3],
    }


def test_monitor_smooth_rolls_over_window_and_keeps_temps_live():
    mon = Monitor()
    assert SMOOTH_WINDOW == 5

    # Startup tick: CPU percent and per-core are None, GPU percent is present
    r0 = mon._smooth(_fake_reading(None, [None, None], 50.0, cpu_temp=61.5, gpu_temp=49.0, power_w=155.0))
    assert r0["cpu"]["percent"] is None
    assert r0["cpu"]["per_core"] == [None, None]
    assert r0["gpu"]["percent"] == 50.0
    assert r0["cpu"]["temp"]["package"] == 61.5
    assert r0["gpu"]["temp"] == 49.0
    assert r0["gpu"]["power_w"] == 155.0

    # Subsequent ticks average only non-None samples in the window
    r1 = mon._smooth(_fake_reading(10.0, [20.0, 0.0], 10.0, cpu_temp=62.5, gpu_temp=51.0, power_w=110.0))
    assert r1["cpu"]["percent"] == 10.0
    assert r1["cpu"]["per_core"] == [20.0, 0.0]
    assert r1["gpu"]["percent"] == 30.0
    # Temps, power, mem, load stay live (unsmoothed)
    assert r1["cpu"]["temp"]["package"] == 62.5
    assert r1["gpu"]["temp"] == 51.0
    assert r1["gpu"]["power_w"] == 110.0

    # Fill remaining window slots (total 5 samples: [None, 10, 20, 30, 40] CPU; [50, 10, 10, 10, 20] GPU)
    mon._smooth(_fake_reading(20.0, [40.0, 10.0], 10.0))
    mon._smooth(_fake_reading(30.0, [60.0, 20.0], 10.0))
    r4 = mon._smooth(_fake_reading(40.0, [80.0, 30.0], 20.0))
    assert r4["cpu"]["percent"] == 25.0
    assert r4["cpu"]["per_core"] == [50.0, 15.0]
    assert r4["gpu"]["percent"] == 20.0

    # 6th sample pushes out the initial startup/50% GPU spike
    r5 = mon._smooth(_fake_reading(50.0, [100.0, 40.0], 10.0))
    assert r5["cpu"]["percent"] == 30.0
    assert r5["cpu"]["per_core"] == [60.0, 20.0]
    assert r5["gpu"]["percent"] == 12.0


def test_monitor_smooth_handles_missing_gpu_and_null_gpu_percent():
    mon = Monitor()
    no_gpu = mon._smooth(_fake_reading(12.0, [24.0], False))
    assert no_gpu["gpu"] is None
    assert no_gpu["cpu"]["percent"] == 12.0

    null_gpu = mon._smooth(_fake_reading(18.0, [36.0], None))
    assert null_gpu["gpu"]["percent"] is None
    assert null_gpu["cpu"]["percent"] == 15.0
