"""模板匹配与模板裁剪。"""
from __future__ import annotations

import io
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

SOLID_TEMPLATE = "模板为纯色，无法定位。请重新裁剪含有图案或文字的区域"
Region = tuple[float, float, float, float]


class VisionError(RuntimeError):
    pass


def template_path(directory: Path, name: str) -> Path:
    """模板只能放在模板目录里，用 PNG 文件名引用。"""
    if not name or Path(name).name != name or Path(name).suffix.lower() != ".png":
        raise VisionError("模板名称必须是 templates 目录下的 PNG 文件名")
    return directory / name


def _decode(png: bytes):
    # 用内存解码而不是 cv2.imread：后者在非 ASCII 路径下可能失败。
    return cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_COLOR) if png else None


class Frame:
    """一张截图，只解码一次：识图用的像素、文字识别和裁剪用的图像都取自同一份解码结果；PNG 只在要保存时才生成。"""

    def __init__(self, png: bytes | None = None, *, image: Image.Image | None = None):
        self._png, self._image, self._pixels = png, image, None

    @property
    def image(self) -> Image.Image:
        if self._image is None:
            try:
                with Image.open(io.BytesIO(self._png)) as source:
                    self._image = source.convert("RGB")
            except (OSError, ValueError, SyntaxError) as exc:
                raise VisionError(f"无法解码截图: {exc}") from exc
        return self._image

    @property
    def png(self) -> bytes:
        if self._png is None:
            output = io.BytesIO()
            self.image.save(output, format="PNG")
            self._png = output.getvalue()
        return self._png

    @property
    def pixels(self):
        if self._pixels is None:
            self._pixels = cv2.cvtColor(np.asarray(self.image), cv2.COLOR_RGB2BGR)
        return self._pixels


@lru_cache(maxsize=32)
def _template(path: Path, stamp: tuple) -> np.ndarray:
    # 以文件信息作为缓存键：模板被替换后自动重新读取。
    try:
        pixels = _decode(path.read_bytes())
    except OSError as exc:
        raise VisionError(f"无法读取截图模板: {path}") from exc
    if pixels is None:
        raise VisionError(f"无法读取模板: {path}")
    if not (pixels != pixels[0, 0]).any():
        raise VisionError(f"{path.name}: {SOLID_TEMPLATE}")
    return pixels


def load_template(path: Path) -> np.ndarray:
    try:
        info = path.stat()
    except FileNotFoundError as exc:
        raise VisionError(f"缺少截图模板: {path}") from exc
    except OSError as exc:
        raise VisionError(f"无法读取截图模板: {path}") from exc
    return _template(path, (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))


def crop(pixels: np.ndarray, region: Region, width: int, height: int) -> np.ndarray:
    """按比例坐标裁出子图，返回 (子图, 左边界, 上边界)。"""
    left, top = int(region[0] * width), int(region[1] * height)
    return pixels[top:int(region[3] * height), left:int(region[2] * width)], left, top


def find_image(frame: Frame | bytes, directory: Path, name: str, *, region: Region = (0, 0, 1, 1),
               threshold: float = 0.88) -> tuple[int, int, float] | None:
    """在截图的指定区域内找模板，返回命中中心的像素坐标和匹配度；低于阈值返回 None。"""
    template = load_template(template_path(directory, name))
    screen = frame if isinstance(frame, Frame) else Frame(frame)
    pixels = screen.pixels
    part, left, top = crop(pixels, region, pixels.shape[1], pixels.shape[0])
    if not part.size:  # 比例区域小到落在同一个像素上：按写错处理，不等到超时
        raise VisionError("region 范围无效")
    th, tw = template.shape[:2]
    if th > part.shape[0] or tw > part.shape[1]:
        return None
    _, score, _, point = cv2.minMaxLoc(cv2.matchTemplate(part, template, cv2.TM_CCOEFF_NORMED))
    if score < threshold:
        return None
    return left + point[0] + tw // 2, top + point[1] + th // 2, float(score)


def crop_template(png: bytes, box: list[float], path: Path) -> tuple[int, int]:
    """把截图中框选的比例区域存为模板，返回模板尺寸。"""
    if len(box) != 4 or any(not isinstance(v, (int, float)) or not 0 <= v <= 1 for v in box):
        raise VisionError("裁剪坐标必须在 0 到 1 之间")
    with Image.open(io.BytesIO(png)) as image:
        width, height = image.size
        coords = (round(box[0] * width), round(box[1] * height), round(box[2] * width), round(box[3] * height))
        if coords[2] - coords[0] < 8 or coords[3] - coords[1] < 8:
            raise VisionError("模板区域至少需要 8×8 像素")
        cropped = image.crop(coords).convert("RGB")
        if all(low == high for low, high in cropped.getextrema()):
            raise VisionError(SOLID_TEMPLATE)
        path.parent.mkdir(parents=True, exist_ok=True)
        cropped.save(path)
    _template.cache_clear()
    return cropped.size
