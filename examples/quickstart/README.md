# Quickstart · 快速入门

With RVE installed, run these commands from the source root. This example has no package dependencies. The first sync may download Python 3.12 if it is missing.

安装 RVE 后，在源码根目录运行以下命令。示例无需第三方包，首次同步可能下载缺少的 Python 3.12。

```bash
cd examples/quickstart
rve sync
rve python main.py
rve python simulation/run.py
rve python perception/detect.py
rve python import_demo.py
```

The first three scripts print paths containing `prefixes/robot/`, `prefixes/sim/` and `prefixes/vision/`, respectively. In the last script, the same detector in `vision` processes two frames for the caller in `robot`.

前三个脚本依次使用主环境、仿真目标和感知目录绑定。[最后一个脚本](import_demo.py) 在 `robot` 中导入 `vision` 中的检测器。输出的 `frame` 从 1 增至 2，`brightest` 分别为 5 和 6。无需相机或模型。
