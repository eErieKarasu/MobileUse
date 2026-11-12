"""Device-independent perception. Importing this package never connects to a device."""

from perception.types import Box, Detection, DetectionResult, Detector

__all__ = ["Box", "Detection", "DetectionResult", "Detector"]
