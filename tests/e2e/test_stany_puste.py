"""Siedem stanow pustych w prawdziwej przegladarce (HAR-193).

Kokpit i runner to prawdziwe procesy; dostawca ticketow to atrapa z test_wybor_ticketu.

Kontrakt z frontem: kontener `data-testid="stan-pusty"` z `data-stan="<id>"`, nazwa w naglowku,
jedno zdanie w jednym `<p>`, jeden przycisk prowadzacy do istniejacego ekranu. Ladowanie i blad
pobrania nigdy nie daja stanu pustego.
"""
from __future__ import annotations

import contextlib
import re
from types import SimpleNamespace

import pytest
from playwright.sync_api import expect

from test_builder import _kroki_z_pliku, _upusc, _zapisz
from test_sekcja_skilli import LISTA_SKILLI, _odswiez_katalog, _pisz, _plik, _skill
from test_wybor_ticketu import (
    LISTA_TICKETOW,
    LISTA_WORKFLOW,
    NAZWA_PROJEKTU,
    TICKET,
    WORKFLOW,
    _poczekaj_na_zadanie,
    _przycisk_uruchom,
    _repozytorium,
    _runner,
    _uruchom,
    _uruchomiony_run,
    _wpisz_identyfikator,
    _wstrzymaj,
    _zapytaj_baze,
    _zasiej_projekt,
)

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

LIMIT_MS = 12_000      # stan runnerow odswieza sie co 5 s
GLOBALNY = "zbierz"

# id -> (nazwa, zdanie, przycisk, ekran)
STANY = {
    "brak-runnera": (
        "Zainstaluj runnera",
        "Runner uruchamia agentów na Twojej maszynie, Twoimi poświadczeniami, a bez niego kokpit"
        " nie ma czym pracować.",
        "Pobierz runnera", "/projekty"),
    "runner-offline": (
        "Runner jest offline",
        "Widzisz historię i definicje, a uruchamianie i edycja wrócą, gdy {runner} znów się połączy.",
        "Sprawdź runnery", "/projekty"),
    "zero-projektow": (
        "Podłącz pierwsze repozytorium",
        "Wskażesz katalog na swoim dysku, a my zaproponujemy komendy testów i lintera do poprawienia.",
        "Wybierz katalog", "/"),
    "zero-workflow": (
        "Zacznij od szablonu",
        "Puste płótno też jest dostępne, ale rzadko jest dobrym początkiem.",
        "Zobacz szablony", "/"),
    "zero-runow": (
        "Nic jeszcze nie uruchomione",
        "Po pierwszym uruchomieniu zobaczysz tu przebieg kroków, subagentów i moment, w którym run"
        " czeka na Twoją decyzję.",
        "Uruchom workflow", "/runy"),
    "zero-kandydatow": (
        "Brak nowych ticketów",
        "Lista ticketów tego projektu jest pusta, więc treść ticketu możesz też wkleić ręcznie,"
        " bez czekania.",
        "Zmień filtr", "/"),
    "zero-skilli": (
        "Korzystasz z rejestru globalnego",
        "Ten projekt nie ma własnych skilli, więc workflow na skillach globalnych nie zadziała u"
        " kolegi, dopóki nie skopiujesz ich do repozytorium.",
        "Skopiuj do repo", "/skille"),
}


def _stan(obszar, stan: str):
    return obszar.locator(f'[data-testid="stan-pusty"][data-stan="{stan}"]')


def _zdanie(stan: str) -> str:
    """Zdanie z kontraktu; nazwe runnera bierzemy z bazy."""
    zdanie = STANY[stan][1]
    if "{runner}" in zdanie:
        ((nazwa,),) = _zapytaj_baze("SELECT name FROM runner")
        zdanie = zdanie.format(runner=nazwa)
    return zdanie


def _usun_runnery() -> None:
    _zapytaj_baze("DELETE FROM runner")
    assert _zapytaj_baze("SELECT count(*) FROM runner") == [(0,)]


@contextlib.contextmanager
def _sytuacja(stan: str, page, adres: str, token: str, tmp_path):
    """Doprowadza zespol (dane i procesy) do sytuacji, w ktorej nalezy sie dany stan pusty."""
    s = SimpleNamespace(page=page, adres=adres, repo=None, projekt=None,
                        dom=tmp_path / "runner" / "dom", url=adres + STANY[stan][3])
    if stan in ("brak-runnera", "runner-offline"):
        if stan == "brak-runnera":
            _usun_runnery()
        yield s
        return
    s.repo = _repozytorium(tmp_path / "projekt", WORKFLOW)
    if stan == "zero-workflow":
        (s.repo / ".cockpit" / "workflows" / f"{WORKFLOW}.yaml").unlink()
    if stan == "zero-skilli":
        _pisz(s.dom, GLOBALNY, _skill(GLOBALNY, "Zbierz notatki", "gatherer", produces=["notatki.md"]))
    if stan != "zero-projektow":
        s.projekt = _zasiej_projekt(s.repo, NAZWA_PROJEKTU)
    env = {"COCKPIT_TEST_TICKETY": "{}"} if stan == "zero-kandydatow" else {}
    with _runner(adres, token, tmp_path / "runner", (s.repo,), **env):
        yield s


@pytest.mark.parametrize("stan", list(STANY))
def test_stan_pusty_ma_nazwe_jedno_zdanie_i_jeden_przycisk_ktory_prowadzi_dalej(
    zalogowana_strona, adres_kokpitu, token_runnera, tmp_path, stan
):
    page = zalogowana_strona
    nazwa, _, przycisk, ekran = STANY[stan]
    with _sytuacja(stan, page, adres_kokpitu, token_runnera, tmp_path) as s:
        if stan == "zero-skilli":
            _odswiez_katalog(s)
        page.goto(s.url)
        obszar = page.get_by_role("region", name="Lista workflow", exact=True) if (
            stan in ("zero-projektow", "zero-workflow")) else page
        kontener = _stan(obszar, stan)

        expect(kontener).to_have_count(1, timeout=LIMIT_MS)
        expect(kontener.get_by_role("heading", name=nazwa, exact=True)).to_be_visible()
        expect(kontener.locator("p")).to_have_count(1)
        expect(kontener.locator("p")).to_have_text(_zdanie(stan))
        assert len(re.findall(r"[.!?](?=\s|$)", kontener.locator("p").inner_text())) == 1
        expect(kontener.locator("button, a, input, select")).to_have_count(1)
        expect(kontener).not_to_contain_text(re.compile("brak danych", re.IGNORECASE))
        if stan == "brak-runnera":
            # obok stanu nie ma zwyklej pustej listy
            lista = page.get_by_role("region", name="Lista projektów", exact=True)
            expect(lista).not_to_contain_text("Nie ma jeszcze projektów")
            expect(lista).not_to_contain_text(re.compile("brak danych", re.IGNORECASE))
        if stan == "zero-projektow":
            expect(obszar.get_by_test_id("stan-pusty")).to_have_count(1)
        if stan == "zero-skilli":
            # globalne kafelki zostaja obok stanu pustego
            expect(page.get_by_role("article", name=f"Skill {GLOBALNY}", exact=True)).to_be_visible()

        kontener.get_by_role("button", name=przycisk, exact=True).click()

        if stan == "zero-skilli":
            edytor = page.get_by_role("dialog", name=f"Skill {GLOBALNY}", exact=True)
            expect(edytor.get_by_role(
                "button", name="Zapisz jako lokalny w tym projekcie", exact=True)
            ).to_be_visible(timeout=LIMIT_MS)
            assert not _plik(s.repo, GLOBALNY).exists(), "przycisk otwiera edytor, niczego nie kopiuje sam"
        else:
            cel = {"brak-runnera": "/ustawienia", "runner-offline": "/ustawienia",
                   "zero-projektow": "/projekty", "zero-workflow": "/builder",
                   "zero-runow": "/", "zero-kandydatow": "/projekty"}[stan]
            assert cel != ekran
            expect(page).to_have_url(adres_kokpitu + cel, timeout=LIMIT_MS)


def test_runner_offline_to_inny_stan_niz_brak_runnera(zalogowana_strona, adres_kokpitu):
    page = zalogowana_strona

    page.goto(f"{adres_kokpitu}/projekty")
    expect(_stan(page, "runner-offline")).to_have_count(1, timeout=LIMIT_MS)
    expect(_stan(page, "brak-runnera")).to_have_count(0)

    _usun_runnery()
    page.reload()

    expect(_stan(page, "brak-runnera")).to_have_count(1, timeout=LIMIT_MS)
    expect(_stan(page, "runner-offline")).to_have_count(0)


def test_przy_runnerze_offline_niepusta_lista_projektow_zostaje_a_pusta_daje_stan_pusty(
    zalogowana_strona, adres_kokpitu, tmp_path
):
    page = zalogowana_strona
    projekt = _zasiej_projekt(tmp_path / "sklep", "sklep")
    page.goto(f"{adres_kokpitu}/projekty")
    lista = page.get_by_role("region", name="Lista projektów", exact=True)
    expect(lista.get_by_role("listitem")).to_contain_text("sklep", timeout=LIMIT_MS)
    # pasek dowodzi, ze front wie juz o runnerze offline
    page.get_by_test_id("pasek-boczny").get_by_role("button", name="Workflowy", exact=True).click()
    expect(page.get_by_text("Runner offline — tryb tylko do odczytu")).to_be_visible(timeout=LIMIT_MS)
    page.get_by_test_id("pasek-boczny").get_by_role("button", name="Projekty", exact=True).click()
    expect(lista.get_by_role("listitem")).to_contain_text("sklep", timeout=LIMIT_MS)
    expect(_stan(lista, "runner-offline")).to_have_count(0)

    _zapytaj_baze("DELETE FROM project WHERE id = :id", {"id": projekt})
    page.reload()

    expect(_stan(lista, "runner-offline")).to_have_count(1, timeout=LIMIT_MS)


@pytest.mark.parametrize(("stan", "lista", "status"), [
    ("brak-runnera", "**/api/runners", 500),
    ("runner-offline", "**/api/runners", 500),
    ("zero-projektow", "**/api/projects", 500),
    ("zero-workflow", LISTA_WORKFLOW, 500),
    ("zero-runow", "**/api/runs", 500),
    ("zero-kandydatow", LISTA_TICKETOW, 500),
    ("zero-kandydatow", LISTA_TICKETOW, 409),
    ("zero-skilli", LISTA_SKILLI, 500),
], ids=["brak-runnera", "runner-offline", "zero-projektow", "zero-workflow", "zero-runow",
        "zero-kandydatow", "zero-kandydatow-odmowa_dostawcy", "zero-skilli"])
def test_w_trakcie_ladowania_i_po_bledzie_pobrania_nie_ma_stanu_pustego(
    zalogowana_strona, adres_kokpitu, token_runnera, tmp_path, stan, lista, status
):
    page = zalogowana_strona
    with _sytuacja(stan, page, adres_kokpitu, token_runnera, tmp_path) as s:
        if stan == "zero-skilli":
            _odswiez_katalog(s)
        wstrzymane, puszczone = [], []

        def awaria(route):
            route.fulfill(status=status, json={"detail": "awaria"})

        page.route(lista, lambda r: awaria(r) if puszczone else wstrzymane.append(r))
        page.goto(s.url)
        _poczekaj_na_zadanie(page, wstrzymane)
        page.wait_for_timeout(1_000)    # czas na pozostale odpowiedzi ekranu
        expect(page.get_by_test_id("stan-pusty")).to_have_count(0)

        puszczone.append(True)
        for route in wstrzymane:
            awaria(route)
        page.wait_for_timeout(1_000)    # czas na obsluge porazki
        expect(page.get_by_test_id("stan-pusty")).to_have_count(0)

        # ten sam ekran po udanym pobraniu ma stan pusty: brak wyzej wynikal z awarii
        page.unroute(lista)
        page.goto(s.url)
        expect(_stan(page, stan).first).to_be_visible(timeout=LIMIT_MS)


def test_przed_odswiezeniem_katalogu_nie_wiadomo_czy_projekt_ma_wlasne_skille(
    zalogowana_strona, adres_kokpitu, token_runnera, tmp_path
):
    page = zalogowana_strona
    with _sytuacja("zero-skilli", page, adres_kokpitu, token_runnera, tmp_path) as s:
        page.goto(s.url)
        expect(page.get_by_role("region", name="Biblioteka skilli", exact=True)).to_contain_text(
            re.compile("skill", re.IGNORECASE), timeout=LIMIT_MS)
        page.wait_for_load_state("networkidle")
        expect(page.get_by_test_id("stan-pusty")).to_have_count(0)

        _odswiez_katalog(s)
        page.reload()

        expect(_stan(page, "zero-skilli")).to_have_count(1, timeout=LIMIT_MS)


@pytest.mark.parametrize("wlasny", ["implementuj", GLOBALNY], ids=["lokalny", "nadpisany"])
def test_projekt_z_wlasnym_skillem_nie_ma_stanu_o_rejestrze_globalnym(
    zalogowana_strona, adres_kokpitu, token_runnera, tmp_path, wlasny
):
    page = zalogowana_strona
    with _sytuacja("zero-skilli", page, adres_kokpitu, token_runnera, tmp_path) as s:
        plik = _pisz(s.repo, wlasny, _skill(wlasny, "Wlasny", "gatherer", produces=["notatki.md"]))
        _odswiez_katalog(s)
        page.goto(s.url)
        expect(page.get_by_role("article", name=f"Skill {wlasny}", exact=True)).to_be_visible(
            timeout=LIMIT_MS)
        expect(page.get_by_test_id("stan-pusty")).to_have_count(0)

        plik.unlink()
        _odswiez_katalog(s)
        page.reload()

        expect(_stan(page, "zero-skilli")).to_have_count(1, timeout=LIMIT_MS)


def test_zepsuty_skill_globalny_stojacy_przed_poprawnym_nie_trafia_do_kopiowania_do_repo(
    zalogowana_strona, adres_kokpitu, token_runnera, tmp_path
):
    page = zalogowana_strona
    zepsuty = "aaa-zepsuty"
    with _sytuacja("zero-skilli", page, adres_kokpitu, token_runnera, tmp_path) as s:
        _pisz(s.dom, zepsuty, _skill(zepsuty, "Zepsuty", "nie-ma-takiej-roli"))
        _odswiez_katalog(s)
        page.goto(s.url)
        # oba kafelki sa na liscie, zepsuty pierwszy
        kafelki = page.get_by_role("region", name="Biblioteka skilli", exact=True).get_by_role("article")
        expect(kafelki).to_have_count(2, timeout=LIMIT_MS)
        expect(kafelki.first).to_have_attribute("aria-label", f"Skill {zepsuty}")

        _stan(page, "zero-skilli").get_by_role("button", name=STANY["zero-skilli"][2], exact=True).click()

        edytor = page.get_by_role("dialog", name=f"Skill {GLOBALNY}", exact=True)
        expect(edytor.get_by_role(
            "button", name="Zapisz jako lokalny w tym projekcie", exact=True)
        ).to_be_visible(timeout=LIMIT_MS)


def test_po_podlaczeniu_pierwszego_repozytorium_nieudany_odczyt_projektow_nie_mowi_ze_ich_brak(
    zalogowana_strona, adres_kokpitu, token_runnera, tmp_path
):
    page = zalogowana_strona
    with _sytuacja("zero-projektow", page, adres_kokpitu, token_runnera, tmp_path) as s:
        podlaczone, nieudane = [], []

        def projekty(route):
            if route.request.method == "POST":
                podlaczone.append(True)
                route.continue_()
            elif podlaczone:
                nieudane.append(True)
                route.fulfill(status=500, json={"detail": "awaria"})
            else:
                route.continue_()

        page.route("**/api/projects", projekty)
        # okno wyboru katalogu otwiera sie na maszynie runnera: sam wybor podstawiamy
        page.route("**/api/projects/wybor-katalogu",
                   lambda r: r.fulfill(json={"wynik": "wybrano", "sciezka": str(s.repo)}))
        page.goto(s.url)
        workflowy = page.get_by_role("region", name="Lista workflow", exact=True)
        expect(_stan(workflowy, "zero-projektow")).to_have_count(1, timeout=LIMIT_MS)

        # dalej tylko pasek boczny: przeladowanie strony wyzerowaloby pamiec powloki
        pasek = page.get_by_test_id("pasek-boczny")
        pasek.get_by_role("button", name="Projekty", exact=True).click()
        page.get_by_role("button", name="Podłącz repozytorium", exact=True).click(timeout=LIMIT_MS)
        expect(page.get_by_text("Podłączono projekt")).to_be_visible(timeout=LIMIT_MS)
        assert _zapytaj_baze("SELECT path FROM project") == [(str(s.repo),)]
        # dwa ponowne odczyty: ekranu Projekty i powloki
        for _ in range(50):
            if len(nieudane) >= 2:
                break
            page.wait_for_timeout(100)
        assert len(nieudane) >= 2

        pasek.get_by_role("button", name="Workflowy", exact=True).click()
        expect(workflowy).to_be_visible()
        page.wait_for_timeout(1_000)    # czas na obsluge porazki
        expect(workflowy.get_by_test_id("stan-pusty")).to_have_count(0)


@pytest.mark.parametrize("wczesniejszy", [None, WORKFLOW],
                         ids=["pierwszy_w_projekcie", "obok_wczesniejszego"])
def test_po_zapisaniu_pierwszego_workflow_w_builderze_ekran_workflowy_nie_zacheca_juz_do_startu(
    zalogowana_strona, adres_kokpitu, token_runnera, tmp_path, wczesniejszy
):
    page = zalogowana_strona
    page.set_viewport_size({"width": 1600, "height": 1000})
    with _sytuacja("zero-workflow", page, adres_kokpitu, token_runnera, tmp_path) as s:
        _pisz(s.repo, GLOBALNY, _skill(GLOBALNY, "Zbierz notatki", "gatherer", produces=["notatki.md"]))
        _odswiez_katalog(s)
        plik = s.repo / ".cockpit" / "workflows" / "pierwszy.yaml"
        if wczesniejszy:
            plik.with_name(f"{wczesniejszy}.yaml").write_text(
                f"name: {wczesniejszy}\nsteps:\n  sprawdz: {{system: check, capability: smoke}}\n")
        page.goto(s.url)
        workflowy = page.get_by_role("region", name="Lista workflow", exact=True)
        # okno uruchomienia ma juz liste sprzed zapisu w Builderze
        page.wait_for_load_state("networkidle")
        if wczesniejszy:
            expect(workflowy.get_by_role("article", name=f"Workflow {wczesniejszy}", exact=True)
                   ).to_be_visible(timeout=LIMIT_MS)
            page.get_by_test_id("pasek-boczny").get_by_role(
                "button", name="Builder", exact=True).click()
        else:
            _stan(workflowy, "zero-workflow").get_by_role(
                "button", name=STANY["zero-workflow"][2], exact=True).click(timeout=LIMIT_MS)

        # dalej bez page.goto: przeladowanie strony ukryloby nieaktualna liste
        page.get_by_label("Nazwa workflow").fill("pierwszy")
        page.get_by_role("button", name="Otwórz", exact=True).click()
        expect(page.get_by_test_id(f"paleta-skill-{GLOBALNY}")).to_be_visible(timeout=LIMIT_MS)
        _upusc(page, GLOBALNY, (40, 40))
        assert not plik.exists()
        wstrzymane, pusc = _wstrzymaj(page, LISTA_WORKFLOW)
        _zapisz(page)
        assert set(_kroki_z_pliku(plik)) == {GLOBALNY}

        page.get_by_test_id("pasek-boczny").get_by_role(
            "button", name="Workflowy", exact=True).click()
        expect(workflowy).to_be_visible()
        expect(_stan(workflowy, "zero-workflow")).to_have_count(0)
        _poczekaj_na_zadanie(page, wstrzymane)
        pusc()
        expect(workflowy.get_by_role("article", name="Workflow pierwszy", exact=True)
               ).to_be_visible(timeout=LIMIT_MS)
        expect(_stan(workflowy, "zero-workflow")).to_have_count(0)

        workflowy.get_by_role("button", name="Uruchom workflow pierwszy", exact=True).click()
        expect(page.get_by_text("Wybrany workflow: pierwszy", exact=True)).to_be_visible()
        _wpisz_identyfikator(page, TICKET)
        # najpierw aktywny przycisk: przed odpowiedzia z lista komunikatow tez nie ma
        expect(_przycisk_uruchom(page)).to_be_enabled(timeout=LIMIT_MS)
        expect(page.get_by_text("Wybrany workflow pierwszy jest niedostępny")).to_have_count(0)
        expect(page.get_by_text("Brak workflow do uruchomienia w tym projekcie")).to_have_count(0)
        if wczesniejszy:
            expect(page.get_by_role("combobox", name="Workflow", exact=True)).to_have_value("pierwszy")

        _uruchom(page)
        run_id = _uruchomiony_run(page)
        assert _zapytaj_baze("SELECT workflow, ticket_id FROM run WHERE id = :id",
                             {"id": run_id}) == [("pierwszy", TICKET)]


@pytest.mark.parametrize(("ekran", "pozycja", "region"), [
    ("/projekty", "Projekty", "Lista projektów"),
    ("/", "Workflowy", "Lista workflow"),
    ("/runy", "Runy", "Lista runów"),
], ids=["projekty", "workflowy", "runy"])
def test_po_podlaczeniu_pierwszego_repozytorium_ekran_nie_mowi_ze_projektow_brak_zanim_je_odczyta(
    zalogowana_strona, adres_kokpitu, token_runnera, tmp_path, ekran, pozycja, region
):
    page = zalogowana_strona
    with _sytuacja("zero-projektow", page, adres_kokpitu, token_runnera, tmp_path) as s:
        podlaczone, wstrzymane, puszczone = [], [], []

        def projekty(route):
            if route.request.method == "POST":
                podlaczone.append(True)
                route.continue_()
            elif podlaczone and not puszczone:
                wstrzymane.append(route)
            else:
                route.continue_()

        page.route("**/api/projects", projekty)
        # okno wyboru katalogu otwiera sie na maszynie runnera: sam wybor podstawiamy
        page.route("**/api/projects/wybor-katalogu",
                   lambda r: r.fulfill(json={"wynik": "wybrano", "sciezka": str(s.repo)}))
        page.goto(adres_kokpitu + ekran)
        obszar = page.get_by_role("region", name=region, exact=True)
        expect(_stan(obszar, "zero-projektow")).to_have_count(1, timeout=LIMIT_MS)

        # dalej tylko pasek boczny: przeladowanie strony wyzerowaloby pamiec powloki
        pasek = page.get_by_test_id("pasek-boczny")
        if ekran != "/projekty":
            pasek.get_by_role("button", name="Projekty", exact=True).click()
        page.get_by_role("button", name="Podłącz repozytorium", exact=True).click(timeout=LIMIT_MS)
        expect(page.get_by_text("Podłączono projekt")).to_be_visible(timeout=LIMIT_MS)
        assert _zapytaj_baze("SELECT path FROM project") == [(str(s.repo),)]
        # dwa ponowne odczyty: ekranu Projekty i powloki
        for _ in range(50):
            if len(wstrzymane) >= 2:
                break
            page.wait_for_timeout(100)
        assert len(wstrzymane) >= 2

        # na /projekty zostajemy: ponowne wejscie montuje ekran od nowa
        if ekran != "/projekty":
            pasek.get_by_role("button", name=pozycja, exact=True).click()
        expect(obszar).to_be_visible()
        page.wait_for_timeout(1_000)    # czas na pozostale odpowiedzi ekranu (lista runow)
        expect(obszar).not_to_contain_text("Ładowanie listy runów")
        expect(_stan(page, "zero-projektow")).to_have_count(0)

        puszczone.append(True)
        for route in wstrzymane:
            route.continue_()
        if ekran == "/projekty":
            expect(obszar.get_by_role("listitem")).to_have_count(1, timeout=LIMIT_MS)
        elif ekran == "/":
            expect(obszar.get_by_role("article", name=f"Workflow {WORKFLOW}", exact=True)
                   ).to_be_visible(timeout=LIMIT_MS)
        else:
            expect(_stan(obszar, "zero-runow")).to_have_count(1, timeout=LIMIT_MS)


@pytest.mark.parametrize("stan", ["brak-runnera", "zero-projektow"])
@pytest.mark.parametrize("ekran", ["/skille", "/builder", "/runy"])
def test_ekran_bez_runnera_albo_bez_projektu_pokazuje_brakujacy_krok_wdrozenia(
    zalogowana_strona, adres_kokpitu, token_runnera, tmp_path, ekran, stan
):
    page = zalogowana_strona
    with _sytuacja(stan, page, adres_kokpitu, token_runnera, tmp_path):
        page.goto(adres_kokpitu + ekran)

        expect(_stan(page, stan)).to_be_visible(timeout=LIMIT_MS)
        expect(page.get_by_test_id("stan-pusty")).to_have_count(1)


@pytest.mark.parametrize(("ekran", "prosba"), [
    ("/skille", "Wybierz projekt, aby zobaczyć skille."),
    ("/builder", "Wybierz projekt, aby otworzyć Builder."),
], ids=["skille", "builder"])
def test_przy_dwoch_projektach_bez_wyboru_ekran_prosi_o_projekt_a_nie_o_wdrozenie(
    zalogowana_strona, adres_kokpitu, token_runnera, tmp_path, ekran, prosba
):
    page = zalogowana_strona
    with _sytuacja("zero-projektow", page, adres_kokpitu, token_runnera, tmp_path) as s:
        _zasiej_projekt(s.repo, NAZWA_PROJEKTU)
        _zasiej_projekt(tmp_path / "drugi", "drugi")
        # przed odpowiedzia o runnerach stanu pustego nie ma w zadnym przypadku
        with page.expect_response("**/api/runners", timeout=LIMIT_MS):
            page.goto(adres_kokpitu + ekran)
        page.wait_for_timeout(1_000)    # czas na obsluge odpowiedzi

        expect(page.get_by_text(prosba, exact=True)).to_be_visible(timeout=LIMIT_MS)
        expect(page.get_by_test_id("stan-pusty")).to_have_count(0)
