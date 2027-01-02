"""Logowanie przez Google w prawdziwej przegladarce na PostgreSQL (HAR-216).

Dostawca to atrapa `atrapa_oidc`; kokpit dostaje jej adres zmienna COCKPIT_GOOGLE_ISSUER.
Selektory UI wg kontraktu: link "Zaloguj przez Google", sekcja "Google" (aria-label) w
Ustawieniach, w panelu konta bez hasla pole "Nowe haslo" i przycisk "Ustaw haslo".
Komunikaty: odmowa i blad w roli `alert`, polaczenie i ustawienie hasla w roli `status`.
"""
from __future__ import annotations

import asyncio
import os
import re
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from playwright.sync_api import Page, expect
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from atrapa_oidc import CLIENT_ID, CLIENT_SECRET, AtrapaOidc

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

LIMIT_S = 10
LIMIT_MS = LIMIT_S * 1000
NOWE_HASLO = "haslo-ustawione-po-google-1"
PODPIS = (
    "Ten przycisk widać tylko wtedy, gdy instancja ma skonfigurowaną aplikację OAuth. "
    "Logowanie hasłem działa zawsze."
)


@pytest.fixture
def atrapa_google():
    atrapa = AtrapaOidc()
    atrapa.email = "osoba-z-google@example.com"
    yield atrapa
    atrapa.zamknij()


@pytest.fixture
def dodatkowe_env_kokpitu(request) -> dict[str, str]:
    """Bez atrapy: kokpit bez aplikacji OAuth. COCKPIT_CIASTECZKO_SECURE=0 ustawia `adres_kokpitu`."""
    if "atrapa_google" not in request.fixturenames:
        return {}
    return {
        "COCKPIT_GOOGLE_CLIENT_ID": CLIENT_ID,
        "COCKPIT_GOOGLE_CLIENT_SECRET": CLIENT_SECRET,
        "COCKPIT_GOOGLE_ISSUER": request.getfixturevalue("atrapa_google").url,
    }


@pytest.fixture
def google(atrapa_google, adres_kokpitu) -> AtrapaOidc:
    # port kokpitu znany dopiero teraz: atrapa odsyla przegladarke na ten adres, nie na redirect_uri
    atrapa_google.adres_dla_przegladarki = adres_kokpitu
    return atrapa_google


def _baza(zapytanie: str, parametry: dict | None = None) -> list[tuple]:
    async def _pytaj():
        engine = create_async_engine(os.environ["COCKPIT_TEST_DATABASE_URL"])
        try:
            async with engine.connect() as conn:
                return [tuple(w) for w in await conn.execute(text(zapytanie), parametry or {})]
        finally:
            await engine.dispose()

    # sync API playwrighta trzyma petle zdarzen w watku testu: osobny watek i petla
    with ThreadPoolExecutor(max_workers=1) as pula:
        return pula.submit(lambda: asyncio.run(_pytaj())).result(timeout=60)


def _konta(email: str) -> list[tuple]:
    return _baza('SELECT id, haslo_skrot FROM "user" WHERE email = :e', {"e": email})


def _otworz_logowanie(strona: Page, adres: str) -> None:
    """Ekran logowania po odpowiedzi konfiguracji: bez niej brak przycisku nic by nie dowodzil."""
    with strona.expect_response(
        lambda r: r.url.endswith("/api/konto/konfiguracja"), timeout=LIMIT_MS
    ):
        strona.goto(adres)
    expect(strona.get_by_role("heading", name="Logowanie")).to_be_visible(timeout=LIMIT_MS)


def _przycisk_google(strona: Page):
    return strona.get_by_role("link", name="Zaloguj przez Google", exact=True)


def _zaloguj_przez_google(strona: Page, adres: str) -> None:
    _otworz_logowanie(strona, adres)
    _przycisk_google(strona).click()


def _w_kokpicie(strona: Page) -> None:
    expect(strona.get_by_role("button", name="Uruchom", exact=True)).to_be_visible(timeout=LIMIT_MS)


def test_bez_aplikacji_oauth_nie_ma_przycisku_google_a_logowanie_haslem_dziala(
    page, adres_kokpitu, dane_wlasciciela
):
    email, haslo = dane_wlasciciela
    _otworz_logowanie(page, adres_kokpitu)
    page.wait_for_timeout(300)   # czas na przetworzenie konfiguracji przez front

    expect(_przycisk_google(page)).to_have_count(0)
    expect(page.get_by_text(PODPIS)).to_have_count(0)
    page.get_by_label("Adres e-mail", exact=True).fill(email)
    page.get_by_label("Hasło", exact=True).fill(haslo)
    page.get_by_role("button", name="Zaloguj się", exact=True).click()
    _w_kokpicie(page)


def test_logowanie_przez_google_zaklada_konto_i_wpuszcza_do_kokpitu(page, adres_kokpitu, google):
    _otworz_logowanie(page, adres_kokpitu)
    expect(page.get_by_text(PODPIS)).to_be_visible(timeout=LIMIT_MS)
    assert _konta(google.email) == []

    _przycisk_google(page).click()

    _w_kokpicie(page)
    assert len(_konta(google.email)) == 1
    page.get_by_test_id("wejscie-w-konto").click()
    expect(page.get_by_role("button", name="Ustaw hasło", exact=True)).to_be_visible(
        timeout=LIMIT_MS)
    expect(page.get_by_label("Obecne hasło")).to_have_count(0)
    expect(page.get_by_text("usunięte")).to_have_count(0)


def test_niepotwierdzony_adres_daje_komunikat_na_ekranie_logowania_i_nie_zaklada_konta(
    page, adres_kokpitu, google
):
    google.email_verified = False

    _zaloguj_przez_google(page, adres_kokpitu)

    expect(page.get_by_role("alert")).to_contain_text(
        re.compile("niepotwierdzon|niezweryfikowan|nie potwierdzi", re.I), timeout=LIMIT_MS)
    expect(page.get_by_role("heading", name="Logowanie")).to_be_visible(timeout=LIMIT_MS)
    expect(page).not_to_have_url(re.compile("google_blad"), timeout=LIMIT_MS)
    assert _konta(google.email) == []


@pytest.mark.parametrize(
    "kod", ["wylaczone", "anulowano", "stan", "niezweryfikowany", "dostawca", "token"])
def test_kazdy_kod_odmowy_ma_czytelny_komunikat_i_znika_z_paska_adresu(page, adres_kokpitu, kod):
    page.goto(f"{adres_kokpitu}/#google_blad={kod}")

    expect(page.get_by_role("alert")).to_contain_text("Google", timeout=LIMIT_MS)
    expect(page).not_to_have_url(re.compile("google_blad"), timeout=LIMIT_MS)


def test_polaczenie_z_kontem_mowi_o_usunietym_hasle_a_nowe_mozna_ustawic_w_kokpicie(
    page, adres_kokpitu, google, dane_wlasciciela
):
    email, haslo = dane_wlasciciela
    google.email = email
    ((user_id, _),) = _konta(email)
    assert _baza('SELECT email_zweryfikowany_at FROM "user" WHERE email = :e', {"e": email}) == [
        (None,)]   # zasiew nie potwierdza adresu: to jest przypadek polaczenia

    _zaloguj_przez_google(page, adres_kokpitu)

    _w_kokpicie(page)
    komunikat = page.get_by_role("status").filter(has_text="usunięte")
    expect(komunikat).to_be_visible(timeout=LIMIT_MS)
    for slowo in ("kokpicie", "zespołu", "zaproszenia", "runnery"):
        expect(komunikat).to_contain_text(slowo)
    expect(page).not_to_have_url(re.compile("google="), timeout=LIMIT_MS)
    assert [w[0] for w in _konta(email)] == [user_id]

    page.get_by_test_id("wejscie-w-konto").click()
    page.get_by_label("Nowe hasło").fill(NOWE_HASLO)
    page.get_by_role("button", name="Ustaw hasło", exact=True).click()

    # po ustawieniu hasla panel wraca do zwyklej zmiany (z obecnym haslem)
    expect(page.get_by_label("Obecne hasło")).to_be_visible(timeout=LIMIT_MS)
    expect(page.get_by_role("button", name="Ustaw hasło", exact=True)).to_have_count(0)
    for proba, status in ((NOWE_HASLO, 200), (haslo, 401)):
        odp = httpx.post(f"{adres_kokpitu}/api/konto/logowanie",
                         json={"email": email, "haslo": proba}, timeout=LIMIT_S)
        assert odp.status_code == status, proba


def test_ustawienia_pokazuja_aplikacje_google_i_adres_zwrotny_bez_sekretu(
    page, adres_kokpitu, google
):
    _zaloguj_przez_google(page, adres_kokpitu)
    _w_kokpicie(page)

    page.get_by_role("button", name="Ustawienia", exact=True).click()

    sekcja = page.get_by_label("Google", exact=True)
    expect(sekcja).to_contain_text(CLIENT_ID, timeout=LIMIT_MS)
    expect(sekcja).to_contain_text("/api/auth/google/callback")
    for zmienna in ("COCKPIT_GOOGLE_CLIENT_ID", "COCKPIT_GOOGLE_CLIENT_SECRET"):
        expect(sekcja).to_contain_text(zmienna)
    expect(sekcja.get_by_role("button", name=re.compile("kopiuj", re.I))).to_be_visible()
    expect(sekcja.locator("input[type=password]")).to_have_count(0)
    assert CLIENT_SECRET not in page.content()
