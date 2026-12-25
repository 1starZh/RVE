"""Expose the original benchmark in millimetres."""

import os
from importlib.metadata import version

from legacy_bench import GOAL_MM
from tabletop_sim import Arm


class Task:
    def __init__(self):
        self.arm = Arm()
        self.pid = os.getpid()
        self.version = version("tabletop-sim")
        self.goal_mm = GOAL_MM

    def move(self, delta_mm):
        return self.arm.move_by(delta_mm)
