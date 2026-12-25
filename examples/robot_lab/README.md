# Robot lab · 一个控制器运行两个不兼容的基准

Run from the source root with `rve` and CPython 3.10–3.12 on PATH. The demo builds four tiny wheels locally, checks both trajectories, then rebuilds offline. Add `--json` for the complete report.

安装 RVE 后，在可以使用 `python3`（CPython 3.10–3.12）的终端中，从源码根目录执行。加上 `--json` 可查看每次运行的进程号、模拟器版本和轨迹。

```bash
python3 examples/robot_lab/demo.py
```

脚本使用当前 CPython 和 [wheel 生成器](../../tests/wheelhouse.py)，离线生成四个微型包。临时项目、独立用户目录和缓存会在退出时一并移除。

## 这个例子验证什么

[主程序](main.py) 控制一个只能左右移动的滑台。每次读取实际位置后，控制器最多移动 20 mm，直到到达对应基准的目标。两个基准使用同名模拟器的不同版本，调用接口和单位都不同。

| 环境 | 运行代码 | 实际依赖 | 预期位置序列（mm） |
| --- | --- | --- | --- |
| `robot` | `main.py` | `tabletop-sim==1.0` | 负责控制两个任务 |
| `legacy` | [tasks/legacy.py](tasks/legacy.py) | `legacy-bench` 要求模拟器低于 2.0，继承 1.0 | 0 → 20 → 40 → 45 |
| `modern` | [tasks/modern.py](tasks/modern.py) | `modern-bench` 要求模拟器 2.x，自动覆盖为 2.0 | 0 → −20 → −35 |

旧接口 `move_by(delta_mm)` 直接返回毫米数。新接口 `step({"delta_m": ...})` 返回以米为单位的观测字典。两个任务分别转换接口，控制器只处理毫米数。主程序使用普通的 Python 导入，两个任务在各自进程中保留滑台位置。

同一目录里的两个模块可以使用不同环境。[配置模板](rve.toml.in) 里的绑定如下，脚本会在临时目录生成 `rve.toml` 并填入当前 Python 版本。

```toml
[bindings.modules]
"tasks.legacy" = "legacy"
"tasks.modern" = "modern"
```

## 从安装到离线复现

1. 两个子环境最初都继承 `robot` 的模拟器 1.0。脚本执行 `rve pip install --env modern modern-bench==1.0`，RVE 自动为 `modern` 写入 `override = ["tabletop-sim==2.0"]`。交互使用时，等价操作是先 `rve activate modern`，再 `pip install modern-bench==1.0`。切换目录不影响安装目标。
2. 脚本执行 `rve sync --yes` 汇总项目锁，再用 `rve python main.py` 同时调用两个任务。随后故意把新基准装到 `legacy`，检查求解器能否拦截冲突，并检查配置和项目锁是否保持原样。
3. 预览 `rve clean`，确认仅选中 `modern` 的旧安装后才在临时项目中执行清理，随后复跑。
4. 导出锁定的 wheel，退出并移除首个临时项目及其缓存。用同一份业务代码、配置、锁和导出的包在全新工作区执行 `rve sync --locked --offline --wheelhouse DIR`，复跑并对比各环境版本和轨迹。

这里的四个包只用于模拟依赖冲突和控制循环。示例不下载 robosuite、LIBERO、模型或数据集，不连接硬件。真实物理仿真、原生扩展兼容性和设备性能需要单独验证。
