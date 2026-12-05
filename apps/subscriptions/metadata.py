from __future__ import annotations

import json
from collections.abc import Generator
from dataclasses import asdict, dataclass, field

from django.core.serializers.json import DjangoJSONEncoder
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from djstripe.enums import PlanInterval
from djstripe.models import Price, Product
from drf_spectacular.utils import inline_serializer
from rest_framework.fields import DictField

from apps.utils.billing import get_friendly_currency_amount

from .exceptions import SubscriptionConfigError
from .serializers import PriceSerializer, ProductSerializer


@dataclass
class ProductMetadata:
    """
    Metadata for a Stripe product.
    """

    stripe_id: str
    slug: str
    name: str
    features: list[str]
    price_displays: dict[str:str] = field(default_factory=dict)
    description: str = ""
    is_default: bool = False
    gateway_limit: int = 0
    device_limit: int = 0
    retention_days: int = 7
    telemetry_interval_seconds: float = 10.0

    @classmethod
    def from_stripe_product(cls, stripe_product: Product, **kwargs) -> ProductMetadata:
        defaults = dict(
            stripe_id=stripe_product.id, slug=slugify(stripe_product.name), name=stripe_product.name, features=[]
        )
        defaults.update(kwargs)
        return cls(**defaults)

    @classmethod
    def serializer(cls):
        """Serializer used for schema generation"""
        from drf_spectacular.utils import inline_serializer
        from rest_framework import serializers

        return inline_serializer(
            "ProductMetadata",
            {
                "stripe_id": serializers.CharField(),
                "slug": serializers.CharField(),
                "name": serializers.CharField(),
                "features": serializers.ListField(child=serializers.CharField()),
                "price_displays": serializers.DictField(child=serializers.CharField()),
                "description": serializers.CharField(),
                "is_default": serializers.BooleanField(),
                "gateway_limit": serializers.IntegerField(),
                "device_limit": serializers.IntegerField(),
                "retention_days": serializers.IntegerField(),
                "telemetry_interval_seconds": serializers.FloatField(),
            },
        )


@dataclass
class ProductWithMetadata:
    """
    Connects a Stripe product to its ProductMetadata.
    """

    product: Product
    metadata: ProductMetadata

    @property
    def stripe_id(self) -> str:
        return self.metadata.stripe_id or self.product.id

    def _get_price(self, interval: str, fail_hard: bool = True) -> Price | None:
        if self.product:
            try:
                return self.product.prices.get(recurring__interval=interval, recurring__interval_count=1, active=True)
            except (Price.DoesNotExist, Price.MultipleObjectsReturned):
                if fail_hard:
                    raise SubscriptionConfigError(
                        _(
                            f'Unable to select a "{interval}" plan for {self.product}. '
                            "Have you setup your Stripe objects and run ./manage.py bootstrap_subscriptions? "
                            "You can also hide this plan interval by removing it from ACTIVE_PLAN_INTERVALS in "
                            "apps/subscriptions/metadata.py"
                        )
                    ) from None
                else:
                    return None

    def get_price_display(self, price: Price) -> str:
        # if the price display info has been explicitly overridden, use that
        if price.recurring["interval"] in self.metadata.price_displays:
            return self.metadata.price_displays[price.recurring["interval"]]
        else:
            # otherwise get it from the price
            return get_friendly_currency_amount(price)

    def to_dict(self):
        """
        :return: a JSON-serializable dictionary for this object,
        usable in an API.
        """

        def _serialized_price_or_none(price):
            return PriceSerializer(price, context={"product_metadata": self}).data if price else None

        return {
            "product": ProductSerializer(self.product).data,
            "metadata": asdict(self.metadata),
            "active_prices": {
                interval: _serialized_price_or_none(self._get_price(interval, fail_hard=False))
                for interval in ACTIVE_PLAN_INTERVALS
            },
        }

    def to_json(self):
        return json.dumps(self.to_dict(), cls=DjangoJSONEncoder)

    @classmethod
    def serializer(cls):
        """Serializer used for schema generation"""
        return inline_serializer(
            "ProductWithMetadata",
            {
                "product": ProductSerializer(),
                "metadata": ProductMetadata.serializer(),
                "active_prices": DictField(child=PriceSerializer()),
            },
        )


@dataclass
class PlanIntervalMetadata:
    """
    Metadata for a Stripe product.
    """

    interval: str
    name: str
    help_text: str


def get_plan_name_for_interval(interval: str) -> str:
    return {
        PlanInterval.year: _("Annual"),
        PlanInterval.month: _("Monthly"),
        PlanInterval.week: _("Weekly"),
        PlanInterval.day: _("Daily"),
    }.get(interval, _("Custom"))


def get_help_text_for_interval(interval):
    return {
        PlanInterval.year: _("You're getting two months free by choosing an Annual plan!"),
        PlanInterval.month: _("Upgrade to annual pricing to get two free months."),
    }.get(interval, _("Good choice!"))


def get_active_plan_interval_metadata() -> list[PlanIntervalMetadata]:
    return [
        PlanIntervalMetadata(
            interval=interval,
            name=get_plan_name_for_interval(interval),
            help_text=get_help_text_for_interval(interval),
        )
        for interval in ACTIVE_PLAN_INTERVALS
    ]


# Active plan intervals. Only allowed values are "PlanInterval.month" and "PlanInterval.year"
# Remove one of them to only allow monthly/annual pricing.
# The first element is considered the default
ACTIVE_PLAN_INTERVALS = [
    PlanInterval.year,
    PlanInterval.month,
]


# These are the products that will be shown to users in the UI and allowed to be associated
# with plans on your side
ACTIVE_PRODUCTS = [
    ProductMetadata(
        stripe_id="prod_UiHJcACJMIlAqy",
        slug="starter",
        name=_("Starter"),
        description=_("Ideal for submetering pilots"),
        gateway_limit=1,
        device_limit=5,
        retention_days=7,
        telemetry_interval_seconds=10.0,
        features=[
            _("1 Edge Gateway"),
            _("Up to 5 Devices"),
            _("7-Day Visible Telemetry History"),
            _("Email Threshold Alerts"),
        ],
    ),
    ProductMetadata(
        stripe_id="prod_UiHLBoQ2Z8HDNu",
        slug="business",
        name=_("Business"),
        description=_("Full energy automation for SMEs"),
        is_default=True,
        gateway_limit=3,
        device_limit=20,
        retention_days=30,
        telemetry_interval_seconds=5.0,
        features=[
            _("3 Edge Gateways"),
            _("Up to 20 Devices"),
            _("30-Day Visible Telemetry History"),
            _("AI Anomaly Detection"),
            _("EEG Grant Ready Docs"),
        ],
    ),
    ProductMetadata(
        stripe_id="prod_UiHMGVWikKZ2Rg",
        slug="enterprise",
        name=_("Enterprise"),
        description=_("For large industrial operations"),
        gateway_limit=9999,
        device_limit=100,
        retention_days=90,
        telemetry_interval_seconds=1.0,
        features=[
            _("Unlimited Gateways"),
            _("Up to 100 Devices"),
            _("90-Day Visible Telemetry History"),
            _("Multi-site Management"),
            _("SLA Support"),
        ],
    ),
]

ACTIVE_PRODUCTS_BY_ID = {p.stripe_id: p for p in ACTIVE_PRODUCTS}


def get_active_products_with_metadata() -> Generator[ProductWithMetadata]:
    # if we have set active products in metadata then filter the full list
    if ACTIVE_PRODUCTS:
        for product_meta in ACTIVE_PRODUCTS:
            try:
                yield ProductWithMetadata(
                    product=Product.objects.get(id=product_meta.stripe_id),
                    metadata=product_meta,
                )
            except Product.DoesNotExist:
                raise SubscriptionConfigError(
                    _(
                        f'No Product with ID "{product_meta.stripe_id}" found! '
                        f'This is coming from the "{product_meta.name}" Product in the ACTIVE_PRODUCTS variable '
                        f"in metadata.py. "
                        f"Please make sure that all products in ACTIVE_PRODUCTS have a valid stripe_id and that "
                        f"you have synced your Product database with Stripe."
                    )
                ) from None
    else:
        # otherwise just use whatever is in the DB
        active_products = Product.objects.filter(active=True)
        if active_products.exists():
            for product in active_products:
                yield ProductWithMetadata(
                    product=product,
                    metadata=ACTIVE_PRODUCTS_BY_ID.get(product.id, ProductMetadata.from_stripe_product(product)),
                )
        else:
            raise SubscriptionConfigError(
                _(
                    "It looks like you do not have any Products in your database. "
                    "In order to use subscriptions you first have to setup Stripe billing and sync it "
                    "with your local data."
                )
            )


def get_product_with_metadata(djstripe_product: Product) -> ProductWithMetadata:
    if djstripe_product.id in ACTIVE_PRODUCTS_BY_ID:
        return ProductWithMetadata(product=djstripe_product, metadata=ACTIVE_PRODUCTS_BY_ID[djstripe_product.id])
    # Custom is sold and provisioned by Novena staff. It has no public price or checkout.
    if (djstripe_product.metadata or {}).get("novena_plan") == "custom":
        return ProductWithMetadata(
            product=djstripe_product,
            metadata=ProductMetadata(
                stripe_id=djstripe_product.id,
                slug="custom",
                name=_("Custom"),
                features=[_("Staff-approved per-device telemetry allowance")],
                gateway_limit=9999,
                device_limit=9999,
                retention_days=90,
                telemetry_interval_seconds=1.0,
            ),
        )
    else:
        return ProductWithMetadata(
            product=djstripe_product, metadata=ProductMetadata.from_stripe_product(djstripe_product)
        )
