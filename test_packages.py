from unittest import TestCase

from demo import run
from packages import (
    Catalog,
    Conflict,
    MigrationLoadError,
    StaleMigration,
    Need,
    Release,
    Runtime,
)


class PackagesTest(TestCase):
    def test_shared_dependency_changes_real_resource(self):
        self.assertEqual(run(), ({"font": 2, "renderer": 2},
                                 {"font": 1, "legacy": 1, "renderer": 1},
                                 b"font-legacy"))

    def test_transitive_cycle_terminates_and_constraints_still_apply(self):
        catalog = Catalog([Release("a", 1, b"a", (Need("b"),)),
                           Release("b", 1, b"b", (Need("a"),)),
                           Release("b", 2, b"bad", (Need("a", 2),))])
        self.assertEqual(Runtime().install(catalog, [Need("a")]), {"a": 1, "b": 1})

    def test_missing_transitive_release_and_duplicate_catalog(self):
        release = Release("a", 1, b"a", (Need("b"),))
        with self.assertRaises(Conflict):
            Catalog([release]).resolve([Need("a")])
        with self.assertRaises(ValueError):
            Catalog([release, release])

    def test_install_replaces_not_merges(self):
        catalog = Catalog([Release("a", 1, b"a"), Release("b", 1, b"b")])
        runtime = Runtime()
        runtime.install(catalog, [Need("a")])
        runtime.install(catalog, [Need("b")])
        with self.assertRaises(KeyError):
            runtime.read("a")
        self.assertEqual(runtime.read("b"), b"b")


A1_RESOURCE = b"a1-res"
A2_RESOURCE = b"aa"
B1_RESOURCE = b"bb"
B2_RESOURCE = b"b2-res"
D1_RESOURCE = b"d1"
D2_RESOURCE = b"DDDD"
X1_RESOURCE = b"x"
X2_RESOURCE = b"xxxxx"
STALE_A1_RESOURCE = b"a1-zz"


def migration_releases(*, tight_a2_d=False, a1_resource=A1_RESOURCE):
    a2_dependency = (Need("d", 2, 3),) if tight_a2_d else (Need("d", 1, 3),)
    return [
        Release("a", 1, a1_resource, (Need("d", 1, 2),)),
        Release("a", 2, A2_RESOURCE, a2_dependency + (Need("x", 1, 3),)),
        Release("b", 1, B1_RESOURCE, (Need("d", 1, 2),)),
        Release("b", 2, B2_RESOURCE, (Need("d", 2, 3), Need("x", 1, 2))),
        Release("d", 1, D1_RESOURCE),
        Release("d", 2, D2_RESOURCE),
        Release("x", 1, X1_RESOURCE),
        Release("x", 2, X2_RESOURCE),
    ]


def install_a1_b1(runtime, catalog):
    return runtime.install(catalog, [Need("a", 1, 2), Need("b", 1, 2)])


def recording_loader(catalog, calls, failures=()):
    coordinates = {
        (release.name, release.version): release.resource
        for releases in catalog._index.values()
        for release in releases
    }

    def load(name, version):
        calls.append((name, version))
        if (name, version) in failures:
            raise OSError(f"media failure for {name}-{version}")
        return coordinates[(name, version)]

    return load


class MigrationPlanTest(TestCase):
    def test_small_limit_switches_a_first_and_continues_from_mixed_environment(self):
        catalog = Catalog(migration_releases())
        runtime = Runtime()
        before_versions = install_a1_b1(runtime, catalog)
        self.assertEqual(before_versions, {"a": 1, "b": 1, "d": 1})

        plan = runtime.plan_migration(
            catalog,
            {"a": 1, "b": 1},
            {"a": 2, "b": 2},
            byte_limit=17,
            batch_limit=2,
        )

        self.assertEqual([step.roots for step in plan.steps], [("a",), ("b",)])
        self.assertEqual(plan.steps[0].peak_bytes, 13)
        self.assertEqual(plan.steps[1].peak_bytes, 17)
        self.assertEqual(
            dict(plan.steps[0].versions),
            {"a": 2, "b": 1, "d": 1, "x": 1},
        )
        self.assertEqual(
            dict(plan.steps[1].versions),
            {"a": 2, "b": 2, "d": 2, "x": 1},
        )
        with self.assertRaises(TypeError):
            plan.steps[0].versions["z"] = 9

        first_load_reads = []

        def first_load(name, version):
            first_load_reads.append(
                {package: runtime.read(package) for package in ("a", "b", "d")}
            )
            return recording_loader(catalog, [])(name, version)

        mixed_versions = plan.apply_next(load=first_load)
        self.assertEqual(
            mixed_versions, {"a": 2, "b": 1, "d": 1, "x": 1}
        )
        self.assertTrue(first_load_reads)
        for active_reads in first_load_reads:
            self.assertEqual(
                active_reads,
                {"a": A1_RESOURCE, "b": B1_RESOURCE, "d": D1_RESOURCE},
            )

        self.assertEqual(runtime.read("a"), A2_RESOURCE)
        self.assertEqual(runtime.read("b"), B1_RESOURCE)
        self.assertEqual(runtime.read("d"), D1_RESOURCE)
        self.assertEqual(runtime.read("x"), X1_RESOURCE)

        failed_calls = []
        with self.assertRaises(MigrationLoadError):
            plan.apply_next(
                load=recording_loader(
                    catalog, failed_calls, failures={("b", 2)}
                )
            )
        self.assertIn(("b", 2), failed_calls)

        self.assertEqual(runtime.versions(), mixed_versions)
        self.assertEqual(runtime.read("a"), A2_RESOURCE)
        self.assertEqual(runtime.read("b"), B1_RESOURCE)
        self.assertEqual(runtime.read("d"), D1_RESOURCE)
        self.assertEqual(runtime.read("x"), X1_RESOURCE)

        retry_calls = []
        final_versions = plan.apply_next(
            load=recording_loader(catalog, retry_calls)
        )
        self.assertEqual(
            final_versions, {"a": 2, "b": 2, "d": 2, "x": 1}
        )
        self.assertCountEqual(retry_calls, [("b", 2), ("d", 2)])
        self.assertNotIn(("a", 2), retry_calls)
        self.assertNotIn(("x", 1), retry_calls)

        self.assertEqual(runtime.read("a"), A2_RESOURCE)
        self.assertEqual(runtime.read("b"), B2_RESOURCE)
        self.assertEqual(runtime.read("d"), D2_RESOURCE)
        self.assertEqual(runtime.read("x"), X1_RESOURCE)

        def forbidden_load(name, version):
            raise AssertionError("completed plan must not load more resources")

        self.assertIsNone(plan.apply_next(load=forbidden_load))

    def test_tightened_d_constraint_requires_one_joint_batch(self):
        catalog = Catalog(migration_releases(tight_a2_d=True))
        runtime = Runtime()
        before_versions = install_a1_b1(runtime, catalog)

        with self.assertRaises(Conflict):
            runtime.plan_migration(
                catalog,
                {"a": 1, "b": 1},
                {"a": 2, "b": 2},
                byte_limit=23,
                batch_limit=1,
            )
        with self.assertRaises(Conflict):
            runtime.plan_migration(
                catalog,
                {"a": 1, "b": 1},
                {"a": 2, "b": 2},
                byte_limit=22,
                batch_limit=2,
            )

        plan = runtime.plan_migration(
            catalog,
            {"a": 1, "b": 1},
            {"a": 2, "b": 2},
            byte_limit=23,
            batch_limit=2,
        )
        self.assertEqual(len(plan.steps), 1)
        self.assertEqual(plan.steps[0].roots, ("a", "b"))
        self.assertEqual(plan.steps[0].peak_bytes, 23)
        self.assertEqual(
            dict(plan.steps[0].versions),
            {"a": 2, "b": 2, "d": 2, "x": 1},
        )

        calls = []
        with self.assertRaises(MigrationLoadError):
            plan.apply_next(
                load=recording_loader(catalog, calls, failures={("b", 2)})
            )
        self.assertEqual(runtime.versions(), before_versions)
        self.assertEqual(runtime.read("a"), A1_RESOURCE)
        self.assertEqual(runtime.read("b"), B1_RESOURCE)
        self.assertEqual(runtime.read("d"), D1_RESOURCE)
        self.assertNotIn("x", runtime.versions())

        final_versions = plan.apply_next(
            load=recording_loader(catalog, [])
        )
        self.assertEqual(
            final_versions, {"a": 2, "b": 2, "d": 2, "x": 1}
        )
        self.assertEqual(runtime.read("a"), A2_RESOURCE)
        self.assertEqual(runtime.read("b"), B2_RESOURCE)
        self.assertEqual(runtime.read("d"), D2_RESOURCE)
        self.assertEqual(runtime.read("x"), X1_RESOURCE)

    def test_loose_d_constraint_allows_joint_or_a_first_route(self):
        catalog = Catalog(migration_releases())
        runtime = Runtime()
        install_a1_b1(runtime, catalog)
        plan = runtime.plan_migration(
            catalog,
            {"a": 1, "b": 1},
            {"a": 2, "b": 2},
            byte_limit=23,
            batch_limit=2,
        )

        root_path = [step.roots for step in plan.steps]
        self.assertIn(root_path, [[("a", "b")], [("a",), ("b",)]])
        for step in plan.steps:
            self.assertLessEqual(step.peak_bytes, 23)

        versions = plan.apply_next()
        while versions is not None:
            versions = plan.apply_next()
        self.assertEqual(
            runtime.versions(), {"a": 2, "b": 2, "d": 2, "x": 1}
        )

    def test_stale_active_closure_is_rejected_without_loading(self):
        catalog = Catalog(migration_releases())
        runtime = Runtime()
        install_a1_b1(runtime, catalog)
        plan = runtime.plan_migration(
            catalog,
            {"a": 1, "b": 1},
            {"a": 2, "b": 2},
            byte_limit=17,
            batch_limit=2,
        )

        stale_catalog = Catalog(
            migration_releases(a1_resource=STALE_A1_RESOURCE)
        )
        runtime.install(
            stale_catalog, [Need("a", 1, 2), Need("b", 1, 2)]
        )

        calls = []
        with self.assertRaises(StaleMigration):
            plan.apply_next(load=recording_loader(catalog, calls))
        self.assertEqual(calls, [])
        self.assertEqual(runtime.read("a"), STALE_A1_RESOURCE)
        self.assertEqual(
            runtime.versions(), {"a": 1, "b": 1, "d": 1}
        )

    def test_zero_step_plan_and_current_byte_limit_conflict(self):
        catalog = Catalog([Release("a", 1, b"abc")])
        runtime = Runtime()
        runtime.install(catalog, [Need("a", 1, 2)])

        plan = runtime.plan_migration(
            catalog, {"a": 1}, {"a": 1}, byte_limit=3, batch_limit=1
        )
        self.assertEqual(plan.steps, ())
        self.assertIsNone(plan.apply_next())

        with self.assertRaises(Conflict):
            runtime.plan_migration(
                catalog, {"a": 1}, {"a": 1}, byte_limit=2, batch_limit=1
            )

    def test_invalid_arguments_raise_value_error(self):
        catalog = Catalog(migration_releases())
        runtime = Runtime()
        install_a1_b1(runtime, catalog)

        with self.assertRaises(ValueError):
            runtime.plan_migration(
                catalog,
                {"a": 1},
                {"a": 1, "b": 2},
                byte_limit=100,
                batch_limit=1,
            )
        with self.assertRaises(ValueError):
            runtime.plan_migration(
                catalog,
                {"a": 1, "b": 1},
                {"a": 1, "b": 0},
                byte_limit=100,
                batch_limit=1,
            )
        with self.assertRaises(ValueError):
            runtime.plan_migration(
                catalog,
                {"a": 1, "b": 1},
                {"a": 1, "b": 2},
                byte_limit=True,
                batch_limit=1,
            )
        with self.assertRaises(ValueError):
            runtime.plan_migration(
                catalog,
                {"a": 1, "b": 1},
                {"a": 1, "b": 2},
                byte_limit=100,
                batch_limit=True,
            )

    def test_catalog_agreement_limits_raise_value_error(self):
        too_many_names = Catalog(
            [Release(f"p{i}", 1, b"") for i in range(9)]
        )
        runtime = Runtime()
        runtime.install(too_many_names, [Need("p0", 1, 2)])
        with self.assertRaises(ValueError):
            runtime.plan_migration(
                too_many_names,
                {"p0": 1},
                {"p0": 1},
                byte_limit=0,
                batch_limit=1,
            )

        too_many_versions = Catalog(
            [Release("a", version, b"") for version in range(1, 5)]
        )
        runtime = Runtime()
        runtime.install(too_many_versions, [Need("a", 1, 2)])
        with self.assertRaises(ValueError):
            runtime.plan_migration(
                too_many_versions,
                {"a": 1},
                {"a": 4},
                byte_limit=0,
                batch_limit=1,
            )

        oversized = Catalog([Release("a", 1, b"x" * (1024 * 1024 + 1))])
        runtime = Runtime()
        runtime.install(oversized, [Need("a", 1, 2)])
        with self.assertRaises(ValueError):
            runtime.plan_migration(
                oversized,
                {"a": 1},
                {"a": 1},
                byte_limit=10**9,
                batch_limit=1,
            )

    def test_loader_bad_data_is_migration_load_error_and_retryable(self):
        catalog = Catalog([Release("a", 1, b"old"), Release("a", 2, b"new")])
        runtime = Runtime()
        runtime.install(catalog, [Need("a", 1, 2)])
        plan = runtime.plan_migration(
            catalog, {"a": 1}, {"a": 2}, byte_limit=100, batch_limit=1
        )

        with self.assertRaises(MigrationLoadError):
            plan.apply_next(load=lambda name, version: b"wrong")
        self.assertEqual(runtime.read("a"), b"old")

        self.assertEqual(
            plan.apply_next(
                load=lambda name, version: catalog._index["a"][0].resource
            ),
            {"a": 2},
        )
        self.assertEqual(runtime.read("a"), b"new")
