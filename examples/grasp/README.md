# Grasp · 用本地 wheel 复现抓取分支升级

Run the blocks in order in one Bash session from the source root with RVE and Python 3.12 on PATH. Three local wheels simulate an SDK upgrade. The tree plan exits with code 3 because `legacy` requires SDK 1.x. Upgrade the compatible branches, then roll back `modern` to 1.0.

示例用三个微型 wheel 演示兼容性冲突。`camera-sdk` 有 1.0 和 2.0 两版，`old-grasp` 1.0 要求 `camera-sdk<2`。包只提供版本字符串和依赖元数据。

先准备可调用的 `rve` 与 CPython 3.12。从源码根目录开始，在同一个 Bash 中依次执行以下命令。

```bash
repo=$PWD
demo=$(mktemp -d)
target_python=$(command -v python3.12)
cd "$demo"
rve init --main vision --python 3.12
cp "$repo/examples/grasp/rve.toml" .

"$target_python" - "$repo" <<'PY'
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "tests"))
from wheelhouse import make_wheel

folder = Path("wheelhouse")
make_wheel(folder, "camera-sdk", "1.0")
make_wheel(folder, "camera-sdk", "2.0")
make_wheel(folder, "old-grasp", "1.0", ("camera-sdk<2",))
Path(".rve").mkdir(exist_ok=True)
Path(".rve/local.toml").write_text(
    f'[python]\n"3.12" = {json.dumps(sys.executable)}\n'
    '[source]\nid = "grasp-demo"\nkind = "wheelhouse"\nlocation = "wheelhouse"\n'
)
PY

rve --version
rve sync --yes --json > baseline.json
rve snapshot vision baseline
rve snapshot modern before-upgrade
```

在继续升级前，可把首批锁和制品复制到只有项目锁的新目录。这里用临时用户目录模拟空制品库。

```bash
share=$(mktemp -d)
mkdir -m 700 "$share/project" "$share/home"
cp -r rve.toml rve-locks "$share/project/"
rve cache export --locked "$share/wheels"
(
    cd "$share/project" || exit
    export HOME="$share/home"
    rve sync --locked --offline --wheelhouse "$share/wheels"
    rve run vision -- python -c 'from camera_sdk import __version__; print(__version__)'
)
```

给 `paper` 固定旧父版本，并单独发布该节点。`publish` 函数从 JSON 读取计划 ID，方便重复执行后续命令。

```bash
plan_id() {
    "$target_python" -c 'import json,sys; print(json.load(sys.stdin)["data"]["id"])'
}
publish() {
    rve plan "$1" --json > "$1-plan.json" || return
    rve apply "$(plan_id < "$1-plan.json")" --json > "$1-apply.json"
}
version_in() {
    rve run "$1" -- python -c 'from camera_sdk import __version__; print(__version__)'
}

sed -i '/^\[env.paper\]$/{n;s/"vision"/"vision@baseline"/;}' rve.toml
publish paper
rve snapshot paper frozen
version_in paper@frozen
```

只改 `vision` 的公共声明。整树预览应返回 3，`blocked.json` 给出受影响节点和求解诊断。

```bash
sed -i '/^\[env.vision\]$/,/^$/s/camera-sdk==1\.0/camera-sdk==2.0/' rve.toml
rve plan vision --tree --json > blocked.json || test "$?" -eq 3
cat blocked.json
```

| 节点 | 整树预览 | 处理结果 |
| --- | --- | --- |
| `vision` | `BUILD` | 单独发布 2.0 |
| `modern` | `BUILD` | 跟随已发布的 `vision`，单独发布 2.0 |
| `legacy` | `BLOCKED` | `old-grasp` 要求 `<2`，继续运行 1.0 |
| `stable` | `RELINK` | 保留重写的 1.0，复用原安装前缀 |
| `paper` | `PINNED` | 继续使用 `vision@baseline` |
| `other` | 范围外 | 独立环境继续运行 1.0 |

定位失败时先看 `blocked.json` 的 `issues[].node`，再在消息中找 `old-grasp` 对 `camera-sdk` 的约束。`rve why legacy camera-sdk` 显示继承的声明来源。依次发布兼容的节点后可复查版本和构建次数。

```bash
publish vision
publish modern
publish stable
version_in vision       # 2.0
version_in modern       # 2.0
version_in legacy       # 1.0
version_in paper@frozen # 1.0

publish modern           # modern-plan.json 的 resolved 和 modern-apply.json 的 built 均为空
rve plan vision --tree || test "$?" -eq 3  # legacy 仍然阻断传播
rve rollback modern@before-upgrade
version_in modern       # 1.0
version_in vision@baseline
```

`rollback` 只切换本机节点指针。要分享升级后的项目，先解决 `legacy` 冲突，再运行 `rve sync` 汇总项目锁。将 `rve.toml` 和 `rve-locks/` 纳入版本控制，本机解释器与制品路径留在 `.rve/local.toml`。
