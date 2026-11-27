from unittest import TestCase

from packages import (
    Catalog,
    Conflict,
    Need,
    Release,
    Runtime,
)


def recovery_catalog():
    """Catalog described in the offline acceptance drill.

    Each release carries a distinct byte fill of the mandated length.
    """
    return Catalog([
        Release("renderer", 1, b"r1", (Need("codec", 1, 3),)),
        Release("renderer", 2, b"r2", (Need("codec", 3, 4),)),
        Release("codec", 1, b"c1x1", (Need("tables", 1, 2),)),
        Release("codec", 2, b"c2xxx", ()),
        Release("codec", 3, b"3", ()),
        Release("tables", 1, b"t", (Need("codec", 1, 2),)),
    ])


EXISTING = {
    "a": [("renderer", 1), ("codec", 1), ("tables", 1)],
    "b": [("renderer", 2), ("codec", 2)],
    "c": [("codec", 3)],
}
CAPS = {"a": 10, "b": 9, "c": 6}
RENDERER_1 = [Need("renderer", 1, 2)]
RENDERER_2 = [Need("renderer", 2, 3)]
PROFILES = [RENDERER_1, RENDERER_2]
RESOURCE_SIZES = {
    ("renderer", 1): 2, ("renderer", 2): 2,
    ("codec", 1): 4, ("codec", 2): 5, ("codec", 3): 1,
    ("tables", 1): 1,
}


def bundle_bytes(bundle):
    return {
        volume: sum(len(release.resource) for release in releases)
        for volume, releases in bundle.items()
    }


def extra_bytes(bundle, existing):
    total = 0
    per_volume = {}
    for volume, releases in bundle.items():
        base = set(existing[volume])
        spent = sum(
            len(release.resource)
            for release in releases
            if (release.name, release.version) not in base
        )
        per_volume[volume] = spent
        total += spent
    return total, per_volume


def present(bundle, missing):
    return {
        volume: releases
        for volume, releases in bundle.items()
        if volume != missing
    }


class RecoveryBundleTest(TestCase):
    def setUp(self):
        self.catalog = recovery_catalog()

    def assert_well_formed(self, bundle, extra_limit):
        self.assertEqual(set(bundle), set(EXISTING))
        for volume, releases in bundle.items():
            self.assertIsInstance(releases, tuple)
            coordinates = [
                (release.name, release.version) for release in releases
            ]
            # One copy per coordinate on a volume; original entries preserved.
            self.assertEqual(len(coordinates), len(set(coordinates)))
            for coordinate in EXISTING[volume]:
                self.assertIn(coordinate, coordinates)
        self.assertLessEqual(
            max(bundle_bytes(bundle).items(), key=lambda item: item[1])[1],
            max(CAPS.values()),
        )
        for volume, used in bundle_bytes(bundle).items():
            self.assertLessEqual(used, CAPS[volume])
        total, _ = extra_bytes(bundle, EXISTING)
        self.assertLessEqual(total, extra_limit)

    def test_five_byte_bundle_survives_every_single_volume_loss(self):
        bundle = self.catalog.prepare_recovery_bundle(
            EXISTING, PROFILES, volume_limits=CAPS, extra_limit=5
        )
        self.assert_well_formed(bundle, 5)
        total, per_volume = extra_bytes(bundle, EXISTING)
        self.assertEqual(total, 5)

        expected = {
            None: {"codec": 2, "renderer": 1},
            "a": {"codec": 2, "renderer": 1},
            "b": {"codec": 1, "renderer": 1, "tables": 1},
            "c": {"codec": 2, "renderer": 1},
        }
        for missing in (None, "a", "b", "c"):
            runtime = Runtime()
            versions = runtime.install_from_volumes(
                present(bundle, missing), RENDERER_1
            )
            self.assertEqual(versions, expected[missing])
            if missing == "b":
                self.assertEqual(runtime.read("codec"), b"c1x1")
                self.assertEqual(runtime.read("tables"), b"t")
            else:
                self.assertEqual(runtime.read("codec"), b"c2xxx")

            runtime2 = Runtime()
            versions2 = runtime2.install_from_volumes(
                present(bundle, missing), RENDERER_2
            )
            self.assertEqual(
                versions2, {"codec": 3, "renderer": 2}
            )
            self.assertEqual(runtime2.read("codec"), b"3")

    def test_four_byte_budget_is_unsolvable(self):
        with self.assertRaises(Conflict):
            self.catalog.prepare_recovery_bundle(
                EXISTING, PROFILES, volume_limits=CAPS, extra_limit=4
            )

    def test_larger_budget_keeps_a_valid_bundle_and_allows_codec2_redundancy(self):
        bundle = self.catalog.prepare_recovery_bundle(
            EXISTING, PROFILES, volume_limits=CAPS, extra_limit=10
        )
        self.assert_well_formed(bundle, 10)

        # Build a 10-byte material that additionally mirrors codec2 onto c,
        # so losing b still lets renderer 1 select codec 2.
        codec2 = next(
            release
            for release in bundle["b"]
            if (release.name, release.version) == ("codec", 2)
        )
        redundant = dict(bundle)
        redundant["c"] = bundle["c"] + (codec2,)
        self.assertLessEqual(
            sum(len(release.resource) for release in redundant["c"]), CAPS["c"]
        )
        total, _ = extra_bytes(redundant, EXISTING)
        self.assertEqual(total, 10)

        runtime = Runtime()
        versions = runtime.install_from_volumes(
            present(redundant, "b"), RENDERER_1
        )
        self.assertEqual(versions, {"codec": 2, "renderer": 1})
        self.assertEqual(runtime.read("codec"), b"c2xxx")

    def test_existing_material_over_capacity_is_a_conflict(self):
        caps = dict(CAPS)
        caps["a"] = 6  # a already holds 2 + 4 + 1 = 7 bytes
        with self.assertRaises(Conflict):
            self.catalog.prepare_recovery_bundle(
                EXISTING, PROFILES, volume_limits=caps, extra_limit=100
            )

    def test_invalid_arguments_raise_value_error(self):
        def call(**overrides):
            kwargs = dict(
                existing=EXISTING, profiles=PROFILES,
                volume_limits=CAPS, extra_limit=5,
            )
            kwargs.update(overrides)
            with self.assertRaises(ValueError):
                self.catalog.prepare_recovery_bundle(**kwargs)

        call(existing={"a": EXISTING["a"], "b": EXISTING["b"]})
        call(
            existing={
                **EXISTING,
                "a": EXISTING["a"] + [("ghost", 1)],
            }
        )
        call(
            existing={
                **EXISTING,
                "a": EXISTING["a"] + [("renderer", 1)],
            }
        )
        call(extra_limit=True)
        call(extra_limit=-1)
        call(volume_limits={"a": 10, "b": 9, "z": 6})
        call(profiles=[])
        call(profiles=[[]])
        call(profiles=[RENDERER_1] * 7)
        call(profiles=[RENDERER_1 + [Need("renderer")] * 6])

    def test_inputs_and_catalog_are_not_mutated(self):
        snapshot = {
            volume: list(coordinates)
            for volume, coordinates in EXISTING.items()
        }
        profiles_snapshot = [list(profile) for profile in PROFILES]
        self.catalog.prepare_recovery_bundle(
            EXISTING, PROFILES, volume_limits=CAPS, extra_limit=5
        )
        self.assertEqual(
            {v: list(c) for v, c in EXISTING.items()}, snapshot
        )
        self.assertEqual(
            [list(profile) for profile in PROFILES], profiles_snapshot
        )
        # Catalog still resolves exactly as before through the public entry.
        self.assertEqual(
            self.catalog.resolve(RENDERER_1)["renderer"].version, 1
        )
        self.assertEqual(
            self.catalog.resolve(RENDERER_2)["codec"].version, 3
        )


class InstallFromVolumesTest(TestCase):
    def setUp(self):
        self.catalog = recovery_catalog()
        self.bundle = self.catalog.prepare_recovery_bundle(
            EXISTING, PROFILES, volume_limits=CAPS, extra_limit=5
        )

    def test_empty_roots_and_zero_volumes_give_empty_environment(self):
        runtime = Runtime()
        self.assertEqual(runtime.install_from_volumes({}, []), {})
        self.assertEqual(runtime.versions(), {})

    def test_identical_copies_merge_and_reads_return_selected_bytes(self):
        runtime = Runtime()
        versions = runtime.install_from_volumes(self.bundle, RENDERER_1)
        self.assertEqual(versions, {"codec": 2, "renderer": 1})
        self.assertEqual(runtime.read("renderer"), b"r1")
        self.assertEqual(runtime.read("codec"), b"c2xxx")

    def test_missing_transitive_dependency_is_rejected_without_side_effects(self):
        # B is absent and every tables 1 copy is removed from the field.
        field = {
            volume: tuple(
                release for release in releases
                if release.name != "tables"
            )
            for volume, releases in present(self.bundle, "b").items()
        }
        runtime = Runtime()
        runtime.install(self.catalog, RENDERER_2)
        saved_versions = runtime.versions()
        saved_bytes = {
            name: runtime.read(name) for name in saved_versions
        }
        with self.assertRaises(Conflict):
            runtime.install_from_volumes(field, RENDERER_1)
        self.assertEqual(runtime.versions(), saved_versions)
        for name, data in saved_bytes.items():
            self.assertEqual(runtime.read(name), data)

    def test_inconsistent_resource_bytes_reject_the_whole_load(self):
        bad = {volume: tuple(releases) for volume, releases in self.bundle.items()}
        bad["b"] = tuple(
            Release(
                release.name, release.version,
                b"XXX" if (release.name, release.version) == ("renderer", 1)
                else release.resource,
                release.dependencies,
            )
            for release in bad["b"]
        )
        runtime = Runtime()
        runtime.install(self.catalog, RENDERER_2)
        saved_versions = runtime.versions()
        saved_bytes = {
            name: runtime.read(name) for name in saved_versions
        }
        # Rejected even though the requested closure never reads renderer 1
        # from the conflicting pair alone; the material check is global.
        with self.assertRaises(ValueError):
            runtime.install_from_volumes(bad, RENDERER_2)
        self.assertEqual(runtime.versions(), saved_versions)
        for name, data in saved_bytes.items():
            self.assertEqual(runtime.read(name), data)

    def test_inconsistent_dependency_declaration_rejects_the_whole_load(self):
        bad = {volume: tuple(releases) for volume, releases in self.bundle.items()}
        bad["c"] = tuple(
            Release(
                release.name, release.version, release.resource,
                (Need("tables", 1, 2),)
                if (release.name, release.version) == ("codec", 3)
                else release.dependencies,
            )
            for release in bad["c"]
        )
        runtime = Runtime()
        runtime.install(self.catalog, RENDERER_1)
        saved_versions = runtime.versions()
        saved_bytes = {
            name: runtime.read(name) for name in saved_versions
        }
        with self.assertRaises(ValueError):
            runtime.install_from_volumes(bad, RENDERER_1)
        self.assertEqual(runtime.versions(), saved_versions)
        for name, data in saved_bytes.items():
            self.assertEqual(runtime.read(name), data)

    def test_duplicate_coordinate_on_one_volume_is_rejected(self):
        bad = dict(self.bundle)
        bad["a"] = self.bundle["a"] + (self.bundle["a"][0],)
        with self.assertRaises(ValueError):
            Runtime().install_from_volumes(bad, RENDERER_1)

    def test_too_many_volumes_and_bad_shapes_raise_value_error(self):
        with self.assertRaises(ValueError):
            Runtime().install_from_volumes({**self.bundle, "d": ()}, RENDERER_1)
        with self.assertRaises(ValueError):
            Runtime().install_from_volumes(["not", "a", "mapping"], RENDERER_1)
        with self.assertRaises(ValueError):
            Runtime().install_from_volumes(self.bundle, Need("renderer"))
        with self.assertRaises(ValueError):
            Runtime().install_from_volumes(
                {"a": [release for release in self.bundle["a"]]}, RENDERER_1
            )

    def test_unresolvable_roots_raise_conflict_without_side_effects(self):
        runtime = Runtime()
        runtime.install(self.catalog, RENDERER_1)
        saved_versions = runtime.versions()
        saved_bytes = {
            name: runtime.read(name) for name in saved_versions
        }
        with self.assertRaises(Conflict):
            runtime.install_from_volumes(
                self.bundle, [Need("renderer", 9, 10)]
            )
        self.assertEqual(runtime.versions(), saved_versions)
        for name, data in saved_bytes.items():
            self.assertEqual(runtime.read(name), data)
