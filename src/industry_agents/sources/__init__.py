"""Data sources that industry agents add on top of the mother's (one module per platform)."""

from .shops import SHOP_SOURCES, PrestaShopSource, ShopifySource, WooCommerceSource

__all__ = ["SHOP_SOURCES", "PrestaShopSource", "ShopifySource", "WooCommerceSource"]
