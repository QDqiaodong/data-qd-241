# data-qd-241 · 本地依赖解析与资源环境

多个组件共享一个运行环境，每个包名只能安装一个版本。`Catalog.resolve(roots)`
解析完整依赖闭包，按未解包名字典顺序、版本从高到低尝试，冲突时回退；空根产生空环境。
`Runtime.install` 只在完整解出现后切换新环境，`read(package)` 返回实际安装的
资源字节。无解抛出 `Conflict`，不改变已安装环境；依赖环仅表示共同存在，不执行脚本。

Python 3.9+，仅标准库。面向小型可信本地目录数据，版本为正整数，约束为半开区间。
不解析系统包、不下载包、不执行包内容；单线程、内存态，不承诺全局最新或最小升级成本。

```sh
python3 -m unittest -v
python3 demo.py
```

自制样例中单独安装 renderer 选择版本 2；加入 legacy 后共同依赖降到 font 1。
强装 renderer 2 被拒，实际读取仍是 `b'font-legacy'`。

## 分批离线迁移

`Runtime.plan_migration(catalog, before, after, byte_limit=..., batch_limit=...)`
只规划路线，不载入新资源或改变运行环境。返回的 `plan.steps` 是只读序列；
每步包含字典序的 `roots`、不可修改的完整 `versions` 和切换前后闭包并集的
`peak_bytes`。`plan.apply_next(load=None)` 原子执行一批；全部完成后再调用返回
`None`。若活动闭包已被另一次安装改动，抛出 `StaleMigration`；加载字节错误或
加载器异常被包装为 `MigrationLoadError`，可在修复介质后重试同一批。

下面两个窗口都从 a1、b1 升到 a2、b2：

```python
from packages import Catalog, Conflict, MigrationLoadError, Need, Release, Runtime

catalog = Catalog([
    Release("a", 1, b"a1-res", (Need("d", 1, 2),)),       # 6 bytes, d1
    Release("a", 2, b"aa", (Need("d", 1, 3), Need("x", 1, 3))),
    Release("b", 1, b"bb", (Need("d", 1, 2),)),           # requires d1
    Release("b", 2, b"b2-res", (Need("d", 2, 3), Need("x", 1, 2))),
    Release("d", 1, b"d1"), Release("d", 2, b"DDDD"),
    Release("x", 1, b"x"),  Release("x", 2, b"xxxxx"),
])
before, after = {"a": 1, "b": 1}, {"a": 2, "b": 2}

# 窗口一：额度 17、每批最多 2 个组件。额度迫使 a 先走，并选择 x1。
runtime = Runtime()
runtime.install(catalog, [Need("a", 1, 2), Need("b", 1, 2)])
plan = runtime.plan_migration(catalog, before, after, byte_limit=17, batch_limit=2)
[(step.roots, step.peak_bytes) for step in plan.steps]
# [(('a',), 13), (('b',), 17)]

plan.apply_next()  # 从目录读取 a2、x1；此后实际可读 a2、b1、d1、x1

media = {
    ("b", 2): b"b2-res", ("d", 2): b"DDDD",
    # a2/x1 已在活动闭包中，重试不会再被索取
}
fixed = False
def load(name, version):
    if (name, version) == ("b", 2) and not fixed:
        raise OSError("media unavailable")
    return media[name, version]

try:
    plan.apply_next(load=load)
except MigrationLoadError:
    runtime.versions()  # 仍是 {'a': 2, 'b': 1, 'd': 1, 'x': 1}
fixed = True
plan.apply_next(load=load)  # 重试 b2、d2，然后读到 a2、b2、d2、x1

# 窗口二：a2 只允许 d2。中间的 a-only 或 b-only 闭包都不合法，必须同批切换。
tight_catalog = Catalog([
    Release("a", 1, b"a1-res", (Need("d", 1, 2),)),
    Release("a", 2, b"aa", (Need("d", 2, 3), Need("x", 1, 3))),
    Release("b", 1, b"bb", (Need("d", 1, 2),)),
    Release("b", 2, b"b2-res", (Need("d", 2, 3), Need("x", 1, 2))),
    Release("d", 1, b"d1"), Release("d", 2, b"DDDD"),
    Release("x", 1, b"x"), Release("x", 2, b"xxxxx"),
])
runtime2 = Runtime()
runtime2.install(tight_catalog, [Need("a", 1, 2), Need("b", 1, 2)])
try:
    runtime2.plan_migration(tight_catalog, before, after, byte_limit=23, batch_limit=1)
except Conflict:
    pass  # 分批会让 a1/b1 与 d1/d2 冲突，无路线
try:
    runtime2.plan_migration(tight_catalog, before, after, byte_limit=22, batch_limit=2)
except Conflict:
    pass  # 同批峰值为 23，额度 22 不足

joint = runtime2.plan_migration(
    tight_catalog, before, after, byte_limit=23, batch_limit=2
)
joint.steps[0].roots       # ('a', 'b')
joint.steps[0].peak_bytes  # 23
joint.apply_next()
```
