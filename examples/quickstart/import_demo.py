"""Run from quickstart after activating robot."""

import sys

from perception.detector import Detector

print("主程序", sys.prefix)
detector = Detector()
for pixels in ([1, 3, 5], [2, 4, 6]):
    print("感知结果", detector.detect(pixels))
