"""Legacy API. Relative motion and position are both in millimetres."""


class Arm:
    def __init__(self):
        self.position_mm = 0

    def move_by(self, delta_mm):
        self.position_mm += delta_mm
        return self.position_mm
