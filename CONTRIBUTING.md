# Contributing to RVE

[English](README.md) · [简体中文](README.zh-CN.md) · [Architecture](docs/architecture.md)

Bug reports, small examples of dependency conflicts, documentation fixes and code changes are welcome. When reporting a bug, include the commands you ran, the expected and actual results, your RVE and Python versions and a minimal `rve.toml`. Remove credentials and private paths. See [security reporting](SECURITY.md) for sensitive issues.

## Set up a development checkout

Use Linux x86_64, Bash and CPython 3.12 for the full development suite. Git and a working local terminal are needed for the source and shell tests. Python 3.10 enables a separate interpreter probe.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
rve --version
```

The development environment contains its own RVE, uv and pip. Run the user installer in a separate shell if you also want to test a standalone installation.

## Check a change

```bash
python -I -m pytest -q -ra
ruff check src tests examples scripts packaging
ruff format --check src tests examples scripts packaging
python -m build
```

The tests use temporary home directories, local wheels and short-lived processes. Bash tests require pseudo-terminals. Cross-environment tests require local socket pairs. The distribution test builds an sdist and a wheel using the development dependencies. To run a smaller set while iterating, pass the relevant files to pytest, for example `python -I -m pytest -q tests/test_routing.py tests/test_session.py`.

Use `python examples/robot_lab/demo.py` to exercise incompatible dependencies and offline restoration. Use `python scripts/benchmark_startup.py` to measure CLI startup on this machine. No physical robot or simulator is required.

## Before opening a pull request

- Keep changes focused. For a behavior change, include a failing example or regression test and describe what should now happen.
- Keep the two READMEs and both [user guides](docs/guide.md) in sync when changing a command. Verify the example from a fresh directory.
- Keep real environments, generated distribution files, credentials and local project settings out of the change. Preserve the public CLI, lock formats and project isolation unless a migration is documented.
- State which checks passed and which were skipped. Do not imply hardware validation from software-only tests.

The [packaging notes](packaging/README.md) cover offline distributions and the online installer. The CI workflow tests and builds changes without publishing them.

## 中文说明

欢迎提交问题、文档修正、冲突复现示例和代码改进。请在 Linux x86_64 与 Bash 上使用上面的命令准备独立开发环境。主测试使用 Python 3.12，额外的 Python 3.10 用于解释器探测。测试使用临时目录、本地 wheel、伪终端和本地套接字，无需实机。

请提供最小复现步骤和预期结果，隐去私有路径、仓库地址和凭证。修改用户行为时请补充回归测试，同步更新中英文文档，并注明实际运行及跳过的检查。涉及敏感信息时请参考[安全报告说明](SECURITY.md)。
