"""PWA: instalacja kokpitu i zachowanie bez serwera (HAR-325).

Front testu to kopia builda w tmp_path (z dopiskiem wersji), podana produkcyjnej aplikacji
przez `zamontuj_front` - wspolny src/cockpit/static zostaje nietkniety.
"""
from __future__ import annotations

import os
import re
import shutil
import struct
import sys
import time
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.baza,
    pytest.mark.browser_context_args(service_workers="allow"),
]

KORZEN = Path(__file__).resolve().parents[2]
BUILD = KORZEN / "src" / "cockpit" / "static"
LIMIT_MS = 15_000
ZDANIE_OFFLINE = "Kokpit jest niedostępny: brak połączenia z serwerem."

# Podmienia front w produkcyjnej aplikacji, potem startuje uvicorna z argumentow jak zwykle.
START_Z_WLASNYM_FRONTEM = """
import pathlib, sys, uvicorn
from cockpit.api import app as m
trasy = m.app.router.routes
trasy[:] = [t for t in trasy if getattr(t, "name", None) != "front"]
assert m.zamontuj_front(m.app, pathlib.Path(sys.argv.pop(1)))
uvicorn.main()
"""


def _oznacz_wersje(katalog: Path, wersja: str) -> None:
    index = katalog / "index.html"
    html = (BUILD / "index.html").read_text(encoding="utf-8")
    assert "</body>" in html
    index.write_text(
        html.replace("</body>", f'<p id="wersja-frontu">wersja {wersja}</p></body>'),
        encoding="utf-8",
    )


@pytest.fixture
def front(tmp_path) -> Path:
    katalog = tmp_path / "front"
    shutil.copytree(BUILD, katalog)
    _oznacz_wersje(katalog, "pierwsza")
    return katalog


@pytest.fixture
def argv_kokpitu(front) -> list[str]:
    return [sys.executable, "-c", START_Z_WLASNYM_FRONTEM, str(front), "cockpit.api.app:app"]


def _wejdz_pod_kontrole_sw(strona: Page, adres: str) -> None:
    """Otwiera kokpit i odswieza go, az strone obsluguje zarejestrowany service worker."""
    strona.goto(adres)
    strona.wait_for_function(
        "async () => !!(await navigator.serviceWorker.getRegistration())?.active",
        timeout=LIMIT_MS,
    )
    strona.reload()   # pierwsza wizyta nie ma kontrolera, jesli sw.js nie robi clients.claim()
    strona.wait_for_function("navigator.serviceWorker.controller !== null", timeout=LIMIT_MS)


def _pobierz_png(adres: str) -> tuple[int, int]:
    odpowiedz = httpx.get(adres, timeout=10)
    assert odpowiedz.status_code == 200, f"{adres}: {odpowiedz.status_code}"
    assert odpowiedz.content[:8] == b"\x89PNG\r\n\x1a\n", f"{adres} to nie PNG"
    return struct.unpack(">II", odpowiedz.content[16:24])


def test_kokpit_da_sie_zainstalowac_na_telefonie_i_komputerze(page, adres_kokpitu):
    _wejdz_pod_kontrole_sw(page, adres_kokpitu)

    adres_manifestu = page.locator('link[rel="manifest"]').evaluate("l => l.href", timeout=LIMIT_MS)
    assert adres_manifestu == f"{adres_kokpitu}/manifest.webmanifest"
    odpowiedz = httpx.get(adres_manifestu, timeout=10)
    assert odpowiedz.status_code == 200
    manifest = odpowiedz.json()
    assert manifest["display"] == "standalone"
    assert manifest["name"]

    ikony = {
        (ikona["src"].lstrip("/"), ikona["sizes"], ikona.get("purpose", "any"))
        for ikona in manifest["icons"]
    }
    assert {
        ("icon-192.png", "192x192", "any"),
        ("icon-512.png", "512x512", "any"),
        ("icon-maskable-512.png", "512x512", "maskable"),
    } <= ikony
    for nazwa, bok in (("icon-192.png", 192), ("icon-512.png", 512), ("icon-maskable-512.png", 512)):
        assert _pobierz_png(f"{adres_kokpitu}/{nazwa}") == (bok, bok), nazwa

    apple = page.locator('link[rel="apple-touch-icon"]').evaluate("l => l.href", timeout=LIMIT_MS)
    assert apple == f"{adres_kokpitu}/apple-touch-icon.png"
    assert _pobierz_png(apple) == (180, 180)

    rejestracja = page.evaluate(
        "async () => { const r = await navigator.serviceWorker.getRegistration();"
        " return [r.scope, r.active.scriptURL]; }"
    )
    assert rejestracja == [f"{adres_kokpitu}/", f"{adres_kokpitu}/sw.js"]


def test_kolory_zainstalowanej_aplikacji_sa_kolorami_kokpitu(adres_kokpitu):
    tokeny = (KORZEN / "web" / "src" / "tokeny.css").read_text(encoding="utf-8")
    # pierwszy komplet w pliku to motyw jasny
    nav = re.search(r"--nav:\s*(#[0-9A-Fa-f]{6})", tokeny)[1]
    ground = re.search(r"--ground:\s*(#[0-9A-Fa-f]{6})", tokeny)[1]

    odpowiedz = httpx.get(f"{adres_kokpitu}/manifest.webmanifest", timeout=10)
    assert odpowiedz.status_code == 200
    manifest = odpowiedz.json()

    assert manifest["theme_color"].upper() == nav.upper()
    assert manifest["background_color"].upper() == ground.upper()


def test_po_wylogowaniu_i_bez_serwera_zadne_dane_kokpitu_nie_sa_dostepne_z_pamieci(
    page, adres_kokpitu, dane_wlasciciela, zatrzymaj_kokpit,
):
    email, haslo = dane_wlasciciela
    _wejdz_pod_kontrole_sw(page, adres_kokpitu)
    odczytane: set[str] = set()
    page.on("response", lambda r: odczytane.add(r.url) if (
        "/api/" in r.url and r.request.method == "GET" and r.status == 200) else None)
    page.get_by_label("E-mail").fill(email)
    page.get_by_label("Hasło", exact=True).fill(haslo)
    page.get_by_role("button", name="Zaloguj się", exact=True).click()
    expect(page.get_by_role("button", name="Uruchom", exact=True)).to_be_visible()

    # jawny odczyt pod kontrola SW: lista nie zalezy od tego, co akurat pobral widok
    dane = [f"{adres_kokpitu}/api/{s}" for s in ("runners", "runs", "projects")]
    statusy = page.evaluate(
        "async (adresy) => Promise.all(adresy.map(async a => (await fetch(a)).status))", dane)
    assert statusy == [200, 200, 200]
    assert set(dane) <= odczytane

    page.get_by_test_id("wejscie-w-konto").click()
    page.get_by_role("button", name="Wyloguj", exact=True).click()
    expect(page.get_by_role("heading", name="Logowanie")).to_be_visible()
    zatrzymaj_kokpit()

    # strumienie SSE nie koncza odpowiedzi, wiec ich nie odpytujemy
    adresy = sorted(a for a in odczytane if not a.split("?")[0].endswith("/events"))
    dostepne = page.evaluate(
        """async (adresy) => {
            const wynik = [];
            for (const a of adresy) {
                try {
                    const r = await fetch(a, { signal: AbortSignal.timeout(5000) });
                    wynik.push(`${r.status} ${a}`);
                } catch (e) {
                    if (e.name !== "TypeError") wynik.push(`${e.name} ${a}`);
                }
            }
            return wynik;
        }""",
        adresy,
    )
    assert dostepne == [], "odpowiedzi /api/ dostepne bez serwera"
    assert page.evaluate("caches.keys()") == []


def test_bez_polaczenia_kokpit_mowi_ze_serwer_jest_niedostepny(
    page, adres_kokpitu, zatrzymaj_kokpit,
):
    _wejdz_pod_kontrole_sw(page, adres_kokpitu)
    zatrzymaj_kokpit()

    page.reload()

    expect(page.get_by_text(ZDANIE_OFFLINE, exact=True)).to_be_visible(timeout=LIMIT_MS)


def test_zwykle_otwarcie_bez_serwera_nie_pokazuje_zapamietanej_starej_strony(
    context, page, adres_kokpitu, front, zatrzymaj_kokpit,
):
    # strona sprzed miesiaca: przegladarka uznaje ja za swieza i bez Cache-Control nie pyta serwera
    miesiac_temu = time.time() - 30 * 24 * 3600
    os.utime(front / "index.html", (miesiac_temu, miesiac_temu))
    _wejdz_pod_kontrole_sw(page, adres_kokpitu)
    zatrzymaj_kokpit()

    nowa_karta = context.new_page()
    nowa_karta.goto(adres_kokpitu)   # bez reload(): odswiezenie wymusza zapytanie do serwera

    expect(nowa_karta.get_by_text(ZDANIE_OFFLINE, exact=True)).to_be_visible(timeout=LIMIT_MS)


def test_adres_sekcji_bez_ukosnika_otwiera_kokpit(page, adres_kokpitu):
    _wejdz_pod_kontrole_sw(page, adres_kokpitu)

    page.goto(f"{adres_kokpitu}/runy")

    expect(page).to_have_url(f"{adres_kokpitu}/runy/", timeout=LIMIT_MS)
    expect(page.get_by_role("heading", name="Logowanie")).to_be_visible(timeout=LIMIT_MS)


def test_po_wdrozeniu_nowego_frontu_odswiezenie_pokazuje_nowa_wersje(page, adres_kokpitu, front):
    _wejdz_pod_kontrole_sw(page, adres_kokpitu)
    znacznik = page.locator("#wersja-frontu")
    expect(znacznik).to_have_text("wersja pierwsza", timeout=LIMIT_MS)

    _oznacz_wersje(front, "druga po wdrozeniu")   # inna dlugosc = inny ETag
    page.reload()   # dokladnie jedno: drugie ukryloby "stara z pamieci, nowa w tle"

    expect(znacznik).to_have_text("wersja druga po wdrozeniu", timeout=LIMIT_MS)
