import time
import unittest
from itertools import product

from packages import Catalog, Conflict, Need, Release, Runtime


def admission_catalog(*, worker_requires_codec1=False):
    """Catalog from the offline acceptance drill.

    host1 pins gate to version 1; gate, codec and mux each have two releases.
    worker1 normally requires codec2; the second drill flips that edge to
    codec1 without changing any resource byte or version number.
    """
    worker_dep = (Need("codec", 1, 2),) if worker_requires_codec1 else (
        Need("codec", 2, 3),
    )
    return Catalog([
        Release("host1", 1, b"host1", (Need("gate", 1, 2),)),
        Release("gate", 1, b"gate1"),
        Release("gate", 2, b"gate2"),
        Release("codec", 1, b"codec1"),
        Release("codec", 2, b"codec2"),
        Release("mux", 1, b"mux1"),
        Release("mux", 2, b"mux2"),
        Release("worker1", 1, b"worker1", worker_dep),
    ])


def admission_plugins():
    return {
        "one": (4, (Need("worker1", 1, 2), Need("mux", 1, 2))),
        "two": (4, (Need("codec", 1, 2),)),
        "three": (4, (Need("codec", 1, 2),)),
        "four": (7, (Need("mux", 2, 3),)),
        "locked": (0, (Need("gate", 2, 3),)),
    }


HOST = (Need("host1"),)


class GreedyIsNotAdmissionTest(unittest.TestCase):
    def test_default_roster_resources_and_previews(self):
        catalog = admission_catalog()
        runtime = Runtime()
        result = runtime.install_admitted(catalog, HOST, admission_plugins())

        self.assertEqual(result["enabled"], ("four", "three", "two"))
        self.assertEqual(runtime.versions(), result["versions"])
        self.assertEqual(runtime.versions()["codec"], 1)
        self.assertEqual(runtime.versions()["mux"], 2)
        self.assertEqual(runtime.read("codec"), b"codec1")
        self.assertEqual(runtime.read("mux"), b"mux2")
        self.assertNotIn("worker1", runtime.versions())

        # Alternatives name exactly the plugins that did not start.
        self.assertEqual(set(result["alternatives"]), {"one", "locked"})
        self.assertEqual(
            result["alternatives"]["one"],
            {"start": ("one",), "stop": ("four", "three", "two")},
        )
        self.assertIsNone(result["alternatives"]["locked"])

        # Previews never mount resources.
        self.assertEqual(runtime.read("mux"), b"mux2")

    def test_force_one_reads_worker_closure_and_four_preview_is_dead(self):
        catalog = admission_catalog()
        runtime = Runtime()
        result = runtime.install_admitted(
            catalog, HOST, admission_plugins(), force=("one",)
        )
        self.assertEqual(result["enabled"], ("one",))
        self.assertEqual(runtime.read("worker1"), b"worker1")
        self.assertEqual(runtime.read("codec"), b"codec2")
        self.assertEqual(runtime.read("mux"), b"mux1")
        # Every other plugin is now a loser with no viable preview.
        self.assertEqual(
            set(result["alternatives"]), {"four", "locked", "three", "two"}
        )
        self.assertTrue(
            all(value is None for value in result["alternatives"].values())
        )

    def test_force_locked_conflicts_and_preserves_published_environment(self):
        catalog = admission_catalog()
        runtime = Runtime()
        runtime.install_admitted(catalog, HOST, admission_plugins(),
                                 force=("one",))
        versions_before = runtime.versions()
        mux_before = runtime.read("mux")

        with self.assertRaises(Conflict):
            runtime.install_admitted(
                catalog, HOST, admission_plugins(), force=("one", "locked")
            )

        self.assertEqual(runtime.versions(), versions_before)
        self.assertEqual(runtime.read("mux"), mux_before)
        self.assertEqual(runtime.read("worker1"), b"worker1")

    def test_replaying_a_preview_with_real_force_matches_it(self):
        catalog = admission_catalog()
        runtime = Runtime()
        result = runtime.install_admitted(catalog, HOST, admission_plugins())
        preview = result["alternatives"]["one"]

        forced = runtime.install_admitted(
            catalog, HOST, admission_plugins(), force=("one",)
        )
        expected_enabled = tuple(sorted(
            (set(result["enabled"]) - set(preview["stop"]))
            | set(preview["start"])
        ))
        self.assertEqual(forced["enabled"], expected_enabled)
        self.assertEqual(forced["enabled"], ("one",))


class TransitiveDependencyChangeTest(unittest.TestCase):
    def test_main_roster_and_mux_resources_change(self):
        catalog = admission_catalog(worker_requires_codec1=True)
        runtime = Runtime()
        result = runtime.install_admitted(catalog, HOST, admission_plugins())

        self.assertEqual(result["enabled"], ("one", "three", "two"))
        self.assertEqual(runtime.versions()["mux"], 1)
        self.assertEqual(runtime.read("mux"), b"mux1")
        self.assertIn("worker1", runtime.versions())
        self.assertEqual(runtime.read("codec"), b"codec1")

        four = result["alternatives"]["four"]
        self.assertEqual(four, {"start": ("four",), "stop": ("one",)})
        self.assertIsNone(result["alternatives"]["locked"])
        # The preview must not remount the active mux.
        self.assertEqual(runtime.read("mux"), b"mux1")

    def test_force_four_keeps_two_and_three_and_does_not_replay_mux1(self):
        catalog = admission_catalog(worker_requires_codec1=True)
        runtime = Runtime()
        result = runtime.install_admitted(
            catalog, HOST, admission_plugins(), force=("four",)
        )
        self.assertEqual(result["enabled"], ("four", "three", "two"))
        self.assertEqual(runtime.versions()["mux"], 2)
        self.assertEqual(runtime.read("mux"), b"mux2")
        # one requires mux1 and cannot coexist with four.
        self.assertIsNone(result["alternatives"]["one"])

    def test_catalog_preferred_version_when_both_satisfy_constraints(self):
        catalog = Catalog([
            Release("lib", 1, b"lib1"),
            Release("lib", 2, b"lib2"),
            Release("app", 1, b"app", (Need("lib", 1, 3),)),
        ])
        runtime = Runtime()
        result = runtime.install_admitted(
            catalog,
            (Need("app"),),
            {"p": (1, (Need("lib", 1, 3),))},
        )
        self.assertEqual(result["versions"]["lib"], 2)
        self.assertEqual(runtime.read("lib"), b"lib2")
        # The installed bytes come from a fresh Catalog.resolve call.
        resolved = catalog.resolve((Need("app"), Need("lib", 1, 3)))
        self.assertEqual(
            runtime.versions(),
            {name: release.version for name, release in resolved.items()},
        )

    def test_high_priority_beats_any_number_of_low_priority_plugins(self):
        catalog = Catalog([Release("x", 1, b"x1"), Release("x", 2, b"x2")])
        plugins = {"hi": (0, (Need("x", 2, 3),))}
        for index in range(6):
            plugins[f"lo{index}"] = (5, (Need("x", 1, 2),))

        result = Runtime().install_admitted(catalog, (), plugins)
        self.assertEqual(result["enabled"], ("hi",))

        reversed_input = dict(reversed(list(plugins.items())))
        result_reversed = Runtime().install_admitted(catalog, (), reversed_input)
        self.assertEqual(result_reversed["enabled"], ("hi",))

    def test_tie_scores_use_lexicographic_tuple_independent_of_insertion(self):
        catalog = Catalog([Release("x", 1, b"x1"), Release("x", 2, b"x2")])
        plugins = {
            "zeta": (2, (Need("x", 1, 2),)),
            "alpha": (2, (Need("x", 1, 2),)),
            "mid": (2, (Need("x", 1, 2),)),
        }
        expected = ("alpha", "mid", "zeta")
        self.assertEqual(
            Runtime().install_admitted(catalog, (), plugins)["enabled"], expected
        )
        self.assertEqual(
            Runtime().install_admitted(
                catalog, (), dict(reversed(list(plugins.items())))
            )["enabled"],
            expected,
        )

    def test_forcing_low_priority_also_starts_a_compatible_fellow_loser(self):
        catalog = Catalog([Release("g", 1, b"g1"), Release("g", 2, b"g2")])
        plugins = {
            "high": (0, (Need("g", 2, 3),)),
            "low1": (8, (Need("g", 1, 2),)),
            "low2": (8, (Need("g", 1, 2),)),
        }
        default = Runtime().install_admitted(catalog, (), plugins)
        self.assertEqual(default["enabled"], ("high",))
        self.assertEqual(
            default["alternatives"]["low1"],
            {"start": ("low1", "low2"), "stop": ("high",)},
        )
        forced = Runtime().install_admitted(
            catalog, (), plugins, force=("low1",)
        )
        self.assertEqual(forced["enabled"], ("low1", "low2"))


class SparseConflictGroupTest(unittest.TestCase):
    def _build(self, groups=24):
        releases = []
        plugins = {}
        for index in range(groups):
            package = f"pkg{index:02d}"
            releases.append(Release(package, 1, b"a"))
            releases.append(Release(package, 2, b"b"))
            plugins[f"{package}-v2"] = (3, (Need(package, 2, 3),))
            plugins[f"{package}-va"] = (3, (Need(package, 1, 2),))
            plugins[f"{package}-vb"] = (3, (Need(package, 1, 2),))
        return Catalog(releases), plugins

    def test_all_compatible_plugins_start_with_independent_previews(self):
        catalog, plugins = self._build()
        started = time.perf_counter()
        result = Runtime().install_admitted(catalog, (), plugins)
        elapsed = time.perf_counter() - started

        self.assertEqual(len(result["enabled"]), 48)
        self.assertEqual(len(result["alternatives"]), 24)
        for index in range(24):
            package = f"pkg{index:02d}"
            self.assertNotIn(f"{package}-v2", result["enabled"])
            self.assertIn(f"{package}-va", result["enabled"])
            self.assertIn(f"{package}-vb", result["enabled"])
            self.assertEqual(
                result["alternatives"][f"{package}-v2"],
                {
                    "start": (f"{package}-v2",),
                    "stop": (f"{package}-va", f"{package}-vb"),
                },
            )
        # Offline single-process budget for this 72-plugin drill.
        self.assertLess(elapsed, 8.0)

    def test_forcing_one_plugin_only_replaces_its_two_package_mates(self):
        catalog, plugins = self._build()
        runtime = Runtime()
        target = "pkg07-v2"
        result = runtime.install_admitted(catalog, (), plugins, force=(target,))

        self.assertIn(target, result["enabled"])
        self.assertNotIn("pkg07-va", result["enabled"])
        self.assertNotIn("pkg07-vb", result["enabled"])
        self.assertEqual(len(result["enabled"]), 47)
        for index in range(24):
            package = f"pkg{index:02d}"
            active = {name for name in result["enabled"]
                      if name.startswith(package)}
            if index == 7:
                self.assertEqual(active, {target})
            else:
                self.assertEqual(active, {f"{package}-va", f"{package}-vb"})

    def test_shuffled_insertion_order_is_irrelevant(self):
        catalog, plugins = self._build()
        first = Runtime().install_admitted(catalog, (), plugins)
        shuffled = Runtime().install_admitted(
            catalog, (), dict(list(plugins.items())[::-1])
        )
        self.assertEqual(shuffled["enabled"], first["enabled"])
        self.assertEqual(shuffled["versions"], first["versions"])
        self.assertEqual(shuffled["alternatives"], first["alternatives"])


class AdmissionContractTest(unittest.TestCase):
    def setUp(self):
        self.catalog = Catalog([Release("a", 1, b"a"), Release("a", 2, b"b")])
        self.runtime = Runtime()

    def test_empty_host_and_empty_plugins_publish_empty_environment(self):
        result = self.runtime.install_admitted(self.catalog, (), {})
        self.assertEqual(
            result, {"enabled": (), "versions": {}, "alternatives": {}}
        )
        self.assertEqual(self.runtime.versions(), {})

    def test_returned_dict_mutation_does_not_change_published_state(self):
        plugins = {"p": (1, (Need("a", 1, 2),))}
        first = self.runtime.install_admitted(self.catalog, (), plugins)
        first["enabled"] = ("tampered",)
        first["versions"]["a"] = 99
        first["alternatives"]["x"] = None

        second = self.runtime.install_admitted(self.catalog, (), plugins)
        self.assertEqual(second["enabled"], ("p",))
        self.assertEqual(second["versions"], {"a": 1})
        self.assertEqual(second["alternatives"], {})
        self.assertEqual(self.runtime.versions(), {"a": 1})

    def test_conflict_leaves_previous_environment_untouched(self):
        self.runtime.install(self.catalog, [Need("a", 2, 3)])
        snapshot = self.runtime.versions()
        plugins = {"broken": (0, (Need("a", 3, 4),))}
        with self.assertRaises(Conflict):
            self.runtime.install_admitted(self.catalog, (), plugins,
                                          force=("broken",))
        self.assertEqual(self.runtime.versions(), snapshot)
        self.assertEqual(self.runtime.read("a"), b"b")

    def test_previews_are_independent_of_one_another(self):
        catalog = Catalog([
            Release("s", 1, b"s1"), Release("s", 2, b"s2"),
            Release("t", 1, b"t1"), Release("t", 2, b"t2"),
        ])
        plugins = {
            "sv2": (1, (Need("s", 2, 3),)),
            "sv1": (1, (Need("s", 1, 2),)),
            "tv2": (1, (Need("t", 2, 3),)),
            "tv1": (1, (Need("t", 1, 2),)),
        }
        result = Runtime().install_admitted(catalog, (), plugins)
        self.assertEqual(result["enabled"], ("sv1", "tv1"))
        # Each preview only touches its own package's plugins; forcing one
        # never drags the other loser along.
        self.assertEqual(
            result["alternatives"]["sv2"],
            {"start": ("sv2",), "stop": ("sv1",)},
        )
        self.assertEqual(
            result["alternatives"]["tv2"],
            {"start": ("tv2",), "stop": ("tv1",)},
        )
        # And actually forcing one leaves the other package's winner in place.
        forced = Runtime().install_admitted(
            catalog, (), plugins, force=("sv2",)
        )
        self.assertEqual(forced["enabled"], ("sv2", "tv1"))

    def test_installed_closure_matches_catalog_resolve_bytes(self):
        catalog = admission_catalog()
        runtime = Runtime()
        result = runtime.install_admitted(catalog, HOST, admission_plugins())
        roots = list(HOST)
        for plugin_id in result["enabled"]:
            roots.extend(admission_plugins()[plugin_id][1])
        expected = catalog.resolve(tuple(roots))
        self.assertEqual(runtime.versions(),
                         {name: release.version for name, release in expected.items()})
        for name, release in expected.items():
            self.assertEqual(runtime.read(name), release.resource)


class AdmissionValidationTest(unittest.TestCase):
    def setUp(self):
        self.catalog = Catalog([Release("a", 1, b"a")])
        self.runtime = Runtime()
        self.good_plugin = {"p": (1, (Need("a"),))}

    def _assert_value_error(self, required, plugins, force=()):
        with self.assertRaises(ValueError):
            self.runtime.install_admitted(
                self.catalog, required, plugins, force=force
            )

    def test_structural_errors_raise_value_error(self):
        self._assert_value_error("abc", self.good_plugin)
        self._assert_value_error(b"abc", self.good_plugin)
        self._assert_value_error((Need("a"),), {"p": (1, "x")})
        self._assert_value_error((Need("a"),), {"p": (1, b"x")})
        self._assert_value_error((Need("a"),), [("p", (1, (Need("a"),)))])
        self._assert_value_error((Need("a"),), {"p": (1,)})
        self._assert_value_error((Need("a"),), {"p": (1, ())})
        self._assert_value_error((Need("a"),), {"p": (1, (Need("a"),), 2)})
        self._assert_value_error((Need("a"),), {"p": (True, (Need("a"),))})
        self._assert_value_error((Need("a"),), {"p": (-1, (Need("a"),))})
        self._assert_value_error((Need("a"),), {"p": (10, (Need("a"),))})
        self._assert_value_error((Need("a"),), {"": (1, (Need("a"),))})
        self._assert_value_error((Need("a"),), {1: (1, (Need("a"),))})
        self._assert_value_error((Need("a"),),
                                 {"p": (1, (Need("a"), "not-a-need"))})
        self._assert_value_error((Need("a"),), self.good_plugin, force="p")
        self._assert_value_error((Need("a"),), self.good_plugin, force=b"p")
        self._assert_value_error((Need("a"),), self.good_plugin, force=("q",))
        self._assert_value_error((Need("a"),), self.good_plugin,
                                 force=("p", "p"))
        self._assert_value_error("not-a-catalog", self.good_plugin)

    def test_limit_errors_raise_value_error(self):
        too_many_plugins = {
            f"p{index}": (1, (Need("a"),)) for index in range(81)
        }
        self._assert_value_error((), too_many_plugins)

        nine_needs = tuple(Need("a") for _ in range(9))
        self._assert_value_error((), {"p": (1, nine_needs)})

        seventeen_host_needs = tuple(Need("a") for _ in range(17))
        self._assert_value_error(seventeen_host_needs, self.good_plugin)

        big_catalog = Catalog(
            [Release(f"q{index}", 1, b"") for index in range(161)]
        )
        with self.assertRaises(ValueError):
            self.runtime.install_admitted(
                big_catalog, (), {"p": (1, (Need("q0"),))}
            )

        five_releases = Catalog(
            [Release("a", version, b"") for version in range(1, 6)]
        )
        with self.assertRaises(ValueError):
            self.runtime.install_admitted(
                five_releases, (), {"p": (1, (Need("a"),))}
            )

    def test_boundary_sizes_are_accepted(self):
        plugins = {f"p{index}": (index % 10, (Need("a"),))
                   for index in range(80)}
        result = self.runtime.install_admitted(self.catalog, (), plugins)
        self.assertEqual(len(result["enabled"]), 80)

        eight_needs = tuple(Need("a") for _ in range(8))
        result = self.runtime.install_admitted(
            self.catalog, (), {"p": (9, eight_needs)}
        )
        self.assertEqual(result["enabled"], ("p",))

        sixteen_host_needs = tuple(Need("a") for _ in range(16))
        result = self.runtime.install_admitted(
            self.catalog, sixteen_host_needs, self.good_plugin
        )
        self.assertEqual(result["enabled"], ("p",))

    def test_force_keyword_is_keyword_only_and_defaults_to_empty(self):
        result = self.runtime.install_admitted(
            self.catalog, (), self.good_plugin
        )
        self.assertEqual(result["enabled"], ("p",))
        with self.assertRaises(TypeError):
            self.runtime.install_admitted(
                self.catalog, (), self.good_plugin, ("p",)
            )


if __name__ == "__main__":
    unittest.main()
