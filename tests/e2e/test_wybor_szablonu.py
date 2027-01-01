"""Ekran wyboru zamiast pustej kanwy (HAR-197): szablony, duplikat istniejacego, pusta kanwa.

Kokpit i runner to prawdziwe procesy, workflow i skille to pliki w repozytoriach dwoch projektow,
katalog szablonow trafia do bazy przez produkcyjne "Odśwież szablony". Skutek kopiowania
sprawdzamy w plikach na dysku. Szablon `hotfix` lezy TYLKO w drugim projekcie: kopia ma trafic
do biezacego.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import expect

from test_builder import (
    PIATKA,
    _kroki_z_pliku,
    _odpowiedz_na_pytanie,
    _plik,
    _przejdz,
    _ustaw_fanout,
    _wezel,
    _zapisz,
    _zapisz_skill,
)
from test_wybor_ticketu import (
    NAZWA_DRUGIEGO_PROJEKTU,
    NAZWA_PROJEKTU,
    WORKFLOW,
    WORKFLOW_DRUGIEGO,
    _repozytorium,
    _runner,
    _wybor_projektu,
    _zasiej_projekt,
)

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

LIMIT_MS = 5_000
SZABLON = "hotfix"


def _tresc_szablonu() -> str:
    """Piec krokow w lancuchu; komentarz wykrywa przepisanie pliku przez serializator."""
    kroki = "".join(
        f"  {s}: {{skill: {s}" + (f", needs: [{PIATKA[i - 1]}]" if i else "") + "}\n"
        for i, s in enumerate(PIATKA))
    return f"# szablon zespolu, nie ruszac\nname: {SZABLON}\nsteps:\n{kroki}"


def _workflowy(repo: Path) -> dict[str, bytes]:
    """Wszystkie pliki workflow repozytorium z zawartoscia."""
    return {p.name: p.read_bytes() for p in (repo / ".cockpit" / "workflows").iterdir()}


@pytest.fixture
def ekran(adres_kokpitu, token_runnera, tmp_path, request):
    """Dwa projekty ze skillami (szablon `hotfix` w drugim), runner i zalogowana strona."""
    repo = _repozytorium(tmp_path / "projekt", WORKFLOW)
    repo_drugie = _repozytorium(tmp_path / "drugi-projekt", WORKFLOW_DRUGIEGO)
    for r in (repo, repo_drugie):
        for skill in PIATKA:
            _zapisz_skill(r, skill)
    _plik(repo_drugie, SZABLON).write_text(_tresc_szablonu(), encoding="utf-8")
    projekt = _zasiej_projekt(repo, NAZWA_PROJEKTU)
    _zasiej_projekt(repo_drugie, NAZWA_DRUGIEGO_PROJEKTU)
    with _runner(adres_kokpitu, token_runnera, tmp_path / "runner", (repo, repo_drugie)):
        page = request.getfixturevalue("zalogowana_strona")
        page.set_viewport_size({"width": 1600, "height": 1000})
        yield SimpleNamespace(
            page=page, adres=adres_kokpitu, projekt=projekt, repo=repo, repo_drugie=repo_drugie)


def _wejdz_do_buildera(e) -> None:
    """Dwa projekty: zaden nie wybiera sie sam, a wybor nie przezywa `goto`."""
    e.page.goto(f"{e.adres}/builder")
    _wybor_projektu(e.page).select_option(label=NAZWA_PROJEKTU, timeout=LIMIT_MS)


def _odswiez_szablony(page) -> None:
    with page.expect_response("**/api/katalog/odswiez", timeout=LIMIT_MS * 2) as odpowiedz:
        page.get_by_role("button", name="Odśwież szablony", exact=True).click(timeout=LIMIT_MS)
    assert odpowiedz.value.status == 200, odpowiedz.value.text()


def _ekran_wyboru(e) -> None:
    _wejdz_do_buildera(e)
    _odswiez_szablony(e.page)


def _naglowek(page, nazwa: str):
    return page.get_by_role("heading", name=nazwa, exact=True, level=2)


def _szablon(page, nazwa: str = SZABLON):
    return page.get_by_role("article", name=nazwa, exact=True)


def _uzyj_szablonu(page) -> None:
    _szablon(page).get_by_role("button", name="Użyj szablonu", exact=True).click(timeout=LIMIT_MS)


def _wezly(page):
    return page.locator(".react-flow__node")


def _nowy_workflow(page) -> None:
    page.get_by_role("button", name="Nowy workflow", exact=True).click(timeout=LIMIT_MS)


def _otworz_istniejacy(e) -> None:
    """Otwarcie pliku dzisiejsza droga: nazwa i "Otwórz" (pusta kanwa zostaje dzialajaca)."""
    _wejdz_do_buildera(e)
    e.page.get_by_label("Nazwa workflow").fill(WORKFLOW)
    e.page.get_by_role("button", name="Otwórz", exact=True).click()
    expect(e.page.get_by_test_id("wezel-sprawdz")).to_be_visible(timeout=LIMIT_MS)


# --------------------------------------------------------------------------- kryteria

def test_szablony_z_liczba_krokow_stoja_na_ekranie_przed_pusta_kanwa(ekran):
    page = ekran.page

    _ekran_wyboru(ekran)

    szablon = _szablon(page)
    expect(szablon.get_by_text("Kroki: 5", exact=True)).to_be_visible(timeout=LIMIT_MS)
    pusta = _naglowek(page, "Pusta kanwa")
    expect(pusta).to_be_visible()
    # 4 = Node.DOCUMENT_POSITION_FOLLOWING: naglowek pustej kanwy stoi w DOM po kafelku
    assert szablon.evaluate(
        "(kafelek, naglowek) => kafelek.compareDocumentPosition(naglowek) & 4",
        pusta.element_handle(timeout=LIMIT_MS)) == 4


def test_uzycie_szablonu_otwiera_piec_krokow_w_nowym_pliku_a_szablon_zostaje_bajt_w_bajt(ekran):
    page = ekran.page
    szablony_przed = _workflowy(ekran.repo_drugie)
    przed = _workflowy(ekran.repo)
    _ekran_wyboru(ekran)

    _uzyj_szablonu(page)

    expect(_wezly(page)).to_have_count(5, timeout=LIMIT_MS)
    assert set(_workflowy(ekran.repo)) == set(przed) | {f"{SZABLON}-kopia.yaml"}
    assert _kroki_z_pliku(_plik(ekran.repo, f"{SZABLON}-kopia")) == _kroki_z_pliku(
        _plik(ekran.repo_drugie, SZABLON))
    assert _workflowy(ekran.repo_drugie) == szablony_przed


def test_zapis_zmian_w_kopii_zmienia_plik_kopii_a_nie_szablon(ekran):
    page = ekran.page
    szablony_przed = _workflowy(ekran.repo_drugie)
    _ekran_wyboru(ekran)
    _uzyj_szablonu(page)
    expect(_wezel(page, "planista")).to_be_visible(timeout=LIMIT_MS)
    kopia = _plik(ekran.repo, f"{SZABLON}-kopia")
    kopia_przed = kopia.read_bytes()

    _ustaw_fanout(page, "planista", 3)
    _zapisz(page)

    assert kopia.read_bytes() != kopia_przed
    assert _kroki_z_pliku(kopia)["planista"]["fanout"] == 3
    assert _workflowy(ekran.repo_drugie) == szablony_przed


def test_duplikat_workflow_z_innego_projektu_powstaje_w_projekcie_biezacym(ekran):
    page = ekran.page
    zrodlo_przed = _workflowy(ekran.repo_drugie)
    przed = _workflowy(ekran.repo)
    assert f"{WORKFLOW_DRUGIEGO}.yaml" not in przed
    _wejdz_do_buildera(ekran)

    page.get_by_label("Źródło kopii").select_option(
        label=NAZWA_DRUGIEGO_PROJEKTU, timeout=LIMIT_MS)
    page.get_by_label("Workflow do skopiowania").select_option(
        label=WORKFLOW_DRUGIEGO, timeout=LIMIT_MS)
    page.get_by_role("button", name="Duplikuj", exact=True).click(timeout=LIMIT_MS)

    expect(page.get_by_test_id("wezel-sprawdz")).to_be_visible(timeout=LIMIT_MS)
    kopia = f"{WORKFLOW_DRUGIEGO}-kopia"
    assert set(_workflowy(ekran.repo)) == set(przed) | {f"{kopia}.yaml"}
    assert _kroki_z_pliku(_plik(ekran.repo, kopia)) == _kroki_z_pliku(
        _plik(ekran.repo_drugie, WORKFLOW_DRUGIEGO))
    assert _workflowy(ekran.repo_drugie) == zrodlo_przed


def test_druga_kopia_tego_samego_szablonu_nie_nadpisuje_pierwszej(ekran):
    page = ekran.page
    _ekran_wyboru(ekran)
    _uzyj_szablonu(page)
    expect(_wezly(page)).to_have_count(5, timeout=LIMIT_MS)
    pierwsza = _plik(ekran.repo, f"{SZABLON}-kopia")
    # bez tej zmiany nadpisanie dawaloby te same bajty i nikt by go nie zauwazyl
    pierwsza.write_bytes(pierwsza.read_bytes() + b"# poprawka czlowieka\n")
    po_poprawce = pierwsza.read_bytes()

    page.get_by_role("button", name="Inny workflow", exact=True).click()
    _uzyj_szablonu(page)

    expect(_wezly(page)).to_have_count(5, timeout=LIMIT_MS)
    assert _kroki_z_pliku(_plik(ekran.repo, f"{SZABLON}-kopia-2")) == _kroki_z_pliku(
        _plik(ekran.repo_drugie, SZABLON))
    assert pierwsza.read_bytes() == po_poprawce


def test_spozniona_kopia_szablonu_nie_zastepuje_otwartego_w_miedzyczasie_workflow(ekran):
    page = ekran.page
    plik = _plik(ekran.repo, WORKFLOW)
    plik.write_text(f"name: {WORKFLOW}\nsteps:\n  plan: {{skill: planista}}\n", encoding="utf-8")
    _ekran_wyboru(ekran)
    wstrzymane = []
    page.route("**/api/workflow-import?*", lambda route: wstrzymane.append(route))
    with page.expect_request("**/api/workflow-import?*", timeout=LIMIT_MS):
        _uzyj_szablonu(page)
    page.get_by_label("Nazwa workflow").fill(WORKFLOW)
    page.get_by_role("button", name="Otwórz", exact=True).click(timeout=LIMIT_MS)
    expect(_wezel(page, "plan")).to_be_visible(timeout=LIMIT_MS)
    _ustaw_fanout(page, "plan", 3)

    assert len(wstrzymane) == 1
    with page.expect_event(
            "requestfinished", lambda r: "/api/workflow-import?" in r.url, timeout=LIMIT_MS):
        wstrzymane[0].continue_()
    assert _plik(ekran.repo, f"{SZABLON}-kopia").exists()    # spozniona odpowiedz to sukces
    page.wait_for_timeout(500)    # czas dla interfejsu na (niepozadana) podmiane edytora

    expect(_wezel(page, "plan")).to_be_visible(timeout=LIMIT_MS)
    expect(_wezly(page)).to_have_count(1, timeout=LIMIT_MS)
    _zapisz(page)
    assert _kroki_z_pliku(plik)["plan"]["fanout"] == 3


# --------------------------------------------------------------------- wejscie z Workflowow

def test_przycisk_nowy_workflow_prowadzi_na_ekran_wyboru_takze_po_otwarciu_innego(ekran):
    page = ekran.page
    _otworz_istniejacy(ekran)
    _przejdz(page, "Workflowy")

    _nowy_workflow(page)

    expect(page).to_have_url(f"{ekran.adres}/builder", timeout=LIMIT_MS)
    expect(_naglowek(page, "Szablony")).to_be_visible(timeout=LIMIT_MS)
    expect(_naglowek(page, "Pusta kanwa")).to_be_visible()
    expect(page.get_by_test_id("kanwa")).to_have_count(0)


def test_odmowa_porzucenia_zmian_przy_nowym_workflow_zostawia_zmiane(ekran):
    page = ekran.page
    _plik(ekran.repo, WORKFLOW).write_text(
        f"name: {WORKFLOW}\nsteps:\n  plan: {{skill: planista}}\n", encoding="utf-8")
    _wejdz_do_buildera(ekran)
    page.get_by_label("Nazwa workflow").fill(WORKFLOW)
    page.get_by_role("button", name="Otwórz", exact=True).click()
    expect(_wezel(page, "plan")).to_be_visible(timeout=LIMIT_MS)
    _ustaw_fanout(page, "plan", 3)
    _przejdz(page, "Workflowy")
    pytania = _odpowiedz_na_pytanie(page, przyjmij=False)

    _nowy_workflow(page)

    assert pytania == ["Porzucić niezapisane zmiany?"]
    _przejdz(page, "Builder")
    _zapisz(page)
    assert _kroki_z_pliku(_plik(ekran.repo, WORKFLOW))["plan"]["fanout"] == 3
