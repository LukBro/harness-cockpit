"""HAR-215: ekran konsensusu w przegladarce (AC1-AC4).

AC1-AC3: prawdziwy kokpit, runner i silnik; atrapa jest tylko `claude` na PATH runnera.
AC4 i braki danych: zdarzenia wysyla test przez prawdziwe API (to dane testowe, nie przebieg
z dwoma backendami). AC5 jest niezrealizowane (decyzja wlasciciela 2026-12-31): sprawdzamy tylko,
ze przyciski decyzji sa wylaczone.

Selektory (kontrakt z frontem): przycisk "Konsensus" na karcie kroku, `section` z aria-label
"Konsensus", karty `[data-wariant=<agent_id>]`, ramka `[data-ramka='pozorny-konsensus']`,
sciezka artefaktu to przycisk o nazwie rownej sciezce, blad podgladu ma role=alert.
"""
# ruff: noqa: F811  (fixtures z test_sekcja_runy uzywane jako argumenty testow)
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from playwright.sync_api import expect

from procesy import uruchom_i_zbierz, uruchom_proces_sync, zabij_grupe, zakoncz_proces_sync
from test_sekcja_runy import (
    OKNO_NA_STRUMIEN_MS,
    _baza,
    _run,
    _zdarzenie,
    katalog_runow,
    runner_z_katalogiem,
)
from test_silnik_runu import PROJEKT_DOMYSLNY

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

FIXTURY_Z_INNYCH_TESTOW = (katalog_runow, runner_z_katalogiem)
KORZEN = Path(__file__).resolve().parents[2]
LIMIT_MS = 5000
LIMIT_RUNU_S = 90
KROK = "recenzja"
AGENCI = ("a1", "a2", "a3")
SEKCJA = "section[aria-label='Konsensus']"
RAMKA = f"{SEKCJA} [data-ramka='pozorny-konsensus']"
WORKFLOW = """name: konsensus
steps:
  recenzja: {skill: recenzent, fanout: 3, consensus: 2}
"""
SKILL = """---
id: recenzent
name: Recenzent
role: reviewer
produces: [verdict.md]
verdict:
  pass: [APPROVE, REJECT]
---
Oceń zmianę.
"""
# Pierwszy proces, ktory zalozy znacznik (poza worktree), glosuje REJECT. Prompt recenzenta
# jest dla wszystkich wariantow taki sam, wiec atrapa nie zna swojego agent_id.
ATRAPA_CLAUDE = """#!{python}
import json, os, sys
if "-p" not in sys.argv:
    print("2.0.0 (Claude Code)")
    sys.exit(0)
sys.stdin.read()
try:
    os.mkdir({znacznik!r})
    werdykt = "REJECT"
except FileExistsError:
    werdykt = "APPROVE"
tekst = "WERDYKT: " + werdykt + "\\n\\nuzasadnienie procesu " + str(os.getpid()) + "\\n"
print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": tekst}}]}}}}))
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": tekst}}))
"""


def _git(repo: Path, *argumenty: str) -> None:
    uruchom_i_zbierz(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
         "-c", "commit.gpgsign=false", "-C", str(repo), *argumenty],
        check=True, capture_output=True, text=True, timeout=30)


def _pisz(plik: Path, tresc: str) -> None:
    plik.parent.mkdir(parents=True, exist_ok=True)
    plik.write_text(tresc, encoding="utf-8")


@pytest.fixture
def przebieg_z_rozbieznoscia(
    adres_kokpitu, token_runnera, dane_wlasciciela, tmp_path,
):
    """Zakonczony prawdziwy run kroku recenzji z fanout 3 i consensus 2."""
    repo, dom, runy, bin_ = (tmp_path / n for n in ("repo", "dom", "runy-silnika", "atrapy"))
    for katalog in (repo, dom, runy, bin_):
        katalog.mkdir()
    _pisz(repo / ".cockpit" / "skills" / "recenzent" / "SKILL.md", SKILL)
    _pisz(repo / ".cockpit" / "workflows" / "konsensus.yaml", WORKFLOW)
    _pisz(repo / ".cockpit" / "project.yaml", PROJEKT_DOMYSLNY)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    claude = bin_ / "claude"
    claude.write_text(ATRAPA_CLAUDE.format(python=sys.executable, znacznik=str(tmp_path / "glos")))
    claude.chmod(0o755)
    konfiguracja = tmp_path / "runner-konsensusu.json"
    konfiguracja.write_text(json.dumps({"projekty": [str(repo)]}))
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("COCKPIT_") and k != "ANTHROPIC_API_KEY"}
    env["PYTHONPATH"] = os.pathsep.join(
        [str(KORZEN / "src"), *filter(None, [env.get("PYTHONPATH")])])
    env["PATH"] = os.pathsep.join([str(bin_), env.get("PATH", "")])
    env.update(HOME=str(dom), COCKPIT_CONFIG=str(tmp_path / "credentials.json"),
               COCKPIT_RUNNER_TOKEN=token_runnera, COCKPIT_URL=adres_kokpitu,
               COCKPIT_RUNNER_CONFIG=str(konfiguracja), COCKPIT_RUNS_DIR=str(runy))
    log = tmp_path / "runner-konsensusu.log"
    with log.open("wb") as wyjscie:
        proc = uruchom_proces_sync(
            [sys.executable, "-m", "runner"], env=env, cwd=KORZEN,
            stdout=wyjscie, stderr=subprocess.STDOUT)
    try:
        koniec = time.monotonic() + 20
        while "strumien otwarty" not in log.read_text(errors="replace"):
            assert proc.poll() is None, log.read_text(errors="replace")[-2000:]
            assert time.monotonic() < koniec, "strumien runnera sie nie otworzyl"
            time.sleep(0.1)
        projekt = str(uuid.uuid4())
        _baza((
            "INSERT INTO project (id, tenant_id, runner_id, path, name, created_at) "
            "SELECT :id, tenant_id, id, :sciezka, 'konsensus', now() FROM runner LIMIT 1",
            {"id": projekt, "sciezka": str(repo)}))
        email, haslo = dane_wlasciciela
        with httpx.Client(base_url=adres_kokpitu, timeout=20) as klient:
            logowanie = klient.post("/api/konto/logowanie", json={"email": email, "haslo": haslo})
            assert logowanie.status_code == 200, logowanie.text
            naglowki = {"X-CSRF-Token": logowanie.json()["csrf"]}
            odswiezony = klient.post("/api/katalog/odswiez", headers=naglowki)
            assert odswiezony.status_code == 200, odswiezony.text
            start = klient.post(f"/api/workflows/konsensus/run?project={projekt}", headers=naglowki)
            assert start.status_code == 200, start.text
            run_id = start.json()["run_id"]
            koniec = time.monotonic() + LIMIT_RUNU_S
            while (stan := klient.get(f"/api/runs/{run_id}").json())["status"] in (
                    "pending", "running"):
                assert time.monotonic() < koniec, log.read_text(errors="replace")[-2000:]
                time.sleep(0.2)
        assert stan["status"] == "to_accept", (stan, log.read_text(errors="replace")[-2000:])
        tresci = {a: (runy / run_id / KROK / f"agent_{a}" / "verdict.md").read_text(encoding="utf-8")
                  for a in AGENCI}
        (odstajacy,) = [a for a, t in tresci.items() if t.startswith("WERDYKT: REJECT")]
        yield SimpleNamespace(run_id=run_id, tresci=tresci, odstajacy=odstajacy)
    finally:
        zakoncz_proces_sync(proc, nazwa=f"runner konsensusu {proc.pid}", limit_term=10,
                            limit_wait=10)
        zabij_grupe(proc.pid)    # start_new_session=True: pgid == pid


def _otworz_konsensus(page, adres, run_id):
    page.goto(f"{adres}/?run={run_id}")
    karta_kroku = page.locator(f"[data-krok='{KROK}']")
    karta_kroku.get_by_role("button", name="Konsensus", exact=True).click(timeout=LIMIT_MS)
    sekcja = page.locator(SEKCJA)
    expect(sekcja).to_be_visible(timeout=LIMIT_MS)
    return sekcja


def _karta(page, agent_id):
    return page.locator(f"{SEKCJA} [data-wariant='{agent_id}']")


def _karty(page):
    return page.locator(f"{SEKCJA} [data-wariant]")


# --- AC1-AC3: prawdziwy przebieg -------------------------------------------------------------------

def test_dwa_z_trzech_zgodnych_pokazuje_naglowek_krok_zdany_i_trzy_karty_wariantow(
    przebieg_z_rozbieznoscia, zalogowana_strona, adres_kokpitu,
):
    page = zalogowana_strona

    sekcja = _otworz_konsensus(page, adres_kokpitu, przebieg_z_rozbieznoscia.run_id)

    expect(sekcja).to_contain_text("2 z 3 zgodnych", timeout=LIMIT_MS)
    expect(sekcja).to_contain_text("krok zdany")
    expect(_karty(page)).to_have_count(3)


def test_odstajacy_wariant_jest_oznaczony_ma_reject_i_sciezke_we_wlasnym_podkatalogu(
    przebieg_z_rozbieznoscia, zalogowana_strona, adres_kokpitu,
):
    page = zalogowana_strona
    odstajacy = przebieg_z_rozbieznoscia.odstajacy

    _otworz_konsensus(page, adres_kokpitu, przebieg_z_rozbieznoscia.run_id)

    for agent_id in AGENCI:
        karta = _karta(page, agent_id)
        expect(karta).to_contain_text(f"{KROK}/agent_{agent_id}/verdict.md", timeout=LIMIT_MS)
        if agent_id == odstajacy:
            expect(karta).to_contain_text("REJECT")
            expect(karta).to_contain_text("odstaje")
        else:
            expect(karta).to_contain_text("APPROVE")
            expect(karta).not_to_contain_text("odstaje")


def test_klikniecie_sciezki_pokazuje_tresc_pliku_werdyktu_tego_wariantu(
    przebieg_z_rozbieznoscia, zalogowana_strona, adres_kokpitu,
):
    page = zalogowana_strona
    odstajacy = przebieg_z_rozbieznoscia.odstajacy
    sekcja = _otworz_konsensus(page, adres_kokpitu, przebieg_z_rozbieznoscia.run_id)
    linia = przebieg_z_rozbieznoscia.tresci[odstajacy].splitlines()[2]
    expect(sekcja).not_to_contain_text(linia)

    _karta(page, odstajacy).get_by_role(
        "button", name=f"{KROK}/agent_{odstajacy}/verdict.md").click()

    expect(sekcja).to_contain_text(linia, timeout=LIMIT_MS)


# --- AC4 i braki danych: zdarzenia przez API (dane testowe) ----------------------------------------

def _run_z_wariantami(
    adres, token, katalog_runow, warianty: list[dict], *, run_id=None, proba=1, koniec=True,
    workflow=WORKFLOW,
) -> str:
    """Run z krokiem recenzji; kazdy wariant to `backend`, `model`, `werdykt` (brak = None).

    `run_id` dopisuje kolejna probe do tego runu; `koniec=False` zostawia warianty w toku."""
    if run_id is None:
        run_id = _run("running")
        (katalog_runow / run_id).mkdir()
        (katalog_runow / run_id / "workflow.yaml").write_text(workflow, encoding="utf-8")
    for agent_id, w in zip(AGENCI, warianty):
        wspolne = {"agent_id": agent_id, "attempt": proba}
        _zdarzenie(adres, token, run_id, KROK, "step_started", **wspolne)
        pola = {wire: w[k] for k, wire in (("backend", "backend"), ("model", "model_profilu"))
                if w.get(k) is not None}
        _zdarzenie(adres, token, run_id, KROK, "context_manifest", **wspolne, **pola,
                   artefakt=f"{KROK}/agent_{agent_id}/verdict.md")
        if not koniec:
            continue
        werdykt = {"verdict": w["werdykt"]} if w.get("werdykt") else {}
        _zdarzenie(adres, token, run_id, KROK, "step_finished", **wspolne, **werdykt)
    return run_id


def _w(backend="claude", model="model-sedzia", werdykt="APPROVE") -> dict:
    return {"backend": backend, "model": model, "werdykt": werdykt}


def test_jeden_backend_wszystkich_wariantow_pokazuje_ramke_pozornego_konsensusu_z_modelem(
    runner_z_katalogiem, zalogowana_strona, adres_kokpitu, token_runnera, katalog_runow,
):
    page = zalogowana_strona
    run_id = _run_z_wariantami(adres_kokpitu, token_runnera, katalog_runow, [_w()] * 3)

    _otworz_konsensus(page, adres_kokpitu, run_id)

    expect(page.locator(RAMKA)).to_have_count(1, timeout=LIMIT_MS)
    expect(page.locator(RAMKA)).to_contain_text("model-sedzia")


def test_dwa_backendy_nie_daja_ramki_pozornego_konsensusu(
    runner_z_katalogiem, zalogowana_strona, adres_kokpitu, token_runnera, katalog_runow,
):
    page = zalogowana_strona
    # ten sam model u wszystkich: o braku ramki decyduje tylko backend
    run_id = _run_z_wariantami(
        adres_kokpitu, token_runnera, katalog_runow,
        [_w(), _w(), _w(backend="inny-dostawca")])

    sekcja = _otworz_konsensus(page, adres_kokpitu, run_id)

    dane = page.context.request.get(
        f"{adres_kokpitu}/api/runs/{run_id}/konsensus/{KROK}", timeout=LIMIT_MS).json()
    assert sorted(w["backend"] for w in dane["warianty"]) == [
        "claude", "claude", "inny-dostawca"]
    expect(_karty(page)).to_have_count(3, timeout=LIMIT_MS)
    expect(page.locator(RAMKA)).to_have_count(0)
    expect(sekcja).not_to_contain_text("nie można ocenić")


def test_nieznany_backend_jednego_wariantu_to_nie_mozna_ocenic_a_nie_brak_ramki(
    runner_z_katalogiem, zalogowana_strona, adres_kokpitu, token_runnera, katalog_runow,
):
    page = zalogowana_strona
    run_id = _run_z_wariantami(
        adres_kokpitu, token_runnera, katalog_runow, [_w(), _w(), _w(backend=None)])

    sekcja = _otworz_konsensus(page, adres_kokpitu, run_id)

    expect(sekcja).to_contain_text("nie można ocenić", timeout=LIMIT_MS)


def test_jeden_backend_przy_roznych_modelach_to_nadal_ramka_pozornego_konsensusu(
    runner_z_katalogiem, zalogowana_strona, adres_kokpitu, token_runnera, katalog_runow,
):
    page = zalogowana_strona
    run_id = _run_z_wariantami(
        adres_kokpitu, token_runnera, katalog_runow, [_w(), _w(), _w(model="inny-model")])

    _otworz_konsensus(page, adres_kokpitu, run_id)

    expect(page.locator(RAMKA)).to_have_count(1, timeout=LIMIT_MS)


def test_krok_pominiety_mimo_consensus_nie_ma_przycisku_konsensus(
    runner_z_katalogiem, zalogowana_strona, adres_kokpitu, token_runnera, katalog_runow,
):
    page = zalogowana_strona
    run_id = _run_z_wariantami(
        adres_kokpitu, token_runnera, katalog_runow, [_w()] * 3,
        workflow=WORKFLOW + "  pominieta: {skill: recenzent, fanout: 3, consensus: 2}\n")
    _zdarzenie(adres_kokpitu, token_runnera, run_id, "pominieta", "step_skipped",
               agent_id="pominieta", attempt=1)

    page.goto(f"{adres_kokpitu}/?run={run_id}")

    # przycisk przy biegnacym kroku dowodzi, ze graf (a z nim `consensus`) juz sie zaladowal
    expect(page.locator(f"[data-krok='{KROK}']").get_by_role(
        "button", name="Konsensus", exact=True)).to_be_visible(timeout=LIMIT_MS)
    pominieta = page.locator("[data-krok='pominieta']")
    expect(pominieta).to_contain_text("pominięty", timeout=LIMIT_MS)
    expect(pominieta.get_by_role("button", name="Konsensus", exact=True)).to_have_count(0)


def test_krok_pominiety_w_nowej_probie_traci_przycisk_konsensus_po_nieudanych_wariantach(
    runner_z_katalogiem, zalogowana_strona, adres_kokpitu, token_runnera, katalog_runow,
):
    page = zalogowana_strona
    run_id = _run_z_wariantami(
        adres_kokpitu, token_runnera, katalog_runow, [_w()] * 3, koniec=False,
        workflow=WORKFLOW + "  inna: {skill: recenzent, fanout: 3, consensus: 2}\n")
    for agent_id in AGENCI:
        _zdarzenie(adres_kokpitu, token_runnera, run_id, KROK, "step_failed",
                   agent_id=agent_id, attempt=1)
    _zdarzenie(adres_kokpitu, token_runnera, run_id, KROK, "step_skipped",
               agent_id=KROK, attempt=2)
    _zdarzenie(adres_kokpitu, token_runnera, run_id, "inna", "step_started",
               agent_id="a1", attempt=1)
    odp = page.context.request.get(
        f"{adres_kokpitu}/api/runs/{run_id}/konsensus/{KROK}", timeout=LIMIT_MS)
    assert odp.status == 404, odp.text()

    page.goto(f"{adres_kokpitu}/?run={run_id}")

    # przycisk przy innym kroku dowodzi, ze graf (a z nim `consensus`) juz sie zaladowal
    expect(page.locator("[data-krok='inna']").get_by_role(
        "button", name="Konsensus", exact=True)).to_be_visible(timeout=LIMIT_MS)
    pominiety = page.locator(f"[data-krok='{KROK}']")
    expect(pominiety).to_contain_text("nieudany", timeout=LIMIT_MS)
    expect(pominiety.get_by_role("button", name="Konsensus", exact=True)).to_have_count(0)


def test_otwarty_konsensus_znika_gdy_krok_zostaje_pominiety_w_nowej_probie(
    runner_z_katalogiem, zalogowana_strona, adres_kokpitu, token_runnera, katalog_runow,
):
    page = zalogowana_strona
    run_id = _run_z_wariantami(
        adres_kokpitu, token_runnera, katalog_runow, [_w()] * 3, koniec=False,
        workflow=WORKFLOW + "  inna: {skill: recenzent, fanout: 3, consensus: 2}\n")
    _zdarzenie(adres_kokpitu, token_runnera, run_id, "inna", "step_started",
               agent_id="a1", attempt=1)
    sekcja = _otworz_konsensus(page, adres_kokpitu, run_id)
    przycisk = page.locator(f"[data-krok='{KROK}']").get_by_role(
        "button", name="Konsensus", exact=True)
    inny_przycisk = page.locator("[data-krok='inna']").get_by_role(
        "button", name="Konsensus", exact=True)
    expect(inny_przycisk).to_be_visible(timeout=LIMIT_MS)

    for agent_id in AGENCI:
        _zdarzenie(adres_kokpitu, token_runnera, run_id, KROK, "step_failed",
                   agent_id=agent_id, attempt=1)
    expect(sekcja).to_contain_text("krok nieudany", timeout=LIMIT_MS)
    _zdarzenie(adres_kokpitu, token_runnera, run_id, KROK, "step_skipped",
               agent_id=KROK, attempt=2)

    odp = page.context.request.get(
        f"{adres_kokpitu}/api/runs/{run_id}/konsensus/{KROK}", timeout=LIMIT_MS)
    assert odp.status == 404, odp.text()
    # znikniecie przycisku dowodzi, ze zdarzenie dotarlo juz do strony
    expect(przycisk).to_have_count(0, timeout=LIMIT_MS)
    expect(page.locator(SEKCJA)).to_have_count(0, timeout=LIMIT_MS)
    expect(page.get_by_text("Nie można pobrać konsensusu")).to_have_count(0)
    expect(inny_przycisk).to_be_visible()


def test_karta_wariantu_bez_modelu_pokazuje_brak_danych(
    runner_z_katalogiem, zalogowana_strona, adres_kokpitu, token_runnera, katalog_runow,
):
    page = zalogowana_strona
    run_id = _run_z_wariantami(
        adres_kokpitu, token_runnera, katalog_runow, [_w(), _w(), _w(model=None)])

    _otworz_konsensus(page, adres_kokpitu, run_id)

    expect(_karta(page, "a3")).to_contain_text("Model: brak danych", timeout=LIMIT_MS)


def test_wariant_bez_werdyktu_ma_brak_danych_a_naglowek_mowi_ilu_wariantow_to_dotyczy(
    runner_z_katalogiem, zalogowana_strona, adres_kokpitu, token_runnera, katalog_runow,
):
    page = zalogowana_strona
    run_id = _run_z_wariantami(
        adres_kokpitu, token_runnera, katalog_runow, [_w(), _w(), _w(werdykt=None)])

    sekcja = _otworz_konsensus(page, adres_kokpitu, run_id)

    expect(sekcja).to_contain_text("2 z 3 zgodnych", timeout=LIMIT_MS)
    expect(sekcja).to_contain_text("brak danych dla 1")
    expect(_karta(page, "a3")).to_contain_text("Werdykt: brak danych")
    expect(_karta(page, "a3")).not_to_contain_text("odstaje")


def test_blad_podgladu_artefaktu_jest_widoczny_zamiast_pustej_tresci(
    runner_z_katalogiem, zalogowana_strona, adres_kokpitu, token_runnera, katalog_runow,
):
    page = zalogowana_strona
    # manifest wskazuje plik, ktory nie powstal
    run_id = _run_z_wariantami(adres_kokpitu, token_runnera, katalog_runow, [_w()] * 3)
    sekcja = _otworz_konsensus(page, adres_kokpitu, run_id)

    _karta(page, "a1").get_by_role("button", name=f"{KROK}/agent_a1/verdict.md").click()

    expect(sekcja.get_by_role("alert")).to_contain_text(re.compile(r"\S"), timeout=LIMIT_MS)


def test_przerwanie_kroku_przy_otwartym_konsensusie_pokazuje_porazke_zamiast_kroku_w_toku(
    runner_z_katalogiem, zalogowana_strona, adres_kokpitu, token_runnera, katalog_runow,
):
    page = zalogowana_strona
    run_id = _run_z_wariantami(
        adres_kokpitu, token_runnera, katalog_runow, [_w()] * 3, koniec=False)
    sekcja = _otworz_konsensus(page, adres_kokpitu, run_id)
    expect(sekcja).to_contain_text("krok w toku", timeout=LIMIT_MS)
    # stan runnera i dociagniecie historii tez odswiezaja widok: czas, zeby ucichly
    page.wait_for_timeout(OKNO_NA_STRUMIEN_MS)

    # tylko `step_aborted`: kazde inne zdarzenie kroku odswiezyloby widok za nie
    for agent_id in AGENCI:
        _zdarzenie(adres_kokpitu, token_runnera, run_id, KROK, "step_aborted",
                   agent_id=agent_id, attempt=1)

    dane = page.context.request.get(
        f"{adres_kokpitu}/api/runs/{run_id}/konsensus/{KROK}", timeout=LIMIT_MS).json()
    assert dane["status"] == "nieudany", dane
    expect(sekcja).to_contain_text("krok nieudany", timeout=LIMIT_MS)
    expect(sekcja).not_to_contain_text("krok w toku")


def test_nowa_proba_kroku_nie_zostawia_pod_wariantem_tresci_pliku_z_poprzedniej_proby(
    runner_z_katalogiem, zalogowana_strona, adres_kokpitu, token_runnera, katalog_runow,
):
    page = zalogowana_strona
    run_id = _run_z_wariantami(adres_kokpitu, token_runnera, katalog_runow, [_w()] * 3)
    plik = katalog_runow / run_id / KROK / "agent_a1" / "verdict.md"
    _pisz(plik, "uzasadnienie z pierwszej proby")
    _otworz_konsensus(page, adres_kokpitu, run_id)
    karta = _karta(page, "a1")
    karta.get_by_role("button", name=f"{KROK}/agent_a1/verdict.md").click()
    expect(karta).to_contain_text("uzasadnienie z pierwszej proby", timeout=LIMIT_MS)

    _pisz(plik, "uzasadnienie z drugiej proby")
    _run_z_wariantami(
        adres_kokpitu, token_runnera, katalog_runow, [_w(model="model-drugiej-proby")] * 3,
        run_id=run_id, proba=2, koniec=False)

    # najpierw dowod, ze karta pokazuje juz druga probe
    expect(karta).to_contain_text("model-drugiej-proby", timeout=LIMIT_MS)
    expect(karta).not_to_contain_text("uzasadnienie z pierwszej proby", timeout=LIMIT_MS)


def test_przyciski_decyzji_sa_widoczne_wylaczone_i_wyjasniaja_ze_api_jeszcze_nie_istnieje(
    runner_z_katalogiem, zalogowana_strona, adres_kokpitu, token_runnera, katalog_runow,
):
    page = zalogowana_strona
    run_id = _run_z_wariantami(
        adres_kokpitu, token_runnera, katalog_runow, [_w(), _w(), _w(werdykt="REJECT")])

    sekcja = _otworz_konsensus(page, adres_kokpitu, run_id)

    for nazwa in (re.compile("^Przyjmij wynik i idź dalej"), re.compile("^Uznaj uwagę recenzenta")):
        przycisk = sekcja.get_by_role("button", name=nazwa)
        expect(przycisk).to_be_visible(timeout=LIMIT_MS)
        expect(przycisk).to_be_disabled()
    expect(sekcja.get_by_text(re.compile("API.*nie istnieje")).first).to_be_visible()
