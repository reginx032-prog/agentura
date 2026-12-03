# Agent Platform

Agenci AI do analizy trendów i decyzji marketingowych. Jeden **agent matka**
(`BaseAgent`) to wspólny szablon: metodologia, kontrakt raportu, narzędzia
i źródła danych, w tym konta Google i Meta, z których korzysta każda branża.
Każda branża dostaje własnego agenta, który po nim dziedziczy i dokłada własne
źródła (np. sklepy w e-commerce, Otomoto w motoryzacji).
Użytkownicy logują się, łączą własne konta (Google, Meta) i dodają własne źródła.

## Uruchomienie

```powershell
cd agent-platform
.venv\Scripts\python -m uvicorn webapi.app:app_factory --factory --app-dir src
```

Otwórz http://localhost:8000 i załóż konto (pierwsze konto zostaje administratorem).

- Konfiguracja jest w `.env` (wzór: `.env.example`). Bez `ANTHROPIC_API_KEY`
  aplikacja działa w **trybie demo**: cała pętla agenta, narzędzia i źródła
  działają naprawdę, a odpowiedzi „modelu” są zaskryptowane.
- Analiza z prawdziwym modelem trwa 2–4 min i kosztuje około 0,4–0,8 USD.
- Baza danych (SQLite) i klucz szyfrowania trybu deweloperskiego powstają
  w `data/` (folder jest w `.gitignore`).

Pierwsza instalacja (jeśli nie ma `.venv`):

```powershell
py -3.14 -m venv .venv
.venv\Scripts\python -m pip install anthropic httpx pydantic fastapi "uvicorn[standard]" sqlalchemy argon2-cffi cryptography defusedxml tzdata pytest
```

Testy: `.venv\Scripts\python -m pytest` (backend) i `node --test "frontend/tests/*.test.mjs"` (frontend).

## Architektura

```
frontend/              GUI: vanilla JS, ES modules, bez kroku budowania
   │  HTTP /api (sesja w ciasteczku HttpOnly + token CSRF)
src/webapi/            FastAPI: fabryka aplikacji, middleware bezpieczeństwa, endpointy
src/auth/              konta, hasła (argon2id), sesje, limity prób, audyt, szyfrowanie
src/auth/oauth/        połączenia kont Google i Meta (OAuth2 + PKCE)
src/user_sources/      własne źródła użytkownika + klient HTTP chroniony przed SSRF
src/storage/           SQLAlchemy: tabele, historia analiz, pamięć agentów
src/industry_agents/   agenci branżowi = profil + własne źródła + opcjonalne haki
   sources/            konektory branżowe (np. sklepy dla e-commerce)
src/agentcore/         agent matka: pętla, prompt, kontrakt raportu, narzędzia,
                       źródła danych, providerzy modelu (Claude / demo)
```

`agentcore` nie zależy od FastAPI, bazy ani GUI.

### Agent matka

- Metodologia (cel → dowody → trendy → decyzje → ryzyka), zasady uczciwości
  i hierarchia źródeł: dane klienta > konta klienta > statystyki publiczne >
  sygnały zainteresowania > strony www > wiedza modelu.
- Raport w stałym formacie, oddawany wyłącznie narzędziem `submit_report`
  (schemat strict) i sprawdzany: daty w horyzoncie, KPI, najwyżej dwie
  rekomendacje o priorytecie „wysoki”, pewność zgodna z rodzajem dowodu,
  adresy źródeł. Adres źródła jest oznaczany jako potwierdzony tylko wtedy,
  gdy model naprawdę dostał go w wynikach wyszukiwania lub narzędzia.
- Narzędzia: `calculate_trend`, `compare_budget_plans`, `save_insight`,
  `recall_insights`. Pamięć przechowuje rodzaj wpisu i źródła; dane klienta
  zapisuje dosłownie, żeby kolejna analiza nie musiała o nie pytać.
- Horyzont jako liczba miesięcy, daty od–do albo opis tekstowy.

### Źródła danych

Źródła agenta matki (dziedziczy je każdy agent):

| Źródło | Rodzaj | Dostęp |
|---|---|---|
| Internet (wyszukiwarka + `web_fetch`) | strony www | wbudowane |
| Wikipedia: odsłony artykułów | zainteresowanie | wbudowane, wymaga `SOURCES_USER_AGENT` z kontaktem |
| Eurostat (sprzedaż, e-commerce, inflacja, nastroje) | statystyki | wbudowane |
| GUS Bank Danych Lokalnych | statystyki | wbudowane |
| Google Analytics 4 | konto | logowanie Google (OAuth) albo klucz konta usługi |
| Google Ads (wyniki kampanii + Planer słów kluczowych) | konto | logowanie Google (OAuth) |
| Google Search Console | konto | logowanie Google (OAuth) |
| Meta Ads (Facebook, Instagram) | konto | logowanie Facebook (OAuth) albo token użytkownika systemowego |

Źródła dodane przez agentów branżowych:

| Źródło | Kto dodaje | Dostęp |
|---|---|---|
| Shopify, WooCommerce, PrestaShop (szkielet: dane dostępowe i status, bez narzędzi) | `EcommerceAgent` (agenci e-commerce) | klucze API (szyfrowane) |

Do tego każdy użytkownik dodaje własne źródła: strona www, RSS, CSV / arkusz
Google, API JSON (pobierane przez serwer z ochroną SSRF).

Konektory Google i Meta pobierają dane przez oficjalne API tylko do odczytu,
z tokenem użytkownika odświeżanym przez serwer. Wyniki wracają do modelu jako
szeregi gotowe do `calculate_trend` (dzień / tydzień / miesiąc, z oznaczeniem
niepełnych okresów) albo zestawienia top N z porównaniem do poprzedniego okresu.

### Źródła w klasach agentów

Każda klasa agenta wymienia w `sources` tylko źródła, które sama dodaje.
Agent dostaje źródła całej hierarchii klas: najpierw agenta matki, potem
każdej klasy pośredniej, na końcu swoje. Podklasa rozszerza więc zestaw
rodzica i nie może go przypadkiem zgubić. Przykład agenta motoryzacyjnego:

```python
# src/industry_agents/sources/otomoto.py
class OtomotoSource(AccountSource):          # konto użytkownika (dane dostępowe w GUI)
    id = "otomoto"                           # unikalne w całej platformie, prefiks nazw narzędzi
    name = "Otomoto"
    description = "Co mierzy i kiedy używać. Ograniczenia: ..."
    credential_fields = [...]                # pola formularza w zakładce Źródła
    implemented = True

    def connector_tools(self):               # narzędzia otomoto_* (tylko do odczytu)
        ...

# src/industry_agents/automotive.py
@registry.register
class AutomotiveAgent(BaseAgent):
    sources = (OtomotoSource,)               # + wszystko od agenta matki (Google, Meta, statystyki...)
    sources_label = "Motoryzacja"
    profile = AgentProfile(id="automotive", ...)
```

- Wspólny poziom branży to klasa bez profilu, np. `EcommerceAgent` ze
  sklepami; `FashionEcommerceAgent(EcommerceAgent)` dziedziczy matkę i sklepy.
- Źródło konta (`AccountSource`) agenta branżowego automatycznie pojawia się
  w zakładce Źródła → „Konta platform” (grupa „Branżowe”) z formularzem danych
  dostępowych. Jeśli łączy się przez logowanie Google lub Meta, deklaruje to
  w `oauth = oauth_binding("google", [ZAKRES], oauth_refresh_token="refresh_token")`.
- Rejestr sprawdza przy starcie: poprawne klasy źródeł, unikalne `id` w całej
  platformie (dane dostępowe są zapisywane per `id`), znane identyfikatory
  w `AgentProfile.data_sources` (to pole zawęża tylko źródła matki) i to, że
  źródła deklarują tylko klasy agentów (nie zwykłe domieszki).
- Narzędzie konektora bierze dane użytkownika (identyfikatory, klucze API) przez
  `self.credential_values(ctx)`, a świeży token logowania Google lub Meta przez
  `self.access(ctx)` (tylko źródła z `oauth`). Woła API przez `self.api` (token
  tylko w nagłówku, bez przekierowań, błędy po polsku) i zwraca `source_result(...)`.
  Szeregi oznacza `partial: true` dla okresów niepełnych; `calculate_trend` je pomija.
  Adres sklepu wpisany przez użytkownika wolno pobierać tylko przez
  `SafeHttpClient`, a jego pole musi mieć kontrolę w `DESTINATION_CHECKS`.

Wzór agenta: `src/industry_agents/ecommerce_fashion.py`.

## Połączenia kont (OAuth)

Aplikacje rejestruje operator platformy:

- **Google**: Google Cloud Console → Credentials → OAuth client (Web).
  Redirect URI: `{PUBLIC_BASE_URL}/api/connections/google/callback`.
  Zmienne: `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`.
  W tym samym projekcie włącz Google Analytics Data API, Google Ads API
  i Google Search Console API. Zakresy (analytics.readonly, adwords,
  webmasters.readonly) są wrażliwe: zanim aplikację wypróbuje ktoś spoza listy
  testerów, Google wymaga jej weryfikacji. Google Ads nie wymaga już tokenu
  programisty (wycofany 9.09.2026): poziom dostępu ma projekt Google Cloud,
  a Planer słów kluczowych potrzebuje poziomu Basic lub Standard
  (wniosek w Cloud Console). Wersja API: `GOOGLE_ADS_API_VERSION` (domyślnie v26).
- **Meta**: Meta for Developers → aplikacja z Facebook Login i Marketing API.
  Redirect URI: `{PUBLIC_BASE_URL}/api/connections/meta/callback`.
  Zmienne: `META_APP_ID`, `META_APP_SECRET`, `META_GRAPH_VERSION`
  (domyślnie v27.0; wersje Marketing API żyją około roku, v23.0 przestała
  działać dla danych reklam 9.06.2026). Do kont reklamowych innych firm
  aplikacja potrzebuje dostępu zaawansowanego do uprawnienia `ads_read`
  (App Review).

Bez tych zmiennych przyciski „Połącz” pokazują, czego brakuje.

## Bezpieczeństwo w skrócie

- Hasła: argon2id; ograniczanie prób logowania i rejestracji (HTTP 429), bez
  trwałej blokady konta; identyczne odpowiedzi i czas dla nieznanego e-maila.
- Sesje: losowy token w ciasteczku HttpOnly, SameSite=Lax (`__Host-` i Secure
  przy https); w bazie tylko SHA-256 tokenu; wygasanie po bezczynności
  i absolutne; zmiana hasła kończy pozostałe sesje.
- Każde żądanie zmieniające dane wymaga tokenu CSRF i własnego Origin.
  Nagłówki CSP, `nosniff`, `frame-ancestors 'none'`, limit rozmiaru żądań,
  lista dozwolonych hostów.
- Sekrety (tokeny OAuth, klucze API, klucze własnych źródeł) szyfrowane
  (Fernet, rotacja kluczy) i związane z właścicielem; nigdy nie wracają przez API.
- OAuth: jednorazowy `state` związany z sesją, PKCE (Google), parametry
  adresu powrotnego poza logami.
- Własne źródła: serwer sprawdza adres przy każdym połączeniu (także po DNS
  i przekierowaniach); blokuje adresy prywatne, metadane chmury, IPv6
  lokalne; limity rozmiaru i czasu; RSS przez defusedxml.
- Treści z sieci, własnych źródeł i pamięci agent traktuje jako materiał do
  oceny, nie polecenia.
- Dziennik audytu zdarzeń bezpieczeństwa (bez sekretów).

- Koszty modelu: dzienny limit analiz na użytkownika (`MAX_RUNS_PER_USER_PER_DAY`)
  i na platformę (`MAX_RUNS_PER_DAY`), budżet tokenów i wyszukiwań na jedną
  analizę, limity wywołań narzędzi; `RUN_ACCESS=admins` (domyślnie w produkcji)
  zostawia prawdziwy model administratorom i płatnym planom.
- Ciasteczko zaufanego urządzenia: zgadywanie hasła z innych adresów nie
  zablokuje właścicielowi logowania z jego przeglądarki.
- Usunięcie konta (zakładka „Konto”) odłącza konta u dostawców i kasuje
  wszystkie dane użytkownika.

### Administratorzy

W trybie development pierwsze założone konto zostaje administratorem.
W produkcji administratorami są tylko adresy z `ADMIN_EMAILS`.

### Rotacja klucza szyfrowania

1. Dopisz nowy klucz NA POCZĄTKU `APP_ENCRYPTION_KEYS` (stare zostaw za nim) i zrestartuj aplikację.
2. Przeszyfruj zapisane sekrety:
   ```powershell
   $env:PYTHONPATH = "src"; .venv\Scripts\python -m auth.rekey
   ```
3. Gdy raport pokaże 0 nieudanych, usuń stare klucze i zrestartuj.

Przy starcie aplikacja sprawdza, czy któryś klucz otwiera zapisane sekrety
(w produkcji odmówi startu, gdy żaden nie pasuje).

### Przed wdrożeniem produkcyjnym

- `APP_ENV=production`, `PUBLIC_BASE_URL` z https, `APP_ENCRYPTION_KEYS`,
  jawne `REGISTRATION_OPEN` (aplikacja odmówi startu bez nich), `ALLOWED_HOSTS`,
  `ADMIN_EMAILS`.
- Za reverse proxy: uruchom uvicorn z `--forwarded-allow-ips=<adres proxy>`
  (adres IP klienta ustala uvicorn tylko dla zaufanego proxy; nigdy `*`)
  i wyłącz logowanie query stringów dla `/api/connections/*/callback` w proxy.
- Jeden worker uvicorna (limity analiz i testów źródeł są w pamięci procesu)
  albo przeniesienie limitów do wspólnego magazynu.
- Limit wydatków w konsoli Anthropic jako ostatnia linia obrony.
- Firewall wychodzący blokujący sieci prywatne i adresy samego serwera
  (druga warstwa ochrony SSRF).
- PostgreSQL zamiast SQLite (`DATABASE_URL`) i migracje (np. Alembic).
- Kopie zapasowe bazy i kluczy szyfrowania (utrata klucza = utrata zapisanych
  tokenów, użytkownicy połączą konta ponownie).

## Plan dalszych prac

- Konektory sklepów (Shopify, WooCommerce, PrestaShop) w agencie e-commerce.
- Kolejni agenci branżowi z własnymi źródłami (np. motoryzacja z Otomoto).
- Analizy w tle z podglądem na żywo (SSE); oś czasu już zbiera zdarzenia.
- Potwierdzanie e-maila i reset hasła (wymaga wysyłki e-maili).
- Plany i płatności (`User.plan`, miejsce na limity w `run_agent`).
