import unittest

from packages import (
    Catalog,
    FanoutBlocked,
    FanoutSpillError,
    Need,
    Release,
    Runtime,
)


BLOCKS = [f"block-{i}".encode().ljust(8, b".") for i in range(4)]
RESOURCE = b"".join(BLOCKS)
OLD_BLOCKS = [f"old-{i:04d}".encode() for i in range(4)]
NEW_BLOCKS = [f"NEW-{i:04d}".encode() for i in range(4)]
OLD_RESOURCE = b"".join(OLD_BLOCKS)
NEW_RESOURCE = b"".join(NEW_BLOCKS)


class RecordingSource:
    def __init__(self, blocks):
        self.blocks = blocks
        self.pulls = []
        self.replays = []

    def pull(self, release, index):
        self.pulls.append((release, index))
        return self.blocks[index]

    def replay(self, release, index):
        self.replays.append((release, index))
        return self.blocks[index]

    @property
    def pull_indexes(self):
        return [index for _, index in self.pulls]

    @property
    def replay_indexes(self):
        return [index for _, index in self.replays]


class ReleaseResourceSource:
    """Read through the exact Release object passed by the session."""

    width = 8

    def __init__(self):
        self.pulls = []
        self.replays = []

    def _slice(self, release, index):
        start = index * self.width
        return release.resource[start:start + self.width]

    def pull(self, release, index):
        self.pulls.append((release, index))
        return self._slice(release, index)

    def replay(self, release, index):
        self.replays.append((release, index))
        return self._slice(release, index)

    @property
    def pull_indexes(self):
        return [index for _, index in self.pulls]

    @property
    def replay_indexes(self):
        return [index for _, index in self.replays]


class DictSpill:
    def __init__(self, *, fail_put=False):
        self.fail_put = fail_put
        self.stored = {}
        self.put_indexes = []
        self.get_indexes = []
        self.drop_indexes = []

    def put(self, index, data):
        self.put_indexes.append(index)
        if self.fail_put:
            raise OSError("spill is unavailable")
        self.stored[index] = data

    def get(self, index):
        self.get_indexes.append(index)
        return self.stored[index]

    def drop(self, index):
        self.drop_indexes.append(index)
        del self.stored[index]


def installed_runtime(resource=RESOURCE, version=1, *, from_volume=False):
    release = Release("media", version, resource)
    runtime = Runtime()
    roots = [Need("media", version, version + 1)]
    if from_volume:
        runtime.install_from_volumes({"field-volume": (release,)}, roots)
    else:
        runtime.install(Catalog([release]), roots)
    return runtime, release


class FanoutAcceptanceTest(unittest.TestCase):
    def test_slow_reader_frees_the_single_hot_slot(self):
        runtime, release = installed_runtime()
        source = RecordingSource(BLOCKS)
        fanout = runtime.open_fanout(
            "media",
            ("fast", "slow"),
            block_count=4,
            pull=source.pull,
            hot_blocks=1,
        )

        # Opening registers cursors but does not advance the source.
        self.assertEqual(source.pulls, [])

        self.assertEqual(fanout.read_next("fast"), BLOCKS[0])
        self.assertEqual(source.pull_indexes, [0])
        self.assertIs(source.pulls[0][0], release)

        with self.assertRaises(FanoutBlocked):
            fanout.read_next("fast")
        # Refusal is before pulling block 1.
        self.assertEqual(source.pull_indexes, [0])

        # The slow reader consumes block 0, releasing the only hot slot.
        self.assertEqual(fanout.read_next("slow"), BLOCKS[0])
        self.assertEqual(fanout.read_next("fast"), BLOCKS[1])
        self.assertEqual(source.pull_indexes, [0, 1])
        self.assertTrue(all(seen_release is release
                            for seen_release, _ in source.pulls))

        fanout.close("fast")
        fanout.close("slow")

    def test_closed_slow_reader_also_unblocks_and_then_is_unknown_as_closed(self):
        runtime, _ = installed_runtime()
        source = RecordingSource(BLOCKS)
        fanout = runtime.open_fanout(
            "media", ("fast", "slow"),
            block_count=4, pull=source.pull, hot_blocks=1,
        )

        self.assertEqual(fanout.read_next("fast"), BLOCKS[0])
        with self.assertRaises(FanoutBlocked):
            fanout.read_next("fast")
        self.assertEqual(source.pull_indexes, [0])

        fanout.close("slow")
        fanout.close("slow")  # idempotent for a known, exited consumer
        with self.assertRaises(KeyError):
            fanout.read_next("slow")
        with self.assertRaises(KeyError):
            fanout.close("never-heard-of")
        with self.assertRaises(KeyError):
            fanout.read_next("never-heard-of")

        self.assertEqual(fanout.read_next("fast"), BLOCKS[1])
        self.assertEqual(source.pull_indexes, [0, 1])
        fanout.close("fast")

    def test_failed_spill_write_leaves_original_block_readable(self):
        runtime, _ = installed_runtime()
        source = RecordingSource(BLOCKS)
        spill = DictSpill(fail_put=True)
        fanout = runtime.open_fanout(
            "media", ("fast", "slow"),
            block_count=4, pull=source.pull, hot_blocks=1,
            spill=spill, spill_blocks=2,
        )

        self.assertEqual(fanout.read_next("fast"), BLOCKS[0])
        with self.assertRaises(FanoutSpillError):
            fanout.read_next("fast")
        self.assertEqual(source.pull_indexes, [0])
        self.assertEqual(fanout.read_next("slow"), BLOCKS[0])
        self.assertEqual(spill.stored, {})

    def test_one_shot_source_recovers_spill_and_hits_true_capacity_boundary(self):
        runtime, release = installed_runtime()
        source = RecordingSource(BLOCKS)
        spill = DictSpill(fail_put=True)
        fanout = runtime.open_fanout(
            "media", ("fast", "slow"),
            block_count=4,
            pull=source.pull,
            hot_blocks=1,
            spill=spill,
            spill_blocks=2,
        )

        self.assertEqual(fanout.read_next("fast"), BLOCKS[0])
        with self.assertRaises(FanoutSpillError):
            fanout.read_next("fast")
        self.assertEqual(source.pull_indexes, [0])
        self.assertEqual(spill.put_indexes, [0])
        self.assertEqual(spill.stored, {})

        # Repair from the same failure point without moving the slow cursor.
        spill.fail_put = False
        self.assertEqual(fanout.read_next("fast"), BLOCKS[1])
        self.assertEqual(fanout.read_next("fast"), BLOCKS[2])
        self.assertEqual(source.pull_indexes, [0, 1, 2])
        self.assertTrue(all(seen_release is release
                            for seen_release, _ in source.pulls))

        # Three owed blocks now occupy one hot plus two spill slots.
        with self.assertRaises(FanoutBlocked):
            fanout.read_next("fast")
        self.assertEqual(source.pull_indexes, [0, 1, 2])
        self.assertEqual(set(spill.stored), {0, 1})

        # Catching the slow reader releases spill and hot slots in order.
        for index in range(3):
            self.assertEqual(fanout.read_next("slow"), BLOCKS[index])
        self.assertEqual(spill.stored, {})

        self.assertEqual(fanout.read_next("fast"), BLOCKS[3])
        self.assertEqual(source.pull_indexes, [0, 1, 2, 3])
        self.assertEqual(fanout.read_next("slow"), BLOCKS[3])
        self.assertIsNone(fanout.read_next("fast"))
        self.assertIsNone(fanout.read_next("slow"))
        self.assertEqual(spill.stored, {})

    def test_closing_slow_reader_releases_all_spill_slots(self):
        runtime, _ = installed_runtime()
        source = RecordingSource(BLOCKS)
        spill = DictSpill()
        fanout = runtime.open_fanout(
            "media", ("fast", "slow"),
            block_count=4, pull=source.pull, hot_blocks=1,
            spill=spill, spill_blocks=2,
        )

        self.assertEqual(fanout.read_next("fast"), BLOCKS[0])
        self.assertEqual(fanout.read_next("fast"), BLOCKS[1])
        self.assertEqual(fanout.read_next("fast"), BLOCKS[2])
        with self.assertRaises(FanoutBlocked):
            fanout.read_next("fast")
        self.assertEqual(source.pull_indexes, [0, 1, 2])
        self.assertEqual(len(spill.stored), 2)

        fanout.close("slow")
        self.assertEqual(spill.stored, {})
        self.assertEqual(set(spill.drop_indexes), {0, 1})

        self.assertEqual(fanout.read_next("fast"), BLOCKS[3])
        self.assertIsNone(fanout.read_next("fast"))
        self.assertEqual(source.pull_indexes, [0, 1, 2, 3])
        self.assertEqual(spill.stored, {})

    def _replay_lag_boundary(self, *, with_spill):
        old_release = Release("media", 1, OLD_RESOURCE)
        runtime = Runtime()
        # First open against an actual multi-volume installation result.
        runtime.install_from_volumes(
            {"field-volume": (old_release,)},
            [Need("media", 1, 2)],
        )
        source = ReleaseResourceSource()
        spill = DictSpill() if with_spill else None

        fanout = runtime.open_fanout(
            "media", ("fast", "slow"),
            block_count=4,
            pull=source.pull,
            replay=source.replay,
            hot_blocks=1,
            spill=spill,
            spill_blocks=3 if with_spill else 0,
        )

        # Fast reader runs all the way despite the slow reader remaining at 0.
        for index in range(4):
            self.assertEqual(fanout.read_next("fast"), OLD_BLOCKS[index])
        self.assertEqual(source.pull_indexes, [0, 1, 2, 3])
        self.assertEqual(len(source.pulls), 4)
        self.assertTrue(all(release is old_release
                            for release, _ in source.pulls))

        # A later ordinary install has same coordinate but different bytes.
        new_release = Release("media", 1, NEW_RESOURCE)
        runtime.install(Catalog([new_release]), [Need("media", 1, 2)])
        self.assertEqual(runtime.read("media"), NEW_RESOURCE)

        # The old session remains bound to the old Release and reads old bytes.
        for index in range(4):
            self.assertEqual(fanout.read_next("slow"), OLD_BLOCKS[index])

        self.assertTrue(source.replays, "expected at least one replay")
        self.assertTrue(all(release is old_release
                            for release, _ in source.replays))
        self.assertIn(0, source.replay_indexes)
        if with_spill:
            self.assertEqual(spill.stored, {})

        # A new session binds the current, different-bytes installation.
        new_source = ReleaseResourceSource()
        next_session = runtime.open_fanout(
            "media", ("only",),
            block_count=4, pull=new_source.pull, hot_blocks=1,
        )
        for index in range(4):
            self.assertEqual(next_session.read_next("only"), NEW_BLOCKS[index])
        self.assertTrue(all(release is new_release
                            for release, _ in new_source.pulls))

    def test_open_binds_actual_installed_release_not_catalog_preference(self):
        old_release = Release("media", 1, RESOURCE)
        preferred_release = Release("media", 2, b"preferred-but-not-installed")
        catalog = Catalog([old_release, preferred_release])
        runtime = Runtime()
        runtime.install(catalog, [Need("media", 1, 2)])
        source = RecordingSource(BLOCKS)

        fanout = runtime.open_fanout(
            "media", ("fast", "slow"),
            block_count=4, pull=source.pull, hot_blocks=1, replay=source.replay,
        )
        self.assertIs(fanout.release, old_release)
        self.assertEqual(fanout.read_next("fast"), BLOCKS[0])
        self.assertIs(source.pulls[0][0], old_release)
        fanout.close("fast")
        fanout.close("slow")

    def test_replay_without_spill_uses_bound_old_release(self):
        self._replay_lag_boundary(with_spill=False)

    def test_replay_with_three_spill_slots_allows_either_path(self):
        self._replay_lag_boundary(with_spill=True)

    def test_replay_makes_broken_spill_irrelevant(self):
        runtime, old_release = installed_runtime(OLD_RESOURCE)
        source = ReleaseResourceSource()
        spill = DictSpill(fail_put=True)
        fanout = runtime.open_fanout(
            "media", ("fast", "slow"),
            block_count=4, pull=source.pull, replay=source.replay,
            hot_blocks=1, spill=spill, spill_blocks=3,
        )

        for index in range(4):
            self.assertEqual(fanout.read_next("fast"), OLD_BLOCKS[index])
        for index in range(4):
            self.assertEqual(fanout.read_next("slow"), OLD_BLOCKS[index])
        self.assertTrue(all(release is old_release
                            for release, _ in source.replays))
        self.assertEqual(spill.stored, {})


class FanoutValidationAndLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.runtime, self.release = installed_runtime()

    def open_fanout(self, **overrides):
        options = dict(
            block_count=4,
            pull=lambda release, index: BLOCKS[index],
            hot_blocks=1,
        )
        options.update(overrides)
        consumers = options.pop("consumers", ("a", "b"))
        return self.runtime.open_fanout("media", consumers, **options)

    def test_missing_package_is_key_error_without_opening(self):
        runtime = Runtime()
        pulls = []
        with self.assertRaises(KeyError):
            runtime.open_fanout(
                "absent", ("a",), block_count=1,
                pull=lambda release, index: pulls.append(index) or BLOCKS[0],
                hot_blocks=1,
            )
        self.assertEqual(pulls, [])

    def test_numeric_limits_and_booleans(self):
        invalid_values = [
            ("block_count", -1), ("block_count", 4097),
            ("block_count", True), ("block_count", False),
            ("block_count", 1.0), ("block_count", "4"),
            ("hot_blocks", 0), ("hot_blocks", 65),
            ("hot_blocks", True), ("hot_blocks", 1.5),
            ("spill_blocks", -1), ("spill_blocks", 4097),
            ("spill_blocks", True), ("spill_blocks", False),
        ]
        for field, value in invalid_values:
            with self.subTest(field=field, value=value):
                with self.assertRaises(ValueError):
                    self.open_fanout(**{field: value})

        # Boundary values are accepted.
        self.open_fanout(block_count=0, hot_blocks=1, spill_blocks=0)
        self.open_fanout(block_count=4096, hot_blocks=64, spill_blocks=4096,
                         spill=DictSpill())

    def test_consumer_identifiers_are_validated(self):
        invalid_consumers = [
            (),
            ("",),
            ("ok", ""),
            ("ok", 1),
            ("same", "same"),
            tuple(f"c{i}" for i in range(9)),
            "a-string-is-not-a-collection-of-ids",
            b"bytes",
        ]
        for consumers in invalid_consumers:
            with self.subTest(consumers=consumers):
                with self.assertRaises(ValueError):
                    self.open_fanout(consumers=consumers)

        eight = tuple(f"c{i}" for i in range(8))
        self.open_fanout(consumers=eight)

    def test_callbacks_and_spill_are_validated(self):
        with self.assertRaises(ValueError):
            self.open_fanout(pull=None)
        with self.assertRaises(ValueError):
            self.open_fanout(replay=object())
        with self.assertRaises(ValueError):
            self.open_fanout(spill_blocks=1)
        with self.assertRaises(ValueError):
            self.open_fanout(spill=object(), spill_blocks=1)

    def test_zero_blocks_is_immediately_exhausted_and_pulls_nothing(self):
        source = RecordingSource(BLOCKS)
        fanout = self.open_fanout(
            consumers=("a",), block_count=0, pull=source.pull,
        )
        self.assertIsNone(fanout.read_next("a"))
        self.assertIsNone(fanout.read_next("a"))
        self.assertEqual(source.pulls, [])
        fanout.close("a")

    def test_context_manager_closes_every_consumer(self):
        spill = DictSpill()
        with self.open_fanout(spill=spill, spill_blocks=1) as fanout:
            fanout.read_next("a")
            fanout.read_next("b")
        with self.assertRaises(KeyError):
            fanout.read_next("a")
        self.assertEqual(spill.stored, {})


if __name__ == "__main__":
    unittest.main()
