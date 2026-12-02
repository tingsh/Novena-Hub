"""Guard the targeted public homepage copy update."""

from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.content.management.commands.bootstrap_marketing import journey
from apps.content.management.commands.refine_marketing_homepage import HEADINGS
from apps.content.management.commands.update_marketing_homepage import (
    BODY_CHANGES,
    HERO_CHANGES,
    matches_body,
    matches_hero,
    updated_body,
)


class MarketingHomepageUpdateTests(SimpleTestCase):
    def setUp(self):
        self.raw = [
            {
                "id": f"block-{index}",
                "type": block_type,
                "value": {**{field: values[0] for field, values in changes.items()}, "image": index + 100},
            }
            for index, (block_type, changes) in enumerate(BODY_CHANGES)
        ]

    def test_update_reorders_journey_and_preserves_media_references(self):
        result = updated_body(self.raw)

        self.assertTrue(matches_body(self.raw, updated=False))
        self.assertTrue(matches_body(result, updated=True))
        self.assertEqual(result[0]["type"], "marketing_journey")
        self.assertEqual(result[1]["value"]["image"], 100)
        self.assertEqual(result[2]["value"]["image"], 102)
        self.assertEqual(result[4]["value"]["image"], 104)
        self.assertEqual(result[1]["id"], "block-0")
        self.assertFalse(matches_body(result, updated=False))

    def test_editor_copy_change_blocks_update(self):
        self.raw[0]["value"]["title"] = "Editor revised headline"
        self.assertFalse(matches_body(self.raw, updated=False))

    def test_hero_guard_and_bootstrap_journey_match(self):
        home = SimpleNamespace(**{field: values[0] for field, values in HERO_CHANGES.items()})
        self.assertTrue(matches_hero(home, updated=False))
        home.hero_title = "Editor headline"
        self.assertFalse(matches_hero(home, updated=False))

        seeded = journey()["value"]
        for field, (_, new_value) in BODY_CHANGES[1][1].items():
            if field != "title":
                self.assertEqual(seeded[field], new_value)
        self.assertEqual(seeded["title"], HEADINGS[0][2])
