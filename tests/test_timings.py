import unittest

from hka import timings


class TimingsTests(unittest.TestCase):
    def test_accumulates_per_kind_and_resets(self):
        timings.reset()
        timings.add("screenshot", 0.5)
        timings.add("ocr", 1.25)
        timings.add("ocr", -1)
        self.assertEqual(timings.snapshot(), {"screenshot_calls": 1, "screenshot_seconds": 0.5,
                                              "ocr_calls": 2, "ocr_seconds": 1.25})
        timings.reset()
        self.assertEqual(timings.snapshot(), {"screenshot_calls": 0, "screenshot_seconds": 0.0,
                                              "ocr_calls": 0, "ocr_seconds": 0.0})

    def test_unknown_kind_is_rejected(self):
        with self.assertRaises(KeyError):
            timings.add("sleep", 1.0)
