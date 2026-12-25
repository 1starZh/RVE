# RVE · Robotics Virtual Environment

**One robotics project, multiple Python environments, one shell.**

[简体中文](README.zh-CN.md) · [User guide](docs/guide.md) · [Examples](#examples) · [Architecture](docs/architecture.md) · [Contributing](CONTRIBUTING.md)

A simulator needs an older NumPy, a detector needs a newer one, and the controller calls both. With RVE, declare the shared dependencies once, override them where they differ, and map scripts and modules to environments in `rve.toml`. Your application keeps its ordinary Python imports.

```text
robot                         main.py
├── sim                       simulation/run.py
└── vision                    perception/detect.py
                              perception.detector.Detector
```

Run all three scripts after a single `rve activate robot`. Switch explicitly to `vision` when you want to install a package there. **Changing directories never changes where pip installs.**

> **Development preview · 0.1.0.dev0**
> Linux x86_64 with glibc and Bash. Project interpreters tested on CPython 3.10–3.12. CLI messages are primarily in Chinese. No public binary release yet.

## Install

From the root of a trusted source checkout, run this in Bash.

```bash
source ./install.sh
```

The installer downloads and verifies about 49 MiB using `curl`. It supplies its own Python, pip and uv. You need neither sudo nor a preinstalled Python toolchain. The command is available immediately in this shell.

RVE installs to `~/.local/bin/rve` and adds a marked PATH and completion block to `~/.bashrc`. To manage your own shell settings, use `bash install.sh --no-modify-path` instead. See [installation and offline bundles](packaging/README.md).

## Try it in two minutes

The [quickstart](examples/quickstart/README.md) uses no third-party project packages, hardware or models. The first sync may download Python 3.12.

```bash
cd examples/quickstart
rve sync
rve tree
rve activate robot
```

At the new `(robot)` prompt, run the following commands.

```bash
python main.py                    # robot
python simulation/run.py          # sim
python perception/detect.py       # vision
rve which -- python perception/detect.py
python import_demo.py
rve deactivate
```

The first three paths contain `prefixes/robot/`, `prefixes/sim/` and `prefixes/vision/`. The [import demo](examples/quickstart/import_demo.py) creates one detector in `vision` and calls it twice from `robot`. Look for frame numbers 1 and 2. The same worker kept its state across calls.

## How it works

The [sample configuration](examples/quickstart/rve.toml) has one parent and two children. Each child inherits the parent's declarations and gets its own installation. You can nest children or add independent roots.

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

Exact script targets take priority over directory bindings. To route just one imported module, use `[bindings.modules]` with a key such as `"perception.detector" = "vision"`. See the [routing rules](docs/guide.md) for the difference between launching a script and importing a module.

### Install a different version in one child

This optional exercise downloads two small packages from PyPI and updates the sample project. Run it from `examples/quickstart` after leaving the previous session.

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

RVE records the parent's requirement in `add` and the child's difference in `override`. Preview a change with `pip install --dry-run PACKAGE`. If resolution fails, the previous environments remain available.

## Work with a team

| Goal | Command |
| --- | --- |
| Start a new project in an empty directory | `rve init --main robot --python 3.12` |
| Add a child, then build the tree | `rve create vision --extends robot`, then `rve sync` |
| Inspect the active environment and its dependencies | `rve status` or `rve status vision` |
| Run a command in one environment without routing | `rve run vision -- python -V` |
| Save a known working revision | `rve snapshot vision baseline` |
| Preview disk cleanup | `rve storage`, then `rve clean` |

Run `rve sync` before sharing. Commit `rve.toml` and `rve-locks/` in your project. Keep `.rve/` local. On a compatible machine with matching interpreters, run `rve sync --locked`. [The guide](docs/guide.md) covers offline export, upgrades, rollback and lock compatibility.

## Examples

| Example | What to look for |
| --- | --- |
| [Quickstart](examples/quickstart/README.md) | Script routing and a stateful detector in another interpreter |
| [Robot lab](examples/robot_lab/README.md) | One controller, two incompatible mock simulators and an offline rebuild |
| [Grasp](examples/grasp/README.md) | A blocked upgrade and a branch pinned to a working parent |
| [R1 Pro](examples/r1pro/README.md) | A configuration template with script, module and directory targets |

## Scope and limits

- RVE manages Python environments per project. It does not install GPU drivers, models, datasets or system libraries. Always review unfamiliar projects before installing dependencies or running code.
- Activated sessions support common pip operations. Index installs require compatible wheels. See the [supported commands](docs/guide.md) for local wheels, Git and editable projects.
- Cross-environment imports are experimental. They support pure Python project modules and copy supported data between local processes, up to 64 MiB per message. NumPy arrays require NumPy on both sides. GPU tensor sharing, callbacks and arbitrary Python objects are outside this interface.
- The examples exercise software isolation. They do not establish real-time performance, compatibility with a specific simulator or readiness for physical hardware.

## Community

Read the [contribution guide](CONTRIBUTING.md) and [security policy](SECURITY.md). RVE is licensed under [Apache-2.0](LICENSE). Third-party components retain their own licenses.
