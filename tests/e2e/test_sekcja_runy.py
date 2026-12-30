"""Sekcja Runy w przegladarce (HAR-213): lista po pilnosci, subagenci, rownolegle kroki, panel.

Zdarzenia wysyla test (jak runner: Bearer + POST /api/events). Zaleznosci krokow czyta
produkcyjny runner z `workflow.yaml` w katalogu runu testu.
"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import expect
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from procesy import grupa_istnieje, uruchom_proces_sync, zabij_grupe, zakoncz_proces_sync
from runner.hooks import do_wysylki
from test_strumien_subagenta import (
    ALFA,
    BETA,
    NAGRANIE,
    hooki_subagentow,
    nagranie_bez_powiazania,
    przepusc_nagranie,
)

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

KORZEN = Path(__file__).resolve().parents[2]
LIMIT_MS = 5000
OKNO_NA_STRUMIEN_MS = 1000

# Kontrakt z frontem
PRZYCISK_RUNY = "Runy"
LISTA = "section[aria-label='Lista runów']"
WIERSZ_LISTY = f"{LISTA} [data-run]"
FILTR_STATUSU = "Status"
PRZEBIEG = "section[aria-label='Przebieg kroków']"
RZAD = f"{PRZEBIEG} [data-rzad]"
KROK = f"{PRZEBIEG} [data-krok]"
SUBAGENT = f"{PRZEBIEG} [data-subagent]"
PANEL = "section[aria-label='Panel runu']"
KOSZT = f"{PANEL} [data-pomiar='koszt']"
TOKENY = f"{PANEL} [data-pomiar='tokeny']"
BRAK_ZALEZNOSCI = "Brak danych o zależnościach kroków"
ARTEFAKTY_OFFLINE = "Artefakty niedostępne: runner offline"
TABELA_WIERSZE = "table[aria-label='Kroki runu'] tbody tr"
LIMIT_LISTY = 100    # LIMIT_LISTY_RUNOW w services/runs.py
NAPIS_LIMITU = re.compile(rf"\b{LIMIT_LISTY}\b")    # daty i nazwy w wierszach go nie zawieraja
BRAK_W_STANIE = "Brak runów w tym stanie."


def _strumien(page, agent_id):
    return page.get_by_role("region", name=f"Strumień subagenta {agent_id}", exact=True)


def _baza(*zapytania: tuple[str, dict]) -> None:
    async def _wykonaj():
        engine = create_async_engine(os.environ["COCKPIT_TEST_DATABASE_URL"])
        try:
            async with engine.begin() as conn:
                for sql, parametry in zapytania:
                    await conn.execute(text(sql), parametry)
        finally:
            await engine.dispose()

    with ThreadPoolExecutor(max_workers=1) as pula:
        pula.submit(lambda: asyncio.run(_wykonaj())).result(timeout=60)


def _run(status="running", *, workflow="szkielet", ticket=None, projekt=None, minut_temu=0) -> str:
    """Run zespolu z zasiewu, przypisany do jego runnera. `status` to literal enuma w SQL."""
    assert status in ("running", "waiting", "to_accept", "failed")
    run_id = str(uuid.uuid4())
    project_id = str(uuid.uuid4()) if projekt else None
    zapytania = []
    if projekt:
        zapytania.append((
            "INSERT INTO project (id, tenant_id, runner_id, path, name, created_at) "
            "SELECT :id, tenant_id, id, :sciezka, :nazwa, now() FROM runner LIMIT 1",
            {"id": project_id, "sciezka": f"/repo/{project_id}", "nazwa": projekt}))
    zapytania.append((
        "INSERT INTO run (id, tenant_id, runner_id, runner_kind, workflow, status, ticket_id, "
        "project_id, created_at) "
        f"SELECT :id, tenant_id, id, 'local', :workflow, '{status}', :ticket, :projekt, :czas "
        "FROM runner LIMIT 1",
        {"id": run_id, "workflow": workflow, "ticket": ticket, "projekt": project_id,
         "czas": datetime.now(timezone.utc) - timedelta(minutes=minut_temu)}))
    _baza(*zapytania)
    return run_id


def _zdarzenie(adres, token, run_id, step_id, kind, *, tekst="", **pola):
    odp = httpx.post(
        f"{adres}/api/events", headers={"Authorization": f"Bearer {token}"},
        json={"run_id": run_id, "event_id": str(uuid.uuid4()), "step_id": step_id,
              "kind": kind, "text": tekst, **pola}, timeout=5)
    assert odp.status_code == 200, odp.text


def _status_w_danych(page, adres, run_id) -> str:
    odp = page.context.request.get(f"{adres}/api/runs/{run_id}", timeout=LIMIT_MS)
    assert odp.status == 200, odp.text()
    return odp.json()["status"]


def _otworz_run(page, adres, run_id):
    page.goto(f"{adres}/?run={run_id}")
    expect(page.locator(PANEL)).to_be_visible(timeout=LIMIT_MS)


def _otworz_liste(page):
    page.get_by_role("button", name=PRZYCISK_RUNY, exact=True).click()
    expect(page.locator(LISTA)).to_be_visible(timeout=LIMIT_MS)


def _kolejnosc_listy(page) -> list[str]:
    return page.locator(WIERSZ_LISTY).evaluate_all("els => els.map(e => e.dataset.run)")


def _ramka(lokator) -> dict:
    ramka = lokator.bounding_box()
    assert ramka is not None, "element nie jest widoczny"
    return ramka


@pytest.fixture
def katalog_runow(tmp_path) -> Path:
    katalog = tmp_path / "runy"
    katalog.mkdir()
    return katalog


@pytest.fixture
def runner_z_katalogiem(adres_kokpitu, token_runnera, tmp_path, katalog_runow):
    """Produkcyjny runner z katalogiem runow testu: `runner_online` z conftest go nie ustawia."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("COCKPIT_")}
    env["PYTHONPATH"] = os.pathsep.join(
        [str(KORZEN / "src"), *filter(None, [env.get("PYTHONPATH")])])
    env.update(COCKPIT_CONFIG=str(tmp_path / "credentials.json"),
               COCKPIT_RUNNER_TOKEN=token_runnera, COCKPIT_URL=adres_kokpitu,
               COCKPIT_RUNS_DIR=str(katalog_runow))
    log = tmp_path / "runner-sekcji.log"
    with log.open("wb") as wyjscie:
        proc = uruchom_proces_sync(
            [sys.executable, "-m", "runner"], env=env, cwd=KORZEN,
            stdout=wyjscie, stderr=subprocess.STDOUT)
    try:
        koniec = time.monotonic() + 20
        while "strumien otwarty" not in log.read_text(errors="replace"):
            assert proc.poll() is None, f"runner zakonczyl prace: {log.read_text(errors='replace')[-2000:]}"
            assert time.monotonic() < koniec, "strumien runnera sie nie otworzyl"
            time.sleep(0.1)
        yield proc
    finally:
        zakoncz_proces_sync(proc, nazwa=f"runner sekcji {proc.pid}", limit_term=10, limit_wait=10)
        zabij_grupe(proc.pid)    # start_new_session=True: pgid == pid
        koniec = time.monotonic() + 5
        while grupa_istnieje(proc.pid) and time.monotonic() < koniec:
            time.sleep(0.05)
        assert not grupa_istnieje(proc.pid), f"po tescie zostaly procesy grupy {proc.pid}"


def _definicja(katalog_runow, run_id, kroki: dict[str, list[str]]) -> None:
    tresc = "name: w\nsteps:\n" + "".join(
        f"  {krok}:\n    skill: s\n    needs: [{', '.join(needs)}]\n"
        for krok, needs in kroki.items())
    (katalog_runow / run_id).mkdir()
    (katalog_runow / run_id / "workflow.yaml").write_text(tresc, encoding="utf-8")


KONIEC_KROKU = {"finished": "step_finished", "failed": "step_failed", "running": "step_started",
                "waiting": "step_waiting"}


def _kroki(adres, token, run_id, stany: dict[str, str]) -> None:
    for krok, stan in stany.items():
        _zdarzenie(adres, token, run_id, krok, "step_started")
        if stan != "running":
            _zdarzenie(adres, token, run_id, krok, KONIEC_KROKU[stan])


# --- AC1: lista runow ----------------------------------------------------------------------------

def test_lista_runow_pokazuje_czekajacy_na_decyzje_przed_w_toku_i_zakonczonym_niezaleznie_od_daty(
    runner_online, zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    # czekajacy ma srodkowa date: ani od najnowszego, ani od najstarszego nie daje tej kolejnosci
    zakonczony = _run("to_accept", minut_temu=1)
    czekajacy = _run("waiting", minut_temu=2)
    w_toku = _run("running", minut_temu=3)

    _otworz_liste(page)

    expect(page.locator(WIERSZ_LISTY)).to_have_count(3, timeout=LIMIT_MS)
    assert _kolejnosc_listy(page) == [czekajacy, w_toku, zakonczony]


def test_nieudany_run_stoi_na_liscie_za_czekajacym_a_przed_tym_w_toku(
    runner_online, zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    w_toku = _run("running", minut_temu=1)
    nieudany = _run("failed", minut_temu=3)
    czekajacy = _run("waiting", minut_temu=2)

    _otworz_liste(page)

    expect(page.locator(WIERSZ_LISTY)).to_have_count(3, timeout=LIMIT_MS)
    assert _kolejnosc_listy(page) == [czekajacy, nieudany, w_toku]


def test_wiersz_runu_pokazuje_projekt_workflow_ticket_status_i_czas(
    runner_online, zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    run_id = _run("to_accept", workflow="budowa", ticket="HAR-900", projekt="piekarnia")

    _otworz_liste(page)

    wiersz = page.locator(f"{LISTA} [data-run='{run_id}']")
    for napis in ("piekarnia", "budowa", "HAR-900", "do odbioru"):
        expect(wiersz).to_contain_text(napis, timeout=LIMIT_MS)
    expect(wiersz.locator("time[datetime]")).to_have_count(1)
    expect(page.locator(LISTA)).not_to_contain_text("gotowe")


def test_tylko_run_czekajacy_na_decyzje_jest_wyrozniony(
    runner_online, zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    _run("running")
    czekajacy = _run("waiting")

    _otworz_liste(page)

    wyroznione = page.locator(f"{WIERSZ_LISTY}[data-wyrozniony='true']")
    expect(wyroznione).to_have_count(1, timeout=LIMIT_MS)
    expect(wyroznione).to_have_attribute("data-run", czekajacy)


def test_filtr_statusu_zostawia_na_liscie_tylko_runy_w_tym_stanie(
    runner_online, zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    w_toku = _run("running")
    _run("waiting")
    _otworz_liste(page)
    expect(page.locator(WIERSZ_LISTY)).to_have_count(2, timeout=LIMIT_MS)

    page.locator(LISTA).get_by_label(FILTR_STATUSU).select_option(label="w toku")

    expect(page.locator(WIERSZ_LISTY)).to_have_count(1)
    assert _kolejnosc_listy(page) == [w_toku]
    page.locator(LISTA).get_by_label(FILTR_STATUSU).select_option(label="wszystkie")
    expect(page.locator(WIERSZ_LISTY)).to_have_count(2)


def test_klikniecie_runu_na_liscie_otwiera_ten_run(
    runner_online, zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    _run("running")
    czekajacy = _run("waiting")
    _otworz_liste(page)

    page.locator(f"{LISTA} [data-run='{czekajacy}']").click()

    expect(page.get_by_text("Stan runu: czeka", exact=True)).to_be_visible(timeout=LIMIT_MS)
    expect(page.locator(PANEL)).to_be_visible()


def _runy_hurtem(ile: int) -> None:
    _baza((
        "INSERT INTO run (id, tenant_id, runner_id, runner_kind, workflow, status, created_at) "
        "SELECT gen_random_uuid()::text, r.tenant_id, r.id, 'local', 'szkielet', 'to_accept', "
        "now() - n * interval '1 second' "
        "FROM (SELECT id, tenant_id FROM runner LIMIT 1) r, generate_series(1, :ile) n",
        {"ile": ile}))


def test_pelna_lista_runow_mowi_ze_obejmuje_tylko_aktywne_i_najnowsze_do_stu(
    runner_online, zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    _runy_hurtem(LIMIT_LISTY)

    _otworz_liste(page)

    expect(page.locator(WIERSZ_LISTY)).to_have_count(LIMIT_LISTY, timeout=LIMIT_MS)
    lista = page.locator(LISTA)
    expect(lista.get_by_text(NAPIS_LIMITU).first).to_be_visible(timeout=LIMIT_MS)
    expect(lista).to_contain_text(re.compile("aktywn", re.IGNORECASE))
    expect(lista).to_contain_text(re.compile("najnowsz", re.IGNORECASE))


def test_filtr_bez_trafien_na_pelnej_liscie_nie_twierdzi_ze_takich_runow_nie_ma(
    runner_online, zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    _runy_hurtem(LIMIT_LISTY)
    _otworz_liste(page)
    expect(page.locator(WIERSZ_LISTY)).to_have_count(LIMIT_LISTY, timeout=LIMIT_MS)

    page.locator(LISTA).get_by_label(FILTR_STATUSU).select_option(label="w toku")

    expect(page.locator(WIERSZ_LISTY)).to_have_count(0)
    expect(page.locator(LISTA).get_by_text(BRAK_W_STANIE, exact=True)).to_have_count(0, timeout=LIMIT_MS)
    expect(page.locator(LISTA).get_by_text(NAPIS_LIMITU).first).to_be_visible()


def test_lista_ponizej_limitu_nie_wspomina_o_limicie(
    runner_online, zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    _runy_hurtem(LIMIT_LISTY - 1)

    _otworz_liste(page)

    expect(page.locator(WIERSZ_LISTY)).to_have_count(LIMIT_LISTY - 1, timeout=LIMIT_MS)
    expect(page.locator(LISTA).get_by_text(NAPIS_LIMITU)).to_have_count(0)


# --- AC2: subagenci ------------------------------------------------------------------------------

AGENCI = [f"agent-{n}" for n in range(1, 6)]


def _run_z_piecioma_subagentami(adres, token) -> str:
    run_id = _run()
    for agent in AGENCI:
        _zdarzenie(adres, token, run_id, "przeglad", "step_started",
                   agent_id=agent, agent_type="Explore")
        _zdarzenie(adres, token, run_id, "przeglad", "output", tekst=f"proza od {agent}",
                   agent_id=agent, agent_type="Explore")
    return run_id


def test_krok_z_piecioma_subagentami_ma_piec_wierszy_a_klikniecie_otwiera_osobny_strumien(
    runner_online, zalogowana_strona, adres_kokpitu, token_runnera
):
    page = zalogowana_strona
    run_id = _run_z_piecioma_subagentami(adres_kokpitu, token_runnera)
    _otworz_run(page, adres_kokpitu, run_id)
    krok = page.locator(f"{KROK}[data-krok='przeglad']")
    expect(krok.locator("[data-subagent]")).to_have_count(5, timeout=LIMIT_MS)
    for agent in AGENCI:
        wiersz = krok.locator(f"button[data-subagent='{agent}']")
        expect(wiersz).to_contain_text("Explore")
        expect(wiersz).to_contain_text(agent)
    expect(krok).not_to_contain_text("proza od")
    expect(_strumien(page, "agent-3")).to_have_count(0)

    krok.locator("[data-subagent='agent-3']").click()

    strumien = _strumien(page, "agent-3")
    expect(strumien).to_contain_text("proza od agent-3", timeout=LIMIT_MS)
    for inny in ("agent-1", "agent-2", "agent-4", "agent-5"):
        expect(strumien).not_to_contain_text(f"proza od {inny}")
    expect(krok.locator("[data-subagent]")).to_have_count(5)
    expect(krok).not_to_contain_text("proza od")
    expect(page.locator(TABELA_WIERSZE)).to_have_count(5)


def test_otwarty_strumien_subagenta_dostaje_nowa_proze_bez_przeladowania(
    runner_online, zalogowana_strona, adres_kokpitu, token_runnera
):
    page = zalogowana_strona
    run_id = _run_z_piecioma_subagentami(adres_kokpitu, token_runnera)
    _otworz_run(page, adres_kokpitu, run_id)
    page.locator(f"{SUBAGENT}[data-subagent='agent-2']").click()
    expect(_strumien(page, "agent-2")).to_contain_text("proza od agent-2", timeout=LIMIT_MS)
    page.wait_for_timeout(OKNO_NA_STRUMIEN_MS)

    _zdarzenie(adres_kokpitu, token_runnera, run_id, "przeglad", "output",
               tekst="swieza proza", agent_id="agent-2")
    _zdarzenie(adres_kokpitu, token_runnera, run_id, "przeglad", "output",
               tekst="cudza proza", agent_id="agent-4")

    expect(_strumien(page, "agent-2")).to_contain_text("swieza proza", timeout=LIMIT_MS)
    expect(_strumien(page, "agent-2")).not_to_contain_text("cudza proza")


def test_wywolanie_narzedzia_w_strumieniu_to_linia_do_rozwiniecia(
    runner_online, zalogowana_strona, adres_kokpitu, token_runnera
):
    page = zalogowana_strona
    run_id = _run_z_piecioma_subagentami(adres_kokpitu, token_runnera)
    _zdarzenie(adres_kokpitu, token_runnera, run_id, "przeglad", "hook:PreToolUse",
               tekst="czyta app/models", agent_id="agent-1")
    _otworz_run(page, adres_kokpitu, run_id)

    page.locator(f"{SUBAGENT}[data-subagent='agent-1']").click()

    linia = _strumien(page, "agent-1").locator("details")
    expect(linia).to_have_count(1, timeout=LIMIT_MS)
    expect(linia.get_by_text("czyta app/models")).to_be_hidden()
    linia.locator("summary").click()
    expect(linia.get_by_text("czyta app/models")).to_be_visible()


def test_krok_bez_subagentow_nie_ma_wierszy_subagentow(
    runner_online, zalogowana_strona, adres_kokpitu, token_runnera
):
    page = zalogowana_strona
    run_id = _run()
    _zdarzenie(adres_kokpitu, token_runnera, run_id, "bez-agenta", "step_started")
    # fanout 1: agent_id rowny step_id to nie jest osobny subagent
    _zdarzenie(adres_kokpitu, token_runnera, run_id, "jeden", "step_started", agent_id="jeden")

    _otworz_run(page, adres_kokpitu, run_id)

    expect(page.locator(KROK)).to_have_count(2, timeout=LIMIT_MS)
    expect(page.locator(SUBAGENT)).to_have_count(0)


# --- HAR-276: proza subagenta w jego strumieniu --------------------------------------------------

BRAK_TRESCI = "Nie zarejestrowano treści tego subagenta"
PROZA_ALFY = "I'll read the file at that absolute path."
PROZA_BETY = "I'll read b.txt from the proj directory"


def _wyslij_przebieg_z_subagentami(adres, token, run_id, tmp_path, nagranie=NAGRANIE) -> list[dict]:
    """Jak runner: hooki subagentow przez `do_wysylki`, proza przez prawdziwy `wykonaj_krok`.

    Agent kroku ma agent_id rowny step_id, wiec nie dostaje wlasnego wiersza subagenta.
    """
    with ThreadPoolExecutor(max_workers=1) as pula:     # playwright trzyma petle w watku testu
        proza = pula.submit(lambda: asyncio.run(przepusc_nagranie(
            tmp_path, nagranie, run_id=run_id, step_id="przeglad", agent_id="przeglad",
        ))).result(timeout=90)
    hooki = [
        do_wysylki({"event": h["hook_event_name"], "agent_id": h["agent_id"],
                    "agent_type": h.get("agent_type")}, run_id, "przeglad")
        for h in hooki_subagentow()]
    _zdarzenie(adres, token, run_id, "przeglad", "step_started", agent_id="przeglad")
    for zdarzenie in [*hooki, *proza]:
        pola = dict(zdarzenie)
        _zdarzenie(adres, token, pola.pop("run_id"), pola.pop("step_id"), pola.pop("kind"),
                   tekst=pola.pop("text"), **pola)
    return proza


def test_strumien_subagenta_pokazuje_jego_proze_z_nagrania_agenta(
    runner_online, zalogowana_strona, adres_kokpitu, token_runnera, tmp_path
):
    page = zalogowana_strona
    run_id = _run()
    _wyslij_przebieg_z_subagentami(adres_kokpitu, token_runnera, run_id, tmp_path)
    _otworz_run(page, adres_kokpitu, run_id)
    expect(page.locator(SUBAGENT)).to_have_count(2, timeout=LIMIT_MS)

    for agent, swoja, cudza in ((ALFA, PROZA_ALFY, PROZA_BETY), (BETA, PROZA_BETY, PROZA_ALFY)):
        page.locator(f"{SUBAGENT}[data-subagent='{agent}']").click()
        strumien = _strumien(page, agent)
        expect(strumien).to_contain_text(swoja, timeout=LIMIT_MS)
        expect(strumien).not_to_contain_text(cudza)
        expect(strumien).not_to_contain_text("Main step")
        expect(strumien).not_to_contain_text(BRAK_TRESCI)


def test_subagent_bez_zarejestrowanej_prozy_ma_komunikat_i_nadal_widoczne_hooki(
    runner_online, zalogowana_strona, adres_kokpitu, token_runnera, tmp_path
):
    page = zalogowana_strona
    run_id = _run()
    proza = _wyslij_przebieg_z_subagentami(
        adres_kokpitu, token_runnera, run_id, tmp_path, nagranie_bez_powiazania(tmp_path))
    assert {z["agent_id"] for z in proza} == {"przeglad"}
    # hook z niepustym tekstem: to nadal nie jest tresc subagenta
    _zdarzenie(adres_kokpitu, token_runnera, run_id, "przeglad", "hook:PreToolUse",
               tekst="Read", agent_id=ALFA)
    _otworz_run(page, adres_kokpitu, run_id)

    page.locator(f"{SUBAGENT}[data-subagent='{ALFA}']").click()

    strumien = _strumien(page, ALFA)
    expect(strumien).to_contain_text(BRAK_TRESCI, timeout=LIMIT_MS)
    expect(strumien.locator("summary")).to_have_text(["SubagentStart", "SubagentStop", "PreToolUse"])
    expect(strumien).not_to_contain_text(PROZA_ALFY)


# --- AC3: rownolegle kroki -----------------------------------------------------------------------

def test_kroki_o_tych_samych_zaleznosciach_stoja_obok_siebie_a_zalezny_pod_nimi(
    runner_z_katalogiem, katalog_runow, zalogowana_strona, adres_kokpitu, token_runnera
):
    page = zalogowana_strona
    run_id = _run()
    _definicja(katalog_runow, run_id, {"plan": [], "testy": [], "scal": ["plan", "testy"]})
    # zalezny jest najpilniejszy: sortowanie wszystkich krokow po pilnosci dalo by go na gorze
    _kroki(adres_kokpitu, token_runnera, run_id,
           {"plan": "finished", "testy": "finished", "scal": "failed"})

    _otworz_run(page, adres_kokpitu, run_id)

    expect(page.locator(RZAD)).to_have_count(2, timeout=LIMIT_MS)
    plan, testy, scal = (_ramka(page.locator(f"{KROK}[data-krok='{k}']"))
                         for k in ("plan", "testy", "scal"))
    assert abs(plan["y"] - testy["y"]) < 2, "rownolegle kroki nie sa w jednym rzedzie"
    lewy, prawy = sorted((plan, testy), key=lambda r: r["x"])
    assert lewy["x"] + lewy["width"] <= prawy["x"], "rownolegle kroki nie stoja obok siebie"
    assert scal["y"] >= max(plan["y"] + plan["height"], testy["y"] + testy["height"])
    expect(page.get_by_text(BRAK_ZALEZNOSCI)).to_have_count(0)


def test_w_jednym_rzedzie_krok_pilniejszy_stoi_wczesniej(
    runner_z_katalogiem, katalog_runow, zalogowana_strona, adres_kokpitu, token_runnera
):
    page = zalogowana_strona
    run_id = _run()
    _definicja(katalog_runow, run_id, {"a": [], "b": [], "c": [], "d": []})
    _kroki(adres_kokpitu, token_runnera, run_id,
           {"a": "finished", "b": "running", "c": "failed", "d": "waiting"})

    _otworz_run(page, adres_kokpitu, run_id)

    expect(page.locator(RZAD)).to_have_count(1, timeout=LIMIT_MS)
    ramki = {k: _ramka(page.locator(f"{KROK}[data-krok='{k}']")) for k in "abcd"}
    assert sorted(ramki, key=lambda k: (ramki[k]["y"], ramki[k]["x"])) == ["d", "c", "b", "a"]


def test_kroki_zalezne_kolejno_stoja_pod_soba_nawet_gdy_ich_zdarzenia_sie_nakladaja(
    runner_z_katalogiem, katalog_runow, zalogowana_strona, adres_kokpitu, token_runnera
):
    page = zalogowana_strona
    run_id = _run()
    _definicja(katalog_runow, run_id, {"pierwszy": [], "drugi": ["pierwszy"]})
    for krok in ("pierwszy", "drugi"):
        _zdarzenie(adres_kokpitu, token_runnera, run_id, krok, "step_started")

    _otworz_run(page, adres_kokpitu, run_id)

    expect(page.locator(RZAD)).to_have_count(2, timeout=LIMIT_MS)
    pierwszy = _ramka(page.locator(f"{KROK}[data-krok='pierwszy']"))
    drugi = _ramka(page.locator(f"{KROK}[data-krok='drugi']"))
    assert drugi["y"] >= pierwszy["y"] + pierwszy["height"]


def test_bez_danych_o_zaleznosciach_kroki_sa_wymienione_bez_ukladu_w_rzedy(
    zalogowana_strona, adres_kokpitu, token_runnera
):
    page = zalogowana_strona    # bez runnera: trasa grafu naprawde odmawia
    run_id = _run("to_accept")
    _kroki(adres_kokpitu, token_runnera, run_id, {"plan": "finished", "testy": "finished"})

    _otworz_run(page, adres_kokpitu, run_id)

    expect(page.get_by_text(BRAK_ZALEZNOSCI)).to_be_visible(timeout=LIMIT_MS)
    expect(page.locator(KROK)).to_have_count(2)
    expect(page.locator(RZAD)).to_have_count(0)
    expect(page.locator(PRZEBIEG)).not_to_contain_text("równoleg")


# --- AC4 i panel ---------------------------------------------------------------------------------

def test_run_bez_pomiaru_kosztu_pokazuje_nieraportowane_a_nie_zero(
    zalogowana_strona, adres_kokpitu, token_runnera
):
    page = zalogowana_strona
    run_id = _run("to_accept")
    _kroki(adres_kokpitu, token_runnera, run_id, {"plan": "finished"})

    _otworz_run(page, adres_kokpitu, run_id)

    expect(page.locator(TABELA_WIERSZE)).to_have_count(1, timeout=LIMIT_MS)
    for selektor in (KOSZT, TOKENY):
        expect(page.locator(selektor)).to_contain_text("nieraportowane")
        expect(page.locator(selektor)).not_to_contain_text("0")


@pytest.mark.parametrize(("koszty", "tokeny", "napis_kosztu", "napis_tokenow"), [
    ((1.25, 0.75), ((1000, 200), (250, 50)), "$2.00", "1500"),
    ((0.0,), ((0, 0),), "$0.00", "0"),
], ids=["suma_krokow", "zmierzone_zero"])
def test_zmierzony_koszt_i_tokeny_sa_suma_z_krokow(
    zalogowana_strona, adres_kokpitu, token_runnera, koszty, tokeny, napis_kosztu, napis_tokenow
):
    page = zalogowana_strona
    run_id = _run("to_accept")
    for numer, (koszt, (wejscie, wyjscie)) in enumerate(zip(koszty, tokeny, strict=True)):
        _zdarzenie(adres_kokpitu, token_runnera, run_id, f"s{numer}", "step_finished",
                   cost_usd=koszt, cost_source="measured", tokens_in=wejscie, tokens_out=wyjscie)

    _otworz_run(page, adres_kokpitu, run_id)

    expect(page.locator(KOSZT)).to_contain_text(napis_kosztu, timeout=LIMIT_MS)
    expect(page.locator(TOKENY)).to_contain_text(napis_tokenow)
    expect(page.locator(PANEL)).not_to_contain_text("nieraportowane")


def test_koszt_znany_tylko_dla_czesci_krokow_nie_udaje_kosztu_calego_runu(
    zalogowana_strona, adres_kokpitu, token_runnera
):
    page = zalogowana_strona
    run_id = _run("to_accept")
    _zdarzenie(adres_kokpitu, token_runnera, run_id, "s0", "step_finished",
               cost_usd=1.25, cost_source="measured", tokens_in=1000, tokens_out=200)
    _zdarzenie(adres_kokpitu, token_runnera, run_id, "s1", "step_finished")

    _otworz_run(page, adres_kokpitu, run_id)

    expect(page.locator(TABELA_WIERSZE)).to_have_count(2, timeout=LIMIT_MS)
    for selektor, zmierzone in ((KOSZT, "$1.25"), (TOKENY, "1200")):
        expect(page.locator(selektor)).to_contain_text(zmierzone)
        expect(page.locator(selektor)).to_contain_text("nieraportowane")


@pytest.mark.parametrize("sesja",["sesja-abc-123", None], ids=["z_sesja", "bez_sesji"])
def test_panel_podaje_komende_przejecia_sesji_tylko_gdy_krok_ma_sesje(
    zalogowana_strona, adres_kokpitu, token_runnera, sesja
):
    page = zalogowana_strona
    run_id = _run("to_accept")
    _zdarzenie(adres_kokpitu, token_runnera, run_id, "plan", "step_finished", session_id=sesja)

    _otworz_run(page, adres_kokpitu, run_id)

    expect(page.locator(TABELA_WIERSZE)).to_have_count(1, timeout=LIMIT_MS)
    if sesja:
        expect(page.locator(PANEL)).to_contain_text(f"claude --resume {sesja}")
    else:
        expect(page.locator(PANEL)).not_to_contain_text("claude --resume")


@pytest.mark.parametrize("sesja", ["--dangerously-skip-permissions", "abc;id"],
                         ids=["zaczyna_sie_od_myslnika", "znak_powloki"])
def test_panel_nie_podaje_komendy_przejecia_dla_sesji_ktora_zmienilaby_polecenie(
    zalogowana_strona, adres_kokpitu, token_runnera, sesja
):
    page = zalogowana_strona
    run_id = _run("to_accept")
    _zdarzenie(adres_kokpitu, token_runnera, run_id, "plan", "step_finished", session_id=sesja)
    dane = page.context.request.get(f"{adres_kokpitu}/api/runs/{run_id}", timeout=LIMIT_MS)
    assert dane.json()["steps"][0]["session_id"] == sesja, "identyfikator nie dotarl do danych"

    _otworz_run(page, adres_kokpitu, run_id)

    expect(page.locator(TABELA_WIERSZE)).to_have_count(1, timeout=LIMIT_MS)
    expect(page.locator(PANEL)).not_to_contain_text("claude --resume")


def test_panel_przy_runnerze_offline_mowi_ze_artefakty_sa_niedostepne(
    zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    run_id = _run("to_accept")

    _otworz_run(page, adres_kokpitu, run_id)

    expect(page.locator(PANEL)).to_contain_text(ARTEFAKTY_OFFLINE, timeout=2 * LIMIT_MS)


def test_powtorzenie_zakonczonego_kroku_jest_wylaczone(
    zalogowana_strona, adres_kokpitu, token_runnera
):
    page = zalogowana_strona
    run_id = _run("to_accept")
    _kroki(adres_kokpitu, token_runnera, run_id, {"plan": "finished"})

    _otworz_run(page, adres_kokpitu, run_id)

    przycisk = page.locator(f"{KROK}[data-krok='plan']").get_by_role(
        "button", name="Powtórz krok", exact=True)
    expect(przycisk).to_be_disabled(timeout=LIMIT_MS)


# --- AC5: przerwanie runu ------------------------------------------------------------------------

def test_przerwij_run_po_potwierdzeniu_konczy_run_w_danych_i_na_ekranie(
    runner_online, zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    run_id = _run()
    _otworz_run(page, adres_kokpitu, run_id)
    przerwij = page.get_by_role("button", name="Przerwij run", exact=True)
    potwierdz = page.get_by_role("button", name="Potwierdź przerwanie", exact=True)

    przerwij.click()
    expect(potwierdz).to_be_visible(timeout=LIMIT_MS)
    page.wait_for_timeout(OKNO_NA_STRUMIEN_MS)
    assert _status_w_danych(page, adres_kokpitu, run_id) == "running", "przerwano bez potwierdzenia"
    page.get_by_role("button", name="Rezygnuję", exact=True).click()
    expect(potwierdz).to_have_count(0)
    assert _status_w_danych(page, adres_kokpitu, run_id) == "running"

    przerwij.click()
    potwierdz.click()

    expect(page.get_by_text("Stan runu: przerwany", exact=True)).to_be_visible(timeout=LIMIT_MS)
    assert _status_w_danych(page, adres_kokpitu, run_id) == "aborted"
    expect(przerwij).to_have_count(0)


def test_zakonczonego_runu_nie_da_sie_przerwac(zalogowana_strona, adres_kokpitu):
    page = zalogowana_strona
    run_id = _run("to_accept")

    _otworz_run(page, adres_kokpitu, run_id)

    expect(page.get_by_text("Stan runu: do odbioru", exact=True)).to_be_visible(timeout=LIMIT_MS)
    expect(page.get_by_role("button", name="Przerwij run", exact=True)).to_have_count(0)


# --- spozniona porazka uruchomienia ---------------------------------------------------------------

PORAZKI_STARTU = {
    "blad_serwera": lambda trasa: trasa.fulfill(status=500, json={"detail": "awaria"}),
    "runner_offline": lambda trasa: trasa.fulfill(status=409, json={"detail": "runner offline"}),
    "zerwane_polaczenie": lambda trasa: trasa.abort(),
}


@pytest.mark.parametrize("porazka", PORAZKI_STARTU)
def test_nieudane_uruchomienie_nie_zamyka_runu_otwartego_w_trakcie_oczekiwania(
    runner_online, zalogowana_strona, adres_kokpitu, porazka
):
    page = zalogowana_strona
    otwarty = _run("to_accept")
    wstrzymane = []
    page.route("**/api/runs", lambda trasa: wstrzymane.append(trasa)
               if trasa.request.method == "POST" else trasa.continue_())
    uruchom = page.get_by_role("button", name="Uruchom", exact=True)
    uruchom.click(timeout=LIMIT_MS)
    expect(page.get_by_role("button", name="Uruchamiam…")).to_be_disabled(timeout=LIMIT_MS)
    koniec = time.monotonic() + LIMIT_MS / 1000
    while not wstrzymane:
        assert time.monotonic() < koniec, "zadanie uruchomienia nie wyszlo"
        page.wait_for_timeout(50)    # time.sleep zatrzymalby obsluge tras playwrighta
    _otworz_liste(page)
    page.locator(f"{LISTA} [data-run='{otwarty}']").click()
    expect(page.locator(PANEL)).to_be_visible(timeout=LIMIT_MS)
    assert f"run={otwarty}" in page.url

    PORAZKI_STARTU[porazka](wstrzymane[0])

    expect(uruchom).to_be_visible(timeout=LIMIT_MS)    # porazka obsluzona do konca
    expect(page).to_have_url(f"{adres_kokpitu}/?run={otwarty}", timeout=LIMIT_MS)
    expect(page.get_by_text(f"run {otwarty}")).to_be_visible()
    expect(page.locator(PANEL)).to_be_visible()


# --- AC6: telefon --------------------------------------------------------------------------------

def _miesci_sie_w_oknie(page, selektor):
    szerokosc = page.evaluate("document.documentElement.scrollWidth")
    assert szerokosc <= 380, f"dokument szerszy niz okno: {szerokosc} px"
    for element in page.locator(selektor).all():
        ramka = _ramka(element)
        assert ramka["x"] >= 0 and ramka["x"] + ramka["width"] <= 380, f"poza oknem: {ramka}"


def test_na_telefonie_lista_runow_i_przebieg_krokow_mieszcza_sie_bez_przewijania_w_bok(
    runner_z_katalogiem, katalog_runow, zalogowana_strona, adres_kokpitu, token_runnera
):
    page = zalogowana_strona
    kroki = ["przeglad-bezpieczenstwa-zmian", "przeglad-wydajnosci-zapytan", "scalenie-wynikow"]
    agent = "a9e7cb76-4c1d-4b0e-9f57-2d6a1c3e8b90"
    run_id = _run(workflow="budowa-z-dwoma-przegladami-i-scaleniem",
                  ticket="organizacja/repozytorium-z-dluga-nazwa#1234",
                  projekt="harness-cockpit-srodowisko-testowe")
    _definicja(katalog_runow, run_id,
               {kroki[0]: [], kroki[1]: [], kroki[2]: kroki[:2]})
    for krok in kroki:
        _zdarzenie(adres_kokpitu, token_runnera, run_id, krok, "step_started",
                   agent_id=f"{agent}-{krok[:12]}", agent_type="general-purpose")
    _zdarzenie(adres_kokpitu, token_runnera, run_id, kroki[0], "output",
               tekst="src/cockpit/services/" + "bardzo_dluga_sciezka_" * 6,
               agent_id=f"{agent}-{kroki[0][:12]}")
    page.set_viewport_size({"width": 380, "height": 800})

    _otworz_liste(page)
    expect(page.locator(WIERSZ_LISTY)).to_have_count(1, timeout=LIMIT_MS)
    _miesci_sie_w_oknie(page, WIERSZ_LISTY)

    _otworz_run(page, adres_kokpitu, run_id)
    expect(page.locator(KROK)).to_have_count(3, timeout=LIMIT_MS)
    expect(page.locator(RZAD)).to_have_count(2, timeout=LIMIT_MS)
    _miesci_sie_w_oknie(page, f"{KROK}, {SUBAGENT}, {PANEL}")

    page.locator(SUBAGENT).filter(has_text=kroki[0][:12]).click()
    region = _strumien(page, f"{agent}-{kroki[0][:12]}")
    expect(region).to_contain_text("bardzo_dluga_sciezka_", timeout=LIMIT_MS)
    _miesci_sie_w_oknie(page, f"{KROK}, {SUBAGENT}")
