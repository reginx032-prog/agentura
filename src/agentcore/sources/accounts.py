"""Account sources: connectors to the user's own accounts (analytics, ads, shops).

Skeleton only - nothing in this module touches the network. Each class declares
what the connector will measure (for the model), which credentials the user must
provide (OAuth tokens / API keys, for the GUI form) and which tools are planned.

Status for a given user (see AccountSource.status):
  * needs_connection - nothing stored, or a required credential is missing
  * unavailable      - credentials complete, but the connector is not built yet
  * ready            - credentials complete and the connector is implemented

To build a connector: subclass (or edit) the stub, set `implemented = True` and
override `connector_tools()`; `tools()` exposes them only when implemented.

Secrets: values of fields flagged `secret` must be masked in the GUI and never
shown to the model or written to logs. `info()` exposes field definitions and
missing keys only, never stored values. App-level OAuth client IDs/secrets of
the platform itself (Google, Meta, Shopify apps) are deployment config, not
per-user credentials, so they are not listed here. The same goes for the Google
Ads API access level: developer tokens were sunset on 2026-09-09 and access now
belongs to the Google Cloud project that owns the platform's OAuth client.

Fields sharing a `group` are alternatives (e.g. an OAuth login OR a pasted key);
fields labelled "(token OAuth)" are filled by the platform's login/install flow,
not typed by the user.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..tools import Tool
from .base import DataSource, SourceInfo, SourceKind, SourceStatus

if TYPE_CHECKING:
    from .credentials import CredentialStore
    from .http import HttpJson


class CredentialField(BaseModel):
    """One value the user provides to connect an account (the GUI renders a form from these)."""

    # Shared class-level constants: forbid accidental mutation
    model_config = ConfigDict(frozen=True)

    key: str = Field(pattern=r"^[a-z][a-z0-9_]*$")  # key in the CredentialStore values
    label: str  # Polish, short
    secret: bool  # mask in the GUI; never show to the model or log
    help: str  # Polish: where to find the value / which permission it needs
    required: bool = True
    # Alternatives (e.g. OAuth login OR a service-account key): at least one field
    # of the group must be filled; a grouped field is never required on its own.
    group: str | None = None

    @model_validator(mode="after")
    def _grouped_field_is_not_required_alone(self) -> CredentialField:
        if self.group is not None and self.required:
            raise ValueError(f"{self.key}: a field of an alternative group must set required=False")
        return self


class AccountSourceInfo(SourceInfo):
    """SourceInfo plus what the GUI needs to connect the account. Never holds stored values."""

    credential_fields: list[CredentialField]
    missing_credentials: list[str]  # keys still needed from this user
    planned_tools: list[str]
    docs_url: str
    implemented: bool


class AccountSource(DataSource):
    """Base for connectors to the user's own accounts; subclasses set the class attributes."""

    kind: ClassVar[SourceKind] = SourceKind.account
    requires_credentials: ClassVar[bool] = True
    credential_fields: ClassVar[list[CredentialField]] = []
    # Keys of the (non-secret) credential fields that decide WHERE the connector sends the stored
    # secrets: the shop's own address. Empty when the API host is fixed (Google, Meta). The accounts
    # API validates them on input and refuses to point them elsewhere unless every stored secret is
    # typed again in the same request, so stored keys cannot be redirected to another host; and new
    # secrets are accepted only together with the stored address, so they never follow one set by
    # someone else.
    # Connectors must fetch these user-given hosts only through user_sources.safe_http.SafeHttpClient
    # (SSRF policy re-checked at connect time, no redirects carrying the keys), never a plain client.
    destination_fields: ClassVar[tuple[str, ...]] = ()
    # Polish one-liners "<tool_name>: what it returns"; names follow the "<id>_" rule
    planned_tools: ClassVar[list[str]] = []
    docs_url: ClassVar[str] = ""  # API documentation the connector will be built against
    implemented: ClassVar[bool] = False

    def __init__(self, http: HttpJson | None = None) -> None:
        # Same constructor as the public sources; unused until a connector is implemented
        self.http = http

    @classmethod
    def missing_credentials(cls, values: dict[str, str] | None) -> list[str]:
        """Keys still needed, in declaration order. Blank values count as missing.

        Lists every required field not provided and, for an alternative group with
        no member provided, every key of that group (any one of them is enough).
        """
        provided = {k for k, v in (values or {}).items() if v is not None and str(v).strip()}
        satisfied_groups = {f.group for f in cls.credential_fields if f.group and f.key in provided}
        missing: list[str] = []
        for f in cls.credential_fields:
            if f.key in provided:
                continue
            if f.group is not None:
                if f.group not in satisfied_groups:
                    missing.append(f.key)
            elif f.required:
                missing.append(f.key)
        return missing

    def stored_credentials(
        self, user_id: str | None, credentials: CredentialStore | None
    ) -> dict[str, str] | None:
        """This user's stored values for this source (None when nothing is stored)."""
        if credentials is None:
            return None
        return credentials.get(user_id, self.id)

    def _status_for(self, values: dict[str, str] | None) -> SourceStatus:
        if not values or self.missing_credentials(values):
            return SourceStatus.needs_connection
        return SourceStatus.ready if self.implemented else SourceStatus.unavailable

    def status(self, user_id: str | None, credentials: CredentialStore | None) -> SourceStatus:
        """needs_connection until every needed credential is stored, then unavailable until implemented."""
        return self._status_for(self.stored_credentials(user_id, credentials))

    def tools(self) -> list[Tool]:
        return self.connector_tools() if self.implemented else []

    def connector_tools(self) -> list[Tool]:
        """Override in an implemented connector (tool names must start with f"{id}_")."""
        return []

    def info(self, user_id: str | None, credentials: CredentialStore | None) -> AccountSourceInfo:
        values = self.stored_credentials(user_id, credentials)
        return AccountSourceInfo(
            **super().info(user_id, credentials).model_dump(),
            credential_fields=list(self.credential_fields),
            missing_credentials=self.missing_credentials(values),
            planned_tools=list(self.planned_tools),
            docs_url=self.docs_url,
            implemented=self.implemented,
        )


# ---------------------------------------------------------------------------
# Stubs: what each connector will offer and which credentials it needs; tools come later
# ---------------------------------------------------------------------------


class GA4Source(AccountSource):
    id: ClassVar[str] = "ga4"
    name: ClassVar[str] = "Google Analytics 4"
    description: ClassVar[str] = (
        "Własne dane analityczne strony lub sklepu z Google Analytics 4: sesje, użytkownicy, zaangażowanie, "
        "zdarzenia kluczowe (konwersje) i przychód e-commerce w czasie, wg kanałów, źródeł/mediów, kampanii, "
        "stron docelowych i urządzeń. "
        "Używaj, gdy trzeba sprawdzić, czy trend rynkowy lub kampania przekłada się na ruch i sprzedaż marki "
        "oraz które kanały rosną, a które tracą. "
        "Ograniczenia: dane tylko od wdrożenia GA4 (bez historii Universal Analytics), przy małych liczbach "
        "GA4 ukrywa część wierszy (progi danych), a ostatnie 1-2 dni są niepełne; bez podłączonego konta "
        "poproś o eksport raportu (CSV)."
    )
    capabilities: ClassVar[list[str]] = [
        "Sesje, użytkownicy (nowi i powracający), odsłony i zaangażowanie w czasie",
        "Zdarzenia kluczowe (konwersje), transakcje i przychód e-commerce",
        "Podział na kanały, źródło/medium i kampanie UTM",
        "Strony docelowe, urządzenia, kraje i miasta",
    ]
    homepage: ClassVar[str] = "https://analytics.google.com/"
    docs_url: ClassVar[str] = "https://developers.google.com/analytics/devguides/reporting/data/v1"
    # Data API needs the numeric property ID plus an OAuth token (scope
    # analytics.readonly) from either a user login or a service account.
    credential_fields: ClassVar[list[CredentialField]] = [
        CredentialField(
            key="property_id",
            label="Identyfikator usługi GA4 (Property ID)",
            secret=False,
            help=(
                "Liczba z Administracja → Ustawienia usługi → Szczegóły usługi, np. 123456789. "
                "To nie jest identyfikator pomiaru G-XXXXXXXXXX."
            ),
        ),
        CredentialField(
            key="oauth_refresh_token",
            label="Logowanie kontem Google (token OAuth)",
            secret=True,
            required=False,
            group="google_auth",
            help=(
                "Zapisywany automatycznie po zalogowaniu kontem Google, które ma dostęp do tej usługi GA4 "
                "(zakres analytics.readonly, tylko odczyt). Wystarczy to albo klucz konta usługi."
            ),
        ),
        CredentialField(
            key="service_account_json",
            label="Klucz JSON konta usługi Google Cloud",
            secret=True,
            required=False,
            group="google_auth",
            help=(
                "Alternatywa dla logowania: klucz JSON konta usługi z projektu Google Cloud z włączonym "
                "Google Analytics Data API. Adres e-mail konta usługi dodaj w GA4 (Administracja → "
                "Zarządzanie dostępem do usługi) z rolą do odczytu (Viewer) lub wyższą."
            ),
        ),
    ]
    planned_tools: ClassVar[list[str]] = [
        "ga4_metric_series: sesje, użytkownicy, zdarzenia kluczowe lub przychód w czasie (dzień, tydzień, "
        "miesiąc) jako szereg [{period, value}] dla calculate_trend",
        "ga4_breakdown: wybrana metryka w podziale na kanał, źródło/medium, kampanię, stronę docelową lub "
        "urządzenie (top N, ze zmianą do poprzedniego okresu)",
        "ga4_compare_periods: porównanie dwóch zakresów dat (np. rok do roku) dla wybranych metryk",
    ]


class GoogleAdsSource(AccountSource):
    id: ClassVar[str] = "google_ads"
    name: ClassVar[str] = "Google Ads"
    description: ClassVar[str] = (
        "Własne dane z konta Google Ads (wydatki, kliknięcia, CTR, CPC, konwersje i ROAS w czasie, wg kampanii, "
        "grup reklam i słów kluczowych) oraz Planer słów kluczowych: miesięczna liczba wyszukiwań fraz "
        "do 4 lat wstecz, konkurencja reklam i stawki. "
        "Używaj do oceny reklam w wyszukiwarce i mierzenia popytu na frazy w czasie (sezonowość, wzrosty, "
        "nowe frazy) w danym kraju i języku. "
        "Ograniczenia: wolumeny są przybliżone i łączą bliskie warianty fraz, konkurencja dotyczy reklam "
        "(nie SEO), a dane dzienne i tygodniowe kampanii sięgają 37 miesięcy wstecz (starsze tylko "
        "miesięcznie); bez podłączonego konta poproś o eksport (CSV)."
    )
    capabilities: ClassVar[list[str]] = [
        "Wydatki, wyświetlenia, kliknięcia, CTR, CPC, konwersje i ROAS w czasie",
        "Wyniki kampanii, grup reklam, słów kluczowych i wyszukiwanych haseł",
        "Planer słów kluczowych: miesięczna liczba wyszukiwań fraz do 4 lat wstecz, dla kraju i języka",
        "Planer słów kluczowych: pomysły na nowe frazy, konkurencja reklam i stawki za górę strony",
    ]
    homepage: ClassVar[str] = "https://ads.google.com/"
    docs_url: ClassVar[str] = "https://developers.google.com/google-ads/api/docs/get-started/introduction"
    # Every API call needs an OAuth token (scope adwords) and the target customer
    # ID; login-customer-id only when access goes through a manager account.
    # Developer tokens were sunset on 2026-09-09 (the header is now optional and
    # ignored), so they are not asked for: the API access level belongs to the
    # Google Cloud project that owns the platform's OAuth client. Keyword Planner
    # (KeywordPlanIdeaService) is blocked at the Explorer level, so that project
    # needs Basic or Standard access.
    credential_fields: ClassVar[list[CredentialField]] = [
        CredentialField(
            key="customer_id",
            label="Identyfikator klienta Google Ads",
            secret=False,
            help=(
                "10 cyfr widocznych w Google Ads obok nazwy konta, np. 123-456-7890 "
                "(myślniki nie są potrzebne)."
            ),
        ),
        CredentialField(
            key="login_customer_id",
            label="Identyfikator konta menedżera (MCC)",
            secret=False,
            required=False,
            help=(
                "Tylko gdy dostęp do konta reklamowego masz przez konto menedżera: "
                "jego 10-cyfrowy identyfikator."
            ),
        ),
        CredentialField(
            key="oauth_refresh_token",
            label="Logowanie kontem Google (token OAuth)",
            secret=True,
            help=(
                "Zapisywany automatycznie po zalogowaniu kontem Google, które ma dostęp do tego konta "
                "Google Ads (zakres adwords). Token programisty nie jest już potrzebny."
            ),
        ),
    ]
    planned_tools: ClassVar[list[str]] = [
        "google_ads_performance_series: wydatki, kliknięcia, konwersje lub ROAS konta albo kampanii w czasie "
        "jako szereg [{period, value}]",
        "google_ads_breakdown: wyniki kampanii, grup reklam, słów kluczowych lub wyszukiwanych haseł za okres "
        "(top N)",
        "google_ads_keyword_volume: miesięczna liczba wyszukiwań podanych fraz (do 4 lat wstecz) dla kraju "
        "i języka jako szereg [{period, value}]",
        "google_ads_keyword_ideas: pomysły na frazy powiązane z podanymi, z wolumenem, konkurencją i stawkami "
        "(top N)",
    ]


class MetaAdsSource(AccountSource):
    id: ClassVar[str] = "meta_ads"
    name: ClassVar[str] = "Meta Ads (Facebook i Instagram)"
    description: ClassVar[str] = (
        "Własne dane z konta reklamowego Meta (Facebook, Instagram): wydatki, zasięg, wyświetlenia, "
        "częstotliwość, CTR, CPM, CPC, konwersje i ROAS w czasie, wg kampanii, zestawów reklam, reklam, "
        "platform i demografii. "
        "Używaj do oceny kampanii w social media, wykrywania zmęczenia kreacji (rosnąca częstotliwość, "
        "spadający CTR) i porównania kosztów z Google. "
        "Ograniczenia: konwersje zależą od Pixela lub Conversions API i okna atrybucji (część jest "
        "modelowana), dane sięgają 37 miesięcy wstecz (zasięg i część podziałów 13 miesięcy), a ostatnie "
        "dni mogą się zmienić; bez podłączonego konta poproś o eksport (CSV)."
    )
    capabilities: ClassVar[list[str]] = [
        "Wydatki, zasięg, wyświetlenia, częstotliwość, CTR, CPM i CPC w czasie",
        "Konwersje, wartość konwersji i ROAS (Pixel lub Conversions API)",
        "Podział na kampanie, zestawy reklam, reklamy i platformy (Facebook, Instagram)",
        "Podział na wiek, płeć i kraje",
    ]
    homepage: ClassVar[str] = "https://www.facebook.com/business/ads"
    docs_url: ClassVar[str] = "https://developers.facebook.com/docs/marketing-api/insights"
    # Insights API: GET /act_<id>/insights with a token holding ads_read
    credential_fields: ClassVar[list[CredentialField]] = [
        CredentialField(
            key="ad_account_id",
            label="Identyfikator konta reklamowego Meta",
            secret=False,
            help=(
                "Numer konta z Menedżera reklam, np. 123456789012345 "
                "(można też w formacie act_123456789012345)."
            ),
        ),
        CredentialField(
            key="access_token",
            label="Token dostępu Marketing API (token OAuth)",
            secret=True,
            required=False,
            group="meta_auth",
            help=(
                "Wypełnia się automatycznie po kliknięciu „Połącz z Facebook” (uprawnienie ads_read). "
                "Token zwykłego użytkownika wygasa po około 60 dniach; wtedy połącz konto ponownie."
            ),
        ),
        CredentialField(
            key="system_user_token",
            label="Token użytkownika systemowego (alternatywa)",
            secret=True,
            required=False,
            group="meta_auth",
            help=(
                "Zamiast logowania: token użytkownika systemowego z Ustawień firmy w Meta Business Suite, "
                "z uprawnieniem ads_read i przypisanym tym kontem reklamowym. Może nie wygasać."
            ),
        ),
    ]
    planned_tools: ClassVar[list[str]] = [
        "meta_ads_performance_series: wydatki, zasięg, CTR, konwersje lub ROAS konta albo kampanii w czasie "
        "jako szereg [{period, value}]",
        "meta_ads_breakdown: wyniki wg kampanii, zestawu reklam, reklamy, platformy, wieku lub płci za okres "
        "(top N)",
        "meta_ads_creative_fatigue: częstotliwość i CTR reklam w czasie, z oznaczeniem reklam z objawami "
        "zmęczenia kreacji",
    ]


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


ACCOUNT_SOURCES: list[type[AccountSource]] = [
    GA4Source,
    GoogleAdsSource,
    MetaAdsSource,
    ShopifySource,
    WooCommerceSource,
    PrestaShopSource,
]

__all__ = [
    "ACCOUNT_SOURCES",
    "AccountSource",
    "AccountSourceInfo",
    "CredentialField",
    "GA4Source",
    "GoogleAdsSource",
    "MetaAdsSource",
    "PrestaShopSource",
    "ShopifySource",
    "WooCommerceSource",
]
