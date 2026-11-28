"""Resolve a local catalog, then switch a runtime's resource environment."""
import hashlib
import os
import struct
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations, product
from types import MappingProxyType


class Conflict(ValueError):
    """No single version per package satisfies the dependency closure."""


class MigrationLoadError(RuntimeError):
    """A migration resource could not be loaded or did not match the catalog."""


class StaleMigration(RuntimeError):
    """The active closure changed after the migration plan was prepared."""


class CompileError(RuntimeError):
    """A resource recipe failed to produce a complete derived byte string."""


class CompileCycle(RuntimeError):
    """Recipes actually read each other, forming a value-obligation cycle.

    Deliberately not a ``CompileError`` subtype: a cycle is a structural
    property of the recipes' real reads, distinct from a recipe that merely
    threw, returned non-bytes, or over-read.
    """

    def __init__(self, message, path):
        super().__init__(message)
        self.path = tuple(path)


class CompiledMismatch(RuntimeError):
    """A compiled artifact is missing or does not match the live materials."""


class FanoutBlocked(RuntimeError):
    """Retention capacity cannot cover every consumer's lag."""


class FanoutSpillError(RuntimeError):
    """A required spill write failed and no replay path is available."""


_MIB = 1024 * 1024
_MAX_TOP_LEVEL = 4
_MAX_CATALOG_NAMES = 8
_MAX_RELEASES_PER_NAME = 3
_MAX_RESOURCE_BYTES = _MIB
_ADMIT_MAX_PLUGINS = 80
_ADMIT_MAX_PLUGIN_NEEDS = 8
_ADMIT_MAX_HOST_NEEDS = 16
_ADMIT_MAX_CATALOG_NAMES = 160
_ADMIT_MAX_RELEASES_PER_NAME = 4
_ADMIT_PRIORITY_LOW = 0
_ADMIT_PRIORITY_HIGH = 9
# Version-assignment enumeration is only the cheaper strategy below this size.
_ADMIT_ASSIGNMENT_LIMIT = 20000
_MAX_COMPILED_PACKAGES = 64
_MAX_COMPILE_READS = 32
_MAX_DELIVERY_BYTES = 8 * _MIB
_DELIVERY_MAGIC = b"QDP1"
_CACHE_MAGIC = b"QCE1"
_CACHE_ENTRY_SUFFIX = ".entry"


def _name(value):
    if type(value) is not str or not value or not value.isascii() or not all(
            c.isalnum() or c in "-_" for c in value):
        raise ValueError("invalid package name")


def _positive_int(value):
    return type(value) is int and value > 0


def _bounded_int(value, low, high, label):
    # ``type(...) is int`` deliberately rejects bool, even though bool is an int
    # subclass.
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{label} must be an integer from {low} to {high}")
    return value


def _validate_fanout_consumers(consumers):
    if isinstance(consumers, (str, bytes)):
        raise ValueError("consumers must be a collection of non-empty strings")
    try:
        consumer_ids = tuple(consumers)
    except TypeError as exc:
        raise ValueError("consumers must be a collection of non-empty strings") from exc

    if not 1 <= len(consumer_ids) <= 8:
        raise ValueError("a fanout session supports one to eight consumers")
    seen = set()
    for consumer_id in consumer_ids:
        if type(consumer_id) is not str or not consumer_id:
            raise ValueError("consumer identifiers must be non-empty strings")
        if consumer_id in seen:
            raise ValueError("consumer identifiers must be distinct")
        seen.add(consumer_id)
    return consumer_ids


def _validate_fanout_arguments(
    consumers,
    block_count,
    pull,
    hot_blocks,
    replay,
    spill,
    spill_blocks,
):
    consumer_ids = _validate_fanout_consumers(consumers)
    _bounded_int(block_count, 0, 4096, "block_count")
    _bounded_int(hot_blocks, 1, 64, "hot_blocks")
    _bounded_int(spill_blocks, 0, 4096, "spill_blocks")
    if not callable(pull):
        raise ValueError("pull must be callable")
    if replay is not None and not callable(replay):
        raise ValueError("replay must be callable or None")
    if spill is None:
        if spill_blocks != 0:
            raise ValueError("spill_blocks must be zero when no spill backend is supplied")
    else:
        for method_name in ("put", "get", "drop"):
            if not callable(getattr(spill, method_name, None)):
                raise ValueError(f"spill must provide a callable {method_name} method")
    return consumer_ids


@dataclass(frozen=True)
class Need:
    name: str
    low: int = 1
    high: int = None  # exclusive

    def __post_init__(self):
        _name(self.name)
        if (type(self.low) is not int or self.low < 1
                or self.high is not None and (type(self.high) is not int or self.high <= self.low)):
            raise ValueError("invalid version interval")

    def allows(self, version):
        return version >= self.low and (self.high is None or version < self.high)


@dataclass(frozen=True)
class Release:
    name: str
    version: int
    resource: bytes
    dependencies: tuple = ()

    def __post_init__(self):
        _name(self.name)
        if (type(self.version) is not int or self.version < 1 or type(self.resource) is not bytes
                or type(self.dependencies) is not tuple
                or not all(isinstance(dep, Need) for dep in self.dependencies)):
            raise ValueError("invalid release")


class Catalog:
    def __init__(self, releases):
        index = {}
        for release in releases:
            pool = index.setdefault(release.name, {})
            if release.version in pool:
                raise ValueError(f"duplicate release: {release.name} {release.version}")
            pool[release.version] = release
        self._index = {k: tuple(v[i] for i in sorted(v, reverse=True)) for k, v in index.items()}

    def resolve(self, roots):
        def search(needs, selected):
            choices = {}
            for req in needs:
                choices.setdefault(req.name, []).append(req)
                if req.name in selected and not req.allows(selected[req.name].version):
                    return None
            pending = sorted(choices.keys() - selected.keys())
            if not pending:
                return selected
            name = pending[0]
            for candidate in self._index.get(name, ()):
                if all(req.allows(candidate.version) for req in choices[name]):
                    result = search(needs + candidate.dependencies, {**selected, name: candidate})
                    if result is not None:
                        return result
            return None

        result = search(tuple(roots), {})
        if result is None:
            raise Conflict("no compatible dependency closure")
        return MappingProxyType(result)

    def compile_resources(self, roots, recipes, *, previous=None):
        """Compile the recipes of one resolved closure into a detached bundle.

        Every selected release with a registered recipe is compiled at most
        once.  ``previous`` is a bundle from an earlier build; entries whose
        actual reads still match the live materials are reused verbatim
        without invoking their compiler.
        """
        validated = _validate_recipes(recipes)
        previous_entries = _validated_previous_bundle(previous)
        closure = self.resolve(roots)
        candidates = {name: (entry,) for name, entry in previous_entries.items()}
        compiled = _compile_closure(closure, validated, candidates)
        return CompiledBundle(compiled)

    def compile_cached(self, roots, recipes, *, cache_dir, delivery_file):
        """Compile one closure against a shared on-disk cache, then deliver.

        Resolution, recipe execution, read limits, and the exception contract
        are exactly those of ``compile_resources``; only the reuse source
        changes.  ``cache_dir`` is a local directory shared by build stations
        (it may be empty or not exist yet): every entry left there by a
        previously *delivered* job is a reuse candidate, and several entries
        for the same name and version may coexist.  This job's freshly
        computed entries become visible to other jobs only after its delivery
        file has been committed, so a failed or killed job neither leaves a
        delivery file nor publishes half-computed entries, and a job parked
        inside a recipe callback never blocks another station.

        ``delivery_file`` is created atomically and is never overwritten; an
        existing target raises ``FileExistsError``.  The file is
        self-contained: it records only this job's selected recipe artifacts
        (raw bytes, derived bytes, and every recorded read, at most 8 MiB in
        total) and refers to no path, so it stays usable after being copied
        and renamed on its own.  Media failures surface as ``OSError``.
        """
        validated = _validate_recipes(recipes)
        cache_dir = _local_path(cache_dir, "cache_dir")
        delivery_file = _local_path(delivery_file, "delivery_file")
        closure = self.resolve(roots)
        candidates = _load_cache_entries(cache_dir)
        compiled = _compile_closure(closure, validated, candidates)
        total = 0
        for entry in compiled.values():
            total += len(entry.resource) + len(entry.data)
            for _dependency, value in entry.reads:
                total += len(value)
        if total > _MAX_DELIVERY_BYTES:
            raise ValueError("delivery package exceeds 8 MiB of recorded bytes")
        payload = _encode_entries(_DELIVERY_MAGIC, compiled.values())
        _commit_delivery_file(delivery_file, payload)
        try:
            _publish_cache_entries(cache_dir, compiled.values())
        except BaseException:
            # The batch counts as delivered only once its entries are visible
            # to later jobs; a publish failure must not leave the file behind.
            try:
                os.unlink(delivery_file)
            except OSError:
                pass
            raise
        return CompiledBundle(compiled)

    def prepare_recovery_bundle(self, existing, profiles, *, volume_limits, extra_limit):
        if not isinstance(existing, Mapping) or not isinstance(volume_limits, Mapping):
            raise ValueError("existing and volume_limits must be mappings")

        volume_names = tuple(sorted(existing.keys()))
        if len(volume_names) != 3:
            raise ValueError("a recovery bundle uses exactly three volumes")
        for name in volume_names:
            _name(name)
        if set(volume_limits.keys()) != set(volume_names):
            raise ValueError("volume_limits keys must match existing volume names")
        for value in volume_limits.values():
            if type(value) is not int or value < 0:
                raise ValueError("volume limits must be non-negative integers")
        if type(extra_limit) is not int or extra_limit < 0:
            raise ValueError("extra_limit must be a non-negative integer")

        if not isinstance(profiles, Sequence) or isinstance(profiles, (str, bytes)):
            raise ValueError("profiles must be a sequence of need sequences")
        if not 1 <= len(profiles) <= 6:
            raise ValueError("between one and six profiles are supported")
        for profile in profiles:
            if not isinstance(profile, Sequence) or isinstance(profile, (str, bytes)):
                raise ValueError("each profile must be a sequence of needs")
            if not 1 <= len(profile) <= 6 or not all(
                    isinstance(need, Need) for need in profile):
                raise ValueError("each profile needs one to six root constraints")

        if len(_catalog_coordinates(self)) > _MAX_CATALOG_NAMES:
            raise ValueError("catalog contains too many releases")
        for releases in self._index.values():
            for release in releases:
                if len(release.resource) > _MAX_RESOURCE_BYTES:
                    raise ValueError("resource exceeds 1 MiB")

        coordinates = _catalog_coordinates(self)
        placed = {name: {} for name in volume_names}
        for volume_name in volume_names:
            entries = existing[volume_name]
            if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
                raise ValueError("existing entries must be coordinate sequences")
            for coordinate in entries:
                if (not isinstance(coordinate, tuple) or len(coordinate) != 2
                        or type(coordinate[0]) is not str or type(coordinate[1]) is not int):
                    raise ValueError("existing coordinates must be (name, version) tuples")
                release = coordinates.get(coordinate)
                if release is None:
                    raise ValueError(f"unknown release: {coordinate[0]} {coordinate[1]}")
                if coordinate in placed[volume_name]:
                    raise ValueError(f"duplicate release on a volume: {coordinate}")
                placed[volume_name][coordinate] = release

        # Existing material already over a volume's final capacity is unsolvable.
        for volume_name in volume_names:
            used = sum(len(release.resource)
                       for release in placed[volume_name].values())
            if used > volume_limits[volume_name]:
                raise Conflict("existing material exceeds a volume limit")

        # Every profile must be independently satisfiable from the full catalog.
        profile_closures = []
        for profile in profiles:
            closures = _enumerate_closures(self, tuple(profile))
            if not closures:
                raise Conflict("a profile has no compatible closure in the catalog")
            profile_closures.append(closures)

        needed_releases = {}
        for closures in profile_closures:
            for closure in closures:
                for release in closure.values():
                    needed_releases[(release.name, release.version)] = release
        # Releases that never appear in any reachable closure are dead weight and
        # are never written onto the bundle.
        candidate_releases = sorted(
            needed_releases.values(),
            key=lambda release: (-len(release.resource), release.name, release.version),
        )
        # Larger releases are placed first so capacity pruning bites early.
        index_of = {(release.name, release.version): i
                    for i, release in enumerate(candidate_releases)}
        volume_bits = {name: 1 << i for i, name in enumerate(volume_names)}
        full_present = (1 << len(volume_names)) - 1

        # Scenario 0 has all volumes present; each other scenario omits one.
        scenario_masks = [full_present]
        for bit in sorted(volume_bits.values()):
            scenario_masks.append(full_present ^ bit)

        # Releases involved in each scenario, sorted by search position so a
        # scenario becomes decidable as soon as its last release is assigned.
        scenario_releases = []
        for scenario in scenario_masks:
            positions = set()
            for closures in profile_closures:
                for closure in closures:
                    for name in closure:
                        positions.add(index_of[(name, closure[name].version)])
            scenario_releases.append((scenario, sorted(positions)))

        def decidable_scenarios(partial_masks, upto):
            for scenario, positions in scenario_releases:
                if upto >= positions[-1] and all(
                        position in partial_masks for position in positions):
                    yield scenario

        def scenario_satisfied(scenario, partial_masks):
            for closures in profile_closures:
                if any(
                        all(partial_masks[index_of[(name, closure[name].version)]] & scenario
                            for name in closure)
                        for closure in closures):
                    continue
                return False
            return True

        used_bytes = {
            name: sum(len(release.resource) for release in placed[name].values())
            for name in volume_names
        }
        limits = volume_limits

        def search(position, assignment, extra_spent):
            if position == len(candidate_releases):
                return assignment
            release = candidate_releases[position]
            coordinate = (release.name, release.version)
            size = len(release.resource)
            already_on = 0
            for i, name in enumerate(volume_names):
                if coordinate in placed[name]:
                    already_on |= 1 << i

            options = []
            for mask in range(full_present + 1):
                if mask & already_on != already_on:
                    continue
                added = mask & ~already_on
                cost = bin(added).count("1") * size
                if extra_spent + cost > extra_limit:
                    continue
                # used_bytes already carries every existing copy, including this
                # release's home volumes, so only genuinely new copies add bytes.
                over_capacity = False
                for i, name in enumerate(volume_names):
                    if added & (1 << i) and used_bytes[name] + size > limits[name]:
                        over_capacity = True
                        break
                if over_capacity:
                    continue
                options.append((bin(mask).count("1"), bin(added).count("1"), mask, added, cost))
            # Fewer total copies, then fewer new copies is a deterministic order;
            # any legal placement is acceptable, this is not an optimum search.
            options.sort()

            for _, _, mask, added, cost in options:
                for i, name in enumerate(volume_names):
                    if added & (1 << i):
                        used_bytes[name] += size
                assignment[position] = mask
                prefix_ok = all(
                    scenario_satisfied(scenario, assignment)
                    for scenario in decidable_scenarios(assignment, position)
                )
                if prefix_ok:
                    result = search(position + 1, assignment, extra_spent + cost)
                    if result is not None:
                        return result
                del assignment[position]
                for i, name in enumerate(volume_names):
                    if added & (1 << i):
                        used_bytes[name] -= size
            return None

        assignment = search(0, {}, 0)
        if assignment is None:
            raise Conflict("no volume placement survives every single-volume loss")

        bundle = {}
        for i, name in enumerate(volume_names):
            entries = dict(placed[name])
            for position, release in enumerate(candidate_releases):
                if assignment[position] & (1 << i):
                    entries[(release.name, release.version)] = release
            bundle[name] = tuple(
                entries[key] for key in sorted(entries)
            )
        return bundle


def _catalog_coordinates(catalog):
    return {
        (release.name, release.version): release
        for releases in catalog._index.values()
        for release in releases
    }


def _validate_migration_arguments(catalog, before, after, byte_limit, batch_limit):
    if not isinstance(catalog, Catalog):
        raise ValueError("catalog must be a Catalog")
    if not isinstance(before, Mapping) or not isinstance(after, Mapping):
        raise ValueError("before and after must be mappings")

    # Validate names before sorting so mixed key types raise ValueError.
    for name in before.keys():
        _name(name)
    for name in after.keys():
        _name(name)

    if set(before.keys()) != set(after.keys()):
        raise ValueError("before and after must contain the same top-level packages")

    root_names = sorted(before.keys())
    if not 1 <= len(root_names) <= _MAX_TOP_LEVEL:
        raise ValueError("migration supports 1 to 4 top-level packages")

    for name in root_names:
        old_version = before[name]
        new_version = after[name]
        if not _positive_int(old_version) or not _positive_int(new_version):
            raise ValueError("versions must be positive integers")
        if new_version < old_version:
            raise ValueError("top-level versions cannot be downgraded")

    if type(byte_limit) is not int or byte_limit < 0:
        raise ValueError("byte_limit must be a non-negative integer")
    if not _positive_int(batch_limit):
        raise ValueError("batch_limit must be a positive integer")

    if len(catalog._index) > _MAX_CATALOG_NAMES:
        raise ValueError("catalog contains too many package names")
    for releases in catalog._index.values():
        if len(releases) > _MAX_RELEASES_PER_NAME:
            raise ValueError("package contains too many releases")
        for release in releases:
            if len(release.resource) > _MAX_RESOURCE_BYTES:
                raise ValueError("resource exceeds 1 MiB")

    return root_names


def _validated_active_closure(runtime, before, coordinates):
    actual = getattr(runtime, "_installed", None)
    if not isinstance(actual, Mapping):
        raise ValueError("runtime has no installed closure")

    for installed_name, release in actual.items():
        if type(installed_name) is not str or not isinstance(release, Release):
            raise ValueError("active environment is not a release closure")
        if installed_name != release.name:
            raise ValueError("active environment has an inconsistent package name")
        catalog_release = coordinates.get((release.name, release.version))
        if catalog_release is None or release != catalog_release:
            raise ValueError("active release does not match the supplied catalog")

    for name, version in before.items():
        release = actual.get(name)
        if not isinstance(release, Release) or release.version != version:
            raise ValueError("active environment is not the requested before closure")

    seen = set()
    stack = list(before.keys())
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        release = actual.get(name)
        if not isinstance(release, Release):
            raise ValueError("active environment is missing a dependency")
        seen.add(name)

        for need in release.dependencies:
            dependency = actual.get(need.name)
            if not isinstance(dependency, Release) or not need.allows(dependency.version):
                raise ValueError("active environment has an invalid dependency closure")
            stack.append(need.name)

    if set(actual.keys()) != seen:
        raise ValueError("active environment contains unreachable packages")

    return {name: actual[name] for name in sorted(actual.keys())}


def _closure_for_assignment(needs, selected):
    root_requirements = {}
    for need in needs:
        root_requirements.setdefault(need.name, []).append(need)

    closure = {}
    stack = []
    for name, requirements in root_requirements.items():
        release = selected.get(name)
        if release is None or not all(req.allows(release.version) for req in requirements):
            return None
        closure[name] = release
        stack.append(name)

    seen = set()
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        seen.add(name)
        release = closure[name]

        for need in release.dependencies:
            dependency = selected.get(need.name)
            if dependency is None or not need.allows(dependency.version):
                return None
            closure[need.name] = dependency
            stack.append(need.name)

    return {name: closure[name] for name in sorted(closure.keys())}


def _enumerate_closures(catalog, needs):
    """Enumerate every reachable complete closure for exact root needs."""
    package_names = sorted(catalog._index.keys())
    pools = [catalog._index[name] for name in package_names]
    closures = []
    seen_keys = set()

    for releases in product(*pools):
        selected = {release.name: release for release in releases}
        closure = _closure_for_assignment(needs, selected)
        if closure is None:
            continue
        key = tuple((name, closure[name].version) for name in sorted(closure.keys()))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        closures.append(closure)

    return closures


def _closure_key(closure):
    return tuple((name, closure[name].version) for name in sorted(closure.keys()))


def _peak_bytes(before_closure, after_closure):
    resources = {}
    for release in before_closure.values():
        resources[(release.name, release.version)] = len(release.resource)
    for release in after_closure.values():
        resources.setdefault((release.name, release.version), len(release.resource))
    return sum(resources.values())


def _same_closure(actual, expected):
    if not isinstance(actual, Mapping):
        return False
    try:
        if set(actual.keys()) != set(expected.keys()):
            return False
        for name, release in expected.items():
            if actual[name] != release:
                return False
    except (KeyError, TypeError):
        return False
    return True


class MigrationStep:
    """One batch in a migration plan."""

    __slots__ = ("_roots", "_versions", "_peak_bytes", "_start", "_target")

    def __init__(self, roots, versions, peak_bytes, start, target):
        self._roots = tuple(roots)
        self._versions = versions
        self._peak_bytes = peak_bytes
        self._start = start
        self._target = target

    @property
    def roots(self):
        return self._roots

    @property
    def versions(self):
        return self._versions

    @property
    def peak_bytes(self):
        return self._peak_bytes


class MigrationPlan:
    """An executable, batched migration bound to one Runtime."""

    __slots__ = ("_runtime", "_steps", "_next_step")

    def __init__(self, runtime, steps):
        self._runtime = runtime
        self._steps = tuple(steps)
        self._next_step = 0

    @property
    def steps(self):
        return self._steps

    @property
    def runtime(self):
        return self._runtime

    def apply_next(self, *, load=None):
        if self._next_step >= len(self._steps):
            return None

        step = self._steps[self._next_step]
        actual = getattr(self._runtime, "_installed", None)
        if not _same_closure(actual, step._start):
            raise StaleMigration("active closure no longer matches the migration batch start")

        if load is not None and not callable(load):
            raise ValueError("load must be callable")

        target = step._target
        missing = []
        for name in sorted(target.keys()):
            release = target[name]
            active_release = actual.get(name)
            if active_release != release:
                missing.append(release)

        # Fetch every missing release once.  All bytes stay local until the
        # complete batch has been fetched and validated.
        fetched = []
        failure = None
        for release in missing:
            try:
                if load is None:
                    data = release.resource
                else:
                    data = load(release.name, release.version)
                    if type(data) is not bytes or data != release.resource:
                        raise MigrationLoadError(
                            f"resource for {release.name} {release.version} "
                            "does not match catalog"
                        )
            except Exception as exc:
                if failure is None:
                    if isinstance(exc, MigrationLoadError):
                        failure = exc
                    else:
                        failure = MigrationLoadError(
                            f"resource loader failed for {release.name} "
                            f"{release.version}"
                        )
                        failure.__cause__ = exc
                continue
            fetched.append((release, data))

        if failure is not None:
            raise failure

        new_installed = dict(target)
        for release, data in fetched:
            new_installed[release.name] = Release(
                release.name, release.version, data, release.dependencies
            )
        if not _same_closure(getattr(self._runtime, "_installed", None), step._start):
            raise StaleMigration("active closure changed while loading a migration batch")

        self._runtime._installed = MappingProxyType(
            {name: new_installed[name] for name in sorted(new_installed.keys())}
        )
        self._next_step += 1
        return self._runtime.versions()


class FanoutSession:
    """Bounded, multi-consumer delivery for one installed release.

    A session has no background activity: pulls happen only inside a consumer's
    ``read_next`` call.  Retained decoded blocks live either in ``_hot`` or in
    the caller-owned spill backend.  A block absent from both is recoverable
    only through ``replay``.
    """

    __slots__ = (
        "_release", "_consumer_ids", "_positions", "_closed",
        "_block_count", "_pull", "_replay", "_hot_blocks",
        "_spill_blocks", "_spill", "_frontier", "_hot", "_spilled",
    )

    def __init__(
        self,
        release,
        consumers,
        *,
        block_count,
        pull,
        hot_blocks,
        replay=None,
        spill=None,
        spill_blocks=0,
    ):
        consumer_ids = _validate_fanout_arguments(
            consumers, block_count, pull, hot_blocks, replay, spill, spill_blocks
        )

        self._release = release
        self._consumer_ids = consumer_ids
        self._positions = {consumer_id: 0 for consumer_id in consumer_ids}
        self._closed = set()
        self._block_count = block_count
        self._pull = pull
        self._replay = replay
        self._hot_blocks = hot_blocks
        self._spill_blocks = spill_blocks
        self._spill = spill
        self._frontier = 0
        self._hot = {}
        self._spilled = set()

    @property
    def release(self):
        """The release bound when the session was opened."""
        return self._release

    def _known_consumer(self, consumer):
        try:
            known = consumer in self._positions
        except TypeError:
            raise KeyError(consumer) from None
        if not known:
            raise KeyError(consumer)
        return consumer

    def _require_open_consumer(self, consumer):
        consumer = self._known_consumer(consumer)
        if consumer in self._closed:
            raise KeyError(consumer)
        return consumer

    def _needed_threshold(self):
        positions = [
            position
            for consumer_id, position in self._positions.items()
            if consumer_id not in self._closed and position < self._block_count
        ]
        return min(positions, default=self._block_count)

    def _release_unneeded(self):
        threshold = self._needed_threshold()

        for index in list(self._hot):
            if index < threshold:
                del self._hot[index]

        for index in list(self._spilled):
            if index < threshold:
                # The backend contract makes drop reliable for stored blocks.
                self._spill.drop(index)
                self._spilled.remove(index)

    def _has_other_active_consumer(self, consumer):
        for other_id, position in self._positions.items():
            if (other_id != consumer and other_id not in self._closed
                    and position < self._block_count):
                return True
        return False

    def _reserve_hot_slot(self):
        if len(self._hot) < self._hot_blocks:
            return

        # A replayable source makes every retained block evictable: if a lagging
        # consumer later needs it, replay can fetch that exact index again.
        if self._replay is not None:
            victim = min(self._hot)
            del self._hot[victim]
            return

        retained = len(self._hot) + len(self._spilled)
        if retained + 1 > self._hot_blocks + self._spill_blocks:
            raise FanoutBlocked("fanout retention slots are exhausted by lagging consumers")
        if self._spill is None or len(self._spilled) >= self._spill_blocks:
            raise FanoutBlocked("no spill slot is available for lagging consumers")

        errors = []
        for victim in sorted(self._hot):
            if len(self._spilled) >= self._spill_blocks:
                break
            data = self._hot[victim]
            try:
                # Keep the hot copy until put succeeds.  A failed put has no
                # backend side effect and therefore cannot make this block
                # unreadable.
                self._spill.put(victim, data)
            except OSError as exc:
                errors.append(exc)
                continue
            self._spilled.add(victim)
            del self._hot[victim]
            return

        if errors:
            error = FanoutSpillError("spill write failed while reserving a fanout slot")
            error.__cause__ = errors[-1]
            raise error
        raise FanoutBlocked("no spill slot is available for lagging consumers")

    def _read_retained(self, index):
        try:
            return self._hot[index]
        except KeyError:
            pass

        if index in self._spilled:
            return self._spill.get(index)

        if self._replay is not None:
            return self._replay(self._release, index)

        # Capacity planning maintains this invariant; reaching here is a bug
        # rather than a caller-retryable capacity rejection.
        raise FanoutBlocked(f"fanout block {index} is no longer available")

    def _pull_frontier(self, consumer, index):
        # Release anything the latest consumer movement made unnecessary before
        # deciding whether another slot is needed.
        self._release_unneeded()

        must_retain = self._has_other_active_consumer(consumer)
        if must_retain:
            # All blocking and spill-write failures happen here, before pull.
            self._reserve_hot_slot()

        data = self._pull(self._release, index)
        self._frontier = index + 1

        if must_retain:
            self._hot[index] = data
        return data

    def read_next(self, consumer):
        consumer = self._require_open_consumer(consumer)
        position = self._positions[consumer]

        if position >= self._block_count:
            self._release_unneeded()
            return None

        if position == self._frontier:
            data = self._pull_frontier(consumer, position)
        elif position < self._frontier:
            data = self._read_retained(position)
        else:  # pragma: no cover - guarded by the session's sequential invariant
            raise RuntimeError("fanout consumer is ahead of the pull frontier")

        # The cursor moves only after the source/backend has delivered bytes.
        self._positions[consumer] = position + 1
        self._release_unneeded()
        return data

    def close(self, consumer):
        consumer = self._known_consumer(consumer)
        if consumer in self._closed:
            return
        self._closed.add(consumer)
        self._release_unneeded()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        for consumer_id in self._consumer_ids:
            if consumer_id not in self._closed:
                self.close(consumer_id)
        return False


Fanout = FanoutSession


def _admit_sequence(value, label, *, nonempty=False):
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ValueError(f"{label} must be a sequence (strings and bytes are not accepted)")
    if nonempty and not value:
        raise ValueError(f"{label} must not be empty")
    return tuple(value)


def _validate_admission_arguments(catalog, required, plugins, force):
    if not isinstance(catalog, Catalog):
        raise ValueError("catalog must be a Catalog")
    if len(catalog._index) > _ADMIT_MAX_CATALOG_NAMES:
        raise ValueError("catalog contains too many package names")
    for releases in catalog._index.values():
        if len(releases) > _ADMIT_MAX_RELEASES_PER_NAME:
            raise ValueError("package contains too many releases")

    host_needs = _admit_sequence(required, "required")
    if len(host_needs) > _ADMIT_MAX_HOST_NEEDS:
        raise ValueError("the host supports at most 16 direct constraints")
    if not all(isinstance(need, Need) for need in host_needs):
        raise ValueError("required must contain Need constraints")

    if not isinstance(plugins, Mapping):
        raise ValueError("plugins must be a mapping of plugin IDs to (priority, needs)")
    if len(plugins) > _ADMIT_MAX_PLUGINS:
        raise ValueError("at most 80 plugins are supported")

    plugin_specs = {}
    for plugin_id, spec in plugins.items():
        if type(plugin_id) is not str or not plugin_id:
            raise ValueError("plugin identifiers must be distinct non-empty strings")
        if not isinstance(spec, tuple) or len(spec) != 2:
            raise ValueError("each plugin must map to a (priority, needs) tuple")
        priority, needs = spec
        # ``type(...) is int`` deliberately rejects bool.
        if type(priority) is not int or not _ADMIT_PRIORITY_LOW <= priority <= _ADMIT_PRIORITY_HIGH:
            raise ValueError("plugin priority must be an integer from 0 to 9")
        plugin_needs = _admit_sequence(needs, f"plugin {plugin_id!r} needs", nonempty=True)
        if len(plugin_needs) > _ADMIT_MAX_PLUGIN_NEEDS:
            raise ValueError("a plugin supports at most 8 direct constraints")
        if not all(isinstance(need, Need) for need in plugin_needs):
            raise ValueError("plugin needs must contain Need constraints")
        plugin_specs[plugin_id] = (priority, plugin_needs)

    force_ids = _admit_sequence(force, "force")
    seen = set()
    for plugin_id in force_ids:
        if type(plugin_id) is not str or not plugin_id:
            raise ValueError("force identifiers must be non-empty strings")
        if plugin_id in seen:
            raise ValueError("force identifiers must not repeat")
        if plugin_id not in plugin_specs:
            raise ValueError(f"forced plugin is not registered: {plugin_id}")
        seen.add(plugin_id)

    return host_needs, plugin_specs, force_ids


class _AdmissionPlanner:
    """Choose the lexicographically best feasible plugin set for one catalog.

    Feasibility means the host constraints and the constraints of every
    selected plugin resolve to one shared complete closure.  Plugins are
    indivisible: a rejected plugin injects no constraints.  The objective
    maximizes the per-priority enabled counts from priority 0 upward, then
    takes the smallest tuple of plugin IDs in lexicographic order.

    Plugins whose transitive package-name sets never intersect live in
    independent components: feasibility factorizes across them, so each
    component is optimized on its own and the exponential search only ever
    touches the plugins of one entangled component.
    """

    __slots__ = ("catalog", "host_needs", "ids", "priorities", "needs",
                 "force_mask", "_feasible_cache", "_solve_cache",
                 "reach", "components")

    def __init__(self, catalog, host_needs, plugin_specs, force_ids):
        self.catalog = catalog
        self.host_needs = host_needs
        self.ids = tuple(sorted(plugin_specs))
        self.priorities = tuple(plugin_specs[plugin_id][0] for plugin_id in self.ids)
        self.needs = tuple(plugin_specs[plugin_id][1] for plugin_id in self.ids)
        self.force_mask = 0
        for position, plugin_id in enumerate(self.ids):
            if plugin_id in force_ids:
                self.force_mask |= 1 << position
        # Feasibility and component results are safe to share between the main
        # decision and every force preview, since all of them use one catalog.
        self._feasible_cache = {}
        self._solve_cache = {}
        self.reach = tuple(self._reachable_names(position)
                           for position in range(len(self.ids)))
        self.components = self._build_components()

    def _reachable_names(self, position):
        """All package names a plugin's constraints can pull in transitively."""
        names = set()
        stack = [need.name for need in self.needs[position]]
        while stack:
            name = stack.pop()
            if name in names:
                continue
            names.add(name)
            for release in self.catalog._index.get(name, ()):
                for dep in release.dependencies:
                    if dep.name not in names:
                        stack.append(dep.name)
        return frozenset(names)

    def _build_components(self):
        parent = list(range(len(self.ids)))

        def find(index):
            while parent[index] != index:
                parent[index] = parent[parent[index]]
                index = parent[index]
            return index

        owner = {}
        for position, names in enumerate(self.reach):
            for name in names:
                previous = owner.get(name)
                if previous is None:
                    owner[name] = position
                else:
                    root_a, root_b = find(previous), find(position)
                    if root_a != root_b:
                        parent[root_b] = root_a

        # The host's own transitive package names couple every component they
        # touch, since feasibility is one global closure: a host constraint on
        # a package name can make two otherwise independent plugins conflict.
        host_names = set()
        stack = [need.name for need in self.host_needs]
        while stack:
            name = stack.pop()
            if name in host_names:
                continue
            host_names.add(name)
            for release in self.catalog._index.get(name, ()):
                for dep in release.dependencies:
                    if dep.name not in host_names:
                        stack.append(dep.name)

        host_root = None
        for position, names in enumerate(self.reach):
            if names & host_names:
                if host_root is None:
                    host_root = find(position)
                else:
                    root_a, root_b = host_root, find(position)
                    if root_a != root_b:
                        parent[root_b] = root_a

        groups = {}
        for position in range(len(self.ids)):
            groups.setdefault(find(position), []).append(position)
        # Positions follow the sorted plugin ID order, which the tie-break uses.
        return tuple(tuple(group) for group in groups.values())

    def feasible(self, mask):
        cached = self._feasible_cache.get(mask)
        if cached is not None:
            return cached
        needs = list(self.host_needs)
        for position in range(len(self.ids)):
            if mask & (1 << position):
                needs.extend(self.needs[position])
        try:
            self.catalog.resolve(tuple(needs))
        except Conflict:
            result = False
        else:
            result = True
        self._feasible_cache[mask] = result
        return result

    def optimize(self):
        """Return the bit mask of the optimal enabled plugin set."""
        if not self.components:
            if not self.feasible(0):
                raise Conflict(
                    "host constraints and forced plugins have no common closure"
                )
            return 0
        result_mask = 0
        for positions in self.components:
            component_mask = self._solve_component(positions)
            if component_mask is None:
                raise Conflict(
                    "host constraints and forced plugins have no common closure"
                )
            result_mask |= component_mask
        return result_mask

    def _solve_component(self, positions):
        """Optimize one independent component; ``None`` marks an unsat force."""
        forced_local = 0
        for local, position in enumerate(positions):
            if self.force_mask & (1 << position):
                forced_local |= 1 << local
        # The global force mask is part of the key: feasibility and therefore
        # the optimum change when previews force an additional plugin.
        cache_key = (positions, self.force_mask)
        cached = self._solve_cache.get(cache_key)
        if cached is not None:
            return None if cached is False else cached

        signature_members = {}
        for local, position in enumerate(positions):
            signature_members.setdefault(self.needs[position], []).append(local)
        signature_count = len(signature_members)

        # Choose the cheaper exact strategy: enumerate version assignments
        # over the constrained package names, or search need signatures.
        direct_names = set()
        for position in positions:
            for need in self.needs[position]:
                direct_names.add(need.name)
        direct_names = tuple(sorted(direct_names))
        assignment_count = 1
        use_assignments = True
        for name in direct_names:
            pool = self.catalog._index.get(name)
            if not pool:
                # A constrained name absent from the catalog cannot be pinned
                # by any assignment; the signature resolver handles it.
                use_assignments = False
                break
            assignment_count *= len(pool)

        if use_assignments and assignment_count < min(
                1 << signature_count, _ADMIT_ASSIGNMENT_LIMIT):
            result = self._solve_by_assignments(
                positions, forced_local, direct_names, signature_members
            )
        else:
            result = self._solve_by_signatures(
                positions, forced_local, signature_members
            )
        if result is None:
            self._solve_cache[cache_key] = False
        else:
            self._solve_cache[cache_key] = result
        return result

    def _solve_by_assignments(self, positions, forced_local, direct_names,
                              signature_members):
        """Enumerate version assignments over the directly constrained names.

        Each consistent assignment admits a fixed set of compatible plugins;
        the best feasible subset of every such set is scored, and the overall
        optimum wins.  Exponential in package names rather than plugin count.
        """
        size = len(positions)
        levels = _ADMIT_PRIORITY_HIGH + 1
        priorities = [self.priorities[position] for position in positions]
        global_bits = [1 << position for position in positions]
        index = self.catalog._index
        forced_positions = tuple(local for local in range(size)
                                 if forced_local & (1 << local))

        host_need_by_name = {}
        for need in self.host_needs:
            if need.name in direct_names:
                host_need_by_name.setdefault(need.name, []).append(need)

        def score(chosen_local):
            counts = [0] * levels
            ids = []
            for local in range(size):
                if chosen_local & (1 << local):
                    position = positions[local]
                    counts[priorities[local]] += 1
                    ids.append(self.ids[position])
            return tuple(counts), tuple(ids)

        best_key = None
        best_mask = None
        # The empty plugin set is a candidate whenever nothing is forced.
        if not forced_positions and self.feasible(0):
            best_key = (tuple([0] * levels), ())
            best_mask = 0

        # Many assignments admit the same candidate set; solve each once.
        subset_cache = {}

        for releases in product(*[index[name] for name in direct_names]):
            versions = {name: release.version
                        for name, release in zip(direct_names, releases)}
            if not all(need.allows(versions[need_name])
                       for need_name, needs in host_need_by_name.items()
                       for need in needs):
                continue

            compatible = 0
            for local in range(size):
                position = positions[local]
                if all(need.allows(versions[need.name])
                       for need in self.needs[position]):
                    compatible |= 1 << local
            if not all(compatible & (1 << local) for local in forced_positions):
                continue

            # Find the best globally-feasible subset within this candidate set.
            cached = subset_cache.get(compatible)
            if cached is None:
                compatible_global = 0
                for local in range(size):
                    if compatible & (1 << local):
                        compatible_global |= global_bits[local]
                if self.feasible(compatible_global):
                    # Feasibility is monotone, so the maximal candidate set is
                    # already the best subset for this assignment.
                    cached = compatible
                else:
                    cached = self._best_feasible_subset(
                        positions, forced_local, compatible, signature_members
                    )
                subset_cache[compatible] = cached
            chosen = cached
            if chosen is None:
                continue
            chosen_global = 0
            for local in range(size):
                if chosen & (1 << local):
                    chosen_global |= global_bits[local]
            key = score(chosen)
            # The key is (priority-count vector, sorted ID tuple); the
            # admission objective is the maximal vector, then the minimal
            # tuple, so a greater vector or an equal vector with a smaller
            # tuple wins.
            if (best_key is None or key[0] > best_key[0]
                    or (key[0] == best_key[0] and key[1] < best_key[1])):
                best_key = key
                best_mask = chosen_global

        return best_mask

    def _best_feasible_subset(self, positions, forced_local, allowed_local,
                              signature_members):
        """Best feasible plugin set contained in ``allowed_local``.

        Runs the same two-phase objective as the signature solver, but every
        probe must stay inside the assignment-compatible candidate set.
        """
        size = len(positions)
        levels = _ADMIT_PRIORITY_HIGH + 1
        global_bits = [1 << position for position in positions]
        priorities = [self.priorities[position] for position in positions]

        def to_global(local_mask):
            global_mask = 0
            for local in range(size):
                if local_mask & (1 << local):
                    global_mask |= global_bits[local]
            return global_mask

        def feasible_local(local_mask):
            return self.feasible(to_global(local_mask))

        allowed_sigs = set()
        local_signature = [0] * size
        members = {}
        for sig_index, (signature, member_locals) in enumerate(
                signature_members.items()):
            members[sig_index] = member_locals
            for local in member_locals:
                local_signature[local] = sig_index
                if allowed_local & (1 << local):
                    allowed_sigs.add(sig_index)

        forced_signatures = set()
        for local in range(size):
            if forced_local & (1 << local):
                forced_signatures.add(local_signature[local])

        representative_bit = {}
        for sig_index, member_locals in members.items():
            representative_bit[sig_index] = 1 << member_locals[0]

        sig_cache = {}

        def signature_feasible(sig_mask):
            key = sig_mask
            cached_result = sig_cache.get(key)
            if cached_result is not None:
                return cached_result
            plugin_mask = forced_local
            for sig_index in sig_mask:
                plugin_mask |= representative_bit[sig_index]
            result = feasible_local(plugin_mask)
            sig_cache[key] = result
            return result

        # A signature is "available" when at least one allowed member has it.
        # Forced members pin their signatures, but optional siblings remain
        # independently selectable plugins.
        optional_sigs = sorted(allowed_sigs)
        forced_sig_mask = frozenset(forced_signatures)
        if not signature_feasible(forced_sig_mask):
            return None

        # Per-priority counts from the optional (non-forced, allowed) members
        # of each signature class.
        optional_member_counts = {}
        for sig_index in optional_sigs:
            counts = [0] * levels
            for local in members[sig_index]:
                if (allowed_local & (1 << local)
                        and not (forced_local & (1 << local))):
                    counts[priorities[local]] += 1
            optional_member_counts[sig_index] = tuple(counts)

        # Only the actual forced members are guaranteed.
        forced_vector = [0] * levels
        for local in range(size):
            if forced_local & (1 << local):
                forced_vector[priorities[local]] += 1
        forced_vector = tuple(forced_vector)
        best_vector = forced_vector

        def add(a, b):
            return tuple(a[level] + b[level] for level in range(levels))

        # Phase 1: decide which available signatures activate; activating one
        # makes all of its optional members selectable at no feasibility cost.
        def vector_dfs(depth, sig_mask, optional_vector):
            nonlocal best_vector
            bound = optional_vector
            for sig_index in optional_sigs[depth:]:
                bound = add(bound, optional_member_counts[sig_index])
            upper_vector = add(forced_vector, bound)
            if upper_vector <= best_vector:
                return
            if signature_feasible(sig_mask | frozenset(optional_sigs[depth:])):
                if upper_vector > best_vector:
                    best_vector = upper_vector
                return
            if depth == len(optional_sigs):
                if upper_vector > best_vector:  # pragma: no cover
                    best_vector = upper_vector
                return
            sig_index = optional_sigs[depth]
            next_mask = sig_mask | {sig_index}
            if signature_feasible(next_mask):
                vector_dfs(depth + 1, frozenset(next_mask),
                           add(optional_vector,
                               optional_member_counts[sig_index]))
            vector_dfs(depth + 1, sig_mask, optional_vector)

        vector_dfs(0, forced_sig_mask, tuple([0] * levels))

        forced_member_vector = [0] * levels
        for local in range(size):
            if forced_local & (1 << local):
                forced_member_vector[priorities[local]] += 1
        target = [best_vector[level] - forced_member_vector[level]
                  for level in range(levels)]
        if any(count < 0 for count in target):  # pragma: no cover
            return None

        # Phase 2: smallest sorted-ID tuple reaching the vector within allowed.
        optional_plugins = [local for local in range(size)
                            if (allowed_local & (1 << local)
                                and not (forced_local & (1 << local)))]
        suffix_counts = [None] * (len(optional_plugins) + 1)
        remaining_plugins = [0] * levels
        suffix_counts[-1] = tuple(remaining_plugins)
        for index in range(len(optional_plugins) - 1, -1, -1):
            remaining_plugins[priorities[optional_plugins[index]]] += 1
            suffix_counts[index] = tuple(remaining_plugins)

        def sigs_of(local_mask):
            result = set(forced_signatures)
            for local in range(size):
                if local_mask & (1 << local):
                    result.add(local_signature[local])
            return frozenset(result)

        memo = {}

        def completion_exists(index, local_mask, remaining_counts):
            sig_mask = sigs_of(local_mask)
            key = (index, sig_mask, remaining_counts)
            cached_result = memo.get(key)
            if cached_result is not None:
                return cached_result
            if any(count < 0 for count in remaining_counts):
                memo[key] = False
                return False
            if any(remaining_counts[level] > suffix_counts[index][level]
                   for level in range(levels)):
                memo[key] = False
                return False
            maximal = set(sig_mask)
            for local in optional_plugins[index:]:
                maximal.add(local_signature[local])
            if signature_feasible(frozenset(maximal)):
                memo[key] = True
                return True
            if not signature_feasible(sig_mask):
                memo[key] = False
                return False
            if index == len(optional_plugins):
                result = not any(remaining_counts)
                memo[key] = result
                return result
            local = optional_plugins[index]
            bit = 1 << local
            level = priorities[local]
            if remaining_counts[level] > 0:
                next_counts = list(remaining_counts)
                next_counts[level] -= 1
                if completion_exists(index + 1, local_mask | bit,
                                     tuple(next_counts)):
                    memo[key] = True
                    return True
            result = completion_exists(index + 1, local_mask, remaining_counts)
            memo[key] = result
            return result

        chosen_local = forced_local
        remaining_target = target
        for scan, local in enumerate(optional_plugins):
            bit = 1 << local
            level = priorities[local]
            if remaining_target[level] <= 0:
                continue
            next_counts = list(remaining_target)
            next_counts[level] -= 1
            if completion_exists(scan + 1, chosen_local | bit,
                                 tuple(next_counts)):
                chosen_local |= bit
                remaining_target = next_counts
        if any(remaining_target) or not feasible_local(chosen_local):
            return None
        return chosen_local

    def _solve_by_signatures(self, positions, forced_local, signature_members):
        """Search over distinct need signatures (often far fewer than plugins)."""
        size = len(positions)
        global_bits = [1 << position for position in positions]
        priorities = [self.priorities[position] for position in positions]
        levels = _ADMIT_PRIORITY_HIGH + 1

        def to_global(local_mask):
            global_mask = 0
            for local in range(size):
                if local_mask & (1 << local):
                    global_mask |= global_bits[local]
            return global_mask

        def feasible_local(local_mask):
            return self.feasible(to_global(local_mask))

        # Local plugin positions are already in sorted-ID order.
        signatures = tuple(signature_members)
        members = [tuple(signature_members[signature]) for signature in signatures]
        signature_count = len(signatures)
        representative_bit = [1 << members[s][0] for s in range(signature_count)]
        local_signature = [0] * size
        for sig_index, member_locals in enumerate(members):
            for local in member_locals:
                local_signature[local] = sig_index

        forced_signatures = 0
        for local in range(size):
            if forced_local & (1 << local):
                forced_signatures |= 1 << local_signature[local]

        sig_feasible_cache = {}

        def signature_feasible(sig_mask):
            cached_result = sig_feasible_cache.get(sig_mask)
            if cached_result is not None:
                return cached_result
            plugin_mask = forced_local
            for sig_index in range(signature_count):
                if sig_mask & (1 << sig_index):
                    plugin_mask |= representative_bit[sig_index]
            result = feasible_local(plugin_mask)
            sig_feasible_cache[sig_mask] = result
            return result

        if not signature_feasible(forced_signatures):
            return None

        # Per-priority counts gained by fully selecting each signature class.
        signature_full_counts = []
        for member_locals in members:
            counts = [0] * levels
            for local in member_locals:
                counts[priorities[local]] += 1
            signature_full_counts.append(tuple(counts))

        # Counts contributed by the forced signature classes: they are active
        # on every feasible path, so every count vector must include them.
        forced_vector = [0] * levels
        for sig_index in range(signature_count):
            if forced_signatures & (1 << sig_index):
                full = signature_full_counts[sig_index]
                forced_vector = [forced_vector[level] + full[level]
                                 for level in range(levels)]
        forced_vector = tuple(forced_vector)

        # Upper bound on optional per-priority selections at every depth.
        remaining = [0] * levels
        upper = [None] * (signature_count + 1)
        upper[signature_count] = tuple(remaining)
        for sig_index in range(signature_count - 1, -1, -1):
            if not (forced_signatures & (1 << sig_index)):
                full = signature_full_counts[sig_index]
                remaining = [remaining[level] + full[level]
                             for level in range(levels)]
            upper[sig_index] = tuple(remaining)

        # Every signature bit at or after a depth: the maximal completion of a
        # phase-1 node adds all of them.
        suffix_all_sig = [0] * (signature_count + 1)
        for sig_index in range(signature_count - 1, -1, -1):
            suffix_all_sig[sig_index] = (
                suffix_all_sig[sig_index + 1] | (1 << sig_index)
            )

        def add(vectors):
            totals = [0] * levels
            for vector in vectors:
                for level in range(levels):
                    totals[level] += vector[level]
            return tuple(totals)

        # Phase 1: the lexicographically maximal per-priority count vector.
        # Whenever a signature is active, all of its members may be selected
        # for free (identical constraints), so count maximization means fully
        # selecting every active signature class.  Forced classes are already
        # baked into every vector.
        best_vector = forced_vector

        def best_vector_dfs(depth, sig_mask, optional_vector):
            nonlocal best_vector
            upper_vector = add([forced_vector, optional_vector, upper[depth]])
            if upper_vector <= best_vector:
                return
            # Feasibility is monotone: if the all-inclusive completion is
            # feasible, the subtree's upper bound is immediately achievable.
            if signature_feasible(sig_mask | suffix_all_sig[depth]):
                if upper_vector > best_vector:
                    best_vector = upper_vector
                return
            if depth == signature_count:
                if upper_vector > best_vector:  # pragma: no cover - handled above
                    best_vector = upper_vector
                return
            bit = 1 << depth
            if forced_signatures & bit:
                best_vector_dfs(depth + 1, sig_mask | bit, optional_vector)
                return
            next_mask = sig_mask | bit
            if signature_feasible(next_mask):
                best_vector_dfs(
                    depth + 1, next_mask,
                    add([optional_vector, signature_full_counts[depth]]),
                )
            best_vector_dfs(depth + 1, sig_mask, optional_vector)

        best_vector_dfs(0, forced_signatures, tuple([0] * levels))

        # Phase 2: among plugin sets with that count vector, take the smallest
        # sorted tuple of plugin IDs.  Only the actual forced members are
        # mandatory; other members of a forced signature class stay selectable
        # because selecting them never changes feasibility.
        forced_member_vector = [0] * levels
        for local in range(size):
            if forced_local & (1 << local):
                forced_member_vector[priorities[local]] += 1
        forced_member_vector = tuple(forced_member_vector)
        target = [best_vector[level] - forced_member_vector[level]
                  for level in range(levels)]
        if any(count < 0 for count in target):  # pragma: no cover - guarded above
            return None

        suffix = [None] * (size + 1)
        remaining_plugins = [0] * levels
        suffix[size] = tuple(remaining_plugins)
        for local in range(size - 1, -1, -1):
            if not (forced_local & (1 << local)):
                remaining_plugins[priorities[local]] += 1
            suffix[local] = tuple(remaining_plugins)

        # Union of signatures referenced by plugins at or after each position.
        suffix_sig = [0] * (size + 1)
        for local in range(size - 1, -1, -1):
            suffix_sig[local] = (
                suffix_sig[local + 1] | (1 << local_signature[local])
            )

        def active_signatures(local_mask):
            sig_mask = forced_signatures
            for local in range(size):
                if local_mask & (1 << local):
                    sig_mask |= 1 << local_signature[local]
            return sig_mask

        completion_memo = {}

        def completion_exists(start, local_mask, remaining_counts):
            sig_mask = active_signatures(local_mask)
            key = (start, sig_mask, remaining_counts)
            cached_result = completion_memo.get(key)
            if cached_result is not None:
                return cached_result
            if any(count < 0 for count in remaining_counts):
                completion_memo[key] = False
                return False
            if any(remaining_counts[level] > suffix[start][level]
                   for level in range(levels)):
                completion_memo[key] = False
                return False
            # Monotonicity again: when the maximal completion is feasible, some
            # cardinality-valid subset (the bounds above guarantee one) is too.
            if signature_feasible(sig_mask | suffix_sig[start]):
                completion_memo[key] = True
                return True
            if not signature_feasible(sig_mask):
                completion_memo[key] = False
                return False
            if start == size:
                result = not any(remaining_counts)
                completion_memo[key] = result
                return result

            bit = 1 << start
            level = priorities[start]
            if forced_local & bit:
                # Mandatory members do not consume the remaining budget.
                result = completion_exists(start + 1, local_mask | bit,
                                           remaining_counts)
                completion_memo[key] = result
                return result

            # Inclusion first: it yields the smaller ID tuple when both
            # branches admit a completion.
            if remaining_counts[level] > 0:
                next_counts = list(remaining_counts)
                next_counts[level] -= 1
                if completion_exists(start + 1, local_mask | bit,
                                     tuple(next_counts)):
                    completion_memo[key] = True
                    return True
            result = completion_exists(start + 1, local_mask, remaining_counts)
            completion_memo[key] = result
            return result

        chosen_local = forced_local
        last = -1
        while True:
            if not any(target):
                break
            picked = None
            for local in range(last + 1, size):
                bit = 1 << local
                if chosen_local & bit or (forced_local & bit):
                    continue
                level = priorities[local]
                if target[level] <= 0:
                    continue
                next_counts = list(target)
                next_counts[level] -= 1
                if completion_exists(local + 1, chosen_local | bit,
                                     tuple(next_counts)):
                    picked = local
                    break
            if picked is None:
                return None
            chosen_local |= 1 << picked
            target[priorities[picked]] -= 1
            last = picked

        if not feasible_local(chosen_local):
            return None
        return to_global(chosen_local)

    def enabled_ids(self, mask):
        return tuple(self.ids[position] for position in range(len(self.ids))
                     if mask & (1 << position))


class CompiledEntry:
    """One package's derived bytes plus the reads that produced them."""

    __slots__ = ("_name", "_version", "_recipe_id", "_resource", "_data", "_reads")

    def __init__(self, name, version, recipe_id, resource, data, reads):
        self._name = name
        self._version = version
        self._recipe_id = recipe_id
        self._resource = resource
        self._data = data
        # Tuple of (dependency name, final bytes) in request order.
        self._reads = tuple(reads)

    @property
    def name(self):
        return self._name

    @property
    def version(self):
        return self._version

    @property
    def recipe_id(self):
        return self._recipe_id

    @property
    def resource(self):
        return self._resource

    @property
    def data(self):
        return self._data

    @property
    def reads(self):
        return self._reads

    def __eq__(self, other):
        if not isinstance(other, CompiledEntry):
            return NotImplemented
        return (self._name == other._name
                and self._version == other._version
                and self._recipe_id == other._recipe_id
                and self._resource == other._resource
                and self._data == other._data
                and self._reads == other._reads)

    def __hash__(self):
        return hash((self._name, self._version, self._recipe_id,
                     self._resource, self._data, self._reads))

    def __repr__(self):
        return (f"CompiledEntry({self._name!r}, {self._version!r}, "
                f"{self._recipe_id!r}, {len(self._data)} bytes, "
                f"{len(self._reads)} reads)")


class CompiledBundle:
    """A read-only, detached set of compiled artifacts."""

    __slots__ = ("_entries",)

    def __init__(self, entries):
        self._entries = MappingProxyType(
            {name: entry for name, entry in sorted(entries.items())}
        )

    def read(self, package):
        return self._entries[package].data

    def entry(self, package):
        return self._entries[package]

    def names(self):
        return tuple(self._entries.keys())

    def __len__(self):
        return len(self._entries)

    def __contains__(self, package):
        return package in self._entries

    def __iter__(self):
        return iter(self._entries)

    def __repr__(self):
        return f"CompiledBundle({tuple(self._entries)!r})"


def _validate_recipes(recipes):
    if not isinstance(recipes, Mapping):
        raise ValueError("recipes must be a mapping of package names")
    if len(recipes) > _MAX_COMPILED_PACKAGES:
        raise ValueError("at most 64 recipes are supported")
    validated = {}
    for name, spec in recipes.items():
        _name(name)
        if not isinstance(spec, tuple) or len(spec) != 2:
            raise ValueError(f"recipe for {name!r} must be a (recipe_id, build) tuple")
        recipe_id, build = spec
        if type(recipe_id) is not str or not recipe_id:
            raise ValueError(f"recipe id for {name!r} must be a non-empty string")
        if not callable(build):
            raise ValueError(f"recipe build for {name!r} must be callable")
        validated[name] = (recipe_id, build)
    return validated


def _validate_recipe_ids(recipe_ids):
    if not isinstance(recipe_ids, Mapping):
        raise ValueError("recipe_ids must be a mapping of package names")
    if len(recipe_ids) > _MAX_COMPILED_PACKAGES:
        raise ValueError("at most 64 recipe ids are supported")
    validated = {}
    for name, recipe_id in recipe_ids.items():
        _name(name)
        if type(recipe_id) is not str or not recipe_id:
            raise ValueError(f"recipe id for {name!r} must be a non-empty string")
        validated[name] = recipe_id
    return validated


def _validated_previous_bundle(previous):
    if previous is None:
        return {}
    if not isinstance(previous, CompiledBundle):
        raise ValueError("previous must be a CompiledBundle or None")
    entries = previous._entries
    if len(entries) > _MAX_COMPILED_PACKAGES:
        raise ValueError("previous bundle has too many package artifacts")
    for name, entry in entries.items():
        if not isinstance(entry, CompiledEntry) or entry.name != name:
            raise ValueError("previous bundle contains an invalid artifact")
        if len(entry.reads) > _MAX_COMPILE_READS:
            raise ValueError("previous bundle artifact has too many reads")
    return dict(entries)


def _local_path(value, label):
    """Return ``value`` as a local filesystem path string."""
    try:
        path = os.fspath(value)
    except TypeError:
        raise ValueError(f"{label} must be a path string or path-like object") from None
    if type(path) is not str or not path:
        raise ValueError(f"{label} must be a path string or path-like object")
    return path


def _encode_entry(entry):
    name = entry.name.encode("ascii")
    recipe_id = entry.recipe_id.encode("utf-8")
    if (len(name) > 0xFFFF or len(recipe_id) > 0xFFFFFFFF
            or not 1 <= entry.version <= 0xFFFFFFFFFFFFFFFF):
        raise ValueError("compiled entry is not representable in the delivery format")
    out = bytearray()
    out += struct.pack(">H", len(name)) + name
    out += struct.pack(">Q", entry.version)
    out += struct.pack(">I", len(recipe_id)) + recipe_id
    out += struct.pack(">Q", len(entry.resource)) + entry.resource
    out += struct.pack(">Q", len(entry.data)) + entry.data
    out += struct.pack(">I", len(entry.reads))
    for dependency, value in entry.reads:
        encoded = dependency.encode("ascii")
        out += struct.pack(">H", len(encoded)) + encoded
        out += struct.pack(">Q", len(value)) + value
    return bytes(out)


def _encode_entries(magic, entries):
    """Serialize entries into a self-checking, path-free byte string."""
    body = bytearray(magic)
    ordered = sorted(entries, key=lambda entry: entry.name)
    body += struct.pack(">I", len(ordered))
    for entry in ordered:
        body += _encode_entry(entry)
    return bytes(body) + hashlib.sha256(body).digest()


class _PayloadCursor:
    __slots__ = ("data", "pos")

    def __init__(self, data, pos=0):
        self.data = data
        self.pos = pos

    def take(self, count):
        if count < 0 or self.pos + count > len(self.data):
            raise ValueError("delivery file is truncated")
        chunk = self.data[self.pos:self.pos + count]
        self.pos += count
        return chunk

    def u16(self):
        return struct.unpack(">H", self.take(2))[0]

    def u32(self):
        return struct.unpack(">I", self.take(4))[0]

    def u64(self):
        return struct.unpack(">Q", self.take(8))[0]


def _decode_entries(payload, magic):
    """Parse and fully validate a serialized entry sequence.

    Any structural damage — bad magic, truncation, trailing bytes, checksum
    mismatch, invalid fields, or over-limit content — is rejected with
    ``ValueError``.  The format never requires the receiver to deserialize
    Python objects or executable recipes.
    """
    if type(payload) is not bytes or len(payload) < len(magic) + 4 + 32:
        raise ValueError("not a recognizable delivery file")
    body, checksum = payload[:-32], payload[-32:]
    if body[:len(magic)] != magic:
        raise ValueError("not a recognizable delivery file")
    if hashlib.sha256(body).digest() != checksum:
        raise ValueError("delivery file checksum mismatch")
    cursor = _PayloadCursor(body, len(magic))
    count = cursor.u32()
    if count > _MAX_COMPILED_PACKAGES:
        raise ValueError("delivery file has too many package artifacts")
    entries = []
    total = 0
    for _ in range(count):
        entry = _decode_entry(cursor)
        total += len(entry.resource) + len(entry.data)
        for _dependency, value in entry.reads:
            total += len(value)
        if total > _MAX_DELIVERY_BYTES:
            raise ValueError("delivery file exceeds 8 MiB of recorded bytes")
        entries.append(entry)
    if cursor.pos != len(body):
        raise ValueError("delivery file has trailing bytes")
    return entries


def _decode_entry(cursor):
    name = cursor.take(cursor.u16()).decode("ascii")
    _name(name)
    version = cursor.u64()
    if version < 1:
        raise ValueError("delivery file holds an invalid version")
    recipe_id = cursor.take(cursor.u32()).decode("utf-8")
    if not recipe_id:
        raise ValueError("delivery file holds an empty recipe id")
    resource = cursor.take(cursor.u64())
    data = cursor.take(cursor.u64())
    read_count = cursor.u32()
    if read_count > _MAX_COMPILE_READS:
        raise ValueError("delivery file artifact has too many reads")
    reads = []
    for _ in range(read_count):
        dependency = cursor.take(cursor.u16()).decode("ascii")
        _name(dependency)
        reads.append((dependency, cursor.take(cursor.u64())))
    return CompiledEntry(name, version, recipe_id, resource, data, tuple(reads))


def _load_cache_entries(cache_dir):
    """Group every visible cache entry by package name.

    Only files committed under the entry suffix are considered; temporary
    files from in-flight publishers are ignored, so a reader never observes
    a partially written entry or a batch whose job has not delivered yet.
    A missing directory simply means an empty cache.
    """
    try:
        names = os.listdir(cache_dir)
    except FileNotFoundError:
        return {}
    candidates = {}
    for filename in sorted(names):
        if not filename.endswith(_CACHE_ENTRY_SUFFIX):
            continue
        path = os.path.join(cache_dir, filename)
        if not os.path.isfile(path):
            continue
        with open(path, "rb") as handle:
            payload = handle.read()
        for entry in _decode_entries(payload, _CACHE_MAGIC):
            candidates.setdefault(entry.name, []).append(entry)
    return {
        name: tuple(sorted(entries, key=_encode_entry))
        for name, entries in candidates.items()
    }


def _publish_cache_entries(cache_dir, entries):
    """Make computed entries visible to later jobs, never removing any.

    Each entry is written to a temporary file and atomically renamed to its
    content-addressed final name: concurrent readers see the complete entry
    or nothing, identical entries from overlapping jobs collapse to one file,
    and distinct entries can never clobber one another.
    """
    os.makedirs(cache_dir, exist_ok=True)
    for entry in entries:
        payload = _encode_entries(_CACHE_MAGIC, (entry,))
        digest = hashlib.sha256(payload).hexdigest()
        final = os.path.join(
            cache_dir,
            f"{entry.name}-{entry.version}-{digest}{_CACHE_ENTRY_SUFFIX}",
        )
        if os.path.exists(final):
            continue
        descriptor, temporary = tempfile.mkstemp(prefix=".publish-", dir=cache_dir)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
            os.rename(temporary, final)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise


def _commit_delivery_file(delivery_file, payload):
    """Atomically create the delivery file, refusing to overwrite it."""
    directory = os.path.dirname(delivery_file) or "."
    descriptor, temporary = tempfile.mkstemp(prefix=".delivery-", dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
        # A hard link fails with FileExistsError when the target is taken, so
        # a committed delivery file of another job is never replaced.
        os.link(temporary, delivery_file)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    os.unlink(temporary)


class _BuildContext:
    """Run one closure's recipes, memoizing each package at most once.

    ``state`` doubles as the cycle guard: a compiler is marked ``IN_PROGRESS``
    before it starts, so a read that re-enters it proves a real cycle of value
    obligations rather than merely a declared dependency loop.  ``memo`` maps a
    name to ``(final_bytes, reads)``; ``reads`` is the ordered sequence of
    ``(dependency_name, final_bytes)`` requests that produced it.
    ``previous_entries`` maps a name to a tuple of candidate artifacts, tried
    in order; candidates may come from one earlier bundle or from many
    delivered jobs in a shared cache.
    """

    IN_PROGRESS = object()

    def __init__(self, closure, recipes, previous_entries):
        self.closure = closure
        self.recipes = recipes
        self.previous_entries = previous_entries
        self.memo = {}
        self.state = {}
        self.stack = []
        self.reuse_stack = []

    def final(self, name):
        """Return ``(final_bytes, reads)`` for one closure package."""
        if name in self.state:
            if self.state[name] is self.IN_PROGRESS:
                cycle = self.stack[self.stack.index(name):] + [name]
                raise CompileCycle(
                    "recipes read each other in a cycle: " + " -> ".join(cycle),
                    cycle,
                )
            return self.memo[name]

        if name not in self.closure:
            raise CompileError(f"{name!r} is not in the resolved closure")
        release = self.closure[name]

        if name not in self.recipes:
            result = (release.resource, ())
            self.memo[name] = result
            self.state[name] = "done"
            return result

        recipe_id, build = self.recipes[name]
        candidates = self.previous_entries.get(name, ())
        if candidates and name not in self.reuse_stack:
            self.reuse_stack.append(name)
            try:
                for candidate in candidates:
                    if self.reusable(candidate, release, recipe_id):
                        result = (candidate.data, candidate.reads)
                        self.memo[name] = result
                        self.state[name] = "done"
                        return result
            finally:
                self.reuse_stack.pop()

        self.state[name] = self.IN_PROGRESS
        self.stack.append(name)
        try:
            result = self.run_recipe(release, build)
        finally:
            self.stack.pop()
            del self.state[name]
        self.memo[name] = result
        self.state[name] = "done"
        return result

    def reusable(self, entry, release, recipe_id):
        """Whether a previous artifact still matches the live build inputs.

        Only the previous run's *actual* reads are replayed, in order, and only
        until the first mismatch: once an earlier read yields a different
        value, the recipe would have taken a different branch, so the later
        old requests are no longer obligatory inputs and must not be evaluated
        (which could start a compiler the new build never needs).
        """
        if (entry.name != release.name or entry.version != release.version
                or entry.recipe_id != recipe_id or entry.resource != release.resource):
            return False
        direct = {need.name for need in release.dependencies}
        for name, value in entry.reads:
            if name not in direct:
                return False
            if self.state.get(name) is self.IN_PROGRESS:
                # The dependency is being computed further up the stack, so
                # its final bytes do not exist yet and the recorded value
                # cannot be verified: this candidate is not reusable.  If the
                # recipe genuinely reads the in-progress package, the real
                # read cycle surfaces with its true path.
                return False
            if self.final(name)[0] != value:
                return False
        return True

    def run_recipe(self, release, build):
        """Drive one builder to completion, enforcing read limits and direct deps."""
        direct = {need.name for need in release.dependencies}
        try:
            generator = build(release.resource)
        except (CompileError, CompileCycle):
            raise
        except Exception as exc:
            raise CompileError(
                f"recipe for {release.name!r} failed to start"
            ) from exc
        if (generator is None or not hasattr(generator, "__next__")
                or not hasattr(generator, "send")):
            raise CompileError(
                f"recipe for {release.name!r} did not return a generator"
            )

        reads = []
        sent = None
        started = False
        try:
            while True:
                try:
                    request = generator.send(sent) if started else next(generator)
                except StopIteration as stop:
                    result = stop.value
                    break
                started = True
                sent = None
                if type(request) is not str or request not in direct:
                    raise CompileError(
                        f"recipe for {release.name!r} requested non-direct "
                        f"dependency {request!r}"
                    )
                if len(reads) >= _MAX_COMPILE_READS:
                    raise CompileError(
                        f"recipe for {release.name!r} exceeded "
                        f"{_MAX_COMPILE_READS} reads"
                    )
                value = self.final(request)[0]
                reads.append((request, value))
                sent = value
        except (CompileError, CompileCycle):
            raise
        except Exception as exc:
            raise CompileError(
                f"recipe for {release.name!r} failed"
            ) from exc
        finally:
            try:
                generator.close()
            except Exception:
                pass

        if type(result) is not bytes:
            raise CompileError(
                f"recipe for {release.name!r} returned a non-bytes result"
            )
        return result, tuple(reads)


def _compile_closure(closure, recipes, previous_entries):
    context = _BuildContext(closure, recipes, previous_entries)
    compiled = {}
    for name in sorted(closure):
        if name not in recipes:
            continue
        recipe_id, _build = recipes[name]
        data, reads = context.final(name)
        compiled[name] = CompiledEntry(
            name,
            closure[name].version,
            recipe_id,
            closure[name].resource,
            data,
            reads,
        )
    return compiled


def _install_compiled_closure(resolved, ids, bundle):
    """Return ``name -> installed Release`` after verifying every artifact.

    Matching replays each artifact's recorded reads against the *live* final
    bytes: a dependency with a recipe id (and thus an artifact) contributes
    the artifact's bytes, while everything else contributes its raw resource.
    Nothing is published until all selected artifacts verify.
    """
    entries = bundle._entries
    done = {}
    pending = set()

    def final_bytes(name):
        if name in done:
            return done[name]
        if name in pending:
            raise CompiledMismatch("bundle artifacts form a read cycle")
        release = resolved[name]
        if name not in ids:
            done[name] = release.resource
            return done[name]

        entry = entries.get(name)
        if entry is None:
            raise CompiledMismatch(f"bundle has no artifact for {name!r}")
        recipe_id = ids[name]
        if (entry.name != name or entry.version != release.version
                or entry.recipe_id != recipe_id
                or entry.resource != release.resource):
            raise CompiledMismatch(
                f"bundle artifact for {name!r} does not match live materials"
            )
        direct = {need.name for need in release.dependencies}
        pending.add(name)
        try:
            for dependency, value in entry.reads:
                if dependency not in direct:
                    raise CompiledMismatch(
                        f"bundle artifact for {name!r} read a non-direct "
                        f"dependency {dependency!r}"
                    )
                if final_bytes(dependency) != value:
                    raise CompiledMismatch(
                        f"bundle artifact for {name!r} is stale: "
                        f"{dependency!r} yielded different bytes"
                    )
        finally:
            pending.discard(name)
        done[name] = entry.data
        return done[name]

    installed = {}
    for name in sorted(resolved):
        release = resolved[name]
        if name in ids:
            data = final_bytes(name)
            installed[name] = Release(
                release.name, release.version, data, release.dependencies
            )
        else:
            installed[name] = release
    return installed


class Runtime:
    """Publish only complete resource environments."""

    def __init__(self):
        self._installed = MappingProxyType({})

    def install(self, catalog, roots):
        resolved = catalog.resolve(roots)
        self._installed = resolved
        return self.versions()

    def install_admitted(self, catalog, required, plugins, *, force=()):
        host_needs, plugin_specs, force_ids = _validate_admission_arguments(
            catalog, required, plugins, force
        )
        planner = _AdmissionPlanner(catalog, host_needs, plugin_specs, force_ids)
        # Raises Conflict when the host and its forced plugins share no
        # closure; nothing has been published yet, so the active environment
        # stays untouched.
        main_mask = planner.optimize()
        main_enabled = planner.enabled_ids(main_mask)

        main_needs = list(host_needs)
        for position, plugin_id in enumerate(planner.ids):
            if main_mask & (1 << position):
                main_needs.extend(planner.needs[position])
        # Re-resolve from scratch so the installed bytes follow Catalog's own
        # version selection rather than any candidate seen during admission.
        resolved = catalog.resolve(tuple(main_needs))

        alternatives = {}
        main_set = set(main_enabled)
        for position, plugin_id in enumerate(planner.ids):
            if main_mask & (1 << position):
                continue
            # Each preview is independent: force the original force list plus
            # only this one losing plugin.
            preview = _AdmissionPlanner(
                catalog, host_needs, plugin_specs,
                tuple(force_ids) + (plugin_id,),
            )
            # The catalog never changes, so feasibility and component results
            # remain valid for every independent preview.
            preview._feasible_cache = planner._feasible_cache
            preview._solve_cache = planner._solve_cache
            try:
                preview_mask = preview.optimize()
            except Conflict:
                alternatives[plugin_id] = None
                continue
            preview_enabled = preview.enabled_ids(preview_mask)
            preview_set = set(preview_enabled)
            alternatives[plugin_id] = {
                "start": tuple(sorted(preview_set - main_set)),
                "stop": tuple(sorted(main_set - preview_set)),
            }

        # Publish only once the main closure and every preview are prepared.
        self._installed = resolved
        return {
            "enabled": main_enabled,
            "versions": {name: release.version
                         for name, release in sorted(resolved.items())},
            "alternatives": alternatives,
        }

    def install_from_volumes(self, volumes, roots):
        if not isinstance(volumes, Mapping):
            raise ValueError("volumes must be a mapping of volume names to releases")
        if len(volumes) > 3:
            raise ValueError("at most three volumes are supported")
        for volume_name in volumes:
            _name(volume_name)
        if not isinstance(roots, Sequence) or isinstance(roots, (str, bytes)):
            raise ValueError("roots must be a sequence of needs")
        if not all(isinstance(need, Need) for need in roots):
            raise ValueError("roots must contain Need constraints")

        # Merge identical copies first; any coordinate whose copies disagree on
        # resource bytes or dependency declarations rejects the whole load.
        merged = {}
        for volume_name in sorted(volumes):
            releases = volumes[volume_name]
            if not isinstance(releases, tuple):
                raise ValueError("each volume must hold a tuple of releases")
            seen_on_volume = set()
            for release in releases:
                if not isinstance(release, Release):
                    raise ValueError("volumes may only contain Release entries")
                coordinate = (release.name, release.version)
                if coordinate in seen_on_volume:
                    raise ValueError(f"duplicate release on a volume: {coordinate}")
                seen_on_volume.add(coordinate)
                previous = merged.get(coordinate)
                if previous is not None and (
                        previous.resource != release.resource
                        or previous.dependencies != release.dependencies):
                    raise ValueError(
                        f"inconsistent copies of {release.name} {release.version} "
                        "across volumes"
                    )
                merged.setdefault(coordinate, release)

        catalog = Catalog(merged.values())
        resolved = catalog.resolve(tuple(roots))
        self._installed = resolved
        return self.versions()

    def install_compiled(self, catalog, roots, recipe_ids, bundle):
        """Install a live closure whose recipe packages come from a build bundle.

        The live catalog still resolves the full closure on its own.  Every
        selected package that has a recipe id must have a bundle entry whose
        previous reads still match the live materials; otherwise nothing is
        published and ``CompiledMismatch`` is raised.  Packages without a
        recipe id keep their live raw resource.
        """
        ids = _validate_recipe_ids(recipe_ids)
        if not isinstance(bundle, CompiledBundle):
            raise ValueError("bundle must be a CompiledBundle")
        resolved = catalog.resolve(roots)

        # Verify the entire closure and every required artifact before
        # publishing; any mismatch leaves the active environment untouched.
        installed = _install_compiled_closure(resolved, ids, bundle)
        self._installed = MappingProxyType(
            {name: installed[name] for name in sorted(installed)}
        )
        return self.versions()

    def install_compiled_file(self, catalog, roots, recipe_ids, delivery_file):
        """Install a live closure from a self-contained delivery file.

        The file carries only compiled artifacts — no cache directory, no
        compiler, no paths — so it can be copied and renamed on its own.  The
        live catalog still resolves the full closure on its own, and every
        artifact must satisfy the same verification contract as
        ``install_compiled``: versions, raw bytes, recipe ids, and recorded
        reads must match the live materials, with no version downgrade and no
        fallback to raw resources.  A readable but structurally damaged file
        is rejected with ``ValueError``; media failures surface as
        ``OSError``.  No failure changes the active environment.
        """
        ids = _validate_recipe_ids(recipe_ids)
        path = _local_path(delivery_file, "delivery_file")
        with open(path, "rb") as handle:
            payload = handle.read()
        entries = _decode_entries(payload, _DELIVERY_MAGIC)
        artifacts = {}
        for entry in entries:
            if entry.name in artifacts:
                raise ValueError(f"duplicate artifact for {entry.name!r}")
            artifacts[entry.name] = entry
        return self.install_compiled(catalog, roots, ids, CompiledBundle(artifacts))

    def read(self, package):
        return self._installed[package].resource

    def versions(self):
        return {name: release.version for name, release in sorted(self._installed.items())}

    def open_fanout(
        self,
        package,
        consumers,
        *,
        block_count,
        pull,
        hot_blocks,
        replay=None,
        spill=None,
        spill_blocks=0,
    ):
        # Validate configuration independently of the active environment so
        # malformed options consistently raise ValueError.
        _validate_fanout_arguments(
            consumers, block_count, pull, hot_blocks, replay, spill, spill_blocks
        )
        # Bind the exact Release object currently active.  Later installs only
        # replace Runtime._installed and never mutate this object/session.
        release = self._installed[package]
        return FanoutSession(
            release,
            consumers,
            block_count=block_count,
            pull=pull,
            hot_blocks=hot_blocks,
            replay=replay,
            spill=spill,
            spill_blocks=spill_blocks,
        )

    def plan_migration(self, catalog, before, after, *, byte_limit, batch_limit):
        root_names = _validate_migration_arguments(
            catalog, before, after, byte_limit, batch_limit
        )
        coordinates = _catalog_coordinates(catalog)
        initial_closure = _validated_active_closure(self, before, coordinates)

        initial_bytes = sum(len(release.resource) for release in initial_closure.values())
        if initial_bytes > byte_limit:
            raise Conflict("active closure exceeds the byte limit")

        changed_names = tuple(
            name for name in root_names if before[name] != after[name]
        )
        if not changed_names:
            return MigrationPlan(self, ())

        changed_index = {name: i for i, name in enumerate(changed_names)}
        changed_count = len(changed_names)
        full_mask = (1 << changed_count) - 1

        closures_by_mask = {}
        for mask in range(1 << changed_count):
            needs = []
            for name in root_names:
                if name in changed_index and (mask & (1 << changed_index[name])):
                    version = after[name]
                else:
                    version = before[name]
                needs.append(Need(name, version, version + 1))
            closures_by_mask[mask] = _enumerate_closures(catalog, tuple(needs))

        def next_additions(mask):
            remaining = [i for i in range(changed_count) if not (mask & (1 << i))]
            maximum = min(batch_limit, len(remaining))
            additions = []
            # Larger batches first is only a deterministic search preference;
            # correctness comes from trying every subset and closure.
            for size in range(maximum, 0, -1):
                for indexes in combinations(remaining, size):
                    add_mask = 0
                    roots = []
                    for i in indexes:
                        add_mask |= 1 << i
                        roots.append(changed_names[i])
                    additions.append((add_mask, tuple(roots)))
            return additions

        failed_states = set()

        def search(mask, current):
            if mask == full_mask:
                return []

            state = (mask, _closure_key(current))
            if state in failed_states:
                return None

            for add_mask, roots in next_additions(mask):
                next_mask = mask | add_mask
                for target in closures_by_mask[next_mask]:
                    peak_bytes = _peak_bytes(current, target)
                    if peak_bytes > byte_limit:
                        continue

                    tail = search(next_mask, target)
                    if tail is not None:
                        record = {
                            "roots": roots,
                            "start": current,
                            "target": target,
                            "peak_bytes": peak_bytes,
                        }
                        return [record] + tail

            failed_states.add(state)
            return None

        route = search(0, initial_closure)
        if route is None:
            raise Conflict("no migration route satisfies batch and byte limits")

        steps = []
        for record in route:
            target = record["target"]
            versions = MappingProxyType(
                {name: release.version for name, release in sorted(target.items())}
            )
            steps.append(
                MigrationStep(
                    record["roots"],
                    versions,
                    record["peak_bytes"],
                    record["start"],
                    target,
                )
            )

        return MigrationPlan(self, steps)
