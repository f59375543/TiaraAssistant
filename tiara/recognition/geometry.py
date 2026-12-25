from typing import TypeAlias


Region: TypeAlias = tuple[float, float, float, float]


def crop_region(pixels, region: Region, width: int, height: int):
    left = int(region[0] * width)
    top = int(region[1] * height)
    return pixels[top:int(region[3] * height), left:int(region[2] * width)], left, top


def scale_logical_point(x: float, y: float, width: int, height: int):
    return (
        min(width - 1, max(0, round(x * width / 1600))),
        min(height - 1, max(0, round(y * height / 900))),
    )


def scale_ratio_point(x: float, y: float, width: int, height: int):
    return (
        min(width - 1, max(0, round(x * width))),
        min(height - 1, max(0, round(y * height))),
    )
