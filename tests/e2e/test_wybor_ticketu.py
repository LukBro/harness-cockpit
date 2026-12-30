"""Wybor ticketu w oknie uruchomienia, w prawdziwej przegladarce (HAR-122).

Kokpit i runner to procesy z fixture'ow. Runner dostaje atrape `ticket_pobierz` i `ticket_lista`
(dostawca ticketow bylby siecia) oraz atrape `wykonaj_run`, ktora zapisuje polecenie, jakie
runner dostal od kokpitu: to dowod w danych, co faktycznie poszlo do runnera (zob.
.claude/rules/asercja-na-danych.md). Reszta - trasy HTTP, baza, SSE - jest produkcyjna.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from playwright.sync_api import expect
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from procesy import uruchom_proces_sync, zabij_grupe, zakoncz_proces_sync

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

KORZEN = Path(__file__).resolve().parents[2]
LIMIT_STARTU_S = 20
LIMIT_UI_MS = 5_000
LIMIT_PODGLADU_MS = 3_000     # kryterium: tytul i opis po wpisaniu identyfikatora w 3 s
LIMIT_POLECENIA_S = 10

TICKET = "HAR-9122"
TYTUL = "Tytul ticketu z atrapy dostawcy"
OPIS = "Opis ticketu z atrapy dostawcy, kilka zdan."
TYTUL_NOTION = "Strona z Notiona"
TICKET_NOTION = "notion-9122"
TEKST_ORIENTACYJNY = "mapowanie orientacyjne"
KOMUNIKAT_BRAKU_TOKENU = "Linear: brak tokenu. Ustaw go w ustawieniach runnera."
TRESC_WKLEJONA = "Wklejony ticket: dodaj eksport do CSV.\nKryterium: plik ma naglowek."
ADRES_WKLEJONEGO = "https://tickety.example.com/9122"
NAZWA_PROJEKTU = "Projekt wyboru ticketu"
NAZWA_DRUGIEGO_PROJEKTU = "Drugi projekt"
LIMIT_SONDY_MS = 12_000       # polling stanu runnera co 5 s (jak w tescie trybu tylko do odczytu)

# Atrapa dostawcy w procesie prawdziwego `python -m runner`. `runner` stoi na poczatku skryptu:
# `ps -o args=` na CI obcina argumenty, a test tokenu w argumentach szuka w nich "runner".
# Konfiguracja idzie zmiennymi srodowiska (COCKPIT_TEST_*), nigdy argv.
START_RUNNERA_Z_ATRAPA_TICKETOW = [
    sys.executable, "-c",
    "import runner.operacje as o, runner.silnik as s, runpy, json, os, pathlib\n"
    "T = json.loads(os.environ['COCKPIT_TEST_TICKETY'])\n"
    "BRAK_TOKENU = os.environ.get('COCKPIT_TEST_BRAK_TOKENU')\n"
    "async def pobierz(dane):\n"
    "    if BRAK_TOKENU: raise o.BladOperacji('brak_tokenu', BRAK_TOKENU)\n"
    "    if dane['id'] not in T: raise o.BladOperacji('nie_znaleziono', 'brak ticketu')\n"
    "    return {'ticket': T[dane['id']], 'ostrzezenia': []}\n"
    "async def lista(dane):\n"
    "    if BRAK_TOKENU: raise o.BladOperacji('brak_tokenu', BRAK_TOKENU)\n"
    "    return [{'id': k, 'tytul': v['title'], 'stan': 'Todo'} for k, v in T.items()]\n"
    "async def wykonaj_run(cmd, emit, **kw):\n"
    # zapis atomowy: test czyta plik, gdy tylko sie pojawi, wiec nie moze zobaczyc polowy tresci
    "    katalog = pathlib.Path(os.environ['COCKPIT_TEST_POLECENIA'])\n"
    "    tmp = katalog / (cmd['run_id'] + '.tmp')\n"
    "    tmp.write_text(json.dumps(cmd))\n"
    "    os.replace(tmp, katalog / (cmd['run_id'] + '.json'))\n"
    "o.OPERACJE['ticket_pobierz'] = pobierz\n"
    "o.OPERACJE['ticket_lista'] = lista\n"
    "s.wykonaj_run = wykonaj_run\n"
    "runpy.run_module('runner', run_name='__main__', alter_sys=True)\n",
]


def _ticket(id_: str, tytul: str, opis: str, source: str = "linear") -> dict:
    """Kształt `ticket.json` (TicketJsonOdp) tak, jak oddaje go runner."""
    return {
        "source": source, "id": id_, "url": None, "title": tytul, "description": opis,
        "acceptance_criteria": [], "status": "Todo", "priority": None, "labels": [],
        "comments": [], "fetched_at": "2026-12-30T10:00:00+00:00", "raw": {},
    }


# --------------------------------------------------------------------------- baza

def _zapytaj_baze(zapytanie: str, parametry: dict | None = None) -> list[tuple]:
    async def _pytaj():
        engine = create_async_engine(os.environ["COCKPIT_TEST_DATABASE_URL"])
        try:
            async with engine.begin() as conn:
                wynik = await conn.execute(text(zapytanie), parametry or {})
                return [tuple(w) for w in wynik.fetchall()] if wynik.returns_rows else []
        finally:
            await engine.dispose()

    # sync API playwrighta trzyma petle zdarzen w watku testu: osobny watek i petla
    with ThreadPoolExecutor(max_workers=1) as pula:
        return pula.submit(lambda: asyncio.run(_pytaj())).result(timeout=60)


def _zasiej_projekt(sciezka: Path, nazwa: str) -> str:
    """Projekt zespolu na runnerze zasiewu (jak zasiew `definicja` w tescie trybu offline)."""
    (tenant_id,) = _zapytaj_baze("SELECT id FROM tenant")[0]
    (runner_id,) = _zapytaj_baze("SELECT id FROM runner WHERE tenant_id = :t", {"t": tenant_id})[0]
    projekt = str(uuid.uuid4())
    _zapytaj_baze(
        "INSERT INTO project (id, tenant_id, runner_id, path, name, created_at)"
        " VALUES (:id, :t, :r, :path, :name, now())",
        {"id": projekt, "t": tenant_id, "r": runner_id, "path": str(sciezka), "name": nazwa},
    )
    return projekt


@pytest.fixture
def id_projektu(token_runnera, tmp_path) -> str:
    return _zasiej_projekt(tmp_path / "projekt", NAZWA_PROJEKTU)


def _run_w_bazie(run_id: str) -> tuple[str | None, str | None]:
    """(project_id, ticket_id) runu z bazy."""
    return _zapytaj_baze("SELECT project_id, ticket_id FROM run WHERE id = :id", {"id": run_id})[0]


def _liczba_runow() -> int:
    return _zapytaj_baze("SELECT count(*) FROM run")[0][0]


# ------------------------------------------------------------------------ runner

def _srodowisko(tmp_path: Path, **dodatkowe: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("COCKPIT_")}
    env["PYTHONPATH"] = os.pathsep.join(
        [str(KORZEN / "src"), *filter(None, [env.get("PYTHONPATH")])]
    )
    env["COCKPIT_CONFIG"] = str(tmp_path / "credentials.json")
    env.update(dodatkowe)
    return env


def _uruchom_runnera(adres_kokpitu, token_runnera, tmp_path, **dodatkowe: str):
    """Generator fixture'a: runner z atrapa dostawcy, otwarty strumien, sprzatanie grupy procesow."""
    polecenia = tmp_path / "polecenia"
    polecenia.mkdir()
    log = tmp_path / "runner-ticketow.log"
    env = _srodowisko(
        tmp_path, COCKPIT_RUNNER_TOKEN=token_runnera, COCKPIT_URL=adres_kokpitu,
        COCKPIT_TEST_POLECENIA=str(polecenia), **dodatkowe)
    with log.open("wb") as wyjscie:
        proc = uruchom_proces_sync(
            START_RUNNERA_Z_ATRAPA_TICKETOW, env=env, cwd=KORZEN,
            stdout=wyjscie, stderr=subprocess.STDOUT)
    try:
        koniec = time.monotonic() + LIMIT_STARTU_S
        while "strumien otwarty" not in log.read_text(errors="replace"):
            assert proc.poll() is None, f"runner zakonczyl prace: {log.read_text(errors='replace')[-2000:]}"
            assert time.monotonic() < koniec, "strumien runnera sie nie otworzyl"
            time.sleep(0.1)
        yield polecenia
    finally:
        pgid = proc.pid   # start_new_session=True: lider sesji ma pgid == pid
        zakoncz_proces_sync(proc, nazwa=f"runner ticketow {proc.pid}", limit_term=10, limit_wait=10)
        zabij_grupe(pgid)


TICKETY_ATRAPY = {
    TICKET: _ticket(TICKET, TYTUL, OPIS),
    TICKET_NOTION: _ticket(TICKET_NOTION, TYTUL_NOTION, OPIS, source="mcp:notion"),
}


@pytest.fixture
def polecenia_runnera(adres_kokpitu, token_runnera, id_projektu, tmp_path):
    """Runner z dzialajacym dostawca ticketow; wartosc: katalog z poleceniami `run_workflow`."""
    yield from _uruchom_runnera(
        adres_kokpitu, token_runnera, tmp_path, COCKPIT_TEST_TICKETY=json.dumps(TICKETY_ATRAPY))


@pytest.fixture
def polecenia_runnera_bez_tokenu(adres_kokpitu, token_runnera, id_projektu, tmp_path):
    """Runner, u ktorego dostawca odpowiada `brak_tokenu` na kazde zapytanie o tickety."""
    yield from _uruchom_runnera(
        adres_kokpitu, token_runnera, tmp_path, COCKPIT_TEST_TICKETY="{}",
        COCKPIT_TEST_BRAK_TOKENU=KOMUNIKAT_BRAKU_TOKENU)


@pytest.fixture
def polecenia_runnera_bez_projektow(adres_kokpitu, token_runnera, tmp_path):
    """Runner online, ale zespol nie ma zadnego projektu w bazie."""
    yield from _uruchom_runnera(
        adres_kokpitu, token_runnera, tmp_path, COCKPIT_TEST_TICKETY=json.dumps(TICKETY_ATRAPY))


@pytest.fixture
def id_drugiego_projektu(id_projektu, tmp_path) -> str:
    return _zasiej_projekt(tmp_path / "drugi-projekt", NAZWA_DRUGIEGO_PROJEKTU)


def _polecenie_runu(polecenia: Path, run_id: str) -> dict:
    """Polecenie `run_workflow`, ktore runner dostal od kokpitu (czeka na zapis przez atrape)."""
    plik = polecenia / f"{run_id}.json"
    koniec = time.monotonic() + LIMIT_POLECENIA_S
    while not plik.is_file():
        assert time.monotonic() < koniec, f"runner nie dostal polecenia dla runu {run_id}"
        time.sleep(0.1)
    return json.loads(plik.read_text())


# ------------------------------------------------------------------- pomocnicze UI

def _id_runu(page) -> str:
    from urllib.parse import parse_qs, urlparse
    return parse_qs(urlparse(page.url).query)["run"][0]


def _zakladka(page, nazwa: str):
    return page.get_by_role("tab", name=nazwa, exact=True)


def _pole_identyfikatora(page):
    return page.get_by_label("Identyfikator ticketu")


def _wpisz_identyfikator(page, ticket: str) -> None:
    _zakladka(page, "Wybierz z listy").click()
    _pole_identyfikatora(page).fill(ticket)


def _uruchom(page) -> None:
    page.get_by_role("button", name="Uruchom", exact=True).click()


# ------------------------------------------------------------------- scenariusze

def test_wpisany_identyfikator_ticketu_pokazuje_tytul_i_opis_w_trzy_sekundy(
    polecenia_runnera, zalogowana_strona
):
    page = zalogowana_strona

    _wpisz_identyfikator(page, TICKET)

    expect(page.get_by_text(TYTUL)).to_be_visible(timeout=LIMIT_PODGLADU_MS)
    expect(page.get_by_text(OPIS)).to_be_visible(timeout=LIMIT_PODGLADU_MS)


def test_podglad_ticketu_przed_uruchomieniem_nie_tworzy_runu(
    polecenia_runnera, zalogowana_strona
):
    page = zalogowana_strona
    przed = _liczba_runow()

    _wpisz_identyfikator(page, TICKET)
    expect(page.get_by_text(TYTUL)).to_be_visible(timeout=LIMIT_PODGLADU_MS)

    assert _liczba_runow() == przed, "samo pobranie podgladu nie moze utworzyc runu"
    assert list(polecenia_runnera.iterdir()) == [], "runner nie dostal zadnego polecenia runu"


def test_brak_tokenu_dostawcy_wylacza_pole_wyboru_i_pokazuje_komunikat_z_odnosnikiem_do_ustawien(
    polecenia_runnera_bez_tokenu, zalogowana_strona
):
    page = zalogowana_strona

    _zakladka(page, "Wybierz z listy").click()

    # komunikat pochodzi z odpowiedzi 409 (tresc od runnera), nie jest tekstem wpisanym we froncie
    alert = page.get_by_role("alert").filter(has_text=KOMUNIKAT_BRAKU_TOKENU)
    expect(alert).to_be_visible(timeout=LIMIT_UI_MS)
    expect(alert.get_by_role("link", name="Ustawienia")).to_be_visible()
    expect(_pole_identyfikatora(page)).to_be_disabled()


def test_przy_braku_tokenu_wklejony_ticket_uruchamia_run_z_trescia_u_runnera(
    polecenia_runnera_bez_tokenu, zalogowana_strona, id_projektu
):
    page = zalogowana_strona
    przed = _liczba_runow()
    _zakladka(page, "Wybierz z listy").click()
    expect(_pole_identyfikatora(page)).to_be_disabled(timeout=LIMIT_UI_MS)

    _zakladka(page, "Wklej ręcznie").click()
    page.get_by_label("Treść ticketu").fill(TRESC_WKLEJONA)
    _uruchom(page)

    page.wait_for_url(lambda url: "run=" in url, timeout=LIMIT_UI_MS)
    run_id = _id_runu(page)
    assert _liczba_runow() == przed + 1
    assert _run_w_bazie(run_id)[0] == id_projektu, "run musi nalezec do projektu z okna uruchomienia"
    # bez adresu pole `url` nie jedzie wcale: pusty napis dalby 422 i run by nie powstal
    assert _polecenie_runu(polecenia_runnera_bez_tokenu, run_id)["ticket"] == {
        "wklejony": TRESC_WKLEJONA}


def test_wklejony_ticket_z_adresem_przekazuje_adres_runnerowi(
    polecenia_runnera, zalogowana_strona
):
    page = zalogowana_strona

    _zakladka(page, "Wklej ręcznie").click()
    page.get_by_label("Treść ticketu").fill(TRESC_WKLEJONA)
    page.get_by_label("Adres ticketu").fill(ADRES_WKLEJONEGO)
    _uruchom(page)

    page.wait_for_url(lambda url: "run=" in url, timeout=LIMIT_UI_MS)
    assert _polecenie_runu(polecenia_runnera, _id_runu(page))["ticket"] == {
        "wklejony": TRESC_WKLEJONA, "url": ADRES_WKLEJONEGO}


def test_ticket_ze_zrodla_mcp_ma_oznaczenie_mapowanie_orientacyjne(
    polecenia_runnera, zalogowana_strona
):
    page = zalogowana_strona

    _wpisz_identyfikator(page, TICKET_NOTION)

    expect(page.get_by_text(TYTUL_NOTION)).to_be_visible(timeout=LIMIT_PODGLADU_MS)
    expect(page.get_by_text(TEKST_ORIENTACYJNY)).to_be_visible()


def test_ticket_ze_zrodla_linear_nie_ma_oznaczenia_mapowanie_orientacyjne(
    polecenia_runnera, zalogowana_strona
):
    page = zalogowana_strona

    _wpisz_identyfikator(page, TICKET)

    expect(page.get_by_text(TYTUL)).to_be_visible(timeout=LIMIT_PODGLADU_MS)
    expect(page.get_by_text(TEKST_ORIENTACYJNY)).to_have_count(0)


def test_uruchom_przekazuje_wybrany_ticket_i_projekt_do_runnera(
    polecenia_runnera, zalogowana_strona, id_projektu
):
    page = zalogowana_strona
    _wpisz_identyfikator(page, TICKET)
    expect(page.get_by_text(TYTUL)).to_be_visible(timeout=LIMIT_PODGLADU_MS)

    with page.expect_request(
        lambda z: z.method == "POST" and z.url.endswith("/api/runs"), timeout=LIMIT_UI_MS
    ) as zadanie:
        _uruchom(page)

    # zadanie z przegladarki do POST /api/runs
    cialo = zadanie.value.post_data_json
    assert cialo["project_id"] == id_projektu
    assert cialo["ticket"] == {"projekt": id_projektu, "id": TICKET}
    # ticket_id jedzie obok: ostrzezenie o rownoleglym runie (HAR-58) czyta tylko to pole
    assert cialo["ticket_id"] == TICKET
    # skutek w danych: run w bazie i polecenie, ktore dotarlo do runnera
    page.wait_for_url(lambda url: "run=" in url, timeout=LIMIT_UI_MS)
    run_id = _id_runu(page)
    assert _run_w_bazie(run_id) == (id_projektu, TICKET)
    polecenie = _polecenie_runu(polecenia_runnera, run_id)
    assert polecenie["ticket"] == {"projekt": id_projektu, "id": TICKET}


def test_runner_offline_wylacza_pole_wyboru_ticketu_i_prowadzi_do_ustawien_bez_alarmu(
    id_projektu, zatrzymaj_runnera, zalogowana_strona
):
    page = zalogowana_strona
    zatrzymaj_runnera()
    _zakladka(page, "Wybierz z listy").click()

    # informacja (role=status), nie awaria: offline to stan, nie blad odpowiedzi
    informacja = page.get_by_role("status").filter(has=page.get_by_role("link", name="Ustawienia"))
    expect(informacja).to_be_visible(timeout=LIMIT_SONDY_MS)
    expect(_pole_identyfikatora(page)).to_be_disabled()
    expect(page.get_by_role("alert")).to_have_count(0)

    informacja.get_by_role("link", name="Ustawienia").click()

    # widok ustawien: sekcja Poczta z Ustawienia.tsx; widok uruchomienia jest ukryty, nie odmontowany
    expect(page.get_by_role("region", name="Poczta")).to_be_visible(timeout=LIMIT_UI_MS)
    expect(_pole_identyfikatora(page)).to_be_hidden()


def test_wklejony_ticket_bez_zadnego_projektu_nie_pozwala_uruchomic_runu(
    polecenia_runnera_bez_projektow, zalogowana_strona
):
    page = zalogowana_strona
    przed = _liczba_runow()
    # dowod, ze runner jest online: inaczej "Uruchom" byloby wylaczone z innej przyczyny
    expect(page.get_by_label("Runnery").get_by_text("online", exact=True)).to_be_visible(
        timeout=LIMIT_SONDY_MS)

    _zakladka(page, "Wklej ręcznie").click()
    page.get_by_label("Treść ticketu").fill(TRESC_WKLEJONA)

    expect(page.get_by_role("button", name="Uruchom", exact=True)).to_be_disabled()
    assert _liczba_runow() == przed
    assert list(polecenia_runnera_bez_projektow.iterdir()) == []


def test_przy_dwoch_projektach_front_nie_wybiera_projektu_sam_a_run_idzie_do_wybranego(
    polecenia_runnera, id_projektu, id_drugiego_projektu, zalogowana_strona
):
    # oba projekty sa w bazie przed wejsciem na strone: front pobiera liste raz
    page = zalogowana_strona
    wybor = page.get_by_role("combobox", name="Projekt", exact=True)
    expect(wybor).to_be_visible(timeout=LIMIT_UI_MS)
    _zakladka(page, "Wklej ręcznie").click()
    page.get_by_label("Treść ticketu").fill(TRESC_WKLEJONA)

    # bez auto-wyboru: pusta wartosc selecta i wylaczone "Uruchom"
    expect(wybor).to_have_value("")
    expect(page.get_by_role("button", name="Uruchom", exact=True)).to_be_disabled()

    wybor.select_option(label=NAZWA_DRUGIEGO_PROJEKTU)
    expect(page.get_by_role("button", name="Uruchom", exact=True)).to_be_enabled()
    _uruchom(page)

    page.wait_for_url(lambda url: "run=" in url, timeout=LIMIT_UI_MS)
    run_id = _id_runu(page)
    assert _run_w_bazie(run_id)[0] == id_drugiego_projektu
    assert _run_w_bazie(run_id)[0] != id_projektu
    assert _polecenie_runu(polecenia_runnera, run_id)["ticket"] == {"wklejony": TRESC_WKLEJONA}
