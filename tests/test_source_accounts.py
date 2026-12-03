"""Account sources of every registered agent: the mother's (Google, Meta) and the industry ones (shops).

Contract checks: statuses, credentials, info, tool naming. Offline: nothing here
calls the network. What each implemented connector does with its API is tested
in tests/test_connector_*.py.
"""

from __future__ import annotations

import re

import httpx
import pytest
from pydantic import ValidationError

import industry_agents  # noqa: F401  (registers the industry agents and their sources)
from agentcore import registry
from agentcore.memory import InMemoryStore
from agentcore.sources import InMemoryCredentialStore, SourceInfo, SourceKind, SourceStatus
from agentcore.sources.accounts import AccountSource, AccountSourceInfo, CredentialField
from agentcore.sources.api import ApiClient
from agentcore.sources.credentials import AccessToken
from agentcore.sources.google_ads import GoogleAdsSource
from agentcore.sources.google_analytics import GA4Source
from agentcore.sources.meta_ads import MetaAdsSource
from agentcore.tools import Tool, ToolContext, ToolError
from industry_agents.sources.shops import ShopifySource, WooCommerceSource

TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

ACCOUNT_SOURCES = registry.account_sources()
EXPECTED_IDS = ["ga4", "google_ads", "search_console", "meta_ads", "shopify", "woocommerce", "prestashop"]
MOTHER_ACCOUNT_IDS = ["ga4", "google_ads", "search_console", "meta_ads"]

# Values that must be masked in the GUI and never reach the model
EXPECTED_SECRETS = {
    "ga4": {"oauth_refresh_token", "service_account_json"},
    "google_ads": {"oauth_refresh_token"},  # developer tokens were sunset on 2026-09-09
    "search_console": {"oauth_refresh_token"},
    "meta_ads": {"access_token", "system_user_token"},
    "shopify": {"oauth_refresh_token", "access_token"},
    "woocommerce": {"consumer_key", "consumer_secret"},
    "prestashop": {"webservice_key"},
}

# Permission/scope names the user must grant, so each help text has to name them
EXPECTED_PERMISSIONS = {
    ("ga4", "oauth_refresh_token"): ["analytics.readonly"],
    ("ga4", "service_account_json"): ["Viewer"],
    ("google_ads", "oauth_refresh_token"): ["adwords"],
    ("search_console", "oauth_refresh_token"): ["webmasters.readonly"],
    ("meta_ads", "access_token"): ["ads_read"],
    ("shopify", "access_token"): [
        "read_orders",
        "read_products",
        "read_customers",
        "read_inventory",  # capabilities promise stock levels
        "read_all_orders",
    ],
    ("woocommerce", "consumer_key"): ["Odczyt"],
    ("prestashop", "webservice_key"): [
        "orders",
        "order_details",
        "order_states",  # needed to keep only sales statuses
        "products",
        "categories",
        "customers",
        "carts",
    ],
}

# Account/store identifiers copied from the platform UI: required, not secret
EXPECTED_IDENTIFIERS = {
    "ga4": "property_id",
    "google_ads": "customer_id",
    "search_console": "site_url",
    "meta_ads": "ad_account_id",
    "shopify": "shop_domain",
    "woocommerce": "store_url",
    "prestashop": "store_url",
}

# Fields deciding which host receives the stored keys (fixed API hosts: none)
EXPECTED_DESTINATIONS = {
    "ga4": (),
    "google_ads": (),
    "search_console": (),
    "meta_ads": (),
    "shopify": ("shop_domain",),
    "woocommerce": ("store_url",),
    "prestashop": ("store_url",),
}

each_source = pytest.mark.parametrize("cls", ACCOUNT_SOURCES, ids=lambda c: c.id)


def complete_values(cls: type[AccountSource]) -> dict[str, str]:
    """Fake but complete credentials: every required field plus one field per alternative group."""
    values: dict[str, str] = {}
    groups: set[str] = set()
    for f in cls.credential_fields:
        if f.group is not None:
            if f.group not in groups:
                groups.add(f.group)
                values[f.key] = f"test-{f.key}"
        elif f.required:
            values[f.key] = f"test-{f.key}"
    return values


def dummy_tool(name: str) -> Tool:
    return Tool(
        name=name,
        description="Test.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        handler=lambda payload, ctx: "ok",
    )


def complete_status(cls: type[AccountSource]) -> SourceStatus:
    """The status with every needed credential stored."""
    return SourceStatus.ready if cls.implemented else SourceStatus.unavailable


def test_account_sources_with_unique_ids():
    ids = [cls.id for cls in ACCOUNT_SOURCES]
    assert ids == EXPECTED_IDS
    assert len(set(ids)) == len(ids)
    assert all(re.fullmatch(r"[a-z0-9_]+", i) for i in ids)


def test_the_mother_brings_google_and_meta_and_e_commerce_adds_the_shops():
    origins = {cls.id: registry.source_origin(cls.id) for cls in ACCOUNT_SOURCES}
    assert [i for i, o in origins.items() if o == ("base", "Agent matka")] == MOTHER_ACCOUNT_IDS
    assert [i for i, o in origins.items() if o == ("industry", "E-commerce")] == ["shopify", "woocommerce", "prestashop"]
    providers = {cls.id: cls.oauth.provider for cls in ACCOUNT_SOURCES if cls.id in MOTHER_ACCOUNT_IDS}
    assert providers == {"ga4": "google", "google_ads": "google", "search_console": "google", "meta_ads": "meta"}


@each_source
def test_class_attributes_are_complete(cls):
    assert cls.kind == SourceKind.account
    assert cls.requires_credentials is True
    assert cls.definition_problems() == []
    assert cls.name and cls.capabilities and cls.credential_fields
    assert cls.implemented or cls.planned_tools  # a skeleton says what it will offer
    assert cls.homepage.startswith("https://") and cls.docs_url.startswith("https://")
    # Read by the model in the prompt: keep it compact, and name the limits
    assert 200 <= len(cls.description) <= 650
    assert "Ograniczenia:" in cls.description


@each_source
def test_status_for_none_partial_and_complete_credentials(cls):
    source = cls()
    store = InMemoryCredentialStore()
    assert source.status("u1", None) == SourceStatus.needs_connection  # no store configured
    assert source.status("u1", store) == SourceStatus.needs_connection  # nothing stored
    assert source.status(None, store) == SourceStatus.needs_connection  # anonymous run

    full = complete_values(cls)
    assert len(full) >= 2
    identifier = EXPECTED_IDENTIFIERS[cls.id]
    store.set("u1", cls.id, {identifier: full[identifier]})  # partial: identifier only
    assert source.status("u1", store) == SourceStatus.needs_connection

    store.set("u1", cls.id, full)
    assert source.status("u1", store) == complete_status(cls)
    assert source.status("u2", store) == SourceStatus.needs_connection  # credentials are per user


def test_ready_only_when_implemented_and_connected():
    class ShopifyConnector(ShopifySource):
        implemented = True

        def connector_tools(self) -> list[Tool]:
            return [dummy_tool("shopify_sales_series")]

    source = ShopifyConnector()
    store = InMemoryCredentialStore()
    assert source.status("u1", store) == SourceStatus.needs_connection
    store.set("u1", "shopify", {"shop_domain": "test.myshopify.com", "access_token": "test-token"})
    assert source.status("u1", store) == SourceStatus.ready
    assert [t.name for t in source.tools()] == ["shopify_sales_series"]
    info = source.info("u1", store)
    assert info.status == SourceStatus.ready and info.implemented is True


@each_source
def test_tools_only_when_implemented(cls):
    source = cls()
    assert source.server_tools() == []
    tools = source.tools()
    if not cls.implemented:
        assert tools == []
        return
    names = [t.name for t in tools]
    assert names and len(names) == len(set(names))
    for t in tools:
        assert t.name.startswith(f"{cls.id}_") and TOOL_NAME.fullmatch(t.name), t.name
        assert t.description.strip() and t.input_schema.get("type") == "object"
        assert t.input_schema.get("additionalProperties") is False, t.name  # the model cannot smuggle extra keys


def test_draft_connector_tools_stay_hidden():
    class Draft(ShopifySource):  # tools written, but implemented is still False
        def connector_tools(self) -> list[Tool]:
            return [dummy_tool("shopify_sales_series")]

    assert Draft().tools() == []


def test_missing_credentials_lists_required_keys_in_order():
    # Meta: an OAuth login (access_token) OR a pasted system-user token
    both = ["ad_account_id", "access_token", "system_user_token"]
    assert MetaAdsSource.missing_credentials(None) == both
    assert MetaAdsSource.missing_credentials({}) == both
    # blank values count as missing, unknown keys are ignored
    blank = {"ad_account_id": "act_1", "access_token": "  "}
    assert MetaAdsSource.missing_credentials(blank) == ["access_token", "system_user_token"]
    extra = {"ad_account_id": "act_1", "access_token": "t", "other": "x"}
    assert MetaAdsSource.missing_credentials(extra) == []
    pasted = {"ad_account_id": "act_1", "system_user_token": "t"}
    assert MetaAdsSource.missing_credentials(pasted) == []
    assert WooCommerceSource.missing_credentials({"consumer_key": "ck_test"}) == ["store_url", "consumer_secret"]


def test_optional_manager_account_is_never_missing():
    login = next(f for f in GoogleAdsSource.credential_fields if f.key == "login_customer_id")
    assert login.required is False and login.secret is False
    values = {"customer_id": "1234567890", "oauth_refresh_token": "test-oauth"}
    assert GoogleAdsSource.missing_credentials(values) == []
    assert GoogleAdsSource.missing_credentials({"customer_id": "1234567890"}) == ["oauth_refresh_token"]


def test_google_ads_does_not_ask_for_sunset_developer_token():
    # Developer tokens were sunset on 2026-09-09: the API ignores the header and the
    # access level belongs to the platform's Google Cloud project, so a required
    # developer_token field would block every user at needs_connection.
    fields = GoogleAdsSource.credential_fields
    assert [f.key for f in fields] == ["customer_id", "login_customer_id", "oauth_refresh_token"]
    assert not any("Centrum API" in f.help or "API Center" in f.help for f in fields)

    source = GoogleAdsSource()
    store = InMemoryCredentialStore()
    store.set("u1", "google_ads", {"customer_id": "1234567890", "developer_token": "legacy-token"})
    assert source.status("u1", store) == SourceStatus.needs_connection  # a stale developer token is not enough
    assert source.info("u1", store).missing_credentials == ["oauth_refresh_token"]
    store.set("u1", "google_ads", {"customer_id": "1234567890", "oauth_refresh_token": "test-oauth"})
    assert source.status("u1", store) == complete_status(GoogleAdsSource)


def test_shopify_accepts_platform_app_install_or_legacy_custom_app_token():
    # Apps created from 2026-12-01 get 1-hour tokens renewed by a refresh token;
    # only legacy admin-created custom apps have a non-expiring token to paste.
    fields = {f.key: f for f in ShopifySource.credential_fields}
    assert fields["oauth_refresh_token"].group == fields["access_token"].group is not None
    assert "shpat_" in fields["access_token"].help

    alternatives = ["oauth_refresh_token", "access_token"]
    domain = {"shop_domain": "test-shop.myshopify.com"}
    assert ShopifySource.missing_credentials(domain) == alternatives
    assert ShopifySource.missing_credentials({**domain, "oauth_refresh_token": "test-refresh"}) == []
    assert ShopifySource.missing_credentials({**domain, "access_token": "shpat_test"}) == []
    assert ShopifySource.missing_credentials({"access_token": "shpat_test"}) == ["shop_domain"]

    source = ShopifySource()
    store = InMemoryCredentialStore()
    store.set("u1", "shopify", {**domain, "access_token": " "})  # blank token: not connected
    assert source.status("u1", store) == SourceStatus.needs_connection
    store.set("u1", "shopify", {**domain, "oauth_refresh_token": "test-refresh"})
    assert source.status("u1", store) == SourceStatus.unavailable


@pytest.mark.parametrize("source_id, key", list(EXPECTED_PERMISSIONS), ids=lambda v: str(v))
def test_help_names_the_permissions_to_grant(source_id, key):
    cls = next(c for c in ACCOUNT_SOURCES if c.id == source_id)
    field = next(f for f in cls.credential_fields if f.key == key)
    for permission in EXPECTED_PERMISSIONS[(source_id, key)]:
        assert re.search(rf"\b{re.escape(permission)}\b", field.help), (source_id, key, permission)


def test_ga4_needs_property_and_either_oauth_or_service_account():
    alternatives = ["oauth_refresh_token", "service_account_json"]
    assert GA4Source.missing_credentials({"property_id": "123456789"}) == alternatives
    assert GA4Source.missing_credentials({"property_id": "123456789", "oauth_refresh_token": "test"}) == []
    assert GA4Source.missing_credentials({"property_id": "123456789", "service_account_json": "{}"}) == []
    assert GA4Source.missing_credentials({"service_account_json": "{}"}) == ["property_id"]
    store = InMemoryCredentialStore()
    store.set("u1", "ga4", {"property_id": "123456789", "service_account_json": "{}"})
    assert GA4Source().status("u1", store) == complete_status(GA4Source)


@each_source
def test_info_fields(cls):
    store = InMemoryCredentialStore()
    info = cls().info("u1", store)
    assert isinstance(info, SourceInfo) and isinstance(info, AccountSourceInfo)
    assert (info.id, info.name, info.description, info.homepage) == (
        cls.id,
        cls.name,
        cls.description,
        cls.homepage,
    )
    assert info.kind == SourceKind.account
    assert info.status == SourceStatus.needs_connection
    assert info.requires_credentials is True
    assert info.capabilities == cls.capabilities
    assert info.credential_fields == cls.credential_fields
    assert info.missing_credentials == cls.missing_credentials(None)
    assert info.planned_tools == cls.planned_tools
    assert info.docs_url == cls.docs_url
    assert info.implemented is cls.implemented
    assert [line.partition(":")[0] for line in info.tools] == [t.name for t in cls().tools()]

    store.set("u1", cls.id, complete_values(cls))
    connected = cls().info("u1", store)
    assert connected.status == complete_status(cls)
    assert connected.missing_credentials == []


@each_source
def test_info_never_exposes_stored_values(cls):
    store = InMemoryCredentialStore()
    # Every declared field filled with a unique marker, secret or not
    stored = {f.key: f"STORED{i}MARKER" for i, f in enumerate(cls.credential_fields)}
    store.set("u1", cls.id, stored)
    info = cls().info("u1", store)
    assert info.status == complete_status(cls) and info.missing_credentials == []
    dumped = info.model_dump_json()
    assert "MARKER" not in dumped
    assert "STORED" not in dumped


@each_source
def test_secrets_flagged(cls):
    assert {f.key for f in cls.credential_fields if f.secret} == EXPECTED_SECRETS[cls.id]
    identifier = next(f for f in cls.credential_fields if f.key == EXPECTED_IDENTIFIERS[cls.id])
    assert identifier.secret is False and identifier.required is True


@each_source
def test_destination_fields_are_the_required_non_secret_addresses(cls):
    """Where a connector will send the stored keys: the accounts API guards changes to these."""
    assert cls.destination_fields == EXPECTED_DESTINATIONS[cls.id]
    assert isinstance(cls.destination_fields, tuple)  # a shared class constant: immutable
    fields = {f.key: f for f in cls.credential_fields}
    for key in cls.destination_fields:
        assert key in fields, key
        assert fields[key].secret is False and fields[key].required is True and fields[key].group is None
    if cls.destination_fields:  # a destination only matters when there are keys to send there
        assert any(f.secret for f in cls.credential_fields)


@each_source
def test_credential_fields_are_well_formed(cls):
    keys = [f.key for f in cls.credential_fields]
    assert len(keys) == len(set(keys))
    assert all(f.label.strip() and f.help.strip() for f in cls.credential_fields)
    groups: dict[str, list[str]] = {}
    for f in cls.credential_fields:
        if f.group is not None:
            groups.setdefault(f.group, []).append(f.key)
    assert all(len(members) >= 2 for members in groups.values())


def test_credential_field_validation():
    with pytest.raises(ValidationError):
        CredentialField(key="Access Token", label="x", secret=True, help="x")
    with pytest.raises(ValidationError):  # an alternative cannot be required on its own
        CredentialField(key="token", label="x", secret=True, help="x", group="auth")
    field = CredentialField(key="token", label="x", secret=True, help="x")
    with pytest.raises(ValidationError):  # shared class-level constants are frozen
        field.secret = False


@each_source
def test_planned_tool_names_follow_the_contract(cls):
    names = []
    for line in cls.planned_tools:
        name, sep, what = line.partition(": ")
        assert sep and what.strip(), line
        assert name.startswith(f"{cls.id}_") and TOOL_NAME.fullmatch(name), line
        names.append(name)
    assert len(names) == len(set(names))


@each_source
def test_status_and_info_never_touch_the_network(cls):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(500)

    source = cls(ApiClient(transport=httpx.MockTransport(handler), retry_delay=0))
    store = InMemoryCredentialStore()
    store.set("u1", cls.id, complete_values(cls))
    source.status("u1", store)
    source.info("u1", store)
    source.tools()
    assert calls == []


# ---------------------------------------------------------------------------
# Helpers connector tools use
# ---------------------------------------------------------------------------


def tool_ctx(store: InMemoryCredentialStore | None, user_id: str | None = "u1") -> ToolContext:
    return ToolContext(
        agent_id="a",
        run_id="r",
        user_id=user_id,
        memory=InMemoryStore(),
        credentials=(lambda sid: store.get(user_id, sid)) if store is not None else None,
        access_token=(lambda sid: store.access_token(user_id, sid)) if store is not None else None,
    )


def test_credential_values_name_what_is_missing_in_polish():
    source = WooCommerceSource()
    with pytest.raises(ToolError, match="brakuje danych dostępowych.*zakładce Źródła"):
        source.credential_values(tool_ctx(None))
    store = InMemoryCredentialStore()
    store.set("u1", "woocommerce", {"store_url": "https://sklep.pl", "consumer_key": "ck_x"})
    with pytest.raises(ToolError, match="Consumer secret"):
        source.credential_values(tool_ctx(store))
    store.set("u1", "woocommerce", {"store_url": "https://sklep.pl", "consumer_key": "ck_x", "consumer_secret": "cs_x"})
    assert source.credential_values(tool_ctx(store))["consumer_secret"] == "cs_x"


def test_access_turns_a_missing_connection_into_a_tool_error():
    source = MetaAdsSource()
    with pytest.raises(ToolError, match="niedostępne"):
        source.access(tool_ctx(None))
    store = InMemoryCredentialStore()
    with pytest.raises(ToolError, match="Połącz konto"):
        source.access(tool_ctx(store))
    store.set_access_token("u1", "meta_ads", AccessToken("EAAB-test", params={"appsecret_proof": "p"}, provider="meta"))
    token = source.access(tool_ctx(store))
    assert (token.token, dict(token.params)) == ("EAAB-test", {"appsecret_proof": "p"})
    with pytest.raises(ToolError):
        source.access(tool_ctx(store, user_id="u2"))  # tokens are per user
