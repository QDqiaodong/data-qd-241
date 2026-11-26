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
