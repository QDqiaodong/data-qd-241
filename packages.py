"""Resolve a local catalog, then switch a runtime's resource environment."""
from collections.abc import Mapping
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
