"""Run one controller on both benchmarks using ordinary Python imports."""

import json
import os
from importlib.metadata import version

from tasks.legacy import Task as LegacyTask
from tasks.modern import Task as ModernTask


def evaluate(task):
    goal = task.goal_mm
    trace = [task.move(0)]
    while trace[-1] != goal:
        if len(trace) > 10:
            raise RuntimeError(f"未到达目标 {goal} mm，实际轨迹为 {trace}")
        delta = max(-20, min(20, goal - trace[-1]))
        trace.append(task.move(delta))
    return {"pid": task.pid, "version": task.version, "trace_mm": trace}


if __name__ == "__main__":
    result = {
        "controller": {"pid": os.getpid(), "version": version("tabletop-sim")},
        "legacy": evaluate(LegacyTask()),
        "modern": evaluate(ModernTask()),
    }
    print(json.dumps(result))
