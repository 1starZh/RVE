# R1 Pro routing template · R1 Pro 路由模板

[**rve.toml**](rve.toml) is a template for an existing project. Supply your own scripts and adjust the paths before syncing. The offline test below uses tiny local wheels and requires no hardware.

将配置复制到自己的项目根目录，按实际脚本修改路径。`r1pro` 使用 Python 3.12 和 NumPy 1.26，`sim` 继承它并添加 MuJoCo。`vision` 改用 Python 3.11 和 NumPy 2.2，保留公共依赖 `packaging`。直接同步此模板可能下载解释器和真实依赖。

## Offline check · 离线验证

在已安装 RVE 和开发依赖的源码根目录执行。测试会在临时项目中生成脚本，用当前 Python 和本地模拟包验证路由、参数透传和按锁恢复。它不运行真实仿真或机器人。

```bash
python -m pytest -q tests/test_workflow.py -k r1pro
```

## Routing · 入口匹配

| Command / 命令 | Environment / 环境 | Rule / 匹配规则 |
| --- | --- | --- |
| `python main.py` | `r1pro` | `target.demo` |
| `python simulation/run.py` | `sim` | `target.simulate` |
| `python perception/segment.py` | `vision` | `perception/` |
| `python -m perception.detect` | `vision` | `target.detect` |
| `python perception/calibration/check.py` | `r1pro` | `perception/calibration/` |
| `python perception/export.py` | `r1pro` | `target.export` |
| `rve target simulate -- --seed 17` | `sim` | `target.simulate` |

Exact targets take precedence over directory bindings. The longest matching directory wins.

项目维护者在自己的项目里运行 `rve sync`，提交 `rve.toml` 和 `rve-locks/`。团队成员用 `rve sync --locked` 恢复。激活后可用 `rve which` 查看匹配结果，它不会执行脚本。

```bash
rve activate r1pro
```

在打开的 Bash 中执行以下命令。

```bash
rve which -- python perception/segment.py
rve which -- python perception/export.py
rve deactivate
```
