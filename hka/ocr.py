from __future__ import annotations

import io
import re
from dataclasses import dataclass
from functools import lru_cache

from PIL import Image

from . import timings
from .vision import ImageFrame


@dataclass(frozen=True)
class TextHit:
    text: str
    score: float
    x: int
    y: int
    width: int
    height: int


_legacy_upscale = False


def set_legacy_upscale(enabled: bool) -> None:
    """Choose the detector input scale for every later read.

    By default a crop is detected at its own size. The library's stock rule
    enlarges every crop whose short side is under 736 px, which makes a thin
    text strip cost more to detect than the whole screen. Flows that need
    larger glyphs enlarge their crop themselves. Screens whose small glyphs are
    only found the old way keep it through runtime.ocr_legacy_upscale.
    """
    global _legacy_upscale
    _legacy_upscale = bool(enabled)


@lru_cache(maxsize=2)
def _engine(legacy_upscale: bool):
    try:
        from rapidocr import RapidOCR
    except ImportError as exc:
        raise RuntimeError("OCR 未安装，请执行 pip install -e .") from exc
    # 4000 is above the widest input the flows produce, so nothing is shrunk.
    if not legacy_upscale:
        return RapidOCR(params={"Det.limit_type": "max", "Det.limit_side_len": 4000})
    return RapidOCR()


def warm_up() -> None:
    """Load the models now so the first task does not wait for them."""
    _engine(_legacy_upscale)


def _decoded(source: bytes | ImageFrame) -> Image.Image:
    if isinstance(source, ImageFrame):
        return source.image
    with Image.open(io.BytesIO(source)) as image:
        return image.convert("RGB")


def read_text(source: bytes | ImageFrame, region: tuple[float, float, float, float] = (0, 0, 1, 1),
              *, min_score: float = 0.75) -> list[TextHit]:
    image = _decoded(source)
    width, height = image.size
    left, top = round(region[0] * width), round(region[1] * height)
    right, bottom = round(region[2] * width), round(region[3] * height)
    crop = image.crop((left, top, right, bottom))
    return _read_pixels(crop, min_score, left, top)


def _read_pixels(crop: Image.Image, min_score: float, left: int = 0, top: int = 0) -> list[TextHit]:
    result = _engine(_legacy_upscale)(crop)
    if result.elapse_list:
        timings.add("ocr", sum(result.elapse_list))
    hits = []
    texts = result.txts if result.txts is not None else []
    boxes = result.boxes if result.boxes is not None else []
    scores = result.scores if result.scores is not None else []
    for value, box, score in zip(texts, boxes, scores):
        if float(score) < min_score:
            continue
        xs = [int(point[0]) for point in box]
        ys = [int(point[1]) for point in box]
        hits.append(TextHit(str(value).strip(), float(score), left + min(xs), top + min(ys),
                            max(xs) - min(xs), max(ys) - min(ys)))
    return hits


def find_text(hits: list[TextHit], needle: str) -> TextHit | None:
    needle = re.sub(r"\s+", "", needle).casefold()
    return next((hit for hit in hits if needle in re.sub(r"\s+", "", hit.text).casefold()), None)


def integer_after(hits: list[TextHit], label: str) -> int | None:
    for hit in hits:
        text = re.sub(r"\s+", "", hit.text)
        match = re.search(re.escape(label) + r"[^0-9]*(\d+)", text)
        if match:
            return int(match.group(1))
        if label in text:
            neighbors = sorted((other for other in hits if other is not hit and
                                -30 <= other.x - (hit.x + hit.width) < 110 and
                                abs(other.y - hit.y) < 28), key=lambda other: other.x)
            if neighbors:
                match = re.match(r"\D*(\d+)", neighbors[0].text)
                if match:
                    return int(match.group(1))
    return None


def read_stamina_hud(source: bytes | ImageFrame) -> list[TextHit]:
    """Enlarge the small HUD with padding, preserving 1600×900 coordinates."""
    left, top, right, bottom = 280, 72, 500, 140
    scale = 3
    crop = _decoded(source).crop((left, top, right, bottom))
    crop = crop.resize((crop.width * scale, crop.height * scale), Image.Resampling.LANCZOS)
    return [TextHit(hit.text, hit.score, left + hit.x // scale, top + hit.y // scale,
                    hit.width // scale, hit.height // scale)
            for hit in _read_pixels(crop, 0.85)]


def _stamina_value(hits: list[TextHit], *, doubled: bool) -> int | None:
    hud = [hit for hit in hits if 280 <= hit.x < 500 and 72 <= hit.y < 140]
    # Sometimes OCR splits the pink label into "双倍" and "体力".
    # A frame with any double label must never be ordinary stamina.
    is_double = any("双倍" in hit.text for hit in hud)
    if is_double != doubled or not any("体力" in hit.text for hit in hud):
        return None
    values = []
    labels = [hit for hit in hud if "体力" in hit.text]
    for hit in hud:
        text = re.sub(r"\s+", "", hit.text)
        match = re.fullmatch(r"(?:(?:双倍)?体力[:：]?)?(\d{1,4})/(\d{1,4})", text)
        if match and int(match.group(2)) > 0 and any(
                abs(label.y - hit.y) <= 20 and 0 <= hit.x - label.x < 160 for label in labels):
            values.append(int(match.group(1)))
    return values[0] if len(values) == 1 else None


def stamina(hits: list[TextHit]) -> int | None:
    return _stamina_value(hits, doubled=False)


def double_stamina(hits: list[TextHit]) -> int | None:
    return _stamina_value(hits, doubled=True)


def map_page(source: bytes | ImageFrame, hits: list[TextHit] | None = None) -> tuple[int, int] | None:
    """Read the blue page counter above the scrolling chat in 1600×900 space."""
    import cv2
    import numpy as np

    def unique_page(candidates):
        pages = set()
        for hit in candidates:
            match = re.fullmatch(r"(\d{1,2})\s*/\s*(\d{1,2})", hit.text)
            if match:
                current, total = map(int, match.groups())
                if 1 <= current <= total:
                    pages.add((current, total))
        return pages.pop() if len(pages) == 1 else None

    if hits is None:
        hits = read_text(source, (630 / 1600, 780 / 900, 970 / 1600, 890 / 900), min_score=0.6)
    page = unique_page(h for h in hits if 755 <= h.x + h.width // 2 <= 845 and 790 <= h.y <= 850)
    if page is not None:
        return page
    footer = _decoded(source).crop((742, 796, 858, 860))
    hsv = cv2.cvtColor(np.asarray(footer), cv2.COLOR_RGB2HSV)
    blue = cv2.inRange(hsv, (90, 130, 150), (110, 255, 255))
    prepared = Image.fromarray(255 - blue).resize((348, 192)).convert("RGB")
    return unique_page(_read_pixels(prepared, 0.75))


def stage_labels(source: bytes | ImageFrame, target: str | None = None) -> list[TextHit]:
    """Read orange stage numbers on a colorful map in 1600×900 space."""
    import cv2
    import numpy as np

    image = _decoded(source)
    if image.size != (1600, 900):
        image = image.resize((1600, 900))
    rgb = np.asarray(image.crop((170, 190, 1450, 760)))
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    def read_orange(lower, upper):
        orange = cv2.inRange(hsv, lower, upper)
        prepared = cv2.resize(255 - orange, None, fx=2, fy=2, interpolation=cv2.INTER_NEAREST)
        # The engine drops lines scoring under 0.5 before returning, so this
        # floor cannot admit anything weaker than that.
        hits = _read_pixels(Image.fromarray(prepared).convert("RGB"), 0.3)
        return [TextHit(hit.text, hit.score, 170 + hit.x // 2, 190 + hit.y // 2,
                        hit.width // 2, hit.height // 2) for hit in hits]

    labels = read_orange((5, 130, 130), (30, 255, 255))
    if target and not any(re.sub(r"\s+", "", h.text).upper() == target.upper() for h in labels):
        # Orange artwork behind a caption can merge into its digits. Keep
        # only the bright caption fill in a second pass for the missing name.
        labels.extend(h for h in read_orange((7, 220, 240), (24, 255, 255))
                      if re.sub(r"\s+", "", h.text).upper() == target.upper())
    return labels
