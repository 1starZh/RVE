# RVE 使用手册

[项目主页](../README.zh-CN.md) · [English](guide.md)

RVE 是面向机器人项目的虚拟环境管理工具。在一份 `rve.toml` 里定义环境继承关系和 Python 入口，激活任一已就绪的环境后，直接运行项目里的脚本。

**当前版本为 0.1.0.dev0，支持 Linux x86_64（glibc）和 Bash。** 可以从本仓库直接安装，尚未发布公开下载地址。项目环境仍由各自的 `rve.toml` 管理。

## 1. 一键安装

在 Bash 中进入可信的 RVE 源码仓库根目录，执行一条命令即可安装并在当前终端使用。

```bash
source ./install.sh
```

源码安装需要 `curl` 和网络，下载约 49 MiB。安装器自动校验文件、准备独立的 Python 和工具依赖、安装 RVE 并自检。无需 sudo，也无需预装 Python、pip、uv 或 Conda。已拿到完整离线发行包时，在核验并解压后的目录执行同一条命令即可断网安装。

- 命令入口位于 `~/.local/bin/rve`。默认向 `~/.bashrc` 追加一段有标记的 PATH 和 Tab 补全配置，重复安装不会重复追加。系统 Python、未激活时的 pip 和现有项目环境保持原样。
- 也可以执行 `bash install.sh`，然后新开 Bash。想自行管理终端配置可执行 `bash install.sh --no-modify-path`，用 `~/.local/bin/rve` 访问命令。
- 如提示同名命令冲突，用 `type -a rve` 查看来源。如果当前激活了本仓库的开发环境，先执行 `deactivate`，再安装。安装器不会覆盖第三方命令。
- 安装完成后可用 `rve --version` 检查版本。日常只需使用 `rve`，激活环境后照常用 `pip` 和 `python`。创建项目时会单独准备项目需要的 Python，缺少的版本可能需要联网下载。

## 2. 两分钟试用

从仓库根目录进入[最小示例](../examples/quickstart/rve.toml)。示例使用 Python 3.12，没有第三方项目依赖。三个演示脚本仅打印 Python 版本和运行环境路径。

```bash
cd examples/quickstart
rve sync
rve tree
rve activate robot
```

首次激活会开启 Bash 子 Shell。再次执行 `rve activate NAME` 会在同一 Shell 中切换环境并更新提示符。激活 `robot` 后，提示符会显示为 `(robot) 用户名@主机名:当前目录$`。在这个终端里依次执行以下命令。

```bash
python main.py
python simulation/run.py
python perception/detect.py
rve which -- python perception/detect.py
rve deactivate
```

三次运行的路径应分别包含 `prefixes/robot/`、`prefixes/sim/`、`prefixes/vision/`。仿真脚本由命名目标指定环境，感知脚本按目录匹配。退出时回到之前的 Shell。

非交互任务可用 `rve python main.py`、`rve target simulate -- --seed 17` 或 `rve run vision -- python -V`。诊断命令 `rve which` 只解释选择，不执行脚本。

### 查看当前环境和补全命令

```bash
rve status             # 查看终端当前环境、项目主环境和环境树
rve status vision      # 查看 vision 的继承、新增、覆盖和排除项，不切换环境
rve status --json      # 输出结构化结果，供脚本使用
```

未激活时默认查看项目主环境。状态页按直接依赖声明统计，显示本机修订和团队锁的差异。如果其他终端更新了子环境，或入口绑定发生改变，状态页会提示 `rve reload`。快速检查只核对本机记录和解释器可用性，需要验证实装依赖时执行 `rve check vision`。

激活后的 Bash 已启用 `rve`、`pip` 和 `pip3` 补全。试着输入 `rve activate vi` 或 `pip install --env vi`，按 Tab 补全环境名。一键安装已为未激活的 Bash 注册 `rve` 补全。如果安装时跳过了终端配置，可以在当前 Bash 手动启用。

```bash
eval "$(rve completion bash)"
```

### 激活后直接使用 pip

所有支持的 pip 命令默认使用当前激活的环境。切换目录不会改变 pip 的目标，目录绑定只参与运行时路由。下面的可选练习会从 PyPI 获取两个小型 wheel，并修改示例项目的依赖。请在 `examples/quickstart` 中执行，全程无需切换目录。

```bash
rve activate robot
pip install colorama==0.4.5
rve activate vision
pip install colorama==0.4.6
pip show colorama  # 0.4.6
rve activate robot
pip show colorama  # 0.4.5
rve why vision colorama
rve deactivate
```

RVE 将主环境的声明写入 `add`，将子环境的差异写入 `override`。如果以后给子环境指定与父环境相同的声明，RVE 会移除多余的覆盖。只写包名时会保留已有的版本约束。

- `pip install --env vision 包名` 只为本次命令指定环境。未激活时，`rve pip` 默认使用 `workspace.main`，也可用 `rve pip install --env vision 包名`。
- `pip`、`pip3`、`python -m pip` 支持 `install`、`uninstall`、`list`、`show`、`freeze` 和 `check`。外部 Conda 前缀和固定修订只支持查询。
- 如果新包要求另一版继承依赖，RVE 会尝试仅在目标节点覆盖冲突的继承版本。保留本层约束和第三方包自身的要求。仍有冲突时会停止，原配置和活动版本继续可用。
- RVE 用 uv 求解依赖，用真实的 `pip download` 获取未缓存的 wheel，校验后用 `pip install` 安装到新前缀。安装成功后，当前终端新启动的程序立即可用。其他已打开的终端执行 `rve reload` 获取更新。共享给团队前运行 `rve sync` 汇总项目锁。

### 安装前预览

```bash
rve pip install --env vision --dry-run 'numpy==2.2.6'
rve pip install --dry-run -r requirements.txt --json
# 在已激活的终端里也可以直接使用 pip
pip install --dry-run -U numpy
```

预览会列出安装目标、受影响的子环境、版本变化和自动覆盖项。出现冲突时查找 `BLOCKED` 对应的环境，按提示用 `rve why 环境名 包名` 检查约束来源。确认后去掉 `--dry-run` 再执行，届时会重新求解。

预览不修改项目声明、安装目录、项目锁或终端绑定，也不会下载 Python。求解时可能访问包索引并更新 uv 缓存。本地 wheel 可以预览，Git 和可编辑安装需要运行构建代码，预览时会拒绝这些输入。

### 常用安装和卸载命令

以下是独立示例。先用 `rve activate vision` 选中要修改的环境。

| 操作 | 示例 |
|---|---|
| 安装多个包或一份依赖清单 | `pip install numpy pillow` 或 `pip install -r requirements.txt` |
| 升级指定包 | `pip install -U numpy` 或 `pip install --upgrade 'numpy<3'` |
| 本次使用指定镜像 | `pip install -i https://pypi.org/simple pillow` |
| 安装本地编译的 wheel | `pip install ./dist/camera_sdk-1.0-py3-none-any.whl` |
| 以可编辑方式安装本地源码 | `pip install -e .`、`pip install -e '.[dev]'` 或 `pip install -e ../camera_sdk` |
| 从 Git 构建并安装 | `pip install git+https://github.com/pypa/sampleproject.git` |
| 卸载一个或多个包 | `pip uninstall numpy`，非交互脚本使用 `pip uninstall -y numpy` |

- **升级与卸载**　`-U` 允许替换所列包以前的版本约束，仍要满足第三方依赖和命令中给出的约束。卸载继承包会在当前层写入 `exclude`，包括已有本层覆盖的情况。要恢复继承，可执行 `rve unset vision numpy`、`rve sync`、`rve reload`。其他包仍需要该包时，RVE 会中止卸载。修改父环境会同时检查跟随它的子环境，锁在固定修订上的分支不变。
- **安装来源**　`-i` 或 `--index-url` 仅作用于本次命令。索引依赖需要兼容的 wheel。`-r` 支持每行一个包名、可选 extras 和版本约束。其他 pip 选项以 `rve pip install --help` 为准。
- **本地开发**　`-e` 要求构建后端支持 PEP 660。启动新 Python 进程就能看到源码改动。修改项目依赖或构建配置后需重新安装。可编辑安装依赖本机源码，不能导出为独立离线包，移动工作区后需重新安装。历史修订不会保存源码内容。
- **共享**　Git 和本地 wheel 安装会在 `rve.toml` 的 `env.<名称>.direct` 中记录文件名和 SHA-256。Git 支持 `git+https://` 和本地 `git+file://`，可追加 `@提交号`。RVE 复用已构建的 wheel，重新安装 Git 地址才能获取新的源码。向其他机器分发这些依赖时，请一并提供下文的离线制品目录。安装本地源码和 Git 项目会执行其构建代码，请选择可信来源。

### 直接导入子环境模块

在 `examples/quickstart` 根目录激活 `robot`，执行 `python import_demo.py`。主程序打印 `robot` 的解释器前缀，连续两次调用的结果打印 `vision` 的前缀和递增的帧号。业务代码只使用普通 Python 导入。

```python
from perception.detector import Detector

detector = Detector()
result = detector.detect([1, 3, 5])
```

示例已有 `[bindings.directories]` 中的 `perception = "vision"`。如需单独指定某个模块的环境，可增加下表。精确模块绑定优先于目录绑定，只影响导入。脚本和 `python -m` 的启动环境仍按入口规则选择。

```toml
[bindings.modules]
"perception.detector" = "vision"
```

RVE 只代理项目中能被 Python 正常找到的纯 Python 源模块。首次跨环境导入时启动相应解释器，来自同一调用进程、同一目标环境的模块共用一个工作进程。函数、类的构造、普通方法和属性访问在所属环境中执行。主程序正常结束时回收进程，通信失败不自动重试。

跨进程按值传输基础类型、字节串、列表、元组、字典和数值或布尔型 NumPy 数组及标量。两端传数组时都需要 NumPy。单条消息上限为 64 MiB，传输采用复制。自定义对象留在创建它的进程中，不能直接交给另一个环境。暂不支持任意特殊方法、回调、生成器、GPU Tensor 共享或跨环境循环导入。需要完整单进程语义时，使用 `rve run NAME -- python ...`。启动选项 `-I`、`-E`、`-S` 会禁用导入钩子，配置跨环境导入时会提示改用单环境运行。

### 离线试跑两个不兼容的机器人基准

可以使用 `rve` 和 `python3` 时，从仓库根目录执行以下命令。

```bash
python3 examples/robot_lab/demo.py
```

[双版本滑台示例](../examples/robot_lab/README.md) 用四个本地微型包模拟两个版本的仿真器和两套基准。同一目录下的两个任务模块分别绑定不同子环境，由同一个主程序调用。脚本会验证 pip 自动覆盖、冲突拦截、旧安装清理和空缓存离线重建。临时项目和缓存随脚本退出而移除。

## 3. 在自己的项目里创建环境

进入一个没有 `rve.toml` 的项目目录，执行以下命令。此例默认从 PyPI 获取 wheel。

```bash
rve init --main r1pro --python 3.12
rve add r1pro 'numpy==1.26.4'
rve create sim --extends r1pro
rve add sim 'mujoco==3.3.7'
rve create vision --extends r1pro --python 3.11
rve override vision 'numpy==2.2.6'
```

在生成的 `rve.toml` 末尾追加绑定，按自己的项目调整路径。

```toml
[target.detect]
module = "perception.detect"
env = "vision"

[target.calibrate]
script = "perception/calibrate.py"
env = "r1pro"

[bindings.directories]
simulation = "sim"
perception = "vision"
```

```bash
rve tree
rve why vision numpy
rve sync
rve list
rve activate r1pro
```

同一目录下的脚本可以使用不同环境。上例中，`python perception/calibrate.py` 由精确绑定选中 `r1pro`，`python perception/detect.py` 由目录绑定选中 `vision`。这两条命令都不会改变提示符或后续 `pip install` 的目标。要给 `vision` 装包，先运行 `rve activate vision`。

- **继承**只传递 Python 版本、直接依赖和排除规则。子节点可以新增、重写和排除依赖。各节点独立求解、安装和运行。支持多棵树和多级派生，每个节点最多一个父环境。
- **选环境**按显式命令、精确脚本或模块、脚本所在目录最长匹配的顺序判断。从激活终端启动未绑定脚本、交互解释器、`python -c`、`python -` 或未绑定的 `python -m` 时，默认使用当前激活的环境。已分派进程启动的未绑定脚本沿用调用进程的环境。命中未就绪节点会报错。详见 [R1 Pro 入口示例](../examples/r1pro/README.md)。
- **进程边界**在激活会话中，裸 `python` 和 `python3` 启动的新进程会按配置选择解释器。项目源码的普通导入按模块名或目录绑定选择环境。`sys.executable` 和绝对解释器路径沿用原解释器。
- **存储**按 SHA-256 复用当前用户的原始 wheel，展示视图和临时安装目录使用相对软链接，运行目录独立。可用 `rve tree --links` 和 `rve cache info` 查看。下载复用量和安装目录占用是两项独立指标。

### 重命名受管环境

```bash
rve rename vision perception
rve tree
rve sync
```

重命名一次性更新 `rve.toml` 中的环境名、主环境、跟随它的子环境以及目标、目录和模块绑定。目录名、模块名和脚本文件名保持原样。固定的 `vision@paper` 或 `vision@修订号` 继续指向原始快照，历史记录仍可用旧名查看。

新名字在同步后可以激活。同步会为新名称准备安装目录，未固定的依赖可能重新求解，请先核对同步预览。已打开的终端继续使用原来的快照。若改了主环境名或当前激活的环境名，请先 `rve deactivate`，再用新名称激活。旧目录可用 `rve clean` 预览。

### 解释器和本地包源

指定 `--python 3.11` 等主次版本后，`rve init` 和 `rve create` 优先使用本机显式配置、PATH 中的匹配解释器和 uv 已管理的 Python。缺少时由 uv 下载到用户目录，不创建全局命令链接。普通 `rve sync` 和 `pip install` 也可补齐缺失的解释器。显式配置的路径无效时会报错。查询、运行和 `sync --locked` 不下载解释器。

项目需要本地解释器或离线源时，可以在项目的 `.rve/local.toml` 里写入本机配置。只需指定有用的部分。省略 `[source]` 时使用 PyPI。

```toml
[python]
"3.11" = "/path/to/python3.11"
"3.12" = "/path/to/python3.12"

[source]
id = "lab"
kind = "wheelhouse"
location = "wheelhouse"
```

## 4. 版本管理与复现

| 目的 | 命令 |
|---|---|
| 查看子环境的依赖差异 | `rve diff r1pro vision` |
| 给当前版本打标签 | `rve snapshot vision baseline` |
| 预览整个分支的升级 | `rve plan r1pro --tree --upgrade numpy` |
| 应用已核对的计划 | `rve apply PLAN_ID` |
| 在当前终端切换到已发布的新版本 | `rve reload` |
| 重建丢失或损坏的前缀 | `rve restore vision@baseline` |
| 本机切回旧版本 | `rve rollback vision@baseline` |
| 检查实装包与导入项 | `rve check vision` |

`rve plan --upgrade` 仍受声明范围约束。精确固定的版本需要先修改声明。整批构建或导入检查失败时，保留原来可用的组合。局部发布与回滚不会直接改写团队锁。查看[离线抓取分支升级示例](../examples/grasp/README.md)，可演练旧算法冲突、冻结父版本和恢复。

维护者用 `rve sync` 核对并发布整套组合，提交 `rve.toml` 和 `rve-locks/`。本机路径、前缀和会话留在 `.rve/`。接手者在匹配的平台和解释器构建上执行以下命令。

```bash
rve doctor
rve sync --locked
rve activate r1pro
```

`--locked` 固定版本，仍可能联网获取锁定文件。完全离线时，维护者先运行 `rve cache export --locked DIR`，接收者拿到整个导出目录后运行 `rve sync --locked --offline --wheelhouse DIR`。缺件、哈希不符或目标平台不一致会阻止切换。

## 5. 查看空间占用和清理旧环境

在项目里执行 `rve storage`，按环境查看当前安装、历史安装和未登记构建占用的空间。共享 wheel 和项目内的 uv 缓存单列。以下预览命令不会删除文件。

```bash
rve storage
rve clean                 # 预览未被引用的旧安装和未完成的构建
rve clean --keep 1        # 每个环境额外保留最近一个历史安装
rve clean --keep 1 --cache  # 同时预览 uv 缓存和可回收的 wheel
```

确认清单后，在相同命令后加 `--yes`。例如 `rve clean --keep 1 --yes`。执行时会重新计算范围。两个命令都支持 `--json`。

- **保留范围**　当前版本、待同步版本、快照、团队锁、固定引用、它们依赖的父修订，以及仍有终端引用的安装目录均保留。清理不修改 `rve.toml`、`rve-locks/` 或历史记录。之后可以通过 `rve restore 环境名@修订号` 重建已清理的版本。
- **运行中的程序**　通过 RVE 启动的程序正在运行时，清理会暂停并提示稍后重试。退出激活的终端后，其历史版本才会解除保护。升级前创建的旧会话缺少存活标记，RVE 会保守保留它们引用的安装。直接按绝对路径启动的进程可能无法识别，清理前请先退出这些进程。
- **缓存范围**　默认保留所有下载缓存。`--cache` 会额外清理项目的 `.rve/cache/uv`，并释放本项目不再使用的 wheel 引用。其他项目仍在使用、没有可靠归属记录或由本地 wheel、Git 和可编辑安装直接锁定的制品会保留。清理缓存后，恢复历史版本可能需要重新下载。离线使用前建议先做快照并导出所需制品。
- **文件复用**　已校验的相同 wheel 可跨项目复用。解析索引时仍可能传输元数据或文件。安装时，RVE 会尝试让内核对比相同 wheel 的大文件并共享相同数据块。支持写时复制的文件系统上，修改子环境文件不会改动父环境。不支持时保持独立文件。pip 安装不预编译所有模块，Python 按需缓存字节码。
- **读数**　安装目录按文件系统分配的块统计，硬链接去重，不追踪软链接。写时复制的共享块可能重复计入。清单中的可回收空间是估算值，不能直接等同于系统剩余空间增量。

## 6. 接入已有 Conda 环境

在另一个空项目目录，按实际前缀替换下列路径。

```bash
rve init --empty
rve attach robot --conda "$HOME/miniconda3/envs/robot" --main
rve attach vision --conda "$HOME/miniconda3/envs/vision"
rve inspect vision
```

添加 `[bindings.directories]` 和 `perception = "vision"` 后执行 `rve activate robot`。RVE 只读登记外部前缀，显式运行的用户程序仍拥有自身权限。换机器后需要重新绑定。外部环境发生变化时，先核对 `rve inspect NAME`，再用 `rve refresh NAME` 接受新清单并执行 `rve reload`。

如需从外部根派生，使用 `rve create trial --extends vision --select PACKAGE`。仅可选择具备来源证据、无所有权冲突且能取得匹配 wheel 的 pip 分发包。Conda 原生包、驱动、模型和数据集需要独立准备。

## 7. 常见问题

| 现象 | 排查步骤 |
| --- | --- |
| 脚本选错了解释器 | 用 `rve which -- python path/to/script.py` 查看命中的目标或目录。 |
| 新安装的依赖在另一个终端不可见 | 执行 `rve status`、`rve reload`，再重新启动需要更新的 Python 进程。 |
| 子环境依赖冲突 | 用 `rve status vision` 看直接声明，`rve why vision 包名` 查约束来源，`rve check vision` 核对实装依赖和导入探测。 |
| 按锁重建失败 | 运行 `rve doctor` 和 `rve cache verify`，核对解释器构建、平台和原始 wheel。 |
| 清理预览仍保留旧版本 | 检查是否仍有会话、快照、父版本引用或团队锁在使用它。 |

更多信息见[项目架构](architecture.md)、[贡献指南](../CONTRIBUTING.md)和[安全报告说明](../SECURITY.md)。
