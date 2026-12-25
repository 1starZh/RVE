"""Adapt the new simulator's action and observation format to millimetres."""

import os
from importlib.metadata import version

from modern_bench import GOAL_M
from tabletop_sim import Arm


class Task:
    def __init__(self):
        self.arm = Arm()
        self.pid = os.getpid()
        self.version = version("tabletop-sim")
        self.goal_mm = round(GOAL_M * 1000)

    def move(self, delta_mm):
        observation = self.arm.step({"delta_m": delta_mm / 1000})
        return round(observation["position_m"] * 1000)
