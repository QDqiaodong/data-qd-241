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

## 快慢插件共享有界 Fan-out

两个插件可以用不同消费者标识打开同一个已安装包。会话只在 `read_next` 读到前沿时
调用一次 `pull(release, index)`，不会预读；打开时绑定当前活动的 `Release`，之后
同包同版本但资源不同的安装不会改变旧会话收到的发行版。

```python
from packages import Catalog, Need, Release, Runtime

runtime = Runtime()
runtime.install(
    Catalog([Release("renderer", 1, b"installed-resource")]),
    [Need("renderer", 1, 2)],
)
blocks = [b"block-0", b"block-1", b"block-2", b"block-3"]

def pull(release, index):
    print("pull", release.name, release.version, index)
    return blocks[index]

def replay(release, index):
    # 仅当解码源能回到任意已拉取块、并返回相同字节时提供。
    return blocks[index]

fanout = runtime.open_fanout(
    "renderer",
    ("fast-plugin", "slow-plugin"),
    block_count=len(blocks),
    pull=pull,
    hot_blocks=1,
    replay=replay,       # 可回读的源让快插件不必等待慢插件
)

for index in range(len(blocks)):
    assert fanout.read_next("fast-plugin") == blocks[index]

# 此时 Runtime 即使安装同版本、不同字节的 renderer，慢插件仍读完旧 Release。
for index in range(len(blocks)):
    assert fanout.read_next("slow-plugin") == blocks[index]

fanout.close("fast-plugin")
fanout.close("slow-plugin")
```

如果源是一次性、不能回到旧位置：

- 能安全重取旧块时提供 `replay`。驻留槽中的落后块可被淘汰，慢消费者读取时再用
  绑定的旧 `Release` 回放；因此暂存写入失败也不会阻塞本次交付。
- 不能重放、但有会话专用本地后端时提供 `spill` 和 `spill_blocks`。后端实现
  `put(index, data)`、`get(index)`、`drop(index)`；运行时保证其后端块数不超过
  `spill_blocks`，并在所有消费者不再需要该块时调用 `drop`。必要写入失败且没有
  其他保留路径时抛 `FanoutSpillError`，修复后端后重试同一个 `read_next` 即可。
- 两者都没有时，把 `hot_blocks` 设为能覆盖最快/最慢消费者差距的槽数。槽位不足会在
  拉取新块前抛 `FanoutBlocked`；让慢消费者读掉一块或调用 `close` 释放槽位后，重试
  同一个 `read_next`。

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

## 三卷离线恢复包

`Catalog.prepare_recovery_bundle(existing, profiles, *, volume_limits, extra_limit)`
在本地目录内把发行版整份分装到三卷。`existing` 给出每卷已有的 `(name, version)`
坐标（原样保留、不可移动），`profiles` 是若干份互不合并求解的根配方；返回卷名到
`Release` 元组的字典，元组自带依赖声明与资源字节，可脱离原目录单独交付。分装保证
三卷齐备与任意一卷缺席时，剩余两卷的并集都能为每份配方解出完整闭包。补写只按新增
副本的资源字节计费，已有副本只占卷容量；无合法分装时抛 `Conflict`，且不改动目录与入参。

工位端 `Runtime.install_from_volumes(volumes, roots)` 只以到场卷为来源：同坐标内容
一致的副本合并，资源字节或依赖声明不一致则整次拒绝（`ValueError`）。闭包完整解析成功
后才替换活动环境，无解抛 `Conflict`；两类失败都保留调用前的活动版本与字节。

下面的演练中 renderer 1/2 各 2 字节，codec 1/2/3 分别为 4/5/1 字节，tables 1 为 1 字节。
renderer 1 允许 codec 1 或 2，renderer 2 只要 codec 3；codec 1 与 tables 1 互相精确依赖。
A 卷已有 renderer 1、codec 1、tables 1，B 卷已有 renderer 2、codec 2，C 卷已有 codec 3，
容量上限分别为 10、9、6 字节。

```python
from packages import Catalog, Conflict, Need, Release, Runtime

catalog = Catalog([
    Release("renderer", 1, b"r1", (Need("codec", 1, 3),)),
    Release("renderer", 2, b"r2", (Need("codec", 3, 4),)),
    Release("codec", 1, b"c1x1", (Need("tables", 1, 2),)),
    Release("codec", 2, b"c2xxx", ()),
    Release("codec", 3, b"3", ()),
    Release("tables", 1, b"t", (Need("codec", 1, 2),)),
])
existing = {
    "a": [("renderer", 1), ("codec", 1), ("tables", 1)],
    "b": [("renderer", 2), ("codec", 2)],
    "c": [("codec", 3)],
}
profiles = [[Need("renderer", 1, 2)], [Need("renderer", 2, 3)]]
limits = {"a": 10, "b": 9, "c": 6}

# 五字节补写：新增 codec3 到 A、renderer2 到 A、renderer1 到 B（1+2+2）。
bundle = catalog.prepare_recovery_bundle(
    existing, profiles, volume_limits=limits, extra_limit=5
)
try:
    catalog.prepare_recovery_bundle(
        existing, profiles, volume_limits=limits, extra_limit=4
    )
except Conflict:
    pass  # 四字节无法覆盖任意一卷缺席

def field(missing):
    return {v: rels for v, rels in bundle.items() if v != missing}

# 三卷齐备：renderer 1 选 codec 2。
runtime = Runtime()
runtime.install_from_volumes(field(None), [Need("renderer", 1, 2)])
runtime.read("codec")   # b'c2xxx'

# 只拿掉 B 卷：renderer 1 改走 codec 1，并能读到环上的 tables 1。
runtime = Runtime()
runtime.install_from_volumes(field("b"), [Need("renderer", 1, 2)])
runtime.read("codec")   # b'c1x1'
runtime.read("tables")  # b't'

# 同一少卷条件下 renderer 2 仍读到 codec 3。
runtime = Runtime()
runtime.install_from_volumes(field("b"), [Need("renderer", 2, 3)])
runtime.read("codec")   # b'3'

# 补写额度提到十字节后，可额外把 codec 2 镜像到 C 卷；B 卷缺席时 renderer 1
# 依旧选中 codec 2（C 卷容量 1+5=6，未超上限）。
codec2 = next(r for r in bundle["b"] if (r.name, r.version) == ("codec", 2))
redundant = dict(bundle)
redundant["c"] = bundle["c"] + (codec2,)
runtime = Runtime()
runtime.install_from_volumes(
    {"a": redundant["a"], "c": redundant["c"]}, [Need("renderer", 1, 2)]
)
runtime.read("codec")   # b'c2xxx'
```

## 按优先级接纳可选插件与强开预演

`Runtime.install_admitted(catalog, required, plugins, *, force=())` 在同一份资源
环境里决定哪些可选插件可以启动。`plugins` 把插件 ID 映射到 `(优先级, 约束序列)`，
数值越小越重要；一组插件只有在宿主与组内所有插件的约束能解出**同一份完整闭包**时
才可启动，插件整体加入或落选，落选者不注入任何约束。接纳先依次最大化优先级 0、1、…
的启动数量，数量向量相同时取插件 ID 字典序最小的一组，与映射的录入次序无关。

返回 `{"enabled", "versions", "alternatives"}`：`enabled` 是按 ID 排序的获选集合，
`versions` 是实际安装闭包的完整版本映射（资源字节由一次独立的 `Catalog.resolve`
决定，而不是搜索中碰到的任意可行版本），`alternatives` 为每个落选插件给出强开预演。
预演只在原 `force` 上额外强制该插件、用同一规则重新决策；可行时给出相对主结果的
`start`/`stop` 名单，无解时为 `None`。**预演绝不挂载资源**，只有主结果与全部预演
都准备好后才发布环境，`read` 与 `versions` 始终对应已发布的主结果。

```python
from packages import Catalog, Need, Release, Runtime

catalog = Catalog([
    Release("gate", 1, b"gate1"), Release("gate", 2, b"gate2"),
    Release("codec", 1, b"codec1"), Release("codec", 2, b"codec2"),
    Release("mux", 1, b"mux1"), Release("mux", 2, b"mux2"),
    Release("worker", 1, b"worker", (Need("codec", 2, 3),)),
])
plugins = {
    # one 需要 worker（连带 codec2）与 mux1；two/three 只要 codec1。
    "one": (4, (Need("worker"), Need("mux", 1, 2))),
    "two": (4, (Need("codec", 1, 2),)),
    "three": (4, (Need("codec", 1, 2),)),
    "four": (7, (Need("mux", 2, 3),)),
    "locked": (0, (Need("gate", 2, 3),)),   # 与宿主 gate1 互斥
}
runtime = Runtime()
result = runtime.install_admitted(catalog, (Need("gate", 1, 2),), plugins)

result["enabled"]      # ('four', 'three', 'two')
runtime.read("mux")    # b'mux2'：实际发布的是主结果闭包
result["alternatives"]["one"]
# {'start': ('one',), 'stop': ('four', 'three', 'two')}
result["alternatives"]["locked"]   # None：即使停掉其他插件也无解

# 预演之后环境没有任何变化：mux 仍是主结果选中的 mux2。
runtime.read("mux")    # b'mux2'

# 维护者按预演真正强开 one，才会切换到预演指向的名单与闭包。
forced = runtime.install_admitted(
    catalog, (Need("gate", 1, 2),), plugins, force=("one",)
)
forced["enabled"]      # ('one',)
runtime.read("mux")    # b'mux1'
runtime.read("codec")  # b'codec2'
runtime.read("worker") # b'worker'

# 强开一个与宿主无共同解的插件会抛 Conflict，已发布环境原样保留。
versions_before = runtime.versions()
try:
    runtime.install_admitted(
        catalog, (Need("gate", 1, 2),), plugins, force=("one", "locked")
    )
except Conflict:
    pass
assert runtime.versions() == versions_before
```

## 构建工位产出派生资源，现场免编译装载

图集、着色器表等派生字节只在离线工位生成，现场进程没有编译器。
`Catalog.compile_resources(roots, recipes, previous=None)` 先按现有规则解出完整闭包，
只编译闭包中登记了配方的包；未登记或未选中的包最终字节就是原始资源。

`recipes` 把包名映射到 `(recipe_id, build)`。`build(raw)` 接收该发行版的原始字节，
返回一个生成器：`yield` 一个**直接依赖**包名，库送回该包的最终字节（有配方即派生
结果，否则原始字节），生成器最后 `return bytes`。配方可以重复读取、按已读内容改变
后续读取对象；每次构建同包至多启动一次编译器，每次执行最多 32 次读取，第 33 次抛
`CompileError` 且不返回半成品。真实互相取值形成环时抛 `CompileCycle`，`path`
给出首尾同名的实际读取环。编译器抛错、返回非字节、请求非直接依赖同样抛 `CompileError`。

返回的 `CompiledBundle` 可脱离原目录单独交付，`read(package)` 读取编译字节（未编译
的名字抛 `KeyError`）。把它作为下次构建的 `previous` 时，仅当同包名、同版本、同原始
字节、同配方 ID，且**上次实际读取**的每个依赖现在仍是直接依赖并给出相同最终字节，
才复用而不调用编译器；核对的是上一次的真实读取，而不是整张声明图或依赖版本。

```python
from packages import Catalog, Need, Release, Runtime

def build_a(raw):
    mode = yield "mode"
    if mode == b"L":
        return (yield "b")
    return b"tile"

def build_b(raw):
    mode = yield "mode"
    if mode == b"R":
        return (yield "a") + b"/b"
    return b"tile"

def build_c(raw):
    return b"C:" + (yield "a")

recipes = {"a": ("a-v1", build_a), "b": ("b-v1", build_b),
           "c": ("c-v1", build_c)}
recipe_ids = {"a": "a-v1", "b": "b-v1", "c": "c-v1"}

def catalog(mode, extra=b"extra"):
    return Catalog([
        Release("a", 1, b"a-raw", (Need("mode"), Need("b"))),
        Release("b", 1, b"b-raw", (Need("mode"), Need("a"))),
        Release("c", 1, b"c-raw", (Need("a"), Need("extra"))),
        Release("mode", 1, mode), Release("extra", 1, extra),
    ])

station = catalog(b"L").compile_resources([Need("c")], recipes)
station.read("c")   # b'C:tile'

# 只改一个从未被读取的原料：仍可复用旧产物装载，读到新 extra、原派生 c。
runtime = Runtime()
runtime.install_compiled(
    catalog(b"L", b"extra-2"), [Need("c")], recipe_ids, station,
)
runtime.read("c")       # b'C:tile'
runtime.read("extra")   # b'extra-2'

# 实际读取方向改变（mode 改成 R）后旧产物已陈旧，现场拒绝且不改动活动环境；
# 换成现场目录重建的 R 产物即可启动。
stale = catalog(b"R", b"extra-2")
try:
    runtime.install_compiled(stale, [Need("c")], recipe_ids, station)
except CompiledMismatch:
    pass   # 活动 c、mode 仍是 L 环境，未被替换
fresh = stale.compile_resources([Need("c")], recipes, previous=station)
runtime.install_compiled(stale, [Need("c")], recipe_ids, fresh)
runtime.read("b")       # b'tile/b'
```

`Runtime.install_compiled(catalog, roots, recipe_ids, bundle)` 只接收包名到配方 ID
的映射，不需要编译器。现场仍从自己的目录正常解析完整闭包，不因产物回退版本；闭包中
每个登记了配方的包都必须有满足上述复用条件的产物，任一缺失或不匹配抛
`CompiledMismatch`，并保留先前的活动版本与字节。没有配方的包使用现场原始资源，
产物中未被选用的条目不进入活动环境；普通 `install` 不会自动采用编译产物。

**何时更换配方 ID**：每当编译器的行为改变——即相同的原始字节与逐次读入会产出不同
结果，或会改变它的读取序列——就必须换一个 `recipe_id`。否则旧产物会被当成仍然有效的
缓存继续复用。仅修改被读取资源的原始字节、或调整声明依赖却未改变实际读取时无需换 ID，
构建会自行按真实读取重新判断复用。两个入口的配方映射各最多登记 64 个包（未选中的也
计数），非法结构、空 ID 或非回调抛 `ValueError`，且不调用编译器、不替换活动环境。

## 共用构建缓存与可带走的交付文件

多个工位可以共用一个本地缓存目录并行出包。
`Catalog.compile_cached(roots, recipes, *, cache_dir, delivery_file)` 的解析、配方执行、
读取上限与异常契约与 `compile_resources` 一致，只是复用来源换成缓存目录中**已成功交付**
的条目：同名、同版本、同配方 ID、同原始字节，且逐次实际读入仍得到相同最终字节才命中；
同一条目的不同输入历史可并存，一次构建可分别命中不同旧作业留下的条目。本次新算的条目
只在交付文件落盘后才对后续作业可见——失败或中途终止的作业既不留交付文件，也不把算了
一半的条目写进缓存；一个工位停在配方回调里时，别的工位照常完成构建与交付。交付目标
已存在时抛 `FileExistsError`，绝不覆盖别的作业的成果。

交付文件是自足的：只记录本次所选配方的原始字节、派生字节与逐次读入（合计最多 8 MiB，
越界抛 `ValueError` 且不发布该批），不含任何路径，也不要求接收端反序列化 Python 对象
或可执行配方，复制单个文件并改名后仍可直接装载。现场用
`Runtime.install_compiled_file(catalog, roots, recipe_ids, delivery_file)` 装载，核对契约
与 `install_compiled` 完全一致；可读而结构损坏的文件抛 `ValueError`，闭包不匹配仍抛
`CompiledMismatch`，失败都不改变活动环境。

```python
import shutil
from packages import Catalog, Need, Release, Runtime

def catalog(mode):
    return Catalog([
        Release("tile", 1, b"tile-raw", (Need("mode"),)),
        Release("mode", 1, mode),
    ])

def build_tile(raw):
    mode = yield "mode"
    return b"T:" + mode

recipes = {"tile": ("tile-1", build_tile)}
recipe_ids = {"tile": "tile-1"}

# 工位：共用缓存目录 + 本作业自己的交付文件（已存在则拒绝覆盖）。
bundle = catalog(b"matte").compile_cached(
    [Need("tile")], recipes,
    cache_dir="/tmp/shared-cache", delivery_file="/tmp/out/delivery.qd",
)
bundle.read("tile")   # b'T:matte'；条目同时进入共享缓存供后续作业命中

# 交付文件可单独复制、改名带走。
shutil.copyfile("/tmp/out/delivery.qd", "/tmp/field/pack-copy.bin")

# 现场：没有缓存、没有配方，只用自己的目录与交付文件装载。
runtime = Runtime()
runtime.install_compiled_file(
    catalog(b"matte"), [Need("tile")], recipe_ids, "/tmp/field/pack-copy.bin",
)
runtime.read("tile")  # b'T:matte'
```


