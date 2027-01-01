"""Wybor ticketu w oknie uruchomienia, w prawdziwej przegladarce (HAR-122).

Kokpit i runner to procesy z fixture'ow. Runner dostaje atrape `ticket_pobierz` i `ticket_lista`
(dostawca ticketow bylby siecia). Projekty to prawdziwe repozytoria w zakresie runnera, z
workflow o nazwie innej niz szkielet (jeden krok `system: check`, bez LLM). Silnik jest albo
prawdziwy (`wykonaj_run` z runnera), albo atrapa zapisujaca polecenie, jakie runner dostal od
kokpitu: to dowod w danych, co poszlo do runnera (zob. .claude/rules/asercja-na-danych.md).
Reszta - trasy HTTP, baza, SSE, lista workflow - jest produkcyjna.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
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

from cockpit.services.runs import hash_token
from procesy import uruchom_i_zbierz, uruchom_proces_sync, zabij_grupe, zakoncz_proces_sync

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

KORZEN = Path(__file__).resolve().parents[2]
LIMIT_STARTU_S = 20
LIMIT_UI_MS = 5_000
LIMIT_PODGLADU_MS = 3_000     # kryterium: tytul i opis po wpisaniu identyfikatora w 3 s
LIMIT_POLECENIA_S = 10
LIMIT_RUNU_S = 30

TICKET = "HAR-9122"
TYTUL = "Tytul ticketu z atrapy dostawcy"
OPIS = "Opis ticketu z atrapy dostawcy, kilka zdan."
TYTUL_NOTION = "Strona z Notiona"
TICKET_NOTION = "notion-9122"
TEKST_ORIENTACYJNY = "mapowanie orientacyjne"
KOMUNIKAT_BRAKU_TOKENU = "Linear: brak tokenu. Ustaw go w ustawieniach runnera."
KOMUNIKAT_BLEDU_LISTY = "Nie udało się pobrać listy ticketów; wpisz identyfikator."
TRESC_WKLEJONA = "Wklejony ticket: dodaj eksport do CSV.\nKryterium: plik ma naglowek."
ADRES_WKLEJONEGO = "https://tickety.example.com/9122"
NAZWA_PROJEKTU = "Projekt wyboru ticketu"
NAZWA_DRUGIEGO_PROJEKTU = "Drugi projekt"
WORKFLOW = "przeplyw-projektu"
WORKFLOW_DRUGIEGO = "przeplyw-drugi"
LISTA_TICKETOW = re.compile(r"/api/tickety\?")    # sama lista, bez podgladu po identyfikatorze
PODGLAD_TICKETU = re.compile(r"/api/tickety/")    # sam podglad po identyfikatorze, bez listy
LISTA_WORKFLOW = re.compile(r"/api/workflows\?")
LIMIT_SONDY_MS = 12_000       # polling stanu runnera co 5 s (jak w tescie trybu tylko do odczytu)

# Atrapa dostawcy w procesie prawdziwego `python -m runner`. `runner` stoi na poczatku skryptu:
# `ps -o args=` na CI obcina argumenty, a test tokenu w argumentach szuka w nich "runner".
# Konfiguracja idzie zmiennymi srodowiska (COCKPIT_TEST_*), nigdy argv.
START_RUNNERA_Z_ATRAPA_TICKETOW = [
    sys.executable, "-c",
    "import runner.operacje as o, runner.silnik as s, runpy, json, os, pathlib\n"
    "import runner.tickety.operacje as ot\n"
    "T = json.loads(os.environ['COCKPIT_TEST_TICKETY'])\n"
    "BRAK_TOKENU = os.environ.get('COCKPIT_TEST_BRAK_TOKENU')\n"
    "BRAK_W = os.environ.get('COCKPIT_TEST_BRAK_TOKENU_PROJEKT')\n"
    "def token(dane):\n"
    "    if BRAK_TOKENU and BRAK_W in (None, dane['projekt']):\n"
    "        raise o.BladOperacji('brak_tokenu', BRAK_TOKENU)\n"
    "async def pobierz(dane):\n"
    "    token(dane)\n"
    "    if dane['id'] not in T: raise o.BladOperacji('nie_znaleziono', 'brak ticketu')\n"
    "    return {'ticket': T[dane['id']], 'ostrzezenia': []}\n"
    "async def lista(dane):\n"
    "    token(dane)\n"
    "    return [{'id': k, 'tytul': v['title'], 'stan': v['status']} for k, v in T.items()]\n"
    "async def wykonaj_run(cmd, emit, **kw):\n"
    # zapis atomowy: test czyta plik, gdy tylko sie pojawi, wiec nie moze zobaczyc polowy tresci
    "    katalog = pathlib.Path(os.environ['COCKPIT_TEST_POLECENIA'])\n"
    "    tmp = katalog / (cmd['run_id'] + '.tmp')\n"
    "    tmp.write_text(json.dumps(cmd))\n"
    "    os.replace(tmp, katalog / (cmd['run_id'] + '.json'))\n"
    "o.OPERACJE['ticket_pobierz'] = pobierz\n"
    "o.OPERACJE['ticket_lista'] = lista\n"
    # zamrozenie ticketu w prawdziwym silniku wola dostawce wprost z modulu, nie przez OPERACJE
    "ot.ticket_pobierz = pobierz\n"
    "if os.environ.get('COCKPIT_TEST_POLECENIA'): s.wykonaj_run = wykonaj_run\n"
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
    """Projekt zespolu na runnerze zasiewu (wolac przed `_zasiej_drugiego_runnera`)."""
    (tenant_id,) = _zapytaj_baze("SELECT id FROM tenant")[0]
    ((runner_id,),) = _zapytaj_baze("SELECT id FROM runner WHERE tenant_id = :t", {"t": tenant_id})
    projekt = str(uuid.uuid4())
    _zapytaj_baze(
        "INSERT INTO project (id, tenant_id, runner_id, path, name, created_at)"
        " VALUES (:id, :t, :r, :path, :name, now())",
        {"id": projekt, "t": tenant_id, "r": runner_id, "path": str(sciezka), "name": nazwa},
    )
    return projekt


def _zasiej_drugiego_runnera() -> str:
    """Drugi runner zespolu (bez projektow); zwraca jego token."""
    (tenant_id,) = _zapytaj_baze("SELECT id FROM tenant")[0]
    token = f"token-drugiego-{uuid.uuid4().hex}"
    _zapytaj_baze(
        "INSERT INTO runner (id, tenant_id, name, version, token_hash)"
        " VALUES (:id, :t, 'drugi', '', :h)",
        {"id": str(uuid.uuid4()), "t": tenant_id, "h": hash_token(token)},
    )
    return token


def _git(repo: Path, *argumenty: str) -> None:
    wynik = uruchom_i_zbierz(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.com",
         *argumenty], capture_output=True, text=True, timeout=30)
    assert wynik.returncode == 0, wynik.stderr


def _repozytorium(katalog: Path, workflow: str) -> Path:
    """Repozytorium projektu z jednym workflow w commicie (run startuje z HEAD)."""
    (katalog / ".cockpit" / "workflows").mkdir(parents=True)
    (katalog / ".cockpit" / "project.yaml").write_text("capabilities:\n  smoke: git --version\n")
    (katalog / ".cockpit" / "workflows" / f"{workflow}.yaml").write_text(
        f"name: {workflow}\nsteps:\n  sprawdz: {{system: check, capability: smoke}}\n")
    _git(katalog, "init", "-q")
    _git(katalog, "add", ".")
    _git(katalog, "commit", "-q", "-m", "start")
    return katalog


@pytest.fixture
def repozytoria(tmp_path) -> tuple[Path, Path]:
    """Dwa repozytoria w zakresie runnera; w bazie projektem staje sie dopiero po zasiewie."""
    return (_repozytorium(tmp_path / "projekt", WORKFLOW),
            _repozytorium(tmp_path / "drugi-projekt", WORKFLOW_DRUGIEGO))


@pytest.fixture
def id_projektu(token_runnera, repozytoria) -> str:
    return _zasiej_projekt(repozytoria[0], NAZWA_PROJEKTU)


def _run_w_bazie(run_id: str) -> tuple[str | None, str | None]:
    """(project_id, ticket_id) runu z bazy."""
    return _zapytaj_baze("SELECT project_id, ticket_id FROM run WHERE id = :id", {"id": run_id})[0]


def _liczba_runow() -> int:
    return _zapytaj_baze("SELECT count(*) FROM run")[0][0]


def _zakonczony_run(run_id: str) -> tuple:
    """(status, workflow, project_id, ticket_id, reason) po zakonczeniu runu przez silnik."""
    koniec = time.monotonic() + LIMIT_RUNU_S
    while True:
        (wiersz,) = _zapytaj_baze(
            "SELECT status, workflow, project_id, ticket_id, reason FROM run WHERE id = :id",
            {"id": run_id})
        if wiersz[0] not in ("pending", "running"):
            return wiersz
        assert time.monotonic() < koniec, f"run {run_id} sie nie zakonczyl: {wiersz}"
        time.sleep(0.2)


# ------------------------------------------------------------------------ runner

def _srodowisko(tmp_path: Path, **dodatkowe: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("COCKPIT_")}
    env["PYTHONPATH"] = os.pathsep.join(
        [str(KORZEN / "src"), *filter(None, [env.get("PYTHONPATH")])]
    )
    env["COCKPIT_CONFIG"] = str(tmp_path / "credentials.json")
    env.update(dodatkowe)
    return env


@contextlib.contextmanager
def _runner(adres_kokpitu, token, katalog: Path, projekty, *, atrapa_silnika=True, **dodatkowe: str):
    """Runner z atrapa dostawcy i otwartym strumieniem; po wyjsciu z bloku proces nie zyje.

    Ponowne wejscie z tym samym `katalog` to powrot tego samego runnera. Wartosc: katalog z
    poleceniami `run_workflow` (atrapa silnika) albo katalog runow (prawdziwy silnik)."""
    polecenia, runy, dom = katalog / "polecenia", katalog / "runy", katalog / "dom"
    for k in (polecenia, runy, dom):
        k.mkdir(parents=True, exist_ok=True)
    konfiguracja = katalog / "runner.json"
    konfiguracja.write_text(json.dumps({"projekty": [str(p) for p in projekty]}))
    log = katalog / "runner.log"
    if atrapa_silnika:
        dodatkowe["COCKPIT_TEST_POLECENIA"] = str(polecenia)
    dodatkowe.setdefault("COCKPIT_TEST_TICKETY", json.dumps(TICKETY_ATRAPY))
    env = _srodowisko(
        katalog, COCKPIT_RUNNER_TOKEN=token, COCKPIT_URL=adres_kokpitu, HOME=str(dom),
        COCKPIT_RUNNER_CONFIG=str(konfiguracja), COCKPIT_RUNS_DIR=str(runy), **dodatkowe)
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
        yield polecenia if atrapa_silnika else runy
    finally:
        pgid = proc.pid   # start_new_session=True: lider sesji ma pgid == pid
        zakoncz_proces_sync(proc, nazwa=f"runner ticketow {proc.pid}", limit_term=10, limit_wait=10)
        zabij_grupe(pgid)


TICKETY_ATRAPY = {
    TICKET: _ticket(TICKET, TYTUL, OPIS),
    TICKET_NOTION: _ticket(TICKET_NOTION, TYTUL_NOTION, OPIS, source="mcp:notion"),
}


@pytest.fixture
def polecenia_runnera(adres_kokpitu, token_runnera, id_projektu, repozytoria, tmp_path):
    """Runner z dzialajacym dostawca ticketow; wartosc: katalog z poleceniami `run_workflow`."""
    with _runner(adres_kokpitu, token_runnera, tmp_path / "runner", repozytoria) as polecenia:
        yield polecenia


@pytest.fixture
def polecenia_runnera_bez_tokenu(adres_kokpitu, token_runnera, id_projektu, repozytoria, tmp_path):
    """Runner, u ktorego dostawca odpowiada `brak_tokenu` na kazde zapytanie o tickety."""
    with _runner(adres_kokpitu, token_runnera, tmp_path / "runner", repozytoria,
                 COCKPIT_TEST_BRAK_TOKENU=KOMUNIKAT_BRAKU_TOKENU) as polecenia:
        yield polecenia


@pytest.fixture
def polecenia_runnera_bez_projektow(adres_kokpitu, token_runnera, repozytoria, tmp_path):
    """Runner online, ale zespol nie ma zadnego projektu w bazie."""
    with _runner(adres_kokpitu, token_runnera, tmp_path / "runner", repozytoria) as polecenia:
        yield polecenia


@pytest.fixture
def katalog_runow(adres_kokpitu, token_runnera, id_projektu, repozytoria, tmp_path):
    """Runner z PRAWDZIWYM silnikiem; wartosc: katalog runow tego runnera."""
    with _runner(adres_kokpitu, token_runnera, tmp_path / "runner", repozytoria,
                 atrapa_silnika=False) as runy:
        yield runy


@pytest.fixture
def id_drugiego_projektu(id_projektu, repozytoria) -> str:
    return _zasiej_projekt(repozytoria[1], NAZWA_DRUGIEGO_PROJEKTU)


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


def _przycisk_uruchom(page):
    # po wczytaniu liczb przycisk panelu nazywa sie "Uruchom N agentow" (HAR-323)
    return page.get_by_role(
        "button", name=re.compile(
            r"^Uruchom( (co najmniej )?\d+ (agenta|agentów)| agentów \(liczba zależy od listy\))?$"))


def _uruchom(page) -> None:
    _przycisk_uruchom(page).click()


def _wybor_projektu(page):
    return page.get_by_role("combobox", name="Projekt", exact=True)


def _rozwin_definicje(page) -> None:
    """Sekcja "Definicje" stoi w zwinietym <details> (HAR-323): rozwija, jesli jeszcze zwinieta."""
    szczegoly = page.locator("details").filter(
        has=page.locator("summary", has_text=re.compile(r"^\s*Definicje\s*$")))
    expect(szczegoly).to_have_count(1, timeout=LIMIT_UI_MS)
    if szczegoly.get_attribute("open") is None:
        szczegoly.locator(":scope > summary").click()


def _wklej(page) -> None:
    _zakladka(page, "Wklej ręcznie").click()
    page.get_by_label("Treść ticketu").fill(TRESC_WKLEJONA)


def _ponow(page):
    return page.get_by_role("button", name="Spróbuj ponownie", exact=True)


def _uruchomiony_run(page) -> str:
    page.wait_for_url(lambda url: "run=" in url, timeout=LIMIT_UI_MS)
    return _id_runu(page)


def _komunikat_offline(page):
    return page.get_by_role("status").filter(has=page.get_by_role("link", name="Ustawienia"))


def _wstrzymaj(page, wzorzec):
    """Wstrzymuje zadania pasujace do `wzorzec`; zwraca (lista wstrzymanych, funkcja puszczajaca)."""
    wstrzymane, puszczone = [], []

    def obsluga(route):
        if puszczone:
            route.continue_()
        else:
            wstrzymane.append(route)

    def pusc():
        puszczone.append(True)
        for route in wstrzymane:
            route.continue_()

    page.route(wzorzec, obsluga)
    return wstrzymane, pusc


def _poczekaj_na_zadanie(page, wstrzymane: list) -> None:
    for _ in range(50):
        if wstrzymane:
            return
        page.wait_for_timeout(100)
    raise AssertionError("przegladarka nie wyslala wstrzymywanego zadania")


def _czekaj_az_kokpit_zgubi_runnera(page, adres: str, projekt: str) -> None:
    """Sonda bez skutkow ubocznych (odczyt listy workflow), w sesji uzytkownika."""
    koniec = time.monotonic() + LIMIT_POLECENIA_S
    while page.request.get(f"{adres}/api/workflows?project={projekt}").status != 409:
        assert time.monotonic() < koniec, "kokpit nie wykryl rozlaczenia runnera"
        time.sleep(0.2)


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

    _wklej(page)
    _uruchom(page)

    run_id = _uruchomiony_run(page)
    assert _liczba_runow() == przed + 1
    assert _run_w_bazie(run_id)[0] == id_projektu, "run musi nalezec do projektu z okna uruchomienia"
    # bez adresu pole `url` nie jedzie wcale: pusty napis dalby 422 i run by nie powstal
    assert _polecenie_runu(polecenia_runnera_bez_tokenu, run_id)["ticket"] == {
        "wklejony": TRESC_WKLEJONA}


def test_wklejony_ticket_z_adresem_przekazuje_adres_runnerowi(
    polecenia_runnera, zalogowana_strona
):
    page = zalogowana_strona

    _wklej(page)
    page.get_by_label("Adres ticketu").fill(ADRES_WKLEJONEGO)
    _uruchom(page)

    run_id = _uruchomiony_run(page)
    assert _polecenie_runu(polecenia_runnera, run_id)["ticket"] == {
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
    assert cialo["workflow"] == WORKFLOW
    assert cialo["ticket"] == {"projekt": id_projektu, "id": TICKET}
    # ticket_id jedzie obok: ostrzezenie o rownoleglym runie (HAR-58) czyta tylko to pole
    assert cialo["ticket_id"] == TICKET
    # skutek w danych: run w bazie i polecenie, ktore dotarlo do runnera
    run_id = _uruchomiony_run(page)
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
    informacja = _komunikat_offline(page)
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

    _wklej(page)

    expect(_przycisk_uruchom(page)).to_be_disabled()
    assert _liczba_runow() == przed
    assert list(polecenia_runnera_bez_projektow.iterdir()) == []


def test_przy_dwoch_projektach_front_nie_wybiera_projektu_sam_a_run_idzie_do_wybranego(
    polecenia_runnera, id_projektu, id_drugiego_projektu, zalogowana_strona
):
    # oba projekty sa w bazie przed wejsciem na strone: front pobiera liste raz
    page = zalogowana_strona
    wybor = _wybor_projektu(page)
    expect(wybor).to_be_visible(timeout=LIMIT_UI_MS)
    _wklej(page)

    # bez auto-wyboru: pusta wartosc selecta i wylaczone "Uruchom"
    expect(wybor).to_have_value("")
    expect(_przycisk_uruchom(page)).to_be_disabled()

    wybor.select_option(label=NAZWA_DRUGIEGO_PROJEKTU)
    expect(_przycisk_uruchom(page)).to_be_enabled()
    _uruchom(page)

    run_id = _uruchomiony_run(page)
    assert _run_w_bazie(run_id)[0] == id_drugiego_projektu
    assert _run_w_bazie(run_id)[0] != id_projektu
    assert _polecenie_runu(polecenia_runnera, run_id)["ticket"] == {"wklejony": TRESC_WKLEJONA}


# ---------------------------------------------------- prawdziwy silnik i workflow projektu

def test_run_z_wklejonym_ticketem_wykonuje_workflow_projektu_i_zamraza_ticket(
    katalog_runow, zalogowana_strona, id_projektu
):
    page = zalogowana_strona
    _wklej(page)
    _uruchom(page)

    run_id = _uruchomiony_run(page)
    assert _zakonczony_run(run_id) == ("to_accept", WORKFLOW, id_projektu, None, None)
    zamrozony = katalog_runow / run_id / "ticket.json"
    assert "dodaj eksport do CSV" in zamrozony.read_text(encoding="utf-8")


def test_run_z_ticketem_z_listy_wykonuje_workflow_projektu_i_zamraza_ticket(
    katalog_runow, zalogowana_strona, id_projektu
):
    page = zalogowana_strona
    _wpisz_identyfikator(page, TICKET)
    expect(page.get_by_text(TYTUL)).to_be_visible(timeout=LIMIT_PODGLADU_MS)
    _uruchom(page)

    run_id = _uruchomiony_run(page)
    assert _zakonczony_run(run_id) == ("to_accept", WORKFLOW, id_projektu, TICKET, None)
    assert TYTUL in (katalog_runow / run_id / "ticket.json").read_text(encoding="utf-8")


def test_run_bez_ticketu_nie_nalezy_do_projektu_i_konczy_sie_powodzeniem_bez_listy_workflow(
    katalog_runow, zalogowana_strona
):
    page = zalogowana_strona
    page.route(LISTA_WORKFLOW, lambda r: r.fulfill(status=500, json={"detail": "awaria"}))
    page.reload()
    expect(_wybor_projektu(page)).not_to_have_value("", timeout=LIMIT_UI_MS)

    _uruchom(page)

    status, _workflow, projekt, ticket, powod = _zakonczony_run(_uruchomiony_run(page))
    assert (status, projekt, ticket, powod) == ("to_accept", None, None, None)


# -------------------------------------------------------------------------- runner offline

def test_przy_runnerze_offline_mozna_przygotowac_ticket_a_run_powstaje_po_kliknieciu_po_jego_powrocie(
    adres_kokpitu, token_runnera, repozytoria, id_drugiego_projektu, zalogowana_strona, tmp_path
):
    page = zalogowana_strona
    przed = _liczba_runow()
    _zakladka(page, "Wklej ręcznie").click()
    informacja = _komunikat_offline(page)
    expect(informacja).to_contain_text("wkleić", timeout=LIMIT_SONDY_MS)
    expect(informacja).to_contain_text("po powrocie runnera")

    _wybor_projektu(page).select_option(label=NAZWA_DRUGIEGO_PROJEKTU, timeout=LIMIT_UI_MS)
    page.get_by_label("Treść ticketu").fill(TRESC_WKLEJONA)
    page.get_by_label("Adres ticketu").fill(ADRES_WKLEJONEGO)
    expect(_przycisk_uruchom(page)).to_be_disabled()
    assert _liczba_runow() == przed

    with _runner(adres_kokpitu, token_runnera, tmp_path / "runner", repozytoria) as polecenia:
        expect(_przycisk_uruchom(page)).to_be_enabled(timeout=LIMIT_SONDY_MS)
        assert _liczba_runow() == przed, "run nie moze ruszyc sam po powrocie runnera"
        expect(_wybor_projektu(page)).to_have_value(id_drugiego_projektu)
        expect(page.get_by_label("Treść ticketu")).to_have_value(TRESC_WKLEJONA)
        expect(page.get_by_label("Adres ticketu")).to_have_value(ADRES_WKLEJONEGO)

        _uruchom(page)

        run_id = _uruchomiony_run(page)
        assert _liczba_runow() == przed + 1
        assert _run_w_bazie(run_id)[0] == id_drugiego_projektu
        polecenie = _polecenie_runu(polecenia, run_id)
        assert polecenie["workflow"] == WORKFLOW_DRUGIEGO
        assert polecenie["ticket"] == {"wklejony": TRESC_WKLEJONA, "url": ADRES_WKLEJONEGO}


def test_gdy_offline_jest_tylko_runner_projektu_formularz_czeka_na_ponowienie_po_jego_powrocie(
    adres_kokpitu, token_runnera, repozytoria, id_projektu, zalogowana_strona, tmp_path
):
    page = zalogowana_strona
    drugi = _zasiej_drugiego_runnera()
    przed = _liczba_runow()
    with _runner(adres_kokpitu, drugi, tmp_path / "drugi-runner", []):
        page.reload()
        _wklej(page)

        expect(page.get_by_role("alert").filter(has_text=re.compile("offline", re.I))
               ).to_be_visible(timeout=LIMIT_SONDY_MS)
        expect(_przycisk_uruchom(page)).to_be_disabled()
        assert _liczba_runow() == przed

        with _runner(adres_kokpitu, token_runnera, tmp_path / "runner", repozytoria) as polecenia:
            _ponow(page).click()
            expect(_przycisk_uruchom(page)).to_be_enabled(timeout=LIMIT_UI_MS)
            expect(page.get_by_label("Treść ticketu")).to_have_value(TRESC_WKLEJONA)
            expect(_wybor_projektu(page)).to_have_value(id_projektu)
            _uruchom(page)

            run_id = _uruchomiony_run(page)
            assert _liczba_runow() == przed + 1
            assert _run_w_bazie(run_id)[0] == id_projektu
            assert _polecenie_runu(polecenia, run_id)["ticket"] == {"wklejony": TRESC_WKLEJONA}


def test_odmowa_uruchomienia_po_utracie_runnera_projektu_zachowuje_formularz(
    adres_kokpitu, token_runnera, repozytoria, id_projektu, zalogowana_strona, tmp_path
):
    page = zalogowana_strona
    drugi = _zasiej_drugiego_runnera()
    przed = _liczba_runow()
    with _runner(adres_kokpitu, drugi, tmp_path / "drugi-runner", []):
        with _runner(adres_kokpitu, token_runnera, tmp_path / "runner", repozytoria):
            page.reload()
            _wklej(page)
            page.get_by_label("Adres ticketu").fill(ADRES_WKLEJONEGO)
            expect(_przycisk_uruchom(page)).to_be_enabled(timeout=LIMIT_SONDY_MS)
            # kafelki pytaja o ten sam URL po panelu: niedokonczone zapytanie po ubiciu runnera blokuje ponowienie
            expect(page.get_by_text("Ładowanie kafelków…")).to_have_count(0, timeout=LIMIT_UI_MS)
        _czekaj_az_kokpit_zgubi_runnera(page, adres_kokpitu, id_projektu)

        with page.expect_response(
            lambda o: o.request.method == "POST" and o.url.endswith("/api/runs"),
            timeout=LIMIT_UI_MS,
        ) as odpowiedz:
            _uruchom(page)

        assert odpowiedz.value.status == 409
        assert _liczba_runow() == przed
        # stan zespolu sie nie zmienil (drugi runner online): bez ponowienia formularz by utknal
        expect(page.get_by_role("alert").filter(has_text=re.compile("offline", re.I))
               ).to_be_visible(timeout=LIMIT_UI_MS)
        expect(_ponow(page)).to_be_visible()
        expect(page.get_by_label("Treść ticketu")).to_have_value(TRESC_WKLEJONA)
        expect(page.get_by_label("Adres ticketu")).to_have_value(ADRES_WKLEJONEGO)
        expect(_wybor_projektu(page)).to_have_value(id_projektu)


def test_projekty_pobierane_w_chwili_utraty_runnera_i_tak_trafiaja_do_wyboru(
    id_projektu, zalogowana_strona
):
    page = zalogowana_strona
    wstrzymane, pusc = _wstrzymaj(page, "**/api/projects")
    page.reload()
    _zakladka(page, "Wklej ręcznie").click()
    expect(_komunikat_offline(page)).to_be_visible(timeout=LIMIT_SONDY_MS)
    _poczekaj_na_zadanie(page, wstrzymane)
    expect(page.get_by_text("Ładowanie projektów…")).to_be_visible()
    expect(page.get_by_text("wybierz projekt powyżej")).to_have_count(0)

    pusc()

    expect(_wybor_projektu(page)).to_have_value(id_projektu, timeout=LIMIT_UI_MS)
    expect(_wybor_projektu(page)).to_be_enabled()


def test_przy_runnerze_offline_blad_pobrania_projektow_ma_wlasny_komunikat(
    id_projektu, zalogowana_strona
):
    page = zalogowana_strona
    page.route("**/api/projects", lambda r: r.fulfill(status=500, json={"detail": "awaria"}))
    page.reload()
    _zakladka(page, "Wklej ręcznie").click()
    expect(_komunikat_offline(page)).to_be_visible(timeout=LIMIT_SONDY_MS)

    expect(page.get_by_text("Nie udało się pobrać projektów.")).to_be_visible()
    expect(page.get_by_text("wybierz projekt powyżej")).to_have_count(0)


def test_przy_runnerze_offline_i_bez_projektow_lista_workflow_pokazuje_stan_runner_offline(
    token_runnera, zalogowana_strona
):
    page = zalogowana_strona
    _zakladka(page, "Wklej ręcznie").click()
    expect(_komunikat_offline(page)).to_be_visible(timeout=LIMIT_SONDY_MS)

    expect(page.get_by_role("region", name="Lista workflow", exact=True).locator(
        '[data-testid="stan-pusty"][data-stan="runner-offline"]')).to_be_visible(timeout=LIMIT_UI_MS)
    expect(page.get_by_text("wybierz projekt powyżej")).to_have_count(0)


# --------------------------------------------------------- odmowa i awaria listy ticketow

def test_po_przejsciu_na_projekt_bez_tokenu_stary_identyfikator_nie_trafia_do_runu(
    adres_kokpitu, token_runnera, repozytoria, id_drugiego_projektu, zalogowana_strona, tmp_path
):
    page = zalogowana_strona
    with _runner(adres_kokpitu, token_runnera, tmp_path / "runner", repozytoria,
                 COCKPIT_TEST_BRAK_TOKENU=KOMUNIKAT_BRAKU_TOKENU,
                 COCKPIT_TEST_BRAK_TOKENU_PROJEKT=str(repozytoria[1])):
        page.reload()
        _wybor_projektu(page).select_option(label=NAZWA_PROJEKTU, timeout=LIMIT_UI_MS)
        _wpisz_identyfikator(page, TICKET)
        expect(page.get_by_text(TYTUL)).to_be_visible(timeout=LIMIT_PODGLADU_MS)

        _wybor_projektu(page).select_option(label=NAZWA_DRUGIEGO_PROJEKTU)

        expect(page.get_by_role("alert").filter(has_text=KOMUNIKAT_BRAKU_TOKENU)
               ).to_be_visible(timeout=LIMIT_UI_MS)
        expect(_pole_identyfikatora(page)).to_have_value("")
        with page.expect_request(
            lambda z: z.method == "POST" and z.url.endswith("/api/runs"), timeout=LIMIT_UI_MS
        ) as zadanie:
            _uruchom(page)
        cialo = zadanie.value.post_data_json
        assert "ticket" not in cialo and "ticket_id" not in cialo
        assert _run_w_bazie(_uruchomiony_run(page))[1] is None


def test_identyfikator_wpisany_przed_odmowa_dostawcy_nie_tworzy_runu_i_da_sie_go_wyczyscic(
    polecenia_runnera_bez_tokenu, zalogowana_strona
):
    page = zalogowana_strona
    przed = _liczba_runow()
    wstrzymane, pusc = _wstrzymaj(page, LISTA_TICKETOW)
    page.reload()
    _wpisz_identyfikator(page, TICKET)
    _poczekaj_na_zadanie(page, wstrzymane)

    pusc()

    expect(_pole_identyfikatora(page)).to_be_disabled(timeout=LIMIT_UI_MS)
    expect(_przycisk_uruchom(page)).to_be_disabled()
    assert _liczba_runow() == przed
    page.get_by_role("button", name="Wyczyść", exact=True).click()
    expect(_pole_identyfikatora(page)).to_have_value("")
    expect(_przycisk_uruchom(page)).to_be_enabled()


def test_dopoki_dostawca_nie_odpowiedzial_wpisanego_identyfikatora_nie_mozna_uruchomic(
    polecenia_runnera_bez_tokenu, zalogowana_strona
):
    page = zalogowana_strona
    przed = _liczba_runow()
    wstrzymane, pusc = _wstrzymaj(page, LISTA_TICKETOW)
    page.reload()
    _wklej(page)
    # dowod, ze projekt i workflow sa gotowe: "Uruchom" nie moze byc wylaczone z ich powodu
    expect(_przycisk_uruchom(page)).to_be_enabled(timeout=LIMIT_UI_MS)
    _poczekaj_na_zadanie(page, wstrzymane)

    _wpisz_identyfikator(page, TICKET)

    expect(_przycisk_uruchom(page)).to_be_disabled(timeout=LIMIT_UI_MS)
    assert _liczba_runow() == przed

    pusc()

    expect(_pole_identyfikatora(page)).to_be_disabled(timeout=LIMIT_UI_MS)
    expect(_przycisk_uruchom(page)).to_be_disabled()
    assert _liczba_runow() == przed
    assert list(polecenia_runnera_bez_tokenu.iterdir()) == []


def test_po_ponowieniu_udanego_pobrania_listy_wybor_ticketu_znow_dziala(
    polecenia_runnera, zalogowana_strona
):
    page = zalogowana_strona
    odmawiaj = [True]

    # nie "raz": strona sprzed przeladowania tez pobiera liste i zuzylaby jedyna odmowe (HAR-273)
    def odmow_do_ponowienia(route):
        if odmawiaj:
            route.fulfill(status=409, json={"detail": KOMUNIKAT_BRAKU_TOKENU})
        else:
            route.continue_()

    page.route(LISTA_TICKETOW, odmow_do_ponowienia)
    page.reload()
    _zakladka(page, "Wybierz z listy").click()
    expect(_pole_identyfikatora(page)).to_be_disabled(timeout=LIMIT_UI_MS)
    expect(_ponow(page)).to_be_visible(timeout=LIMIT_UI_MS)

    odmawiaj.clear()
    _ponow(page).click()

    expect(_pole_identyfikatora(page)).to_be_enabled(timeout=LIMIT_UI_MS)
    expect(page.locator(f"datalist option[value='{TICKET}']")).to_have_count(1)
    expect(page.get_by_role("alert")).to_have_count(0)


def test_token_utracony_po_pobraniu_listy_blokuje_wybor_ticketu_z_odnosnikiem_i_ponowieniem(
    polecenia_runnera, zalogowana_strona
):
    page = zalogowana_strona
    token_utracony, pobrania_listy = [], []

    def lista(route):
        pobrania_listy.append(True)
        if token_utracony:
            route.fulfill(status=409, json={"detail": KOMUNIKAT_BRAKU_TOKENU})
        else:
            route.continue_()

    def podglad(route):
        token_utracony.append(True)
        route.fulfill(status=409, json={"detail": KOMUNIKAT_BRAKU_TOKENU})

    page.route(LISTA_TICKETOW, lista)
    page.route(PODGLAD_TICKETU, podglad)
    _zakladka(page, "Wybierz z listy").click()
    expect(page.locator(f"datalist option[value='{TICKET}']")).to_have_count(1, timeout=LIMIT_UI_MS)
    przed = len(pobrania_listy)

    _pole_identyfikatora(page).fill(TICKET)

    expect(_pole_identyfikatora(page)).to_be_disabled(timeout=LIMIT_UI_MS)
    alert = page.get_by_role("alert").filter(has_text=KOMUNIKAT_BRAKU_TOKENU)
    expect(alert.get_by_role("link", name="Ustawienia")).to_be_visible()
    expect(_ponow(page)).to_be_visible()
    # nie time.sleep: blokowalby obsluge tras i petla pobran zostalaby niezauwazona
    page.wait_for_timeout(1_500)
    assert len(pobrania_listy) == przed + 1, "odmowa podgladu pobiera liste dokladnie raz"


def test_odmowa_podgladu_przy_dzialajacej_liscie_nie_blokuje_wyboru_ticketu(
    polecenia_runnera, zalogowana_strona
):
    page = zalogowana_strona
    podglady = []

    def podglad(route):
        podglady.append(True)
        route.fulfill(status=409, json={"detail": KOMUNIKAT_BRAKU_TOKENU})

    page.route(PODGLAD_TICKETU, podglad)
    _zakladka(page, "Wybierz z listy").click()
    expect(page.locator(f"datalist option[value='{TICKET}']")).to_have_count(1, timeout=LIMIT_UI_MS)

    with page.expect_response(LISTA_TICKETOW, timeout=LIMIT_UI_MS) as ponowna_lista:
        _pole_identyfikatora(page).fill(TICKET)

    assert ponowna_lista.value.status == 200
    # czas na przetworzenie odpowiedzi i ewentualna petle: "pole wlaczone" jest prawda juz przed nia
    page.wait_for_timeout(1_500)
    expect(_pole_identyfikatora(page)).to_be_enabled()
    expect(_pole_identyfikatora(page)).to_have_value(TICKET)
    expect(page.get_by_role("alert")).to_have_count(0)
    expect(page.get_by_text(KOMUNIKAT_BRAKU_TOKENU)).to_be_visible()
    assert len(podglady) == 1, "ponowne pobranie listy nie ponawia podgladu"


def _otworz_liste_ticketow(page):
    """Zakladka z lista; wraca, gdy dostawca oddal tickety."""
    _zakladka(page, "Wybierz z listy").click()
    expect(page.locator(f"datalist option[value='{TICKET}']")).to_have_count(1, timeout=LIMIT_UI_MS)


def _odmow_podgladu(route):
    route.fulfill(status=409, json={"detail": KOMUNIKAT_BRAKU_TOKENU})


def _pobrania(page, wzorzec) -> list:
    """Rosnaca lista zadan strony pasujacych do `wzorzec` (od tej chwili)."""
    zadania = []
    page.on("request", lambda z: zadania.append(z) if wzorzec.search(z.url) else None)
    return zadania


def test_odmowa_podgladu_nie_kasuje_komunikatu_o_nieudanym_uruchomieniu(
    polecenia_runnera, zalogowana_strona
):
    page = zalogowana_strona
    wstrzymane = []
    # lambda, nie sama metoda `append`: Playwright nie przyjmuje metody wbudowanej jako obslugi
    page.route(PODGLAD_TICKETU, lambda r: wstrzymane.append(r))
    page.route(
        "**/api/runs",
        lambda r: r.fulfill(status=500, json={"detail": "awaria"})
        if r.request.method == "POST" else r.continue_(),
    )
    _otworz_liste_ticketow(page)
    _pole_identyfikatora(page).fill(TICKET)
    _poczekaj_na_zadanie(page, wstrzymane)
    _uruchom(page)
    komunikat = page.get_by_text("Nie udało się uruchomić (błąd 500).")
    expect(komunikat).to_be_visible(timeout=LIMIT_UI_MS)

    with page.expect_response(LISTA_TICKETOW, timeout=LIMIT_UI_MS) as ponowna_lista:
        _odmow_podgladu(wstrzymane[0])

    assert ponowna_lista.value.status == 200
    page.wait_for_timeout(1_000)      # czas na przetworzenie odpowiedzi listy
    expect(komunikat).to_be_visible()


def test_odmowa_podgladu_nie_pobiera_ponownie_workflow_i_zostawia_uruchom_aktywne(
    polecenia_runnera, zalogowana_strona
):
    page = zalogowana_strona
    page.route(PODGLAD_TICKETU, _odmow_podgladu)
    pobrania_workflow = _pobrania(page, LISTA_WORKFLOW)
    page.reload()
    _otworz_liste_ticketow(page)
    expect(_przycisk_uruchom(page)).to_be_enabled(timeout=LIMIT_UI_MS)
    przed = len(pobrania_workflow)
    assert przed > 0, "licznik musi widziec pobranie listy workflow"

    with page.expect_response(LISTA_TICKETOW, timeout=LIMIT_UI_MS):
        _pole_identyfikatora(page).fill(TICKET)

    page.wait_for_timeout(1_000)
    assert len(pobrania_workflow) == przed
    expect(_przycisk_uruchom(page)).to_be_enabled()


def test_nieudane_odswiezenie_listy_po_odmowie_podgladu_zostawia_podpowiedzi_ticketow(
    polecenia_runnera, zalogowana_strona
):
    page = zalogowana_strona
    odmowiony = []

    def lista(route):
        if odmowiony:
            _awaria_listy(route)
        else:
            route.continue_()

    def podglad(route):
        odmowiony.append(True)
        _odmow_podgladu(route)

    page.route(LISTA_TICKETOW, lista)
    page.route(PODGLAD_TICKETU, podglad)
    _otworz_liste_ticketow(page)

    with page.expect_response(LISTA_TICKETOW, timeout=LIMIT_UI_MS) as ponowna_lista:
        _pole_identyfikatora(page).fill(TICKET)

    assert ponowna_lista.value.status == 500
    # komunikat bledu listy dowodzi, ze odpowiedz 500 zostala przetworzona
    expect(page.get_by_text(KOMUNIKAT_BLEDU_LISTY)).to_be_visible(timeout=LIMIT_UI_MS)
    expect(page.locator(f"datalist option[value='{TICKET}']")).to_have_count(1)
    expect(_pole_identyfikatora(page)).to_be_enabled()


@pytest.mark.parametrize(
    ("status", "komunikat"),
    [(404, "Nie znaleziono ticketu."), (500, "Nie udało się pobrać ticketu (błąd 500).")],
    ids=["brak_ticketu", "awaria_dostawcy"],
)
def test_nieudany_podglad_inny_niz_odmowa_dostawcy_nie_odswieza_listy_ticketow(
    polecenia_runnera, zalogowana_strona, status, komunikat
):
    page = zalogowana_strona
    page.route(PODGLAD_TICKETU, lambda r: r.fulfill(status=status, json={"detail": "awaria"}))
    pobrania_listy = _pobrania(page, LISTA_TICKETOW)
    page.reload()
    _otworz_liste_ticketow(page)
    przed = len(pobrania_listy)
    assert przed > 0, "licznik musi widziec pobranie listy ticketow"

    _pole_identyfikatora(page).fill(TICKET)

    expect(page.get_by_text(komunikat)).to_be_visible(timeout=LIMIT_UI_MS)
    page.wait_for_timeout(1_000)
    assert len(pobrania_listy) == przed


def _awaria_listy(route):
    route.fulfill(status=500, json={"detail": "awaria"})


def _zerwane_polaczenie(route):
    route.abort()


@pytest.mark.parametrize("awaria", [_awaria_listy, _zerwane_polaczenie],
                         ids=["blad_500", "zerwane_polaczenie"])
def test_nieudane_pobranie_listy_ticketow_ma_komunikat_a_identyfikator_mozna_wpisac(
    polecenia_runnera, zalogowana_strona, awaria
):
    page = zalogowana_strona
    page.route(LISTA_TICKETOW, awaria)
    page.reload()
    _zakladka(page, "Wybierz z listy").click()

    expect(page.get_by_text(KOMUNIKAT_BLEDU_LISTY)).to_be_visible(timeout=LIMIT_UI_MS)
    expect(_pole_identyfikatora(page)).to_be_enabled()
    _pole_identyfikatora(page).fill(TICKET)
    expect(page.get_by_text(TYTUL)).to_be_visible(timeout=LIMIT_PODGLADU_MS)


def test_filtr_stanu_zostawia_na_liscie_tylko_tickety_w_wybranym_stanie(
    adres_kokpitu, token_runnera, repozytoria, id_projektu, zalogowana_strona, tmp_path
):
    page = zalogowana_strona
    w_toku = {**_ticket("HAR-9200", "Ticket w toku", OPIS), "status": "In Progress"}
    tickety = {TICKET: TICKETY_ATRAPY[TICKET], "HAR-9200": w_toku}
    with _runner(adres_kokpitu, token_runnera, tmp_path / "runner", repozytoria,
                 COCKPIT_TEST_TICKETY=json.dumps(tickety)):
        page.reload()
        _zakladka(page, "Wybierz z listy").click()
        pozycje = page.locator("datalist option")
        expect(pozycje).to_have_count(2, timeout=LIMIT_UI_MS)

        page.get_by_role("combobox", name="Stan", exact=True).select_option(label="In Progress")

        expect(pozycje).to_have_count(1)
        expect(pozycje).to_have_attribute("value", "HAR-9200")


def test_zmiana_projektu_usuwa_ostrzezenie_o_trwajacym_runie(
    polecenia_runnera, id_drugiego_projektu, repozytoria, zalogowana_strona
):
    page = zalogowana_strona
    (repozytoria[0] / ".cockpit" / "workflows" / "inny.yaml").write_text(
        "name: inny\nsteps:\n  sprawdz: {system: check, capability: smoke}\n")
    _wybor_projektu(page).select_option(label=NAZWA_PROJEKTU, timeout=LIMIT_UI_MS)
    _wpisz_identyfikator(page, TICKET)
    wybor_workflow = page.get_by_role("combobox", name="Workflow", exact=True)
    wybor_workflow.select_option(value=WORKFLOW, timeout=LIMIT_UI_MS)
    _uruchom(page)
    _uruchomiony_run(page)
    ostrzezenie = page.get_by_text("Na tym tickecie trwa już run")
    _uruchom(page)
    expect(ostrzezenie).to_be_visible(timeout=LIMIT_UI_MS)
    mimo_to = page.get_by_role("button", name="Uruchom mimo to", exact=True)
    expect(mimo_to).to_be_enabled()

    # bez wybranego workflow potwierdzenie jest tak samo niedostepne jak "Uruchom"
    wybor_workflow.select_option(value="")
    expect(_przycisk_uruchom(page)).to_be_disabled()
    expect(mimo_to).to_be_disabled()

    _wybor_projektu(page).select_option(label=NAZWA_DRUGIEGO_PROJEKTU)

    expect(ostrzezenie).to_have_count(0)


# -------------------------------------------------------------------------- wybor workflow

def _alert_workflow(page):
    return page.get_by_role("alert").filter(has_text=re.compile("workflow", re.I))


def test_przy_kilku_workflow_run_dostaje_wybrany_a_bledny_nie_daje_sie_wybrac(
    polecenia_runnera, repozytoria, zalogowana_strona
):
    page = zalogowana_strona
    workflowy = repozytoria[0] / ".cockpit" / "workflows"
    (workflowy / "inny.yaml").write_text(
        "name: inny\nsteps:\n  sprawdz: {system: check, capability: smoke}\n")
    (workflowy / "zepsuty.yaml").write_text(
        "name: zepsuty\nsteps:\n  a: {skill: nie-ma-takiego}\n")
    page.reload()
    _wklej(page)
    wybor = page.get_by_role("combobox", name="Workflow", exact=True)
    expect(wybor.locator("option[value='inny']")).to_have_count(1, timeout=LIMIT_UI_MS)
    expect(wybor.locator("option[value='zepsuty']:not([disabled])")).to_have_count(0)

    wybor.select_option(value="inny")
    _uruchom(page)

    run_id = _uruchomiony_run(page)
    assert _polecenie_runu(polecenia_runnera, run_id)["workflow"] == "inny"
    assert _zapytaj_baze("SELECT workflow FROM run WHERE id = :id", {"id": run_id}) == [("inny",)]


def test_projekt_bez_workflow_nie_pozwala_uruchomic_runu_z_ticketem(
    polecenia_runnera, repozytoria, zalogowana_strona
):
    page = zalogowana_strona
    (repozytoria[0] / ".cockpit" / "workflows" / f"{WORKFLOW}.yaml").rename(
        repozytoria[0] / "odlozony.yaml")
    przed = _liczba_runow()
    page.reload()
    _wklej(page)

    expect(_alert_workflow(page)).to_be_visible(timeout=LIMIT_UI_MS)
    expect(_przycisk_uruchom(page)).to_be_disabled()
    assert _liczba_runow() == przed


def test_nieudane_pobranie_workflow_wylacza_uruchom_do_udanego_ponowienia(
    polecenia_runnera, zalogowana_strona
):
    page = zalogowana_strona
    page.route(LISTA_WORKFLOW, lambda r: r.fulfill(status=500, json={"detail": "awaria"}))
    page.reload()
    _wklej(page)
    expect(_alert_workflow(page)).to_be_visible(timeout=LIMIT_UI_MS)
    expect(_przycisk_uruchom(page)).to_be_disabled()

    page.unroute(LISTA_WORKFLOW)
    _ponow(page).click()

    expect(_przycisk_uruchom(page)).to_be_enabled(timeout=LIMIT_UI_MS)


def test_spozniona_lista_workflow_poprzedniego_projektu_nie_wplywa_na_run(
    polecenia_runnera, id_drugiego_projektu, id_projektu, zalogowana_strona
):
    page = zalogowana_strona
    wstrzymane, pusc = _wstrzymaj(page, f"**/api/workflows?project={id_projektu}")
    _wklej(page)
    _wybor_projektu(page).select_option(label=NAZWA_PROJEKTU, timeout=LIMIT_UI_MS)
    _poczekaj_na_zadanie(page, wstrzymane)
    expect(_przycisk_uruchom(page)).to_be_disabled()
    _wybor_projektu(page).select_option(label=NAZWA_DRUGIEGO_PROJEKTU)
    expect(_przycisk_uruchom(page)).to_be_enabled(timeout=LIMIT_UI_MS)

    pusc()
    page.wait_for_timeout(1_000)      # czas na spozniona odpowiedz
    _uruchom(page)

    run_id = _uruchomiony_run(page)
    assert _polecenie_runu(polecenia_runnera, run_id)["workflow"] == WORKFLOW_DRUGIEGO
