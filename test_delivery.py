"""Shared-cache builds, self-contained delivery files, and field installs."""
import json
import multiprocessing
import os
import queue as queue_module
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import TestCase

from packages import (
    Catalog,
    CompileCycle,
    CompiledMismatch,
    Need,
    Release,
    Runtime,
)


RECIPE_IDS = {"tile": "tile-1", "ink": "ink-1", "badge": "badge-1"}
ROOTS = [Need("tile"), Need("badge")]


def station_catalog(mode, badge_raw, ink_raw=b"blue", spare_raw=b"spare-1"):
    """All packages at version 1; only raw materials vary between jobs."""
    return Catalog([
        Release("tile", 1, b"tile-raw", (Need("mode"), Need("ink"), Need("spare"))),
        Release("badge", 1, badge_raw),
        Release("ink", 1, ink_raw),
        Release("mode", 1, mode),
        Release("spare", 1, spare_raw),
    ])


def _tile_generator(raw, pause_event, release_event):
    mode = yield "mode"
    if pause_event is not None:
        pause_event.set()
        if not release_event.wait(30):
            raise RuntimeError("timed out waiting to resume")
    if mode == b"matte":
        return b"T:matte"
    ink = yield "ink"
    return b"T:" + ink


def _ink_generator(raw):
    if False:
        yield None
    return b"I:" + raw


def _badge_generator(raw):
    if False:
        yield None
    return b"B:" + raw


def station_recipes(calls, pause_event=None, release_event=None):
    def tile_build(raw):
        calls.append("tile")
        return _tile_generator(raw, pause_event, release_event)

    def ink_build(raw):
        calls.append("ink")
        return _ink_generator(raw)

    def badge_build(raw):
        calls.append("badge")
        return _badge_generator(raw)

    return {
        "tile": ("tile-1", tile_build),
        "ink": ("ink-1", ink_build),
        "badge": ("badge-1", badge_build),
    }


def station_worker(workdir, cache_dir, delivery_name, mode, badge_raw,
                   ink_raw, spare_raw, pause_event=None, release_event=None):
    """One build station: its own working directory, the shared cache."""
    os.chdir(workdir)
    calls = []
    catalog = station_catalog(mode, badge_raw, ink_raw, spare_raw)
    bundle = catalog.compile_cached(
        ROOTS,
        station_recipes(calls, pause_event, release_event),
        cache_dir=cache_dir,
        delivery_file=delivery_name,
    )
    with open("result.json", "w") as handle:
        json.dump({
            "calls": calls,
            "reads": {name: bundle.read(name).decode("ascii")
                      for name in bundle.names()},
        }, handle)


def read_result(workdir):
    with open(os.path.join(workdir, "result.json")) as handle:
        return json.load(handle)


def field_worker(field_dir, observations):
    """The receiving end: no cache, no recipes, only its own catalog."""
    roots = [Need("tile"), Need("badge")]
    ids = dict(RECIPE_IDS)
    runtime = Runtime()
    gloss_copy = os.path.join(field_dir, "renamed-copy.bin")
    matte_copy = os.path.join(field_dir, "matte-badge-b.qd")

    # Only the never-read spare material differs from the delivery's inputs.
    runtime.install_compiled_file(
        station_catalog(b"gloss", b"A", spare_raw=b"spare-3"),
        roots, ids, gloss_copy,
    )
    observations.put((
        "v1",
        runtime.read("tile").decode("ascii"),
        runtime.read("badge").decode("ascii"),
        runtime.read("spare").decode("ascii"),
    ))

    # Field mode flips to matte; the gloss delivery must be refused and the
    # just-published environment must survive untouched.
    try:
        runtime.install_compiled_file(
            station_catalog(b"matte", b"A", spare_raw=b"spare-3"),
            roots, ids, gloss_copy,
        )
    except CompiledMismatch:
        observations.put((
            "v2-rejected",
            runtime.read("tile").decode("ascii"),
            runtime.versions(),
        ))

    # A matte/badge-B field still refuses the gloss delivery, then accepts
    # the matching matte/badge-B file.
    try:
        runtime.install_compiled_file(
            station_catalog(b"matte", b"B", spare_raw=b"spare-3"),
            roots, ids, gloss_copy,
        )
    except CompiledMismatch:
        observations.put(("v3-rejected", runtime.read("tile").decode("ascii")))
    runtime.install_compiled_file(
        station_catalog(b"matte", b"B", spare_raw=b"spare-3"),
        roots, ids, matte_copy,
    )
    observations.put((
        "v3",
        runtime.read("tile").decode("ascii"),
        runtime.read("badge").decode("ascii"),
    ))

    # An empty delivery file is structural damage, not a mismatch.
    empty = os.path.join(field_dir, "empty.qd")
    with open(empty, "wb"):
        pass
    try:
        runtime.install_compiled_file(
            station_catalog(b"matte", b"B", spare_raw=b"spare-3"),
            roots, ids, empty,
        )
    except ValueError:
        observations.put((
            "empty-rejected",
            runtime.read("tile").decode("ascii"),
            runtime.read("badge").decode("ascii"),
        ))
    observations.put(("done",))


def cycle_catalog(mode, probe_raw):
    return Catalog([
        Release("x", 1, b"x-raw", (Need("probe"), Need("mode"), Need("y"))),
        Release("y", 1, b"y-raw", (Need("x"),)),
        Release("probe", 1, probe_raw),
        Release("mode", 1, mode),
    ])


def _x_generator(raw):
    probe = yield "probe"
    mode = yield "mode"
    if mode == b"safe":
        return probe
    y = yield "y"
    return b"X:" + y


def _y_generator(raw):
    x = yield "x"
    return b"Y:" + x


def _probe_generator(raw):
    if False:
        yield None
    return b"P:" + raw


def cycle_recipes(calls):
    def x_build(raw):
        calls.append("x")
        return _x_generator(raw)

    def y_build(raw):
        calls.append("y")
        return _y_generator(raw)

    def probe_build(raw):
        calls.append("probe")
        return _probe_generator(raw)

    return {"x": ("x-1", x_build), "y": ("y-1", y_build),
            "probe": ("probe-1", probe_build)}


def _crashing_x_generator(raw):
    probe = yield "probe"
    mode = yield "mode"
    if mode == b"loop":
        # Simulate a station dying inside the recipe callback.
        os._exit(0)
    return probe


def crashing_x_worker(workdir, cache_dir, delivery_name):
    os.chdir(workdir)
    recipes = cycle_recipes([])

    def x_build(raw):
        return _crashing_x_generator(raw)

    recipes["x"] = ("x-1", x_build)
    cycle_catalog(b"loop", b"seed3").compile_cached(
        [Need("x")], recipes, cache_dir=cache_dir, delivery_file=delivery_name
    )


class DeliveryTestBase(TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qd-delivery-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ctx = multiprocessing.get_context("fork")

    def workdir(self, name):
        path = os.path.join(self.tmp, name)
        os.makedirs(path)
        return path

    def station_job(self, name, cache_dir, delivery_name, mode, badge,
                    ink=b"blue", spare=b"spare-1"):
        """Run one station to completion in its own process and directory."""
        workdir = self.workdir(name)
        process = self.ctx.Process(
            target=station_worker,
            args=(workdir, cache_dir, delivery_name, mode, badge, ink, spare),
        )
        process.start()
        process.join(30)
        self.assertEqual(process.exitcode, 0)
        return os.path.join(workdir, delivery_name), read_result(workdir)


class SharedCacheBuildTest(DeliveryTestBase):
    def test_parallel_jobs_share_cache_and_later_jobs_mix_entries(self):
        cache_dir = os.path.join(self.tmp, "shared-cache")
        ctx = self.ctx

        # Job A (matte, badge b"A") parks inside its tile recipe.
        dir_a = self.workdir("station-a")
        paused, resume = ctx.Event(), ctx.Event()
        process_a = ctx.Process(
            target=station_worker,
            args=(dir_a, cache_dir, "delivery-a.qd", b"matte", b"A",
                  b"blue", b"spare-1", paused, resume),
        )
        process_a.start()
        self.assertTrue(paused.wait(30), "job A never reached its tile recipe")
        self.assertTrue(process_a.is_alive())

        # While A is parked, job B (gloss, badge b"B") must complete its
        # build and delivery from another working directory without waiting.
        dir_b = self.workdir("station-b")
        process_b = ctx.Process(
            target=station_worker,
            args=(dir_b, cache_dir, "delivery-b.qd", b"gloss", b"B",
                  b"blue", b"spare-1"),
        )
        process_b.start()
        process_b.join(30)
        self.assertEqual(process_b.exitcode, 0)
        self.assertTrue(process_a.is_alive(), "job B must not wait for job A")
        delivery_b = os.path.join(dir_b, "delivery-b.qd")
        self.assertTrue(os.path.isfile(delivery_b))
        result_b = read_result(dir_b)
        self.assertEqual(result_b["calls"], ["badge", "ink", "tile"])
        self.assertEqual(result_b["reads"], {
            "badge": "B:B", "ink": "I:blue", "tile": "T:I:blue",
        })

        # Let A finish; both batches must now coexist in the cache.
        resume.set()
        process_a.join(30)
        self.assertEqual(process_a.exitcode, 0)
        delivery_a = os.path.join(dir_a, "delivery-a.qd")
        self.assertTrue(os.path.isfile(delivery_a))
        result_a = read_result(dir_a)
        self.assertEqual(result_a["calls"], ["badge", "ink", "tile"])
        self.assertEqual(result_a["reads"], {
            "badge": "B:A", "ink": "I:blue", "tile": "T:matte",
        })

        # A fresh station with no old in-memory objects: matte + badge b"B",
        # only the never-read spare material changed.  Every recipe hits.
        delivery_c, result_c = self.station_job(
            "station-c", cache_dir, "delivery-c.qd", b"matte", b"B",
            spare=b"spare-2",
        )
        self.assertEqual(result_c["calls"], [])
        self.assertEqual(result_c["reads"], {
            "badge": "B:B", "ink": "I:blue", "tile": "T:matte",
        })

        # gloss + badge b"A" also hits entirely, mixing A's and B's batches.
        delivery_d, result_d = self.station_job(
            "station-d", cache_dir, "delivery-d.qd", b"gloss", b"A",
            spare=b"spare-2",
        )
        self.assertEqual(result_d["calls"], [])
        self.assertEqual(result_d["reads"], {
            "badge": "B:A", "ink": "I:blue", "tile": "T:I:blue",
        })

        # Keeping gloss but changing ink's raw bytes recompiles ink and tile
        # exactly once each; badge is not started.
        delivery_e, result_e = self.station_job(
            "station-e", cache_dir, "delivery-e.qd", b"gloss", b"A",
            ink=b"red", spare=b"spare-2",
        )
        self.assertEqual(result_e["calls"], ["ink", "tile"])
        self.assertEqual(result_e["reads"], {
            "badge": "B:A", "ink": "I:red", "tile": "T:I:red",
        })

        for path in (delivery_a, delivery_b, delivery_c, delivery_d, delivery_e):
            self.assertTrue(os.path.isfile(path), path)

    def test_field_installation_from_copied_delivery_files(self):
        cache_dir = os.path.join(self.tmp, "station-cache")
        self.station_job("station-a", cache_dir, "delivery-a.qd", b"matte", b"A")
        self.station_job("station-b", cache_dir, "delivery-b.qd", b"gloss", b"B")
        delivery_c, _ = self.station_job(
            "station-c", cache_dir, "delivery-c.qd", b"matte", b"B",
            spare=b"spare-2",
        )
        delivery_d, _ = self.station_job(
            "station-d", cache_dir, "delivery-d.qd", b"gloss", b"A",
            spare=b"spare-2",
        )

        # The field directory has no cache; the delivery files arrive as
        # plain copies, one of them renamed.
        field_dir = self.workdir("field")
        shutil.copyfile(delivery_d, os.path.join(field_dir, "renamed-copy.bin"))
        shutil.copyfile(delivery_c, os.path.join(field_dir, "matte-badge-b.qd"))

        observations = self.ctx.Queue()
        process = self.ctx.Process(target=field_worker,
                                   args=(field_dir, observations))
        process.start()
        process.join(60)
        received = []
        while True:
            try:
                item = observations.get(timeout=5)
            except queue_module.Empty:
                break
            if item == ("done",):
                break
            received.append(item)
        self.assertEqual(process.exitcode, 0)
        self.assertEqual(received, [
            ("v1", "T:I:blue", "B:A", "spare-3"),
            ("v2-rejected", "T:I:blue",
             {"badge": 1, "ink": 1, "mode": 1, "spare": 1, "tile": 1}),
            ("v3-rejected", "T:I:blue"),
            ("v3", "T:matte", "B:B"),
            ("empty-rejected", "T:matte", "B:B"),
        ])

    def test_cycle_batch_leaves_nothing_reusable(self):
        cache_dir = os.path.join(self.tmp, "cycle-cache")
        # Seed the shared cache with the normal station deliveries first.
        self.station_job("station-a", cache_dir, "delivery-a.qd", b"matte", b"A")
        self.station_job("station-b", cache_dir, "delivery-b.qd", b"gloss", b"B")

        # safe mode: x returns the probe bytes it read; y reads x.  Delivered.
        calls = []
        bundle = cycle_catalog(b"safe", b"seed").compile_cached(
            [Need("x")], cycle_recipes(calls),
            cache_dir=cache_dir,
            delivery_file=os.path.join(self.tmp, "cycle-1.qd"),
        )
        self.assertEqual(calls, ["probe", "x", "y"])
        self.assertEqual(bundle.read("x"), b"P:seed")
        self.assertEqual(bundle.read("y"), b"Y:P:seed")

        # loop mode with fresh probe material: probe compiles, then x's read
        # of y and y's read of x form a real value-obligation cycle.
        calls = []
        delivery_2 = os.path.join(self.tmp, "cycle-2.qd")
        with self.assertRaises(CompileCycle) as caught:
            cycle_catalog(b"loop", b"seed2").compile_cached(
                [Need("x")], cycle_recipes(calls),
                cache_dir=cache_dir, delivery_file=delivery_2,
            )
        self.assertEqual(caught.exception.path, ("x", "y", "x"))
        self.assertEqual(calls, ["probe", "x", "y"])
        self.assertFalse(os.path.exists(delivery_2))

        # The failed batch published nothing: another station compiling only
        # probe with the same new material must really run its recipe.
        calls = []
        bundle = cycle_catalog(b"safe", b"seed2").compile_cached(
            [Need("probe")], cycle_recipes(calls),
            cache_dir=cache_dir,
            delivery_file=os.path.join(self.tmp, "probe-2.qd"),
        )
        self.assertEqual(calls, ["probe"])
        self.assertEqual(bundle.read("probe"), b"P:seed2")

        # The earlier gloss delivery and its cache entries are still usable.
        calls = []
        bundle = station_catalog(b"gloss", b"A", spare_raw=b"spare-2").compile_cached(
            ROOTS, station_recipes(calls),
            cache_dir=cache_dir,
            delivery_file=os.path.join(self.tmp, "gloss-again.qd"),
        )
        self.assertEqual(calls, [])
        self.assertEqual(bundle.read("tile"), b"T:I:blue")
        self.assertEqual(bundle.read("badge"), b"B:A")

        # A station killed inside x's recipe (after receiving probe bytes and
        # confirming loop mode) also leaves no delivery and no cache entries.
        dir_crash = self.workdir("crash-station")
        process = self.ctx.Process(
            target=crashing_x_worker,
            args=(dir_crash, cache_dir, "crash-delivery.qd"),
        )
        process.start()
        process.join(30)
        self.assertEqual(process.exitcode, 0)
        self.assertFalse(
            os.path.exists(os.path.join(dir_crash, "crash-delivery.qd"))
        )

        # The crashed batch's new probe bytes are not a cache hit either;
        # a different probe material distinguishes the two failed batches.
        calls = []
        bundle = cycle_catalog(b"safe", b"seed3").compile_cached(
            [Need("probe")], cycle_recipes(calls),
            cache_dir=cache_dir,
            delivery_file=os.path.join(self.tmp, "probe-3.qd"),
        )
        self.assertEqual(calls, ["probe"])
        self.assertEqual(bundle.read("probe"), b"P:seed3")

        # The original safe batch is still fully reusable afterwards.
        calls = []
        bundle = cycle_catalog(b"safe", b"seed").compile_cached(
            [Need("x")], cycle_recipes(calls),
            cache_dir=cache_dir,
            delivery_file=os.path.join(self.tmp, "cycle-again.qd"),
        )
        self.assertEqual(calls, [])
        self.assertEqual(bundle.read("x"), b"P:seed")


class DeliveryContractTest(DeliveryTestBase):
    def test_delivery_size_limit_rejects_without_publishing(self):
        cache_dir = os.path.join(self.tmp, "size-cache")
        chunk = b"x" * (1024 * 1024)
        catalog = Catalog([
            Release("big", 1, b"", (Need("chunk"),)),
            Release("chunk", 1, chunk),
        ])
        calls = []

        def make_recipes(read_count):
            def build(raw):
                calls.append("big")

                def gen():
                    for _ in range(read_count):
                        yield "chunk"
                    return b""

                return gen()

            return {"big": ("big-1", build)}

        # 9 recorded MiB of reads exceeds the 8 MiB delivery budget.
        over = os.path.join(self.tmp, "over.qd")
        with self.assertRaises(ValueError):
            catalog.compile_cached(
                [Need("big")], make_recipes(9),
                cache_dir=cache_dir, delivery_file=over,
            )
        self.assertEqual(calls, ["big"])
        self.assertFalse(os.path.exists(over))
        self.assertFalse(os.path.exists(cache_dir))  # nothing was published

        # Exactly 8 MiB of recorded reads is allowed; the failed batch left
        # no entry, so the recipe runs again.
        within = os.path.join(self.tmp, "within.qd")
        bundle = catalog.compile_cached(
            [Need("big")], make_recipes(8),
            cache_dir=cache_dir, delivery_file=within,
        )
        self.assertEqual(calls, ["big", "big"])
        self.assertEqual(bundle.read("big"), b"")

        # The successful batch is now a cache hit.
        calls.clear()
        bundle = catalog.compile_cached(
            [Need("big")], make_recipes(8),
            cache_dir=cache_dir,
            delivery_file=os.path.join(self.tmp, "within-2.qd"),
        )
        self.assertEqual(calls, [])
        self.assertEqual(bundle.read("big"), b"")

    def test_existing_delivery_file_is_never_overwritten(self):
        cache_dir = os.path.join(self.tmp, "taken-cache")
        delivery = os.path.join(self.tmp, "taken.qd")
        with open(delivery, "wb") as handle:
            handle.write(b"sentinel")

        calls = []
        with self.assertRaises(FileExistsError):
            station_catalog(b"matte", b"A").compile_cached(
                ROOTS, station_recipes(calls),
                cache_dir=cache_dir, delivery_file=delivery,
            )
        self.assertEqual(calls, ["badge", "ink", "tile"])
        with open(delivery, "rb") as handle:
            self.assertEqual(handle.read(), b"sentinel")

        # The failed job published nothing, so the retry recompiles all.
        calls = []
        bundle = station_catalog(b"matte", b"A").compile_cached(
            ROOTS, station_recipes(calls),
            cache_dir=cache_dir,
            delivery_file=os.path.join(self.tmp, "free.qd"),
        )
        self.assertEqual(calls, ["badge", "ink", "tile"])
        self.assertEqual(bundle.read("tile"), b"T:matte")

    def test_media_failures_surface_as_oserror(self):
        not_a_dir = os.path.join(self.tmp, "not-a-dir")
        with open(not_a_dir, "wb") as handle:
            handle.write(b"x")
        with self.assertRaises(OSError):
            station_catalog(b"matte", b"A").compile_cached(
                ROOTS, station_recipes([]),
                cache_dir=not_a_dir,
                delivery_file=os.path.join(self.tmp, "d1.qd"),
            )
        with self.assertRaises(OSError):
            station_catalog(b"matte", b"A").compile_cached(
                ROOTS, station_recipes([]),
                cache_dir=os.path.join(self.tmp, "cache-ok"),
                delivery_file=os.path.join(self.tmp, "missing-dir", "d.qd"),
            )
        runtime = Runtime()
        with self.assertRaises(OSError):
            runtime.install_compiled_file(
                station_catalog(b"matte", b"A"), ROOTS, RECIPE_IDS,
                os.path.join(self.tmp, "missing.qd"),
            )

    def test_damaged_delivery_files_are_value_errors(self):
        cache_dir = os.path.join(self.tmp, "damage-cache")
        good = os.path.join(self.tmp, "good.qd")
        station_catalog(b"matte", b"A").compile_cached(
            ROOTS, station_recipes([]),
            cache_dir=cache_dir, delivery_file=good,
        )
        with open(good, "rb") as handle:
            payload = handle.read()

        runtime = Runtime()
        runtime.install(station_catalog(b"matte", b"A"), ROOTS)
        damaged = {
            "empty": b"",
            "truncated": payload[:len(payload) // 2],
            "bitflip": payload[:20] + bytes([payload[20] ^ 0xFF]) + payload[21:],
            "trailing": payload + b"extra",
        }
        for label, data in damaged.items():
            path = os.path.join(self.tmp, f"bad-{label}.qd")
            with open(path, "wb") as handle:
                handle.write(data)
            with self.assertRaises(ValueError, msg=label):
                runtime.install_compiled_file(
                    station_catalog(b"matte", b"A"), ROOTS, RECIPE_IDS, path
                )
            self.assertEqual(runtime.read("tile"), b"tile-raw")

    def test_recipe_id_change_bypasses_cache_but_old_id_still_hits(self):
        cache_dir = os.path.join(self.tmp, "ids-cache")
        calls = []
        station_catalog(b"matte", b"A").compile_cached(
            ROOTS, station_recipes(calls),
            cache_dir=cache_dir,
            delivery_file=os.path.join(self.tmp, "id-1.qd"),
        )
        self.assertEqual(calls, ["badge", "ink", "tile"])

        # A new tile recipe id reruns only tile; badge and ink still hit.
        calls = []
        recipes = station_recipes(calls)
        recipes["tile"] = ("tile-2", recipes["tile"][1])
        station_catalog(b"matte", b"A").compile_cached(
            ROOTS, recipes,
            cache_dir=cache_dir,
            delivery_file=os.path.join(self.tmp, "id-2.qd"),
        )
        self.assertEqual(calls, ["tile"])

        # The original id's entry is still in the cache and fully reusable.
        calls = []
        station_catalog(b"matte", b"A").compile_cached(
            ROOTS, station_recipes(calls),
            cache_dir=cache_dir,
            delivery_file=os.path.join(self.tmp, "id-3.qd"),
        )
        self.assertEqual(calls, [])

    def test_paths_accept_strings_and_path_objects(self):
        cache_dir = Path(self.tmp) / "path-cache"
        delivery = Path(self.tmp) / "path-delivery.qd"
        bundle = station_catalog(b"gloss", b"A").compile_cached(
            ROOTS, station_recipes([]),
            cache_dir=cache_dir, delivery_file=delivery,
        )
        self.assertTrue(delivery.is_file())
        self.assertEqual(bundle.read("tile"), b"T:I:blue")

        runtime = Runtime()
        runtime.install_compiled_file(
            station_catalog(b"gloss", b"A"), ROOTS, RECIPE_IDS, delivery
        )
        self.assertEqual(runtime.read("tile"), b"T:I:blue")
        self.assertEqual(runtime.read("spare"), b"spare-1")

        for bad in (123, None, b"bytes-path", ""):
            with self.assertRaises(ValueError, msg=repr(bad)):
                station_catalog(b"gloss", b"A").compile_cached(
                    ROOTS, station_recipes([]),
                    cache_dir=bad, delivery_file=delivery,
                )
            with self.assertRaises(ValueError, msg=repr(bad)):
                station_catalog(b"gloss", b"A").compile_cached(
                    ROOTS, station_recipes([]),
                    cache_dir=cache_dir, delivery_file=bad,
                )
            with self.assertRaises(ValueError, msg=repr(bad)):
                runtime.install_compiled_file(
                    station_catalog(b"gloss", b"A"), ROOTS, RECIPE_IDS, bad
                )

    def test_unselected_delivery_entries_are_inert(self):
        cache_dir = os.path.join(self.tmp, "inert-cache")
        delivery = os.path.join(self.tmp, "inert.qd")
        station_catalog(b"matte", b"A").compile_cached(
            ROOTS, station_recipes([]),
            cache_dir=cache_dir, delivery_file=delivery,
        )
        # Installing only the badge root ignores the tile/ink artifacts.
        runtime = Runtime()
        versions = runtime.install_compiled_file(
            station_catalog(b"matte", b"A"), [Need("badge")],
            {"badge": "badge-1"}, delivery,
        )
        self.assertEqual(versions, {"badge": 1})
        self.assertEqual(runtime.read("badge"), b"B:A")
        with self.assertRaises(KeyError):
            runtime.read("tile")


if __name__ == "__main__":
    unittest.main()
