"""Shop connectors of e-commerce agents (industry_agents.ecommerce.EcommerceAgent declares them).

Skeletons: credentials and statuses work, the tools are still to build. A
connector must reach the shop's own address (destination_fields) only through
user_sources.safe_http.SafeHttpClient, never a plain HTTP client.
"""

from __future__ import annotations

from typing import ClassVar

from agentcore.sources.accounts import AccountSource, CredentialField, OAuthBinding, oauth_binding


class ShopifySource(AccountSource):
    id: ClassVar[str] = "shopify"
    name: ClassVar[str] = "Shopify"
    description: ClassVar[str] = (
        "Własne dane sprzedażowe ze sklepu Shopify (Admin API): zamówienia, przychód, średnia wartość "
        "zamówienia, sprzedaż produktów i wariantów, nowi i powracający klienci, rabaty i zwroty w czasie. "
        "Używaj, gdy trzeba sprawdzić, czy trendy i kampanie przekładają się na realną sprzedaż oraz które "
        "produkty rosną, a które tracą. "
        "Ograniczenia: bez uprawnienia read_all_orders widać tylko zamówienia z ostatnich 60 dni, a kwoty są "
        "w walucie sklepu; bez podłączonego sklepu poproś o eksport zamówień (CSV)."
    )
    capabilities: ClassVar[list[str]] = [
        "Zamówienia, przychód i średnia wartość zamówienia (AOV) w czasie",
        "Sprzedaż produktów, wariantów i kolekcji",
        "Nowi i powracający klienci",
        "Rabaty, kody rabatowe, zwroty i stany magazynowe",
    ]
    homepage: ClassVar[str] = "https://www.shopify.com/"
    docs_url: ClassVar[str] = "https://shopify.dev/docs/api/admin-graphql"
    # Filled by installing the platform's Shopify app (not built yet); the typed access_token of a
    # legacy custom app is the alternative until then
    oauth: ClassVar[OAuthBinding | None] = oauth_binding(None, oauth_refresh_token="refresh_token")
    # Admin API: X-Shopify-Access-Token (shpat_...) against <shop>.myshopify.com.
    # Two ways in, so the token fields are alternatives:
    #  * the platform's own app (OAuth install). Apps created from 2026-12-01
    #    (public apps from 2026-04-01) must use expiring offline tokens: the access
    #    token lives 1 hour and is renewed with a refresh token valid 90 days, so
    #    the connector keeps the newest refresh token and refreshes at least once
    #    every 90 days;
    #  * an existing admin-created custom app, whose token never expires. New ones
    #    can no longer be made, and Dev Dashboard apps get 24-hour tokens, so a
    #    pasted token only works from such a legacy app.
    credential_fields: ClassVar[list[CredentialField]] = [
        CredentialField(
            key="shop_domain",
            label="Domena sklepu (.myshopify.com)",
            secret=False,
            help=(
                "Stały adres sklepu w formacie nazwa-sklepu.myshopify.com (Ustawienia → Domeny), "
                "a nie własna domena sklepu."
            ),
        ),
        CredentialField(
            key="oauth_refresh_token",
            label="Instalacja aplikacji platformy w sklepie (token OAuth)",
            secret=True,
            required=False,
            group="shopify_auth",
            help=(
                "Zapisywany automatycznie po zainstalowaniu w sklepie aplikacji platformy i zatwierdzeniu "
                "dostępu tylko do odczytu; platforma sama odnawia z niego godzinny token dostępu. Wystarczy "
                "to albo token istniejącej aplikacji niestandardowej."
            ),
        ),
        CredentialField(
            key="access_token",
            label="Token dostępu Admin API (istniejąca aplikacja niestandardowa)",
            secret=True,
            required=False,
            group="shopify_auth",
            help=(
                "Alternatywa: token Admin API (shpat_...) aplikacji niestandardowej utworzonej wcześniej "
                "w panelu Shopify; nowych takich aplikacji nie można już tworzyć, a token można odsłonić tylko "
                "raz (w razie potrzeby wygeneruj nowy). Wystarczą zakresy tylko do odczytu: read_orders, "
                "read_products, read_customers, read_inventory, a dla zamówień starszych niż 60 dni także "
                "read_all_orders."
            ),
        ),
    ]
    # Only <name>.myshopify.com is accepted, so the tokens can only ever reach Shopify's own hosts
    destination_fields: ClassVar[tuple[str, ...]] = ("shop_domain",)
    planned_tools: ClassVar[list[str]] = [
        "shopify_sales_series: liczba zamówień, przychód lub średnia wartość zamówienia w czasie jako szereg "
        "[{period, value}]",
        "shopify_top_products: najlepiej i najsłabiej sprzedające się produkty za okres, ze zmianą do "
        "poprzedniego okresu (top N)",
        "shopify_customers_series: nowi i powracający klienci w czasie jako szeregi [{period, value}]",
    ]


class WooCommerceSource(AccountSource):
    id: ClassVar[str] = "woocommerce"
    name: ClassVar[str] = "WooCommerce"
    description: ClassVar[str] = (
        "Własne dane sprzedażowe ze sklepu WooCommerce (WordPress) przez REST API: zamówienia, przychód, "
        "liczba sprzedanych sztuk, najlepiej sprzedające się produkty i kategorie, kupony i klienci w czasie. "
        "Używaj, gdy trzeba zestawić trendy rynkowe i kampanie z realną sprzedażą sklepu. "
        "Ograniczenia: przychód zależy od tego, które statusy zamówień liczą się jako sprzedaż (bez "
        "anulowanych, nieudanych i zwróconych), a duże sklepy odpowiadają wolno; bez podłączonego sklepu "
        "poproś o eksport zamówień (CSV)."
    )
    capabilities: ClassVar[list[str]] = [
        "Zamówienia, przychód, liczba sprzedanych sztuk i AOV w czasie",
        "Najlepiej sprzedające się produkty i kategorie",
        "Kupony i ich wykorzystanie",
        "Klienci i ich zamówienia",
    ]
    homepage: ClassVar[str] = "https://woocommerce.com/"
    docs_url: ClassVar[str] = "https://woocommerce.github.io/woocommerce-rest-api-docs/"
    # REST API v3 (/wp-json/wc/v3) with a read-only consumer key/secret pair over HTTPS
    credential_fields: ClassVar[list[CredentialField]] = [
        CredentialField(
            key="store_url",
            label="Adres sklepu",
            secret=False,
            help="Adres strony WordPress z WooCommerce, z https://, np. https://sklep.pl.",
        ),
        CredentialField(
            key="consumer_key",
            label="Consumer key (klucz klienta)",
            secret=True,
            help=(
                "WooCommerce → Ustawienia → Zaawansowane → REST API → Dodaj klucz, uprawnienia: Odczyt. "
                "Zaczyna się od ck_."
            ),
        ),
        CredentialField(
            key="consumer_secret",
            label="Consumer secret (sekret klienta)",
            secret=True,
            help="Tworzony razem z kluczem klienta, zaczyna się od cs_. WooCommerce pokazuje go tylko raz.",
        ),
    ]
    # Any public https host: fetch it only through SafeHttpClient (see AccountSource.destination_fields)
    destination_fields: ClassVar[tuple[str, ...]] = ("store_url",)
    planned_tools: ClassVar[list[str]] = [
        "woocommerce_sales_series: liczba zamówień, przychód lub sprzedane sztuki w czasie jako szereg "
        "[{period, value}]",
        "woocommerce_top_products: najlepiej sprzedające się produkty i kategorie za okres (top N)",
        "woocommerce_coupons: wykorzystanie kuponów i wartość rabatów za okres",
    ]


class PrestaShopSource(AccountSource):
    id: ClassVar[str] = "prestashop"
    name: ClassVar[str] = "PrestaShop"
    description: ClassVar[str] = (
        "Własne dane sprzedażowe ze sklepu PrestaShop przez Webservice API: zamówienia, przychód, sprzedane "
        "produkty, koszyki (także porzucone) i klienci w czasie. "
        "Używaj, gdy trzeba zestawić trendy rynkowe i kampanie z realną sprzedażą sklepu. "
        "Ograniczenia: Webservice nie ma gotowych raportów, więc statystyki są liczone z pojedynczych "
        "zamówień (w dużych sklepach tylko za ograniczony okres), a przychód zależy od statusów zamówień; "
        "bez podłączonego sklepu poproś o eksport zamówień (CSV)."
    )
    capabilities: ClassVar[list[str]] = [
        "Zamówienia, przychód i AOV w czasie (liczone z zamówień)",
        "Sprzedane produkty i kategorie",
        "Koszyki bez zamówienia (porzucone koszyki)",
        "Klienci i ich zamówienia",
    ]
    homepage: ClassVar[str] = "https://prestashop.com/"
    docs_url: ClassVar[str] = "https://devdocs.prestashop-project.org/9/webservice/"
    # Webservice: <store>/api, the key as HTTP basic-auth user, JSON via output_format=JSON
    credential_fields: ClassVar[list[CredentialField]] = [
        CredentialField(
            key="store_url",
            label="Adres sklepu",
            secret=False,
            help=(
                "Adres sklepu PrestaShop z https://, np. https://sklep.pl; Webservice działa pod tym adresem "
                "z dopiskiem /api."
            ),
        ),
        CredentialField(
            key="webservice_key",
            label="Klucz Webservice",
            secret=True,
            help=(
                "Zaawansowane → Webservice: włącz Webservice i dodaj 32-znakowy klucz z uprawnieniem tylko do "
                "odczytu (GET) dla zasobów orders, order_details, order_states, products, categories, customers "
                "i carts."
            ),
        ),
    ]
    # Any public https host: fetch it only through SafeHttpClient (see AccountSource.destination_fields)
    destination_fields: ClassVar[tuple[str, ...]] = ("store_url",)
    planned_tools: ClassVar[list[str]] = [
        "prestashop_sales_series: liczba zamówień i przychód w czasie (tylko zamówienia o statusach "
        "sprzedażowych) jako szereg [{period, value}]",
        "prestashop_top_products: najlepiej sprzedające się produkty za okres (top N)",
        "prestashop_abandoned_carts: liczba i wartość porzuconych koszyków w czasie",
    ]


SHOP_SOURCES: tuple[type[AccountSource], ...] = (ShopifySource, WooCommerceSource, PrestaShopSource)
