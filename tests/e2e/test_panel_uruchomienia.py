"""Panel uruchomienia na ekranie Workflowy (HAR-323): co sie stanie po kliknieciu "Uruchom".

Kokpit i runner to prawdziwe procesy, workflow i skille to pliki w repozytorium projektu, liczby
liczy produkcyjny odczyt presetow. Silnik i dostawca ticketow to atrapy z test_wybor_ticketu.

Kontrakt z frontem:
- liczby leza w `section` o nazwie "Co sie stanie", kazdy wiersz to `dt` z nazwa i `dd` z wartoscia;
- przycisk "Uruchom N agentow" tylko wtedy, gdy klik uruchomi wybrany workflow i liczby sa znane.
"""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from playwright.sync_api import expect

from procesy import uruchom_i_zbierz
from test_wybor_ticketu import (
    LIMIT_SONDY_MS,
    NAZWA_DRUGIEGO_PROJEKTU,
    NAZWA_PROJEKTU,
    TICKET,
    _git,
    _liczba_runow,
    _polecenie_runu,
    _pole_identyfikatora,
    _poczekaj_na_zadanie,
    _przycisk_uruchom,
    _runner,
    _uruchomiony_run,
    _wybor_projektu,
    _wpisz_identyfikator,
    _wstrzymaj,
    _zapytaj_baze,
    _zasiej_projekt,
)

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

LIMIT_MS = 5_000
# tylko przycisk panelu z liczba; kafelek "Uruchom workflow jeden-agent" nie pasuje
PRZYCISK_Z_LICZBA = re.compile(r"^Uruchom (co najmniej )?\d+ agent")

# kazdy workflow ma inne liczby, wiec panel z liczbami na stale albo z cudzymi oblewa
A = "implementacja"     # pominiety `testy`: brak capability test_full
B = "przeglad"
Z_LISTY = "z-listy"
BEZ_LISTY = "bez-listy"
JEDEN = "jeden-agent"
SAMA_LISTA = "sama-lista"   # zadnego agenta poza krokiem z listy
WORKFLOWY = {
    A: "  plan: {skill: autor, fanout: 3, approval: true}\n"
       "  testy: {system: check, capability: test_full, needs: [plan]}\n"
       "  kod: {skill: autor, needs: [plan], fanout: 2}\n"
       "  szlif: {skill: autor, needs: [kod], optional: true}\n"
       "  odbior: {skill: autor, needs: [kod], approval: true}\n",
    B: "  czytaj: {skill: autor, fanout: 4}\n"
       "  opisz: {skill: autor, needs: [czytaj]}\n"
       "  x: {system: check, capability: lint}\n"
       "  y: {system: check, capability: e2e}\n"
       "  z: {system: check, capability: security}\n",
    Z_LISTY: "  plan: {skill: listopis}\n"
             '  pozycje: {skill: autor, needs: [plan], foreach: "plan.json#x"}\n'
             "  drugi: {skill: autor, needs: [plan], fanout: 2}\n",
    BEZ_LISTY: "  a: {skill: listopis-wdrozen}\n"
               '  c: {skill: autor, needs: [a], foreach: "plan.json#x"}\n'
               "  d: {skill: autor, needs: [c]}\n",
    JEDEN: "  sam: {skill: autor}\n",
    SAMA_LISTA: "  diff: {system: diff}\n"
                "  mutanty: {system: check, capability: mutate_diff, needs: [diff]}\n"
                '  zabij: {skill: autor, needs: [mutanty], foreach: "mutanty.json#przezyle"}\n',
}
SKILLE = {
    "autor": "",
    "listopis": "produces: [plan.json]\n",
    "listopis-wdrozen": "produces: [plan.json]\nneeds: [deploy]\n",
}

# (kroki, procesy, pominiete, zatwierdzenia) presetu standardowego
LICZBY_A = (4, 7, 1, 2)
LICZBY_B = (2, 5, 3, 0)
ZDANIE_O_ZRODLE = ("Liczby z zapisanego pliku; run startuje z ostatniego commita, "
                   "więc niezacommitowane zmiany workflow nie wejdą.")
ZALEZY_OD_LISTY = "Uruchom agentów (liczba zależy od listy)"
ETYKIETY = ("kroków do wykonania", "procesów agentów", "kroki pominięte", "zatwierdzenia")
POMINIETE_A = "Pominięte: testy — brak capability test_full"


# --------------------------------------------------------------------------- przygotowanie

def _odswiez_katalog(adres: str, dane_wlasciciela: tuple[str, str]) -> None:
    """Rejestr skilli panelu idzie z katalogu w bazie: odswiezamy go osobna sesja."""
    email, haslo = dane_wlasciciela
    with httpx.Client(base_url=adres, timeout=30) as klient:
        logowanie = klient.post("/api/konto/logowanie", json={"email": email, "haslo": haslo})
        assert logowanie.status_code == 200, logowanie.text
        odp = klient.post("/api/katalog/odswiez",
                          headers={"X-CSRF-Token": logowanie.json()["csrf"]})
        assert odp.status_code == 200, odp.text


def _repo(katalog: Path) -> Path:
    for nazwa, pola in SKILLE.items():
        plik = katalog / ".cockpit" / "skills" / nazwa / "SKILL.md"
        plik.parent.mkdir(parents=True)
        plik.write_text(
            f"---\nid: {nazwa}\nname: {nazwa}\nrole: author\n{pola}---\nBrief.\n", encoding="utf-8")
    (katalog / ".cockpit" / "workflows").mkdir()
    (katalog / ".cockpit" / "project.yaml").write_text(
        "capabilities:\n  smoke: git --version\n  mutate_diff: git --version\n")
    for nazwa, kroki in WORKFLOWY.items():
        (katalog / ".cockpit" / "workflows" / f"{nazwa}.yaml").write_text(
            f"name: {nazwa}\nsteps:\n{kroki}", encoding="utf-8")
    _git(katalog, "init", "-q")
    _git(katalog, "add", ".")
    _git(katalog, "commit", "-q", "-m", "start")
    return katalog


@pytest.fixture
def panel(zalogowana_strona, adres_kokpitu, token_runnera, dane_wlasciciela, tmp_path):
    repo = _repo(tmp_path / "projekt")
    # w zakresie runnera od startu; projektem w bazie zostaje dopiero, gdy test go zasieje.
    # Ta sama nazwa workflow co A, ale jeden krok zamiast pieciu.
    drugie = _repo(tmp_path / "drugi-projekt")
    (drugie / ".cockpit" / "workflows" / f"{A}.yaml").write_text(
        f"name: {A}\nsteps:\n{WORKFLOWY[JEDEN]}", encoding="utf-8")
    projekt = _zasiej_projekt(repo, NAZWA_PROJEKTU)
    page = zalogowana_strona
    page.set_viewport_size({"width": 1360, "height": 900})
    with _runner(adres_kokpitu, token_runnera, tmp_path / "runner", [repo, drugie]) as polecenia:
        _odswiez_katalog(adres_kokpitu, dane_wlasciciela)
        page.reload()
        yield SimpleNamespace(
            page=page, adres=adres_kokpitu, projekt=projekt, repo=repo, drugie=drugie,
            polecenia=polecenia)


# --------------------------------------------------------------------------- pomocnicze

def _co_sie_stanie(page):
    return page.get_by_role("region", name="Co się stanie", exact=True)


def _wartosc(page, etykieta: str):
    return _co_sie_stanie(page).locator("dt").filter(
        has_text=re.compile(rf"^\s*{etykieta}\s*$")).locator("xpath=following-sibling::dd[1]")


def _liczby_w_panelu(page, liczby: tuple) -> None:
    for etykieta, liczba in zip(ETYKIETY, liczby):
        expect(_wartosc(page, etykieta)).to_have_text(str(liczba), timeout=LIMIT_MS)


def _bez_zadnych_liczb(page) -> None:
    """Takze nie zero: brak odczytu to brak danych (measured_or_null)."""
    expect(page.locator("section[aria-label='Co się stanie'] dd").filter(
        has_text=re.compile(r"\d"))).to_have_count(0)
    expect(page.get_by_role("button", name=PRZYCISK_Z_LICZBA)).to_have_count(0)
    expect(_przycisk(page, "Uruchom")).to_be_visible()
    expect(page.get_by_text(ZDANIE_O_ZRODLE)).to_have_count(0)    # nie ma liczb, nie ma opisu liczb


def _przycisk(page, nazwa: str):
    return page.get_by_role("button", name=nazwa, exact=True)


def _wybierz(page, workflow: str) -> None:
    page.get_by_role("combobox", name="Workflow", exact=True).select_option(
        value=workflow, timeout=LIMIT_MS)


def _wybierz_z_ticketem(page, workflow: str) -> None:
    _wpisz_identyfikator(page, TICKET)
    _wybierz(page, workflow)


def _adres_presetow(workflow: str) -> str:
    return f"**/api/workflows/{workflow}/presets*"


def _standardowy(panel, workflow: str) -> dict:
    odp = panel.page.context.request.get(
        f"{panel.adres}/api/workflows/{workflow}/presets?project={panel.projekt}", timeout=LIMIT_MS)
    assert odp.status == 200, odp.text()
    return next(p for p in odp.json()["presety"] if p["preset"] == "standardowy")


def _czy_bez_pola_galezi(page) -> None:
    expect(page.get_by_label(re.compile("gałąź", re.I))).to_have_count(0)
    expect(page.get_by_text(re.compile("gałąź", re.I))).to_have_count(0)


# --------------------------------------------------------- kryterium 1: liczby z API

def test_panel_pokazuje_dla_kazdego_workflow_liczby_i_pominiete_kroki_takie_jak_w_api(panel):
    page = panel.page
    _wybierz_z_ticketem(page, A)

    for workflow, liczby in ((A, LICZBY_A), (B, LICZBY_B)):
        _wybierz(page, workflow)
        api = _standardowy(panel, workflow)
        assert (api["kroki"], api["procesy"], len(api["pominiete"]),
                api["zatwierdzenia"]) == liczby

        _liczby_w_panelu(page, liczby)
        for p in api["pominiete"]:
            expect(page.get_by_text(f"Pominięte: {p['krok']} — {p['powod']}")).to_be_visible()
        expect(page.get_by_text(re.compile("^Pominięte: "))).to_have_count(liczby[2])
        expect(_przycisk(page, f"Uruchom {liczby[1]} agentów")).to_be_enabled()

    expect(page.get_by_text(POMINIETE_A)).to_have_count(0)    # po B nic nie zostaje z A


def test_na_komputerze_panel_ma_naglowek_z_nazwa_workflow_i_stoi_na_prawo_od_kafelkow(panel):
    page = panel.page
    _wybierz_z_ticketem(page, A)

    expect(page.get_by_role("heading", name=f"Uruchomienie: {A}", exact=True)).to_be_visible(
        timeout=LIMIT_MS)
    expect(page.get_by_text("Sprawdź, zanim ruszy.", exact=True)).to_be_visible()
    _liczby_w_panelu(page, LICZBY_A)
    ramka = _co_sie_stanie(page).bounding_box()
    lista = page.get_by_role("region", name="Lista workflow", exact=True).bounding_box()
    assert ramka["x"] >= lista["x"] + lista["width"]
    assert ramka["width"] <= 340 - 2 * 24    # panel 340 px z odstepem 24 px


def test_jeden_proces_daje_przycisk_uruchom_1_agenta(panel):
    page = panel.page

    _wybierz_z_ticketem(page, JEDEN)

    expect(_przycisk(page, "Uruchom 1 agenta")).to_be_enabled(timeout=LIMIT_MS)


def test_workflow_ktory_nie_uruchomi_zadnego_agenta_pokazuje_zero_ostrzezenie_i_samo_uruchom(panel):
    page = panel.page

    _wybierz_z_ticketem(page, BEZ_LISTY)

    _liczby_w_panelu(page, (0, 0, 2, 0))
    ostrzezenia = _standardowy(panel, BEZ_LISTY)["ostrzezenia"]
    assert ostrzezenia
    for ostrzezenie in ostrzezenia:
        expect(page.get_by_text(ostrzezenie)).to_be_visible()
    assert _standardowy(panel, BEZ_LISTY)["foreach"] == []
    expect(_przycisk(page, "Uruchom")).to_be_visible()
    expect(page.get_by_role("button", name=PRZYCISK_Z_LICZBA)).to_have_count(0)


def test_gdy_ruszyc_moga_tylko_agenci_z_listy_panel_i_przycisk_mowia_ze_liczba_zalezy_od_listy(
    panel,
):
    page = panel.page

    _wybierz_z_ticketem(page, SAMA_LISTA)

    api = _standardowy(panel, SAMA_LISTA)
    assert (api["procesy"], api["foreach"]) == (0, ["zabij"])
    expect(_wartosc(page, "procesów agentów")).to_have_text(
        "liczba zależy od listy", timeout=LIMIT_MS)
    expect(_przycisk(page, ZALEZY_OD_LISTY)).to_be_enabled()
    expect(_przycisk(page, "Uruchom")).to_have_count(0)


def test_panel_uprzedza_ze_liczby_pochodza_z_pliku_a_run_startuje_z_ostatniego_commita(panel):
    page = panel.page
    sciezka = f".cockpit/workflows/{JEDEN}.yaml"
    (panel.repo / sciezka).write_text(
        f"name: {JEDEN}\nsteps:\n  sam: {{skill: autor, fanout: 3}}\n", encoding="utf-8")

    _wybierz_z_ticketem(page, JEDEN)

    # panel i API licza z kopii roboczej, a w commicie, z ktorego ruszy run, jest jeden agent
    assert _standardowy(panel, JEDEN)["procesy"] == 3
    z_commita = uruchom_i_zbierz(["git", "-C", str(panel.repo), "show", f"HEAD:{sciezka}"],
                                 capture_output=True, text=True, timeout=30)
    assert z_commita.returncode == 0, z_commita.stderr
    assert WORKFLOWY[JEDEN] in z_commita.stdout and "fanout" not in z_commita.stdout
    expect(_wartosc(page, "procesów agentów")).to_have_text("3", timeout=LIMIT_MS)
    expect(_przycisk(page, "Uruchom 3 agentów")).to_be_enabled()
    zdanie = _co_sie_stanie(page).get_by_text(ZDANIE_O_ZRODLE, exact=True)
    expect(zdanie).to_be_visible()
    expect(_co_sie_stanie(page).locator("dd").get_by_text(ZDANIE_O_ZRODLE)).to_have_count(0)

    page.set_viewport_size({"width": 390, "height": 844})

    expect(zdanie).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth") <= 390


def test_przy_krokach_z_listy_panel_i_przycisk_mowia_co_najmniej(panel):
    page = panel.page

    _wybierz_z_ticketem(page, Z_LISTY)

    expect(_wartosc(page, "procesów agentów")).to_have_text("co najmniej 3", timeout=LIMIT_MS)
    expect(_przycisk(page, "Uruchom co najmniej 3 agentów")).to_be_enabled()
    expect(_przycisk(page, "Uruchom 3 agentów")).to_have_count(0)


@pytest.mark.parametrize("status", [409, 422, 500])
def test_nieudany_odczyt_presetow_to_brak_danych_z_powodem_a_nie_zero(panel, status):
    page = panel.page
    powod = "odczyt presetów odmówiony"
    page.route(_adres_presetow(B), lambda r: r.fulfill(status=status, json={"detail": powod}))
    _wybierz_z_ticketem(page, A)
    _liczby_w_panelu(page, LICZBY_A)

    _wybierz(page, B)

    expect(page.get_by_text(f"brak danych: {powod}")).to_be_visible(timeout=LIMIT_MS)
    _bez_zadnych_liczb(page)


def test_zerwane_polaczenie_przy_odczycie_presetow_to_brak_danych_bez_liczb(panel):
    page = panel.page
    page.route(_adres_presetow(A), lambda r: r.abort())

    _wybierz_z_ticketem(page, A)

    expect(page.get_by_text(re.compile(r"brak danych: \S"))).to_be_visible(timeout=LIMIT_MS)
    _bez_zadnych_liczb(page)


def test_w_czasie_odczytu_nie_ma_liczb_poprzedniego_workflow(panel):
    page = panel.page
    wstrzymane, pusc = _wstrzymaj(page, _adres_presetow(B))
    _wybierz_z_ticketem(page, A)
    _liczby_w_panelu(page, LICZBY_A)

    _wybierz(page, B)
    _poczekaj_na_zadanie(page, wstrzymane)

    _bez_zadnych_liczb(page)
    pusc()
    _liczby_w_panelu(page, LICZBY_B)


def test_spozniona_odpowiedz_o_innym_workflow_nie_nadpisuje_liczb_wybranego(panel):
    page = panel.page
    wstrzymane, pusc = _wstrzymaj(page, _adres_presetow(A))
    _wybierz_z_ticketem(page, A)
    _poczekaj_na_zadanie(page, wstrzymane)
    _wybierz(page, B)
    _liczby_w_panelu(page, LICZBY_B)

    pusc()
    page.wait_for_timeout(1_000)    # czas na spozniona odpowiedz

    _liczby_w_panelu(page, LICZBY_B)
    expect(_przycisk(page, f"Uruchom {LICZBY_B[1]} agentów")).to_be_visible()


def test_po_utracie_runnera_panel_traci_liczby_zamiast_pokazywac_stare(panel):
    page = panel.page
    _wybierz_z_ticketem(page, A)
    _liczby_w_panelu(page, LICZBY_A)
    odp = page.context.request.get(f"{panel.adres}/api/runners", timeout=LIMIT_MS)
    assert odp.status == 200, odp.text()
    runnery = [{**r, "online": False} for r in odp.json()]
    assert runnery    # pusta lista to "brak runnera", nie "offline"

    page.route("**/api/runners", lambda r: r.fulfill(json=runnery))

    expect(page.get_by_text(re.compile(r"brak danych: \S"))).to_be_visible(
        timeout=LIMIT_SONDY_MS)
    _bez_zadnych_liczb(page)
    expect(_przycisk_uruchom(page)).to_be_disabled()


def test_spozniona_odpowiedz_o_innym_projekcie_nie_nadpisuje_liczb_wybranego(panel):
    page = panel.page
    drugi = _zasiej_projekt(panel.drugie, NAZWA_DRUGIEGO_PROJEKTU)
    page.reload()
    _wybor_projektu(page).select_option(value=panel.projekt, timeout=LIMIT_MS)
    wstrzymane, pusc = _wstrzymaj(
        page, re.compile(rf"/api/workflows/{A}/presets\?.*{panel.projekt}"))
    _wybierz_z_ticketem(page, A)
    _poczekaj_na_zadanie(page, wstrzymane)
    _wybor_projektu(page).select_option(value=drugi)
    _wybierz_z_ticketem(page, A)
    _liczby_w_panelu(page, (1, 1, 0, 0))

    pusc()
    page.wait_for_timeout(1_000)    # czas na spozniona odpowiedz

    _liczby_w_panelu(page, (1, 1, 0, 0))
    expect(_przycisk(page, "Uruchom 1 agenta")).to_be_visible()


# ------------------------------------------------------- kryterium 2: start z panelu

def test_start_z_panelu_tworzy_run_z_wybranym_ticketem_w_presecie_ktorego_liczby_widac(panel):
    page = panel.page
    przed = _liczba_runow()
    _wybierz_z_ticketem(page, A)
    przycisk = _przycisk(page, f"Uruchom {LICZBY_A[1]} agentów")
    expect(przycisk).to_be_enabled(timeout=LIMIT_MS)

    with page.expect_request(
        lambda z: z.method == "POST" and z.url.endswith("/api/runs"), timeout=LIMIT_MS
    ) as zadanie:
        przycisk.click()

    # API domyslnie bierze `standardowy`, wiec brak pola we froncie widac tylko w zadaniu
    assert zadanie.value.post_data_json["preset"] == "standardowy"
    run_id = _uruchomiony_run(page)
    assert _liczba_runow() == przed + 1
    assert _zapytaj_baze(
        "SELECT workflow, project_id, ticket_id, preset FROM run WHERE id = :id",
        {"id": run_id}) == [(A, panel.projekt, TICKET, "standardowy")]
    assert _polecenie_runu(panel.polecenia, run_id)["ticket"] == {
        "projekt": panel.projekt, "id": TICKET}


def test_start_bez_ticketu_nie_obiecuje_agentow_i_nie_wysyla_presetu(panel):
    page = panel.page
    # ten sam ekran z ticketem obiecuje agentow: dopiero wyczyszczenie go zmienia przycisk
    _wybierz_z_ticketem(page, A)
    expect(_przycisk(page, f"Uruchom {LICZBY_A[1]} agentów")).to_be_visible(timeout=LIMIT_MS)
    _pole_identyfikatora(page).fill("")

    with page.expect_request(
        lambda z: z.method == "POST" and z.url.endswith("/api/runs"), timeout=LIMIT_MS
    ) as zadanie:
        _przycisk(page, "Uruchom").click()    # sam napis: bez obietnicy agentow

    cialo = zadanie.value.post_data_json
    assert cialo["workflow"] == "szkielet"
    assert "preset" not in cialo


# ------------------------------------------------------------- uklad: telefon, dodatki

def test_panel_nie_ma_pola_galaz_ani_skrzynki_nowych_ticketow(panel):
    page = panel.page
    _wybierz_z_ticketem(page, A)
    _liczby_w_panelu(page, LICZBY_A)    # najpierw dowod, ze panel juz stoi

    _czy_bez_pola_galezi(page)
    expect(page.get_by_text("Nowe tickety")).to_have_count(0)


def test_na_telefonie_zostaje_sam_panel_uruchomienia_z_duzym_przyciskiem(panel):
    page = panel.page
    kafelek = page.get_by_role("article", name=f"Workflow {A}", exact=True)
    expect(kafelek).to_be_visible(timeout=LIMIT_MS)

    page.set_viewport_size({"width": 390, "height": 844})

    expect(kafelek).to_be_hidden()
    expect(page.get_by_role("heading", name="Uruchom", exact=True, level=1)).to_be_visible()
    _wybierz_z_ticketem(page, A)
    expect(_co_sie_stanie(page)).to_be_visible(timeout=LIMIT_MS)
    przycisk = _przycisk(page, f"Uruchom {LICZBY_A[1]} agentów")
    expect(przycisk).to_be_visible(timeout=LIMIT_MS)
    assert przycisk.bounding_box()["height"] >= 52
    assert _co_sie_stanie(page).bounding_box()["width"] > 340 - 2 * 24    # szerzej niz na komputerze
    expect(page.get_by_label("Identyfikator ticketu")).to_have_count(1)    # jeden formularz
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    _czy_bez_pola_galezi(page)


def test_na_waskim_ekranie_przyciski_kafelka_mieszcza_sie_w_kafelku(panel):
    page = panel.page
    kafelek = page.get_by_role("article", name=f"Workflow {A}", exact=True)
    expect(kafelek).to_be_visible(timeout=LIMIT_MS)

    page.set_viewport_size({"width": 768, "height": 900})

    ramka = kafelek.bounding_box()
    przyciski = [p.bounding_box() for p in kafelek.get_by_role("button").all()]
    assert przyciski
    assert all(p["x"] >= ramka["x"] - 0.5
               and p["x"] + p["width"] <= ramka["x"] + ramka["width"] + 0.5
               for p in przyciski), (ramka, przyciski)
    assert page.evaluate("document.documentElement.scrollWidth") <= 768


def test_definicje_sa_zwiniete_dopoki_ktos_ich_nie_rozwinie(panel):
    page = panel.page
    naglowek = page.locator("summary").filter(has_text=re.compile(r"^\s*Definicje\s*$"))
    odswiez = page.get_by_role("button", name="Odśwież", exact=True)
    expect(naglowek).to_be_visible(timeout=LIMIT_MS)
    expect(odswiez).to_be_hidden()

    naglowek.click()

    expect(odswiez).to_be_visible()
