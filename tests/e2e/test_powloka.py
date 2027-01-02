"""Powloka aplikacji wg makiety Main (HAR-192): nawigacja, belka, tokeny, telefon, tryb ciemny.

Kontrakt z frontem:
- `data-testid`: `pasek-boczny`, `belka-gorna`, `tresc`, `pasek-dolny` (wymiar i tlo na tym elemencie);
- w `pasek-boczny` element `nav` z siedmioma przyciskami sekcji, aktywny ma `aria-current="page"`;
- tytul sekcji to naglowek poziomu 1; wybor projektu to combobox "Projekt" w belce;
- zmienne `--nav` i `--ground` w `web/src/tokeny.css`, tryb ciemny przez `prefers-color-scheme`.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from test_sekcja_runy import _run
from test_wybor_ticketu import _zasiej_projekt

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

ZRODLA_FRONTU = Path(__file__).resolve().parents[2] / "web" / "src"
PLIK_TOKENOW = "tokeny.css"
LIMIT_MS = 5000

SEKCJE = ["Projekty", "Skille", "Workflowy", "Builder", "Runy", "Statystyki", "Ustawienia"]
ADRESY = {"Projekty": "/projekty", "Skille": "/skille", "Workflowy": "/", "Builder": "/builder",
          "Runy": "/runy", "Statystyki": "/statystyki", "Ustawienia": "/ustawienia"}
TYLKO_KOMPUTER = "Ten ekran działa na komputerze"

# Listy wpisane tutaj, nie czytane z pliku tokenow: test ma wykryc takze ich zgubienie.
TOKENY_BRO_77 = [
    "#171C23", "#AEB7C2", "#262E38", "#5B8DEF", "#F5F6F8", "#FFFFFF", "#E0E4E9", "#15181D",
    "#58616D", "#2457C5", "#126A3E", "#A5201A", "#8A5300", "#8A919B", "#FDF6E8", "#E8D5A8",
    "#E7EEFB", "#C2D3F2",
]
KOLORY_SPOZA_TICKETU = ["#8A5A00", "#C9CFD6", "#EEF1F4", "#1B7F3B", "#F4F5F7", "#FFF4DC"]

JASNE_TLO_NAWIGACJI = "rgb(23, 28, 35)"      # #171C23
JASNE_TLO_TRESCI = "rgb(245, 246, 248)"      # #F5F6F8
PRZEZROCZYSTE = "rgba(0, 0, 0, 0)"
TLO = "e => getComputedStyle(e).backgroundColor"


# --------------------------------------------------------------------------- pomocnicze

def _nawigacja(page):
    return page.get_by_test_id("pasek-boczny").locator("nav")


def _pozycja(page, sekcja: str):
    return _nawigacja(page).get_by_role("button", name=sekcja, exact=True)


def _tytul(page, sekcja: str):
    return page.get_by_role("heading", name=sekcja, exact=True, level=1)


def _projekt(page):
    return page.get_by_role("combobox", name="Projekt", exact=True)


def _sekcja_otwarta(page, sekcja: str) -> None:
    """Widac tresc wybranej sekcji, nie tylko podswietlona pozycje."""
    tresci = {"Runy": page.get_by_role("region", name="Lista runów"),
              "Ustawienia": page.get_by_role("region", name="Poczta"),
              "Workflowy": page.get_by_role("button", name="Uruchom", exact=True)}
    expect(tresci.get(sekcja, _tytul(page, sekcja))).to_be_visible(timeout=LIMIT_MS)
    if sekcja != "Workflowy":
        expect(tresci["Workflowy"]).to_be_hidden()


def _sciezka(adres: str, sekcja: str):
    # ukosnik na koncu dopisuje serwer plikow statycznych przy wejsciu wprost
    return re.compile(rf"^{re.escape(adres + ADRESY[sekcja].rstrip('/'))}/?$")


def _telefon(page) -> None:
    """Zmiana szerokosci po zalogowaniu: fixture logowania szuka jednego "Uruchom"."""
    page.set_viewport_size({"width": 380, "height": 800})


# --------------------------------------------------------------------- kryterium 1: makieta

def test_ekran_workflowow_ma_wymiary_kolor_nawigacji_i_rozmiar_tytulu_z_makiety(zalogowana_strona):
    page = zalogowana_strona
    pasek, belka = page.get_by_test_id("pasek-boczny"), page.get_by_test_id("belka-gorna")
    expect(pasek).to_be_visible(timeout=LIMIT_MS)
    expect(belka).to_be_visible()

    assert pasek.bounding_box()["width"] == 220
    assert belka.bounding_box()["height"] == 60
    expect(pasek).to_have_css("background-color", JASNE_TLO_NAWIGACJI)
    expect(_tytul(page, "Workflowy")).to_have_css("font-size", "20px")


def test_nawigacja_ma_siedem_sekcji_a_aktywna_jest_oznaczona_paskiem_trzech_pikseli(
    zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    expect(_nawigacja(page).get_by_role("button")).to_have_text(SEKCJE, timeout=LIMIT_MS)
    expect(_pozycja(page, "Workflowy")).to_have_attribute("aria-current", "page")
    expect(_pozycja(page, "Workflowy")).to_have_css("border-left-width", "3px")

    for sekcja in SEKCJE:
        _pozycja(page, sekcja).click()

        expect(page).to_have_url(_sciezka(adres_kokpitu, sekcja), timeout=LIMIT_MS)
        expect(page.locator("[data-testid='pasek-boczny'] nav [aria-current='page']")).to_have_text([sekcja])
        _sekcja_otwarta(page, sekcja)


@pytest.mark.parametrize("sekcja", [s for s in SEKCJE if s != "Workflowy"])
def test_wejscie_wprost_pod_adres_sekcji_otwiera_te_sekcje(zalogowana_strona, adres_kokpitu, sekcja):
    page = zalogowana_strona

    page.goto(adres_kokpitu + ADRESY[sekcja])

    expect(_pozycja(page, sekcja)).to_have_attribute("aria-current", "page", timeout=LIMIT_MS)
    _sekcja_otwarta(page, sekcja)


# --------------------------------------------------- kryterium 2: kolory tylko w pliku tokenow

def _znormalizowany(kolor: str) -> str:
    """Wielkosc liter, skrot #FFF i kanal przezroczystosci nie ukrywaja tokenu."""
    cyfry = kolor[1:].upper()
    if len(cyfry) in (3, 4):
        cyfry = "".join(c * 2 for c in cyfry)
    return "#" + cyfry[:6]


def _kolory_w_pliku(plik: Path) -> set[str]:
    wzorzec = r"#(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{3,4})(?![0-9a-zA-Z_])"
    return {_znormalizowany(k) for k in re.findall(wzorzec, plik.read_text(encoding="utf-8"))}


def _kolory_poza_plikiem_tokenow(katalog: Path) -> list[tuple[str, str]]:
    pliki = [p for p in katalog.rglob("*")
             if p.suffix in {".ts", ".tsx", ".js", ".jsx", ".css", ".html", ".json", ".svg"}
             and p != katalog / PLIK_TOKENOW]
    assert pliki, f"nie zbadano zadnego pliku w {katalog}"
    return sorted((str(p.relative_to(katalog)), k) for p in pliki for k in _kolory_w_pliku(p))


def test_zaden_kolor_nie_jest_wpisany_w_kodzie_frontu_poza_plikiem_tokenow():
    assert _kolory_poza_plikiem_tokenow(ZRODLA_FRONTU) == []


def test_plik_tokenow_definiuje_kazdy_kolor_z_makiety_w_niezmienionej_wartosci():
    brak = set(TOKENY_BRO_77 + KOLORY_SPOZA_TICKETU) - _kolory_w_pliku(ZRODLA_FRONTU / PLIK_TOKENOW)
    assert brak == set()


def test_kontrola_kolorow_widzi_male_litery_i_skrot_a_bez_plikow_nie_przechodzi(tmp_path):
    with pytest.raises(AssertionError, match="nie zbadano"):
        _kolory_poza_plikiem_tokenow(tmp_path)
    (tmp_path / PLIK_TOKENOW).write_text(":root { --accent: #2457C5; }")
    with pytest.raises(AssertionError, match="nie zbadano"):
        _kolory_poza_plikiem_tokenow(tmp_path)

    (tmp_path / "Kafelek.tsx").write_text('a = "#2457c5"; b = "#FFF"; c = "#reset=x";')

    assert _kolory_poza_plikiem_tokenow(tmp_path) == [
        ("Kafelek.tsx", "#2457C5"), ("Kafelek.tsx", "#FFFFFF")]


# -------------------------------------------------------------- kryterium 3: globalny projekt

def test_zmiana_projektu_w_belce_zostawia_sekcje_skille_i_zmienia_nazwe_projektu(
    zalogowana_strona, adres_kokpitu, tmp_path
):
    page = zalogowana_strona
    _zasiej_projekt(tmp_path / "a", "Projekt A")
    drugi = _zasiej_projekt(tmp_path / "b", "Projekt B")
    page.reload()
    w_belce = page.get_by_test_id("belka-gorna").get_by_role("combobox", name="Projekt", exact=True)
    w_belce.select_option(label="Projekt A", timeout=LIMIT_MS)
    expect(_projekt(page)).to_have_count(1)
    _pozycja(page, "Skille").click()
    expect(_tytul(page, "Skille")).to_be_visible()

    w_belce.select_option(label="Projekt B")

    expect(w_belce).to_have_value(drugi)
    expect(w_belce.locator("option:checked")).to_have_text("Projekt B")
    expect(_tytul(page, "Skille")).to_be_visible()
    expect(_pozycja(page, "Skille")).to_have_attribute("aria-current", "page")
    expect(page).to_have_url(_sciezka(adres_kokpitu, "Skille"))
    expect(_tytul(page, "Workflowy")).to_be_hidden()
    expect(page.get_by_role("button", name="Uruchom", exact=True)).to_be_hidden()


def test_wybor_innego_projektu_zostawia_wklejona_tresc_adres_i_otwarty_run(
    zalogowana_strona, adres_kokpitu, tmp_path
):
    page = zalogowana_strona
    _zasiej_projekt(tmp_path / "a", "Projekt A")
    drugi = _zasiej_projekt(tmp_path / "b", "Projekt B")
    run_id = _run("to_accept")
    page.goto(f"{adres_kokpitu}/?run={run_id}")
    _projekt(page).select_option(label="Projekt A", timeout=LIMIT_MS)
    page.get_by_role("tab", name="Wklej ręcznie", exact=True).click()
    page.get_by_label("Treść ticketu").fill("tresc przed zmiana")
    page.get_by_label("Adres ticketu").fill("https://tickety.example.com/192")

    _projekt(page).select_option(label="Projekt B")

    expect(_projekt(page)).to_have_value(drugi)
    expect(page.get_by_label("Treść ticketu")).to_have_value("tresc przed zmiana")
    expect(page.get_by_label("Adres ticketu")).to_have_value("https://tickety.example.com/192")
    expect(page.get_by_text(f"run {run_id}")).to_be_visible()
    assert f"run={run_id}" in page.url


def test_nieudany_start_po_zmianie_sekcji_nie_przywraca_poprzedniego_runu_do_adresu(
    runner_online, zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    run_id = _run("to_accept")
    page.goto(f"{adres_kokpitu}/?run={run_id}")
    expect(page.get_by_text(f"run {run_id}")).to_be_visible(timeout=LIMIT_MS)
    wstrzymane = []

    def wstrzymaj_start(route):
        if route.request.method == "POST":
            wstrzymane.append(route)
        else:
            route.fallback()

    page.route("**/api/runs", wstrzymaj_start)
    with page.expect_request(
        lambda r: r.method == "POST" and r.url.endswith("/api/runs"), timeout=LIMIT_MS
    ):
        page.get_by_role("button", name="Uruchom", exact=True).click(timeout=LIMIT_MS)
    _pozycja(page, "Skille").click()
    expect(_tytul(page, "Skille")).to_be_visible(timeout=LIMIT_MS)

    wstrzymane[0].fulfill(status=500, json={"detail": "awaria"})
    expect(page.get_by_text("Nie udało się uruchomić (błąd 500).")).to_have_count(1, timeout=LIMIT_MS)
    _pozycja(page, "Workflowy").click()

    expect(_tytul(page, "Workflowy")).to_be_visible(timeout=LIMIT_MS)
    expect(page).to_have_url(_sciezka(adres_kokpitu, "Workflowy"), timeout=LIMIT_MS)


def _atrapa_projektow(page) -> None:
    """Runner online i te same tickety oraz workflow w kazdym projekcie: front nie ma powodu
    sam zerowac filtra ani workflow, wiec czysci je tylko wybor projektu przez czlowieka."""
    page.route("**/api/runners", lambda r: r.fulfill(json=[
        {"id": "r", "name": "r", "version": "1", "backends": [], "online": True}]))
    page.route(re.compile(r"/api/tickety\?"), lambda r: r.fulfill(json=[
        {"id": "HAR-1", "tytul": "a", "stan": "Todo"}]))
    page.route(re.compile(r"/api/workflows\?"), lambda r: r.fulfill(json=[
        {"name": "jeden", "liczba_bledow": 0}, {"name": "dwa", "liczba_bledow": 0}]))


def test_wybor_innego_projektu_czysci_filtr_stanu_i_wybrany_workflow(zalogowana_strona, tmp_path):
    page = zalogowana_strona
    _zasiej_projekt(tmp_path / "a", "Projekt A")
    _zasiej_projekt(tmp_path / "b", "Projekt B")
    _atrapa_projektow(page)
    page.reload()
    workflow = page.get_by_role("combobox", name="Workflow", exact=True)
    stan = page.get_by_role("combobox", name="Stan", exact=True)
    _projekt(page).select_option(label="Projekt A", timeout=LIMIT_MS)
    page.get_by_role("tab", name="Wklej ręcznie", exact=True).click()
    workflow.select_option(value="dwa", timeout=LIMIT_MS)
    page.get_by_role("tab", name="Wybierz z listy", exact=True).click()
    stan.select_option(value="Todo", timeout=LIMIT_MS)

    _projekt(page).select_option(label="Projekt B")

    expect(stan).to_have_value("", timeout=LIMIT_MS)
    page.get_by_role("tab", name="Wklej ręcznie", exact=True).click()
    expect(workflow).to_have_value("", timeout=LIMIT_MS)


def test_nieudane_ponowne_pobranie_nie_kasuje_listy_projektow(zalogowana_strona, tmp_path):
    page = zalogowana_strona
    _zasiej_projekt(tmp_path / "a", "Projekt A")
    drugi = _zasiej_projekt(tmp_path / "b", "Projekt B")
    _atrapa_projektow(page)
    page.reload()
    _projekt(page).select_option(label="Projekt B", timeout=LIMIT_MS)

    page.route("**/api/projects", lambda r: r.fulfill(status=500, json={"detail": "awaria"}))
    # utrata runnera wymusza ponowne pobranie; polling stanu runnera co 5 s
    with page.expect_response("**/api/projects", timeout=3 * LIMIT_MS) as odpowiedz:
        page.route("**/api/runners", lambda r: r.fulfill(json=[]))
    assert odpowiedz.value.status == 500
    page.wait_for_timeout(500)      # czas na obsluge porazki

    expect(_projekt(page)).to_have_value(drugi)
    expect(page.get_by_text("Nie udało się pobrać projektów.")).to_have_count(0)


# ------------------------------------------------------------------------ kryterium 4: telefon

def test_na_telefonie_zamiast_paska_bocznego_jest_dolny_pasek_runy_uruchom_ja(
    zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    boczny, dolny = page.get_by_test_id("pasek-boczny"), page.get_by_test_id("pasek-dolny")
    expect(boczny).to_be_visible(timeout=LIMIT_MS)
    expect(dolny).to_be_hidden()

    _telefon(page)

    expect(dolny).to_be_visible()
    expect(boczny).to_be_hidden()
    expect(dolny.get_by_role("button")).to_have_text(["Runy", "Uruchom", "Ja"])
    assert page.evaluate("document.documentElement.scrollWidth") <= 380

    dolny.get_by_role("button", name="Runy", exact=True).click()
    expect(page).to_have_url(_sciezka(adres_kokpitu, "Runy"), timeout=LIMIT_MS)
    expect(page.get_by_role("region", name="Lista runów")).to_be_visible(timeout=LIMIT_MS)

    dolny.get_by_role("button", name="Uruchom", exact=True).click()
    expect(page).to_have_url(_sciezka(adres_kokpitu, "Workflowy"))
    expect(_tytul(page, "Uruchom")).to_be_visible()    # HAR-323: widok "Uruchom"

    expect(page.get_by_role("button", name="Wyloguj", exact=True)).to_be_hidden()
    dolny.get_by_role("button", name="Ja", exact=True).click()
    expect(page.get_by_role("button", name="Wyloguj", exact=True)).to_be_visible()


def test_na_telefonie_cofniecie_z_ekranu_konta_zamyka_go_i_odznacza_ja(
    zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    _telefon(page)
    dolny = page.get_by_test_id("pasek-dolny")
    ja = dolny.get_by_role("button", name="Ja", exact=True)
    wyloguj = page.get_by_role("button", name="Wyloguj", exact=True)
    dolny.get_by_role("button", name="Runy", exact=True).click(timeout=LIMIT_MS)
    ja.click()
    expect(wyloguj).to_be_visible(timeout=LIMIT_MS)

    page.go_back(timeout=LIMIT_MS)

    expect(page).to_have_url(_sciezka(adres_kokpitu, "Workflowy"), timeout=LIMIT_MS)
    expect(wyloguj).to_be_hidden(timeout=LIMIT_MS)
    expect(ja).not_to_have_attribute("aria-current", "page", timeout=LIMIT_MS)
    expect(_tytul(page, "Uruchom")).to_be_visible(timeout=LIMIT_MS)


def test_builder_na_telefonie_pokazuje_tylko_zdanie_ze_dziala_na_komputerze(
    zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    page.goto(f"{adres_kokpitu}/builder")
    expect(_tytul(page, "Builder")).to_be_visible(timeout=LIMIT_MS)
    expect(page.get_by_text(TYLKO_KOMPUTER)).to_be_hidden()

    _telefon(page)
    page.goto(f"{adres_kokpitu}/builder")

    expect(page.get_by_text(TYLKO_KOMPUTER)).to_be_visible(timeout=LIMIT_MS)
    expect(_tytul(page, "Builder")).to_be_hidden()
    expect(page.get_by_test_id("pasek-boczny")).to_be_hidden()


# ------------------------------------------------------------------- widok konta (HAR-322)

def _wejscie_w_konto(page):
    return page.get_by_test_id("wejscie-w-konto")


def _widok_konta_otwarty(page) -> None:
    expect(page.get_by_role("heading", name="Konto", exact=True)).to_be_visible(timeout=LIMIT_MS)
    expect(page.get_by_role("button", name="Wyloguj", exact=True)).to_be_visible()
    expect(page.get_by_test_id("tresc")).to_be_hidden()


def _widok_konta_zamkniety(page) -> None:
    expect(page.get_by_test_id("tresc")).to_be_visible(timeout=LIMIT_MS)
    expect(page.get_by_role("button", name="Wyloguj", exact=True)).to_be_hidden()


def test_na_dole_paska_bocznego_jest_wejscie_w_konto_z_adresem_a_sekcji_nadal_jest_siedem(
    zalogowana_strona, dane_wlasciciela
):
    page = zalogowana_strona
    wejscie = _wejscie_w_konto(page)

    expect(wejscie).to_contain_text(dane_wlasciciela[0], timeout=LIMIT_MS)
    expect(_nawigacja(page).get_by_role("button")).to_have_text(SEKCJE)
    expect(_nawigacja(page).get_by_test_id("wejscie-w-konto")).to_have_count(0)
    ramka, nawigacja = wejscie.bounding_box(), _nawigacja(page).bounding_box()
    assert ramka["x"] + ramka["width"] <= 220, ramka
    assert ramka["y"] >= nawigacja["y"] + nawigacja["height"], (ramka, nawigacja)
    # przed wejsciem w konto jego tresc nie stoi na ekranie, ale jest zamontowana
    expect(page.get_by_role("button", name="Wyloguj", exact=True)).to_be_hidden()
    expect(page.get_by_label("Obecne hasło")).to_have_count(1)


def test_widok_konta_zaslania_tresc_i_belke_a_zadna_sekcja_nie_jest_zaznaczona(zalogowana_strona):
    page = zalogowana_strona

    _wejscie_w_konto(page).click(timeout=LIMIT_MS)

    _widok_konta_otwarty(page)
    expect(_wejscie_w_konto(page)).to_have_attribute("aria-current", "page")
    expect(page.get_by_test_id("belka-gorna")).to_be_hidden()
    expect(_nawigacja(page).locator("[aria-current]")).to_have_count(0)
    expect(page.get_by_role("complementary").get_by_role(
        "button", name="Zmień hasło", exact=True)).to_be_visible()
    glowne = page.get_by_role("complementary").get_by_role("button").evaluate_all("""przyciski => {
        const probka = document.body.appendChild(document.createElement('div'));
        probka.style.backgroundColor = 'var(--accent)';
        const akcent = getComputedStyle(probka).backgroundColor;
        probka.remove();
        return przyciski.filter(p => getComputedStyle(p).backgroundColor === akcent)
            .map(p => p.innerText.trim());
    }""")
    assert glowne == ["Zmień hasło"]

    _nawigacja(page).get_by_role("button", name="Workflowy").click(timeout=LIMIT_MS)
    _widok_konta_zamkniety(page)
    expect(_wejscie_w_konto(page)).not_to_have_attribute("aria-current", "page")


def test_wejscie_w_konto_i_powrot_nie_gubia_wpisanej_tresci_ani_formularza_hasla(
    zalogowana_strona, tmp_path
):
    page = zalogowana_strona
    _zasiej_projekt(tmp_path / "a", "Projekt A")
    page.reload()
    _projekt(page).select_option(label="Projekt A", timeout=LIMIT_MS)
    page.get_by_role("tab", name="Wklej ręcznie", exact=True).click()
    tresc_ticketu = page.get_by_label("Treść ticketu")
    tresc_ticketu.fill("niezapisana tresc")

    _wejscie_w_konto(page).click(timeout=LIMIT_MS)
    expect(tresc_ticketu).to_be_hidden()
    expect(tresc_ticketu).to_have_count(1)
    page.get_by_label("Nowe hasło").fill("wpisane-i-niewyslane")
    _pozycja(page, "Workflowy").click()   # sekcja, ktora byla otwarta przed wejsciem w konto

    _widok_konta_zamkniety(page)
    expect(tresc_ticketu).to_have_value("niezapisana tresc")
    expect(_pozycja(page, "Workflowy")).to_have_attribute("aria-current", "page")
    _wejscie_w_konto(page).click()
    expect(page.get_by_label("Nowe hasło")).to_have_value("wpisane-i-niewyslane")


def test_cofniecie_w_przegladarce_zamyka_widok_konta_na_komputerze(
    zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    _pozycja(page, "Runy").click()
    _wejscie_w_konto(page).click(timeout=LIMIT_MS)
    _widok_konta_otwarty(page)

    page.go_back(timeout=LIMIT_MS)

    expect(page).to_have_url(_sciezka(adres_kokpitu, "Workflowy"), timeout=LIMIT_MS)
    _widok_konta_zamkniety(page)
    expect(_pozycja(page, "Workflowy")).to_have_attribute("aria-current", "page")


# -------------------------------------------------------------------- kryterium 5: tryb ciemny

def test_w_trybie_ciemnym_tlo_nawigacji_i_tresci_zmienia_sie_we_wszystkich_sekcjach(
    zalogowana_strona,
):
    page = zalogowana_strona
    pasek, tresc = page.get_by_test_id("pasek-boczny"), page.get_by_test_id("tresc")
    expect(pasek).to_have_css("background-color", JASNE_TLO_NAWIGACJI, timeout=LIMIT_MS)
    expect(tresc).to_have_css("background-color", JASNE_TLO_TRESCI)

    page.emulate_media(color_scheme="dark")

    expect(pasek).not_to_have_css("background-color", JASNE_TLO_NAWIGACJI)
    expect(tresc).not_to_have_css("background-color", JASNE_TLO_TRESCI)
    nawigacja_ciemna, tresc_ciemna = pasek.evaluate(TLO), tresc.evaluate(TLO)
    assert PRZEZROCZYSTE not in (nawigacja_ciemna, tresc_ciemna)
    for sekcja in SEKCJE:
        _pozycja(page, sekcja).click()
        expect(_pozycja(page, sekcja)).to_have_attribute("aria-current", "page")
        assert (pasek.evaluate(TLO), tresc.evaluate(TLO)) == (nawigacja_ciemna, tresc_ciemna), sekcja


def test_tlo_nawigacji_i_tresci_pochodzi_ze_zmiennych_takze_w_trybie_ciemnym(zalogowana_strona):
    page = zalogowana_strona
    page.emulate_media(color_scheme="dark")
    pasek, tresc = page.get_by_test_id("pasek-boczny"), page.get_by_test_id("tresc")
    expect(pasek).to_be_visible(timeout=LIMIT_MS)

    page.evaluate("""() => {
        document.documentElement.style.setProperty('--nav', 'rgb(1, 2, 3)');
        document.documentElement.style.setProperty('--ground', 'rgb(4, 5, 6)');
    }""")

    expect(pasek).to_have_css("background-color", "rgb(1, 2, 3)")
    expect(tresc).to_have_css("background-color", "rgb(4, 5, 6)")
