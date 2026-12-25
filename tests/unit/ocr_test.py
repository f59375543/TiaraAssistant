import unittest

from tiara.ocr import Hit, _unique_page, double_stamina, find_text, integer_after, map_page, stamina


class OcrTest(unittest.TestCase):
    def test_find_text_ignores_spacing_and_case(self):
        hits = [Hit("  Hello  World ", 0.9, 10, 10, 80, 20)]
        self.assertIs(find_text(hits, "helloworld"), hits[0])
        self.assertIsNone(find_text(hits, "missing"))

    def test_integer_after_reads_inline_and_neighbor_values(self):
        self.assertEqual(
            integer_after([Hit("金币：123", 0.9, 0, 0, 60, 20)], "金币"),
            123,
        )
        self.assertEqual(
            integer_after([
                Hit("体力", 0.9, 300, 80, 40, 20),
                Hit("42", 0.9, 360, 82, 20, 18),
            ], "体力"),
            42,
        )
        self.assertIsNone(integer_after([Hit("体力", 0.9, 300, 80, 40, 20)], "体力"))

    def test_stamina_and_double_stamina_are_distinguished(self):
        normal = [Hit("体力:42/100", 0.95, 300, 80, 120, 20)]
        doubled = [Hit("双倍体力:12/50", 0.95, 300, 80, 140, 20)]
        self.assertEqual(stamina(normal), 42)
        self.assertIsNone(double_stamina(normal))
        self.assertEqual(double_stamina(doubled), 12)
        self.assertIsNone(stamina(doubled))

    def test_map_page_requires_one_valid_page(self):
        hits = [Hit("2 / 4", 0.9, 780, 800, 20, 20)]
        self.assertEqual(map_page(b"", hits=hits), (2, 4))
        self.assertIsNone(_unique_page(hits + [Hit("3/4", 0.9, 780, 820, 20, 20)]))


if __name__ == "__main__":
    unittest.main()
