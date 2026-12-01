from django import template
from django.conf import settings
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django_vite.core.asset_loader import DjangoViteAssetLoader

register = template.Library()


@register.simple_tag
def vite_stylesheet(entry_path, css_path):
    """Load Vite CSS before rendering in dev, while retaining manifest assets in production."""
    loader = DjangoViteAssetLoader.instance()
    if settings.DJANGO_VITE["default"]["dev_mode"]:
        return format_html('<link rel="stylesheet" href="{}">', loader.generate_vite_asset_url(css_path))
    return mark_safe(loader.generate_vite_asset(entry_path))
