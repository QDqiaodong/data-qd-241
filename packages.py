"""Resolve a local catalog, then switch a runtime's resource environment."""
from dataclasses import dataclass
from types import MappingProxyType


class Conflict(ValueError):
    """No single version per package satisfies the dependency closure."""


def _name(value):
    if type(value) is not str or not value or not value.isascii() or not all(
            c.isalnum() or c in "-_" for c in value):
        raise ValueError("invalid package name")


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
