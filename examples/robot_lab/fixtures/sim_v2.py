"""New API. The simulator accepts actions and reports observations in metres."""


class Arm:
    def __init__(self):
        self.position_m = 0.0

    def step(self, action):
        self.position_m += action["delta_m"]
        return {"position_m": self.position_m}
