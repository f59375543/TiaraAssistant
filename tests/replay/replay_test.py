import json
import unittest
from pathlib import Path

from tiara.ocr import Hit
from tiara.tasks.parsers import parse_cards, selected_card
from tiara.config import FLOWS
from tiara.tasks.flows import HANDLERS


class ReplayTest(unittest.TestCase):
    def test_every_configured_flow_has_a_handler(self):
        self.assertEqual(set(HANDLERS), set(FLOWS))
        for name, domain in HANDLERS.items():
            self.assertTrue(callable(getattr(domain, name)))

    def test_expedition_fixture_parses_selectable_and_running_cards(self):
        fixture = json.loads((Path(__file__).parent / "expeditions_fixture.json").read_text(encoding="utf-8"))
        hits = [Hit(**value) for value in fixture["hits"]]
        cards = parse_cards(hits)
        self.assertEqual([card.name for card in cards], ["远征一", "远征二"])
        self.assertEqual(cards[0].state, "selectable")
        self.assertEqual(cards[1].state, "running")
        self.assertIs(selected_card(cards, cards[0].button), cards[0])


if __name__ == "__main__":
    unittest.main()
