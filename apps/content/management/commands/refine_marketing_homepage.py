"""Reorder the homepage sections and remove punctuation from their headings."""

from copy import deepcopy

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.content.management.commands.update_marketing_homepage import matches_body, matches_hero
from apps.content.models import NovenaHomePage

OLD_HERO_TITLE = "The platform for physical operations."
NEW_HERO_TITLE = "The platform for physical operations"
HEADINGS = (
    ("marketing_journey", "From the edge to an operating view.", "From the edge to an operating view"),
    ("marketing_media", "Start with the work on the ground.", "Start with the work on the ground"),
    ("marketing_media", "Know where each reading comes from.", "Know where each reading comes from"),
    ("marketing_photo_grid", "Start where visibility matters most.", "Start where visibility matters most"),
    ("marketing_media", "Spot changes that need attention.", "Spot changes that need attention"),
    ("final_cta", "Put your first site in view.", "Put your first site in view"),
)


def matches_refined_body(blocks):
    if len(blocks) != len(HEADINGS):
        return False
    ordered = (HEADINGS[1], HEADINGS[0], *HEADINGS[2:])
    return all(
        block["type"] == block_type and block["value"].get("title") == title
        for block, (block_type, _, title) in zip(blocks, ordered, strict=True)
    )


class Command(BaseCommand):
    help = "Preview or publish the homepage section reorder and heading punctuation update."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Publish after checking the existing copy")

    def handle(self, *args, **options):
        with transaction.atomic():
            pages = list(NovenaHomePage.objects.live().select_for_update()[:2])
            if len(pages) != 1:
                raise CommandError("Expected exactly one live Novena homepage")
            home = pages[0]
            raw_blocks = home.body.raw_data
            if home.hero_title == NEW_HERO_TITLE and matches_refined_body(raw_blocks):
                self.stdout.write("Homepage already has the refined order and headings; no changes needed.")
                return
            if (
                home.hero_title != OLD_HERO_TITLE
                or not matches_hero(home, updated=True)
                or not matches_body(raw_blocks, updated=True)
            ):
                raise CommandError(
                    "Homepage differs from the reviewed baseline. Review editor changes before applying."
                )
            if not options["apply"]:
                self.stdout.write("Homepage matches the reviewed baseline. Re-run with --apply to publish.")
                return

            updated = deepcopy(raw_blocks)
            for block, (_, old_title, new_title) in zip(updated, HEADINGS, strict=True):
                if block["value"]["title"] != old_title:
                    raise CommandError("A homepage heading changed during preparation; review before applying.")
                block["value"]["title"] = new_title
            updated[0], updated[1] = updated[1], updated[0]
            home.hero_title = NEW_HERO_TITLE
            home.body = updated
            home.save_revision().publish()
        self.stdout.write(self.style.SUCCESS("Published the reordered homepage with unpunctuated headings."))
