# How RVE works · 项目架构

[English guide](guide.md) · [中文手册](guide.zh-CN.md) · [Contributing](../CONTRIBUTING.md)

RVE uses a project directory as its namespace. Two checkouts can both have a node named `vision`. They share verified downloads for the same user and maintain separate installed environments, selections and sessions.

## Follow a command

```text
rve.toml ──> workspace ──> resolution ──> backends
                 │              │              │
                 │              └─── storage ──┘
                 │                      │
                 └─────> execution <────┘
                              │
                      Python / Bash
                              │
                     optional worker
```

1. **Declare** · `rve init` and `rve create` edit `rve.toml`. Each node may inherit from one parent. It can add requirements, override inherited versions and exclude packages. A child inherits declarations, while its own interpreter and dependency resolution determine its installed packages.
2. **Prepare** · `rve sync` plans changes, builds independent environments, checks the result and switches the workspace selection. A failed build leaves the previous selection usable. `rve sync --locked` verifies the recorded inputs and restores the selected wheels without choosing new versions.
3. **Activate** · `rve activate NAME` opens a project-scoped Bash session. Python launchers select a target for each invocation. The selected script does not change the pip destination. Other terminals keep their current snapshots until `rve reload`.
4. **Install** · Managed pip commands update the active node or the explicit `--env`. Installation checks affected children and builds new prefixes before switching. Run `rve sync` to publish an updated team lock.
5. **Import** · For eligible project modules, a startup hook can route imports to a local worker. Calls cross a process boundary. The [guide](guide.md) describes supported values and limits. `rve run NAME -- python ...` bypasses this routing.

## Source map

| Directory | Responsibility | Start here |
| --- | --- | --- |
| [cli](../src/env_management/cli/) | Argument parsing, command dispatch, output, pip interface and diagnostics | [commands.py](../src/env_management/cli/commands.py) |
| [workspace](../src/env_management/workspace/) | Manifest validation, inheritance, edits, revision identity and inspection | [manifest.py](../src/env_management/workspace/manifest.py) |
| [resolution](../src/env_management/resolution/) | Planning, publication, validation, locks and history | [sync.py](../src/env_management/resolution/sync.py) |
| [backends](../src/env_management/backends/) | Python discovery, uv, pip, local builds and external Conda inspection | [targets.py](../src/env_management/backends/targets.py) |
| [storage](../src/env_management/storage/) | State, artifact ownership, reuse, leases and cleanup | [store.py](../src/env_management/storage/store.py) |
| [execution](../src/env_management/execution/) | Script selection, terminal snapshots and interpreter launch | [session.py](../src/env_management/execution/session.py) |
| [_bridge](../src/env_management/_bridge/) | Dependency-free client, worker, object proxies and wire format | [client.py](../src/env_management/_bridge/client.py) |

[Shell launchers](../src/env_management/shell.py) and the [worker entry point](../src/env_management/bridge.py) have stable import paths. The CLI and project files are the user-facing interfaces. Internal Python modules may move between versions.

## What belongs in version control

| Location | Owner | Share |
| --- | --- | --- |
| `rve.toml` | Project | Yes, review dependency sources and bindings |
| `rve-locks/` | Project | Yes, for reproducible team installations. This repository's examples generate their own local locks |
| `.rve/` | Checkout | No. Includes prefixes, local settings, sessions and mutable state |
| `~/.local/share/rve/` | User | No. Contains tool versions and verified artifacts shared across projects |

## 中文速览

每个项目拥有独立的环境树、安装目录和终端会话。父节点传递依赖声明，子节点独立求解和安装。运行脚本时按入口选择解释器，安装包时按当前激活环境或显式指定的环境选择目标。跨环境导入通过本机独立进程完成。

阅读源码时可从 `cli/commands.py` 开始。配置与继承在 `workspace/`，求解、构建发布和锁定在 `resolution/`，解释器与安装工具在 `backends/`。本地状态和制品复用在 `storage/`，终端会话与解释器选择在 `execution/`，跨进程调用在 `_bridge/`。

团队共享项目声明与项目锁。每个工作区的 `.rve/` 和当前用户的缓存留在本机。示例会按本机解释器生成锁，因此示例目录中的锁不随源码分发。
