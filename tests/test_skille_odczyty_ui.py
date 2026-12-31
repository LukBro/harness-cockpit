"""HAR-195: dwa odczyty dla sekcji Skille (decyzja straznika `api-oba`).

Kontrakt:
 * `GET /api/role` -> `{"role": [{"rola", "tier", "zapis"}, ...]}`, wszystkie role, dane z `profil_roli`;
 * `GET /api/skills/{id}?project=&scope=global` -> `SkillSzczegoly` wersji globalnej czytanej przez
   runnera PROJEKTU; `scope` przyjmuje tylko `global`; bez parametru zachowanie bez zmian.
Runner robi prawdziwe operacje na plikach w katalogu testu.
"""
from __future__ import annotations

from pathlib import Path
from types import MappingProxyType

import pytest

from cockpit.api import bus
from cockpit.services import invariants
from cockpit.services.invariants import ProfilRoli, Rola, Tier, profil_roli
from test_projekty_zmiana import (
    KOMUNIKAT_OFFLINE,
    KOMUNIKAT_POZA_ZAKRESEM,
    KOMUNIKAT_PROJEKT_NIEZNANY,
    RunnerZPlikami,
    swiat,
)
from test_skille_api import (
    KOMUNIKAT_SKILL_NIEZNANY,
    POLA_SZCZEGOLOW,
    _bajty,
    _klient_z_katalogiem,
    _skill,
)

FIXTURY_Z_INNYCH_TESTOW = (swiat,)   # fixture pytest zaimportowana z innego pliku testow

PODKATALOG = ".cockpit/skills"
SCIEZKA_GLOBALNA = "~/.cockpit/skills/x/SKILL.md"
KOMUNIKAT_BLAD_DYSKU = "blad dysku przy operacji na pliku"
KOMUNIKAT_ZLEGO_ID = (
    "id skilla musi byc nazwa katalogu: litery, cyfry, _ - . (do 64 znakow, "
    "pierwszy znak litera lub cyfra)")
PROFILE = {
    "author": ("judgment", True),
    "reviewer": ("judgment", False),
    "executor": ("execution", True),
    "gatherer": ("retrieval", False),
}


async def _globalny(klient, projekt, skill_id="x", scope="global"):
    return await klient.get(f"/api/skills/{skill_id}", params={"project": projekt, "scope": scope})


def _profile_z(odp) -> dict[str, tuple]:
    assert odp.status_code == 200, odp.text
    assert set(odp.json()) == {"role"}
    wiersze = odp.json()["role"]
    assert all(set(w) == {"rola", "tier", "zapis"} for w in wiersze), wiersze
    assert len(wiersze) == len({w["rola"] for w in wiersze})
    return {w["rola"]: (w["tier"], w["zapis"]) for w in wiersze}


# ---- (a) profile rol --------------------------------------------------------------------------

async def test_lista_rol_podaje_tier_i_prawo_zapisu_czterech_rol_a_recenzent_nie_ma_zapisu(swiat):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    profile = _profile_z(await klient.get("/api/role"))

    assert profile == PROFILE
    assert profile == {r.value: (profil_roli(r).tier.value, profil_roli(r).zapis) for r in Rola}


async def test_lista_rol_bierze_prawo_zapisu_z_profilu_roli_a_nie_z_wlasnej_tabeli(swiat, monkeypatch):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)
    monkeypatch.setattr(invariants, "PROFILE_ROL", MappingProxyType(
        {**invariants.PROFILE_ROL, Rola.author: ProfilRoli(Tier.retrieval, False)}))

    profile = _profile_z(await klient.get("/api/role"))

    assert profile == {**PROFILE, "author": ("retrieval", False)}


async def test_obserwator_widzi_liste_rol(swiat):
    klient = await swiat.zalogowany(swiat.obserwator_a)

    assert _profile_z(await klient.get("/api/role")) == PROFILE


# ---- wersja globalna: tresc -------------------------------------------------------------------

async def test_globalna_wersja_nadpisanego_skilla_to_plik_z_domu_runnera_bajt_w_bajt(swiat):
    _skill(swiat.korzen, PODKATALOG, "x", name="Z repo")
    frontmatter = "# komentarz\nid: x\nname:   'Z domu'\nrole: reviewer\nproduces: [g.md]\n"
    brief = "Brief z domu.  \r\n\r\nbez konca linii"
    _bajty(swiat.dom, PODKATALOG, "x", "---\n" + frontmatter + "---\n" + brief)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _globalny(klient, swiat.projekt_a)

    assert odp.status_code == 200, odp.text
    assert set(odp.json()) == POLA_SZCZEGOLOW
    assert odp.json() == {
        "id": "x", "name": "Z domu", "role": "reviewer", "consumes": [], "produces": ["g.md"],
        "needs": [], "zakres": "globalny", "sciezka": SCIEZKA_GLOBALNA,
        "frontmatter": frontmatter, "brief": brief}


async def test_obserwator_czyta_globalna_wersje_takze_gdy_nie_ma_jej_jeszcze_w_katalogu(swiat):
    klient = await swiat.zalogowany(swiat.obserwator_a)
    _skill(swiat.dom, PODKATALOG, "x", name="Z domu")   # katalog nigdy nie odswiezany

    odp = await _globalny(klient, swiat.projekt_a)

    assert odp.status_code == 200, odp.text
    assert (odp.json()["name"], odp.json()["zakres"]) == ("Z domu", "globalny")


# ---- (b) dwa runnery online -------------------------------------------------------------------

async def test_globalna_wersja_pochodzi_z_runnera_projektu_gdy_dwa_runnery_maja_rozne_tresci(
    swiat, monkeypatch,
):
    domy = {swiat.runner_a: swiat.dom, swiat.runner_a2: swiat.dom.parent / "dom-2"}
    _skill(domy[swiat.runner_a], PODKATALOG, "x", name="Z laptopa A")
    _skill(domy[swiat.runner_a2], PODKATALOG, "x", name="Z laptopa A2")
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    class RunneryZWlasnymiDomami(RunnerZPlikami):
        async def __call__(self, runner_id, typ, dane, timeout_s):
            monkeypatch.setenv("HOME", str(domy[runner_id]))
            return await super().__call__(runner_id, typ, dane, timeout_s)

    monkeypatch.setattr(bus, "zapytaj", RunneryZWlasnymiDomami())

    # oba projekty, wiec kolejnosc id runnerow nie ma znaczenia
    pierwszy = await _globalny(klient, swiat.projekt_a)
    drugi = await _globalny(klient, swiat.projekt_a2)

    assert (pierwszy.status_code, drugi.status_code) == (200, 200), (pierwszy.text, drugi.text)
    assert (pierwszy.json()["name"], drugi.json()["name"]) == ("Z laptopa A", "Z laptopa A2")


# ---- (c) bledy dziedziny ----------------------------------------------------------------------

async def test_brak_globalnego_pliku_to_404_choc_skill_jest_w_projekcie(swiat):
    _skill(swiat.korzen, PODKATALOG, "x")
    klient = await _klient_z_katalogiem(swiat)

    odp = await _globalny(klient, swiat.projekt_a)

    assert odp.status_code == 404
    assert odp.json() == {"detail": KOMUNIKAT_SKILL_NIEZNANY}


ZLE_PLIKI_GLOBALNE = {
    # trzy tagi to trzy rozne wyjatki parsera (KeyError, AttributeError, IndexError)
    "tag_bool_z_napisem": "---\nid: x\nname: !!bool x\nrole: author\n---\nB\n",
    "tag_zbioru_z_napisem": "---\nid: x\nname: !!set x\nrole: author\n---\nB\n",
    "liczba_bez_cyfr": "---\nid: x\nname: !!int 0b\nrole: author\n---\nB\n",
    "bez_frontmattera": "Sam tekst.\n",
    "bez_roli": "---\nid: x\nname: X\n---\nB\n",   # scisle: w katalogu kokpitu to blad, nie brak
    # parser przyjmuje samotny surogat, ale odpowiedzi JSON nie da sie z nim zapisac
    "samotny_surogat_w_produces": (
        '---\nid: x\nname: X\nrole: author\nproduces: ["\\ud800"]\n---\nB\n'),
    # surogat trafia do tekstu bledu parsera, a nie do pol skilla
    "samotny_surogat_w_nazwie_roli": '---\nid: x\nname: X\nrole: "\\ud800"\n---\nB\n',
    "samotny_surogat_w_id": '---\nid: "\\ud800"\nname: X\nrole: author\n---\nB\n',
    "samotny_surogat_w_kluczu_werdyktu": (
        '---\nid: x\nname: X\nrole: reviewer\nproduces: [a.md]\n'
        'verdict: {pass: [OK], "\\ud800": 1}\n---\nB\n'),
    "samotny_surogat_we_wspolnej_wartosci_pass_i_fail": (
        '---\nid: x\nname: X\nrole: reviewer\nproduces: [a.md]\n'
        'verdict: {pass: ["\\ud800"], fail: ["\\ud800"]}\n---\nB\n'),
    "samotny_surogat_w_jednym_z_dwoch_artefaktow_recenzenta": (
        '---\nid: x\nname: X\nrole: reviewer\nproduces: ["\\ud800", b.md]\n---\nB\n'),
}


@pytest.mark.parametrize("tresc", ZLE_PLIKI_GLOBALNE.values(), ids=ZLE_PLIKI_GLOBALNE.keys())
async def test_niepoprawny_globalny_plik_to_422_a_nie_poprawna_wersja_z_projektu(swiat, tresc):
    _skill(swiat.korzen, PODKATALOG, "x")
    klient = await _klient_z_katalogiem(swiat)
    _bajty(swiat.dom, PODKATALOG, "x", tresc)

    odp = await _globalny(klient, swiat.projekt_a)

    assert odp.status_code == 422, odp.text
    assert isinstance(odp.json()["detail"], str) and odp.json()["detail"]
    assert "Traceback" not in odp.text


@pytest.mark.parametrize("drugi_online", [False, True], ids=["zaden", "drugi_online"])
async def test_runner_projektu_offline_to_409_takze_gdy_inny_runner_zespolu_jest_online(
    swiat, drugi_online,
):
    klient = await _klient_z_katalogiem(swiat)
    _skill(swiat.dom, PODKATALOG, "x")
    bus.mark_runner_disconnected(swiat.runner_a)
    if drugi_online:
        bus.mark_runner_connected(swiat.runner_a2)

    odp = await _globalny(klient, swiat.projekt_a)

    assert odp.status_code == 409
    assert odp.json() == {"detail": KOMUNIKAT_OFFLINE}
    assert swiat.runner.wywolania == []


@pytest.mark.parametrize(("odpowiedz", "status", "komunikat"), [
    ({"ok": False, "blad": KOMUNIKAT_BLAD_DYSKU, "kod": "blad_dysku"}, 409, KOMUNIKAT_BLAD_DYSKU),
    ({"ok": False, "blad": KOMUNIKAT_POZA_ZAKRESEM, "kod": "poza_zakresem"}, 403,
     KOMUNIKAT_POZA_ZAKRESEM),
    (TimeoutError(), 409, None),
], ids=["blad_dysku", "poza_zakresem", "limit_czasu"])
async def test_nieudany_odczyt_globalnej_wersji_to_blad_a_nie_brak_pliku(
    swiat, odpowiedz, status, komunikat,
):
    klient = await _klient_z_katalogiem(swiat)
    _skill(swiat.dom, PODKATALOG, "x")
    swiat.runner.wymuszone["read_file"] = odpowiedz

    odp = await _globalny(klient, swiat.projekt_a)

    assert odp.status_code == status, odp.text
    if komunikat is not None:
        assert odp.json() == {"detail": komunikat}
    assert "Traceback" not in odp.text


@pytest.mark.parametrize("skill_id", ["a b", "a:b", ".ukryty", "x" * 300],
                         ids=["spacja", "dwukropek", "kropka_na_poczatku", "za_dlugie"])
async def test_niebezpieczne_id_to_422_zanim_powstanie_sciezka_dla_runnera(swiat, skill_id):
    klient = await _klient_z_katalogiem(swiat)

    odp = await _globalny(klient, swiat.projekt_a, skill_id)

    assert odp.status_code == 422, odp.text
    assert odp.json() == {"detail": KOMUNIKAT_ZLEGO_ID}
    assert swiat.runner.wywolania == []


@pytest.mark.parametrize("scope", ["project", "GLOBAL", ""], ids=["project", "wielkimi", "pusty"])
async def test_podglad_przyjmuje_tylko_zakres_globalny(swiat, scope):
    _skill(swiat.korzen, PODKATALOG, "x")
    klient = await _klient_z_katalogiem(swiat)

    odp = await _globalny(klient, swiat.projekt_a, scope=scope)

    assert odp.status_code == 422, odp.text
    assert swiat.runner.wywolania == []


# ---- (d) cudzy zespol -------------------------------------------------------------------------

async def test_globalna_wersja_przez_projekt_innego_zespolu_jest_niedostepna_bez_pytania_runnera(
    swiat,
):
    klient = await _klient_z_katalogiem(swiat)
    _skill(swiat.dom, PODKATALOG, "x")

    wlasny = await _globalny(klient, swiat.projekt_a)
    swiat.runner.wywolania.clear()
    cudzy = await _globalny(klient, swiat.projekt_b)

    assert (wlasny.status_code, wlasny.json()["zakres"]) == (200, "globalny")
    assert cudzy.status_code == 404
    assert cudzy.json() == {"detail": KOMUNIKAT_PROJEKT_NIEZNANY}
    assert swiat.runner.wywolania == []


# ---- (e) bez parametru bez zmian --------------------------------------------------------------

async def test_odczyt_bez_zakresu_nadal_zwraca_wersje_wygrywajaca_z_projektu(swiat):
    _skill(swiat.korzen, PODKATALOG, "x", name="Z repo")
    _skill(swiat.dom, PODKATALOG, "x", name="Z domu")
    klient = await _klient_z_katalogiem(swiat)

    wygrywajacy = await klient.get("/api/skills/x", params={"project": swiat.projekt_a})
    globalny = await _globalny(klient, swiat.projekt_a)

    assert (wygrywajacy.json()["name"], wygrywajacy.json()["zakres"]) == ("Z repo", "nadpisany")
    assert wygrywajacy.json()["sciezka"] == ".cockpit/skills/x/SKILL.md"
    assert (globalny.json()["name"], globalny.json()["zakres"]) == ("Z domu", "globalny")
    assert Path(swiat.korzen / PODKATALOG / "x" / "SKILL.md").is_file()   # odczyt niczego nie usuwa
