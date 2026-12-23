import json
import asyncio
import importlib
import threading
import time

import pytest

# import the submodule, not the star-imported endpoint function (see BL-10)
m = importlib.import_module("speasy_proxy.api.v1.get_inventory")

from speasy_proxy.backend.inventory_updater import InventoryManager
from speasy_proxy.backend.shared_inventory_store import SharedInventoryStore


class _FakeRequest:
    def __init__(self, headers=None):
        self.headers = headers or {}


def _manager_with(inventories, build_dates):
    mgr = InventoryManager(update_interval_seconds=3600, shared_store=SharedInventoryStore(path=None))
    mgr._inventories = inventories
    mgr._build_dates = build_dates
    return mgr


class _BlockingManager:
    """Simulates the worst case where the manager lookup does blocking work
    (e.g. an inline spz.update_inventories() network fetch on a cache miss)."""

    def get_inventory(self, *args, **kwargs):
        time.sleep(0.3)
        return b"inventory-bytes"

    def build_date(self, provider):
        return None

    def get_inventory_with_build_date(self, *args, zstd=False, **kwargs):
        return None if zstd else self.get_inventory(*args, **kwargs), self.build_date(None)


@pytest.mark.anyio
async def test_get_inventory_does_not_starve_event_loop():
    """Regression for BL-4: the async endpoint must not run the (potentially
    blocking) manager lookup directly on the event loop, or it starves every
    other request handled by the same worker."""
    ticks = 0
    # Absolute window shared by both coroutines, so the ticker's window overlaps
    # the endpoint's 0.3s blocking lookup (not measured only afterwards).
    deadline = time.monotonic() + 0.25

    async def ticker():
        nonlocal ticks
        while time.monotonic() < deadline:
            ticks += 1
            await asyncio.sleep(0.005)

    # provider="all" bypasses the list_providers() check
    await asyncio.gather(
        m.get_inventory(request=_FakeRequest(), provider="all", inventory_mgr=_BlockingManager()),
        ticker(),
    )

    # If the lookup runs on the loop, it is blocked for 0.3s and the ticker never
    # ticks within its 0.25s window. Offloaded to a threadpool, it ticks freely
    # (~50 times at 5ms each).
    assert ticks > 20


_BUILD_DATES = {"all": "2020-01-01T00:00:00+00:00"}


@pytest.mark.anyio
async def test_missing_format_returns_404():
    """Regression for BL-7: a format/version that was never built must be 404, not
    a misleading 304."""
    mgr = _manager_with({"inventory/all/json_version_1": "X"}, _BUILD_DATES)
    resp = await m.get_inventory(request=_FakeRequest(), provider="all", format="python_dict",
                                 version=2, pickle_proto=3, inventory_mgr=mgr)
    assert resp.status_code == 404
    assert json.loads(resp.body)["error"]


@pytest.mark.anyio
async def test_invalid_version_returns_400():
    mgr = _manager_with({"inventory/all/json_version_1": "X"}, _BUILD_DATES)
    resp = await m.get_inventory(request=_FakeRequest(), provider="all", format="json",
                                 version=5, inventory_mgr=mgr)
    assert resp.status_code == 400
    assert "version" in json.loads(resp.body)["detail"]


@pytest.mark.anyio
async def test_not_newer_returns_304():
    mgr = _manager_with({"inventory/all/json_version_1": "X"}, _BUILD_DATES)
    resp = await m.get_inventory(request=_FakeRequest({"If-Modified-Since": "2030-01-01T00:00:00+00:00"}),
                                 provider="all", format="json", inventory_mgr=mgr)
    assert resp.status_code == 304


@pytest.mark.anyio
async def test_present_returns_200():
    mgr = _manager_with({"inventory/all/json_version_1": "X"}, _BUILD_DATES)
    resp = await m.get_inventory(request=_FakeRequest(), provider="all", format="json", inventory_mgr=mgr)
    assert resp.status_code == 200


@pytest.mark.anyio
async def test_zstd_served_from_precompressed_variant():
    """When a zstd variant was pre-compressed at build time, it is served as-is."""
    mgr = _manager_with({"inventory/all/json_version_1": "X", "inventory/all/json_version_1/zstd": b"Z"}, _BUILD_DATES)
    resp = await m.get_inventory(request=_FakeRequest(), provider="all", format="json",
                                 zstd_compression=True, inventory_mgr=mgr)
    assert resp.status_code == 200
    assert resp.body == b"Z"
    assert resp.headers["Content-Type"] == "application/x-zstd-compressed"


@pytest.mark.anyio
async def test_zstd_falls_back_to_on_demand_compression():
    """Without a pre-compressed variant, the response is compressed on demand
    (in the threadpool, off the event loop)."""
    import pyzstd
    mgr = _manager_with({"inventory/all/json_version_1": "X"}, _BUILD_DATES)
    resp = await m.get_inventory(request=_FakeRequest(), provider="all", format="json",
                                 zstd_compression=True, inventory_mgr=mgr)
    assert resp.status_code == 200
    assert pyzstd.decompress(resp.body) == b"X"


async def _body(resp):
    return b"".join([chunk async for chunk in resp.body_iterator])


@pytest.mark.anyio
@pytest.mark.parametrize("fmt,key", [("json", "json_version_1"), ("python_dict", "pickle_proto_3_version_1")])
async def test_uncompressed_inventory_is_the_decompressed_copy(fmt, key):
    import pyzstd
    raw = ("{\"é\": 1}" * 200_000).encode()
    mgr = _manager_with({f"inventory/all/{key}/zstd": pyzstd.compress(raw)}, _BUILD_DATES)
    resp = await m.get_inventory(request=_FakeRequest(), provider="all", format=fmt, inventory_mgr=mgr)
    assert resp.status_code == 200
    assert resp.headers["Content-Length"] == str(len(raw))
    assert resp.headers["Last-Modified"] == "Wed, 01 Jan 2020 00:00:00 GMT"
    assert await _body(resp) == raw


@pytest.mark.anyio
async def test_uncompressed_inventory_is_never_whole_in_memory():
    """A worker that decompressed a few 50 MB inventories at once kept ~370 MB until it was replaced."""
    import random
    import tracemalloc
    import pyzstd
    raw = random.Random(0).randbytes(4_000_000).hex().encode()
    mgr = _manager_with({"inventory/all/json_version_1/zstd": pyzstd.compress(raw)}, _BUILD_DATES)
    tracemalloc.start()
    try:
        resp = await m.get_inventory(request=_FakeRequest(), provider="all", format="json", inventory_mgr=mgr)
        size = 0
        async for chunk in resp.body_iterator:
            size += len(chunk)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert size == len(raw)
    assert peak < len(raw) / 4


@pytest.mark.anyio
async def test_bad_if_modified_since_does_not_500():
    """A malformed If-Modified-Since must never 500 — serve the data instead."""
    mgr = _manager_with({"inventory/all/json_version_1": "X"}, _BUILD_DATES)
    resp = await m.get_inventory(request=_FakeRequest({"If-Modified-Since": "not-a-date"}),
                                 provider="all", format="json", inventory_mgr=mgr)
    assert resp.status_code == 200


@pytest.mark.anyio
async def test_200_includes_last_modified():
    """200 responses advertise the inventory build date so clients can do
    conditional GETs (If-Modified-Since)."""
    mgr = _manager_with({"inventory/all/json_version_1": "X"}, _BUILD_DATES)
    resp = await m.get_inventory(request=_FakeRequest(), provider="all", format="json", inventory_mgr=mgr)
    assert resp.status_code == 200
    assert resp.headers["Last-Modified"] == "Wed, 01 Jan 2020 00:00:00 GMT"


@pytest.mark.anyio
async def test_200_without_build_date_omits_last_modified():
    mgr = _manager_with({"inventory/all/json_version_1": "X"}, {})
    resp = await m.get_inventory(request=_FakeRequest(), provider="all", format="json", inventory_mgr=mgr)
    assert resp.status_code == 200
    assert "Last-Modified" not in resp.headers


@pytest.mark.anyio
async def test_body_and_last_modified_never_mismatch_under_concurrent_refresh(monkeypatch):
    """Regression: build_date used to be read via a second, separate call to
    inventory_mgr.build_date() AFTER the run_in_threadpool await that fetches the
    body — a refresh landing in that window could pair a stale body with a fresher
    Last-Modified (or vice versa). Now both come from the single threadpool call."""
    mgr = _manager_with({"inventory/all/json_version_1": "OLD"}, {"all": "2020-01-01T00:00:00+00:00"})

    real_run_in_threadpool = m.run_in_threadpool
    mutated = threading.Event()

    async def hooked_run_in_threadpool(func, *args, **kwargs):
        result = await real_run_in_threadpool(func, *args, **kwargs)
        # Simulate a refresh landing exactly after the body/build_date lookup
        # returns but before the endpoint would (pre-fix) separately re-read
        # build_date() after this await.
        apply_state = getattr(mgr, "_apply_state", None)
        if apply_state is not None:
            apply_state({"inventory/all/json_version_1": "NEW"}, {"all": "2030-01-01T00:00:00+00:00"}, 2)
        else:
            mgr._inventories = {"inventory/all/json_version_1": "NEW"}
            mgr._build_dates = {"all": "2030-01-01T00:00:00+00:00"}
        mutated.set()
        return result

    monkeypatch.setattr(m, "run_in_threadpool", hooked_run_in_threadpool)

    resp = await m.get_inventory(request=_FakeRequest(), provider="all", format="json", inventory_mgr=mgr)
    assert mutated.is_set()

    body_is_old = resp.body == b"OLD"
    last_modified_is_old = resp.headers.get("Last-Modified") == "Wed, 01 Jan 2020 00:00:00 GMT"
    assert body_is_old == last_modified_is_old, "body and Last-Modified came from different generations"


@pytest.fixture
def anyio_backend():
    return "asyncio"
