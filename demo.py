from packages import Catalog, Conflict, Need, Release, Runtime


def run():
    catalog = Catalog([
        Release("renderer", 2, b"render-v2", (Need("font", 2),)),
        Release("renderer", 1, b"render-v1", (Need("font", 1, 2),)),
        Release("legacy", 1, b"legacy-v1", (Need("font", 1, 2),)),
        Release("font", 2, b"font-modern"), Release("font", 1, b"font-legacy"),
    ])
    runtime = Runtime()
    before = runtime.install(catalog, [Need("renderer")])
    shared = runtime.install(catalog, [Need("renderer"), Need("legacy")])
    try:
        runtime.install(catalog, [Need("renderer", 2), Need("legacy")])
    except Conflict:
        assert runtime.versions() == shared
    else:
        raise AssertionError("conflicting installation unexpectedly changed the environment")
    return before, shared, runtime.read("font")


if __name__ == "__main__":
    before, shared, resource = run()
    print("standalone:", before)
    print("shared:", shared)
    print("after refused install:", resource)
