"""Resolve a local catalog, then switch a runtime's resource environment."""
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


_MIB = 1024 * 1024
_MAX_TOP_LEVEL = 4
_MAX_CATALOG_NAMES = 8
_MAX_RELEASES_PER_NAME = 3
_MAX_RESOURCE_BYTES = _MIB


def _name(value):
    if type(value) is not str or not value or not value.isascii() or not all(
            c.isalnum() or c in "-_" for c in value):
        raise ValueError("invalid package name")


def _positive_int(value):
    return type(value) is int and value > 0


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


class Runtime:
    """Publish only complete resource environments."""

    def __init__(self):
        self._installed = MappingProxyType({})

    def install(self, catalog, roots):
        resolved = catalog.resolve(roots)
        self._installed = resolved
        return self.versions()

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

    def read(self, package):
        return self._installed[package].resource

    def versions(self):
        return {name: release.version for name, release in sorted(self._installed.items())}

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
