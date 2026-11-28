import unittest
from unittest import TestCase

from packages import (
    Catalog,
    CompileCycle,
    CompileError,
    CompiledBundle,
    CompiledMismatch,
    Conflict,
    Need,
    Release,
    Runtime,
)


def mode_catalog(mode, extra=b"extra"):
    """A small graph whose *actual* read direction depends on ``mode``.

    Declared dependencies are fixed; ``a`` and ``b`` only read each other for
    certain mode bytes, so declaration cycles never imply value cycles.
    """
    return Catalog([
        Release("a", 1, b"a-raw", (Need("mode"), Need("b"))),
        Release("b", 1, b"b-raw", (Need("mode"), Need("a"))),
        Release("c", 1, b"c-raw", (Need("a"), Need("extra"))),
        Release("mode", 1, mode),
        Release("extra", 1, extra),
    ])


class Recorder:
    def __init__(self):
        self.calls = []

    def wrap(self, name, body):
        def build(raw):
            self.calls.append(name)
            return (yield from body(raw))
        return build

    def recipe(self, name, recipe_id, body):
        return name, (recipe_id, self.wrap(name, body))


def a_body(raw):
    mode = yield "mode"
    if mode in (b"L", b"X"):
        return (yield "b")
    return b"tile"


def b_body(raw):
    mode = yield "mode"
    if mode in (b"R", b"X"):
        return (yield "a") + b"/b"
    return b"tile"


def c_body(raw):
    a = yield "a"
    return b"C:" + a


def mode_recipes(recorder, ids=(("a", "a1"), ("b", "b1"), ("c", "c1"))):
    by_name = {"a": a_body, "b": b_body, "c": c_body}
    return dict(recorder.recipe(name, recipe_id, by_name[name])
                for name, recipe_id in ids)


RECIPE_IDS = {"a": "a1", "b": "b1", "c": "c1"}


class ReadDirectionTest(TestCase):
    def test_incremental_rebuild_follows_actual_reads_and_reuses(self):
        recorder = Recorder()
        recipes = mode_recipes(recorder)

        bundle_l = mode_catalog(b"L").compile_resources([Need("c")], recipes)
        self.assertEqual(recorder.calls, ["a", "b", "c"])
        self.assertEqual(bundle_l.read("a"), b"tile")
        self.assertEqual(bundle_l.read("b"), b"tile")
        self.assertEqual(bundle_l.read("c"), b"C:tile")

        # Only the raw mode byte changes.  The old c artifact still matches
        # because c actually read only a, and a now yields b"tile" directly.
        recorder.calls.clear()
        bundle_r = mode_catalog(b"R").compile_resources(
            [Need("c")], recipes, previous=bundle_l
        )
        self.assertEqual(recorder.calls, ["a", "b"])  # c is never started
        self.assertEqual(bundle_r.read("a"), b"tile")
        self.assertEqual(bundle_r.read("b"), b"tile/b")
        self.assertEqual(bundle_r.read("c"), b"C:tile")

        # Rebuilding the identical R environment reuses everything.
        recorder.calls.clear()
        bundle_r2 = mode_catalog(b"R").compile_resources(
            [Need("c")], recipes, previous=bundle_r
        )
        self.assertEqual(recorder.calls, [])
        self.assertEqual(bundle_r2.read("b"), b"tile/b")

    def test_real_cycle_reports_path_and_leaves_previous_untouched(self):
        recorder = Recorder()
        recipes = mode_recipes(recorder)
        bundle_r = mode_catalog(b"R").compile_resources([Need("c")], recipes)

        recorder.calls.clear()
        with self.assertRaises(CompileCycle) as caught:
            mode_catalog(b"X").compile_resources(
                [Need("c")], recipes, previous=bundle_r
            )
        path = caught.exception.path
        self.assertGreaterEqual(len(path), 3)
        self.assertEqual(path[0], path[-1])
        self.assertEqual(set(path), {"a", "b"})
        self.assertFalse(isinstance(caught.exception, CompileError))

        # The failed build neither produced nor polluted the previous bundle.
        self.assertEqual(bundle_r.read("a"), b"tile")
        self.assertEqual(bundle_r.read("b"), b"tile/b")
        self.assertEqual(bundle_r.read("c"), b"C:tile")

        # Retrying the untouched R environment still invokes no compiler.
        recorder.calls.clear()
        rebuilt = mode_catalog(b"R").compile_resources(
            [Need("c")], recipes, previous=bundle_r
        )
        self.assertEqual(recorder.calls, [])
        self.assertEqual(rebuilt.read("b"), b"tile/b")


class ReadLimitTest(TestCase):
    def _catalog(self):
        return Catalog([
            Release("p", 1, b"raw", (Need("q"),)),
            Release("q", 1, b"Q"),
        ])

    @staticmethod
    def _build_reads(count, extra_state=None):
        def build(raw):
            last = None
            for _ in range(count):
                last = yield "q"
            if extra_state is not None:
                extra_state.append(len(last))
            return b"seen:" + last
        return build

    def test_thirty_two_reads_succeed_and_the_thirty_third_is_rejected(self):
        catalog = self._catalog()
        bundle = catalog.compile_resources(
            [Need("p")], {"p": ("r1", self._build_reads(32))}
        )
        self.assertEqual(bundle.read("p"), b"seen:Q")
        self.assertEqual(bundle.entry("p").reads, (("q", b"Q"),) * 32)

        # A different recipe id forces a fresh run; the 33rd request is refused
        # without evaluating that request or returning a half-finished result.
        calls = []
        try:
            catalog.compile_resources(
                [Need("p")], {"p": ("r2", self._build_reads(33, calls))},
                previous=bundle,
            )
        except CompileError:
            pass
        else:
            self.fail("a 33rd read must be rejected")

        # The failed build left the old artifact readable and reusable.
        self.assertEqual(bundle.read("p"), b"seen:Q")
        reuse_calls = []
        reused = catalog.compile_resources(
            [Need("p")],
            {"p": ("r1", lambda raw: self._fail(reuse_calls))},
            previous=bundle,
        )
        self.assertEqual(reuse_calls, [])
        self.assertEqual(reused.read("p"), b"seen:Q")

        # A different recipe id over the old 32-read artifact also reuses it
        # only when the id matches; r2 starts a compiler and over-reads.
        with self.assertRaises(CompileError):
            catalog.compile_resources(
                [Need("p")], {"p": ("r2", self._build_reads(33))},
                previous=bundle,
            )

    @staticmethod
    def _fail(calls):
        calls.append(1)
        raise AssertionError("reused artifact must not start its compiler")


class RuntimeInstallTest(TestCase):
    def _bundle_l(self):
        recorder = Recorder()
        return mode_catalog(b"L").compile_resources(
            [Need("c")], mode_recipes(recorder)
        )

    def test_unread_material_change_is_accepted_but_stale_derived_is_not(self):
        bundle_l = self._bundle_l()
        runtime = Runtime()

        self.assertEqual(
            runtime.install_compiled(
                mode_catalog(b"L"), [Need("c")], RECIPE_IDS, bundle_l
            ),
            {"a": 1, "b": 1, "c": 1, "extra": 1, "mode": 1},
        )
        self.assertEqual(runtime.read("c"), b"C:tile")
        self.assertEqual(runtime.read("extra"), b"extra")

        changed_extra = mode_catalog(b"L", b"extra-2")
        self.assertEqual(
            runtime.install_compiled(
                changed_extra, [Need("c")], RECIPE_IDS, bundle_l
            ),
            {"a": 1, "b": 1, "c": 1, "extra": 1, "mode": 1},
        )
        self.assertEqual(runtime.read("extra"), b"extra-2")
        self.assertEqual(runtime.read("c"), b"C:tile")  # derived bytes unchanged

        # Now mode flips to R while the L bundle is still supplied.  The live
        # a artifact would have read b, so the bundle is stale and must fail.
        before_versions = runtime.versions()
        mode_r_extra2 = mode_catalog(b"R", b"extra-2")
        with self.assertRaises(CompiledMismatch):
            runtime.install_compiled(
                mode_r_extra2, [Need("c")], RECIPE_IDS, bundle_l
            )
        self.assertEqual(runtime.versions(), before_versions)
        self.assertEqual(runtime.read("c"), b"C:tile")
        self.assertEqual(runtime.read("b"), b"tile")
        self.assertEqual(runtime.read("mode"), b"L")
        self.assertEqual(runtime.read("extra"), b"extra-2")

        # Supplying the matching R bundle starts the very same live catalog.
        bundle_r = mode_r_extra2.compile_resources([Need("c")], {
            "a": ("a1", a_body), "b": ("b1", b_body), "c": ("c1", c_body)
        })
        runtime.install_compiled(
            mode_r_extra2, [Need("c")], RECIPE_IDS, bundle_r
        )
        self.assertEqual(runtime.read("b"), b"tile/b")
        self.assertEqual(runtime.read("c"), b"C:tile")
        self.assertEqual(runtime.read("extra"), b"extra-2")

    def test_missing_artifact_for_preferred_version_is_rejected(self):
        old = Catalog([
            Release("p", 1, b"p1", (Need("q"),)),
            Release("q", 1, b"q1"),
        ])
        bundle = old.compile_resources(
            [Need("p", 1, 2)],
            {"p": ("old", lambda raw: self._passthrough())},
        )

        new = Catalog([
            Release("p", 1, b"p1", (Need("q"),)),
            Release("p", 2, b"p2", (Need("q"),)),
            Release("q", 1, b"q1"),
        ])
        runtime = Runtime()
        runtime.install(new, [Need("p")])  # ordinary install prefers p2 raw
        self.assertEqual(runtime.versions(), {"p": 2, "q": 1})
        self.assertEqual(runtime.read("p"), b"p2")

        with self.assertRaises(CompiledMismatch):
            runtime.install_compiled(new, [Need("p")], {"p": "old"}, bundle)
        # Refusal keeps the preferred raw install intact; no downgrade.
        self.assertEqual(runtime.versions(), {"p": 2, "q": 1})
        self.assertEqual(runtime.read("p"), b"p2")

        # A plain install still reads raw bytes for the preferred version.
        runtime.install(new, [Need("p")])
        self.assertEqual(runtime.read("p"), b"p2")

    @staticmethod
    def _passthrough():
        value = yield "q"
        return value

    def test_ordinary_install_does_not_adopt_compiled_bytes(self):
        recorder = Recorder()
        catalog = mode_catalog(b"L")
        bundle = catalog.compile_resources([Need("c")], mode_recipes(recorder))
        runtime = Runtime()
        runtime.install(catalog, [Need("c")])
        self.assertEqual(runtime.read("a"), b"a-raw")
        self.assertEqual(runtime.read("c"), b"c-raw")
        runtime.install_compiled(catalog, [Need("c")], RECIPE_IDS, bundle)
        self.assertEqual(runtime.read("c"), b"C:tile")

    def test_unselected_bundle_entries_are_inert(self):
        catalog = Catalog([
            Release("a", 1, b"a", (Need("b"),)),
            Release("b", 1, b"b"),
        ])

        def read_b(raw):
            yield "b"
            return b"derived"

        def empty(raw):
            if False:
                yield None
            return b""

        # Register a recipe for both a and b, then select only b's root.
        bundle = catalog.compile_resources(
            [Need("a")], {"a": ("a1", read_b), "b": ("b1", empty)}
        )
        runtime = Runtime()
        runtime.install_compiled(catalog, [Need("b")], {"b": "b1"}, bundle)
        self.assertEqual(runtime.versions(), {"b": 1})
        self.assertEqual(runtime.read("b"), b"")  # b's own artifact, not a's
        with self.assertRaises(KeyError):
            runtime.read("a")  # a is outside the selected closure


class ValidationTest(TestCase):
    def _catalog(self):
        return Catalog([Release("a", 1, b"a", (Need("b"),)),
                        Release("b", 1, b"b")])

    def test_bad_recipe_registration_raises_value_error_without_calls(self):
        catalog = self._catalog()
        calls = []

        def build(raw):
            calls.append(1)
            yield "b"
            return b"x"

        for recipes in (
            {"a": ("", build)},
            {"a": ("id", "not-callable")},
            {"a": "not-a-tuple"},
            {"a": ("id", build, "extra")},
            {1: ("id", build)},
            {"bad name": ("id", build)},
        ):
            with self.assertRaises(ValueError):
                catalog.compile_resources([Need("a")], recipes)
        self.assertEqual(calls, [])

    def test_registration_limit_counts_unselected_entries(self):
        catalog = Catalog([Release("a", 1, b"a")])

        def empty(raw):
            if False:
                yield None

        recipes = {f"p{i}": ("id", empty) for i in range(64)}
        # Exactly 64 registrations are allowed, even though none is selected.
        catalog.compile_resources([Need("a")], recipes)
        recipes["p64"] = ("id", empty)
        with self.assertRaises(ValueError):
            catalog.compile_resources([Need("a")], recipes)

    def test_install_recipe_id_limit_counts_unselected_entries(self):
        catalog = self._catalog()
        runtime = Runtime()
        runtime.install(catalog, [Need("a")])
        before = runtime.versions()
        bundle = catalog.compile_resources(
            [Need("a")], {"a": ("id", lambda raw: self._build_b())}
        )
        ids = {f"p{i}": "id" for i in range(64)}
        # Exactly 64 registrations pass validation; the extra one is refused
        # before resolving or touching the active environment.
        ids["p64"] = "id"
        with self.assertRaises(ValueError):
            runtime.install_compiled(catalog, [Need("a")], ids, bundle)
        self.assertEqual(runtime.versions(), before)
        self.assertEqual(runtime.read("a"), b"a")

    def test_install_bad_recipe_ids_raises_without_side_effects(self):
        catalog = self._catalog()
        runtime = Runtime()
        runtime.install(catalog, [Need("a")])
        before = runtime.versions()
        bundle = catalog.compile_resources(
            [Need("a")], {"a": ("id", lambda raw: self._build_b())}
        )
        for ids in ({"a": ""}, {"a": 3}, {1: "id"}, "nope"):
            with self.assertRaises(ValueError):
                runtime.install_compiled(catalog, [Need("a")], ids, bundle)
        self.assertEqual(runtime.versions(), before)
        self.assertEqual(runtime.read("a"), b"a")

    @staticmethod
    def _build_b():
        yield "b"
        return b"derived"

    def test_compiler_failures_are_compile_errors(self):
        catalog = self._catalog()

        def raiser(raw):
            raise ValueError("boom")
            yield "b"

        def non_bytes(raw):
            yield "b"
            return "text"

        def non_direct(raw):
            yield "nope"
            return b"x"

        def not_generator(raw):
            return b"x"

        for build in (raiser, non_bytes, non_direct, not_generator):
            with self.assertRaises(CompileError):
                catalog.compile_resources([Need("a")], {"a": ("id", build)})

    def test_previous_must_be_a_bundle(self):
        catalog = self._catalog()
        with self.assertRaises(ValueError):
            catalog.compile_resources(
                [Need("a")], {"a": ("id", lambda raw: self._build_b())},
                previous={},
            )
class UnresolvedAndAtomicityTest(TestCase):
    def test_conflict_preserves_active_environment(self):
        catalog = Catalog([Release("a", 1, b"a", (Need("b", 2, 3),)),
                           Release("b", 1, b"b")])
        runtime = Runtime()
        runtime.install(catalog, [Need("b", 1, 2)])
        before = runtime.versions()
        with self.assertRaises(Conflict):
            runtime.install_compiled(
                catalog, [Need("a", 1, 2)], {}, CompiledBundle({})
            )
        self.assertEqual(runtime.versions(), before)
        self.assertEqual(runtime.read("b"), b"b")

    def test_bundle_is_detached_from_catalog_and_read_only(self):
        catalog = Catalog([Release("a", 1, b"a", (Need("b"),)),
                           Release("b", 1, b"b")])
        bundle = catalog.compile_resources(
            [Need("a")], {"a": ("id", lambda raw: self._build_b())}
        )
        self.assertIsInstance(bundle, CompiledBundle)
        with self.assertRaises(KeyError):
            bundle.read("b")
        # A different catalog object with matching materials accepts it.
        other = Catalog([Release("a", 1, b"a", (Need("b"),)),
                         Release("b", 1, b"b")])
        runtime = Runtime()
        runtime.install_compiled(other, [Need("a")], {"a": "id"}, bundle)
        self.assertEqual(runtime.read("a"), b"derived")

    @staticmethod
    def _build_b():
        yield "b"
        return b"derived"


if __name__ == "__main__":
    unittest.main()
