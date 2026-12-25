import io

import cv2
import numpy as np
from PIL import Image


class FrameError(RuntimeError):
    pass


class Frame:
    def __init__(self, png=None, *, image=None):
        self._png = png
        self._image = image
        self._pixels = None

    @property
    def image(self):
        if self._image is None:
            try:
                with Image.open(io.BytesIO(self._png)) as source:
                    self._image = source.convert("RGB")
            except (OSError, ValueError, SyntaxError) as exc:
                raise FrameError(f"无法解码截图: {exc}") from exc
        return self._image

    @property
    def png(self):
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
