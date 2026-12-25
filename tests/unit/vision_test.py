import io
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from tiara.vision import Frame, VisionError, crop, crop_template, find_image, load_template, template_path


def png_bytes(image):
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


class VisionTest(unittest.TestCase):
    def test_frame_caches_decoded_image_pixels_and_png(self):
        image = Image.new("RGB", (32, 24), (20, 20, 20))
        ImageDraw.Draw(image).rectangle((8, 6, 15, 13), fill=(240, 20, 60))
        frame = Frame(png_bytes(image))
        self.assertIs(frame.image, frame.image)
        self.assertIs(frame.pixels, frame.pixels)
        self.assertEqual(frame.png, frame.png)
        self.assertEqual(frame.image.size, (32, 24))

    def test_template_path_and_crop_template_validate_inputs(self):
        image = Image.new("RGB", (40, 30), (10, 10, 10))
        ImageDraw.Draw(image).rectangle((10, 8, 25, 20), fill=(200, 40, 80))
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "target.png"
            self.assertEqual(crop_template(png_bytes(image), [0.25, 0.2, 0.75, 0.8], path), (20, 18))
            self.assertTrue(path.is_file())
            self.assertEqual(template_path(Path(temporary), "target.png"), path)
            with self.assertRaises(VisionError):
                template_path(Path(temporary), "../target.png")
            with self.assertRaises(VisionError):
                crop_template(png_bytes(image), [0, 0, 0.1, 0.1], path)

    def test_find_image_matches_template_and_reloads_replaced_template(self):
        screen = Image.new("RGB", (100, 80), (10, 10, 10))
        drawing = ImageDraw.Draw(screen)
        drawing.rectangle((30, 20, 49, 39), fill=(230, 40, 80))
        drawing.line((30, 20, 49, 39), fill=(40, 220, 100), width=2)
        drawing.line((49, 20, 30, 39), fill=(40, 100, 220), width=2)
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            path = directory / "target.png"
            crop_template(png_bytes(screen), [0.3, 0.25, 0.5, 0.5], path)
            found = find_image(png_bytes(screen), directory, "target.png", threshold=0.9)
            self.assertIsNotNone(found)
            self.assertAlmostEqual(found[0], 40, delta=2)
            self.assertAlmostEqual(found[1], 30, delta=2)

            replacement = Image.new("RGB", (12, 10), (30, 30, 30))
            ImageDraw.Draw(replacement).rectangle((1, 1, 10, 8), fill=(10, 220, 80))
            path.write_bytes(png_bytes(replacement))
            self.assertEqual(load_template(path).shape[:2], (10, 12))

    def test_crop_returns_pixels_and_origin(self):
        image = Image.new("RGB", (20, 10), (0, 0, 0))
        frame = Frame(png_bytes(image))
        part, left, top = crop(frame.pixels, (0.25, 0.2, 0.75, 0.8), 20, 10)
        self.assertEqual((left, top), (5, 2))
        self.assertEqual(part.shape[:2], (6, 10))


if __name__ == "__main__":
    unittest.main()
