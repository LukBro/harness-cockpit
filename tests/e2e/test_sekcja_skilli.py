"""Sekcja Skille w przegladarce (HAR-195): kafelki, edytor, zapis przez runnera, akcje niszczace.

Kokpit i runner to prawdziwe procesy, skille i workflow to pliki w repozytorium projektu i w domu
runnera. Asercje zapisu i usuwania czytaja pliki z dysku.

Kontrakt z frontem:
- strona `/skille`; kafelki w `region` "Biblioteka skilli", kazdy to `article` "Skill <id>" z id,
  nazwa, rola, `consumes` i `produces` i osobnym napisem zakresu: "globalny" | "lokalny" |
  "nadpisany"; przycisk "Edytuj skill <id>"; filtry `combobox` "Filtr roli" i "Filtr zakresu";
- edytor to `dialog` "Skill <id>"; nowy i duplikat to `dialog` "Nowy skill" (przycisk "Nowy skill");
- pola: `textbox` "Identyfikator" (tylko nowy), "Nazwa", `combobox` "Rola" (value = nazwa roli,
  opis skutku w opisie dostepnym pola), `textbox` "Konsumuje", "Produkuje", "Wymaga"
  (listy po przecinku) i "Brief" (CodeMirror);
- przyciski: "Zapisz", "Zapisz jako lokalny w tym projekcie", "Duplikuj", "Usuń",
  "Przywróć globalny"; potwierdzenia to `alertdialog` w edytorze;
- ostrzezenie o workflow: `region` "Ostrzeżenie o workflow", widoczne po zmianie pola, przed zapisem.
"""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import expect
from ruamel.yaml import YAML

from cockpit.services.skills import rozstrzygnij_rejestr
from cockpit.services.workflow import wczytaj_workflow
from cockpit.services.workflow_walidacja import waliduj_workflow
from test_wybor_ticketu import (
    NAZWA_PROJEKTU,
    WORKFLOW,
    _poczekaj_na_zadanie,
    _repozytorium,
    _runner,
    _wstrzymaj,
    _zasiej_projekt,
)

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

LIMIT_MS = 5_000
ZAKRESY = ("globalny", "lokalny", "nadpisany")
BRAK_PRODUCES = "Podaj przynajmniej jeden artefakt: puste pole dopuszcza tylko rola reviewer."
NIE_SPRAWDZONO = "Nie sprawdzono wpływu na workflow"
BLAD_GLOBALNEJ = "Nie udało się odczytać wersji globalnej"
PRZYWROC = "Usuń lokalny i przywróć globalny"
ODCZYT_GLOBALNEJ = re.compile(r"/api/skills/ocen-plan\?[^#]*scope=global")
WORKFLOWY = re.compile(r"/api/workflows[/?]")
LISTA_SKILLI = re.compile(r"/api/skills\?project=[^&]*$")
BRIEF_LOKALNY = "Oceń plan według reguł tego repozytorium.\n"
BRIEF_GLOBALNY = "Oceń plan według reguł ogólnych.\n"


# --------------------------------------------------------------------------- pomocnicze

def _plik(baza: Path, skill_id: str, podkatalog: str = ".cockpit/skills") -> Path:
    return baza / podkatalog / skill_id / "SKILL.md"


def _pisz(baza: Path, skill_id: str, tresc: str, podkatalog: str = ".cockpit/skills") -> Path:
    plik = _plik(baza, skill_id, podkatalog)
    plik.parent.mkdir(parents=True, exist_ok=True)
    plik.write_bytes(tresc.encode("utf-8"))
    return plik


def _skill(skill_id: str, nazwa: str, rola: str, *, consumes=(), produces=(), needs=(),
           brief: str = "Brief.\n") -> str:
    wiersze = [f"id: {skill_id}", f"name: {nazwa}", f"role: {rola}"]
    wiersze += [f"{k}: [{', '.join(v)}]" for k, v in
                (("consumes", consumes), ("produces", produces), ("needs", needs)) if v]
    return "---\n" + "\n".join(wiersze) + "\n---\n" + brief


def _frontmatter(plik: Path) -> dict:
    return YAML(typ="safe").load(plik.read_text(encoding="utf-8").split("---\n")[1])


def _api(k, sciezka: str):
    odp = k.page.context.request.get(f"{k.adres}{sciezka}", timeout=LIMIT_MS)
    assert odp.status == 200, odp.text()
    return odp.json()


def _lista_api(k) -> dict[str, dict]:
    return {s["id"]: s for s in _api(k, f"/api/skills?project={k.projekt}")["skille"]}


def _odswiez_katalog(k) -> None:
    csrf = _api(k, "/api/konto/ja")["csrf"]
    odp = k.page.context.request.post(
        f"{k.adres}/api/katalog/odswiez", headers={"X-CSRF-Token": csrf}, timeout=LIMIT_MS)
    assert odp.status == 200, odp.text()


@pytest.fixture
def kokpit(zalogowana_strona, adres_kokpitu, token_runnera, tmp_path):
    """Trzy skille: globalny `zbierz`, lokalny `implementuj`, nadpisany `ocen-plan`."""
    repo = _repozytorium(tmp_path / "projekt", WORKFLOW)
    dom = tmp_path / "runner" / "dom"
    _pisz(dom, "zbierz", _skill("zbierz", "Zbierz notatki", "gatherer", produces=["notatki.md"]))
    _pisz(repo, "implementuj", _skill("implementuj", "Implementuj", "author",
                                      consumes=["plan.md"], produces=["zmiana.md"]))
    _pisz(repo, "ocen-plan", _skill("ocen-plan", "Oceń plan repozytorium", "reviewer",
                                    produces=["ocena.md"], brief=BRIEF_LOKALNY))
    _pisz(dom, "ocen-plan", _skill("ocen-plan", "Oceń plan ogólnie", "reviewer",
                                   produces=["ocena.md"], brief=BRIEF_GLOBALNY))
    projekt = _zasiej_projekt(repo, NAZWA_PROJEKTU)
    with _runner(adres_kokpitu, token_runnera, tmp_path / "runner", (repo,)):
        k = SimpleNamespace(page=zalogowana_strona, adres=adres_kokpitu, projekt=projekt,
                            repo=repo, dom=dom)
        _odswiez_katalog(k)
        assert {i: s["zakres"] for i, s in _lista_api(k).items()} == {
            "zbierz": "globalny", "implementuj": "lokalny", "ocen-plan": "nadpisany"}
        yield k


def _wejdz(k) -> None:
    k.page.goto(f"{k.adres}/skille")


def _biblioteka(page):
    return page.get_by_role("region", name="Biblioteka skilli", exact=True)


def _kafelek(page, skill_id: str):
    return _biblioteka(page).get_by_role("article", name=f"Skill {skill_id}", exact=True)


def _przycisk(obszar, nazwa: str):
    return obszar.get_by_role("button", name=nazwa, exact=True)


def _pole(dialog, nazwa: str):
    return dialog.get_by_role("textbox", name=nazwa, exact=True)


def _rola(dialog):
    return dialog.get_by_role("combobox", name="Rola", exact=True)


def _edytor(k, skill_id: str, nazwa: str):
    _przycisk(_kafelek(k.page, skill_id), f"Edytuj skill {skill_id}").click(timeout=LIMIT_MS)
    dialog = k.page.get_by_role("dialog", name=f"Skill {skill_id}", exact=True)
    expect(_pole(dialog, "Nazwa")).to_have_value(nazwa, timeout=LIMIT_MS)
    return dialog


def _nowy(k):
    _przycisk(k.page, "Nowy skill").click(timeout=LIMIT_MS)
    dialog = k.page.get_by_role("dialog", name="Nowy skill", exact=True)
    expect(_pole(dialog, "Identyfikator")).to_be_visible(timeout=LIMIT_MS)
    return dialog


def _zapisz(page, dialog, metoda: str, przycisk: str = "Zapisz") -> None:
    """Klik i czekanie na udana odpowiedz zapisu: dopiero potem plik na dysku mowi o skutku."""
    with page.expect_response(
            lambda r: r.request.method == metoda and "/api/skills" in r.url,
            timeout=LIMIT_MS) as odpowiedz:
        _przycisk(dialog, przycisk).click()
    assert odpowiedz.value.ok, odpowiedz.value.text()


def _zapisy(page) -> list[str]:
    """Lista (rosnaca na biezaco) metod zapisu skilla, ktore przegladarka wyslala."""
    wyslane: list[str] = []
    page.on("request", lambda r: wyslane.append(r.method)
            if "/api/skills" in r.url and r.method != "GET" else None)
    return wyslane


# -------------------------------------------------------------------------------- kafelki

def test_globalny_lokalny_i_nadpisany_skill_maja_na_kafelkach_trzy_rozne_znaczniki(kokpit):
    _wejdz(kokpit)

    for skill_id, zakres in (("zbierz", "globalny"), ("implementuj", "lokalny"),
                             ("ocen-plan", "nadpisany")):
        kafelek = _kafelek(kokpit.page, skill_id)
        expect(kafelek.get_by_text(zakres, exact=True)).to_be_visible(timeout=LIMIT_MS)
        for inny in set(ZAKRESY) - {zakres}:
            expect(kafelek.get_by_text(inny, exact=True)).to_have_count(0)


def test_kafelek_pokazuje_nazwe_role_i_artefakty_wejscia_oraz_wyjscia(kokpit):
    _wejdz(kokpit)

    kafelek = _kafelek(kokpit.page, "implementuj")
    for napis in ("Implementuj", "author", "plan.md", "zmiana.md"):
        expect(kafelek).to_contain_text(napis, timeout=LIMIT_MS)


def test_filtr_roli_i_filtr_zakresu_zostawiaja_tylko_pasujace_kafelki(kokpit):
    _wejdz(kokpit)
    page = kokpit.page
    kafelki = _biblioteka(page).get_by_role("article")
    expect(kafelki).to_have_count(3, timeout=LIMIT_MS)

    page.get_by_role("combobox", name="Filtr roli", exact=True).select_option(value="reviewer")
    expect(kafelki).to_have_count(1)
    expect(_kafelek(page, "ocen-plan")).to_be_visible()
    page.get_by_role("combobox", name="Filtr zakresu", exact=True).select_option(value="globalny")
    expect(kafelki).to_have_count(0)
    page.get_by_role("combobox", name="Filtr roli", exact=True).select_option(value="")
    expect(kafelki).to_have_count(1)
    expect(_kafelek(page, "zbierz")).to_be_visible()


def test_skill_wymagajacy_brakujacej_capability_jest_opisany_jako_niedostepny(kokpit):
    _pisz(kokpit.repo, "e2e", _skill("e2e", "Testy przeglądarkowe", "executor",
                                     produces=["wynik.md"], needs=["e2e"]))
    _odswiez_katalog(kokpit)
    _wejdz(kokpit)

    expect(_kafelek(kokpit.page, "e2e")).to_contain_text("brak e2e", timeout=LIMIT_MS)
    expect(_kafelek(kokpit.page, "implementuj")).not_to_contain_text("brak ")


def test_zepsuty_plik_skilla_ma_kafelek_z_problemem_i_nieznanymi_polami_a_nie_pustymi(kokpit):
    _pisz(kokpit.repo, "zepsuty", _skill("zepsuty", "Zepsuty", "czarodziej"))
    _odswiez_katalog(kokpit)
    wpis = _lista_api(kokpit)["zepsuty"]
    assert wpis["problem"] and wpis["produces"] is None, wpis
    _wejdz(kokpit)

    kafelek = _kafelek(kokpit.page, "zepsuty")
    expect(kafelek).to_contain_text(wpis["problem"], timeout=LIMIT_MS)
    expect(kafelek).to_contain_text("nieznane")    # "nieznana rola" z problemu nie wystarcza


# -------------------------------------------------------------------------------- rola

def test_zmiana_roli_z_author_na_reviewer_zmienia_opis_skutku_na_bez_prawa_zapisu(kokpit):
    _wejdz(kokpit)
    rola = _rola(_edytor(kokpit, "implementuj", "Implementuj"))

    expect(rola).to_have_accessible_description(re.compile("z prawem zapisu"), timeout=LIMIT_MS)
    expect(rola).not_to_have_accessible_description(re.compile("bez prawa zapisu"))
    rola.select_option(value="reviewer")

    expect(rola).to_have_accessible_description(re.compile("bez prawa zapisu"))
    expect(rola).not_to_have_accessible_description(re.compile("z prawem zapisu"))
    expect(rola).to_have_accessible_description(re.compile("judgment"))
    expect(rola).not_to_have_accessible_description(
        re.compile("opus|sonnet|haiku", re.IGNORECASE))


def test_lista_rol_i_opis_skutku_pochodza_z_odpowiedzi_kokpitu_a_nie_z_tabeli_w_przegladarce(kokpit):
    kokpit.page.route("**/api/role", lambda route: route.fulfill(json={"role": [
        {"rola": "author", "tier": "retrieval", "zapis": False},
        {"rola": "gatherer", "tier": "execution", "zapis": True}]}))
    _wejdz(kokpit)
    rola = _rola(_edytor(kokpit, "implementuj", "Implementuj"))

    expect(rola.locator("option")).to_have_count(2, timeout=LIMIT_MS)
    expect(rola).to_have_accessible_description(re.compile("bez prawa zapisu"))
    expect(rola).to_have_accessible_description(re.compile("retrieval"))


# ------------------------------------------------------------------------------ nowy skill

def test_skill_utworzony_w_calosci_w_interfejsie_jest_w_katalogu_i_na_dysku_z_wpisanym_produces(
    kokpit,
):
    _wejdz(kokpit)
    dialog = _nowy(kokpit)
    _pole(dialog, "Identyfikator").fill("nowy-z-ui")
    _pole(dialog, "Nazwa").fill("Nowy z interfejsu")
    _rola(dialog).select_option(value="author")
    _pole(dialog, "Konsumuje").fill("plan.md")
    _pole(dialog, "Produkuje").fill("raport.md, dziennik.md")
    _pole(dialog, "Wymaga").fill("smoke")
    _pole(dialog, "Brief").fill("Zrób raport.")

    _zapisz(kokpit.page, dialog, "POST")

    wpis = _lista_api(kokpit)["nowy-z-ui"]
    assert (wpis["name"], wpis["role"], wpis["consumes"], wpis["produces"], wpis["needs"],
            wpis["zakres"]) == ("Nowy z interfejsu", "author", ["plan.md"],
                                ["raport.md", "dziennik.md"], ["smoke"], "lokalny")
    assert "Zrób raport." in _plik(kokpit.repo, "nowy-z-ui").read_text(encoding="utf-8")
    kokpit.page.reload()
    expect(_kafelek(kokpit.page, "nowy-z-ui")).to_contain_text("dziennik.md", timeout=LIMIT_MS)


# gatherer tez nie ma prawa zapisu: regula zalezy od roli reviewer, nie od prawa zapisu
@pytest.mark.parametrize("nazwa_roli", ["author", "gatherer"])
def test_nowy_skill_bez_produces_poza_recenzentem_jest_odrzucony_z_komunikatem_przy_polu(
    kokpit, nazwa_roli,
):
    _wejdz(kokpit)
    zapisy = _zapisy(kokpit.page)
    dialog = _nowy(kokpit)
    _pole(dialog, "Identyfikator").fill("pusty")
    _pole(dialog, "Nazwa").fill("Pusty")
    _rola(dialog).select_option(value=nazwa_roli)
    _pole(dialog, "Brief").fill("Brief.")

    _przycisk(dialog, "Zapisz").click()

    produkuje = _pole(dialog, "Produkuje")
    expect(produkuje).to_have_accessible_description(
        re.compile(re.escape(BRAK_PRODUCES)), timeout=LIMIT_MS)
    expect(produkuje).to_have_attribute("aria-invalid", "true")
    kokpit.page.wait_for_timeout(500)    # czas na ewentualny, bledny zapis
    assert zapisy == []
    assert not _plik(kokpit.repo, "pusty").exists()


def test_recenzent_bez_produces_zapisuje_sie(kokpit):
    _wejdz(kokpit)
    dialog = _nowy(kokpit)
    _pole(dialog, "Identyfikator").fill("sam-osad")
    _pole(dialog, "Nazwa").fill("Sam osąd")
    _rola(dialog).select_option(value="reviewer")
    _pole(dialog, "Brief").fill("Brief.")

    _zapisz(kokpit.page, dialog, "POST")

    assert _plik(kokpit.repo, "sam-osad").is_file()
    assert _lista_api(kokpit)["sam-osad"]["produces"] == []


def test_edycja_usuwajaca_produces_autorowi_nie_rusza_pliku(kokpit):
    plik = _plik(kokpit.repo, "implementuj")
    przed = plik.read_bytes()
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")

    _pole(dialog, "Produkuje").fill("")
    _przycisk(dialog, "Zapisz").click()

    expect(_pole(dialog, "Produkuje")).to_have_accessible_description(
        re.compile(re.escape(BRAK_PRODUCES)), timeout=LIMIT_MS)
    kokpit.page.wait_for_timeout(500)
    assert plik.read_bytes() == przed


def test_duplikat_dostaje_nowe_id_w_nazwie_katalogu_i_we_frontmatterze_a_oryginal_zostaje(kokpit):
    plik = _plik(kokpit.repo, "implementuj")
    przed = plik.read_bytes()
    _wejdz(kokpit)
    _przycisk(_edytor(kokpit, "implementuj", "Implementuj"), "Duplikuj").click()
    dialog = kokpit.page.get_by_role("dialog", name="Nowy skill", exact=True)
    _pole(dialog, "Identyfikator").fill("implementuj-kopia")

    _zapisz(kokpit.page, dialog, "POST")

    kopia = _frontmatter(_plik(kokpit.repo, "implementuj-kopia"))
    assert (kopia["id"], kopia["produces"], kopia["consumes"]) == (
        "implementuj-kopia", ["zmiana.md"], ["plan.md"])
    assert plik.read_bytes() == przed


def test_brakujaca_capability_w_polu_wymaga_ostrzega_z_miejscem_uzupelnienia(kokpit):
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")

    _pole(dialog, "Wymaga").fill("e2e")

    expect(dialog).to_contain_text("brak e2e", timeout=LIMIT_MS)
    expect(dialog).to_contain_text(".cockpit/project.yaml")
    _zapisz(kokpit.page, dialog, "PUT")    # ostrzezenie, nie blokada
    assert _frontmatter(_plik(kokpit.repo, "implementuj"))["needs"] == ["e2e"]


# ------------------------------------------------------------------------- zapis na dysku

FRONTMATTER_BOGATY = (
    "# komentarz zostaje\n"
    "id: implementuj\n"
    "name: Implementuj\n"
    "role: author\n"
    "produces: [zmiana.md]   # po linii\n"
    "verdict:\n"
    "  pass: [ZGODNY]\n"
    "  fail: [BLAD]\n"
    "wlasny_klucz: zostaje\n"
)
BRIEF_TRUDNY = "Linia ze spacjami   \r\n\r\nDruga ✓ bez końcowej nowej linii"


# bez cudzyslowow YAML przyjalby to jako "Plan" z komentarzem: nazwa ucieta po cichu
NAZWA_ZE_ZNAKAMI = 'Plan #2: "szybki"'


def test_nazwa_ze_znakami_yaml_nowego_skilla_zapisuje_sie_w_calosci(kokpit):
    _wejdz(kokpit)
    dialog = _nowy(kokpit)
    _pole(dialog, "Identyfikator").fill("plan-2")
    _pole(dialog, "Nazwa").fill(NAZWA_ZE_ZNAKAMI)
    _rola(dialog).select_option(value="reviewer")
    _pole(dialog, "Brief").fill("Brief.")

    _zapisz(kokpit.page, dialog, "POST")

    assert _frontmatter(_plik(kokpit.repo, "plan-2"))["name"] == NAZWA_ZE_ZNAKAMI
    assert _lista_api(kokpit)["plan-2"]["name"] == NAZWA_ZE_ZNAKAMI


def test_nazwa_ze_znakami_yaml_edytowanego_skilla_zapisuje_sie_w_calosci(kokpit):
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")

    _pole(dialog, "Nazwa").fill(NAZWA_ZE_ZNAKAMI)
    _zapisz(kokpit.page, dialog, "PUT")

    assert _frontmatter(_plik(kokpit.repo, "implementuj"))["name"] == NAZWA_ZE_ZNAKAMI
    assert _lista_api(kokpit)["implementuj"]["name"] == NAZWA_ZE_ZNAKAMI


def _bogaty(kokpit) -> tuple[Path, bytes]:
    plik = _pisz(kokpit.repo, "implementuj",
                 "---\n" + FRONTMATTER_BOGATY + "---\n" + BRIEF_TRUDNY)
    _odswiez_katalog(kokpit)
    assert _lista_api(kokpit)["implementuj"]["problem"] is None
    return plik, plik.read_bytes()


def test_zmiana_samej_nazwy_zostawia_komentarze_werdykt_obce_klucze_i_brief_bajt_w_bajt(kokpit):
    plik, przed = _bogaty(kokpit)
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")

    _pole(dialog, "Nazwa").fill("Nowa nazwa")
    _zapisz(kokpit.page, dialog, "PUT")

    assert plik.read_bytes() in [
        przed.replace(b"name: Implementuj\n", b"name: " + nowa + b"\n")
        for nowa in (b"Nowa nazwa", b'"Nowa nazwa"', b"'Nowa nazwa'")]


def test_zmiana_samego_briefu_zostawia_frontmatter_bajt_w_bajt(kokpit):
    plik, _ = _bogaty(kokpit)
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")

    _pole(dialog, "Brief").fill("Zupełnie nowy brief.")
    _zapisz(kokpit.page, dialog, "PUT")

    tekst = plik.read_bytes().decode("utf-8")
    assert tekst.startswith("---\n" + FRONTMATTER_BOGATY + "---\n")
    assert "Zupełnie nowy brief." in tekst
    assert "Linia ze spacjami" not in tekst


def test_nazwa_zapisana_w_kilku_liniach_jest_podmieniona_w_calosci_albo_zapis_jest_zablokowany(
    kokpit,
):
    plik = _pisz(kokpit.repo, "implementuj",
                 "---\nid: implementuj\nname: >-\n  Długa\n  nazwa\nrole: author\n"
                 "produces: [zmiana.md]\n---\nBrief.\n")
    _odswiez_katalog(kokpit)
    przed = plik.read_bytes()
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Długa nazwa")
    zapisy = _zapisy(kokpit.page)

    _pole(dialog, "Nazwa").fill("Krótka")
    przycisk = _przycisk(dialog, "Zapisz")
    if przycisk.is_enabled():
        przycisk.click()
    kokpit.page.wait_for_timeout(1_500)

    if plik.read_bytes() == przed:
        assert zapisy == []
        expect(dialog.get_by_role("alert")).to_be_visible()
    else:
        assert _frontmatter(plik) == {
            "id": "implementuj", "name": "Krótka", "role": "author", "produces": ["zmiana.md"]}


def test_zapis_skilla_globalnego_zmienia_plik_w_domu_runnera_i_nie_tworzy_lokalnego(kokpit):
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "zbierz", "Zbierz notatki")

    _pole(dialog, "Nazwa").fill("Zbierz wszystko")
    _zapisz(kokpit.page, dialog, "PUT")

    assert _frontmatter(_plik(kokpit.dom, "zbierz"))["name"] == "Zbierz wszystko"
    assert not _plik(kokpit.repo, "zbierz").exists()


def test_zapisz_jako_lokalny_tworzy_plik_w_projekcie_a_globalny_zostaje_bajt_w_bajt(kokpit):
    przed = _plik(kokpit.dom, "zbierz").read_bytes()
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "zbierz", "Zbierz notatki")

    _pole(dialog, "Nazwa").fill("Zbierz tutaj")
    _zapisz(kokpit.page, dialog, "POST", "Zapisz jako lokalny w tym projekcie")

    assert _frontmatter(_plik(kokpit.repo, "zbierz"))["name"] == "Zbierz tutaj"
    assert _plik(kokpit.dom, "zbierz").read_bytes() == przed
    expect(_kafelek(kokpit.page, "zbierz").get_by_text("nadpisany", exact=True)).to_be_visible(
        timeout=LIMIT_MS)


def test_skill_spoza_katalogu_kokpitu_ma_niedostepne_zapisz_usun_i_przywroc_z_podanym_powodem(
    kokpit,
):
    _pisz(kokpit.repo, "obcy", _skill("obcy", "Obcy", "author", produces=["x.md"]),
          ".claude/skills")
    _pisz(kokpit.dom, "obcy", _skill("obcy", "Obcy globalny", "author", produces=["x.md"]))
    _odswiez_katalog(kokpit)
    assert _lista_api(kokpit)["obcy"]["zakres"] == "nadpisany"
    _wejdz(kokpit)

    dialog = _edytor(kokpit, "obcy", "Obcy")

    for nazwa in ("Zapisz", "Usuń", "Przywróć globalny"):
        przycisk = _przycisk(dialog, nazwa)
        expect(przycisk).to_be_disabled()
        expect(przycisk).to_have_accessible_description(re.compile(re.escape(".claude/skills")))


def test_runner_offline_przy_otwieraniu_edytora_to_komunikat_a_nie_pusty_formularz(kokpit):
    kokpit.page.route(re.compile(r"/api/skills/implementuj\?"), lambda route: route.fulfill(
        status=409, json={"detail": "runner jest offline"}))
    _wejdz(kokpit)

    _przycisk(_kafelek(kokpit.page, "implementuj"), "Edytuj skill implementuj").click(
        timeout=LIMIT_MS)

    dialog = kokpit.page.get_by_role("dialog", name="Skill implementuj", exact=True)
    expect(dialog).to_contain_text("runner jest offline", timeout=LIMIT_MS)
    expect(_pole(dialog, "Nazwa")).to_have_count(0)
    expect(_przycisk(dialog, "Zapisz")).to_have_count(0)


def test_odmowa_uprawnien_przy_zapisie_jest_widoczna_w_edytorze(kokpit):
    def odmowa(route):
        if route.request.method == "PUT":
            route.fulfill(status=403, json={"detail": "brak uprawnien do edycji definicji"})
        else:
            route.continue_()

    kokpit.page.route(re.compile(r"/api/skills/implementuj\?"), odmowa)
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")

    _pole(dialog, "Nazwa").fill("Inna")
    _przycisk(dialog, "Zapisz").click()

    expect(dialog).to_contain_text("brak uprawnien do edycji definicji", timeout=LIMIT_MS)
    expect(_pole(dialog, "Nazwa")).to_have_value("Inna")    # wpisane dane nie gina


@pytest.mark.parametrize("wiersze", [
    "produces:\n  # opis\n  - zmiana.md\n",
    "produces: [zmiana.md,  # opis\n  drugi.md]\n",
], ids=["komentarz_w_bloku", "komentarz_w_pierwszej_linii_listy"])
def test_zmiana_pola_ktora_zgubilaby_komentarz_jest_odmowa_i_plik_zostaje_nietkniety(
    kokpit, wiersze,
):
    plik = _pisz(kokpit.repo, "implementuj",
                 "---\nid: implementuj\nname: Implementuj\nrole: author\n" + wiersze
                 + "---\nBrief.\n")
    _odswiez_katalog(kokpit)
    przed = plik.read_bytes()
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")
    zapisy = _zapisy(kokpit.page)

    _pole(dialog, "Produkuje").fill("inna.md")
    _przycisk(dialog, "Zapisz").click()

    expect(dialog).to_contain_text(
        "Nie potrafię bezpiecznie zmienić pola „produces”", timeout=LIMIT_MS)
    kokpit.page.wait_for_timeout(500)    # czas na ewentualny, bledny zapis
    assert zapisy == []
    assert plik.read_bytes() == przed


def test_zmiana_produces_zachowuje_komentarz_po_tej_samej_linii(kokpit):
    plik, przed = _bogaty(kokpit)
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")

    _pole(dialog, "Produkuje").fill("inna.md")
    _zapisz(kokpit.page, dialog, "PUT")

    assert plik.read_bytes() == przed.replace(
        b"produces: [zmiana.md]   # po linii\n", b"produces: [inna.md]   # po linii\n")


def test_nadpisanego_skilla_nie_da_sie_usunac_bez_pokazania_roznicy_a_powod_jest_opisany(kokpit):
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "ocen-plan", "Oceń plan repozytorium")

    usun = _przycisk(dialog, "Usuń")
    expect(usun).to_be_disabled()
    expect(usun).to_have_accessible_description(re.compile("nadpisuje globalny"))
    # to nie plik spoza .cockpit/skills blokuje usuwanie: przywrocenie jest dostepne
    expect(_przycisk(dialog, "Przywróć globalny")).to_be_enabled()


def test_w_trakcie_zapisu_edytora_nie_da_sie_zamknac_i_odmowa_zapisu_jest_widoczna(kokpit):
    _wejdz(kokpit)
    page = kokpit.page
    dialog = _edytor(kokpit, "implementuj", "Implementuj")
    wstrzymane, _ = _wstrzymaj(page, re.compile(r"/api/skills/implementuj\?"))

    _pole(dialog, "Nazwa").fill("Inna")
    _przycisk(dialog, "Zapisz").click()
    _poczekaj_na_zadanie(page, wstrzymane)

    expect(_przycisk(dialog, "Zamknij")).to_be_disabled()
    page.keyboard.press("Escape")
    page.keyboard.press("Escape")    # powtorzony Escape omija preventDefault z onCancel
    page.wait_for_timeout(500)    # zdarzenie `close` przychodzi asynchronicznie
    expect(dialog).to_be_visible()

    wstrzymane[0].fulfill(status=403, json={"detail": "brak uprawnien do edycji definicji"})

    expect(dialog).to_contain_text("brak uprawnien do edycji definicji", timeout=LIMIT_MS)
    expect(_pole(dialog, "Nazwa")).to_have_value("Inna")
    _przycisk(dialog, "Zamknij").click()
    expect(dialog).to_have_count(0)


# ------------------------------------------------------------------------- odswiez katalog

def _komunikat(page, tekst: str):
    return page.get_by_role("status").filter(has_text=tekst)


def test_odswiezenie_ktore_nie_zmienilo_katalogu_projektu_jest_opisane_jako_nieodswiezone(kokpit):
    _wejdz(kokpit)
    page = kokpit.page
    expect(_kafelek(page, "implementuj")).to_be_visible(timeout=LIMIT_MS)
    nieodswiezone = _komunikat(page, "Katalogu tego projektu nie odświeżono")
    # sukces trasy bez skutku w projekcie, jak przy odswiezeniu przez inny runner zespolu
    page.route("**/api/katalog/odswiez", lambda route: route.fulfill(json={}))

    _przycisk(page, "Odśwież katalog").click()
    expect(nieodswiezone).to_be_visible(timeout=LIMIT_MS)

    page.unroute("**/api/katalog/odswiez")
    _pisz(kokpit.repo, "swiezy", _skill("swiezy", "Świeży", "author", produces=["x.md"]))
    _przycisk(page, "Odśwież katalog").click()

    expect(_kafelek(page, "swiezy")).to_be_visible(timeout=LIMIT_MS)
    expect(_przycisk(page, "Odśwież katalog")).to_be_enabled(timeout=LIMIT_MS)
    expect(nieodswiezone).to_have_count(0)


# ------------------------------------------------------------------- ostrzezenie o workflow

def _workflowy_z_hotfixem(kokpit) -> None:
    """`Hotfix`: konsument `zmiana.md` za krokiem posrednim. `Wydanie`: ten sam konsument, ale
    drugi przodek tez daje `zmiana.md`. `Porzadki`: uzywa skilla, nikt nie konsumuje."""
    _pisz(kokpit.repo, "sprawdz-zmiane", _skill(
        "sprawdz-zmiane", "Sprawdź zmianę", "reviewer", consumes=["zmiana.md"],
        produces=["werdykt.md"]))
    _pisz(kokpit.repo, "popraw", _skill("popraw", "Popraw", "author", produces=["zmiana.md"]))
    katalog = kokpit.repo / ".cockpit" / "workflows"
    for nazwa, kroki in {
        "Hotfix": "  a: {skill: implementuj}\n  b: {skill: zbierz, needs: [a]}\n"
                  "  c: {skill: sprawdz-zmiane, needs: [b]}\n",
        "Wydanie": "  a: {skill: implementuj}\n  b: {skill: popraw}\n"
                   "  c: {skill: sprawdz-zmiane, needs: [a, b]}\n",
        "Porzadki": "  a: {skill: implementuj}\n",
    }.items():
        (katalog / f"{nazwa}.yaml").write_text(f"name: {nazwa}\nsteps:\n{kroki}")
    _odswiez_katalog(kokpit)


def _braki_hotfixa(kokpit) -> list[str]:
    odp = _api(kokpit, f"/api/workflows/Hotfix/validate?project={kokpit.projekt}")
    return [p["komunikat"] for p in odp["problemy"] if "zmiana.md" in p["komunikat"]]


def _ostrzezenie(dialog):
    return dialog.get_by_role("region", name="Ostrzeżenie o workflow", exact=True)


def test_zmiana_produces_pokazuje_przed_zapisem_workflow_hotfix_i_tylko_te_ktore_sie_zepsuja(
    kokpit,
):
    _workflowy_z_hotfixem(kokpit)
    assert _braki_hotfixa(kokpit) == []
    plik = _plik(kokpit.repo, "implementuj")
    przed = plik.read_bytes()
    _wejdz(kokpit)
    zapisy = _zapisy(kokpit.page)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")
    expect(dialog.get_by_text("Hotfix")).to_have_count(0)

    _pole(dialog, "Produkuje").fill("inna.md")
    _pole(dialog, "Produkuje").press("Tab")

    ostrzezenie = _ostrzezenie(dialog)
    expect(ostrzezenie).to_contain_text("Hotfix", timeout=LIMIT_MS)
    expect(ostrzezenie).not_to_contain_text("Wydanie")
    expect(ostrzezenie).not_to_contain_text("Porzadki")
    assert zapisy == []
    assert plik.read_bytes() == przed
    _zapisz(kokpit.page, dialog, "PUT")     # ostrzezenie nie blokuje
    assert _braki_hotfixa(kokpit), "zasiew: po zapisie Hotfix mial przestac sie walidowac"


def _plik_nowszy_niz_katalog(kokpit, w_katalogu: str, na_dysku: str) -> tuple[Path, bytes]:
    """Katalog zna `implementuj` w wersji `w_katalogu`, a plik zmienil sie juz po odswiezeniu."""
    _pisz(kokpit.repo, "implementuj", w_katalogu)
    _workflowy_z_hotfixem(kokpit)
    plik = _pisz(kokpit.repo, "implementuj", na_dysku)
    return plik, plik.read_bytes()


def test_usuniecie_artefaktu_dodanego_po_odswiezeniu_katalogu_ostrzega_o_hotfixie(kokpit):
    plik, przed = _plik_nowszy_niz_katalog(kokpit, *(
        _skill("implementuj", "Implementuj", "author", consumes=["plan.md"], produces=[artefakt])
        for artefakt in ("stare.md", "zmiana.md")))
    wpis = _lista_api(kokpit)["implementuj"]
    assert (wpis["problem"], wpis["produces"]) == (None, ["stare.md"]), wpis
    _wejdz(kokpit)
    zapisy = _zapisy(kokpit.page)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")
    expect(_pole(dialog, "Produkuje")).to_have_value("zmiana.md")    # formularz pokazuje dysk

    _pole(dialog, "Produkuje").fill("inna.md")

    _ma_ostrzezenie(dialog, PRZESTANA, "Hotfix")
    expect(_ostrzezenie(dialog)).not_to_contain_text("Wydanie")
    expect(_ostrzezenie(dialog)).not_to_contain_text(NIE_SPRAWDZONO)
    assert zapisy == []
    assert plik.read_bytes() == przed


def test_zmiana_roli_na_recenzenta_porownuje_z_rola_z_pliku_a_nie_ze_starym_katalogiem(kokpit):
    plik, przed = _plik_nowszy_niz_katalog(kokpit, *(
        _skill("implementuj", "Implementuj", rola, consumes=["plan.md"], produces=["zmiana.md"],
               needs=["smoke"])
        for rola in ("reviewer", "author")))
    wpis = _lista_api(kokpit)["implementuj"]
    assert (wpis["problem"], wpis["role"], wpis["needs"]) == (None, "reviewer", ["smoke"]), wpis
    _wejdz(kokpit)
    zapisy = _zapisy(kokpit.page)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")
    expect(_rola(dialog)).to_have_value("author")    # formularz pokazuje dysk

    _rola(dialog).select_option(value="reviewer")

    _ma_ostrzezenie(dialog, PRZESTANA, "Hotfix")
    expect(_ostrzezenie(dialog)).not_to_contain_text(NIE_SPRAWDZONO)
    assert zapisy == []
    assert plik.read_bytes() == przed


@pytest.mark.parametrize("status", [500, 409])
def test_bez_listy_workflow_edytor_mowi_ze_wplywu_nie_sprawdzono(kokpit, status):
    _workflowy_z_hotfixem(kokpit)
    kokpit.page.route(WORKFLOWY, lambda route: route.fulfill(
        status=status, json={"detail": "awaria"}))
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")

    _pole(dialog, "Produkuje").fill("inna.md")
    _pole(dialog, "Produkuje").press("Tab")

    expect(_ostrzezenie(dialog)).to_contain_text(NIE_SPRAWDZONO, timeout=LIMIT_MS)
    expect(dialog).not_to_contain_text("nic się nie zepsuje")


def test_nieodczytany_jeden_workflow_to_nie_sprawdzono_z_jego_nazwa_a_nie_czysto(kokpit):
    _workflowy_z_hotfixem(kokpit)
    kokpit.page.route(re.compile(r"/api/workflows/Hotfix[/?]"), lambda route: route.fulfill(
        status=500, json={"detail": "awaria"}))
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")

    _pole(dialog, "Produkuje").fill("inna.md")
    _pole(dialog, "Produkuje").press("Tab")

    expect(_ostrzezenie(dialog)).to_contain_text(NIE_SPRAWDZONO, timeout=LIMIT_MS)
    expect(_ostrzezenie(dialog)).to_contain_text("Hotfix")


def test_workflow_ze_skillem_spoza_listy_skilli_to_nie_sprawdzono_a_nie_czysto(kokpit):
    _workflowy_z_hotfixem(kokpit)

    def bez_konsumenta(route):
        dane = route.fetch().json()
        dane["skille"] = [s for s in dane["skille"] if s["id"] != "sprawdz-zmiane"]
        route.fulfill(json=dane)

    kokpit.page.route(LISTA_SKILLI, bez_konsumenta)
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")

    _pole(dialog, "Produkuje").fill("inna.md")

    ostrzezenie = _ostrzezenie(dialog)
    expect(ostrzezenie).to_contain_text(NIE_SPRAWDZONO, timeout=LIMIT_MS)
    expect(ostrzezenie).to_contain_text("Hotfix")
    expect(ostrzezenie).not_to_contain_text("Porzadki")    # tam jest tylko edytowany skill


def test_gdy_listy_skilli_nie_udalo_sie_pobrac_zaden_workflow_nie_jest_uznany_za_sprawdzony(kokpit):
    _workflowy_z_hotfixem(kokpit)
    _wejdz(kokpit)
    page = kokpit.page
    expect(_kafelek(page, "implementuj")).to_be_visible(timeout=LIMIT_MS)
    wstrzymane, pusc = _wstrzymaj(page, "**/api/katalog/odswiez")
    _przycisk(page, "Odśwież katalog").click()
    _poczekaj_na_zadanie(page, wstrzymane)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")
    page.route(LISTA_SKILLI, lambda route: route.fulfill(status=500, json={"detail": "awaria"}))

    pusc()
    expect(page.get_by_text("Nie udało się pobrać skilli")).to_have_count(1, timeout=LIMIT_MS)
    _pole(dialog, "Produkuje").fill("inna.md")

    ostrzezenie = _ostrzezenie(dialog)
    expect(ostrzezenie).to_contain_text(NIE_SPRAWDZONO, timeout=LIMIT_MS)
    # `Porzadki` ma tylko edytowany skill: o nim decyduje wylacznie brak listy
    expect(ostrzezenie).to_contain_text("Porzadki")
    expect(ostrzezenie).to_contain_text("Hotfix")


def _ma_ostrzezenie(dialog, prefiks: str, nazwa: str) -> None:
    """Nazwa workflow stoi w TYM zdaniu ostrzezenia, nie gdziekolwiek w regionie."""
    expect(_ostrzezenie(dialog)).to_contain_text(
        re.compile(rf"{re.escape(prefiks)}: [^.]*{nazwa}"), timeout=LIMIT_MS)


PRZESTANA = "Po zapisie przestaną się walidować"


def _problemy(kokpit, workflow: str) -> list[dict]:
    return _api(kokpit, f"/api/workflows/{workflow}/validate?project={kokpit.projekt}")["problemy"]


def _kody_u_runnera(kokpit, workflow: str) -> set[str]:
    """Produkcyjny walidator na plikach z dysku, jak przy starcie runu: `/validate` kokpitu nie zna
    `needs` skilli, wiec blad roli bez prawa zapisu widac dopiero tutaj."""
    wczytany, _ = wczytaj_workflow(kokpit.repo / ".cockpit" / "workflows" / f"{workflow}.yaml")
    rejestr = rozstrzygnij_rejestr(kokpit.repo, kokpit.dom)
    return {p.kod for p in waliduj_workflow(wczytany, rejestr, kokpit.dom)}


def test_zmiana_roli_na_recenzenta_przy_skillu_wymagajacym_capability_pokazuje_przed_zapisem_hotfix(
    kokpit,
):
    _pisz(kokpit.repo, "implementuj", _skill(
        "implementuj", "Implementuj", "author", consumes=["plan.md"], produces=["zmiana.md"],
        needs=["smoke"]))
    _workflowy_z_hotfixem(kokpit)
    plik = _plik(kokpit.repo, "implementuj")
    przed = plik.read_bytes()
    _wejdz(kokpit)
    zapisy = _zapisy(kokpit.page)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")

    _rola(dialog).select_option(value="reviewer")

    _ma_ostrzezenie(dialog, PRZESTANA, "Hotfix")
    # author i reviewer maja ten sam tier: nie ma czego "nie sprawdzic"
    expect(_ostrzezenie(dialog)).not_to_contain_text(NIE_SPRAWDZONO)
    expect(_ostrzezenie(dialog)).not_to_contain_text(WORKFLOW)
    assert zapisy == []
    assert plik.read_bytes() == przed
    _zapisz(kokpit.page, dialog, "PUT")
    assert "capability_bez_uprawnien_roli" in _kody_u_runnera(kokpit, "Hotfix")


def test_dopisanie_capability_recenzentowi_pokazuje_przed_zapisem_workflow_ktory_go_uzywa(kokpit):
    _workflowy_z_hotfixem(kokpit)
    plik = _plik(kokpit.repo, "sprawdz-zmiane")
    przed = plik.read_bytes()
    _wejdz(kokpit)
    zapisy = _zapisy(kokpit.page)
    dialog = _edytor(kokpit, "sprawdz-zmiane", "Sprawdź zmianę")

    _pole(dialog, "Wymaga").fill("smoke")

    _ma_ostrzezenie(dialog, PRZESTANA, "Hotfix")
    expect(_ostrzezenie(dialog)).not_to_contain_text("Porzadki")    # tam recenzenta nie ma
    assert zapisy == []
    assert plik.read_bytes() == przed
    _zapisz(kokpit.page, dialog, "PUT")
    assert "capability_bez_uprawnien_roli" in _kody_u_runnera(kokpit, "Hotfix")


def _workflow_notatki(kokpit) -> None:
    """`Notatki`: za krokiem globalnego `zbierz` stoi konsument `notatki.md`."""
    _pisz(kokpit.repo, "czytaj-notatki", _skill(
        "czytaj-notatki", "Czytaj notatki", "reviewer", consumes=["notatki.md"],
        produces=["streszczenie.md"]))
    (kokpit.repo / ".cockpit" / "workflows" / "Notatki.yaml").write_text(
        "name: Notatki\nsteps:\n  a: {skill: zbierz}\n"
        "  b: {skill: czytaj-notatki, needs: [a]}\n")
    _odswiez_katalog(kokpit)
    assert not [p for p in _problemy(kokpit, "Notatki") if "notatki.md" in p["komunikat"]]


def test_nowy_skill_o_identyfikatorze_globalnego_pokazuje_workflow_ktory_straci_artefakt(kokpit):
    _workflowy_z_hotfixem(kokpit)
    _workflow_notatki(kokpit)
    _wejdz(kokpit)
    zapisy = _zapisy(kokpit.page)
    dialog = _nowy(kokpit)

    _pole(dialog, "Identyfikator").fill("zbierz")
    _pole(dialog, "Nazwa").fill("Zbierz po swojemu")
    _rola(dialog).select_option(value="gatherer")    # ten sam tier co przeslaniany
    _pole(dialog, "Produkuje").fill("inne.md")
    _pole(dialog, "Brief").fill("Brief.")

    _ma_ostrzezenie(dialog, PRZESTANA, "Notatki")
    expect(_ostrzezenie(dialog)).not_to_contain_text("Hotfix")    # nikt tam nie czyta notatek
    expect(_ostrzezenie(dialog)).not_to_contain_text(NIE_SPRAWDZONO)
    assert zapisy == []
    assert not _plik(kokpit.repo, "zbierz").exists()
    _zapisz(kokpit.page, dialog, "POST")
    assert [p for p in _problemy(kokpit, "Notatki") if "notatki.md" in p["komunikat"]]


def test_duplikat_innego_skilla_o_identyfikatorze_globalnego_pokazuje_workflow_ktory_straci_artefakt(
    kokpit,
):
    _workflow_notatki(kokpit)
    _wejdz(kokpit)
    zapisy = _zapisy(kokpit.page)
    _przycisk(_edytor(kokpit, "implementuj", "Implementuj"), "Duplikuj").click()
    dialog = kokpit.page.get_by_role("dialog", name="Nowy skill", exact=True)

    # `Produkuje` zostaje jak w zrodle: liczy sie roznica wobec przeslanianego, nie wobec zrodla
    _pole(dialog, "Identyfikator").fill("zbierz")
    _rola(dialog).select_option(value="gatherer")

    _ma_ostrzezenie(dialog, PRZESTANA, "Notatki")
    expect(_ostrzezenie(dialog)).not_to_contain_text(NIE_SPRAWDZONO)
    assert zapisy == []
    assert not _plik(kokpit.repo, "zbierz").exists()
    _zapisz(kokpit.page, dialog, "POST")
    assert [p for p in _problemy(kokpit, "Notatki") if "notatki.md" in p["komunikat"]]


def test_zmiana_tieru_roli_przy_kroku_z_wpisanym_tierem_to_nie_sprawdzono_a_nie_czysto(kokpit):
    (kokpit.repo / ".cockpit" / "workflows" / "Tierowy.yaml").write_text(
        "name: Tierowy\nsteps:\n  a: {skill: implementuj, tier: judgment}\n")
    _odswiez_katalog(kokpit)
    struktura = _api(kokpit, f"/api/workflows/Tierowy?project={kokpit.projekt}")
    assert struktura["niepoprawne"] == [] and len(struktura["kroki"]) == 1, struktura
    assert not any("tier" in p["komunikat"] for p in _problemy(kokpit, "Tierowy"))
    _wejdz(kokpit)
    zapisy = _zapisy(kokpit.page)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")

    _rola(dialog).select_option(value="executor")

    _ma_ostrzezenie(dialog, NIE_SPRAWDZONO, "Tierowy")
    expect(_ostrzezenie(dialog)).not_to_contain_text("Żaden workflow")
    assert zapisy == []
    _zapisz(kokpit.page, dialog, "PUT")
    assert any("tier" in p["komunikat"] for p in _problemy(kokpit, "Tierowy"))


# ----------------------------------------------- komentarze wokol podmienianych pol i podpowiedzi

def _zasiej_implementuj(kokpit, wiersze: str, nazwa: str) -> tuple[Path, bytes]:
    plik = _pisz(kokpit.repo, "implementuj",
                 "---\nid: implementuj\n" + wiersze + "---\nBrief.\n")
    _odswiez_katalog(kokpit)
    wpis = _lista_api(kokpit)["implementuj"]
    assert (wpis["problem"], wpis["name"]) == (None, nazwa), wpis
    return plik, plik.read_bytes()


@pytest.mark.parametrize(("nazwa_yaml", "w_katalogu", "w_polu"), [
    (">-\n    Długa\n    nazwa\n", "Długa nazwa", "Długa nazwa"),
    # pusta linia na poczatku nalezy do nazwy; jednoliniowe pole przegladarki jej nie pokazuje
    (">-\n\n    Długa\n", "\nDługa", "Długa"),
], ids=["dwie_linie", "pusta_linia_na_poczatku"])
def test_komentarz_pod_nazwa_w_kilku_liniach_plytszy_niz_jej_tresc_nie_ginie_po_cichu(
    kokpit, nazwa_yaml, w_katalogu, w_polu,
):
    plik, przed = _zasiej_implementuj(
        kokpit,
        f"name: {nazwa_yaml}  # uwaga\nrole: author\nproduces: [zmiana.md]\n",
        w_katalogu)
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", w_polu)
    zapisy = _zapisy(kokpit.page)

    _pole(dialog, "Nazwa").fill("Krótka")
    _przycisk(dialog, "Zapisz").click()

    expect(dialog).to_contain_text(
        "Nie potrafię bezpiecznie zmienić pola „name”", timeout=LIMIT_MS)
    kokpit.page.wait_for_timeout(500)    # czas na ewentualny, bledny zapis
    assert zapisy == []
    assert plik.read_bytes() == przed


def test_krzyzyk_bedacy_trescia_nazwy_w_kilku_liniach_nie_blokuje_zapisu(kokpit):
    plik, przed = _zasiej_implementuj(
        kokpit, "name: >-\n  Plan\n  # 2\nrole: author\nproduces: [zmiana.md]\n", "Plan # 2")
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Plan # 2")

    _pole(dialog, "Nazwa").fill("Krótka")
    _zapisz(kokpit.page, dialog, "PUT")

    assert plik.read_bytes() == przed.replace(
        "name: >-\n  Plan\n  # 2\n".encode(), "name: Krótka\n".encode())


def test_komentarz_w_linii_klucza_nad_lista_w_bloku_zostaje_po_zmianie_listy(kokpit):
    plik, przed = _zasiej_implementuj(
        kokpit, "name: Implementuj\nrole: author\nproduces:   # opis\n  - zmiana.md\n",
        "Implementuj")
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")

    _pole(dialog, "Produkuje").fill("inna.md")
    _zapisz(kokpit.page, dialog, "PUT")

    assert plik.read_bytes() == przed.replace(
        b"produces:   # opis\n  - zmiana.md\n", b"produces: [inna.md]   # opis\n")


def test_pole_wymaga_podpowiada_capabilities_zdefiniowane_w_projekcie(kokpit):
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")

    expect(_pole(dialog, "Wymaga")).to_have_accessible_description(
        re.compile(r"\bsmoke\b"), timeout=LIMIT_MS)


# ------------------------------------------------------------------------------------ usun

@pytest.mark.parametrize(("skill_id", "nazwa", "w_domu"), [
    ("implementuj", "Implementuj", False), ("zbierz", "Zbierz notatki", True),
], ids=["lokalny", "globalny"])
def test_usuniecie_skilla_nastepuje_dopiero_po_potwierdzeniu(kokpit, skill_id, nazwa, w_domu):
    plik = _plik(kokpit.dom if w_domu else kokpit.repo, skill_id)
    _wejdz(kokpit)
    zapisy = _zapisy(kokpit.page)
    dialog = _edytor(kokpit, skill_id, nazwa)
    potwierdzenie = dialog.get_by_role("alertdialog", name=f"Usunąć skill {skill_id}?", exact=True)

    _przycisk(dialog, "Usuń").click()
    expect(potwierdzenie).to_be_visible(timeout=LIMIT_MS)
    _przycisk(potwierdzenie, "Anuluj").click()
    expect(potwierdzenie).to_have_count(0)
    assert zapisy == []
    assert plik.is_file()

    _przycisk(dialog, "Usuń").click()
    _przycisk(potwierdzenie, "Usuń skill").click()

    expect(_kafelek(kokpit.page, skill_id)).to_have_count(0, timeout=LIMIT_MS)
    assert not plik.exists()


@pytest.mark.parametrize(("skill_id", "nazwa", "otworz", "tytul", "potwierdz"), [
    ("implementuj", "Implementuj", "Usuń", "Usunąć skill implementuj?", "Usuń skill"),
    ("ocen-plan", "Oceń plan repozytorium", "Przywróć globalny",
     "Przywrócić globalny skill ocen-plan?", PRZYWROC),
], ids=["usun", "przywroc_globalny"])
def test_w_trakcie_wyslanego_usuwania_nie_da_sie_kliknac_anuluj(
    kokpit, skill_id, nazwa, otworz, tytul, potwierdz,
):
    _wejdz(kokpit)
    page = kokpit.page
    dialog = _edytor(kokpit, skill_id, nazwa)
    _przycisk(dialog, otworz).click()
    potwierdzenie = dialog.get_by_role("alertdialog", name=tytul, exact=True)
    expect(_przycisk(potwierdzenie, potwierdz)).to_be_enabled(timeout=LIMIT_MS)
    anuluj = _przycisk(potwierdzenie, "Anuluj")
    expect(anuluj).to_be_enabled()
    # tylko DELETE: odczyty maja `scope=global` albo sa bez `scope`
    wstrzymane, pusc = _wstrzymaj(
        page, re.compile(rf"/api/skills/{skill_id}\?[^#]*scope=project"))

    _przycisk(potwierdzenie, potwierdz).click()
    _poczekaj_na_zadanie(page, wstrzymane)

    expect(anuluj).to_be_disabled(timeout=LIMIT_MS)
    assert _plik(kokpit.repo, skill_id).is_file()
    pusc()
    expect(page.get_by_role("dialog")).to_have_count(0, timeout=LIMIT_MS)
    assert not _plik(kokpit.repo, skill_id).exists()


# ------------------------------------------------------------------------ przywroc globalny

def _przywracanie(kokpit):
    dialog = _edytor(kokpit, "ocen-plan", "Oceń plan repozytorium")
    _przycisk(dialog, "Przywróć globalny").click()
    potwierdzenie = dialog.get_by_role(
        "alertdialog", name="Przywrócić globalny skill ocen-plan?", exact=True)
    expect(potwierdzenie).to_be_visible(timeout=LIMIT_MS)
    return potwierdzenie


def test_przywrocenie_globalnego_pokazuje_roznice_i_usuwa_tylko_plik_lokalny(kokpit):
    lokalny, globalny = _plik(kokpit.repo, "ocen-plan"), _plik(kokpit.dom, "ocen-plan")
    przed = globalny.read_bytes()
    _wejdz(kokpit)
    potwierdzenie = _przywracanie(kokpit)

    # roznica obejmuje brief i frontmatter obu wersji
    for napis in (BRIEF_LOKALNY.strip(), BRIEF_GLOBALNY.strip(), "Oceń plan repozytorium",
                  "Oceń plan ogólnie"):
        expect(potwierdzenie).to_contain_text(napis, timeout=LIMIT_MS)
    _przycisk(potwierdzenie, "Anuluj").click()
    assert lokalny.is_file()

    _przycisk(kokpit.page.get_by_role("dialog", name="Skill ocen-plan", exact=True),
              "Przywróć globalny").click()
    _przycisk(potwierdzenie, PRZYWROC).click(timeout=LIMIT_MS)

    expect(_kafelek(kokpit.page, "ocen-plan").get_by_text("globalny", exact=True)).to_be_visible(
        timeout=LIMIT_MS)
    assert not lokalny.exists()
    assert globalny.read_bytes() == przed
    expect(kokpit.page.get_by_role("dialog")).to_have_count(0)
    expect(_komunikat(kokpit.page, "usunięty, ale")).to_have_count(0)


def test_gdy_po_przywroceniu_wygrywa_inna_wersja_niz_globalna_komunikat_podaje_jej_plik(kokpit):
    inny = _pisz(kokpit.repo, "ocen-plan", _skill(
        "ocen-plan", "Oceń plan z .claude", "reviewer", produces=["ocena.md"]), ".claude/skills")
    _odswiez_katalog(kokpit)
    lokalny, globalny = _plik(kokpit.repo, "ocen-plan"), _plik(kokpit.dom, "ocen-plan")
    przed = inny.read_bytes(), globalny.read_bytes()
    _wejdz(kokpit)
    potwierdzenie = _przywracanie(kokpit)

    _przycisk(potwierdzenie, PRZYWROC).click(timeout=LIMIT_MS)

    expect(_komunikat(kokpit.page, ".claude/skills/ocen-plan/SKILL.md")).to_be_visible(
        timeout=LIMIT_MS)
    assert not lokalny.exists()
    assert (inny.read_bytes(), globalny.read_bytes()) == przed


def test_przed_odczytem_wersji_globalnej_nie_da_sie_potwierdzic_przywrocenia(kokpit):
    wstrzymane, pusc = _wstrzymaj(kokpit.page, ODCZYT_GLOBALNEJ)
    _wejdz(kokpit)
    # czekanie na zadanie: inaczej `pusc()` moze wyprzedzic handler trasy
    with kokpit.page.expect_request(ODCZYT_GLOBALNEJ, timeout=LIMIT_MS):
        potwierdzenie = _przywracanie(kokpit)

    expect(_przycisk(potwierdzenie, PRZYWROC)).to_be_disabled()
    assert _plik(kokpit.repo, "ocen-plan").is_file()

    pusc()

    expect(_przycisk(potwierdzenie, PRZYWROC)).to_be_enabled(timeout=LIMIT_MS)
    assert wstrzymane, "odczyt globalnej nie szedl przez ?scope=global"


def test_nieudany_odczyt_wersji_globalnej_to_blad_i_zablokowane_potwierdzenie(kokpit):
    _wejdz(kokpit)
    expect(_kafelek(kokpit.page, "ocen-plan")).to_be_visible(timeout=LIMIT_MS)
    _plik(kokpit.dom, "ocen-plan").unlink()    # katalog nadal mowi "nadpisany"

    potwierdzenie = _przywracanie(kokpit)

    expect(potwierdzenie).to_contain_text(BLAD_GLOBALNEJ, timeout=LIMIT_MS)
    expect(potwierdzenie).not_to_contain_text("Brak różnic")
    expect(_przycisk(potwierdzenie, PRZYWROC)).to_be_disabled()
    assert _plik(kokpit.repo, "ocen-plan").is_file()


# ------------------------------------------- id spoza listy skilli (katalog starszy niz dysk)

NIKT_NIE_UZYWA = "nikt-nie-uzywa"


def _workflow(kokpit, nazwa: str, kroki: str) -> None:
    (kokpit.repo / ".cockpit" / "workflows" / f"{nazwa}.yaml").write_text(
        f"name: {nazwa}\nsteps:\n{kroki}")


def _struktura(kokpit, nazwa: str) -> dict:
    return _api(kokpit, f"/api/workflows/{nazwa}?project={kokpit.projekt}")


def _globalny_dopisany_bez_odswiezenia(kokpit) -> None:
    """`Archiwum` uzywa globalnego `archiwizuj`, ktorego katalog kokpitu jeszcze nie zna."""
    _pisz(kokpit.dom, "archiwizuj",
          _skill("archiwizuj", "Archiwizuj", "gatherer", produces=["archiwum.md"]))
    _workflow(kokpit, "Archiwum", "  a: {skill: archiwizuj}\n")
    assert "archiwizuj" not in _lista_api(kokpit)
    struktura = _struktura(kokpit, "Archiwum")
    assert struktura["niepoprawne"] == [], struktura
    assert [k["skill"] for k in struktura["kroki"]] == ["archiwizuj"], struktura


def _wypelnij_nowy(dialog, skill_id: str) -> None:
    _pole(dialog, "Identyfikator").fill(skill_id)
    _pole(dialog, "Nazwa").fill("Po swojemu")
    _rola(dialog).select_option(value="gatherer")
    _pole(dialog, "Produkuje").fill("inne.md")
    _pole(dialog, "Brief").fill("Brief.")


def test_nowy_skill_o_identyfikatorze_spoza_katalogu_uzywanym_przez_workflow_to_nie_sprawdzono(
    kokpit,
):
    _globalny_dopisany_bez_odswiezenia(kokpit)
    _wejdz(kokpit)
    zapisy = _zapisy(kokpit.page)
    dialog = _nowy(kokpit)

    _wypelnij_nowy(dialog, "archiwizuj")

    _ma_ostrzezenie(dialog, NIE_SPRAWDZONO, "Archiwum")
    assert zapisy == []
    assert not _plik(kokpit.repo, "archiwizuj").exists()


def test_duplikat_o_identyfikatorze_spoza_katalogu_uzywanym_przez_workflow_to_nie_sprawdzono(
    kokpit,
):
    _globalny_dopisany_bez_odswiezenia(kokpit)
    _wejdz(kokpit)
    zapisy = _zapisy(kokpit.page)
    _przycisk(_edytor(kokpit, "implementuj", "Implementuj"), "Duplikuj").click()
    dialog = kokpit.page.get_by_role("dialog", name="Nowy skill", exact=True)

    _pole(dialog, "Identyfikator").fill("archiwizuj")

    _ma_ostrzezenie(dialog, NIE_SPRAWDZONO, "Archiwum")
    assert zapisy == []
    assert not _plik(kokpit.repo, "archiwizuj").exists()


@pytest.fixture
def kokpit_bez_katalogu(zalogowana_strona, adres_kokpitu, token_runnera, tmp_path):
    """Projekt z globalnym `zbierz` uzytym w `Notatki`, ktorego katalogu nikt nie odswiezyl."""
    repo = _repozytorium(tmp_path / "projekt", WORKFLOW)
    dom = tmp_path / "runner" / "dom"
    _pisz(dom, "zbierz", _skill("zbierz", "Zbierz notatki", "gatherer", produces=["notatki.md"]))
    projekt = _zasiej_projekt(repo, NAZWA_PROJEKTU)
    with _runner(adres_kokpitu, token_runnera, tmp_path / "runner", (repo,)):
        k = SimpleNamespace(page=zalogowana_strona, adres=adres_kokpitu, projekt=projekt,
                            repo=repo, dom=dom)
        _workflow(k, "Notatki", "  a: {skill: zbierz}\n")
        yield k


def test_w_projekcie_z_nigdy_nieodswiezonym_katalogiem_nowy_skill_uzywany_przez_workflow_ostrzega(
    kokpit_bez_katalogu,
):
    k = kokpit_bez_katalogu
    katalog = _api(k, f"/api/skills?project={k.projekt}")
    assert (katalog["odswiezono_at"], katalog["skille"]) == (None, []), katalog
    _wejdz(k)
    zapisy = _zapisy(k.page)
    dialog = _nowy(k)

    _wypelnij_nowy(dialog, "zbierz")

    _ma_ostrzezenie(dialog, NIE_SPRAWDZONO, "Notatki")
    assert zapisy == []
    assert not _plik(k.repo, "zbierz").exists()


def test_nowy_skill_ktorego_identyfikatora_nie_uzywa_zaden_workflow_nie_ma_ostrzezenia(kokpit):
    # inny nieznany katalogowi skill w workflow: decyduje wylacznie wpisany identyfikator
    _globalny_dopisany_bez_odswiezenia(kokpit)
    assert NIKT_NIE_UZYWA not in _lista_api(kokpit)
    for nazwa in (WORKFLOW, "Archiwum"):
        struktura = _struktura(kokpit, nazwa)
        assert struktura["niepoprawne"] == [], struktura
        assert NIKT_NIE_UZYWA not in [k["skill"] for k in struktura["kroki"]], struktura
    _wejdz(kokpit)
    with kokpit.page.expect_response(re.compile(r"/api/workflows/Archiwum\?"), timeout=LIMIT_MS):
        dialog = _nowy(kokpit)

    _wypelnij_nowy(dialog, NIKT_NIE_UZYWA)

    expect(_przycisk(dialog, "Zapisz")).to_be_enabled(timeout=LIMIT_MS)
    expect(_ostrzezenie(dialog)).to_have_count(0)


def test_nowego_skilla_spoza_listy_nie_da_sie_zapisac_dopoki_trwa_odczyt_workflow(kokpit):
    _wejdz(kokpit)
    page = kokpit.page
    expect(_kafelek(page, "implementuj")).to_be_visible(timeout=LIMIT_MS)
    wstrzymane, pusc = _wstrzymaj(page, WORKFLOWY)
    dialog = _nowy(kokpit)
    _poczekaj_na_zadanie(page, wstrzymane)

    _wypelnij_nowy(dialog, NIKT_NIE_UZYWA)

    expect(_przycisk(dialog, "Zapisz")).to_be_disabled(timeout=LIMIT_MS)
    pusc()
    expect(_przycisk(dialog, "Zapisz")).to_be_enabled(timeout=LIMIT_MS)


def test_bez_listy_workflow_nowy_skill_spoza_katalogu_to_nie_sprawdzono(kokpit):
    kokpit.page.route(WORKFLOWY, lambda route: route.fulfill(
        status=500, json={"detail": "awaria"}))
    _wejdz(kokpit)
    dialog = _nowy(kokpit)

    _wypelnij_nowy(dialog, NIKT_NIE_UZYWA)

    expect(_ostrzezenie(dialog)).to_contain_text(NIE_SPRAWDZONO, timeout=LIMIT_MS)


def test_nieodczytany_workflow_przy_nowym_skillu_spoza_katalogu_to_nie_sprawdzono_z_nazwa(kokpit):
    _workflow(kokpit, "Notatki", "  a: {skill: zbierz}\n")
    kokpit.page.route(re.compile(r"/api/workflows/Notatki\?"), lambda route: route.fulfill(
        status=500, json={"detail": "awaria"}))
    _wejdz(kokpit)
    dialog = _nowy(kokpit)

    _wypelnij_nowy(dialog, NIKT_NIE_UZYWA)

    _ma_ostrzezenie(dialog, NIE_SPRAWDZONO, "Notatki")


def test_workflow_z_niepoprawnym_krokiem_przy_nowym_skillu_spoza_katalogu_to_nie_sprawdzono(kokpit):
    _workflow(kokpit, "Dziurawy", "  a: {skill: zbierz}\n  b: nie-mapa\n")
    struktura = _struktura(kokpit, "Dziurawy")
    assert struktura["niepoprawne"] == ["b"], struktura
    _wejdz(kokpit)
    dialog = _nowy(kokpit)

    _wypelnij_nowy(dialog, NIKT_NIE_UZYWA)

    _ma_ostrzezenie(dialog, NIE_SPRAWDZONO, "Dziurawy")


def test_przy_nieudanym_odczycie_listy_skilli_nowy_skill_to_nie_sprawdzono(kokpit):
    kokpit.page.route(LISTA_SKILLI, lambda route: route.fulfill(
        status=500, json={"detail": "awaria"}))
    _wejdz(kokpit)
    expect(kokpit.page.get_by_text("Nie udało się pobrać skilli")).to_have_count(
        1, timeout=LIMIT_MS)
    dialog = _nowy(kokpit)

    _wypelnij_nowy(dialog, NIKT_NIE_UZYWA)

    _ma_ostrzezenie(dialog, NIE_SPRAWDZONO, WORKFLOW)


def test_pole_wymaga_w_projekcie_bez_capabilities_mowi_ze_zadnych_nie_zdefiniowano(kokpit):
    (kokpit.repo / ".cockpit" / "project.yaml").write_text("capabilities: {}\n")
    assert _api(kokpit, f"/api/projects/{kokpit.projekt}")["capabilities"] == {}
    _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")

    expect(_pole(dialog, "Wymaga")).to_have_accessible_description(
        "Projekt nie ma zdefiniowanych capabilities.", timeout=LIMIT_MS)


def test_pole_wymaga_po_nieudanym_odczycie_projektu_mowi_ze_capabilities_nie_odczytano(kokpit):
    projekt = re.compile(rf"/api/projects/{kokpit.projekt}$")
    kokpit.page.route(projekt, lambda route: route.fulfill(
        status=500, json={"detail": "awaria"}))
    # przed odpowiedzia tekst jest ten sam: asercja dopiero po nieudanym odczycie
    with kokpit.page.expect_response(projekt, timeout=LIMIT_MS):
        _wejdz(kokpit)
    dialog = _edytor(kokpit, "implementuj", "Implementuj")

    expect(_pole(dialog, "Wymaga")).to_have_accessible_description(
        "Capabilities po przecinku. Nie odczytano capabilities projektu.", timeout=LIMIT_MS)
