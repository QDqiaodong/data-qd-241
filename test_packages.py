from unittest import TestCase

from demo import run
from packages import Catalog, Conflict, Need, Release, Runtime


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
