"""Data sources along the agent class hierarchy: the mother's are inherited, industry classes add theirs.

The automotive agent and its Otomoto connector below are test doubles showing
the pattern an industry agent follows (see industry_agents/__init__.py).
"""

from __future__ import annotations

from typing import Any, ClassVar

import pytest

from agentcore import AgentProfile, AgentRegistry, AgentTask, BaseAgent, DataSource, SourceKind, source_result
from agentcore.llm import FakeProvider, ToolCall
from agentcore.sources import InMemoryCredentialStore, SourceStatus
from agentcore.sources.accounts import AccountSource, CredentialField, oauth_binding
from agentcore.sources.catalog import MOTHER_SOURCES, mother_source_ids
from agentcore.sources.credentials import AccessToken
from agentcore.sources.web import WebSource
from agentcore.sources.wikipedia import WikipediaSource
from agentcore.memory import InMemoryStore
from agentcore.tools import Tool, ToolContext, ToolError
from industry_agents.ecommerce import EcommerceAgent
from industry_agents.ecommerce_fashion import FashionEcommerceAgent
from tests.apptest import csrf_headers, make_client, register
from tests.test_agentcore import ScriptedProvider, submit

MOTHER_IDS = ["web", "wikipedia", "eurostat", "gus_bdl", "ga4", "google_ads", "search_console", "meta_ads"]
SHOP_IDS = ["shopify", "woocommerce", "prestashop"]


class OtomotoSource(AccountSource):
    """What an automotive agent adds: a dealer's own Otomoto account (test double, no network)."""

    id: ClassVar[str] = "otomoto"
    name: ClassVar[str] = "Otomoto (konto dealera)"
    description: ClassVar[str] = "Ogłoszenia dealera w Otomoto i ich wyświetlenia. Ograniczenia: tylko własne ogłoszenia."
    capabilities: ClassVar[list[str]] = ["Ogłoszenia dealera i ich wyświetlenia"]
    homepage: ClassVar[str] = "https://www.otomoto.pl/"
    credential_fields: ClassVar[list[CredentialField]] = [
        CredentialField(key="dealer_id", label="Identyfikator dealera", secret=False, help="Z panelu Otomoto."),
        CredentialField(key="api_key", label="Klucz API", secret=True, help="Z panelu Otomoto."),
    ]
    implemented: ClassVar[bool] = True
    seen: ClassVar[list[dict[str, Any]]] = []

    def connector_tools(self) -> list[Tool]:
        def listings(payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
            values = self.credential_values(ctx)  # a typed API key: no OAuth login involved
            OtomotoSource.seen.append({"dealer": values["dealer_id"], "key": values["api_key"], "today": ctx.today})
            return source_result(self, url="https://www.otomoto.pl/", data={"listings": 3})

        schema = {"type": "object", "properties": {}, "additionalProperties": False}
        return [Tool("otomoto_listings", "Ogłoszenia dealera. Zwraca ich liczbę.", schema, listings)]


class MerchantCenterSource(AccountSource):
    """An industry source that connects through the Google login (test double, no network)."""

    id: ClassVar[str] = "merchant_center"
    name: ClassVar[str] = "Google Merchant Center"
    description: ClassVar[str] = "Produkty i ich widoczność w Zakupach Google. Ograniczenia: tylko własne produkty."
    capabilities: ClassVar[list[str]] = ["Produkty i ich wyświetlenia w Zakupach Google"]
    homepage: ClassVar[str] = "https://merchants.google.com/"
    oauth = oauth_binding("google", ["https://www.googleapis.com/auth/content"], oauth_refresh_token="refresh_token")
    credential_fields: ClassVar[list[CredentialField]] = [
        CredentialField(key="merchant_id", label="Identyfikator Merchant Center", secret=False, help="h"),
        CredentialField(key="oauth_refresh_token", label="Logowanie Google (token OAuth)", secret=True, help="h"),
    ]
    implemented: ClassVar[bool] = True
    tokens: ClassVar[list[str]] = []

    def connector_tools(self) -> list[Tool]:
        def products(payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
            MerchantCenterSource.tokens.append(self.access(ctx).token)  # the Google login's fresh token
            return source_result(self, url="https://merchants.google.com/", data={"products": 2})

        schema = {"type": "object", "properties": {}, "additionalProperties": False}
        return [Tool("merchant_center_products", "Produkty sklepu. Zwraca ich liczbę.", schema, products)]


class AutomotiveAgent(BaseAgent):
    sources = (OtomotoSource,)
    sources_label = "Motoryzacja"
    profile = AgentProfile(
        id="automotive-test", name="Strateg motoryzacji", industry="Motoryzacja", description="d", web_search=False
    )


def ids(agent_cls: type[BaseAgent]) -> list[str]:
    return [source_cls.id for source_cls, _ in agent_cls.source_classes()]


def declared_by(agent_cls: type[BaseAgent]) -> dict[str, str]:
    return {source_cls.id: klass.__name__ for source_cls, klass in agent_cls.source_classes()}


# ---------------------------------------------------------------------------
# Collecting sources along the class hierarchy
# ---------------------------------------------------------------------------


def test_the_mother_has_public_data_google_and_meta():
    assert ids(BaseAgent) == MOTHER_IDS == mother_source_ids()
    assert list(BaseAgent.sources) == list(MOTHER_SOURCES)
    assert set(declared_by(BaseAgent).values()) == {"BaseAgent"}


def test_industry_classes_extend_what_they_inherit():
    assert ids(AutomotiveAgent) == [*MOTHER_IDS, "otomoto"]
    assert declared_by(AutomotiveAgent)["otomoto"] == "AutomotiveAgent"
    # Two levels: the e-commerce base adds the shops, the fashion agent inherits them
    assert ids(EcommerceAgent) == [*MOTHER_IDS, *SHOP_IDS]
    assert ids(FashionEcommerceAgent) == [*MOTHER_IDS, *SHOP_IDS]
    assert declared_by(FashionEcommerceAgent)["shopify"] == "EcommerceAgent"
    assert "otomoto" not in ids(FashionEcommerceAgent) and "shopify" not in ids(AutomotiveAgent)


def test_a_subclass_cannot_drop_inherited_sources_by_overriding_the_attribute():
    class Dealer(AutomotiveAgent):
        sources = ()  # lists only what it adds: nothing
        profile = AgentProfile(id="dealer", name="Dealer", industry="Motoryzacja", description="d")

    assert ids(Dealer) == [*MOTHER_IDS, "otomoto"]


def test_multiple_inheritance_merges_both_parents_sources():
    class CarPartsShop(EcommerceAgent, AutomotiveAgent):
        profile = AgentProfile(id="car-parts", name="Części", industry="Motoryzacja", description="d")

    assert ids(CarPartsShop) == [*MOTHER_IDS, "otomoto", *SHOP_IDS]
    agent = CarPartsShop(FakeProvider())
    assert agent.source_origin("otomoto") == ("industry", "Motoryzacja")
    assert agent.source_origin("shopify") == ("industry", "E-commerce")
    assert agent.source_origin("ga4") == ("base", "Agent matka")
    assert agent.source_origin("user_abc") == ("user", "Twoje źródło")


def test_sources_on_a_class_that_is_not_an_agent_level_are_an_error_not_silently_lost():
    class ShopMixin:
        sources = (OtomotoSource,)

    class Mixed(ShopMixin, BaseAgent):
        profile = AgentProfile(id="mixed", name="M", industry="I", description="d")

    with pytest.raises(TypeError, match="ShopMixin declares sources but is not a BaseAgent subclass"):
        AgentRegistry().register(Mixed)


def test_listing_an_inherited_source_again_keeps_it_once():
    class Again(AutomotiveAgent):
        sources = (OtomotoSource, WikipediaSource)
        profile = AgentProfile(id="again", name="A", industry="I", description="d")

    assert ids(Again) == [*MOTHER_IDS, "otomoto"]
    assert declared_by(Again)["otomoto"] == "AutomotiveAgent"


def test_two_classes_with_one_id_are_rejected():
    class FakeGa4(OtomotoSource):
        id = "ga4"

    class Clash(BaseAgent):
        sources = (FakeGa4,)
        profile = AgentProfile(id="clash", name="C", industry="I", description="d")

    with pytest.raises(TypeError, match="share the id 'ga4'"):
        Clash.source_classes()
    with pytest.raises(TypeError):
        AgentRegistry().register(Clash)


def test_agents_of_one_registry_cannot_use_different_classes_for_one_id():
    class OtherOtomoto(OtomotoSource):
        name = "Inne Otomoto"

    class OtherAutomotive(BaseAgent):
        sources = (OtherOtomoto,)
        profile = AgentProfile(id="other-auto", name="O", industry="I", description="d")

    registry = AgentRegistry()
    registry.register(AutomotiveAgent)
    with pytest.raises(ValueError, match="'otomoto' already belongs to OtomotoSource"):
        registry.register(OtherAutomotive)
    assert registry.get("other-auto") is None


@pytest.mark.parametrize(
    "entry, message",
    [
        ("otomoto", "is not a DataSource class"),
        (Tool, "is not a DataSource class"),
    ],
)
def test_only_source_classes_can_be_declared(entry, message):
    class Broken(BaseAgent):
        sources = (entry,)
        profile = AgentProfile(id="broken", name="B", industry="I", description="d")

    with pytest.raises(TypeError, match=message):
        AgentRegistry().register(Broken)


def test_source_definitions_are_checked_at_registration():
    class NoId(DataSource):
        name = "Bez id"
        kind = SourceKind.web
        description = "d"

    class BadId(OtomotoSource):
        id = "Otomoto-PL"

    class Reserved(OtomotoSource):
        id = "user_otomoto"  # the prefix of the user's own sources

    class BadDestination(OtomotoSource):
        id = "otomoto2"
        destination_fields = ("api_url",)  # not a declared field

    for source_cls, fragment in (
        (NoId, "missing class attribute 'id'"),
        (BadId, "must match"),
        (Reserved, "reserved"),
        (BadDestination, "destination field 'api_url'"),
    ):

        class Agent(BaseAgent):
            sources = (source_cls,)
            profile = AgentProfile(id="checked", name="C", industry="I", description="d")

        with pytest.raises(TypeError, match=fragment):
            AgentRegistry().register(Agent)


def test_the_profile_narrows_only_the_mothers_sources():
    class Narrow(AutomotiveAgent):
        profile = AgentProfile(id="narrow-auto", name="N", industry="I", description="d", data_sources=["eurostat"])

    agent = Narrow(FakeProvider())
    assert [s.id for s, _ in agent.resolve_sources(None)] == ["eurostat", "otomoto"]

    class Typo(BaseAgent):
        profile = AgentProfile(id="typo", name="T", industry="I", description="d", data_sources=["eurostatt"])

    with pytest.raises(TypeError, match="eurostatt"):
        AgentRegistry().register(Typo)


def test_instances_are_shared_except_profile_configured_ones():
    a, b = AutomotiveAgent(FakeProvider()), FashionEcommerceAgent(FakeProvider())
    by_id_a = {s.id: s for s, _ in a.resolve_sources(None)}
    by_id_b = {s.id: s for s, _ in b.resolve_sources(None)}
    assert by_id_a["wikipedia"] is by_id_b["wikipedia"]  # one HTTP cache for every agent
    assert by_id_a["ga4"] is by_id_b["ga4"]
    assert "web" not in by_id_a  # web_search=False: WebSource sits out
    assert isinstance(by_id_b["web"], WebSource) and by_id_b["web"] is not WebSource.for_agent(b.profile)


# ---------------------------------------------------------------------------
# The registry: which accounts the platform offers and who uses them
# ---------------------------------------------------------------------------


def test_registry_collects_every_agents_account_sources():
    registry = AgentRegistry()
    assert [cls.id for cls in registry.account_sources()] == ["ga4", "google_ads", "search_console", "meta_ads"]
    registry.register(FashionEcommerceAgent)
    registry.register(AutomotiveAgent)
    assert [cls.id for cls in registry.account_sources()] == [
        "ga4", "google_ads", "search_console", "meta_ads", *SHOP_IDS, "otomoto",
    ]  # fmt: skip
    assert registry.agents_using("otomoto") == [AutomotiveAgent]
    assert registry.agents_using("shopify") == [FashionEcommerceAgent]
    assert registry.agents_using("meta_ads") == [FashionEcommerceAgent, AutomotiveAgent]
    assert registry.source_origin("otomoto") == ("industry", "Motoryzacja")
    assert registry.source_origin("woocommerce") == ("industry", "E-commerce")
    assert registry.source_origin("search_console") == ("base", "Agent matka")
    assert registry.source_origin("nie_ma") is None


def test_accounts_api_says_when_an_agent_left_a_mothers_account_out():
    class OnlyAnalytics(BaseAgent):
        profile = AgentProfile(id="analytics", name="Analityk", industry="I", description="d", data_sources=["ga4"])

    registry = AgentRegistry()
    registry.register(FashionEcommerceAgent)
    registry.register(OnlyAnalytics)
    c = make_client(modules=("oauth",), agents=registry)
    register(c)
    accounts = {a["id"]: a for a in c.get("/api/accounts").json()}
    assert (accounts["ga4"]["used_by_all"], accounts["meta_ads"]["used_by_all"]) == (True, False)
    assert accounts["meta_ads"]["used_by"] == ["Strateg e-commerce: moda"]


def test_agents_using_respects_the_profiles_narrowing():
    class OnlyStats(BaseAgent):
        profile = AgentProfile(id="stats", name="S", industry="I", description="d", data_sources=["eurostat"])

    registry = AgentRegistry()
    registry.register(OnlyStats)
    assert registry.agents_using("eurostat") == [OnlyStats]
    assert registry.agents_using("ga4") == []
    assert "ga4" in [cls.id for cls in registry.account_sources()]  # the mother's stay connectable


# ---------------------------------------------------------------------------
# Runs and the GUI
# ---------------------------------------------------------------------------


def test_source_infos_say_where_each_source_comes_from():
    class Feed(DataSource):
        id = "user_feed1"
        name = "Mój feed"
        kind = SourceKind.web
        description = "d"

    agent = AutomotiveAgent(FakeProvider(), credentials=InMemoryCredentialStore(), user_sources=lambda uid: [Feed()])
    infos = {i.id: i for i in agent.source_infos("u1")}
    assert (infos["eurostat"].origin, infos["eurostat"].origin_label) == ("base", "Agent matka")
    assert (infos["otomoto"].origin, infos["otomoto"].origin_label) == ("industry", "Motoryzacja")
    assert (infos["user_feed1"].origin, infos["user_feed1"].origin_label) == ("user", "Twoje źródło")
    assert infos["otomoto"].status == SourceStatus.needs_connection
    assert infos["otomoto"].tools == ["otomoto_listings: Ogłoszenia dealera."]  # what the agent can do once connected


def test_industry_connector_tools_get_the_runs_credentials_and_date():
    store = InMemoryCredentialStore()
    store.set("u1", "otomoto", {"dealer_id": "77", "api_key": "k-test"})
    OtomotoSource.seen.clear()
    provider = ScriptedProvider([[ToolCall("1", "otomoto_listings", {})], [submit("2")]])
    run = AutomotiveAgent(provider, credentials=store).run(AgentTask(query="analiza", user_id="u1"))
    assert run.status.value == "succeeded", run.error
    assert OtomotoSource.seen == [{"dealer": "77", "key": "k-test", "today": run.reference_date}]
    result = str(provider.last_user_content(1))
    assert '"listings": 3' in result and "k-test" not in result

    # Another user without a connected account: the tool is not even offered
    agent = AutomotiveAgent(FakeProvider(), credentials=store)
    assert "otomoto_listings" not in agent.build_registry(agent.resolve_sources("u2")).names()


def test_an_industry_source_can_connect_through_the_google_login():
    class ShopAgent(EcommerceAgent):
        sources = (MerchantCenterSource,)
        profile = AgentProfile(id="shop-google", name="Sklep z Merchant Center", industry="E-commerce", description="d")

    store = InMemoryCredentialStore()
    store.set("u1", "merchant_center", {"merchant_id": "123", "oauth_refresh_token": "r"})
    store.set_access_token("u1", "merchant_center", AccessToken("ya29.merchant", provider="google"))
    MerchantCenterSource.tokens.clear()
    provider = ScriptedProvider([[ToolCall("1", "merchant_center_products", {})], [submit("2")]])
    run = ShopAgent(provider, credentials=store).run(AgentTask(query="analiza", user_id="u1"))
    assert run.status.value == "succeeded", run.error
    assert MerchantCenterSource.tokens == ["ya29.merchant"]

    # The platform's "Połącz z Google" asks for the industry source's scope too
    registry = AgentRegistry()
    registry.register(ShopAgent)
    c = make_client(modules=("oauth",), agents=registry, google_client_id="id", google_client_secret="secret")
    csrf = register(c)
    google = next(p for p in c.get("/api/connections/providers").json() if p["id"] == "google")
    assert google["sources"] == ["ga4", "google_ads", "search_console", "merchant_center"]
    r = c.post("/api/connections/google/start", json={"sources": ["merchant_center"]}, headers=csrf_headers(csrf))
    assert "auth%2Fcontent" in r.json()["authorization_url"]


def test_typed_key_sources_cannot_ask_for_an_oauth_token():
    ctx = ToolContext(agent_id="a", run_id="r", user_id="u1", memory=InMemoryStore(), access_token=lambda sid: AccessToken("t"))
    with pytest.raises(ToolError, match="brak powiązania OAuth"):
        OtomotoSource().access(ctx)


def test_api_offers_an_industry_agents_account_to_connect():
    registry = AgentRegistry()
    registry.register(FashionEcommerceAgent)
    registry.register(AutomotiveAgent)
    c = make_client(modules=("oauth",), agents=registry)
    csrf = register(c)

    accounts = {a["id"]: a for a in c.get("/api/accounts").json()}
    otomoto = accounts["otomoto"]
    assert (otomoto["origin"], otomoto["origin_label"], otomoto["used_by"]) == (
        "industry",
        "Motoryzacja",
        ["Strateg motoryzacji"],
    )
    assert otomoto["status"] == "needs_connection" and otomoto["oauth_provider"] is None
    assert otomoto["tools"] == ["otomoto_listings: Ogłoszenia dealera."]
    assert accounts["ga4"]["used_by"] == ["Strateg e-commerce: moda", "Strateg motoryzacji"]
    assert accounts["ga4"]["used_by_all"] is True and otomoto["used_by_all"] is False

    r = c.put(
        "/api/accounts/otomoto/credentials",
        json={"values": {"dealer_id": "77", "api_key": "SEKRET-OTOMOTO"}},
        headers=csrf_headers(csrf),
    )
    assert r.status_code == 200 and r.json()["status"] == "ready" and "SEKRET" not in r.text

    auto = {s["id"]: s for s in c.get("/api/agents/automotive-test/sources").json()}
    assert [s for s in auto if s in ("otomoto", "shopify")] == ["otomoto"]
    assert (auto["otomoto"]["status"], auto["otomoto"]["origin"]) == ("ready", "industry")
    assert (auto["meta_ads"]["origin"], auto["meta_ads"]["origin_label"]) == ("base", "Agent matka")
    fashion = {s["id"]: s for s in c.get("/api/agents/ecommerce-fashion/sources").json()}
    assert "otomoto" not in fashion and fashion["shopify"]["origin_label"] == "E-commerce"
