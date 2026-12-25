"""A stateful example that needs no camera or model files."""

import sys


class Detector:
    def __init__(self):
        self.frames = 0

    def detect(self, pixels):
        self.frames += 1
        return {"prefix": sys.prefix, "frame": self.frames, "brightest": max(pixels)}
