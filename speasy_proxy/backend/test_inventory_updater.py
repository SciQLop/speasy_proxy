import os
import pytest
import signal
import threading
from datetime import UTC, datetime, timedelta

from speasy.core.dataprovider import DataProvider, ParameterRangeCheck
from speasy.core.inventory.indexes import ParameterIndex, SpeasyIndex, make_inventory_node
from speasy.core.requests_scheduling.request_dispatch import PROVIDERS
from speasy.inventories import tree
from speasy_proxy.backend import inventory_updater
from speasy_proxy.backend.inventory_updater import InventoryManager, PreloadedInventories
from speasy_proxy.backend.shared_inventory_store import SharedInventoryStore


def _quiet_tree():
    # Skip the build_date computation branch (offline tree has no providers).
    tree.__dict__.setdefault("build_date", datetime.now(UTC).isoformat())


def _manager(path, interval, monkeypatch, payload):
    mgr = InventoryManager(update_interval_seconds=interval, shared_store=SharedInventoryStore(path))
    monkeypatch.setattr(mgr, "_build_all_inventories", lambda: dict(payload))
    monkeypatch.setattr(mgr, "_collect_build_dates", lambda: {"all": "2020-01-01T00:00:00+00:00"})
    return mgr


def test_startup_seeds_shared_without_fetching(tmp_path, monkeypatch):
    """build_inventories must seed the shared store from the forked tree and NOT
    hit the network (preserves the --preload no-fetch-at-boot behavior)."""
    _quiet_tree()
    fetches = []
    monkeypatch.setattr(inventory_updater.spz, "update_inventories", lambda *a, **k: fetches.append(1))
    path = str(tmp_path / "shared")

    a = _manager(path, 3600, monkeypatch, {"inv": "A"})
    b = _manager(path, 3600, monkeypatch, {"inv": "B"})
    a.build_inventories()
    b.build_inventories()

    assert fetches == []                      # no network at startup
    assert b._inventories == {"inv": "A"}     # b lost the seed race, synced a's payload


def test_single_fetch_then_propagates(tmp_path, monkeypatch):
    """Across a refresh, exactly one worker fetches; the other loads the published
    result instead of fetching (BL-5a)."""
    _quiet_tree()
    fetches = []
    monkeypatch.setattr(inventory_updater.spz, "update_inventories", lambda *a, **k: fetches.append(1))
    path = str(tmp_path / "shared")

    a = _manager(path, 3600, monkeypatch, {"inv": "fresh"})
    b = _manager(path, 3600, monkeypatch, {"inv": "stale-b"})

    a._tick()  # shared empty -> a is due -> fetch + publish
    b._tick()  # shared now fresh -> b not due -> syncs a's payload, no fetch

    assert len(fetches) == 1
    assert b._inventories == {"inv": "fresh"}
    assert a._generation == b._generation == 1


def test_concurrent_refresh_single_fetch(tmp_path, monkeypatch):
    """Two workers ticking simultaneously must produce exactly one upstream fetch
    (the lease serializes them); both converge afterwards."""
    _quiet_tree()
    fetches = []
    lock = threading.Lock()

    def fake_fetch(*a, **k):
        with lock:
            fetches.append(1)

    monkeypatch.setattr(inventory_updater.spz, "update_inventories", fake_fetch)
    path = str(tmp_path / "shared")
    a = _manager(path, 3600, monkeypatch, {"inv": "A"})
    b = _manager(path, 3600, monkeypatch, {"inv": "B"})

    barrier = threading.Barrier(2)

    def worker(mgr):
        barrier.wait()
        mgr._tick()

    threads = [threading.Thread(target=worker, args=(m,)) for m in (a, b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(fetches) == 1
    # one more tick lets the loser sync the winner's published generation
    a._tick()
    b._tick()
    assert a._inventories == b._inventories
    assert a._generation == b._generation == 1


def test_failure_keeps_last_good_and_backs_off(tmp_path, monkeypatch):
    """If the upstream fetch raises, the last-good inventory is preserved, the
    generation is NOT bumped, and a retry backoff prevents immediate hammering."""
    _quiet_tree()
    path = str(tmp_path / "shared")
    mgr = _manager(path, 3600, monkeypatch, {"inv": "good"})
    mgr.build_inventories()  # seeds shared gen 1 with the good payload
    assert mgr._generation == 1

    # Force a refresh to be due by backdating the shared timestamps (past both the
    # update interval and the retry backoff).
    old = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    mgr._shared._cache.set("inventory/last_refresh", old)
    mgr._shared._cache.set("inventory/last_attempt", old)

    fetches = []

    def boom(*a, **k):
        fetches.append(1)
        raise RuntimeError("provider down")

    monkeypatch.setattr(inventory_updater.spz, "update_inventories", boom)

    mgr._tick()  # attempt -> raises -> caught
    assert len(fetches) == 1
    assert mgr._inventories == {"inv": "good"}      # last-good preserved
    assert mgr._generation == 1                     # not bumped
    assert mgr._shared.generation() == 1

    mgr._tick()  # immediately again: backoff must prevent another attempt
    assert len(fetches) == 1


def test_degraded_mode_in_process_guard(monkeypatch):
    """With the shared store disabled, the in-process lock must still prevent a
    concurrent double fetch (BL-5b), and the proxy keeps working per-worker."""
    _quiet_tree()
    fetches = []
    lock = threading.Lock()

    def slow_fetch(*a, **k):
        with lock:
            fetches.append(1)

    monkeypatch.setattr(inventory_updater.spz, "update_inventories", slow_fetch)

    mgr = InventoryManager(update_interval_seconds=3600, shared_store=SharedInventoryStore(path=None))
    monkeypatch.setattr(mgr, "_build_all_inventories", lambda: {"inv": "x"})
    monkeypatch.setattr(mgr, "_collect_build_dates", lambda: {})
    assert mgr._shared.enabled is False

    barrier = threading.Barrier(2)

    def worker():
        barrier.wait()
        mgr.ensure_update()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(fetches) == 1
    assert mgr._inventories == {"inv": "x"}


def test_json_version_2_preserves_structured_attributes():
    """AMDA templated-parameter arguments carry a `choices` list of (label, value)
    tuples (e.g. speasy's ArgumentIndex). speasy's to_json(version=1) stringifies
    any non-str attribute -- turning `choices` into an unparseable Python repr
    like "[('Side 0', '0'), ...]" -- while version=2 keeps it as real JSON. The
    JSON cache used to always build version=1 regardless of what was asked for;
    it must now build both, keyed separately."""
    import json
    _quiet_tree()
    mgr = InventoryManager(update_interval_seconds=3600, shared_store=SharedInventoryStore(path=None))
    node = SpeasyIndex(name="arg", provider="amda", uid="side",
                       meta={"choices": [("Side 0", "0"), ("Side 1", "1")]})
    built = {}
    mgr._save_inventory_as_json(node, "amda", 1, target=built)
    mgr._save_inventory_as_json(node, "amda", 2, target=built)

    v1 = json.loads(built["inventory/amda/json_version_1"])
    v2 = json.loads(built["inventory/amda/json_version_2"])
    assert isinstance(v1["choices"], str)          # stringified, as before
    assert v2["choices"] == [["Side 0", "0"], ["Side 1", "1"]]  # real JSON array


def test_get_inventory_reads_memory_only(monkeypatch):
    """get_inventory must serve from memory and never trigger a refresh."""
    mgr = InventoryManager(update_interval_seconds=3600, shared_store=SharedInventoryStore(path=None))
    mgr._inventories = {"inventory/all/json_version_1": "DATA"}
    mgr._build_dates = {"all": "2020-01-01T00:00:00+00:00"}

    def fail(*a, **k):
        raise AssertionError("get_inventory must not refresh")

    monkeypatch.setattr(mgr, "_tick", fail)
    assert mgr.get_inventory("all", "json") == "DATA"
    # 304 decision is now a separate, defensive check.
    assert mgr.is_current("all", "2030-01-01T00:00:00+00:00") is True
    assert mgr.is_current("all", "2000-01-01T00:00:00+00:00") is False
    assert mgr.is_current("all", "not-a-date") is False


def test_eager_build_keeps_only_compressed_copies():
    """Memory: raw variants were ~93% of the ~620 MB every gunicorn worker held (measured in prod,
    2026-09-23). Only the zstd copy of each eager variant (JSON and pickle protocol 3, versions 1..2)
    is kept; protocol 4, never requested in prod, joins 1, 2 and 5 in the lazy set."""
    _quiet_tree()
    mgr = InventoryManager(update_interval_seconds=3600, shared_store=SharedInventoryStore(path=None))
    # Only the "all" keys: speasy may load a populated tree from its disk cache at import,
    # which adds the same variants per provider.
    built = [k for k in mgr._build_all_inventories() if k.startswith("inventory/all/")]

    eager = [f"inventory/all/json_version_{v}" for v in (1, 2)] + \
            [f"inventory/all/pickle_proto_3_version_{v}" for v in (1, 2)]
    assert sorted(built) == sorted(f"{key}/zstd" for key in eager)


def test_uncompressed_request_is_served_from_the_compressed_copy():
    import pyzstd
    _quiet_tree()
    mgr = InventoryManager(update_interval_seconds=3600, shared_store=SharedInventoryStore(path=None))
    mgr._inventories = mgr._build_all_inventories()

    json_v2 = mgr.get_inventory("all", "json", version=2)
    pickled = mgr.get_inventory("all", "python_dict", version=2, pickle_proto=3)

    assert json_v2 == pyzstd.decompress(mgr.get_inventory("all", "json", version=2, zstd=True)).decode()
    # Bytes, not unpickled dicts: a real inventory can hold NaN, and NaN != NaN.
    assert pickled == pyzstd.decompress(
        mgr.get_inventory("all", "python_dict", version=2, pickle_proto=3, zstd=True))


def test_uncompressed_copies_are_not_kept_in_memory():
    """Memoizing the decompressed blob would bring the memory back after the first request."""
    _quiet_tree()
    mgr = InventoryManager(update_interval_seconds=3600, shared_store=SharedInventoryStore(path=None))
    mgr._inventories = mgr._build_all_inventories()
    before = sorted(mgr._inventories)

    mgr.get_inventory("all", "json", version=2)
    mgr.get_inventory("all", "python_dict", version=1, pickle_proto=3)

    assert sorted(mgr._inventories) == before


def test_pickle_protocol_4_is_built_lazily():
    _quiet_tree()
    mgr = InventoryManager(update_interval_seconds=3600, shared_store=SharedInventoryStore(path=None))
    mgr._inventories = mgr._build_all_inventories()

    assert mgr.get_inventory("all", "python_dict", version=2, pickle_proto=4) is not None
    assert "inventory/all/pickle_proto_4_version_2" in mgr._inventories


def test_non_eager_pickle_protocol_built_lazily_and_memoized():
    """A valid but non-eager variant (here pickle protocol 5) is built on first
    request and memoized."""
    _quiet_tree()
    mgr = InventoryManager(update_interval_seconds=3600, shared_store=SharedInventoryStore(path=None))
    mgr._inventories = mgr._build_all_inventories()
    data = mgr.get_inventory("all", "python_dict", version=2, pickle_proto=5)
    assert data is not None
    assert mgr._inventories["inventory/all/pickle_proto_5_version_2"] is data


def test_missing_eager_variant_is_not_built_lazily():
    """An eager variant that is somehow absent stays absent (404, not a lazy
    rebuild) — lazy building is only for non-eager combinations."""
    mgr = InventoryManager(update_interval_seconds=3600, shared_store=SharedInventoryStore(path=None))
    mgr._inventories = {}
    assert mgr.get_inventory("all", "python_dict", version=2, pickle_proto=3) is None


def test_lazy_build_excludes_concurrent_tree_refresh():
    """speasy's DataProvider.update_inventory() clears the existing SpeasyIndex
    IN PLACE before reassigning it (speasy/core/dataprovider.py: `tree.__dict__[name].clear()`
    then `tree.__dict__[name] = new_inventory`). _build_lazy() reads that same shared
    `tree` global; without mutual exclusion a lazy build racing a refresh can observe
    the object mid-clear and permanently cache a torn/empty pickle under its key.
    This proves _build_lazy() and a refresh both hold the same tree lock, so one
    always fully completes before the other's tree mutation/read begins."""
    provider_index = SpeasyIndex(name="ssc", provider="ssc", uid="ssc")
    provider_index.__dict__["some_param"] = SpeasyIndex(name="p", provider="ssc", uid="ssc/p")
    tree.__dict__["ssc"] = provider_index

    mgr = InventoryManager(update_interval_seconds=3600, shared_store=SharedInventoryStore(path=None))

    build_started = threading.Event()
    release_build = threading.Event()
    real_to_dict = inventory_updater.to_dict

    def slow_to_dict(source, *a, **k):
        build_started.set()
        release_build.wait(timeout=2)
        return real_to_dict(source, *a, **k)

    inventory_updater.to_dict = slow_to_dict
    try:
        result = {}

        def do_lazy_build():
            result["data"] = mgr._build_lazy(
                "ssc", "python_dict", 1, 5, "inventory/ssc/pickle_proto_5_version_1"
            )

        t = threading.Thread(target=do_lazy_build)
        t.start()
        assert build_started.wait(timeout=2), "lazy build never reached to_dict()"

        # Simulate the exact clear-then-reassign speasy performs mid-refresh, via
        # the same coordination point _refresh_if_due() uses (its own call is
        # exercised end-to-end by test_refresh_excludes_concurrent_lazy_build below).
        with mgr._tree_lock:
            provider_index.clear()
            tree.__dict__["ssc"] = SpeasyIndex(name="ssc", provider="ssc", uid="ssc")

        release_build.set()
        t.join(timeout=2)
    finally:
        inventory_updater.to_dict = real_to_dict

    import pickle
    # Test-only: unpickling data this same test just pickled above, not untrusted input.
    unpickled = pickle.loads(result["data"])
    assert "some_param" in unpickled, "lazy build observed a torn/cleared tree"


def test_refresh_excludes_concurrent_lazy_build(monkeypatch):
    """The other half of the same contract: a refresh's spz.update_inventories()
    call must not proceed while a lazy build is mid-flight on the same tree
    entry — proven by mutual exclusion on InventoryManager._tree_lock."""
    _quiet_tree()
    provider_index = SpeasyIndex(name="ssc", provider="ssc", uid="ssc")
    tree.__dict__["ssc"] = provider_index

    mgr = InventoryManager(update_interval_seconds=3600, shared_store=SharedInventoryStore(path=None))
    monkeypatch.setattr(mgr, "_build_all_inventories", lambda: {"inv": "x"})
    monkeypatch.setattr(mgr, "_collect_build_dates", lambda: {})

    lazy_holds_lock = threading.Event()
    release_lazy = threading.Event()

    # No-op: _refresh_if_due() itself wraps this call in `with self._tree_lock:`,
    # so the mutual exclusion under test happens before this function is even
    # entered — it must NOT also acquire _tree_lock (that would be a reentrant
    # acquire of a plain, non-reentrant Lock from the same thread and deadlock).
    monkeypatch.setattr(inventory_updater.spz, "update_inventories", lambda: None)

    def held_lazy_build():
        with mgr._tree_lock:
            lazy_holds_lock.set()
            release_lazy.wait(timeout=2)

    t = threading.Thread(target=held_lazy_build)
    t.start()
    assert lazy_holds_lock.wait(timeout=2)

    # While the lazy build holds the lock, the tree lock must not be free.
    assert mgr._tree_lock.acquire(blocking=False) is False

    release_lazy.set()
    t.join(timeout=2)
    mgr._refresh_if_due()  # must complete now that the lock is free
    assert mgr._inventories == {"inv": "x"}


def test_hapi_refresh_hands_the_served_hapi_tree_back_as_previous(monkeypatch):
    from speasy_proxy.backend import inventory_updater
    if inventory_updater.hapi_inventory is None or "hapi" not in inventory_updater.tree.__dict__:
        pytest.skip("speasy without the HAPI provider")
    served = object()
    seen = {}
    monkeypatch.setitem(inventory_updater._served_overrides, "hapi", served)
    monkeypatch.setattr(inventory_updater, "hapi_inventory",
                        lambda servers, previous=None: seen.setdefault("previous", previous))
    inventory_updater.update_hapi_dumps()
    assert seen["previous"] is served


def test_a_worker_serves_what_the_master_serialized(tmp_path, monkeypatch):
    """gunicorn --preload: the master serializes once, before the fork. A worker that did it again would touch the
    whole tree, and end up with its own copy of it."""
    serialized = {"inventory/ssc/json_version_1/zstd": b"from the master"}
    mgr = InventoryManager(shared_store=SharedInventoryStore(str(tmp_path / "s")))
    monkeypatch.setattr(mgr, "_build_all_inventories", lambda: pytest.fail("serialized again"))
    mgr.build_inventories(PreloadedInventories(serialized, {}))
    assert mgr.get_inventory("ssc", "json", zstd=True) == b"from the master"
    assert mgr._inventories is not serialized  # a worker adds rare variants to its own dict


def test_serializing_in_the_master_opens_no_shared_store(monkeypatch):
    """Its sqlite connection must not cross the fork."""
    _quiet_tree()
    opened = []

    def store(path):
        opened.append(path)
        return SharedInventoryStore(path)
    monkeypatch.setattr(inventory_updater, "SharedInventoryStore", store)
    assert "inventory/all/json_version_1/zstd" in inventory_updater.preload_inventories().serialized
    assert opened == [None]


class _GrowingProvider(DataProvider):
    """One product, whose data gets a later end date with each refresh."""
    NAME = "growing"
    stop_date = "2026-12-01"

    def build_inventory(self, root):
        make_inventory_node(root, ParameterIndex, "b", "growing", "b", start_date="2020-01-01",
                            stop_date=self.stop_date)
        return root

    def parameter_range(self, parameter_id):
        return self._parameter_range(parameter_id)

    @ParameterRangeCheck()
    def get_data(self, product, start_time, stop_time, **kwargs):
        return "data"


@pytest.fixture
def growing_provider(monkeypatch):
    provider = _GrowingProvider(inventory_disable_proxy=True)
    monkeypatch.setitem(PROVIDERS, "growing", provider)
    monkeypatch.setattr(inventory_updater, "update_hapi_dumps", lambda: None)
    monkeypatch.setattr(inventory_updater.spz, "update_inventories", provider.update_inventory)
    tree.__dict__.pop("build_date", None)
    yield provider
    tree.__dict__.pop("growing", None)
    tree.__dict__.pop("build_date", None)


@pytest.fixture
def hangups(monkeypatch):
    """This process stands for a worker of the master 4242; the signals it sends are recorded."""
    sent = []
    monkeypatch.setattr(inventory_updater, "gunicorn_master_pid", 4242)
    monkeypatch.setattr(inventory_updater.os, "getppid", lambda: 4242)
    monkeypatch.setattr(inventory_updater.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    return sent


def _refreshing_worker(path):
    mgr = InventoryManager(update_interval_seconds=0, shared_store=SharedInventoryStore(path))
    mgr._retry_backoff = 0
    return mgr


def _refresh_in_another_process(path, provider, stop_date):
    pid = os.fork()
    if pid == 0:
        status = 1
        try:
            provider.stop_date = stop_date
            _refreshing_worker(path)._tick()
            status = 0
        finally:
            os._exit(status)
    assert os.waitpid(pid, 0)[1] == 0


def test_the_master_gets_what_a_worker_refreshed(tmp_path, growing_provider, hangups):
    """Workers used to serve the refreshed inventory, but check data requests against the one they started with:
    no data for the new dates it lists."""
    path = str(tmp_path / "s")
    before = inventory_updater.preload_inventories()
    assert growing_provider.get_data("b", "2026-12-20", "2026-12-21") is None

    _refresh_in_another_process(path, growing_provider, "2026-12-23")
    after = inventory_updater.load_handed_over_inventories(SharedInventoryStore(path))

    assert growing_provider.get_data("b", "2026-12-20", "2026-12-21") == "data"
    assert after.serialized["inventory/all/json_version_2/zstd"] != before.serialized["inventory/all/json_version_2/zstd"]


def test_providers_without_an_inventory_are_not_handed_over(tmp_path, growing_provider, hangups, monkeypatch):
    """speasy's virtual products are Python functions of this process: a node in the tree, no flat inventory."""
    monkeypatch.setitem(PROVIDERS, "virtual", object())
    monkeypatch.setitem(tree.__dict__, "virtual", virtual := SpeasyIndex("virtual", "virtual", "virtual"))
    path = str(tmp_path / "s")
    _refreshing_worker(path)._tick()
    assert inventory_updater.load_handed_over_inventories(SharedInventoryStore(path)) is not None
    assert tree.__dict__["virtual"] is virtual


def test_a_new_worker_does_not_load_again_what_the_master_has(tmp_path, growing_provider, hangups):
    path = str(tmp_path / "s")
    _refreshing_worker(path)._tick()
    preloaded = inventory_updater.load_handed_over_inventories(SharedInventoryStore(path))
    worker = InventoryManager(shared_store=SharedInventoryStore(path))
    worker.build_inventories(preloaded)
    assert all(worker._inventories[k] is v for k, v in preloaded.serialized.items())


def test_a_refresh_asks_the_master_to_replace_the_workers(tmp_path, growing_provider, hangups):
    _refreshing_worker(str(tmp_path / "s"))._tick()
    assert hangups == [(4242, signal.SIGHUP)]


def test_a_failed_refresh_leaves_the_workers_alone(tmp_path, growing_provider, hangups, monkeypatch):
    monkeypatch.setattr(inventory_updater.spz, "update_inventories", lambda: 1 / 0)
    _refreshing_worker(str(tmp_path / "s"))._tick()
    assert hangups == []


@pytest.mark.parametrize("master, parent", [(None, 4242), (4242, 1)])
def test_no_signal_without_our_gunicorn_master(tmp_path, growing_provider, hangups, monkeypatch, master, parent):
    """Under plain uvicorn, or when the master is gone, the parent is some other program: SIGHUP would kill it."""
    monkeypatch.setattr(inventory_updater, "gunicorn_master_pid", master)
    monkeypatch.setattr(inventory_updater.os, "getppid", lambda: parent)
    _refreshing_worker(str(tmp_path / "s"))._tick()
    assert hangups == []


def test_nothing_handed_over(tmp_path):
    assert inventory_updater.load_handed_over_inventories(SharedInventoryStore(str(tmp_path / "s"))) is None


def test_the_build_date_of_all_follows_refreshes(tmp_path, growing_provider):
    """Otherwise a client asking whether its copy of the whole inventory is current is told so forever."""
    mgr = _refreshing_worker(str(tmp_path / "s"))
    mgr._tick()
    first = mgr.build_date("all")
    growing_provider.stop_date = "2026-12-23"
    mgr._tick()
    assert mgr.build_date("all") == mgr.build_date("growing")
    assert mgr.build_date("all") > first


def test_starting_drops_the_locks_of_a_killed_server(growing_provider, monkeypatch):
    """The first server started by a deployment is killed while it builds the CDAWeb inventory: the next one waited
    10 minutes for its lock before it answered anything."""
    from speasy.core.cache import _cache
    from speasy.core.cache._request_locker import PENDING_REQUEST_TAG
    _cache.set("request_locker::left-by-a-killed-server", "lock", tag=PENDING_REQUEST_TAG)
    seen = []
    monkeypatch.setattr(inventory_updater.spz, "update_inventories",
                        lambda: seen.append("request_locker::left-by-a-killed-server" in _cache))
    inventory_updater.load_inventories_at_startup()
    assert seen == [False]
