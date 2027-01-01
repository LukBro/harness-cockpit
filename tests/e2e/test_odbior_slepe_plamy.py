"""HAR-266: po "Pokaz diff" obok `git diff` stoi slad zapisow narzedzi i to, czego on nie widzi.

Pierwsze dwa scenariusze ida przez prawdziwy kokpit, runnera i gita; galezie widoku na
podstawionych odpowiedziach (`page.route`), jak w `test_odbior_w_przegladarce.py`.
"""
from __future__ import annotations

import uuid

import httpx
import pytest
from playwright.sync_api import expect

import test_odbior_w_przegladarce as odbior_e2e
from test_odbior_w_przegladarce import (
    LIMIT_WYNIKU_MS,
    _el,
    _kliknij_integruj_i_potwierdz,
    _otworz_run,
    _podstaw_run,
    _w_bazie,
)

# fixture'y z sasiedniego pliku; autouse zwalnia wstrzymane trasy SSE (HAR-121)
_git_bez_konfiguracji_maszyny = odbior_e2e._git_bez_konfiguracji_maszyny
_zwolnij_wstrzymane_trasy = odbior_e2e._zwolnij_wstrzymane_trasy
katalog_runow = odbior_e2e.katalog_runow
repo_uzytkownika = odbior_e2e.repo_uzytkownika
run_do_odbioru = odbior_e2e.run_do_odbioru
runner_odbioru = odbior_e2e.runner_odbioru

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

OGRANICZENIE = (
    "Oznaczenie „poza śladem narzędzi” dotyczy plików z diffu, których żadne narzędzie zapisu "
    "(Write, Edit, MultiEdit, NotebookEdit) nie zapisało: po zmianie przez Bash, w runie sprzed "
    "śledzenia zapisów albo przy ścieżce dłuższej niż 500 znaków. Nie wykrywamy: zmian przez "
    "Bash w pliku zapisanym także narzędziem, kolizji z udziałem zmian przez Bash, zmian przez "
    "Bash w plikach ignorowanych przez .gitignore ani kolizji między wariantami jednego kroku.")


def _zdarzenie(adres: str, token: str, run_id: str, kind: str, krok: str, **pola) -> None:
    r = httpx.post(
        f"{adres}/api/events", headers={"Authorization": f"Bearer {token}"}, timeout=10,
        json={"run_id": run_id, "event_id": uuid.uuid4().hex, "step_id": krok, "kind": kind,
              **pola})
    assert r.status_code < 300, r.text


def _do_odbioru(run_id: str) -> None:
    # zdarzenia krokow moga przestawic status; test dotyczy widoku runu do odbioru
    _w_bazie("UPDATE run SET status = 'to_accept' WHERE id = :id", {"id": run_id}, zapis=True)


def _pokaz_diff(page) -> None:
    _el(page, "pokaz-diff").click()
    expect(page.get_by_test_id("slad-ograniczenie")).to_have_text(
        OGRANICZENIE, timeout=LIMIT_WYNIKU_MS)


def test_obok_diffu_stoi_slad_narzedzi_a_pliki_spoza_sladu_sa_oznaczone(
    runner_odbioru, zalogowana_strona, adres_kokpitu, token_runnera, run_do_odbioru
):
    page = zalogowana_strona
    _zdarzenie(adres_kokpitu, token_runnera, run_do_odbioru.id, "hook:PostToolUse", "implementacja",
               agent_id="agent-7", sciezka="a.txt")
    _do_odbioru(run_do_odbioru.id)
    _otworz_run(page, adres_kokpitu, run_do_odbioru.id)
    expect(page.get_by_test_id("slad-kolumna-narzedzia")).to_have_count(0)    # dopiero po kliknieciu

    _pokaz_diff(page)

    narzedzia = page.get_by_test_id("slad-kolumna-narzedzia")
    git = page.get_by_test_id("slad-kolumna-git")
    wiersz = narzedzia.get_by_test_id("slad-zapis")
    expect(wiersz).to_have_count(1)
    for fragment in ("a.txt", "implementacja", "agent-7"):
        expect(wiersz).to_contain_text(fragment)
    expect(git.get_by_test_id("odbior-diff")).to_contain_text("+nowy plik z runu")
    expect(page.get_by_test_id("slad-poza")).to_have_text([
        "b.txt — zmienione poza śladem narzędzi",
        "nowy.txt — zmienione poza śladem narzędzi",
    ])
    expect(page.get_by_test_id("slad-kolizja")).to_have_count(0)
    lewa, prawa = sorted((narzedzia.bounding_box(), git.bounding_box()), key=lambda b: b["x"])
    assert lewa["x"] + lewa["width"] <= prawa["x"] + 1, "kolumny nachodza albo stoja jedna pod druga"
    assert max(lewa["y"], prawa["y"]) < min(lewa["y"] + lewa["height"], prawa["y"] + prawa["height"])


def test_kolizja_rownoleglych_krokow_ostrzega_a_integracja_nadal_przenosi_zmiany(
    runner_odbioru, zalogowana_strona, adres_kokpitu, token_runnera, run_do_odbioru
):
    page = zalogowana_strona
    run_id = run_do_odbioru.id
    for krok in ("testy", "backend"):
        _zdarzenie(adres_kokpitu, token_runnera, run_id, "step_started", krok)
    for krok in ("testy", "backend"):
        _zdarzenie(adres_kokpitu, token_runnera, run_id, "hook:PostToolUse", krok, sciezka="a.txt")
    _do_odbioru(run_id)
    _otworz_run(page, adres_kokpitu, run_id)

    _pokaz_diff(page)

    expect(page.get_by_test_id("slad-kolizja")).to_have_text(
        "Uwaga: a.txt zapisały równoległe kroki: backend, testy")
    expect(page.get_by_test_id("slad-zapis")).to_have_count(2)
    expect(page.get_by_test_id("slad-zapis").first).to_contain_text("wątek główny")
    expect(_el(page, "integruj")).to_be_enabled()

    _kliknij_integruj_i_potwierdz(page)

    expect(_el(page, "commituj")).to_be_visible(timeout=LIMIT_WYNIKU_MS)
    assert (run_do_odbioru.repo / "nowy.txt").exists()


def _z_odpowiedzia_diff(page, adres: str, cialo: dict) -> None:
    stan = _podstaw_run(page)
    page.route("**/api/runs/*/diff", lambda r: r.fulfill(json=cialo))
    _otworz_run(page, adres, stan.run_id)


def test_pusty_diff_i_brak_zapisow_nadal_pokazuja_ograniczenie_rekonstrukcji(
    zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    _z_odpowiedzia_diff(page, adres_kokpitu, {
        "diff": "", "slad": {"zapisy": [], "poza_sladem": [], "kolizje": []}})

    _pokaz_diff(page)

    expect(page.get_by_test_id("slad-kolumna-narzedzia")).to_contain_text("Brak zapisów narzędzi.")
    expect(page.get_by_test_id("slad-kolumna-git").get_by_test_id("odbior-diff-pusty")).to_be_visible()
    expect(page.get_by_test_id("slad-zapis")).to_have_count(0)
    expect(page.get_by_test_id("slad-poza")).to_have_count(0)


def test_odpowiedz_bez_sladu_pokazuje_komunikat_a_diff_zostaje_widoczny(
    zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    _z_odpowiedzia_diff(page, adres_kokpitu, {"diff": "diff --git a/x b/x\n+x\n"})

    _el(page, "pokaz-diff").click()

    expect(page.get_by_test_id("slad-kolumna-narzedzia")).to_contain_text(
        "Kokpit nie przysłał śladu zapisów.", timeout=LIMIT_WYNIKU_MS)
    expect(page.get_by_test_id("slad-kolumna-narzedzia")).not_to_contain_text(
        "Brak zapisów narzędzi.")
    expect(_el(page, "diff")).to_contain_text("+x")
    expect(_el(page, "integruj")).to_be_enabled()
