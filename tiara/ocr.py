"""文字识别（RapidOCR）以及几个固定位置读数的解析方法。坐标一律是 1600×900 画面坐标。"""
from __future__ import annotations

import io
import re
import threading
from dataclasses import dataclass
from functools import lru_cache

from PIL import Image

from . import timings
from .vision import Frame


@dataclass(frozen=True)
class Hit:
    """一行识别出的文字及其在画面中的位置（左上角加宽高）。"""

    text: str
    score: float
    x: int
    y: int
    width: int
    height: int


_legacy_upscale = False
_engine_lock = threading.Lock()


def set_legacy_upscale(enabled: bool) -> None:
    """选择之后所有识别的检测缩放。

    默认按裁剪区域的原尺寸检测。库的默认规则是把短边不足 736 像素的区域放大后再检测，一条窄文字带反而比整屏还慢；
    需要更大字形的流程会自己放大裁剪区域（例如体力 HUD）。个别画面的一个小字只有放大后才认得出，那种情况用
    runtime.ocr_legacy_upscale 恢复旧做法。
    """
    global _legacy_upscale
    _legacy_upscale = bool(enabled)


def _engine():
    """当前缩放方式对应的引擎；加锁是为了预热线程和运行线程不会各建一个。"""
    with _engine_lock:
        return _create_engine(_legacy_upscale)


@lru_cache(maxsize=2)
def _create_engine(legacy_upscale: bool):
    from rapidocr import RapidOCR
    # 没有文字的画面是常态，RapidOCR 默认每帧打一条 WARNING；pythonw 下这些都会进 logs/error.log。
    # 日志级别只能在构造时用参数指定：构造过程会把级别重置成配置值。
    params = {"Global.log_level": "ERROR"}
    if not legacy_upscale:
        # 库在 max 模式下并不使用 limit_side_len，而是按输入长边分档（960 / 1500 / 2000）：长边 2000 以内原样检测，
        # 不会放大。流程里的输入都远小于 2000。这个参数保留只是为了和原程序的写法一致。
        params.update({"Det.limit_type": "max", "Det.limit_side_len": 4000})
    return RapidOCR(params=params)


def warm_up() -> None:
    """现在就加载模型，第一个任务不用等。"""
    _engine()


def _decoded(source: bytes | Frame) -> Image.Image:
    if isinstance(source, Frame):
        return source.image
    with Image.open(io.BytesIO(source)) as image:
        return image.convert("RGB")


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _read_pixels(image: Image.Image, min_score: float, left: int = 0, top: int = 0) -> list[Hit]:
    result = _engine()(image)
    if getattr(result, "elapse_list", None):
        timings.add("ocr", sum(result.elapse_list))
    # boxes 是 numpy 数组，不能用 `or []` 判空。
    texts = result.txts if result.txts is not None else []
    boxes = result.boxes if result.boxes is not None else []
    scores = result.scores if result.scores is not None else []
    hits = []
    for value, box, score in zip(texts, boxes, scores):
        if float(score) < min_score:
            continue
        xs = [int(point[0]) for point in box]
        ys = [int(point[1]) for point in box]
        hits.append(Hit(str(value).strip(), float(score), left + min(xs), top + min(ys),
                        max(xs) - min(xs), max(ys) - min(ys)))
    return hits


def read_text(source: bytes | Frame, region: tuple[float, float, float, float] = (0, 0, 1, 1), *,
              min_score: float = 0.75) -> list[Hit]:
    """识别截图中一个比例区域内的文字。"""
    image = _decoded(source)
    width, height = image.size
    left, top = round(region[0] * width), round(region[1] * height)
    crop = image.crop((left, top, round(region[2] * width), round(region[3] * height)))
    return _read_pixels(crop, min_score, left, top)


def find_text(hits: list[Hit], needle: str) -> Hit | None:
    """返回文字包含 needle 的第一项；比较时忽略空白和大小写。"""
    needle = _squash(needle).casefold()
    return next((hit for hit in hits if needle in _squash(hit.text).casefold()), None)


def integer_after(hits: list[Hit], label: str) -> int | None:
    """读取 label 之后的整数：可能在同一行文字里，也可能是紧挨着它右边的一格数字。"""
    for hit in hits:
        text = _squash(hit.text)
        match = re.search(re.escape(label) + r"[^0-9]*(\d+)", text)
        if match:
            return int(match.group(1))
        if label in text:
            neighbors = sorted((other for other in hits if other is not hit and
                                -30 <= other.x - (hit.x + hit.width) < 110 and abs(other.y - hit.y) < 28),
                               key=lambda other: other.x)
            if neighbors:
                match = re.match(r"\D*(\d+)", neighbors[0].text)
                if match:
                    return int(match.group(1))
    return None


# ---- 顶部的体力 HUD（字很小，放大 3 倍后再识别）----

def read_stamina_hud(source: bytes | Frame) -> list[Hit]:
    left, top, scale = 280, 72, 3
    crop = _decoded(source).crop((left, top, 500, 140))
    crop = crop.resize((crop.width * scale, crop.height * scale), Image.Resampling.LANCZOS)
    return [Hit(hit.text, hit.score, left + hit.x // scale, top + hit.y // scale,
                hit.width // scale, hit.height // scale) for hit in _read_pixels(crop, 0.85)]


def _stamina_value(hits: list[Hit], *, doubled: bool) -> int | None:
    hud = [hit for hit in hits if 280 <= hit.x < 500 and 72 <= hit.y < 140]
    # “双倍体力”有时被拆成两行识别；只要出现双倍字样，这一帧就不能当作普通体力。
    if any("双倍" in hit.text for hit in hud) != doubled or not any("体力" in hit.text for hit in hud):
        return None
    labels = [hit for hit in hud if "体力" in hit.text]
    values = []
    for hit in hud:
        match = re.fullmatch(r"(?:(?:双倍)?体力[:：]?)?(\d{1,4})/(\d{1,4})", _squash(hit.text))
        if match and int(match.group(2)) > 0 and any(
                abs(label.y - hit.y) <= 20 and 0 <= hit.x - label.x < 160 for label in labels):
            values.append(int(match.group(1)))
    return values[0] if len(values) == 1 else None


def stamina(hits: list[Hit]) -> int | None:
    return _stamina_value(hits, doubled=False)


def double_stamina(hits: list[Hit]) -> int | None:
    return _stamina_value(hits, doubled=True)


# ---- 关卡地图右下角聊天框上方的蓝色页码 ----

def _unique_page(hits: list[Hit]) -> tuple[int, int] | None:
    pages = set()
    for hit in hits:
        match = re.fullmatch(r"(\d{1,2})\s*/\s*(\d{1,2})", hit.text)
        if match and 1 <= int(match[1]) <= int(match[2]):
            pages.add((int(match[1]), int(match[2])))
    return pages.pop() if len(pages) == 1 else None


def map_page(source: bytes | Frame, hits: list[Hit] | None = None) -> tuple[int, int] | None:
    """返回 (当前页, 总页数)；读不出或有歧义时返回 None。"""
    import cv2
    import numpy as np
    if hits is None:
        hits = read_text(source, (630 / 1600, 780 / 900, 970 / 1600, 890 / 900), min_score=0.6)
    page = _unique_page(hit for hit in hits if 755 <= hit.x + hit.width // 2 <= 845 and 790 <= hit.y <= 850)
    if page is not None:
        return page
    # 蓝底白字直接识别不可靠：只保留蓝色通道范围，反色放大后再读一次。
    footer = _decoded(source).crop((742, 796, 858, 860))
    hsv = cv2.cvtColor(np.asarray(footer), cv2.COLOR_RGB2HSV)
    blue = cv2.inRange(hsv, (90, 130, 150), (110, 255, 255))
    prepared = Image.fromarray(255 - blue).resize((348, 192)).convert("RGB")
    return _unique_page(_read_pixels(prepared, 0.75))


# ---- 地图上的橙色关卡编号 ----

_STAGE_NAME = re.compile(r"(?:\d+-\d+|BONUS)", re.I)


def stage_labels(source: bytes | Frame, target: str | None = None, *, complete: bool = False) -> list[Hit]:
    """识别地图中部的橙色关卡标签；给出 target 而第一遍没读到时，再用更严格的颜色范围补读一次。
    complete=True：第一遍连一个关卡名都没读到时，把第二遍读到的全部补上（火焰背景的地图第一遍读不全）。"""
    import cv2
    import numpy as np
    image = _decoded(source)
    if image.size != (1600, 900):
        image = image.resize((1600, 900))
    rgb = np.asarray(image.crop((170, 190, 1450, 760)))
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)

    def read_orange(lower, upper) -> list[Hit]:
        mask = cv2.inRange(hsv, lower, upper)
        enlarged = cv2.resize(255 - mask, None, fx=2, fy=2, interpolation=cv2.INTER_NEAREST)
        # 引擎自己会先丢掉置信度低于 0.5 的行，所以这里的下限放不进更弱的结果。
        return [Hit(hit.text, hit.score, 170 + hit.x // 2, 190 + hit.y // 2, hit.width // 2, hit.height // 2)
                for hit in _read_pixels(Image.fromarray(enlarged).convert("RGB"), 0.3)]

    labels = read_orange((5, 130, 130), (30, 255, 255))
    if target and not any(_squash(hit.text).upper() == target.upper() for hit in labels):
        # 标签下方的橙色图案会粘进数字。只保留亮色填充再读一遍，补上缺失的编号。
        labels.extend(hit for hit in read_orange((7, 220, 240), (24, 255, 255))
                      if _squash(hit.text).upper() == target.upper())
    elif complete and not any(_STAGE_NAME.fullmatch(_squash(hit.text)) for hit in labels):
        labels.extend(read_orange((7, 220, 240), (24, 255, 255)))
    return labels
