import io
import re
from dataclasses import dataclass
from functools import lru_cache
from threading import Lock

from PIL import Image

from tiara import timings

from .frame import Frame


@dataclass(frozen=True)
class Hit:
    text: str
    score: float
    x: int
    y: int
    width: int
    height: int


_legacy_upscale = False
_engine_lock = Lock()


def set_legacy_upscale(enabled):
    global _legacy_upscale
    _legacy_upscale = bool(enabled)


@lru_cache(maxsize=2)
def _create_engine(legacy_upscale):
    from rapidocr import RapidOCR

    params = {"Global.log_level": "ERROR"}
    if not legacy_upscale:
        params.update({"Det.limit_type": "max", "Det.limit_side_len": 4000})
    return RapidOCR(params=params)


def _engine():
    with _engine_lock:
        return _create_engine(_legacy_upscale)


def warm_up():
    _engine()


def _decoded(source):
    if isinstance(source, Frame):
        return source.image
    with Image.open(io.BytesIO(source)) as image:
        return image.convert("RGB")


def _squash(text):
    return re.sub(r"\s+", "", text)


def _read_pixels(image, min_score, left=0, top=0):
    result = _engine()(image)
    if getattr(result, "elapse_list", None):
        timings.add("ocr", sum(result.elapse_list))
    texts = result.txts if result.txts is not None else []
    boxes = result.boxes if result.boxes is not None else []
    scores = result.scores if result.scores is not None else []
    hits = []
    for value, box, score in zip(texts, boxes, scores):
        if float(score) < min_score:
            continue
        xs = [int(point[0]) for point in box]
        ys = [int(point[1]) for point in box]
        hits.append(
            Hit(
                str(value).strip(),
                float(score),
                left + min(xs),
                top + min(ys),
                max(xs) - min(xs),
                max(ys) - min(ys),
            )
        )
    return hits


def read_text(source, region=(0, 0, 1, 1), *, min_score=0.75):
    image = _decoded(source)
    width, height = image.size
    left, top = round(region[0] * width), round(region[1] * height)
    crop = image.crop((
        left,
        top,
        round(region[2] * width),
        round(region[3] * height),
    ))
    return _read_pixels(crop, min_score, left, top)


def find_text(hits, needle):
    needle = _squash(needle).casefold()
    return next((hit for hit in hits if needle in _squash(hit.text).casefold()), None)


def integer_after(hits, label):
    for hit in hits:
        text = _squash(hit.text)
        match = re.search(re.escape(label) + r"[^0-9]*(\d+)", text)
        if match:
            return int(match.group(1))
        if label in text:
            neighbors = sorted(
                (
                    other
                    for other in hits
                    if other is not hit
                    and -30 <= other.x - (hit.x + hit.width) < 110
                    and abs(other.y - hit.y) < 28
                ),
                key=lambda other: other.x,
            )
            if neighbors:
                match = re.match(r"\D*(\d+)", neighbors[0].text)
                if match:
                    return int(match.group(1))
    return None


def read_stamina_hud(source):
    left, top, scale = 280, 72, 3
    crop = _decoded(source).crop((left, top, 500, 140))
    crop = crop.resize((crop.width * scale, crop.height * scale), Image.Resampling.LANCZOS)
    return [
        Hit(
            hit.text,
            hit.score,
            left + hit.x // scale,
            top + hit.y // scale,
            hit.width // scale,
            hit.height // scale,
        )
        for hit in _read_pixels(crop, 0.85)
    ]


def _stamina_value(hits, *, doubled):
    hud = [hit for hit in hits if 280 <= hit.x < 500 and 72 <= hit.y < 140]
    if any("双倍" in hit.text for hit in hud) != doubled or not any("体力" in hit.text for hit in hud):
        return None
    labels = [hit for hit in hud if "体力" in hit.text]
    values = []
    for hit in hud:
        match = re.fullmatch(
            r"(?:(?:双倍)?体力[:：]?)?(\d{1,4})/(\d{1,4})",
            _squash(hit.text),
        )
        if match and int(match.group(2)) > 0 and any(
            abs(label.y - hit.y) <= 20 and 0 <= hit.x - label.x < 160
            for label in labels
        ):
            values.append(int(match.group(1)))
    return values[0] if len(values) == 1 else None


def stamina(hits):
    return _stamina_value(hits, doubled=False)


def double_stamina(hits):
    return _stamina_value(hits, doubled=True)


def _unique_page(hits):
    pages = set()
    for hit in hits:
        match = re.fullmatch(r"(\d{1,2})\s*/\s*(\d{1,2})", hit.text)
        if match and 1 <= int(match[1]) <= int(match[2]):
            pages.add((int(match[1]), int(match[2])))
    return pages.pop() if len(pages) == 1 else None


def map_page(source, hits=None):
    import cv2
    import numpy as np

    if hits is None:
        hits = read_text(
            source,
            (630 / 1600, 780 / 900, 970 / 1600, 890 / 900),
            min_score=0.6,
        )
    page = _unique_page(
        hit for hit in hits
        if 755 <= hit.x + hit.width // 2 <= 845 and 790 <= hit.y <= 850
    )
    if page is not None:
        return page
    # Keep the blue background and scrolling chat outside the page digits.
    footer = _decoded(source).crop((754, 806, 846, 853))
    hsv = cv2.cvtColor(np.asarray(footer), cv2.COLOR_RGB2HSV)
    blue = cv2.inRange(hsv, (90, 130, 150), (110, 255, 255))
    prepared = Image.fromarray(255 - blue).resize((footer.width * 3, footer.height * 3)).convert("RGB")
    return _unique_page(_read_pixels(prepared, 0.75))


STAGE_NAME = re.compile(r"(?:\d+-\d+|BONUS)", re.I)


def stage_labels(source, target=None, *, complete=False):
    import cv2
    import numpy as np

    image = _decoded(source)
    if image.size != (1600, 900):
        image = image.resize((1600, 900))
    rgb = np.asarray(image.crop((170, 190, 1450, 760)))
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)

    def read_orange(lower, upper):
        mask = cv2.inRange(hsv, lower, upper)
        enlarged = cv2.resize(255 - mask, None, fx=2, fy=2, interpolation=cv2.INTER_NEAREST)
        return [
            Hit(
                hit.text,
                hit.score,
                170 + hit.x // 2,
                190 + hit.y // 2,
                hit.width // 2,
                hit.height // 2,
            )
            for hit in _read_pixels(Image.fromarray(enlarged).convert("RGB"), 0.3)
        ]

    labels = read_orange((5, 130, 130), (30, 255, 255))
    if complete and not any(STAGE_NAME.fullmatch(_squash(hit.text)) for hit in labels):
        labels.extend(read_orange((7, 220, 240), (24, 255, 255)))
    elif target and not any(_squash(hit.text).upper() == target.upper() for hit in labels):
        labels.extend(
            hit
            for hit in read_orange((7, 220, 240), (24, 255, 255))
            if _squash(hit.text).upper() == target.upper()
        )
    return labels
