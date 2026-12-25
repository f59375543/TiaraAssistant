from .recognition.frame import Frame, FrameError
from .recognition.geometry import crop_region as crop
from .recognition.vision import (
    SOLID_TEMPLATE,
    VisionError,
    crop_template,
    find_image,
    load_template,
    template_path,
)

__all__ = [
    "Frame",
    "FrameError",
    "SOLID_TEMPLATE",
    "VisionError",
    "crop",
    "crop_template",
    "find_image",
    "load_template",
    "template_path",
]
