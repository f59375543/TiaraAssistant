import io
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from tiara import resources

from .frame import Frame
from .geometry import Region, crop_region


SOLID_TEMPLATE = "模板为纯色，无法定位。请重新裁剪含有图案或文字的区域"


class VisionError(RuntimeError):
    pass


def template_path(directory, name):
    try:
        return resources.template_path(directory, name)
    except resources.ResourceError as exc:
        raise VisionError(str(exc)) from exc


def _decode(png):
    return cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_COLOR) if png else None


@lru_cache(maxsize=32)
def _template(path, stamp):
    try:
        pixels = _decode(path.read_bytes())
    except OSError as exc:
        raise VisionError(f"无法读取截图模板: {path}") from exc
    if pixels is None:
        raise VisionError(f"无法读取模板: {path}")
    if not (pixels != pixels[0, 0]).any():
        raise VisionError(f"{path.name}: {SOLID_TEMPLATE}")
    return pixels


def load_template(path):
    path = Path(path)
    try:
        info = path.stat()
    except FileNotFoundError as exc:
        raise VisionError(f"缺少截图模板: {path}") from exc
    except OSError as exc:
        raise VisionError(f"无法读取截图模板: {path}") from exc
    return _template(path, (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))


def find_image(frame, directory, name, *, region=(0, 0, 1, 1), threshold=0.88):
    template = load_template(template_path(directory, name))
    screen = frame if isinstance(frame, Frame) else Frame(frame)
    pixels = screen.pixels
    part, left, top = crop_region(pixels, region, pixels.shape[1], pixels.shape[0])
    if not part.size:
        raise VisionError("region 范围无效")
    template_height, template_width = template.shape[:2]
    if template_height > part.shape[0] or template_width > part.shape[1]:
        return None
    _, score, _, point = cv2.minMaxLoc(
        cv2.matchTemplate(part, template, cv2.TM_CCOEFF_NORMED)
    )
    if score < threshold:
        return None
    return (
        left + point[0] + template_width // 2,
        top + point[1] + template_height // 2,
        float(score),
    )


def crop_template(png, box, path):
    if len(box) != 4 or any(not isinstance(value, (int, float)) or not 0 <= value <= 1 for value in box):
        raise VisionError("裁剪坐标必须在 0 到 1 之间")
    with Image.open(io.BytesIO(png)) as image:
        width, height = image.size
        coords = (
            round(box[0] * width),
            round(box[1] * height),
            round(box[2] * width),
            round(box[3] * height),
        )
        if coords[2] - coords[0] < 8 or coords[3] - coords[1] < 8:
            raise VisionError("模板区域至少需要 8×8 像素")
        cropped = image.crop(coords).convert("RGB")
        if all(low == high for low, high in cropped.getextrema()):
            raise VisionError(SOLID_TEMPLATE)
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        cropped.save(path)
    _template.cache_clear()
    return cropped.size
