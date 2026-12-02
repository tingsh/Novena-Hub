"""Apply the reviewed homepage copy without replacing Wagtail media or editor work."""

# Editorial strings retain their reviewed wording.
# ruff: noqa: E501

from copy import deepcopy

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.content.models import NovenaHomePage

HERO_CHANGES = {
    "hero_tagline": ("From equipment to action", "Novena Platform"),
    "hero_title": ("Bring physical operations into view.", "The platform for physical operations."),
    "hero_subtitle": (
        "Connect field equipment to Novena Hub. Claim a Gateway, apply a device template, and give your team a clear view of what needs attention.",
        "See what is happening across sites, equipment, and teams—with the context to act.",
    ),
    "hero_cta_text": ("Request demo", "Sign up"),
    "hero_cta_url": ("/about/#contact", "/accounts/signup/"),
    "hero_secondary_cta_text": ("Sign up", "Request demo"),
    "hero_secondary_cta_url": ("/accounts/signup/", "/about/#contact"),
    "seo_title": ("Bring physical operations into view", "Physical operations platform"),
    "search_description": (
        "Novena connects field equipment to clear monitoring and alerts through Gateway claim, reusable templates, and Novena Hub.",
        "See sites, equipment, signals, and alerts in one clear operational view with Novena Platform.",
    ),
}

BODY_CHANGES = [
    (
        "marketing_media",
        {
            "eyebrow": ("Built for real operations", "The operating problem"),
            "title": ("See the site behind the signal.", "Start with the work on the ground."),
            "body": (
                "Operators need context from the field, not another wall of data. Novena starts with the equipment and people who keep a site running.",
                "Choose a site and an operational question. Give the team one shared view of the equipment and readings behind it.",
            ),
            "points": (
                [
                    "Start with one operational problem",
                    "Connect the equipment that matters",
                    "Review the first readings with the team",
                ],
                [],
            ),
            "link_text": ("See solutions", "Explore solutions"),
        },
    ),
    (
        "marketing_journey",
        {
            "eyebrow": ("From edge to evidence", "How Novena works"),
            "title": (
                "A clear path from equipment to a trusted reading.",
                "From the edge to an operating view.",
            ),
            "intro": (
                "Start with one useful signal. Carry its identity and context through each setup step.",
                "Four steps from the first connection to a useful dashboard.",
            ),
            "steps": (
                [
                    {
                        "number": "01",
                        "title": "Connect",
                        "detail": "Place a Gateway near the equipment and confirm field connectivity.",
                    },
                    {
                        "number": "02",
                        "title": "Claim",
                        "detail": "Assign the Gateway to the right team and site in Novena Hub.",
                    },
                    {
                        "number": "03",
                        "title": "Apply a template",
                        "detail": "Map device signals and units with a reusable template.",
                    },
                    {
                        "number": "04",
                        "title": "Trust the signal",
                        "detail": "Check freshness, thresholds, and a readable trend before operators act.",
                    },
                ],
                [
                    {"number": "01", "title": "Connect", "detail": "Connect a Gateway to supported equipment."},
                    {"number": "02", "title": "Claim", "detail": "Assign the Gateway to your team and site."},
                    {"number": "03", "title": "Apply a template", "detail": "Map readings to names and units."},
                    {"number": "04", "title": "Monitor", "detail": "See freshness, trends, and alerts in one view."},
                ],
            ),
        },
    ),
    (
        "marketing_media",
        {
            "title": ("Claim the Gateway. Keep the setup legible.", "Know where each reading comes from."),
            "body": (
                "Assign a Gateway to a site, then use device templates to give incoming readings a name, unit, and purpose.",
                "Gateway ownership, site assignment, and device templates give every signal its name, unit, and context.",
            ),
            "points": (
                ["Gateway ownership and site assignment", "Reusable device templates", "Readable signal freshness"],
                [],
            ),
        },
    ),
    (
        "marketing_photo_grid",
        {
            "title": ("One platform. Four practical starting points.", "Start where visibility matters most."),
            "intro": (
                "Choose a use case that makes the first site measurable.",
                "Energy, cold chain, manufacturing, or facilities—choose a first use case your team can verify.",
            ),
        },
    ),
    (
        "marketing_media",
        {
            "title": ("An alert is useful when someone knows what to do next.", "Spot changes that need attention."),
            "body": (
                "Bring exceptions into the operator's daily view and connect them to the equipment and site behind them.",
                "See the device and site behind an alert, then review the trend and decide what to do next.",
            ),
            "link_text": ("Discuss a pilot", "See how it works"),
            "link_url": ("/about/#contact", "/product/"),
        },
    ),
    (
        "final_cta",
        {
            "title": ("Prove value on one site.", "Put your first site in view."),
            "subtitle": (
                "A supervised pilot can begin with one Gateway, a focused equipment group, and a signal your team can verify.",
                "Create an account to begin setup. If you need help choosing a first equipment group, request a demo.",
            ),
            "primary_cta_text": ("Request demo", "Sign up"),
            "primary_cta_url": ("/about/#contact", "/accounts/signup/"),
            "secondary_cta_text": ("Sign up", "Request demo"),
            "secondary_cta_url": ("/accounts/signup/", "/about/#contact"),
        },
    ),
]


def matches_body(raw_blocks, *, updated):
    if len(raw_blocks) != len(BODY_CHANGES):
        return False
    ordered = [raw_blocks[1], raw_blocks[0], *raw_blocks[2:]] if updated else raw_blocks
    for block, (expected_type, changes) in zip(ordered, BODY_CHANGES, strict=True):
        if block["type"] != expected_type:
            return False
        if any(block["value"].get(field) != values[int(updated)] for field, values in changes.items()):
            return False
    return True


def updated_body(raw_blocks):
    updated = deepcopy(raw_blocks)
    for block, (_, changes) in zip(updated, BODY_CHANGES, strict=True):
        for field, (_, new_value) in changes.items():
            block["value"][field] = new_value
    updated[0], updated[1] = updated[1], updated[0]
    return updated


def matches_hero(home, *, updated):
    return all(getattr(home, field) == values[int(updated)] for field, values in HERO_CHANGES.items())


class Command(BaseCommand):
    help = "Preview or publish the reviewed homepage redesign copy without changing images."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Publish the update after guarded copy checks pass")

    def handle(self, *args, **options):
        with transaction.atomic():
            pages = list(NovenaHomePage.objects.live().select_for_update()[:2])
            if len(pages) != 1:
                raise CommandError("Expected exactly one live Novena homepage")
            home = pages[0]
            raw_blocks = home.body.raw_data
            if matches_hero(home, updated=True) and matches_body(raw_blocks, updated=True):
                self.stdout.write("Homepage already has the reviewed copy; no changes needed.")
                return
            if not matches_hero(home, updated=False) or not matches_body(raw_blocks, updated=False):
                raise CommandError(
                    "Homepage copy differs from the reviewed baseline. Review editor changes before applying."
                )
            if not options["apply"]:
                self.stdout.write(
                    "Homepage matches the reviewed baseline. Re-run with --apply to publish the redesign."
                )
                return

            for field, (_, new_value) in HERO_CHANGES.items():
                setattr(home, field, new_value)
            home.body = updated_body(raw_blocks)
            home.save_revision().publish()
        self.stdout.write(self.style.SUCCESS("Published the reviewed homepage copy; existing images are unchanged."))
