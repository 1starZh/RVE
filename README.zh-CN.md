# RVE · 机器人虚拟环境管理工具

**一个机器人项目，多套 Python 环境，只需激活一次。**

[English](README.md) · [使用手册](docs/guide.zh-CN.md) · [示例项目](#示例项目) · [架构说明](docs/architecture.md) · [参与贡献](CONTRIBUTING.md)

仿真器依赖旧版 NumPy，检测器需要新版，控制器又要同时调用两者。用 RVE 可以把公共依赖写在父环境里，在子环境中只声明差异。脚本和模块分别用哪套环境，统一写进 `rve.toml`。业务代码仍然使用普通 Python 导入。

```text
robot                         main.py
├── sim                       simulation/run.py
└── vision                    perception/detect.py
                              perception.detector.Detector
```

执行一次 `rve activate robot`，就能依次运行三个脚本。要给 `vision` 装包时，显式切换到 `vision`。**切换目录不会改变 pip 的安装目标。**

> **开发预览版 · 0.1.0.dev0**
> 支持 Linux x86_64（glibc）与 Bash。项目解释器已在 CPython 3.10–3.12 上测试。终端提示以中文为主，目前尚未公开发布二进制安装包。

## 一键安装

在 Bash 中进入可信的源码仓库根目录，运行一条命令。

```bash
source ./install.sh
```

安装器通过 `curl` 下载并校验约 49 MiB 的文件，自动准备工具专用的 Python、pip 和 uv。无需 sudo，也无需提前安装 Python 工具链。安装完成后，当前终端即可使用 `rve`。

命令入口位于 `~/.local/bin/rve`。安装器默认在 `~/.bashrc` 追加一段带标记的 PATH 和补全配置。如果希望自己管理终端配置，可改用 `bash install.sh --no-modify-path`。详见[安装与离线发行包](packaging/README.md)。

## 两分钟上手

[入门示例](examples/quickstart/README.md) 无需安装第三方项目依赖，也不需要硬件或模型。首次同步可能下载 Python 3.12。

```bash
cd examples/quickstart
rve sync
rve tree
rve activate robot
```

看到 `(robot)` 提示符后，依次运行以下命令。

```bash
python main.py                    # robot
python simulation/run.py          # sim
python perception/detect.py       # vision
rve which -- python perception/detect.py
python import_demo.py
rve deactivate
```

前三个脚本打印的路径分别包含 `prefixes/robot/`、`prefixes/sim/` 和 `prefixes/vision/`。[跨环境导入示例](examples/quickstart/import_demo.py) 在 `robot` 里调用由 `vision` 创建的同一个检测器。输出中的帧号从 1 增至 2，说明两次调用之间保留了检测器的状态。

## 工作原理

[示例配置](examples/quickstart/rve.toml) 定义了一个父环境和两个子环境。子环境继承父环境的依赖声明，各自独立安装。可以继续向下派生，也可在同一项目中建立多个根环境。

```toml
schema = 1

[workspace]
main = "robot"

[env.robot]
python = "3.12"

[env.sim]
extends = "robot"

[env.vision]
extends = "robot"

[target.simulate]
script = "simulation/run.py"
env = "sim"

[bindings.directories]
perception = "vision"
```

精确指定的脚本入口优先于目录绑定。如果只想指定某个被导入的模块，可在 `[bindings.modules]` 中写入 `"perception.detector" = "vision"`。脚本启动和模块导入的匹配规则见[使用手册](docs/guide.zh-CN.md)。

### 只在子环境中换一个版本

以下可选练习会从 PyPI 下载两个版本的小型依赖，并修改示例项目。退出上一个会话后，在 `examples/quickstart` 目录中执行。

```bash
rve activate robot
pip install colorama==0.4.5
rve activate vision
pip install colorama==0.4.6
pip show colorama                # 0.4.6
rve why vision colorama
rve activate robot
pip show colorama                # 0.4.5
rve deactivate
```

RVE 自动把父环境的依赖写入 `add`，把子环境的版本差异写入 `override`。可以先用 `pip install --dry-run 包名` 查看影响范围。依赖求解失败时，原环境仍然可用。

## 日常使用与团队协作

| 目的 | 命令 |
| --- | --- |
| 在空目录新建项目 | `rve init --main robot --python 3.12` |
| 创建子环境并准备整棵树 | `rve create vision --extends robot`，再执行 `rve sync` |
| 查看当前环境和依赖 | `rve status` 或 `rve status vision` |
| 指定单个环境运行，跳过自动分派 | `rve run vision -- python -V` |
| 给可用版本打标签 | `rve snapshot vision baseline` |
| 查看空间占用并预览清理 | `rve storage`，再执行 `rve clean` |

共享前运行 `rve sync`，把项目的 `rve.toml` 和 `rve-locks/` 提交到版本库。`.rve/` 只保留在本机。团队成员在平台及解释器匹配的机器上运行 `rve sync --locked` 即可复现。离线导出、升级、回滚和兼容条件详见[使用手册](docs/guide.zh-CN.md)。

## 示例项目

| 示例 | 可以验证什么 |
| --- | --- |
| [快速入门](examples/quickstart/README.md) | 脚本自动分派与跨解释器调用有状态的检测器 |
| [机器人实验台](examples/robot_lab/README.md) | 一个控制器调用两个不兼容的模拟器替身，并离线重建环境 |
| [抓取实验](examples/grasp/README.md) | 定位升级冲突，将旧算法固定到可用的父环境版本 |
| [R1 Pro](examples/r1pro/README.md) | 按脚本、模块和目录配置运行入口的模板 |

## 适用范围与限制

- RVE 按项目管理 Python 环境。GPU 驱动、模型、数据集和系统库需另行准备。安装依赖或运行陌生项目之前，请先检查其内容。
- 激活后的终端支持常用 pip 操作。从索引安装需要兼容的 wheel。本地 wheel、Git 与可编辑安装的用法见[使用手册](docs/guide.zh-CN.md)。
- 跨环境导入仍属实验功能。它支持项目中的纯 Python 源模块，数据在本地进程间复制，单条消息最多 64 MiB。传递 NumPy 数组时两端都需要 NumPy。暂不支持共享 GPU Tensor、回调或任意 Python 对象。
- 示例用于验证软件环境隔离。实时性、特定仿真器兼容性和实机运行仍需单独验证。

## 参与项目

欢迎阅读[贡献指南](CONTRIBUTING.md)和[安全报告说明](SECURITY.md)。RVE 采用 [Apache-2.0](LICENSE) 协议，第三方组件遵循各自的许可协议。
