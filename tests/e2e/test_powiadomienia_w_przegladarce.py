"""HAR-218 w prawdziwej przegladarce: licznik przy "Runy", lista, przejscie do kroku, ustawienia.

Kokpit bez SMTP. Run czekajacy na bramce powstaje w bazie z `user_id` zalogowanego wlasciciela,
zdarzenia wysyla test jak runner (Bearer + POST /api/events).
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from playwright.sync_api import expect
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from test_zespol import NAZWA_A, NAZWA_B, _dwa_zespoly, _przelacz_na, _przelacznik, _zespoly_sesji

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

LIMIT_MS = 12_000     # front odpytuje co 5 s
BRAMKA = "wdrozenie"
TICKET = "HAR-218"
WORKFLOW = "szkielet"
LICZNIK = "[data-licznik-powiadomien]"
POZYCJA = "[data-lista-powiadomien] [data-powiadomienie]"


def _w_bazie(zapytanie: str, parametry: dict | None = None, *, zapis: bool = False):
    async def _wykonaj():
        engine = create_async_engine(os.environ["COCKPIT_TEST_DATABASE_URL"])
        try:
            async with engine.begin() as conn:
                wynik = await conn.execute(text(zapytanie), parametry or {})
                return None if zapis else wynik.scalar_one()
        finally:
            await engine.dispose()

    with ThreadPoolExecutor(max_workers=1) as pula:
        return pula.submit(lambda: asyncio.run(_wykonaj())).result(timeout=60)


def _run_na_bramce(adres: str, token: str, email: str) -> str:
    run_id = str(uuid.uuid4())
    _w_bazie(
        "INSERT INTO run (id, tenant_id, runner_id, runner_kind, workflow, status, ticket_id, "
        'user_id, created_at) SELECT :id, r.tenant_id, r.id, \'local\', :wf, \'running\', :t, u.id, '
        'now() FROM runner r, "user" u WHERE u.email = :e LIMIT 1',
        {"id": run_id, "wf": WORKFLOW, "t": TICKET, "e": email}, zapis=True)
    # skonczone kroki przed bramka: jej karta laduje ponizej niskiego okna, wiec widac ja
    # tylko wtedy, gdy front rzeczywiscie przejdzie do kroku ze `step_id`
    wczesniejsze = [(f"krok-{i}", k) for i in range(8) for k in ("step_started", "step_finished")]
    for krok, kind in [*wczesniejsze, (BRAMKA, "step_waiting")]:
        odp = httpx.post(
            f"{adres}/api/events", headers={"Authorization": f"Bearer {token}"},
            json={"run_id": run_id, "event_id": str(uuid.uuid4()), "step_id": krok,
                  "agent_id": krok, "kind": kind},
            timeout=5)
        assert odp.status_code == 200, odp.text
    return run_id


def _licznik(strona, pasek: str = "pasek-boczny"):
    return strona.get_by_test_id(pasek).locator(LICZNIK)


def test_bez_skonfigurowanej_poczty_licznik_przy_runach_pojawia_sie_gdy_run_czeka_na_decyzje(
    zalogowana_strona, adres_kokpitu, token_runnera, dane_wlasciciela
):
    strona = zalogowana_strona
    stan = strona.request.get(f"{adres_kokpitu}/api/ustawienia/poczta", timeout=LIMIT_MS).json()
    assert stan["skonfigurowana"] is False
    expect(_licznik(strona)).to_be_hidden()

    _run_na_bramce(adres_kokpitu, token_runnera, dane_wlasciciela[0])

    expect(_licznik(strona)).to_have_text("1", timeout=LIMIT_MS)    # bez przeladowania strony


def test_klikniecie_powiadomienia_otwiera_czekajacy_krok_i_gasi_licznik(
    zalogowana_strona, adres_kokpitu, token_runnera, dane_wlasciciela
):
    strona = zalogowana_strona
    strona.set_viewport_size({"width": 1280, "height": 400})
    run_id = _run_na_bramce(adres_kokpitu, token_runnera, dane_wlasciciela[0])
    expect(_licznik(strona)).to_have_text("1", timeout=LIMIT_MS)
    strona.get_by_test_id("pasek-boczny").get_by_role("button", name=re.compile(r"^Runy")).click()
    expect(strona.locator(f"[data-run='{run_id}']")).to_have_attribute("data-wyrozniony", "true")
    pozycja = strona.locator(POZYCJA)
    expect(pozycja).to_have_count(1, timeout=LIMIT_MS)
    expect(pozycja).to_contain_text(WORKFLOW)
    expect(pozycja).to_contain_text(TICKET)

    pozycja.click()

    expect(strona).to_have_url(re.compile(rf"\?run={run_id}&step_id={BRAMKA}$"), timeout=LIMIT_MS)
    expect(strona.locator(f"[data-krok='{BRAMKA}']")).to_be_in_viewport(timeout=LIMIT_MS)
    expect(_licznik(strona)).to_be_hidden(timeout=LIMIT_MS)
    assert _w_bazie(
        "SELECT count(*) FROM powiadomienie WHERE run_id = :r AND przeczytane_at IS NOT NULL",
        {"r": run_id}) == 1


def test_na_telefonie_licznik_stoi_przy_runach_na_dolnym_pasku(
    zalogowana_strona, adres_kokpitu, token_runnera, dane_wlasciciela
):
    strona = zalogowana_strona
    strona.set_viewport_size({"width": 390, "height": 800})

    _run_na_bramce(adres_kokpitu, token_runnera, dane_wlasciciela[0])

    expect(_licznik(strona, "pasek-dolny")).to_have_text("1", timeout=LIMIT_MS)
    expect(_licznik(strona, "pasek-dolny")).to_be_visible()


def test_link_z_listu_otwarty_bez_sesji_prowadzi_po_zalogowaniu_do_kroku(
    page, adres_kokpitu, token_runnera, dane_wlasciciela
):
    email, haslo = dane_wlasciciela
    run_id = _run_na_bramce(adres_kokpitu, token_runnera, email)
    page.set_viewport_size({"width": 1280, "height": 400})
    page.goto(f"{adres_kokpitu}/?run={run_id}&step_id={BRAMKA}")

    page.get_by_label("Adres e-mail", exact=True).fill(email)
    page.get_by_label("Hasło", exact=True).fill(haslo)
    page.get_by_role("button", name="Zaloguj się", exact=True).click()

    expect(page.locator(f"[data-krok='{BRAMKA}']")).to_be_in_viewport(timeout=LIMIT_MS)
    expect(page).to_have_url(re.compile(rf"run={run_id}&step_id={BRAMKA}"))
    expect(_licznik(page)).to_have_text("1", timeout=LIMIT_MS)


def test_ustawienia_powiadomien_zapisuja_sie_i_wracaja_po_ponownym_wejsciu(
    zalogowana_strona, adres_kokpitu
):
    strona = zalogowana_strona

    def otworz():
        strona.get_by_test_id("pasek-boczny").get_by_role("button", name="Ustawienia").click()
        expect(strona.get_by_role("heading", name="Powiadomienia")).to_be_visible(timeout=LIMIT_MS)

    otworz()
    expect(strona.get_by_label("Czeka na decyzję")).to_be_checked(timeout=LIMIT_MS)
    expect(strona.get_by_label("Do odbioru")).not_to_be_checked()
    expect(strona.get_by_label("Przerwany")).to_be_checked()
    expect(strona.get_by_label("Nieudany")).not_to_be_checked()
    strona.get_by_label("Nieudany").check()
    strona.get_by_role("checkbox", name="E-mail", exact=True).uncheck()
    strona.get_by_label("Cisza nocna").check()
    strona.get_by_label("Od", exact=True).fill("22:00")
    strona.get_by_label("Do", exact=True).fill("07:00")
    strona.get_by_label("Strefa czasowa").fill("Europe/Warsaw")
    with strona.expect_response(
        lambda r: r.url.endswith("/api/powiadomienia/ustawienia") and r.request.method == "PUT",
        timeout=LIMIT_MS,
    ) as zapis:
        strona.get_by_role("button", name="Zapisz powiadomienia").click()
    assert zapis.value.status == 200

    strona.reload()
    otworz()

    expect(strona.get_by_label("Nieudany")).to_be_checked(timeout=LIMIT_MS)
    expect(strona.get_by_role("checkbox", name="E-mail", exact=True)).not_to_be_checked()
    expect(strona.get_by_label("Od", exact=True)).to_have_value("22:00")
    expect(strona.get_by_label("Do", exact=True)).to_have_value("07:00")
    expect(strona.get_by_label("Strefa czasowa")).to_have_value("Europe/Warsaw")
    odp = strona.request.get(f"{adres_kokpitu}/api/powiadomienia/ustawienia", timeout=LIMIT_MS)
    assert odp.json() == {
        "zdarzenia": {"approval": True, "do_odbioru": False, "przerwany": True, "nieudany": True},
        "email": False,
        "cisza": {"od": "22:00", "do": "07:00", "strefa": "Europe/Warsaw"},
    }


def _link(adres: str, zespol: str, run_id: str) -> str:
    return f"{adres}/?zespol={zespol}&run={run_id}&step_id={BRAMKA}"


def _przycisk_przelacz(strona):
    return strona.get_by_role("button", name=re.compile("Przełącz"))


def _przelacz_i_zobacz_krok(strona, adres: str, baza: str, email: str, a: str, b: str, run_id: str):
    przycisk = _przycisk_przelacz(strona)
    expect(przycisk).to_be_visible(timeout=LIMIT_MS)
    expect(przycisk.locator("xpath=..")).to_contain_text(NAZWA_A)
    assert _zespoly_sesji(baza, email) == {b}          # propozycja, nie samoczynne przelaczenie

    przycisk.click()

    expect(strona.locator(f"[data-krok='{BRAMKA}']")).to_be_in_viewport(timeout=LIMIT_MS)
    expect(strona).to_have_url(_link(adres, a, run_id))
    assert _zespoly_sesji(baza, email) == {a}


def test_link_do_runu_innego_zespolu_proponuje_przelaczenie_i_po_nim_pokazuje_czekajacy_krok(
    zalogowana_strona, adres_kokpitu, token_runnera, dane_wlasciciela, czysta_baza
):
    strona = zalogowana_strona
    email = dane_wlasciciela[0]
    run_id = _run_na_bramce(adres_kokpitu, token_runnera, email)   # przed drugim runnerem
    a, b = _dwa_zespoly(czysta_baza, email)
    _w_bazie("UPDATE sesja SET tenant_id = :b", {"b": b}, zapis=True)
    strona.set_viewport_size({"width": 1280, "height": 400})
    strona.goto(_link(adres_kokpitu, a, run_id))

    _przelacz_i_zobacz_krok(strona, adres_kokpitu, czysta_baza, email, a, b, run_id)

    _przelacz_na(strona, NAZWA_B)                      # zwykle przelaczenie w belce (HAR-217)
    expect(strona).to_have_url(f"{adres_kokpitu}/")


def test_link_z_zespolem_przezywa_logowanie_na_konto_ktore_zaczyna_w_innym_zespole(
    page, adres_kokpitu, token_runnera, dane_wlasciciela, czysta_baza
):
    email, haslo = dane_wlasciciela
    run_id = _run_na_bramce(adres_kokpitu, token_runnera, email)
    a, b = _dwa_zespoly(czysta_baza, email)
    # logowanie wybiera najstarsze czlonkostwo
    _w_bazie("UPDATE membership SET created_at = '2000-01-01' WHERE tenant_id = :b", {"b": b},
             zapis=True)
    page.set_viewport_size({"width": 1280, "height": 400})
    page.goto(_link(adres_kokpitu, a, run_id))

    page.get_by_label("Adres e-mail", exact=True).fill(email)
    page.get_by_label("Hasło", exact=True).fill(haslo)
    page.get_by_role("button", name="Zaloguj się", exact=True).click()

    _przelacz_i_zobacz_krok(page, adres_kokpitu, czysta_baza, email, a, b, run_id)


def test_link_do_zespolu_do_ktorego_ktos_nie_nalezy_nie_proponuje_przelaczenia(
    zalogowana_strona, adres_kokpitu
):
    zalogowana_strona.goto(_link(adres_kokpitu, str(uuid.uuid4()), str(uuid.uuid4())))

    expect(zalogowana_strona.get_by_text("Nie znaleziono runu o tym identyfikatorze.")).to_be_visible(
        timeout=LIMIT_MS)
    # lista zespolow juz pobrana: dopiero teraz brak przycisku cos znaczy
    expect(_przelacznik(zalogowana_strona)).to_be_visible(timeout=LIMIT_MS)
    expect(_przycisk_przelacz(zalogowana_strona)).to_have_count(0)


def test_w_trakcie_zapisu_ustawien_zadnego_pola_nie_da_sie_zmienic(
    zalogowana_strona, adres_kokpitu
):
    strona = zalogowana_strona
    wstrzymane = []

    def wstrzymaj_zapis(route):
        if route.request.method == "PUT":
            wstrzymane.append(route)
        else:
            route.fallback()

    strona.route("**/api/powiadomienia/ustawienia", wstrzymaj_zapis)
    strona.get_by_test_id("pasek-boczny").get_by_role("button", name="Ustawienia").click()
    sekcja = strona.get_by_role("region", name="Powiadomienia")
    sekcja.get_by_label("Cisza nocna").check(timeout=LIMIT_MS)
    sekcja.get_by_label("Strefa czasowa").fill("Europe/Warsaw")
    pola = sekcja.locator("input")
    expect(pola).to_have_count(9)

    sekcja.get_by_role("button", name="Zapisz powiadomienia").click()

    for i in range(9):
        expect(pola.nth(i)).to_be_disabled(timeout=3000)
    assert len(wstrzymane) == 1
    wstrzymane[0].continue_()
    expect(sekcja.get_by_role("status")).to_have_text("Zapisano.", timeout=LIMIT_MS)
    for i in range(9):
        expect(pola.nth(i)).to_be_enabled()
    zapisane = strona.request.get(
        f"{adres_kokpitu}/api/powiadomienia/ustawienia", timeout=LIMIT_MS).json()
    for napis, wlaczone in (
        ("Czeka na decyzję", zapisane["zdarzenia"]["approval"]),
        ("Do odbioru", zapisane["zdarzenia"]["do_odbioru"]),
        ("Przerwany", zapisane["zdarzenia"]["przerwany"]),
        ("Nieudany", zapisane["zdarzenia"]["nieudany"]),
        ("E-mail", zapisane["email"]),
        ("Cisza nocna", zapisane["cisza"] is not None),
    ):
        expect(sekcja.get_by_role("checkbox", name=napis, exact=True)).to_be_checked(checked=wlaczone)
    for napis, klucz in (("Od", "od"), ("Do", "do"), ("Strefa czasowa", "strefa")):
        expect(sekcja.get_by_label(napis, exact=True)).to_have_value(zapisane["cisza"][klucz])
