"""HAR-181: workflowy projektu z kanwy - `GET /api/workflows`, `PUT /api/workflows/{name}`,
`GET /api/workflows/{name}/validate` (parametr `project`; plik `.cockpit/workflows/<name>.yaml`).

Kontrakt (opis w raporcie test-writera):
 * `GET /api/workflows` -> lista `WorkflowNaLiscie {name, liczba_krokow, liczba_bledow}` posortowana
   po `name` (nazwa pliku bez `.yaml`); czyta pliki przez runnera projektu. `liczba_krokow` to
   wszystkie kroki z mapy `steps` (takze niepoprawne), `liczba_bledow` to liczba problemow poziomu
   `blad` z tej samej walidacji, ktora zwraca `/validate` (ostrzezenia nie licza sie);
 * `GET /api/workflows/{name}/validate` -> `OdpowiedzWalidacji {problemy: [ProblemKroku {poziom,
   krok, komunikat}], run_startuje_ze: "HEAD", stan: "kopia robocza"}`; problemy z wczytania pliku
   (`wczytaj_workflow_z_tekstu`) idą PRZED problemami `waliduj_workflow`; plik, ktorego nie da sie
   wczytac, daje jeden problem poziomu `blad` z `krok: null`, a nie blad HTTP;
 * `PUT /api/workflows/{name}` z cialem `ZapisWorkflowu {tresc}` zapisuje tresc przez runnera
   projektu tak, jak ja przyslano (komentarze, kolejnosc kluczy i cudzyslowy zostaja); odpowiedz to
   `OdpowiedzWalidacji` zapisanego pliku; plik, ktorego nie da sie wczytac, to 422 z komunikatem
   pierwszego problemu i brak zapisu; workflow z bledami walidatora jest zapisywany;
 * rejestr skilli dla walidatora pochodzi z katalogu (tabela `definicja`) projektu; `dom` do
   ostrzezenia o skillu spoza repozytorium pochodzi z odpowiedzi runnera, nie z `Path.home()` serwera.
Runner robi PRAWDZIWE operacje na plikach w katalogu testu (`RunnerZPlikami`).
Nazwy testow w jezyku dziedziny, nie technologii (CLAUDE.md).
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import resource
import sys
from pathlib import Path

import pytest

from types import SimpleNamespace

from httpx import AsyncClient
from ruamel.yaml import YAML
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker
from transport_asgi import TransportASGIStrumieniujacy

from cockpit.api import bus
from cockpit.api.app import app
from cockpit.db import session as db_session
from cockpit.db.models import Project, Run, RunStatus
from cockpit.services import workflowy_api
from cockpit.services.invariants import Rola
from cockpit.services.skills import Rejestr
from cockpit.services.workflow import LIMIT_LISTY_STRUKTURY
from procesy import uruchom_i_zbierz
from sesja_testowa import zaloguj_klienta, zaloz_runnera, zaloz_wlasciciela
from test_dostep import LIMIT_S, _czeka_na_blokade_wiersza, maker_pg, tylko_postgres
from test_projekty_zmiana import (
    KOMUNIKAT_OFFLINE,
    KOMUNIKAT_POZA_ZAKRESEM,
    KOMUNIKAT_PROJEKT_NIEZNANY,
    swiat,
)
from test_skille_api import (
    _klient_z_katalogiem,
    _skill,
    _wpisy as _wpisy_skilli,
    _wstaw_definicje,
)
from test_skille_api import _lista as _lista_skilli
from test_skille_zapis_api import _SesjaZeSzpiegiem
from test_workflow_model import PLIK_NIEKANONICZNY, PLIK_Z_KOMENTARZAMI_I_CUDZYSLOWAMI

FIXTURY_Z_INNYCH_TESTOW = (swiat,)   # fixture pytest zzaimportowana z innego pliku testow

PODKATALOG = ".cockpit/skills"
POLA_PROBLEMU = {"poziom", "krok", "komunikat", "kod"}
OSTRZEZENIE = "ostrzezenie"
BLAD = "blad"

WF_POPRAWNY = (
    "name: ok\nsteps:\n"
    "  plan:\n    skill: planner\n"
    "  review:\n    skill: recenzent\n    needs: [plan]\n")
WF_JEDEN_BLAD_I_JEDNO_OSTRZEZENIE = (
    "name: zeta\nsteps:\n"
    "  plan:\n    skill: planner\n"
    "  review:\n    skill: recenzent\n    needs: [plan]\n    role: author\n"
    "  koniec:\n    skill: ghost\n    needs: [review]\n")
WF_DWA_BLEDY = (
    "name: dwa\nsteps:\n"
    "  a:\n    skill: ghost\n"
    "  b:\n    skill: planner\n    needs: [nie-ma]\n")
WF_KROK_BEZ_SKILLA_I_NIEZNANY_SKILL = (
    "name: mieszany\nsteps:\n"
    "  bez-skilla:\n    fanout: 2\n"
    "  dobry:\n    skill: ghost\n")
WF_NIEPOPRAWNY_YAML = "name: w\nsteps:\n  plan: [niezamkniete\n    skill: x\n"


def _plik_wf(swiat, nazwa: str) -> Path:
    return swiat.korzen / ".cockpit" / "workflows" / f"{nazwa}.yaml"


def _zapisz_wf_na_dysku(swiat, nazwa: str, tresc: str) -> Path:
    plik = _plik_wf(swiat, nazwa)
    plik.parent.mkdir(parents=True, exist_ok=True)
    plik.write_bytes(tresc.encode("utf-8"))
    return plik


def _skille_testowe(swiat) -> None:
    _skill(swiat.korzen, PODKATALOG, "planner", role="author", produces=("plan.md",))
    _skill(swiat.korzen, PODKATALOG, "recenzent", role="reviewer", consumes=("plan.md",),
           produces=("raport.md",))


async def _lista(klient, projekt):
    return await klient.get("/api/workflows", params={"project": projekt})


async def _waliduj(klient, nazwa, projekt):
    return await klient.get(f"/api/workflows/{nazwa}/validate", params={"project": projekt})


async def _zapisz(klient, nazwa, projekt, tresc):
    return await klient.put(
        f"/api/workflows/{nazwa}", params={"project": projekt}, json={"tresc": tresc})


def _problemy(odp) -> list[tuple]:
    assert odp.status_code == 200, odp.text
    assert all(set(p) == POLA_PROBLEMU for p in odp.json()["problemy"])
    return [(p["poziom"], p["krok"], p["komunikat"]) for p in odp.json()["problemy"]]


def _drzewo(swiat) -> list[str]:
    baza = swiat.korzen.parent
    return sorted(str(p.relative_to(baza)) for p in baza.rglob("*")
                  if not p.name.startswith("zmiana.db"))


def _typy_wywolan(swiat) -> list[str]:
    return swiat.runner.typy()


# =================================================================================
# 1. GET /api/workflows?project=<id>: lista z liczba krokow i bledow
# =================================================================================

async def test_lista_workflow_projektu_ma_nazwe_liczbe_krokow_i_liczbe_bledow(swiat):
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "ok", WF_POPRAWNY)
    _zapisz_wf_na_dysku(swiat, "dwa", WF_DWA_BLEDY)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _lista(klient, swiat.projekt_a)

    assert odp.status_code == 200, odp.text
    assert all(set(w) == {"name", "liczba_krokow", "liczba_bledow"} for w in odp.json())
    assert odp.json() == [
        {"name": "dwa", "liczba_krokow": 2, "liczba_bledow": 2},
        {"name": "ok", "liczba_krokow": 2, "liczba_bledow": 0},
    ]


async def test_lista_workflow_jest_posortowana_po_nazwie_a_nie_po_kolejnosci_plikow(swiat):
    _skille_testowe(swiat)
    for nazwa in ("zeta", "alfa", "mid"):
        _zapisz_wf_na_dysku(swiat, nazwa, WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _lista(klient, swiat.projekt_a)

    assert [w["name"] for w in odp.json()] == ["alfa", "mid", "zeta"]


async def test_ostrzezenie_nie_liczy_sie_do_liczby_bledow_na_liscie(swiat):
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "zeta", WF_JEDEN_BLAD_I_JEDNO_OSTRZEZENIE)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _lista(klient, swiat.projekt_a)

    assert odp.json() == [{"name": "zeta", "liczba_krokow": 3, "liczba_bledow": 1}]


async def test_workflow_z_samym_ostrzezeniem_ma_zero_bledow_na_liscie(swiat):
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "tylko-ostrzezenie", (
        "name: tylko-ostrzezenie\nsteps:\n  plan:\n    skill: planner\n    role: reviewer\n"))
    klient = await _klient_z_katalogiem(swiat)

    odp = await _lista(klient, swiat.projekt_a)

    assert odp.json() == [{"name": "tylko-ostrzezenie", "liczba_krokow": 1, "liczba_bledow": 0}]


async def test_liczba_krokow_obejmuje_kroki_niepoprawne_a_liczba_bledow_problemy_wczytania_i_walidacji(
    swiat,
):
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "mieszany", WF_KROK_BEZ_SKILLA_I_NIEZNANY_SKILL)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _lista(klient, swiat.projekt_a)

    assert odp.json() == [{"name": "mieszany", "liczba_krokow": 2, "liczba_bledow": 2}]


async def test_plik_workflow_ktorego_nie_da_sie_wczytac_jest_na_liscie_z_zerem_krokow_i_jednym_bledem(
    swiat,
):
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "zepsuty", WF_NIEPOPRAWNY_YAML)
    _zapisz_wf_na_dysku(swiat, "ok", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _lista(klient, swiat.projekt_a)

    assert odp.json() == [
        {"name": "ok", "liczba_krokow": 2, "liczba_bledow": 0},
        {"name": "zepsuty", "liczba_krokow": 0, "liczba_bledow": 1},
    ]


async def test_liczba_bledow_na_liscie_zgadza_sie_z_liczba_bledow_w_walidacji_kazdego_workflow(swiat):
    _skille_testowe(swiat)
    pliki = {"ok": WF_POPRAWNY, "dwa": WF_DWA_BLEDY, "zeta": WF_JEDEN_BLAD_I_JEDNO_OSTRZEZENIE,
             "mieszany": WF_KROK_BEZ_SKILLA_I_NIEZNANY_SKILL, "zepsuty": WF_NIEPOPRAWNY_YAML}
    for nazwa, tresc in pliki.items():
        _zapisz_wf_na_dysku(swiat, nazwa, tresc)
    klient = await _klient_z_katalogiem(swiat)

    lista = {w["name"]: w["liczba_bledow"] for w in (await _lista(klient, swiat.projekt_a)).json()}
    walidacja = {}
    for nazwa in pliki:
        walidacja[nazwa] = sum(
            1 for poziom, _, _ in _problemy(await _waliduj(klient, nazwa, swiat.projekt_a))
            if poziom == BLAD)

    assert lista == walidacja == {"ok": 0, "dwa": 2, "zeta": 1, "mieszany": 2, "zepsuty": 1}


async def test_na_liscie_sa_tylko_pliki_yaml_workflow_a_nie_inne_pliki_i_katalogi(swiat):
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "ok", WF_POPRAWNY)
    katalog = swiat.korzen / ".cockpit" / "workflows"
    (katalog / "notatki.md").write_text("nie workflow", encoding="utf-8")
    (katalog / "stary.yml").write_text(WF_POPRAWNY, encoding="utf-8")
    (katalog / "katalog.yaml").mkdir()
    klient = await _klient_z_katalogiem(swiat)

    odp = await _lista(klient, swiat.projekt_a)

    assert [w["name"] for w in odp.json()] == ["ok"]


async def test_projekt_bez_katalogu_workflows_ma_pusta_liste_a_nie_blad(swiat):
    klient = await _klient_z_katalogiem(swiat)

    odp = await _lista(klient, swiat.projekt_a)

    assert (odp.status_code, odp.json()) == (200, [])


async def test_lista_workflow_pyta_runnera_projektu(swiat):
    _zapisz_wf_na_dysku(swiat, "ok", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)

    await _lista(klient, swiat.projekt_a)

    assert swiat.runner.wywolania
    assert {w[0] for w in swiat.runner.wywolania} == {swiat.runner_a}
    assert "write_file" not in _typy_wywolan(swiat)


async def test_lista_workflow_nie_obejmuje_plikow_workflow_projektu_innego_zespolu(swiat):
    _zapisz_wf_na_dysku(swiat, "ten-projekt", WF_POPRAWNY)
    (swiat.korzen_b / ".cockpit" / "workflows").mkdir(parents=True)
    (swiat.korzen_b / ".cockpit" / "workflows" / "cudzy.yaml").write_text(WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _lista(klient, swiat.projekt_a)

    assert [w["name"] for w in odp.json()] == ["ten-projekt"]


# =================================================================================
# 2. GET /api/workflows/{name}/validate: problemy z waliduj_workflow
# =================================================================================

async def test_poprawny_workflow_ma_pusta_liste_problemow_i_informacje_skad_startuje_run(swiat):
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "ok", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj(klient, "ok", swiat.projekt_a)

    assert odp.status_code == 200, odp.text
    assert odp.json() == {"problemy": [], "run_startuje_ze": "HEAD", "stan": "kopia robocza"}


async def test_walidacja_zwraca_oba_bledy_naraz_w_kolejnosci_krokow_z_pliku(swiat):
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "dwa", WF_DWA_BLEDY)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj(klient, "dwa", swiat.projekt_a)

    assert _problemy(odp) == [
        (BLAD, "a", "nieznany skill: ghost"),
        (BLAD, "b", "krok zalezy od nieznanego kroku: nie-ma"),
    ]
    assert (odp.json()["run_startuje_ze"], odp.json()["stan"]) == ("HEAD", "kopia robocza")
    assert [p["kod"] for p in odp.json()["problemy"]] == ["nieznany_skill", "nieznana_zaleznosc"]


async def test_ostrzezenie_jest_ostrzezeniem_a_nie_bledem_i_idzie_obok_bledu(swiat):
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "zeta", WF_JEDEN_BLAD_I_JEDNO_OSTRZEZENIE)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj(klient, "zeta", swiat.projekt_a)

    assert _problemy(odp) == [
        (OSTRZEZENIE, "review", "role w kroku jest ignorowane: krok pojdzie z rola reviewer"),
        (BLAD, "koniec", "nieznany skill: ghost"),
    ]


async def test_workflow_z_samym_ostrzezeniem_ma_na_liscie_problemow_tylko_ostrzezenie(swiat):
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "x", "name: x\nsteps:\n  plan:\n    skill: planner\n    role: reviewer\n")
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj(klient, "x", swiat.projekt_a)

    assert _problemy(odp) == [
        (OSTRZEZENIE, "plan", "role w kroku jest ignorowane: krok pojdzie z rola author")]


async def test_rola_wpisana_w_kroku_jest_ostrzezeniem_z_rola_skilla_z_rejestru_projektu(swiat):
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "x", "name: x\nsteps:\n  plan:\n    skill: planner\n    role: reviewer\n")
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj(klient, "x", swiat.projekt_a)

    assert _problemy(odp) == [
        (OSTRZEZENIE, "plan", "role w kroku jest ignorowane: krok pojdzie z rola author")]


async def test_krok_bez_skilla_z_pliku_i_nieznany_skill_to_dwa_bledy_najpierw_ten_z_wczytania(swiat):
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "mieszany", WF_KROK_BEZ_SKILLA_I_NIEZNANY_SKILL)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj(klient, "mieszany", swiat.projekt_a)

    assert _problemy(odp) == [
        (BLAD, "bez-skilla", "krok nie ma pola skill ani system"),
        (BLAD, "dobry", "nieznany skill: ghost"),
    ]


async def test_plik_ktorego_nie_da_sie_wczytac_to_jeden_blad_calego_pliku_a_nie_blad_http(swiat):
    _zapisz_wf_na_dysku(swiat, "zepsuty", WF_NIEPOPRAWNY_YAML)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj(klient, "zepsuty", swiat.projekt_a)

    problemy = _problemy(odp)
    assert len(problemy) == 1
    poziom, krok, komunikat = problemy[0]
    assert (poziom, krok) == (BLAD, None)
    assert komunikat.startswith("niepoprawny YAML")
    assert (odp.json()["run_startuje_ze"], odp.json()["stan"]) == ("HEAD", "kopia robocza")


@pytest.mark.parametrize(("tresc", "komunikat"), [
    ("name: w\nsteps:\n  plan:\n    skill: a\n  plan:\n    skill: b\n", None),
    ("name: w\n", "brak mapy steps"),
    ("", "brak mapy steps"),
], ids=["zduplikowany_krok", "brak_steps", "pusty_plik"])
async def test_inne_pliki_nie_do_wczytania_tez_daja_jeden_blad_calego_pliku(swiat, tresc, komunikat):
    _zapisz_wf_na_dysku(swiat, "zepsuty", tresc)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj(klient, "zepsuty", swiat.projekt_a)

    problemy = _problemy(odp)
    assert len(problemy) == 1
    assert problemy[0][:2] == (BLAD, None)
    if komunikat is not None:
        assert problemy[0][2] == komunikat


async def test_artefakt_konsumowany_przez_skill_z_rejestru_musi_byc_produkowany_przez_przodka(swiat):
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "bez-planu", (
        "name: bez-planu\nsteps:\n  plan:\n    skill: planner\n  review:\n    skill: recenzent\n"))
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj(klient, "bez-planu", swiat.projekt_a)

    assert _problemy(odp) == [
        (BLAD, "review", "artefakt plan.md nie jest produkowany przez zadnego przodka kroku")]


async def test_skill_z_bledem_w_pliku_nie_jest_dla_walidatora_poprawnym_skillem(swiat):
    _skille_testowe(swiat)
    _skill(swiat.korzen, PODKATALOG, "zepsuty", role="czarodziej")
    _zapisz_wf_na_dysku(swiat, "x", "name: x\nsteps:\n  plan:\n    skill: zepsuty\n")
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj(klient, "x", swiat.projekt_a)

    problemy = _problemy(odp)
    assert len(problemy) == 1
    assert problemy[0][:2] == (BLAD, "plan")
    assert "zepsuty" in problemy[0][2]


async def test_skill_globalny_w_workflow_to_ostrzezenie_o_nieprzenosnosci_a_skill_z_repo_nie(swiat):
    _skille_testowe(swiat)
    _skill(swiat.dom, PODKATALOG, "glob", role="gatherer")
    _zapisz_wf_na_dysku(swiat, "x", (
        "name: x\nsteps:\n  plan:\n    skill: planner\n  zbierz:\n    skill: glob\n"))
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj(klient, "x", swiat.projekt_a)

    assert _problemy(odp) == [
        (OSTRZEZENIE, "zbierz", "nieprzenośny — skill spoza repozytorium: glob")]


class RunnerZInnymDomem:
    """Runner z katalogiem domowym `dom` niezaleznym od HOME serwera: kazda operacja runnera
    idzie z `HOME=dom`, a po niej HOME wraca do wartosci serwera."""

    def __init__(self, wewnetrzny, dom: Path) -> None:
        self.wewnetrzny = wewnetrzny
        self.dom = dom

    async def __call__(self, runner_id, typ, dane, timeout_s):
        serwerowy = os.environ["HOME"]
        os.environ["HOME"] = str(self.dom)
        try:
            return await self.wewnetrzny(runner_id, typ, dane, timeout_s)
        finally:
            os.environ["HOME"] = serwerowy


async def test_katalog_domowy_do_ostrzezenia_pochodzi_od_runnera_a_nie_z_domu_serwera(
    swiat, monkeypatch,
):
    # dom serwera = korzen projektu: skill z repo lezy wtedy w `~/.cockpit/skills` SERWERA, a skill
    # z domu RUNNERA nie; walidator liczacy `dom` z Path.home() serwera pomylilby je
    monkeypatch.setattr(bus, "zapytaj", RunnerZInnymDomem(swiat.runner, swiat.dom))
    monkeypatch.setenv("HOME", str(swiat.korzen))
    _skille_testowe(swiat)
    _skill(swiat.dom, PODKATALOG, "glob", role="gatherer")
    _zapisz_wf_na_dysku(swiat, "x", (
        "name: x\nsteps:\n  plan:\n    skill: planner\n  zbierz:\n    skill: glob\n"))
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj(klient, "x", swiat.projekt_a)

    assert _problemy(odp) == [
        (OSTRZEZENIE, "zbierz", "nieprzenośny — skill spoza repozytorium: glob")]


async def test_skill_o_id_nadpisanym_lokalnie_nie_jest_ostrzezeniem_o_nieprzenosnosci(swiat):
    _skille_testowe(swiat)
    _skill(swiat.dom, PODKATALOG, "planner", role="author", produces=("plan.md",))
    _zapisz_wf_na_dysku(swiat, "x", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj(klient, "x", swiat.projekt_a)

    assert _problemy(odp) == []


async def test_walidacja_nie_zapisuje_niczego_ani_nie_zmienia_pliku_workflow(swiat):
    _skille_testowe(swiat)
    plik = _zapisz_wf_na_dysku(swiat, "dwa", WF_DWA_BLEDY)
    klient = await _klient_z_katalogiem(swiat)
    przed = _drzewo(swiat)

    odp = await _waliduj(klient, "dwa", swiat.projekt_a)

    assert odp.status_code == 200, odp.text
    assert plik.read_bytes() == WF_DWA_BLEDY.encode()
    assert _drzewo(swiat) == przed
    assert not {"write_file", "delete_file"} & set(_typy_wywolan(swiat))


async def test_walidacja_czyta_biezacy_plik_a_nie_stan_sprzed_odswiezenia_katalogu(swiat):
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "x", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)
    _zapisz_wf_na_dysku(swiat, "x", WF_DWA_BLEDY)   # zmiana po odswiezeniu katalogu

    odp = await _waliduj(klient, "x", swiat.projekt_a)

    assert [p[1] for p in _problemy(odp)] == ["a", "b"]


async def test_walidacja_workflow_ktorego_pliku_nie_ma_to_409_z_komunikatem_runnera(swiat):
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj(klient, "nie-ma", swiat.projekt_a)

    assert odp.status_code == 409
    assert odp.json() == {"detail": "sciezka nie istnieje"}


@pytest.mark.parametrize("wynik", [
    {"sciezka": "x"},
    {"sciezka": "x", "tresc": 5, "rozmiar": 1},
    {"sciezka": "x", "tresc": None, "rozmiar": 1},
], ids=["brak_tresci", "tresc_liczba", "tresc_null"])
async def test_zly_ksztalt_odpowiedzi_odczytu_workflow_to_409_z_opisem_a_nie_500(swiat, wynik):
    _zapisz_wf_na_dysku(swiat, "x", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)
    swiat.runner.wymuszone["read_file"] = {"ok": True, "wynik": wynik}

    odp = await _waliduj(klient, "x", swiat.projekt_a)

    assert odp.status_code == 409
    assert odp.json()["detail"].startswith("odpowiedz runnera ma zly ksztalt")


async def test_odmowa_runnera_przy_odczycie_workflow_poza_zakresem_to_403(swiat):
    _zapisz_wf_na_dysku(swiat, "x", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)
    swiat.runner.wymuszone["read_file"] = {
        "ok": False, "blad": KOMUNIKAT_POZA_ZAKRESEM, "kod": "poza_zakresem"}

    odp = await _waliduj(klient, "x", swiat.projekt_a)

    assert odp.status_code == 403
    assert odp.json() == {"detail": KOMUNIKAT_POZA_ZAKRESEM}


async def test_obserwator_zespolu_widzi_liste_i_walidacje_workflow(swiat):
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "ok", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat, swiat.obserwator_a)

    lista = await _lista(klient, swiat.projekt_a)
    walidacja = await _waliduj(klient, "ok", swiat.projekt_a)

    assert (lista.status_code, walidacja.status_code) == (200, 200)


# =================================================================================
# 3. PUT /api/workflows/{name}: zapis YAML przez runnera, komentarze zachowane
# =================================================================================

async def test_zapis_workflow_przez_runnera_zachowuje_komentarze_cudzyslowy_i_kolejnosc_kluczy_bajt_w_bajt(
    swiat,
):
    _skille_testowe(swiat)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _zapisz(klient, "plan-i-recenzja", swiat.projekt_a, PLIK_NIEKANONICZNY)

    assert odp.status_code == 200, odp.text
    assert _plik_wf(swiat, "plan-i-recenzja").read_bytes() == PLIK_NIEKANONICZNY.encode("utf-8")


async def test_zapis_workflow_z_komentarzami_nadpisuje_istniejacy_plik_i_nie_gubi_komentarzy(swiat):
    _zapisz_wf_na_dysku(swiat, "plan-i-recenzja", "name: stary\nsteps:\n  a:\n    skill: x\n")
    klient = await _klient_z_katalogiem(swiat)

    odp = await _zapisz(klient, "plan-i-recenzja", swiat.projekt_a,
                        PLIK_Z_KOMENTARZAMI_I_CUDZYSLOWAMI)

    assert odp.status_code == 200, odp.text
    zapisane = _plik_wf(swiat, "plan-i-recenzja").read_text(encoding="utf-8")
    assert zapisane == PLIK_Z_KOMENTARZAMI_I_CUDZYSLOWAMI
    assert "# komentarz przy kroku review" in zapisane
    assert "name: 'plan-i-recenzja'" in zapisane


async def test_zapis_workflow_tworzy_katalog_workflows_gdy_projekt_jeszcze_go_nie_ma(swiat):
    assert not (swiat.korzen / ".cockpit" / "workflows").exists()
    klient = await _klient_z_katalogiem(swiat)

    odp = await _zapisz(klient, "nowy", swiat.projekt_a, "name: nowy\nsteps:\n  a:\n    skill: x\n")

    assert odp.status_code == 200, odp.text
    assert _plik_wf(swiat, "nowy").is_file()


async def test_zapis_workflow_idzie_do_runnera_projektu_z_bezwzgledna_sciezka_pliku(swiat):
    klient = await _klient_z_katalogiem(swiat)

    await _zapisz(klient, "nowy", swiat.projekt_a, PLIK_NIEKANONICZNY)

    (zapis,) = [w for w in swiat.runner.wywolania if w[1] == "write_file"]
    assert zapis[0] == swiat.runner_a
    assert zapis[2]["sciezka"] == f"{swiat.korzen}/.cockpit/workflows/nowy.yaml"
    assert zapis[2]["tresc"] == PLIK_NIEKANONICZNY


async def test_odpowiedz_na_zapis_workflow_to_walidacja_zapisanego_pliku(swiat):
    _skille_testowe(swiat)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _zapisz(klient, "dwa", swiat.projekt_a, WF_DWA_BLEDY)

    assert _problemy(odp) == [
        (BLAD, "a", "nieznany skill: ghost"),
        (BLAD, "b", "krok zalezy od nieznanego kroku: nie-ma"),
    ]
    assert (odp.json()["run_startuje_ze"], odp.json()["stan"]) == ("HEAD", "kopia robocza")
    assert _plik_wf(swiat, "dwa").read_bytes() == WF_DWA_BLEDY.encode()   # zapisany mimo bledow


async def test_zapisany_workflow_jest_od_razu_na_liscie_workflow(swiat):
    _skille_testowe(swiat)
    klient = await _klient_z_katalogiem(swiat)

    await _zapisz(klient, "ok", swiat.projekt_a, WF_POPRAWNY)

    assert (await _lista(klient, swiat.projekt_a)).json() == [
        {"name": "ok", "liczba_krokow": 2, "liczba_bledow": 0}]


ZLE_PLIKI_WORKFLOW = {
    "niepoprawny_yaml": (WF_NIEPOPRAWNY_YAML, None),
    "zduplikowany_krok": (
        "name: w\nsteps:\n  plan:\n    skill: a\n  plan:\n    skill: b\n", None),
    "brak_steps": ("name: w\n", "brak mapy steps"),
    "pusty_tekst": ("", "brak mapy steps"),
    "steps_to_lista": ("name: w\nsteps:\n  - plan\n", "brak mapy steps"),
}


@pytest.mark.parametrize(("tresc", "komunikat"), ZLE_PLIKI_WORKFLOW.values(),
                         ids=ZLE_PLIKI_WORKFLOW.keys())
async def test_zapis_tekstu_ktorego_nie_da_sie_wczytac_jako_workflow_to_422_a_stary_plik_zostaje(
    swiat, tresc, komunikat,
):
    plik = _zapisz_wf_na_dysku(swiat, "x", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _zapisz(klient, "x", swiat.projekt_a, tresc)

    assert odp.status_code == 422
    assert isinstance(odp.json()["detail"], str) and odp.json()["detail"]
    if komunikat is not None:
        assert odp.json() == {"detail": komunikat}
    assert "write_file" not in _typy_wywolan(swiat)
    assert plik.read_bytes() == WF_POPRAWNY.encode()


async def test_zapis_zduplikowanego_kroku_zwraca_komunikat_z_identyfikatorem_kroku(swiat):
    klient = await _klient_z_katalogiem(swiat)

    odp = await _zapisz(klient, "x", swiat.projekt_a,
                        "name: w\nsteps:\n  plan:\n    skill: a\n  plan:\n    skill: b\n")

    assert odp.status_code == 422
    assert odp.json()["detail"].startswith("zduplikowany klucz")
    assert not _plik_wf(swiat, "x").exists()


ZLE_CIALA_WORKFLOW = {
    "brak_tresci": {},
    "tresc_null": {"tresc": None},
    "tresc_liczba": {"tresc": 5},
    "tresc_lista": {"tresc": ["steps"]},
    "pole_dodatkowe": {"tresc": WF_POPRAWNY, "sciezka": "/etc/x"},
}


@pytest.mark.parametrize("cialo", ZLE_CIALA_WORKFLOW.values(), ids=ZLE_CIALA_WORKFLOW.keys())
async def test_zle_cialo_zapisu_workflow_to_422_bez_pytania_runnera_i_bez_zmiany_pliku(swiat, cialo):
    plik = _zapisz_wf_na_dysku(swiat, "x", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)

    odp = await klient.put("/api/workflows/x", params={"project": swiat.projekt_a}, json=cialo)

    assert odp.status_code == 422
    assert swiat.runner.wywolania == []
    assert plik.read_bytes() == WF_POPRAWNY.encode()


@pytest.mark.parametrize("nazwa", ["a b", "a:b", "x" * 300], ids=["spacja", "dwukropek", "dlugie"])
async def test_nazwa_workflow_niebedaca_bezpieczna_nazwa_pliku_to_422_na_zapisie_i_walidacji(
    swiat, nazwa,
):
    klient = await _klient_z_katalogiem(swiat)
    przed = _drzewo(swiat)

    zapis = await _zapisz(klient, nazwa, swiat.projekt_a, WF_POPRAWNY)
    walidacja = await _waliduj(klient, nazwa, swiat.projekt_a)

    assert (zapis.status_code, walidacja.status_code) == (422, 422)
    assert swiat.runner.wywolania == []
    assert _drzewo(swiat) == przed


async def test_czlonek_zespolu_moze_zapisac_workflow(swiat):
    klient = await _klient_z_katalogiem(swiat, swiat.czlonek_a)

    odp = await _zapisz(klient, "nowy", swiat.projekt_a, WF_POPRAWNY)

    assert odp.status_code == 200, odp.text
    assert _plik_wf(swiat, "nowy").read_bytes() == WF_POPRAWNY.encode()


# =================================================================================
# 4. Runner offline, odmowy i bledy zapisu
# =================================================================================

@pytest.mark.parametrize("rodzaj", ["lista", "walidacja", "zapis"])
async def test_runner_offline_daje_409_z_pelnym_komunikatem_na_trasach_workflow(swiat, rodzaj):
    _zapisz_wf_na_dysku(swiat, "x", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)
    for rid in (swiat.runner_a, swiat.runner_a2):
        bus.mark_runner_disconnected(rid)
    przed = _drzewo(swiat)

    odp = await _wywolaj(klient, rodzaj, swiat)

    assert odp.status_code == 409
    assert odp.json() == {"detail": KOMUNIKAT_OFFLINE}
    assert swiat.runner.wywolania == []
    assert _drzewo(swiat) == przed


@pytest.mark.parametrize("rodzaj", ["lista", "walidacja", "zapis"])
async def test_runner_projektu_offline_to_409_na_trasach_workflow_choc_inny_runner_jest_online(
    swiat, rodzaj,
):
    _zapisz_wf_na_dysku(swiat, "x", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)
    bus.mark_runner_disconnected(swiat.runner_a)
    bus.mark_runner_connected(swiat.runner_a2)

    odp = await _wywolaj(klient, rodzaj, swiat)

    assert odp.status_code == 409
    assert odp.json() == {"detail": KOMUNIKAT_OFFLINE}
    assert swiat.runner.wywolania == []


async def _wywolaj(klient, rodzaj, swiat):
    if rodzaj == "lista":
        return await _lista(klient, swiat.projekt_a)
    if rodzaj == "walidacja":
        return await _waliduj(klient, "x", swiat.projekt_a)
    return await _zapisz(klient, "x", swiat.projekt_a, WF_POPRAWNY)


async def test_odmowa_runnera_przy_zapisie_workflow_poza_zakresem_to_403(swiat):
    klient = await _klient_z_katalogiem(swiat)
    swiat.runner.wymuszone["write_file"] = {
        "ok": False, "blad": KOMUNIKAT_POZA_ZAKRESEM, "kod": "poza_zakresem"}

    odp = await _zapisz(klient, "x", swiat.projekt_a, WF_POPRAWNY)

    assert odp.status_code == 403
    assert odp.json() == {"detail": KOMUNIKAT_POZA_ZAKRESEM}
    assert not _plik_wf(swiat, "x").exists()


async def test_porazka_zapisu_workflow_u_runnera_to_409_z_jego_komunikatem_bez_sladu_stosu(swiat):
    klient = await _klient_z_katalogiem(swiat)
    swiat.runner.wymuszone["write_file"] = {
        "ok": False, "blad": "blad dysku przy operacji na pliku", "kod": "blad_dysku"}

    odp = await _zapisz(klient, "x", swiat.projekt_a, WF_POPRAWNY)

    assert odp.status_code == 409
    assert odp.json() == {"detail": "blad dysku przy operacji na pliku"}
    assert "Traceback" not in odp.text


async def test_brak_odpowiedzi_runnera_przy_zapisie_workflow_w_limicie_czasu_to_409_a_nie_500(swiat):
    klient = await _klient_z_katalogiem(swiat)
    swiat.runner.wymuszone["write_file"] = TimeoutError()

    odp = await _zapisz(klient, "x", swiat.projekt_a, WF_POPRAWNY)

    assert odp.status_code == 409
    assert not _plik_wf(swiat, "x").exists()


async def test_projekt_poza_zakresem_runnera_daje_403_przy_zapisie_workflow_i_nic_nie_powstaje(swiat):
    obcy = swiat.korzen.parent / "obcy"
    obcy.mkdir()
    async with swiat.maker() as s:
        projekt = Project(tenant_id=swiat.tenant_a, runner_id=swiat.runner_a, path=str(obcy),
                          name="obcy")
        s.add(projekt)
        await s.commit()
    klient = await _klient_z_katalogiem(swiat)

    odp = await _zapisz(klient, "x", projekt.id, WF_POPRAWNY)

    assert odp.status_code == 403
    assert odp.json() == {"detail": KOMUNIKAT_POZA_ZAKRESEM}
    assert list(obcy.iterdir()) == []


# =================================================================================
# 5. Zespol i projekt: obcy zespol 404 na wszystkich nowych trasach
# =================================================================================

async def _wolaj_trase(klient, rodzaj, projekt):
    if rodzaj == "lista":
        return await _lista(klient, projekt)
    if rodzaj == "walidacja":
        return await _waliduj(klient, "x", projekt)
    return await _zapisz(klient, "x", projekt, WF_POPRAWNY)


@pytest.mark.parametrize("rodzaj", ["lista", "walidacja", "zapis"])
async def test_projekt_innego_zespolu_daje_404_na_trasach_workflow_a_jego_pliki_zostaja(swiat, rodzaj):
    cudzy_plik = swiat.korzen_b / ".cockpit" / "workflows" / "x.yaml"
    cudzy_plik.parent.mkdir(parents=True)
    cudzy_plik.write_bytes(WF_DWA_BLEDY.encode())
    klient = await swiat.zalogowany(swiat.wlasciciel_a)
    przed = _drzewo(swiat)

    odp = await _wolaj_trase(klient, rodzaj, swiat.projekt_b)

    assert odp.status_code == 404
    assert odp.json() == {"detail": KOMUNIKAT_PROJEKT_NIEZNANY}
    assert swiat.runner.wywolania == []
    assert cudzy_plik.read_bytes() == WF_DWA_BLEDY.encode()
    assert _drzewo(swiat) == przed


@pytest.mark.parametrize("rodzaj", ["lista", "walidacja", "zapis"])
async def test_nieistniejacy_projekt_daje_404_na_trasach_workflow(swiat, rodzaj):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _wolaj_trase(klient, rodzaj, "nie-ma-takiego")

    assert odp.status_code == 404
    assert odp.json() == {"detail": KOMUNIKAT_PROJEKT_NIEZNANY}
    assert swiat.runner.wywolania == []


@pytest.mark.parametrize("rodzaj", ["lista", "walidacja", "zapis"])
async def test_parametr_projektu_tras_workflow_jest_wymagany_i_ma_limit_36_znakow(swiat, rodzaj):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    if rodzaj == "lista":
        bez = await klient.get("/api/workflows")
    elif rodzaj == "walidacja":
        bez = await klient.get("/api/workflows/x/validate")
    else:
        bez = await klient.put("/api/workflows/x", json={"tresc": WF_POPRAWNY})
    za_dlugi = await _wolaj_trase(klient, rodzaj, "p" * 37)
    graniczny = await _wolaj_trase(klient, rodzaj, "p" * 36)

    assert (bez.status_code, za_dlugi.status_code) == (422, 422)
    assert graniczny.status_code == 404   # walidacja przeszla; takiego projektu nie ma
    assert swiat.runner.wywolania == []


# =================================================================================
# 6. Poprawka 1: zly ksztalt katalogu runnera, nazwy, rejestr z cache
# =================================================================================

KOMUNIKAT_NAZWY = (
    "nazwa workflow musi byc nazwa pliku: litery, cyfry, _ - . (do 64 znakow, "
    "pierwszy znak litera lub cyfra)")
ZLY_KSZTALT = "odpowiedz runnera ma zly ksztalt ({})"
BRAK_POLA = object()   # pole nieobecne w odpowiedzi runnera (inne niz null)


def _wymus_katalog(swiat, wynik) -> None:
    swiat.runner.wymuszone["katalog_definicji"] = {"ok": True, "wynik": wynik}


ZLE_ODPOWIEDZI_KATALOGU = {
    "wynik_lista": ([1], "wynik nie jest slownikiem"),
    "wynik_null": (None, "wynik nie jest slownikiem"),
    "wynik_napis": ("katalog", "wynik nie jest slownikiem"),
    "brak_dom": ({"projekty": []}, "pole dom nie jest niepustym napisem"),
    "dom_null": ({"dom": None, "projekty": []}, "pole dom nie jest niepustym napisem"),
    "dom_liczba": ({"dom": 5, "projekty": []}, "pole dom nie jest niepustym napisem"),
    "dom_pusty": ({"dom": "", "projekty": []}, "pole dom nie jest niepustym napisem"),
    "projekty_slownik": ({"dom": "/d", "projekty": {}}, "pole projekty nie jest lista slownikow"),
    "projekty_null": ({"dom": "/d", "projekty": None}, "pole projekty nie jest lista slownikow"),
    "brak_projektow": ({"dom": "/d"}, "pole projekty nie jest lista slownikow"),
    "projekty_z_liczba": ({"dom": "/d", "projekty": [1]}, "pole projekty nie jest lista slownikow"),
}


@pytest.mark.parametrize(("wynik", "powod"), ZLE_ODPOWIEDZI_KATALOGU.values(),
                         ids=ZLE_ODPOWIEDZI_KATALOGU.keys())
async def test_zly_ksztalt_katalogu_runnera_przy_walidacji_to_409_z_powodem_a_nie_500(
    swiat, wynik, powod,
):
    _zapisz_wf_na_dysku(swiat, "x", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)
    _wymus_katalog(swiat, wynik)

    odp = await _waliduj(klient, "x", swiat.projekt_a)

    assert odp.status_code == 409
    assert odp.json() == {"detail": ZLY_KSZTALT.format(powod)}


@pytest.mark.parametrize(("wynik", "powod"), ZLE_ODPOWIEDZI_KATALOGU.values(),
                         ids=ZLE_ODPOWIEDZI_KATALOGU.keys())
async def test_zly_ksztalt_katalogu_runnera_przy_zapisie_to_409_a_plik_nie_jest_zapisany(
    swiat, wynik, powod,
):
    plik = _zapisz_wf_na_dysku(swiat, "x", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)
    _wymus_katalog(swiat, wynik)

    odp = await _zapisz(klient, "x", swiat.projekt_a, WF_DWA_BLEDY)

    assert odp.status_code == 409
    assert odp.json() == {"detail": ZLY_KSZTALT.format(powod)}
    assert "write_file" not in _typy_wywolan(swiat)
    assert plik.read_bytes() == WF_POPRAWNY.encode()


ZLE_POLA_WORKFLOW = {
    "brak_pola": BRAK_POLA,
    "null": None,
    "slownik": {},
    "napis": "x.yaml",
    "liczba_zamiast_wpisu": [1],
    "wpis_bez_sciezki": [{}],
    "sciezka_liczba": [{"sciezka": 5}],
    "dobry_wpis_i_zly": [{"sciezka": ".cockpit/workflows/ok.yaml"}, 7],
}


@pytest.mark.parametrize("pole", ZLE_POLA_WORKFLOW.values(), ids=ZLE_POLA_WORKFLOW.keys())
async def test_zle_pole_workflow_w_katalogu_runnera_to_409_z_powodem_na_liscie_workflow(swiat, pole):
    _zapisz_wf_na_dysku(swiat, "ok", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)
    wpis = {"projekt": str(swiat.korzen), "skille": []}
    if pole is not BRAK_POLA:
        wpis["workflow"] = pole
    _wymus_katalog(swiat, {"dom": str(swiat.dom), "projekty": [wpis]})

    odp = await _lista(klient, swiat.projekt_a)

    assert odp.status_code == 409
    assert odp.json() == {"detail": ZLY_KSZTALT.format("pole workflow nie jest lista sciezek")}


async def test_projekt_ktorego_nie_ma_w_zakresie_runnera_daje_403_na_liscie_workflow(swiat):
    obcy = swiat.korzen.parent / "obcy"
    obcy.mkdir()
    async with swiat.maker() as s:
        projekt = Project(tenant_id=swiat.tenant_a, runner_id=swiat.runner_a, path=str(obcy),
                          name="obcy")
        s.add(projekt)
        await s.commit()
    klient = await _klient_z_katalogiem(swiat)

    odp = await _lista(klient, projekt.id)

    assert odp.status_code == 403
    assert odp.json() == {"detail": "sciezka poza zakresem runnera"}


async def test_lista_i_zapis_workflow_dzialaja_gdy_katalog_zawiera_skill_globalny(swiat):
    _skille_testowe(swiat)
    _skill(swiat.dom, PODKATALOG, "glob", role="gatherer")
    tresc = "name: x\nsteps:\n  plan:\n    skill: planner\n  zbierz:\n    skill: glob\n"
    _zapisz_wf_na_dysku(swiat, "x", tresc)
    klient = await _klient_z_katalogiem(swiat)

    lista = await _lista(klient, swiat.projekt_a)
    zapis = await _zapisz(klient, "x", swiat.projekt_a, tresc)

    assert lista.status_code == 200, lista.text
    assert lista.json() == [{"name": "x", "liczba_krokow": 2, "liczba_bledow": 0}]
    assert _problemy(zapis) == [
        (OSTRZEZENIE, "zbierz", "nieprzenośny — skill spoza repozytorium: glob")]


@pytest.mark.parametrize("nazwa", ["a b", ".ukryta", "-x", "_x", "x" * 65, "a:b", "ą"],
                         ids=["spacja_w_srodku", "kropka_na_poczatku", "myslnik_na_poczatku",
                              "podkreslnik_na_poczatku", "65_znakow", "dwukropek",
                              "litera_spoza_ascii"])
async def test_zla_nazwa_workflow_ma_na_zapisie_i_walidacji_opis_wzorca_nazwy(swiat, nazwa):
    klient = await _klient_z_katalogiem(swiat)

    zapis = await _zapisz(klient, nazwa, swiat.projekt_a, WF_POPRAWNY)
    walidacja = await _waliduj(klient, nazwa, swiat.projekt_a)

    assert (zapis.status_code, walidacja.status_code) == (422, 422)
    assert zapis.json() == {"detail": KOMUNIKAT_NAZWY}
    assert walidacja.json() == {"detail": KOMUNIKAT_NAZWY}
    assert swiat.runner.wywolania == []


@pytest.mark.parametrize("nazwa", ["x" * 64, "A", "9", "Wydanie.v2_a-b", "a.b", "wydanieV2"],
                         ids=["64_znaki", "wielka_litera", "cyfra", "kropka_myslnik_podkreslnik",
                              "kropka_w_srodku", "wielka_litera_w_srodku"])
async def test_bezpieczna_nazwa_workflow_jest_przyjeta_a_plik_powstaje_pod_ta_nazwa(swiat, nazwa):
    klient = await _klient_z_katalogiem(swiat)

    odp = await _zapisz(klient, nazwa, swiat.projekt_a, WF_POPRAWNY)

    assert odp.status_code == 200, odp.text
    assert _plik_wf(swiat, nazwa).read_bytes() == WF_POPRAWNY.encode()


async def test_rejestr_pomija_skill_z_problemem_i_skill_bez_roli_z_ich_powodami(swiat):
    _skille_testowe(swiat)
    _skill(swiat.korzen, PODKATALOG, "zepsuty", role="czarodziej")
    _zapisz_wf_na_dysku(swiat, "x", (
        "name: x\nsteps:\n  a:\n    skill: zepsuty\n  b:\n    skill: poltora\n"
        "  c:\n    skill: bezrolny\n"))
    klient = await _klient_z_katalogiem(swiat)
    projekt = str(swiat.korzen)
    # wiersz z problemem, ale z poprawna rola, i wiersz bez roli i bez problemu
    await _wstaw_definicje(swiat, swiat.tenant_a, swiat.runner_a, projekt, "poltora",
                           problem="reczny problem", rola="author")
    await _wstaw_definicje(swiat, swiat.tenant_a, swiat.runner_a, projekt, "bezrolny", rola=None)
    problem_zepsutego = _wpisy_skilli(await _lista_skilli(klient, swiat.projekt_a))["zepsuty"]["problem"]

    odp = await _waliduj(klient, "x", swiat.projekt_a)

    assert problem_zepsutego
    assert _problemy(odp) == [
        (BLAD, "a", f"skill pominiety przy wczytaniu: zepsuty ({problem_zepsutego})"),
        (BLAD, "b", "skill pominiety przy wczytaniu: poltora (reczny problem)"),
        (BLAD, "c", "skill pominiety przy wczytaniu: bezrolny (brak poprawnej roli w katalogu)"),
    ]


async def test_pominiety_skill_nie_przerywa_rejestru_wiec_skille_po_nim_sa_znane(swiat):
    # nazwy tak, by pominiety byl w srodku w kazdej kolejnosci wierszy
    _skill(swiat.korzen, PODKATALOG, "a-dobry", role="author", produces=("a.md",))
    _skill(swiat.korzen, PODKATALOG, "m-zepsuty", role="czarodziej")
    _skill(swiat.korzen, PODKATALOG, "z-dobry", role="author", produces=("z.md",))
    _zapisz_wf_na_dysku(swiat, "x", (
        "name: x\nsteps:\n  a:\n    skill: a-dobry\n  z:\n    skill: z-dobry\n"))
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj(klient, "x", swiat.projekt_a)

    assert _problemy(odp) == []


def test_rejestr_workflow_niesie_pola_skilla_z_katalogu_ale_bez_tresci_briefu():
    wiersz = SimpleNamespace(
        sciezka=".cockpit/skills/x/SKILL.md", rola="reviewer", problem=None, klucz="x",
        nazwa="Skill X", consumes=None, produces=["raport.md"], needs=["docker"])

    rejestr = workflowy_api._rejestr([wiersz], SimpleNamespace(path="/repo"), "/home/u")

    skill = rejestr.skille["x"]
    assert (skill.id, skill.name, skill.role) == ("x", "Skill X", Rola.reviewer)
    assert (skill.consumes, skill.produces, skill.needs) == ([], ["raport.md"], ["docker"])
    assert skill.brief == ""
    assert str(skill.katalog) == "/repo/.cockpit/skills/x"
    assert rejestr.pominiete == []


WARTOSCI_NIE_DO_SKONSTRUOWANIA = {
    "tag_bool_z_napisem": "name: w\nsteps:\n  a: !!bool x\n",
    "tag_zbioru_z_napisem": "name: w\nsteps:\n  a: !!set x\n",
    "liczba_bez_cyfr": "name: w\nsteps:\n  a: !!int 0b\n",
    "data_spoza_kalendarza": "name: w\nsteps:\n  a: 2024-02-30\n",
}


@pytest.mark.parametrize("tresc", WARTOSCI_NIE_DO_SKONSTRUOWANIA.values(),
                         ids=WARTOSCI_NIE_DO_SKONSTRUOWANIA.keys())
async def test_zapis_workflow_z_wartoscia_nie_do_skonstruowania_to_422_z_opisem_a_stary_plik_zostaje(
    swiat, tresc,
):
    plik = _zapisz_wf_na_dysku(swiat, "x", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _zapisz(klient, "x", swiat.projekt_a, tresc)

    assert odp.status_code == 422
    assert odp.json() == {"detail": "niepoprawny YAML: nieprawidlowa wartosc"}
    assert "Traceback" not in odp.text
    assert "write_file" not in _typy_wywolan(swiat)
    assert plik.read_bytes() == WF_POPRAWNY.encode()


@pytest.mark.parametrize("tresc", WARTOSCI_NIE_DO_SKONSTRUOWANIA.values(),
                         ids=WARTOSCI_NIE_DO_SKONSTRUOWANIA.keys())
async def test_lista_workflow_z_plikiem_z_wartoscia_nie_do_skonstruowania_ma_go_z_jednym_bledem_a_nie_500(
    swiat, tresc,
):
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "ok", WF_POPRAWNY)
    _zapisz_wf_na_dysku(swiat, "zly", tresc)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _lista(klient, swiat.projekt_a)

    assert odp.status_code == 200, odp.text
    assert odp.json() == [
        {"name": "ok", "liczba_krokow": 2, "liczba_bledow": 0},
        {"name": "zly", "liczba_krokow": 0, "liczba_bledow": 1},
    ]


async def test_odpowiedz_na_zapis_workflow_ma_problemy_wczytania_przed_problemami_walidatora(swiat):
    _skille_testowe(swiat)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _zapisz(klient, "mieszany", swiat.projekt_a, WF_KROK_BEZ_SKILLA_I_NIEZNANY_SKILL)

    assert _problemy(odp) == [
        (BLAD, "bez-skilla", "krok nie ma pola skill ani system"),
        (BLAD, "dobry", "nieznany skill: ghost"),
    ]


LIMIT_TRESCI_WORKFLOWU = 131072   # niezalezna od kodu kopia: 512 KB / 4 bajty na znak


@pytest.mark.parametrize(("dlugosc", "status"), [
    (LIMIT_TRESCI_WORKFLOWU, 200), (LIMIT_TRESCI_WORKFLOWU + 1, 422)], ids=["rowno_limit", "limit_plus_1"])
async def test_tresc_workflow_do_131072_znakow_jest_zapisana_a_dluzsza_to_422_bez_zapisu(
    swiat, dlugosc, status,
):
    klient = await _klient_z_katalogiem(swiat)
    prefiks = "name: w\nsteps:\n  a:\n    skill: x\n# "
    tresc = prefiks + "z" * (dlugosc - len(prefiks))
    assert len(tresc) == dlugosc

    odp = await _zapisz(klient, "duzy", swiat.projekt_a, tresc)

    assert odp.status_code == status, odp.text[:200]
    assert _plik_wf(swiat, "duzy").exists() == (status == 200)
    if status == 200:
        assert _plik_wf(swiat, "duzy").read_bytes() == tresc.encode()


@pytest.mark.parametrize("tresc", WARTOSCI_NIE_DO_SKONSTRUOWANIA.values(),
                         ids=WARTOSCI_NIE_DO_SKONSTRUOWANIA.keys())
async def test_walidacja_pliku_z_wartoscia_nie_do_skonstruowania_to_jeden_blad_pliku_a_nie_500(
    swiat, tresc,
):
    _zapisz_wf_na_dysku(swiat, "x", tresc)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj(klient, "x", swiat.projekt_a)

    assert _problemy(odp) == [(BLAD, None, "niepoprawny YAML: nieprawidlowa wartosc")]


def test_problemy_pliku_to_problemy_wczytania_a_potem_walidacji_workflow():
    workflow, problemy = workflowy_api._problemy_pliku(
        "steps:\n  plan:\n    skill: planner\n", Rejestr(), "/home/u")

    assert workflow is not None
    assert [(p.krok, p.komunikat) for p in problemy] == [("plan", "nieznany skill: planner")]


# =================================================================================
# HAR-279: struktura workflow do odczytu i zapisu oraz walidacja bez zapisu
#   GET  /api/workflows/{name}            -> StrukturaWorkflowu
#   POST /api/workflows/{name}/validate   {kroki, pozycje}          -> OdpowiedzWalidacji
#   PUT  /api/workflows/{name}/structure  {kroki, pozycje, wersja}  -> OdpowiedzZapisuStruktury
# =================================================================================

WF_Z_POZYCJAMI = """\
# naglowek workflow
name: wydanie
steps:
  # komentarz przed planem
  plan:
    skill: planner   # kto planuje
  review:
    skill: recenzent
    needs:
      - plan
    fanout: 3   # trzech recenzentow
    consensus: 2
  # komentarz przed wdrozeniem
  koniec:
    skill: planner
    needs: [review]
positions:
  # uklad z kanwy
  plan: {x: 10, y: 20}
  review: {x: 210, y: 20.5}
  koniec: {x: 410, y: 20}
"""
POZYCJE = {"plan": {"x": 10.0, "y": 20.0}, "review": {"x": 210.0, "y": 20.5},
           "koniec": {"x": 410.0, "y": 20.0}}


def _sha(tresc: str) -> str:
    return hashlib.sha256(tresc.encode("utf-8")).hexdigest()


def _k(id_kroku: str, **pola) -> dict:
    return {"id": id_kroku, **pola}


def _kroki_pliku_z_pozycjami() -> list[dict]:
    return [
        _k("plan", skill="planner"),
        _k("review", skill="recenzent", needs=["plan"], fanout=3, consensus=2),
        _k("koniec", skill="planner", needs=["review"]),
    ]


async def _czytaj(klient, nazwa, projekt):
    return await klient.get(f"/api/workflows/{nazwa}", params={"project": projekt})


async def _waliduj_strukture(klient, nazwa, projekt, kroki, pozycje=None):
    return await klient.post(
        f"/api/workflows/{nazwa}/validate", params={"project": projekt},
        json={"kroki": kroki, "pozycje": pozycje or {}})


async def _zapisz_strukture(klient, nazwa, projekt, kroki, pozycje=None, *, wersja):
    return await klient.put(
        f"/api/workflows/{nazwa}/structure", params={"project": projekt},
        json={"kroki": kroki, "pozycje": pozycje or {}, "wersja": wersja})


def _dane_pliku(plik: Path) -> dict:
    return YAML(typ="safe").load(plik.read_text(encoding="utf-8"))


async def _swiat_z_plikiem(swiat, tresc=WF_Z_POZYCJAMI, user=None):
    _skille_testowe(swiat)
    plik = _zapisz_wf_na_dysku(swiat, "x", tresc)
    klient = await _klient_z_katalogiem(swiat, user) if user else await _klient_z_katalogiem(swiat)
    return klient, plik


def _nietkniety(swiat, plik, tresc=WF_Z_POZYCJAMI) -> None:
    assert plik.read_bytes() == tresc.encode("utf-8")
    assert "write_file" not in _typy_wywolan(swiat)


# --- kryterium 1: walidacja bez zapisu ------------------------------------------------------

async def test_walidacja_niezapisanej_struktury_z_cyklem_wskazuje_kroki_cyklu_a_plik_zostaje(swiat):
    klient, plik = await _swiat_z_plikiem(swiat, WF_POPRAWNY)
    przed = _drzewo(swiat)

    odp = await _waliduj_strukture(klient, "x", swiat.projekt_a, [
        _k("plan", skill="planner", needs=["review"]),
        _k("review", skill="recenzent", needs=["plan"])])

    assert _problemy(odp) == [
        (BLAD, "plan", "cykl w needs: plan → review → plan"),
        (BLAD, "review", "cykl w needs: review → plan → review")]
    _nietkniety(swiat, plik, WF_POPRAWNY)
    assert _drzewo(swiat) == przed


@pytest.mark.parametrize(("krok", "fragment"), [
    (_k("plan", skill="planner", fanout=0), "fanout"),
    (_k("plan"), "krok nie ma pola skill ani system"),
], ids=["zerowy_fanout", "krok_bez_skilla"])
async def test_blad_dziedzinowy_struktury_to_problem_przy_kroku_a_nie_odmowa_zadania(
    swiat, krok, fragment,
):
    klient, plik = await _swiat_z_plikiem(swiat, WF_POPRAWNY)

    odp = await _waliduj_strukture(klient, "x", swiat.projekt_a, [krok])

    problemy = _problemy(odp)
    assert any(p[:2] == (BLAD, "plan") and fragment in p[2] for p in problemy), problemy
    _nietkniety(swiat, plik, WF_POPRAWNY)


async def test_walidacja_struktury_nowego_workflow_bez_pliku_dziala_i_nic_nie_tworzy(swiat):
    _skille_testowe(swiat)
    klient = await _klient_z_katalogiem(swiat)

    odp = await _waliduj_strukture(klient, "nowy", swiat.projekt_a, [_k("plan", skill="ghost")])

    assert _problemy(odp) == [(BLAD, "plan", "nieznany skill: ghost")]
    assert not _plik_wf(swiat, "nowy").exists()
    assert "write_file" not in _typy_wywolan(swiat)


async def test_walidacja_struktury_i_zapis_tej_samej_struktury_zglaszaja_te_same_problemy(swiat):
    # `role` jest tylko w pliku: widzi ja wylacznie walidacja nanoszaca strukture na biezacy plik
    tresc = "name: x\nsteps:\n  plan:\n    skill: planner\n    role: reviewer\n"
    klient, _ = await _swiat_z_plikiem(swiat, tresc)
    kroki = [_k("plan", skill="planner"), _k("b", skill="ghost")]

    walidacja = _problemy(await _waliduj_strukture(klient, "x", swiat.projekt_a, kroki))
    zapis = _problemy(await _zapisz_strukture(
        klient, "x", swiat.projekt_a, kroki, wersja=_sha(tresc)))

    assert walidacja == zapis == [
        (OSTRZEZENIE, "plan", "role w kroku jest ignorowane: krok pojdzie z rola author"),
        (BLAD, "b", "nieznany skill: ghost")]


# --- kryterium 2: zapis i odczyt ------------------------------------------------------------

async def test_odczyt_workflow_oddaje_kroki_zaleznosci_pozycje_i_wersje_pliku(swiat):
    klient, plik = await _swiat_z_plikiem(swiat)

    odp = await _czytaj(klient, "x", swiat.projekt_a)

    assert odp.status_code == 200, odp.text
    dane = odp.json()
    assert [(k["id"], k["skill"], k["needs"], k["fanout"], k["consensus"]) for k in dane["kroki"]] == [
        ("plan", "planner", [], 1, None), ("review", "recenzent", ["plan"], 3, 2),
        ("koniec", "planner", ["review"], 1, None)]
    assert dane["pozycje"] == POZYCJE
    assert dane["niepoprawne"] == []
    assert dane["wersja"] == _sha(WF_Z_POZYCJAMI)
    assert (dane["run_startuje_ze"], dane["stan"]) == ("HEAD", "kopia robocza")
    _nietkniety(swiat, plik)


async def test_odczyt_workflow_zglasza_te_same_problemy_co_walidacja_pliku(swiat):
    klient, _ = await _swiat_z_plikiem(swiat, WF_DWA_BLEDY)

    odczyt = await _czytaj(klient, "x", swiat.projekt_a)
    walidacja = await _waliduj(klient, "x", swiat.projekt_a)

    assert odczyt.status_code == 200, odczyt.text
    assert odczyt.json()["problemy"] == walidacja.json()["problemy"] != []


async def test_zapisana_struktura_nowego_workflow_wraca_w_odczycie_z_tymi_samymi_krokami_i_pozycjami(
    swiat,
):
    _skille_testowe(swiat)
    klient = await _klient_z_katalogiem(swiat)
    assert not (swiat.korzen / ".cockpit" / "workflows").exists()
    kroki = [
        _k("plan", skill="planner"),
        _k("review", skill="recenzent", needs=["plan"], fanout=3, consensus=2, approval=True,
           on_fail={"retry": "plan", "max": 2}, budget_usd=5, max_turns=7)]
    pozycje = {"plan": {"x": -5, "y": 0}, "review": {"x": 200.5, "y": 40}}

    zapis = await _zapisz_strukture(klient, "nowy", swiat.projekt_a, kroki, pozycje, wersja=None)
    odczyt = await _czytaj(klient, "nowy", swiat.projekt_a)

    assert _problemy(zapis) == []
    assert odczyt.status_code == 200, odczyt.text
    wrocone = odczyt.json()["kroki"]
    assert [k["id"] for k in wrocone] == ["plan", "review"]
    for wyslany, wrocony in zip(kroki, wrocone, strict=True):
        assert {pole: wrocony[pole] for pole in wyslany} == wyslany
    assert odczyt.json()["pozycje"] == pozycje
    plik = _plik_wf(swiat, "nowy")
    assert _dane_pliku(plik)["positions"] == pozycje
    assert zapis.json()["wersja"] == odczyt.json()["wersja"] == _sha(plik.read_text("utf-8"))


async def test_zapis_struktury_bez_zmian_po_odczycie_nie_zmienia_tekstu_pliku(swiat):
    klient, plik = await _swiat_z_plikiem(swiat)
    odczyt = (await _czytaj(klient, "x", swiat.projekt_a)).json()

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, odczyt["kroki"], odczyt["pozycje"], wersja=odczyt["wersja"])

    assert odp.status_code == 200, odp.text
    assert plik.read_bytes() == WF_Z_POZYCJAMI.encode("utf-8")
    assert odp.json()["wersja"] == _sha(WF_Z_POZYCJAMI)


async def test_zapis_bez_zmian_niekanonicznie_sformatowanego_pliku_nie_zmienia_ani_bajtu(swiat):
    klient, plik = await _swiat_z_plikiem(swiat, PLIK_NIEKANONICZNY)
    odczyt = (await _czytaj(klient, "x", swiat.projekt_a)).json()

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, odczyt["kroki"], odczyt["pozycje"], wersja=odczyt["wersja"])

    assert odp.status_code == 200, odp.text
    assert plik.read_bytes() == PLIK_NIEKANONICZNY.encode("utf-8")


async def test_zmiana_samych_pozycji_trafia_do_pliku_a_kroki_zostaja_bez_zmian(swiat):
    klient, plik = await _swiat_z_plikiem(swiat)
    pozycje = {**POZYCJE, "review": {"x": 999.0, "y": 1.0}}

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, _kroki_pliku_z_pozycjami(), pozycje,
        wersja=_sha(WF_Z_POZYCJAMI))

    assert odp.status_code == 200, odp.text
    assert _dane_pliku(plik)["positions"] == pozycje
    tekst = plik.read_text("utf-8")
    assert tekst.split("positions:")[0] == WF_Z_POZYCJAMI.split("positions:")[0]


async def test_pierwsze_pozycje_w_pliku_bez_ukladu_dopisuja_sie_za_dotychczasowa_trescia(swiat):
    klient, plik = await _swiat_z_plikiem(swiat, WF_POPRAWNY)

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a,
        [_k("plan", skill="planner"), _k("review", skill="recenzent", needs=["plan"])],
        {"plan": {"x": 1, "y": 2}}, wersja=_sha(WF_POPRAWNY))

    assert odp.status_code == 200, odp.text
    assert plik.read_text("utf-8").startswith(WF_POPRAWNY)
    assert _dane_pliku(plik)["positions"] == {"plan": {"x": 1.0, "y": 2.0}}


async def test_usuniety_krok_znika_z_pliku_razem_ze_swoja_pozycja(swiat):
    klient, plik = await _swiat_z_plikiem(swiat)
    pozycje = {i: POZYCJE[i] for i in ("plan", "review")}

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, _kroki_pliku_z_pozycjami()[:2], pozycje,
        wersja=_sha(WF_Z_POZYCJAMI))

    assert odp.status_code == 200, odp.text
    dane = _dane_pliku(plik)
    assert list(dane["steps"]) == ["plan", "review"]
    assert dane["positions"] == pozycje


async def test_wersja_z_zapisu_struktury_wystarcza_do_nastepnego_zapisu(swiat):
    klient, plik = await _swiat_z_plikiem(swiat)
    kroki = _kroki_pliku_z_pozycjami()
    kroki[1]["fanout"] = 4
    pierwszy = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, kroki, POZYCJE, wersja=_sha(WF_Z_POZYCJAMI))
    assert pierwszy.status_code == 200, pierwszy.text
    kroki[1]["fanout"] = 5

    drugi = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, kroki, POZYCJE, wersja=pierwszy.json()["wersja"])

    assert drugi.status_code == 200, drugi.text
    assert _dane_pliku(plik)["steps"]["review"]["fanout"] == 5


async def test_struktura_z_bledami_walidatora_jest_zapisywana(swiat):
    klient, plik = await _swiat_z_plikiem(swiat, WF_POPRAWNY)

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, [_k("plan", skill="ghost")], wersja=_sha(WF_POPRAWNY))

    assert _problemy(odp) == [(BLAD, "plan", "nieznany skill: ghost")]
    assert _dane_pliku(plik)["steps"]["plan"]["skill"] == "ghost"


# --- kryterium 3: komentarze i kolejnosc ----------------------------------------------------

async def test_zmiana_jednego_kroku_zachowuje_komentarze_i_kolejnosc_pozostalych_kluczy(swiat):
    klient, plik = await _swiat_z_plikiem(swiat)
    kroki = _kroki_pliku_z_pozycjami()
    kroki[1]["fanout"] = 5

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, kroki, POZYCJE, wersja=_sha(WF_Z_POZYCJAMI))

    assert odp.status_code == 200, odp.text
    assert plik.read_text("utf-8") == WF_Z_POZYCJAMI.replace("fanout: 3 ", "fanout: 5 ")


# --- kroki i uklad, ktorych nie da sie odczytac ---------------------------------------------

WF_Z_KROKIEM_NIEPOPRAWNYM = """\
name: x
steps:
  plan:
    skill: planner
  zly:   # do poprawienia recznie
    skill: planner
    fanout: trzy
  luzny: tylko napis
positions:
  plan: {x: 1, y: 2}
  zly: {x: 3, y: 4}
"""


async def test_odczyt_wymienia_kroki_niepoprawne_a_zapis_bez_zmian_ich_nie_usuwa(swiat):
    klient, plik = await _swiat_z_plikiem(swiat, WF_Z_KROKIEM_NIEPOPRAWNYM)
    odp = await _czytaj(klient, "x", swiat.projekt_a)
    assert odp.status_code == 200, odp.text
    odczyt = odp.json()
    assert sorted(odczyt["niepoprawne"]) == ["luzny", "zly"]
    assert [k["id"] for k in odczyt["kroki"]] == ["plan"]

    zapis = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, odczyt["kroki"], odczyt["pozycje"], wersja=odczyt["wersja"])

    assert zapis.status_code == 200, zapis.text
    assert plik.read_bytes() == WF_Z_KROKIEM_NIEPOPRAWNYM.encode()


async def test_zmiana_poprawnego_kroku_nie_usuwa_z_pliku_krokow_niepoprawnych_ani_ich_pozycji(swiat):
    klient, plik = await _swiat_z_plikiem(swiat, WF_Z_KROKIEM_NIEPOPRAWNYM)
    odp = await _czytaj(klient, "x", swiat.projekt_a)
    assert odp.status_code == 200, odp.text
    odczyt = odp.json()
    odczyt["kroki"][0]["skill"] = "ghost"

    zapis = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, odczyt["kroki"], odczyt["pozycje"], wersja=odczyt["wersja"])

    assert zapis.status_code == 200, zapis.text
    assert plik.read_text("utf-8") == WF_Z_KROKIEM_NIEPOPRAWNYM.replace(
        "skill: planner", "skill: ghost", 1)


async def test_krok_przeslany_pod_nazwa_kroku_ktory_w_pliku_nie_jest_mapa_jest_odrzucony(swiat):
    klient, plik = await _swiat_z_plikiem(swiat, WF_Z_KROKIEM_NIEPOPRAWNYM)
    kroki = [_PLAN, _k("luzny", skill="planner")]

    walidacja = await _waliduj_strukture(klient, "x", swiat.projekt_a, kroki)
    zapis = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, kroki, wersja=_sha(WF_Z_KROKIEM_NIEPOPRAWNYM))

    assert (walidacja.status_code, zapis.status_code) == (422, 422), (walidacja.text, zapis.text)
    _nietkniety(swiat, plik, WF_Z_KROKIEM_NIEPOPRAWNYM)


ZLE_UKLADY = {
    "liczba": "positions: 5\n",
    "lista": "positions: [plan]\n",
    "pozycja_liczba": "positions:\n  plan: 5\n",
    "x_napis": "positions:\n  plan: {x: lewo, y: 1}\n",
    "brak_y": "positions:\n  plan: {x: 1}\n",
    "nie_liczba": "positions:\n  plan: {x: .nan, y: 1}\n",
}


@pytest.mark.parametrize("uklad", ZLE_UKLADY.values(), ids=ZLE_UKLADY.keys())
async def test_zle_zbudowany_uklad_w_pliku_to_problem_w_odczycie_a_zapis_go_nie_rusza(swiat, uklad):
    tresc = "name: x\nsteps:\n  plan:\n    skill: planner\n" + uklad
    klient, plik = await _swiat_z_plikiem(swiat, tresc)

    odczyt = await _czytaj(klient, "x", swiat.projekt_a)
    zapis = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, [_k("plan", skill="planner")], wersja=_sha(tresc))

    assert (odczyt.status_code, zapis.status_code) == (200, 200), (odczyt.text, zapis.text)
    assert odczyt.json()["problemy"], "zly uklad pominiety po cichu"
    _nietkniety(swiat, plik, tresc)


@pytest.mark.parametrize("tresc", [WF_NIEPOPRAWNY_YAML, "name: w\n"], ids=["yaml", "brak_steps"])
async def test_plik_nie_do_wczytania_nie_jest_nadpisywany_struktura(swiat, tresc):
    klient, plik = await _swiat_z_plikiem(swiat, tresc)

    odczyt = await _czytaj(klient, "x", swiat.projekt_a)
    zapis = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, [_k("plan", skill="planner")], wersja=_sha(tresc))

    assert (odczyt.status_code, zapis.status_code) == (200, 422), (odczyt.text, zapis.text)
    assert odczyt.json()["kroki"] == []
    assert [p["krok"] for p in odczyt.json()["problemy"]] == [None]
    _nietkniety(swiat, plik, tresc)


async def test_struktura_dajaca_plik_wiekszy_niz_limit_odczytu_runnera_nie_jest_zapisana(swiat):
    # 512 KB to limit odczytu runnera: plik tuz pod limitem da sie czytac, po dodaniu kroku juz nie
    poczatek = "name: x\nsteps:\n  plan:\n    skill: planner\n# "
    tresc = poczatek + "z" * (512 * 1024 - len(poczatek) - 20) + "\n"
    klient, plik = await _swiat_z_plikiem(swiat, tresc)
    assert (await _czytaj(klient, "x", swiat.projekt_a)).status_code == 200

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a,
        [_k("plan", skill="planner"), _k("nastepny-krok", skill="planner", needs=["plan"])],
        wersja=_sha(tresc))

    assert odp.status_code == 422, odp.text[:300]
    assert "512 KB" in odp.json()["detail"]
    _nietkniety(swiat, plik, tresc)


# --- kryterium 4: zapis po zmianie pliku ----------------------------------------------------

async def test_zapis_po_zmianie_pliku_od_wczytania_jest_odrzucony_a_plik_nietkniety(swiat):
    klient, plik = await _swiat_z_plikiem(swiat)
    wersja = (await _czytaj(klient, "x", swiat.projekt_a)).json()["wersja"]
    zmieniona = WF_Z_POZYCJAMI + "# dopisane w edytorze\n"
    plik.write_bytes(zmieniona.encode())

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, [_k("plan", skill="planner")], wersja=wersja)

    assert odp.status_code == 409, odp.text
    assert odp.json()["detail"] not in ("", "None")
    _nietkniety(swiat, plik, zmieniona)


async def test_zapis_bez_wersji_nie_nadpisuje_istniejacego_pliku(swiat):
    klient, plik = await _swiat_z_plikiem(swiat)

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, [_k("plan", skill="planner")], wersja=None)

    assert odp.status_code == 409, odp.text
    _nietkniety(swiat, plik)


async def test_zapis_z_wersja_pliku_ktory_zniknal_nie_tworzy_go_od_nowa(swiat):
    klient, plik = await _swiat_z_plikiem(swiat)
    plik.unlink()

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, [_k("plan", skill="planner")], wersja=_sha(WF_Z_POZYCJAMI))

    assert odp.status_code == 409, odp.text
    assert not plik.exists()


async def test_nowy_plik_powstaje_po_odpowiedzi_runnera_ze_pliku_nie_ma_bez_wzgledu_na_jej_tresc(swiat):
    _skille_testowe(swiat)
    klient = await _klient_z_katalogiem(swiat)
    swiat.runner.wymuszone["read_file"] = {
        "ok": False, "blad": "inny komunikat", "kod": "nie_istnieje"}

    odp = await _zapisz_strukture(
        klient, "nowy", swiat.projekt_a, [_k("plan", skill="planner")], wersja=None)

    assert odp.status_code == 200, odp.text
    assert _dane_pliku(_plik_wf(swiat, "nowy"))["steps"] == {"plan": {"skill": "planner"}}


NIEUDANE_ODCZYTY = {
    "blad_dysku_z_komunikatem_o_braku": {
        "ok": False, "blad": "sciezka nie istnieje", "kod": "blad_dysku"},
    "za_duzy": {"ok": False, "blad": "plik jest za duzy", "kod": "za_duzy"},
    "binarny": {"ok": False, "blad": "plik nie jest tekstem", "kod": "binarny"},
    "brak_odpowiedzi": TimeoutError(),
    "zly_ksztalt": {"ok": True, "wynik": {"sciezka": "x"}},
}


@pytest.mark.parametrize("odpowiedz", NIEUDANE_ODCZYTY.values(), ids=NIEUDANE_ODCZYTY.keys())
async def test_nieudany_odczyt_pliku_nie_jest_brakiem_pliku_i_nic_nie_zapisuje(swiat, odpowiedz):
    klient, plik = await _swiat_z_plikiem(swiat)
    swiat.runner.wymuszone["read_file"] = odpowiedz

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, [_k("plan", skill="planner")], wersja=None)

    assert odp.status_code == 409, odp.text
    _nietkniety(swiat, plik)


async def test_odczyt_struktury_nieistniejacego_workflow_to_409_z_komunikatem_runnera(swiat):
    klient = await _klient_z_katalogiem(swiat)

    odp = await _czytaj(klient, "nie-ma", swiat.projekt_a)

    assert (odp.status_code, odp.json()) == (409, {"detail": "sciezka nie istnieje"})


async def test_zly_ksztalt_katalogu_runnera_przy_zapisie_struktury_to_409_bez_zapisu(swiat):
    klient, plik = await _swiat_z_plikiem(swiat)
    _wymus_katalog(swiat, [1])

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, [_k("plan", skill="planner")], wersja=_sha(WF_Z_POZYCJAMI))

    assert odp.status_code == 409, odp.text
    _nietkniety(swiat, plik)


@pytest.mark.parametrize(("kod", "status"), [("poza_zakresem", 403), ("blad_dysku", 409)])
async def test_odmowa_runnera_przy_zapisie_struktury_wraca_jako_blad_a_plik_zostaje(swiat, kod, status):
    klient, plik = await _swiat_z_plikiem(swiat)
    swiat.runner.wymuszone["write_file"] = {"ok": False, "blad": "odmowa runnera", "kod": kod}

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, [_k("plan", skill="planner")], wersja=_sha(WF_Z_POZYCJAMI))

    assert (odp.status_code, odp.json()) == (status, {"detail": "odmowa runnera"})
    assert plik.read_bytes() == WF_Z_POZYCJAMI.encode()


# --- zle cialo zadania ----------------------------------------------------------------------

_PLAN = _k("plan", skill="planner")
ZLE_STRUKTURY = {
    "fanout_napis": {"kroki": [_k("plan", skill="planner", fanout="3")]},
    "fanout_bool": {"kroki": [_k("plan", skill="planner", fanout=True)]},
    "approval_liczba": {"kroki": [_k("plan", skill="planner", approval=1)]},
    "needs_napis": {"kroki": [_k("plan", skill="planner", needs="review")]},
    "max_napis": {"kroki": [_k("plan", skill="planner", on_fail={"retry": "a", "max": "2"})]},
    "nieznane_pole_kroku": {"kroki": [_k("plan", skill="planner", role="author")]},
    "nieznane_pole_ciala": {"kroki": [_PLAN], "tresc": "steps: {}"},
    "krok_bez_id": {"kroki": [{"skill": "planner"}]},
    "brak_krokow": {},
    "za_dlugi_napis": {"kroki": [_k("plan", skill="x" * 1_000_000)]},
    "za_dluga_lista": {"kroki": [_k("plan", skill="planner", needs=["a"] * 100_000)]},
    "zdublowany_krok": {"kroki": [_PLAN, _PLAN]},
    "pozycja_nieznanego_kroku": {"kroki": [_PLAN], "pozycje": {"duch": {"x": 1, "y": 1}}},
}


@pytest.mark.parametrize("cialo", ZLE_STRUKTURY.values(), ids=ZLE_STRUKTURY.keys())
async def test_zle_cialo_struktury_to_422_na_walidacji_i_zapisie_a_plik_zostaje(swiat, cialo):
    klient, plik = await _swiat_z_plikiem(swiat)
    params = {"project": swiat.projekt_a}

    walidacja = await klient.post("/api/workflows/x/validate", params=params, json=cialo)
    zapis = await klient.put(
        "/api/workflows/x/structure", params=params,
        json={**cialo, "wersja": _sha(WF_Z_POZYCJAMI)})

    assert (walidacja.status_code, zapis.status_code) == (422, 422), (walidacja.text, zapis.text)
    _nietkniety(swiat, plik)


async def test_zapis_struktury_bez_pola_wersja_to_422_a_plik_zostaje(swiat):
    klient, plik = await _swiat_z_plikiem(swiat)

    odp = await klient.put(
        "/api/workflows/x/structure", params={"project": swiat.projekt_a},
        json={"kroki": [_PLAN]})

    assert odp.status_code == 422, odp.text
    _nietkniety(swiat, plik)


@pytest.mark.parametrize("liczba", ["NaN", "Infinity"])
async def test_pozycja_ktora_nie_jest_skonczona_liczba_to_422_a_plik_zostaje(swiat, liczba):
    klient, plik = await _swiat_z_plikiem(swiat)
    cialo = ('{"kroki": [{"id": "plan", "skill": "planner"}], "pozycje": {"plan": '
             f'{{"x": {liczba}, "y": 1}}}}, "wersja": "{_sha(WF_Z_POZYCJAMI)}"}}')

    odp = await klient.put(
        "/api/workflows/x/structure", params={"project": swiat.projekt_a}, content=cialo,
        headers={"Content-Type": "application/json"})

    assert odp.status_code == 422, odp.text
    _nietkniety(swiat, plik)


# --- kryterium 5: uprawnienia i zespoly -----------------------------------------------------

async def _trasa_struktury(klient, rodzaj, nazwa, projekt, wersja=None):
    if rodzaj == "odczyt":
        return await _czytaj(klient, nazwa, projekt)
    if rodzaj == "walidacja":
        return await _waliduj_strukture(klient, nazwa, projekt, [_PLAN])
    return await _zapisz_strukture(klient, nazwa, projekt, [_PLAN], wersja=wersja)


TRASY_STRUKTURY = ["odczyt", "walidacja", "zapis"]


async def test_obserwator_czyta_i_sprawdza_workflow_ale_go_nie_zapisuje(swiat):
    klient, plik = await _swiat_z_plikiem(swiat, user=swiat.obserwator_a)

    odczyt = await _czytaj(klient, "x", swiat.projekt_a)
    walidacja = await _waliduj_strukture(klient, "x", swiat.projekt_a, [_PLAN])
    zapis = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, [_PLAN], wersja=_sha(WF_Z_POZYCJAMI))

    assert (odczyt.status_code, walidacja.status_code, zapis.status_code) == (200, 200, 403)
    _nietkniety(swiat, plik)


async def test_czlonek_zespolu_zapisuje_strukture_workflow(swiat):
    klient, plik = await _swiat_z_plikiem(swiat, user=swiat.czlonek_a)

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, [_PLAN], wersja=_sha(WF_Z_POZYCJAMI))

    assert odp.status_code == 200, odp.text
    assert list(_dane_pliku(plik)["steps"]) == ["plan"]


@pytest.mark.parametrize("rodzaj", TRASY_STRUKTURY)
async def test_workflow_innego_zespolu_daje_404_a_jego_plik_zostaje(swiat, rodzaj):
    cudzy_plik = swiat.korzen_b / ".cockpit" / "workflows" / "x.yaml"
    cudzy_plik.parent.mkdir(parents=True)
    cudzy_plik.write_bytes(WF_POPRAWNY.encode())
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _trasa_struktury(klient, rodzaj, "x", swiat.projekt_b, _sha(WF_POPRAWNY))

    assert (odp.status_code, odp.json()) == (404, {"detail": KOMUNIKAT_PROJEKT_NIEZNANY})
    assert swiat.runner.wywolania == []
    assert cudzy_plik.read_bytes() == WF_POPRAWNY.encode()


@pytest.mark.parametrize("rodzaj", TRASY_STRUKTURY)
async def test_runner_offline_daje_409_na_trasach_struktury_workflow(swiat, rodzaj):
    klient, plik = await _swiat_z_plikiem(swiat)
    for rid in (swiat.runner_a, swiat.runner_a2):
        bus.mark_runner_disconnected(rid)

    odp = await _trasa_struktury(klient, rodzaj, "x", swiat.projekt_a, _sha(WF_Z_POZYCJAMI))

    assert (odp.status_code, odp.json()) == (409, {"detail": KOMUNIKAT_OFFLINE})
    assert swiat.runner.wywolania == []
    assert plik.read_bytes() == WF_Z_POZYCJAMI.encode()


@pytest.mark.parametrize("rodzaj", TRASY_STRUKTURY)
async def test_zla_nazwa_workflow_to_422_na_trasach_struktury(swiat, rodzaj):
    klient = await _klient_z_katalogiem(swiat)

    odp = await _trasa_struktury(klient, rodzaj, ".ukryta", swiat.projekt_a)

    assert (odp.status_code, odp.json()) == (422, {"detail": KOMUNIKAT_NAZWY})
    assert swiat.runner.wywolania == []


# --- poprawka po krytyku: wejscia, ktore nie moga konczyc sie awaria --------------------------

@pytest.mark.parametrize("trasa", ["walidacja", "zapis"])
async def test_cykl_tysiaca_krokow_to_odmowa_a_nie_awaria_i_plik_zostaje(swiat, trasa):
    klient, plik = await _swiat_z_plikiem(swiat, WF_POPRAWNY)
    kroki = [_k(f"k{i}", skill="planner", needs=[f"k{(i + 1) % 1000}"]) for i in range(1000)]

    if trasa == "walidacja":
        odp = await _waliduj_strukture(klient, "x", swiat.projekt_a, kroki)
    else:
        odp = await _zapisz_strukture(
            klient, "x", swiat.projekt_a, kroki, wersja=_sha(WF_POPRAWNY))

    assert odp.status_code == 422, odp.text[:300]
    assert odp.json()["detail"] not in ("", "None")
    _nietkniety(swiat, plik, WF_POPRAWNY)


async def test_odczyt_workflow_z_nazwa_kroku_ktorej_nie_da_sie_odeslac_to_409_a_nie_awaria(swiat):
    tresc = 'name: x\nsteps:\n  "\\ud800":\n    skill: planner\n'
    klient, plik = await _swiat_z_plikiem(swiat, tresc)

    odp = await _czytaj(klient, "x", swiat.projekt_a)

    assert odp.status_code == 409, odp.text[:300]
    assert odp.json()["detail"] not in ("", "None")
    _nietkniety(swiat, plik, tresc)


# --- poprawka po krytyku: zapis nie zmienia niczego poza tym, o co proszono ---------------------

WF_KROKI_ZE_SCALENIA = "x: &x {a: {skill: planner}}\nsteps: {<<: *x, b: {skill: planner}}\n"
WF_POLE_ZE_SCALENIA = """\
name: x
steps:
  a: &a
    skill: planner
    consensus: 1
  b:
    <<: *a
"""
WF_WSPOLNE_SCALENIE = """\
name: x
steps:
  a: &a
    skill: planner
    fanout: 2
  b:
    <<: *a
"""
WF_ALIAS_KROKU = """\
name: x
steps:
  a: &a
    skill: planner
    fanout: 2
  b: *a
"""
NIE_DO_NANIESIENIA = {
    "usuniecie_kroku_ze_scalenia": (WF_KROKI_ZE_SCALENIA, [_k("b", skill="planner")]),
    "usuniecie_pola_ze_scalenia": (
        WF_POLE_ZE_SCALENIA,
        [_k("a", skill="planner", consensus=1), _k("b", skill="planner")]),
    "zmiana_kroku_dziedziczonego_przez_scalenie": (
        WF_WSPOLNE_SCALENIE,
        [_k("a", skill="planner", fanout=4), _k("b", skill="planner", fanout=2)]),
    # b=5, nie 2: przy 2 wspolny wezel wraca do starej wartosci i tekst sie nie zmienia
    "rozne_wartosci_dla_kroku_i_jego_aliasu": (
        WF_ALIAS_KROKU,
        [_k("a", skill="planner", fanout=4), _k("b", skill="planner", fanout=5)]),
}


@pytest.mark.parametrize(("tresc", "kroki"), NIE_DO_NANIESIENIA.values(), ids=NIE_DO_NANIESIENIA.keys())
async def test_zmiana_ktorej_nie_da_sie_zapisac_bez_skutkow_ubocznych_jest_odrzucona(
    swiat, tresc, kroki,
):
    klient, plik = await _swiat_z_plikiem(swiat, tresc)

    odp = await _zapisz_strukture(klient, "x", swiat.projekt_a, kroki, wersja=_sha(tresc))

    assert odp.status_code == 422, (odp.text, plik.read_text("utf-8"))
    _nietkniety(swiat, plik, tresc)


async def test_przesuniecie_jednego_kroku_nie_przesuwa_po_cichu_drugiego_o_wspolnej_pozycji(swiat):
    tresc = WF_POPRAWNY + "positions:\n  plan: &p {x: 1, y: 2}\n  review: *p\n"
    klient, plik = await _swiat_z_plikiem(swiat, tresc)

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a,
        [_k("plan", skill="planner"), _k("review", skill="recenzent", needs=["plan"])],
        {"plan": {"x": 50, "y": 2}, "review": {"x": 1, "y": 2}}, wersja=_sha(tresc))

    assert odp.status_code == 422, (odp.text, plik.read_text("utf-8"))
    _nietkniety(swiat, plik, tresc)


async def test_zapis_zostawia_w_pliku_pozycje_ktorej_nie_dalo_sie_odczytac(swiat):
    tresc = "name: x\nsteps:\n  plan:\n    skill: planner\npositions:\n  plan: {x: lewo, y: 1}\n"
    klient, plik = await _swiat_z_plikiem(swiat, tresc)
    odczyt = (await _czytaj(klient, "x", swiat.projekt_a)).json()
    assert odczyt["pozycje"] == {}
    odczyt["kroki"][0]["skill"] = "ghost"

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, odczyt["kroki"], odczyt["pozycje"], wersja=odczyt["wersja"])

    assert odp.status_code == 200, odp.text
    assert plik.read_text("utf-8") == tresc.replace("skill: planner", "skill: ghost")


# --- poprawka po krytyku (kryterium 3): komentarz nastepnego kroku ------------------------------
# ruamel trzyma komentarz sprzed `c` przy ostatniej wartosci kroku `b`

WF_KOMENTARZ_PRZED_C = """\
name: x
steps:
  a:
    skill: planner
  d:
    skill: planner
  b:
    skill: planner
    needs:
      - a
  # komentarz c
  c:
    skill: planner
"""


def _kroki_przed_c(**b) -> list[dict]:
    return [_k("a", skill="planner"), _k("d", skill="planner"),
            _k("b", skill="planner", **b), _k("c", skill="planner")]


async def _zapisz_i_przeczytaj(swiat, tresc, kroki, pozycje=None) -> str:
    klient, plik = await _swiat_z_plikiem(swiat, tresc)
    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, kroki, pozycje, wersja=_sha(tresc))
    assert odp.status_code == 200, odp.text
    return plik.read_text("utf-8")


ZALEZNOSCI = "    needs:\n      - a\n"
DWIE_ZALEZNOSCI = "    needs:\n      - a\n      - d\n"
ZMIANY_OSTATNIEGO_POLA = {
    "zmiana_zaleznosci": (
        WF_KOMENTARZ_PRZED_C, _kroki_przed_c(needs=["d"]),
        WF_KOMENTARZ_PRZED_C.replace(ZALEZNOSCI, "    needs:\n      - d\n")),
    "dodanie_zaleznosci": (
        WF_KOMENTARZ_PRZED_C, _kroki_przed_c(needs=["a", "d"]),
        WF_KOMENTARZ_PRZED_C.replace(ZALEZNOSCI, DWIE_ZALEZNOSCI)),
    "usuniecie_zaleznosci": (
        WF_KOMENTARZ_PRZED_C.replace(ZALEZNOSCI, DWIE_ZALEZNOSCI), _kroki_przed_c(needs=["a"]),
        WF_KOMENTARZ_PRZED_C),
    "usuniecie_ostatniego_pola": (
        WF_KOMENTARZ_PRZED_C.replace(ZALEZNOSCI, ZALEZNOSCI + "    consensus: 3\n"),
        _kroki_przed_c(needs=["a"]), WF_KOMENTARZ_PRZED_C),
    "usuniecie_kroku": (
        WF_KOMENTARZ_PRZED_C,
        [k for k in _kroki_przed_c() if k["id"] != "b"],
        WF_KOMENTARZ_PRZED_C.replace("  b:\n    skill: planner\n" + ZALEZNOSCI, "")),
}


@pytest.mark.parametrize(("tresc", "kroki", "oczekiwany"), ZMIANY_OSTATNIEGO_POLA.values(),
                         ids=ZMIANY_OSTATNIEGO_POLA.keys())
async def test_zmiana_konca_kroku_nie_kasuje_komentarza_nastepnego_kroku(
    swiat, tresc, kroki, oczekiwany,
):
    assert await _zapisz_i_przeczytaj(swiat, tresc, kroki) == oczekiwany


async def test_usuniecie_wszystkich_zaleznosci_nie_kasuje_komentarza_nastepnego_kroku(swiat):
    tekst = await _zapisz_i_przeczytaj(swiat, WF_KOMENTARZ_PRZED_C, _kroki_przed_c(needs=[]))

    assert "\n  # komentarz c\n  c:\n" in tekst
    assert YAML(typ="safe").load(tekst)["steps"]["b"].get("needs", []) == []


async def test_przestawienie_krokow_przenosi_komentarz_razem_z_krokiem_ktory_opisuje(swiat):
    a, d, b, c = _kroki_przed_c(needs=["a"])

    tekst = await _zapisz_i_przeczytaj(swiat, WF_KOMENTARZ_PRZED_C, [a, d, c, b])

    assert list(YAML(typ="safe").load(tekst)["steps"]) == ["a", "d", "c", "b"]
    assert "\n  # komentarz c\n  c:\n" in tekst
    assert tekst.count("# komentarz c") == 1


async def test_dodany_na_koncu_krok_nie_wciaga_do_krokow_komentarza_sprzed_ukladu(swiat):
    tresc = (
        "name: x\nsteps:\n  a:\n    skill: planner\n  b:\n    skill: planner\n"
        "    needs:\n      - a\n# komentarz ukladu\npositions:\n  a: {x: 1, y: 2}\n")
    kroki = [_k("a", skill="planner"), _k("b", skill="planner", needs=["a"]),
             _k("c", skill="planner")]

    tekst = await _zapisz_i_przeczytaj(swiat, tresc, kroki, {"a": {"x": 1, "y": 2}})

    assert list(YAML(typ="safe").load(tekst)["steps"]) == ["a", "b", "c"]
    assert "\n# komentarz ukladu\npositions:\n" in tekst
    assert tekst.count("# komentarz ukladu") == 1


# --- poprawka po krytyku: tresc, ktora tylko wyglada na komentarz -------------------------------

WF_TEKST_WIELOLINIOWY = """\
name: x
steps:
  a:
    skill: planner
    notatka: |
      tekst
      # to tresc, nie komentarz

      dalej
      # ostatnia linia
  b:
    skill: planner
    fanout: 2
"""
WF_TEKST_NA_KONCU_PLIKU = (
    "name: x\nsteps:\n  a:\n    skill: planner\nopis: |\n  tekst\n  # ostatnia linia\n")
WF_TEKST_Z_PUSTYMI_LINIAMI = (
    "name: x\nsteps:\n  a:\n    skill: planner\n    notatka: |+\n      tekst\n\n\n"
    "  b:\n    skill: planner\n    fanout: 2\n")
TEKSTY_WIELOLINIOWE = {
    "zmiana_nastepnego_kroku": (
        WF_TEKST_WIELOLINIOWY, [_k("a", skill="planner"), _k("b", skill="planner", fanout=3)], None,
        WF_TEKST_WIELOLINIOWY.replace("fanout: 2", "fanout: 3")),
    "nowe_pole_za_tekstem": (
        WF_TEKST_WIELOLINIOWY,
        [_k("a", skill="planner", fanout=3), _k("b", skill="planner", fanout=2)], None,
        WF_TEKST_WIELOLINIOWY.replace("  b:\n", "    fanout: 3\n  b:\n")),
    "tekst_na_koncu_pliku": (
        WF_TEKST_NA_KONCU_PLIKU, [_k("a", skill="planner", fanout=3)], None,
        WF_TEKST_NA_KONCU_PLIKU.replace("opis:", "    fanout: 3\nopis:")),
    "tekst_na_koncu_pliku_i_pierwsze_pozycje": (
        WF_TEKST_NA_KONCU_PLIKU, [_k("a", skill="planner")], {"a": {"x": 1, "y": 2}},
        WF_TEKST_NA_KONCU_PLIKU + "positions:\n  a: {x: 1.0, y: 2.0}\n"),
    "zachowane_puste_linie_tekstu": (
        WF_TEKST_Z_PUSTYMI_LINIAMI,
        [_k("a", skill="planner"), _k("b", skill="planner", fanout=3)], None,
        WF_TEKST_Z_PUSTYMI_LINIAMI.replace("fanout: 2", "fanout: 3")),
}


@pytest.mark.parametrize(("tresc", "kroki", "pozycje", "oczekiwany"), TEKSTY_WIELOLINIOWE.values(),
                         ids=TEKSTY_WIELOLINIOWE.keys())
async def test_zapis_nie_rusza_tresci_tekstu_wieloliniowego(swiat, tresc, kroki, pozycje, oczekiwany):
    assert await _zapisz_i_przeczytaj(swiat, tresc, kroki, pozycje) == oczekiwany


WF_ZAKOMENTOWANE_POLE = WF_KOMENTARZ_PRZED_C.replace("  # komentarz c\n", "    # fanout: 3\n")


async def test_zmiana_zaleznosci_zostawia_zakomentowane_pole_na_koncu_kroku(swiat):
    tekst = await _zapisz_i_przeczytaj(swiat, WF_ZAKOMENTOWANE_POLE, _kroki_przed_c(needs=["d"]))

    assert tekst == WF_ZAKOMENTOWANE_POLE.replace(ZALEZNOSCI, "    needs:\n      - d\n")


async def test_usuniecie_ostatniego_kroku_zostawia_komentarz_nad_ukladem(swiat):
    poczatek = "name: x\nsteps:\n  a:\n    skill: planner\n"
    ostatni = "  b:\n    skill: planner\n    needs:\n      - a\n"
    uklad = "# komentarz ukladu\npositions:\n  a: {x: 1, y: 2}\n"

    tekst = await _zapisz_i_przeczytaj(
        swiat, poczatek + ostatni + uklad + "  b: {x: 3, y: 4}\n",
        [_k("a", skill="planner")], {"a": {"x": 1, "y": 2}})

    assert tekst == poczatek + uklad


async def test_zapis_pliku_z_koncami_linii_windows_ich_nie_zmienia(swiat):
    tresc = WF_KOMENTARZ_PRZED_C.replace("\n", "\r\n")
    klient, plik = await _swiat_z_plikiem(swiat, tresc)

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, _kroki_przed_c(needs=["d"]), wersja=_sha(tresc))

    assert odp.status_code == 200, odp.text
    oczekiwany = WF_KOMENTARZ_PRZED_C.replace(ZALEZNOSCI, "    needs:\n      - d\n")
    assert plik.read_bytes() == oczekiwany.replace("\n", "\r\n").encode()


# --- poprawka po krytyku: limit zaleznosci i napis nie do odeslania -----------------------------

def _kroki_z_tysiacem_zaleznosci(ile: int) -> list[dict]:
    return [_k("plan", skill="planner")] + [
        _k(f"s{i}", skill="planner", needs=["plan"] * 1000) for i in range(ile)]


@pytest.mark.parametrize("trasa", ["walidacja", "zapis"])
async def test_ponad_10000_zaleznosci_lacznie_to_odmowa_a_plik_zostaje(swiat, trasa):
    klient, plik = await _swiat_z_plikiem(swiat, WF_POPRAWNY)
    kroki = _kroki_z_tysiacem_zaleznosci(10) + [_k("jeszcze", skill="planner", needs=["plan"])]

    if trasa == "walidacja":
        odp = await _waliduj_strukture(klient, "x", swiat.projekt_a, kroki)
    else:
        odp = await _zapisz_strukture(
            klient, "x", swiat.projekt_a, kroki, wersja=_sha(WF_POPRAWNY))

    assert (odp.status_code, odp.json()) == (
        422, {"detail": "za duzo zaleznosci w workflow (limit 10000)"})
    _nietkniety(swiat, plik, WF_POPRAWNY)


async def test_rowno_10000_zaleznosci_lacznie_jest_sprawdzane(swiat):
    klient, _ = await _swiat_z_plikiem(swiat, WF_POPRAWNY)

    odp = await _waliduj_strukture(
        klient, "x", swiat.projekt_a, _kroki_z_tysiacem_zaleznosci(10))

    assert odp.status_code == 200, odp.text[:300]


@pytest.mark.parametrize("trasa", ["walidacja", "zapis"])
async def test_struktura_na_pliku_z_napisem_nie_do_odeslania_to_409_a_plik_zostaje(swiat, trasa):
    # krok nie bedacy mapa zostaje w pliku, a jego problem niesie nazwe z samotnym surogatem
    tresc = 'name: x\nsteps:\n  plan:\n    skill: planner\n  "\\ud800": tylko napis\n'
    klient, plik = await _swiat_z_plikiem(swiat, tresc)
    kroki = [_k("plan", skill="planner", fanout=2)]

    if trasa == "walidacja":
        odp = await _waliduj_strukture(klient, "x", swiat.projekt_a, kroki)
    else:
        odp = await _zapisz_strukture(klient, "x", swiat.projekt_a, kroki, wersja=_sha(tresc))

    assert odp.status_code == 409, odp.text[:300]
    _nietkniety(swiat, plik, tresc)


async def test_zmiana_zaleznosci_powtorzonych_aliasem_poza_krokami_jest_odrzucona(swiat):
    # kroki i pozycje wyszlyby zgodne z przyslanymi; po cichu zmienilaby sie tylko `kopia`
    tresc = (
        "name: x\nsteps:\n  plan:\n    skill: planner\n  koniec:\n    skill: planner\n"
        "  review:\n    skill: recenzent\n    needs: &z [plan]\nkopia: *z\n")
    klient, plik = await _swiat_z_plikiem(swiat, tresc)
    kroki = [_k("plan", skill="planner"), _k("koniec", skill="planner"),
             _k("review", skill="recenzent", needs=["plan", "koniec"])]

    odp = await _zapisz_strukture(klient, "x", swiat.projekt_a, kroki, wersja=_sha(tresc))

    assert odp.status_code == 422, (odp.text, plik.read_text("utf-8"))
    _nietkniety(swiat, plik, tresc)


# --- runda 2 krytyka: zapis zmienia tylko zadana roznice albo odmawia ----------------------------

WF_JEDEN_KROK = "name: x\nsteps:\n  a:\n    skill: planner\n"
NIE_DO_PRZENIESIENIA = {
    "same_znaki_cr_jako_konce_linii": WF_JEDEN_KROK.replace("\n", "\r"),
    "liczba_szesnastkowa_na_5000_cyfr": "t: 0x" + "f" * 5000 + "\n" + WF_JEDEN_KROK,
}


@pytest.mark.parametrize("tresc", NIE_DO_PRZENIESIENIA.values(), ids=NIE_DO_PRZENIESIENIA.keys())
async def test_plik_ktorego_zapis_nie_umie_przeniesc_jest_odrzucony_a_nie_konczy_sie_awaria(
    swiat, tresc,
):
    klient, plik = await _swiat_z_plikiem(swiat, tresc)

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, [_k("a", skill="planner", fanout=2)], wersja=_sha(tresc))

    assert odp.status_code == 422, odp.text[:300]
    _nietkniety(swiat, plik, tresc)


ZALEZNOSCI_Z_KOMENTARZAMI = "      - a   # bo a\n      # dlaczego c\n      - c   # bo c\n"
WF_KOMENTARZE_ZALEZNOSCI = (
    WF_JEDEN_KROK + "  c:\n    skill: planner\n  d:\n    skill: planner\n"
    "  b:\n    skill: planner\n    needs:\n" + ZALEZNOSCI_Z_KOMENTARZAMI)


@pytest.mark.parametrize(("needs", "linie"), [
    (["a", "c", "d"], ZALEZNOSCI_Z_KOMENTARZAMI + "      - d\n"),
    (["c", "d"], "      # dlaczego c\n      - c   # bo c\n      - d\n"),
], ids=["dopisana_zaleznosc", "dopisana_i_usunieta"])
async def test_zmiana_zaleznosci_zachowuje_komentarze_pozostajacych_zaleznosci(swiat, needs, linie):
    kroki = [_k("a", skill="planner"), _k("c", skill="planner"), _k("d", skill="planner"),
             _k("b", skill="planner", needs=needs)]

    tekst = await _zapisz_i_przeczytaj(swiat, WF_KOMENTARZE_ZALEZNOSCI, kroki)

    assert tekst == WF_KOMENTARZE_ZALEZNOSCI.replace(ZALEZNOSCI_Z_KOMENTARZAMI, linie)


@pytest.mark.parametrize("przed_dokumentem", [
    "# naglowek\n---\n", "%YAML 1.1\n---\n", "# naglowek\n\n---\n", "# naglowek\n--- # wydanie\n",
], ids=["komentarz_i_znacznik_dokumentu", "dyrektywa_yaml", "pusta_linia_przed_znacznikiem",
        "komentarz_przy_znaczniku"])
async def test_zapis_zachowuje_to_co_stoi_przed_dokumentem(swiat, przed_dokumentem):
    tresc = przed_dokumentem + WF_JEDEN_KROK

    tekst = await _zapisz_i_przeczytaj(swiat, tresc, [_k("a", skill="planner", fanout=2)])

    assert tekst == tresc + "    fanout: 2\n"


async def test_zmiana_liczby_ponowien_zachowuje_nieznany_klucz_w_on_fail(swiat):
    tresc = (
        WF_JEDEN_KROK + "  b:\n    skill: planner\n"
        "    on_fail: {retry: a, max: 2, note: wazne}\n")

    tekst = await _zapisz_i_przeczytaj(swiat, tresc, [
        _k("a", skill="planner"), _k("b", skill="planner", on_fail={"retry": "a", "max": 3})])

    assert tekst == tresc.replace("max: 2", "max: 3")


async def test_zmiana_zaleznosci_powtorzonych_aliasem_w_innym_kroku_jest_odrzucona(swiat):
    tresc = (
        WF_JEDEN_KROK + "    needs: &z [b]\n  b:\n    skill: planner\n    notatka: *z\n"
        "  c:\n    skill: planner\n")
    klient, plik = await _swiat_z_plikiem(swiat, tresc)
    kroki = [_k("a", skill="planner", needs=["b", "c"]), _k("b", skill="planner"),
             _k("c", skill="planner")]

    odp = await _zapisz_strukture(klient, "x", swiat.projekt_a, kroki, wersja=_sha(tresc))

    assert odp.status_code == 422, (odp.text, plik.read_text("utf-8"))
    _nietkniety(swiat, plik, tresc)


async def test_przesuniecie_kroku_o_pozycji_powtorzonej_w_cudzym_wpisie_ukladu_jest_odrzucone(swiat):
    tresc = WF_JEDEN_KROK + "positions:\n  a: &p {x: 1, y: 2}\n  duch: *p\n"
    klient, plik = await _swiat_z_plikiem(swiat, tresc)

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, [_k("a", skill="planner")], {"a": {"x": 5, "y": 2}},
        wersja=_sha(tresc))

    assert odp.status_code == 422, (odp.text, plik.read_text("utf-8"))
    _nietkniety(swiat, plik, tresc)


async def test_przesuniecie_kroku_zostawia_w_ukladzie_wpis_po_nieistniejacym_kroku(swiat):
    tresc = WF_JEDEN_KROK + "positions:\n  a: {x: 1, y: 2}\n  duch: {x: 9, y: 9}\n"

    tekst = await _zapisz_i_przeczytaj(
        swiat, tresc, [_k("a", skill="planner")], {"a": {"x": 5, "y": 2}})

    assert tekst == tresc.replace("x: 1,", "x: 5.0,")


async def test_odczyt_struktury_z_dlugim_cyklem_zaleznosci_to_problem_pliku_a_nie_awaria(swiat):
    tresc = "name: x\nsteps:\n" + "".join(
        f"  k{i}:\n    skill: planner\n    needs: [k{(i + 1) % 1000}]\n" for i in range(1000))
    klient, plik = await _swiat_z_plikiem(swiat, tresc)

    odp = await _czytaj(klient, "x", swiat.projekt_a)

    assert _problemy(odp) == [(BLAD, None, "zbyt dlugi lancuch zaleznosci krokow")]
    assert len(odp.json()["kroki"]) == 1000
    _nietkniety(swiat, plik, tresc)


# --- runda 2 krytyka: galezie, ktore po naprawie chronia tresc pliku ----------------------------

WF_TRZY_KROKI = WF_JEDEN_KROK + "  c:\n    skill: planner\n  d:\n    skill: planner\n"


def _trzy_kroki_i_b(needs: list[str]) -> list[dict]:
    return [_k("a", skill="planner"), _k("c", skill="planner"), _k("d", skill="planner"),
            _k("b", skill="planner", needs=needs)]


async def _odrzucony_zapis(swiat, tresc, kroki, pozycje=None) -> str:
    klient, plik = await _swiat_z_plikiem(swiat, tresc)
    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, kroki, pozycje, wersja=_sha(tresc))
    assert odp.status_code == 422, (odp.text, plik.read_bytes())
    _nietkniety(swiat, plik, tresc)
    return odp.json()["detail"]


async def test_zmiana_ktora_zgubilaby_komentarz_przy_zaleznosci_jest_odrzucona(swiat):
    tresc = (
        WF_TRZY_KROKI + "  b:\n    skill: planner\n    needs: [\n"
        "      a,   # bo a\n      c    # bo c\n    ]\n")

    detail = await _odrzucony_zapis(swiat, tresc, _trzy_kroki_i_b(["c", "a"]))

    assert detail == "zapis zgubilby komentarz z pliku: wprowadz te zmiane recznie"


async def test_dodanie_zaleznosci_do_listy_w_jednej_linii_zostawia_jej_komentarz(swiat):
    tresc = WF_TRZY_KROKI + "  b:\n    skill: planner\n    needs: [a]   # bo a\n"

    tekst = await _zapisz_i_przeczytaj(swiat, tresc, _trzy_kroki_i_b(["a", "d"]))

    assert tekst == tresc.replace("[a]   # bo a", "[a, d] # bo a")


async def test_zmiana_zaleznosci_zostawia_komentarz_na_koncu_pliku(swiat):
    tresc = WF_TRZY_KROKI + "  b:\n    skill: planner\n    needs: [a]\n# koniec\n"

    tekst = await _zapisz_i_przeczytaj(swiat, tresc, _trzy_kroki_i_b(["d"]))

    assert tekst == tresc.replace("needs: [a]", "needs: [d]")


WF_MIESZANE_KONCE_LINII = WF_JEDEN_KROK.replace("name: x\n", "name: x\r\n")


async def test_zmiana_pliku_z_niejednolitymi_koncami_linii_jest_odrzucona(swiat):
    detail = await _odrzucony_zapis(
        swiat, WF_MIESZANE_KONCE_LINII, [_k("a", skill="planner", fanout=2)])

    assert detail == "konce linii w pliku sa niejednolite: popraw plik recznie"


async def test_zapis_bez_zmian_pliku_z_niejednolitymi_koncami_linii_przechodzi(swiat):
    klient, plik = await _swiat_z_plikiem(swiat, WF_MIESZANE_KONCE_LINII)

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, [_k("a", skill="planner")],
        wersja=_sha(WF_MIESZANE_KONCE_LINII))

    assert odp.status_code == 200, odp.text
    _nietkniety(swiat, plik, WF_MIESZANE_KONCE_LINII)


@pytest.mark.parametrize("uklad", ["positions: 5\n", "positions: [a]\n"], ids=["liczba", "lista"])
async def test_nowe_pozycje_nie_nadpisuja_ukladu_ktory_nie_jest_mapa(swiat, uklad):
    detail = await _odrzucony_zapis(
        swiat, WF_JEDEN_KROK + uklad, [_k("a", skill="planner")], {"a": {"x": 1, "y": 1}})

    assert detail == "sekcja positions w pliku nie jest mapa: popraw plik recznie"


async def test_zmiana_zaleznosci_powtorzonych_aliasem_w_ukladzie_niebedacym_mapa_jest_odrzucona(swiat):
    tresc = (
        WF_JEDEN_KROK + "    needs: &z [c]\n  c:\n    skill: planner\n  d:\n    skill: planner\n"
        "positions: *z\n")

    await _odrzucony_zapis(swiat, tresc, [
        _k("a", skill="planner", needs=["c", "d"]), _k("c", skill="planner"),
        _k("d", skill="planner")])


async def test_zmiana_kroku_nie_usuwa_z_pliku_pustego_ukladu(swiat):
    tresc = WF_JEDEN_KROK + "positions: {}\n"

    tekst = await _zapisz_i_przeczytaj(swiat, tresc, [_k("a", skill="planner", fanout=2)])

    assert tekst == tresc.replace("positions:", "    fanout: 2\npositions:")


# --- wartosci, ktorych rozwiniecie konczy sie awaria albo nie konczy sie wcale ------------------

async def test_krok_z_liczba_nie_do_odeslania_jest_niepoprawny_w_odczycie_a_zapis_bez_niego_go_zostawia(
    swiat,
):
    tresc = WF_JEDEN_KROK + "    fanout: 0x" + "f" * 5000 + "\n"
    klient, plik = await _swiat_z_plikiem(swiat, tresc)

    odp = await _czytaj(klient, "x", swiat.projekt_a)

    assert odp.status_code == 200, odp.text[:300]
    assert (odp.json()["kroki"], odp.json()["niepoprawne"]) == ([], ["a"])

    zapis = await _zapisz_strukture(klient, "x", swiat.projekt_a, [], wersja=_sha(tresc))

    assert zapis.status_code == 200, zapis.text[:300]
    _nietkniety(swiat, plik, tresc)


# 10 poziomow po 10 aliasow: rozwiniete to 10^10 napisow
WF_ZAGNIEZDZONE_ALIASY = (
    "l0: &l0 [" + ", ".join(["x"] * 10) + "]\n"
    + "".join(f"l{n}: &l{n} [" + ", ".join([f"*l{n - 1}"] * 10) + "]\n" for n in range(1, 10))
    + WF_JEDEN_KROK)
LIMIT_SCENARIUSZA_S = 30
LIMIT_PAMIECI_B = 4 * 1024 ** 3


# Nie `test_`: uruchamia go tylko test nizej, w osobnym procesie. Petla w kodzie synchronicznym
# (albo w watku) nie da sie przerwac z wnetrza testu, a proces da sie zabic.
@pytest.mark.parametrize("trasa", ["walidacja", "zapis"])
async def scenariusz_zagniezdzone_aliasy(swiat, trasa):
    kroki = [_k("a", skill="planner", fanout=2)]

    if trasa == "walidacja":
        klient, plik = await _swiat_z_plikiem(swiat, WF_ZAGNIEZDZONE_ALIASY)
        odp = await _waliduj_strukture(klient, "x", swiat.projekt_a, kroki)

        assert odp.status_code == 200, odp.text[:300]
        assert _problemy(odp) == []
        _nietkniety(swiat, plik, WF_ZAGNIEZDZONE_ALIASY)
    else:
        tekst = await _zapisz_i_przeczytaj(swiat, WF_ZAGNIEZDZONE_ALIASY, kroki)

        # Kotwica, do ktorej nic sie nie odwoluje (&l9), ginie przy zapisie.
        assert tekst == (WF_ZAGNIEZDZONE_ALIASY + "    fanout: 2\n").replace("&l9 ", "")


def _przejdz_w_osobnym_procesie(scenariusz: str) -> None:
    wynik = uruchom_i_zbierz(
        [sys.executable, "-m", "pytest", f"{__file__}::{scenariusz}",
         "-o", "python_functions=scenariusz_*", "-q", "-p", "no:cacheprovider"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
        timeout=LIMIT_SCENARIUSZA_S,
        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_AS, (LIMIT_PAMIECI_B,) * 2))

    assert wynik.returncode == 0 and "1 passed" in wynik.stdout, wynik.stdout[-3000:] + wynik.stderr


@pytest.mark.parametrize("trasa", ["walidacja", "zapis"])
def test_plik_z_zagniezdzonymi_aliasami_jest_obslugiwany_w_limicie_czasu_i_nie_rozwijany(trasa):
    _przejdz_w_osobnym_procesie(f"scenariusz_zagniezdzone_aliasy[{trasa}]")


async def scenariusz_nazwa_z_aliasow(swiat):
    tresc = WF_ZAGNIEZDZONE_ALIASY.replace("name: x\n", "name: *l9\n")
    klient, plik = await _swiat_z_plikiem(swiat, tresc)

    odp = await _czytaj(klient, "x", swiat.projekt_a)

    assert _problemy(odp) == []
    assert [k["id"] for k in odp.json()["kroki"]] == ["a"]
    _nietkniety(swiat, plik, tresc)


def test_nazwa_bedaca_lista_aliasow_nie_jest_rozwijana_i_workflow_czyta_sie_w_limicie_czasu():
    _przejdz_w_osobnym_procesie("scenariusz_nazwa_z_aliasow")


LICZBA_NIE_DO_ZAPISANIA = "0x" + "f" * 5000
PLIKI_Z_WARTOSCIA_NIE_DO_WCZYTANIA = {
    "lista_list_jako_klucz": (
        WF_JEDEN_KROK + "? [[x]]\n: 1\n", "niepoprawny YAML: nieprawidlowa wartosc"),
    "ogromna_liczba_jako_nazwa_kroku": (
        WF_JEDEN_KROK + f"  ? {LICZBA_NIE_DO_ZAPISANIA}\n  :\n    skill: planner\n",
        "niepoprawny YAML: liczba jest zbyt dluga"),
    "ogromna_liczba_jako_nazwa_workflow": (
        WF_JEDEN_KROK.replace("name: x", f"name: {LICZBA_NIE_DO_ZAPISANIA}"),
        "niepoprawny YAML: liczba jest zbyt dluga"),
}


@pytest.mark.parametrize(("tresc", "komunikat"), PLIKI_Z_WARTOSCIA_NIE_DO_WCZYTANIA.values(),
                         ids=PLIKI_Z_WARTOSCIA_NIE_DO_WCZYTANIA.keys())
async def test_plik_z_wartoscia_nie_do_wczytania_to_problem_w_odczycie_i_odmowa_zapisu(
    swiat, tresc, komunikat,
):
    klient, plik = await _swiat_z_plikiem(swiat, tresc)

    odczyt = await _czytaj(klient, "x", swiat.projekt_a)
    zapis = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, [_k("a", skill="planner", fanout=2)], wersja=_sha(tresc))

    assert _problemy(odczyt) == [(BLAD, None, komunikat)]
    assert odczyt.json()["kroki"] == []
    assert (zapis.status_code, zapis.json()) == (422, {"detail": komunikat})
    _nietkniety(swiat, plik, tresc)


# --- strażnik decyzji: dlugi klucz YAML (liczba nie do zamiany na napis) w roznych miejscach -------

DLUGI_KLUCZ = "0x" + "f" * 5000
UKLAD_Z_DLUGIM_KLUCZEM = (
    f"positions:\n  a: {{x: 1, y: 2}}\n  ? {DLUGI_KLUCZ}\n  : {{x: 3, y: 4}}\n")
PLIKI_Z_DLUGIM_KLUCZEM = {
    "najwyzszy_poziom": WF_JEDEN_KROK + f"? {DLUGI_KLUCZ}\n: 1\n",
    "pole_kroku": WF_JEDEN_KROK + f"    ? {DLUGI_KLUCZ}\n    : 1\n",
    "uklad": WF_JEDEN_KROK + UKLAD_Z_DLUGIM_KLUCZEM,
    "uklad_przy_niejednolitych_koncach_linii": WF_MIESZANE_KONCE_LINII + UKLAD_Z_DLUGIM_KLUCZEM,
}


@pytest.mark.parametrize("trasa", ["walidacja", "zapis"])
@pytest.mark.parametrize("tresc", PLIKI_Z_DLUGIM_KLUCZEM.values(), ids=PLIKI_Z_DLUGIM_KLUCZEM.keys())
async def test_zmiana_pliku_z_kluczem_nie_do_zapisania_jest_odrzucona_a_plik_zostaje(
    swiat, tresc, trasa,
):
    klient, plik = await _swiat_z_plikiem(swiat, tresc)
    kroki = [_k("a", skill="planner", fanout=2)]
    pozycje = {"a": {"x": 1, "y": 2}}

    if trasa == "walidacja":
        odp = await _waliduj_strukture(klient, "x", swiat.projekt_a, kroki, pozycje)
    else:
        odp = await _zapisz_strukture(
            klient, "x", swiat.projekt_a, kroki, pozycje, wersja=_sha(tresc))

    assert odp.status_code == 422, odp.text[:300]
    _nietkniety(swiat, plik, tresc)


@pytest.mark.parametrize("tresc", PLIKI_Z_DLUGIM_KLUCZEM.values(), ids=PLIKI_Z_DLUGIM_KLUCZEM.keys())
async def test_odczyt_pliku_z_kluczem_nie_do_zapisania_nie_konczy_sie_awaria(swiat, tresc):
    klient, plik = await _swiat_z_plikiem(swiat, tresc)

    odp = await _czytaj(klient, "x", swiat.projekt_a)

    assert odp.status_code in (200, 409), odp.text[:300]
    _nietkniety(swiat, plik, tresc)


async def test_odczyt_pliku_z_napisem_dluzszym_niz_512_kb_to_409_a_nie_awaria(swiat, monkeypatch):
    # runner z podniesionym limitem odczytu oddaje plik, ktorego odpowiedz HTTP nie pomiesci
    monkeypatch.setenv("COCKPIT_MAX_READ_KB", "2048")
    tresc = WF_JEDEN_KROK + "    foreach: " + "z" * (512 * 1024 + 1) + "\n"
    klient, plik = await _swiat_z_plikiem(swiat, tresc)
    # kontrola: runner czyta ten plik, wiec 409 ponizej nie pochodzi z jego limitu
    assert (await _waliduj(klient, "x", swiat.projekt_a)).status_code == 200

    odp = await _czytaj(klient, "x", swiat.projekt_a)

    assert odp.status_code == 409, odp.text[:300]
    _nietkniety(swiat, plik, tresc)


# --- strażnik decyzji: krok z bledem tylko dziedzinowym to nadal krok na kanwie --------------------

POZYCJE_DWOCH = {"plan": {"x": 1.0, "y": 2.0}, "zly": {"x": 3.0, "y": 4.0}}
UKLAD_DWOCH = "positions:\n  plan: {x: 1, y: 2}\n  zly: {x: 3, y: 4}\n"
WF_PLAN = "name: x\nsteps:\n  plan:\n    skill: planner\n"
# (pola kroku `zly` poza `needs`, fragment komunikatu jego bledu)
BLEDY_DZIEDZINOWE = {
    "bez_skilla": ({}, "krok nie ma pola skill ani system"),
    "zerowy_fanout": ({"skill": "planner", "fanout": 0}, "fanout"),
}


def _plik_z_krokiem_dziedzinowo_blednym(pola: dict) -> str:
    wiersze = "".join(f"    {pole}: {wartosc}\n" for pole, wartosc in pola.items())
    return WF_PLAN + "  zly:   # do poprawienia na kanwie\n    needs: [plan]\n" + wiersze + UKLAD_DWOCH


def _sprawdz_krok_dziedzinowo_bledny(odp, pola: dict, fragment: str) -> None:
    assert odp.status_code == 200, odp.text
    dane = odp.json()
    assert dane["niepoprawne"] == []
    assert [k["id"] for k in dane["kroki"]] == ["plan", "zly"]
    zly = dane["kroki"][1]
    oczekiwane = {"skill": None, "fanout": 1, "needs": ["plan"], **pola}
    assert {pole: zly[pole] for pole in oczekiwane} == oczekiwane
    assert dane["pozycje"] == POZYCJE_DWOCH
    assert any(
        (p["poziom"], p["krok"]) == (BLAD, "zly") and fragment in p["komunikat"]
        for p in dane["problemy"]), dane["problemy"]


@pytest.mark.parametrize(("pola", "fragment"), BLEDY_DZIEDZINOWE.values(), ids=BLEDY_DZIEDZINOWE.keys())
async def test_zapisany_krok_z_bledem_dziedzinowym_wraca_w_odczycie_jako_krok_z_tymi_samymi_polami(
    swiat, pola, fragment,
):
    _skille_testowe(swiat)
    klient = await _klient_z_katalogiem(swiat)
    kroki = [_k("plan", skill="planner"), _k("zly", needs=["plan"], **pola)]

    zapis = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, kroki, POZYCJE_DWOCH, wersja=None)
    odczyt = await _czytaj(klient, "x", swiat.projekt_a)

    assert zapis.status_code == 200, zapis.text
    _sprawdz_krok_dziedzinowo_bledny(odczyt, pola, fragment)
    assert _dane_pliku(_plik_wf(swiat, "x"))["steps"]["zly"] == {"needs": ["plan"], **pola}


@pytest.mark.parametrize(("pola", "fragment"), BLEDY_DZIEDZINOWE.values(), ids=BLEDY_DZIEDZINOWE.keys())
async def test_krok_z_bledem_dziedzinowym_odeslany_bez_zmian_nie_zmienia_ani_bajtu_pliku(
    swiat, pola, fragment,
):
    tresc = _plik_z_krokiem_dziedzinowo_blednym(pola)
    klient, plik = await _swiat_z_plikiem(swiat, tresc)
    odczyt = await _czytaj(klient, "x", swiat.projekt_a)
    _sprawdz_krok_dziedzinowo_bledny(odczyt, pola, fragment)
    dane = odczyt.json()

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, dane["kroki"], dane["pozycje"], wersja=dane["wersja"])

    assert odp.status_code == 200, odp.text
    assert plik.read_bytes() == tresc.encode()


@pytest.mark.parametrize(("pola", "_fragment"), BLEDY_DZIEDZINOWE.values(), ids=BLEDY_DZIEDZINOWE.keys())
async def test_usuniety_z_kanwy_krok_z_bledem_dziedzinowym_znika_z_pliku_razem_z_pozycja(
    swiat, pola, _fragment,
):
    tresc = _plik_z_krokiem_dziedzinowo_blednym(pola)
    klient, plik = await _swiat_z_plikiem(swiat, tresc)

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, [_k("plan", skill="planner")],
        {"plan": POZYCJE_DWOCH["plan"]}, wersja=_sha(tresc))

    assert odp.status_code == 200, odp.text
    dane = _dane_pliku(plik)
    assert list(dane["steps"]) == ["plan"]
    assert dane["positions"] == {"plan": POZYCJE_DWOCH["plan"]}


# `zly` z liczba na 5000 cyfr ma osobny test wyzej
KROKI_NIEPRZEDSTAWIALNE = {
    "nie_mapa": "  zly: tylko napis\n",
    "zly_typ_pola": "  zly:\n    skill: planner\n    fanout: trzy\n",
    "nieskonczony_budzet": "  zly:\n    skill: planner\n    budget_usd: .inf\n",
    "liczba_spoza_64_bitow": "  zly:\n    skill: planner\n    fanout: 18446744073709551616\n",
}


@pytest.mark.parametrize("krok", KROKI_NIEPRZEDSTAWIALNE.values(), ids=KROKI_NIEPRZEDSTAWIALNE.keys())
async def test_krok_nie_do_przedstawienia_na_kanwie_jest_niepoprawny_a_zapis_innego_go_zostawia(
    swiat, krok,
):
    tresc = WF_PLAN + krok + UKLAD_DWOCH
    klient, plik = await _swiat_z_plikiem(swiat, tresc)
    odczyt = await _czytaj(klient, "x", swiat.projekt_a)
    assert odczyt.status_code == 200, odczyt.text
    dane = odczyt.json()
    assert dane["niepoprawne"] == ["zly"]
    assert [k["id"] for k in dane["kroki"]] == ["plan"]
    dane["kroki"][0]["skill"] = "ghost"

    odp = await _zapisz_strukture(
        klient, "x", swiat.projekt_a, dane["kroki"], dane["pozycje"], wersja=dane["wersja"])

    assert odp.status_code == 200, odp.text
    assert plik.read_text("utf-8") == tresc.replace("skill: planner", "skill: ghost", 1)


# --- strażnik decyzji: nieskonczony budzet w surowym ciele zadania ---------------------------------

@pytest.mark.parametrize(("budzet", "status"), [("Infinity", 422), ("5", 200)],
                         ids=["nieskonczony", "kontrolny_skonczony"])
@pytest.mark.parametrize("trasa", ["walidacja", "zapis"])
async def test_nieskonczony_budzet_kroku_jest_odrzucony_a_plik_zostaje(swiat, trasa, budzet, status):
    klient, plik = await _swiat_z_plikiem(swiat, WF_POPRAWNY)
    kroki = f'"kroki": [{{"id": "plan", "skill": "planner", "budget_usd": {budzet}}}]'
    params = {"project": swiat.projekt_a}
    naglowki = {"Content-Type": "application/json"}

    if trasa == "walidacja":
        odp = await klient.post(
            "/api/workflows/x/validate", params=params, content=f"{{{kroki}}}", headers=naglowki)
    else:
        odp = await klient.put(
            "/api/workflows/x/structure", params=params,
            content=f'{{{kroki}, "wersja": "{_sha(WF_POPRAWNY)}"}}', headers=naglowki)

    assert odp.status_code == status, odp.text[:300]
    if status == 422:
        _nietkniety(swiat, plik, WF_POPRAWNY)


# --- strażnik decyzji: alias wskazujacy na samego siebie -------------------------------------------
# ruamel wczytuje go jako null, wiec zapis po cichu zamienilby `*l` na `null`

ALIASY_NA_SIEBIE = {"lista": "l: &l [*l]\n", "mapa": "m: &m {a: *m}\n"}


@pytest.mark.parametrize("alias", ALIASY_NA_SIEBIE.values(), ids=ALIASY_NA_SIEBIE.keys())
async def test_zmiana_pliku_z_aliasem_na_samego_siebie_jest_odrzucona_a_plik_zostaje(swiat, alias):
    await _odrzucony_zapis(swiat, alias + WF_JEDEN_KROK, [_k("a", skill="planner", fanout=2)])


@pytest.mark.parametrize("alias", ALIASY_NA_SIEBIE.values(), ids=ALIASY_NA_SIEBIE.keys())
async def test_zapis_bez_zmian_pliku_z_aliasem_na_samego_siebie_przechodzi(swiat, alias):
    tresc = alias + WF_JEDEN_KROK

    assert await _zapisz_i_przeczytaj(swiat, tresc, [_k("a", skill="planner")]) == tresc


async def test_zmiana_pliku_ze_zwyklym_aliasem_w_nieznanym_kluczu_jest_zapisywana(swiat):
    tresc = "w: &w [x]\nkopia: *w\n" + WF_JEDEN_KROK

    tekst = await _zapisz_i_przeczytaj(swiat, tresc, [_k("a", skill="planner", fanout=2)])

    assert tekst == tresc + "    fanout: 2\n"


# --- rownolegle zapisy tego samego pliku (PostgreSQL) ---------------------------------------

FIXTURY_Z_TEST_DOSTEP = (maker_pg,)


class RunnerWstrzymujacyZapis:
    """Plik w pamieci. Pierwszy zapis stoi przed wykonaniem, az test go zwolni."""

    def __init__(self, tresc: str) -> None:
        self.tresc = tresc
        self.zapisy = 0
        self.pierwszy_zapis = asyncio.Event()
        self.zwolnij = asyncio.Event()

    async def __call__(self, runner_id, typ, dane, timeout_s):
        if typ == "katalog_definicji":
            return {"ok": True, "wynik": {"dom": "/d", "projekty": []}}
        if typ == "read_file":
            return {"ok": True, "wynik": {"sciezka": dane["sciezka"], "tresc": self.tresc}}
        self.zapisy += 1
        if self.zapisy == 1:
            self.pierwszy_zapis.set()
            await asyncio.wait_for(self.zwolnij.wait(), LIMIT_S)
        self.tresc = dane["tresc"]
        return {"ok": True, "wynik": {"sciezka": dane["sciezka"]}}


WF_SUROWY = "name: x\nsteps:\n  surowy:\n    skill: planner\n"


def _zadanie_zapisu(klient, rodzaj, projekt, skill):
    if rodzaj == "surowy":
        return klient.put("/api/workflows/x", params={"project": projekt}, json={"tresc": WF_SUROWY})
    return _zapisz_strukture(klient, "x", projekt, [_k("plan", skill=skill)], wersja=_sha(WF_POPRAWNY))


@pytest.mark.baza
@tylko_postgres
@pytest.mark.parametrize(("pierwszy", "drugi", "kody"), [
    ("struktura", "struktura", (200, 409)),
    ("struktura", "surowy", (200, 200)),
    ("surowy", "struktura", (200, 409)),
])
async def test_dwa_rownolegle_zapisy_tego_samego_workflow_nie_gubia_sie_nawzajem(
    maker_pg, monkeypatch, pierwszy, drugi, kody,
):
    # Pierwszy zapis sprawdzil wersje i stoi przed zapisem pliku. Bez blokady drugi przechodzi
    # to samo sprawdzenie i jeden z zapisow ginie.
    monkeypatch.setattr(db_session, "SessionLocal", maker_pg)
    runner_atrapa = RunnerWstrzymujacyZapis(WF_POPRAWNY)
    monkeypatch.setattr(bus, "zapytaj", runner_atrapa)
    wlasciciel, tenant = await zaloz_wlasciciela(maker_pg, "pg-struktura@example.com")
    runner = await zaloz_runnera(maker_pg, tenant, "laptop-pg", "token-pg")
    async with maker_pg() as s:
        projekt = Project(tenant_id=tenant, runner_id=runner, path="/pg/projekt", name="app")
        s.add(projekt)
        await s.commit()
    bus.mark_runner_connected(runner)
    klienci = [AsyncClient(transport=TransportASGIStrumieniujacy(app), base_url="http://127.0.0.1")
               for _ in range(2)]
    zadania = []
    try:
        for klient in klienci:
            await zaloguj_klienta(klient, maker_pg, wlasciciel)
        zadania.append(asyncio.create_task(
            _zadanie_zapisu(klienci[0], pierwszy, projekt.id, "pierwszy")))
        await asyncio.wait_for(runner_atrapa.pierwszy_zapis.wait(), LIMIT_S)
        zadania.append(asyncio.create_task(
            _zadanie_zapisu(klienci[1], drugi, projekt.id, "drugi")))
        # drugi zapis albo konczy sie (brak blokady), albo staje na blokadzie wiersza projektu
        koniec = asyncio.get_running_loop().time() + LIMIT_S
        while not zadania[1].done() and not await _czeka_na_blokade_wiersza(maker_pg):
            assert asyncio.get_running_loop().time() < koniec, "drugi zapis ani nie konczy, ani nie czeka"
            await asyncio.sleep(0.05)
        runner_atrapa.zwolnij.set()
        odp_a, odp_b = await asyncio.wait_for(asyncio.gather(*zadania), LIMIT_S)
    finally:
        runner_atrapa.zwolnij.set()
        for zadanie in zadania:
            zadanie.cancel()
        await asyncio.wait_for(asyncio.gather(*zadania, return_exceptions=True), LIMIT_S)
        for klient in klienci:
            await klient.aclose()
        while runner in bus.connected_runner_ids():
            bus.mark_runner_disconnected(runner)
        getattr(bus, "_rozlaczone", {}).pop(runner, None)

    assert (odp_a.status_code, odp_b.status_code) == kody, (odp_a.text, odp_b.text)
    if "surowy" in (pierwszy, drugi):
        assert runner_atrapa.tresc == WF_SUROWY   # surowy zapis nie moze zginac pod struktura
    else:
        assert "skill: pierwszy" in runner_atrapa.tresc


class RunnerZKatalogiemWPamieci(RunnerWstrzymujacyZapis):
    """Pliki po sciezkach: `create_file` odmawia zajetej nazwy. Pierwszy `write_file` stoi."""

    def __init__(self, pliki: dict[str, str]) -> None:
        super().__init__("")
        self.pliki = pliki

    async def __call__(self, runner_id, typ, dane, timeout_s):
        if typ == "katalog_definicji":
            return await super().__call__(runner_id, typ, dane, timeout_s)
        sciezka = dane["sciezka"]
        if typ == "read_file":
            if sciezka not in self.pliki:
                return {"ok": False, "blad": "sciezka nie istnieje", "kod": "nie_istnieje"}
            return {"ok": True, "wynik": {"sciezka": sciezka, "tresc": self.pliki[sciezka]}}
        if typ == "create_file" and sciezka in self.pliki:
            return {"ok": False, "blad": "plik o tej nazwie juz istnieje", "kod": "istnieje"}
        if typ == "write_file":
            await super().__call__(runner_id, typ, dane, timeout_s)
        self.pliki[sciezka] = dane["tresc"]
        return {"ok": True, "wynik": {"sciezka": sciezka}}


@pytest.mark.baza
@tylko_postgres
@pytest.mark.parametrize("drugi", ["import", "duplikat"])
async def test_import_i_duplikat_w_trakcie_zapisu_nowego_workflow_o_tej_nazwie_sa_odmawiane(
    maker_pg, monkeypatch, drugi,
):
    # Zapis struktury sprawdzil, ze pliku nie ma, i stoi przed jego zapisem. Bez blokady import
    # albo duplikat tworzy plik (201), a zapis struktury po cichu go nadpisuje.
    monkeypatch.setattr(db_session, "SessionLocal", maker_pg)
    katalog_wf = "/pg/projekt/.cockpit/workflows"
    runner_atrapa = RunnerZKatalogiemWPamieci({f"{katalog_wf}/x.yaml": WF_POPRAWNY})
    monkeypatch.setattr(bus, "zapytaj", runner_atrapa)
    wlasciciel, tenant = await zaloz_wlasciciela(maker_pg, "pg-tworzenie@example.com")
    runner = await zaloz_runnera(maker_pg, tenant, "laptop-pg", "token-pg")
    async with maker_pg() as s:
        projekt = Project(tenant_id=tenant, runner_id=runner, path="/pg/projekt", name="app")
        s.add(projekt)
        await s.commit()
    bus.mark_runner_connected(runner)
    klienci = [AsyncClient(transport=TransportASGIStrumieniujacy(app), base_url="http://127.0.0.1")
               for _ in range(2)]
    zadania = []
    try:
        for klient in klienci:
            await zaloguj_klienta(klient, maker_pg, wlasciciel)
        zadania.append(asyncio.create_task(_zapisz_strukture(
            klienci[0], "kopia", projekt.id, [_k("plan", skill="pierwszy")], wersja=None)))
        await asyncio.wait_for(runner_atrapa.pierwszy_zapis.wait(), LIMIT_S)
        zadania.append(asyncio.create_task(
            _importuj(klienci[1], projekt.id, "kopia", WF_POPRAWNY) if drugi == "import"
            else _duplikuj(klienci[1], "x", projekt.id, "kopia")))
        koniec = asyncio.get_running_loop().time() + LIMIT_S
        while not zadania[1].done() and not await _czeka_na_blokade_wiersza(maker_pg):
            assert asyncio.get_running_loop().time() < koniec, "drugie ani nie konczy, ani nie czeka"
            await asyncio.sleep(0.05)
        runner_atrapa.zwolnij.set()
        odp_a, odp_b = await asyncio.wait_for(asyncio.gather(*zadania), LIMIT_S)
    finally:
        runner_atrapa.zwolnij.set()
        for zadanie in zadania:
            zadanie.cancel()
        await asyncio.wait_for(asyncio.gather(*zadania, return_exceptions=True), LIMIT_S)
        for klient in klienci:
            await klient.aclose()
        while runner in bus.connected_runner_ids():
            bus.mark_runner_disconnected(runner)
        getattr(bus, "_rozlaczone", {}).pop(runner, None)

    assert (odp_a.status_code, odp_b.status_code) == (200, 409), (odp_a.text, odp_b.text)
    assert "skill: pierwszy" in runner_atrapa.pliki[f"{katalog_wf}/kopia.yaml"]


# =================================================================================
# HAR-282: usuniecie, duplikat, eksport i import workflow
# Uprawnienia, obcy zespol i CSRF tych tras: test_dostep_http.py
# =================================================================================

KOMUNIKAT_ZAJETA_NAZWA = "plik o tej nazwie juz istnieje"
ZAPISY_U_RUNNERA = {"write_file", "create_file", "delete_file"}


async def _usun(klient, nazwa, projekt):
    return await klient.delete(f"/api/workflows/{nazwa}", params={"project": projekt})


async def _duplikuj(klient, nazwa, projekt, nowa):
    return await klient.post(
        f"/api/workflows/{nazwa}/duplicate", params={"project": projekt}, json={"new_name": nowa})


async def _eksportuj(klient, nazwa, projekt):
    return await klient.get(f"/api/workflows/{nazwa}/export", params={"project": projekt})


def _cialo_importu(nazwa, tresc, skille=()):
    return {"name": nazwa, "tresc": tresc, "skille": list(skille)}


async def _sprawdz_import(klient, projekt, nazwa, tresc, skille=()):
    return await klient.post(
        "/api/workflow-import/check", params={"project": projekt},
        json=_cialo_importu(nazwa, tresc, skille))


async def _importuj(klient, projekt, nazwa, tresc, skille=()):
    return await klient.post(
        "/api/workflow-import", params={"project": projekt},
        json=_cialo_importu(nazwa, tresc, skille))


async def _wywolaj_akcje(klient, rodzaj, projekt, nazwa="x", nowa="kopia"):
    if rodzaj == "usuniecie":
        return await _usun(klient, nazwa, projekt)
    if rodzaj == "duplikat":
        return await _duplikuj(klient, nazwa, projekt, nowa)
    if rodzaj == "eksport":
        return await _eksportuj(klient, nazwa, projekt)
    if rodzaj == "sprawdzenie_importu":
        return await _sprawdz_import(klient, projekt, nowa, WF_POPRAWNY)
    return await _importuj(klient, projekt, nowa, WF_POPRAWNY)


AKCJE = ["usuniecie", "duplikat", "eksport", "sprawdzenie_importu", "import"]


async def _drugi_projekt(swiat) -> str:
    """Drugi projekt zespolu A na tym samym runnerze (`korzen_b` jest juz w jego zakresie)."""
    async with swiat.maker() as s:
        projekt = Project(tenant_id=swiat.tenant_a, runner_id=swiat.runner_a,
                          path=str(swiat.korzen_b), name="drugi")
        s.add(projekt)
        await s.commit()
        return projekt.id


# --- usuniecie ------------------------------------------------------------------------------

async def test_usuniecie_workflow_kasuje_tylko_jego_plik_i_znika_z_listy(swiat):
    klient, plik = await _swiat_z_plikiem(swiat, WF_POPRAWNY)
    sasiad = _zapisz_wf_na_dysku(swiat, "y", WF_POPRAWNY)

    odp = await _usun(klient, "x", swiat.projekt_a)

    assert (odp.status_code, odp.content) == (204, b""), odp.text
    assert not plik.exists()
    assert sasiad.read_bytes() == WF_POPRAWNY.encode()
    assert [w["name"] for w in (await _lista(klient, swiat.projekt_a)).json()] == ["y"]


async def test_usuniecie_workflow_w_trakcie_runu_jest_dozwolone_i_nie_zmienia_runu(swiat):
    klient, plik = await _swiat_z_plikiem(swiat, WF_POPRAWNY)
    async with swiat.maker() as s:
        run = Run(tenant_id=swiat.tenant_a, runner_id=swiat.runner_a, project_id=swiat.projekt_a,
                  workflow="x", status=RunStatus.running)
        s.add(run)
        await s.commit()
        run_id = run.id

    odp = await _usun(klient, "x", swiat.projekt_a)

    assert odp.status_code == 204, odp.text
    assert not plik.exists()
    async with swiat.maker() as s:
        assert (await s.get(Run, run_id)).status == RunStatus.running


async def test_usuniecie_workflow_ktorego_nie_ma_to_409_z_komunikatem_runnera(swiat):
    klient = await _klient_z_katalogiem(swiat)

    odp = await _usun(klient, "nie-ma", swiat.projekt_a)

    assert (odp.status_code, odp.json()) == (409, {"detail": "sciezka nie istnieje"})


@pytest.mark.parametrize(("kod", "status"), [("poza_zakresem", 403), ("blad_dysku", 409)])
async def test_odmowa_runnera_przy_usuwaniu_wraca_jako_blad_a_plik_zostaje(swiat, kod, status):
    klient, plik = await _swiat_z_plikiem(swiat, WF_POPRAWNY)
    swiat.runner.wymuszone["delete_file"] = {"ok": False, "blad": "odmowa runnera", "kod": kod}

    odp = await _usun(klient, "x", swiat.projekt_a)

    assert (odp.status_code, odp.json()) == (status, {"detail": "odmowa runnera"})
    assert plik.read_bytes() == WF_POPRAWNY.encode()


# --- duplikat: w tresci zmienia sie tylko nazwa ---------------------------------------------

_KROKI_X = "steps:\n  a:\n    skill: planner\n"
ZMIANY_NAZWY = {
    "komentarz_w_linii": (
        "# naglowek\nname: x   # nazwa\n" + _KROKI_X,
        '# naglowek\nname: "kopia"   # nazwa\n' + _KROKI_X),
    "konce_linii_windows": (
        ("name: x\n" + _KROKI_X).replace("\n", "\r\n"),
        ('name: "kopia"\n' + _KROKI_X).replace("\n", "\r\n")),
    "znacznik_bom": ("\ufeffname: x\n" + _KROKI_X, '\ufeffname: "kopia"\n' + _KROKI_X),
    "nazwa_za_krokami": (_KROKI_X + "name: x\n", _KROKI_X + 'name: "kopia"\n'),
    "nazwa_w_apostrofach": ("name: 'x'\n" + _KROKI_X, 'name: "kopia"\n' + _KROKI_X),
    "zagniezdzone_name_zostaje": (
        "meta:\n  name: x\nname: x\n" + _KROKI_X, 'meta:\n  name: x\nname: "kopia"\n' + _KROKI_X),
    "name_w_tekscie_wielolinijkowym_zostaje": (
        "opis: |\n  name: x\nname: x\n" + _KROKI_X,
        'opis: |\n  name: x\nname: "kopia"\n' + _KROKI_X),
    "pusta_nazwa": ("name:\n" + _KROKI_X, 'name: "kopia"\n' + _KROKI_X),
    "pusta_nazwa_z_komentarzem_w_linii": (
        "name:   # nazwa\n" + _KROKI_X, 'name: "kopia"   # nazwa\n' + _KROKI_X),
    "pusta_nazwa_z_komentarzem_w_nastepnej_linii": (
        "name:\n# kroki\n" + _KROKI_X, 'name: "kopia"\n# kroki\n' + _KROKI_X),
    "bez_nazwy_bajt_w_bajt":("# bez nazwy\n" + _KROKI_X, "# bez nazwy\n" + _KROKI_X),
}


@pytest.mark.parametrize(("tresc", "oczekiwana"), ZMIANY_NAZWY.values(), ids=ZMIANY_NAZWY.keys())
async def test_duplikat_rozni_sie_od_oryginalu_tylko_nazwa_workflow(swiat, tresc, oczekiwana):
    klient, plik = await _swiat_z_plikiem(swiat, tresc)

    odp = await _duplikuj(klient, "x", swiat.projekt_a, "kopia")

    assert (odp.status_code, odp.json()) == (201, {"name": "kopia"}), odp.text
    assert _plik_wf(swiat, "kopia").read_bytes() == oczekiwana.encode("utf-8")
    assert plik.read_bytes() == tresc.encode("utf-8")


@pytest.mark.parametrize("nazwa", ["123", "null", "true"])
async def test_nazwa_kopii_wygladajaca_na_liczbe_albo_brak_zostaje_napisem(swiat, nazwa):
    klient, _ = await _swiat_z_plikiem(swiat, WF_POPRAWNY)

    odp = await _duplikuj(klient, "x", swiat.projekt_a, nazwa)

    assert odp.status_code == 201, odp.text
    assert _dane_pliku(_plik_wf(swiat, nazwa))["name"] == nazwa


@pytest.mark.parametrize("zajeta", ["y", "x"], ids=["inny_workflow", "wlasna_nazwa"])
async def test_duplikat_pod_zajeta_nazwa_jest_odmowiony_a_pliki_zostaja_bajt_w_bajt(swiat, zajeta):
    klient, plik = await _swiat_z_plikiem(swiat, WF_POPRAWNY)
    _zapisz_wf_na_dysku(swiat, "y", WF_DWA_BLEDY)

    odp = await _duplikuj(klient, "x", swiat.projekt_a, zajeta)

    assert (odp.status_code, odp.json()) == (409, {"detail": KOMUNIKAT_ZAJETA_NAZWA})
    assert plik.read_bytes() == WF_POPRAWNY.encode()
    assert _plik_wf(swiat, "y").read_bytes() == WF_DWA_BLEDY.encode()


async def test_duplikat_pliku_nie_do_wczytania_to_422_i_nie_powstaje_kopia(swiat):
    klient, _ = await _swiat_z_plikiem(swiat, WF_NIEPOPRAWNY_YAML)

    odp = await _duplikuj(klient, "x", swiat.projekt_a, "kopia")

    assert odp.status_code == 422, odp.text
    assert odp.json()["detail"] not in ("", "None")
    assert not _plik_wf(swiat, "kopia").exists()


@pytest.mark.parametrize("cialo", [
    {}, {"new_name": 5},{"new_name": None}, {"new_name": "kopia", "tresc": "x"},
], ids=["brak_nazwy", "liczba", "null", "obce_pole"])
async def test_zle_cialo_duplikatu_to_422_bez_pytania_runnera(swiat, cialo):
    klient, _ = await _swiat_z_plikiem(swiat, WF_POPRAWNY)

    odp = await klient.post(
        "/api/workflows/x/duplicate", params={"project": swiat.projekt_a}, json=cialo)

    assert odp.status_code == 422, odp.text
    assert swiat.runner.wywolania == []


# --- wspolne: nazwy, offline, stary runner --------------------------------------------------

@pytest.mark.parametrize(("rodzaj", "pola"), [
    ("usuniecie", {"nazwa": ".ukryta"}), ("eksport", {"nazwa": ".ukryta"}),
    ("duplikat", {"nazwa": ".ukryta"}), ("duplikat", {"nowa": "../x"}),
    ("duplikat", {"nowa": "a b"}), ("sprawdzenie_importu", {"nowa": "../x"}),
    ("import", {"nowa": "../x"}), ("import", {"nowa": "x" * 65}), ("import", {"nowa": ""}),
], ids=["usuniecie", "eksport", "duplikat_zrodlo", "duplikat_wyjscie_z_katalogu",
        "duplikat_spacja", "sprawdzenie", "import", "import_za_dluga", "import_pusta"])
async def test_zla_nazwa_pliku_przy_akcjach_na_workflow_to_422_bez_pytania_runnera(
    swiat, rodzaj, pola,
):
    klient, plik = await _swiat_z_plikiem(swiat, WF_POPRAWNY)
    przed = _drzewo(swiat)

    odp = await _wywolaj_akcje(klient, rodzaj, swiat.projekt_a, **pola)

    assert odp.status_code == 422, odp.text
    assert swiat.runner.wywolania == []
    assert _drzewo(swiat) == przed


@pytest.mark.parametrize("rodzaj", AKCJE)
async def test_runner_offline_daje_409_przy_akcjach_na_workflow_i_nic_nie_zmienia(swiat, rodzaj):
    klient, _ = await _swiat_z_plikiem(swiat, WF_POPRAWNY)
    for rid in (swiat.runner_a, swiat.runner_a2):
        bus.mark_runner_disconnected(rid)
    przed = _drzewo(swiat)

    odp = await _wywolaj_akcje(klient, rodzaj, swiat.projekt_a)

    assert (odp.status_code, odp.json()) == (409, {"detail": KOMUNIKAT_OFFLINE})
    assert swiat.runner.wywolania == []
    assert _drzewo(swiat) == przed


@pytest.mark.parametrize("rodzaj", ["duplikat", "import"])
async def test_stary_runner_bez_tworzenia_plikow_odmawia_i_nie_ma_zapisu_nadpisujacego(
    swiat, rodzaj,
):
    klient, _ = await _swiat_z_plikiem(swiat, WF_POPRAWNY)
    swiat.runner.wymuszone["create_file"] = {
        "ok": False, "blad": "nieznana operacja: create_file", "kod": "nieznana_operacja"}

    odp = await _wywolaj_akcje(klient, rodzaj, swiat.projekt_a)

    assert odp.status_code == 409, odp.text
    assert "write_file" not in _typy_wywolan(swiat)
    assert not _plik_wf(swiat, "kopia").exists()


# --- eksport --------------------------------------------------------------------------------

SEKRET_BRIEFU = "TAJNY-BRIEF-SKILLA"
WF_DO_EKSPORTU = (
    "# komentarz\nname: x\nsteps:\n  a:\n    skill: planner\n  zly:\n    skill: recenzent\n"
    "    fanout: trzy\n  b:\n    skill: ghost\n  c:\n    system: check\n    capability: smoke\n")


async def test_eksport_oddaje_tresc_pliku_i_nazwy_skilli_takze_z_krokow_niepoprawnych(swiat):
    klient, plik = await _swiat_z_plikiem(swiat, WF_DO_EKSPORTU)

    odp = await _eksportuj(klient, "x", swiat.projekt_a)

    assert odp.status_code == 200, odp.text
    dane = odp.json()
    assert set(dane) == {"name", "tresc", "skille"}
    assert (dane["name"], dane["tresc"]) == ("x", WF_DO_EKSPORTU)
    assert sorted(dane["skille"], key=lambda s: s["id"]) == [
        {"id": "ghost", "nazwa": "ghost"},
        {"id": "planner", "nazwa": "Skill planner"},
        {"id": "recenzent", "nazwa": "Skill recenzent"}]
    assert not ZAPISY_U_RUNNERA & set(_typy_wywolan(swiat))
    assert plik.read_bytes() == WF_DO_EKSPORTU.encode()


async def test_eksport_nie_zawiera_tresci_skilli_sciezek_ani_ich_problemow(swiat):
    _skill(swiat.korzen, PODKATALOG, "planner", brief=SEKRET_BRIEFU + "\n")
    _skill(swiat.dom, PODKATALOG, "zepsuty", role="czarodziej", brief=SEKRET_BRIEFU + "\n")
    _zapisz_wf_na_dysku(
        swiat, "x", "name: x\nsteps:\n  a:\n    skill: planner\n  b:\n    skill: zepsuty\n")
    klient = await _klient_z_katalogiem(swiat)

    odp = await _eksportuj(klient, "x", swiat.projekt_a)

    assert odp.status_code == 200, odp.text
    assert all(set(s) == {"id", "nazwa"} for s in odp.json()["skille"])
    for zakazane in (SEKRET_BRIEFU, "SKILL.md", ".cockpit/skills", str(swiat.korzen),
                     str(swiat.dom), "czarodziej", "problem"):
        assert zakazane not in odp.text, zakazane


async def test_eksport_skilla_dodanego_po_odswiezeniu_katalogu_oddaje_jego_nazwe(swiat):
    _zapisz_wf_na_dysku(swiat, "x", _wf_ze_skillami("ocen-plan"))
    klient = await _klient_z_katalogiem(swiat)
    _skill(swiat.korzen, PODKATALOG, "ocen-plan", name="Oceń plan")

    odp = await _eksportuj(klient, "x", swiat.projekt_a)

    assert odp.status_code == 200, odp.text
    assert odp.json()["skille"] == [{"id": "ocen-plan", "nazwa": "Oceń plan"}]


@pytest.mark.parametrize("skill", ["123", "false", "2024-01-01", "[a]", "{a: b}"],
                         ids=["liczba", "falsz", "data", "lista", "mapa"])
@pytest.mark.parametrize("rodzaj", ["eksport", "sprawdzenie_importu"])
async def test_skill_kroku_ktory_nie_jest_napisem_to_422_z_nazwa_kroku_a_nie_cichy_brak(
    swiat, rodzaj, skill,
):
    tresc = _wf_ze_skillami("planner", skill)
    _zapisz_wf_na_dysku(swiat, "x", tresc)
    klient = await _klient_z_katalogiem(swiat)

    odp = await (_eksportuj(klient, "x", swiat.projekt_a) if rodzaj == "eksport"
                 else _sprawdz_import(klient, swiat.projekt_a, "w", tresc))

    assert (odp.status_code, odp.json()) == (
        422, {"detail": "krok 'k1': pole skill musi byc napisem"})


async def test_krok_z_pustym_polem_skill_nie_jest_odwolaniem_do_skilla(swiat):
    klient, _ = await _swiat_z_plikiem(
        swiat, "name: x\nsteps:\n  a:\n    skill:\n    system: check\n    capability: smoke\n")

    odp = await _eksportuj(klient, "x", swiat.projekt_a)

    assert odp.status_code == 200, odp.text
    assert odp.json()["skille"] == []


async def test_eksport_workflow_ktorego_nie_ma_to_409(swiat):
    klient = await _klient_z_katalogiem(swiat)

    odp = await _eksportuj(klient, "nie-ma", swiat.projekt_a)

    assert (odp.status_code, odp.json()) == (409, {"detail": "sciezka nie istnieje"})


async def test_obserwator_eksportuje_workflow(swiat):
    klient, _ = await _swiat_z_plikiem(swiat, WF_POPRAWNY, user=swiat.obserwator_a)

    odp = await _eksportuj(klient, "x", swiat.projekt_a)

    assert odp.status_code == 200, odp.text


# --- import: lista brakow -------------------------------------------------------------------

def _wf_ze_skillami(*skille: str) -> str:
    return "name: w\nsteps:\n" + "".join(
        f"  k{i}:\n    skill: {s}\n" for i, s in enumerate(skille))


async def test_braki_odrozniaja_skill_z_rejestru_globalnego_od_tego_ktorego_nie_ma_nigdzie(swiat):
    _skill(swiat.korzen, PODKATALOG, "znika")
    klient = await _klient_z_katalogiem(swiat)
    # zmiany PO odswiezeniu katalogu: braki licza sie z zywej odpowiedzi runnera, nie z cache
    (swiat.korzen / PODKATALOG / "znika" / "SKILL.md").unlink()
    _skill(swiat.korzen, PODKATALOG, "w-repo")
    _skill(swiat.korzen, PODKATALOG, "nadpisany")
    _skill(swiat.dom, PODKATALOG, "nadpisany")
    _skill(swiat.dom, PODKATALOG, "globalny")
    _skill(swiat.dom, PODKATALOG, "zepsuty", role="czarodziej")
    przed = _drzewo(swiat)

    odp = await _sprawdz_import(
        klient, swiat.projekt_a, "w",
        _wf_ze_skillami("w-repo", "nadpisany", "globalny", "zepsuty", "nigdzie", "znika"),
        [{"id": "globalny", "nazwa": "Globalny z eksportu"},
         {"id": "nigdzie", "nazwa": "Nigdzie z eksportu"},
         {"id": "zepsuty", "nazwa": "Zepsuty z eksportu"},
         {"id": "spoza-tresci", "nazwa": "Nieuzywany"}])

    assert odp.status_code == 200, odp.text
    assert set(odp.json()) == {"braki"}
    # nazwa z zywego katalogu, gdy skill jest tam bez problemu; potem z eksportu, na koncu id
    assert sorted(odp.json()["braki"], key=lambda b: b["id"]) == [
        {"id": "globalny", "nazwa": "Skill globalny", "globalny": True},
        {"id": "nigdzie", "nazwa": "Nigdzie z eksportu", "globalny": False},
        {"id": "zepsuty", "nazwa": "Zepsuty z eksportu", "globalny": False},
        {"id": "znika", "nazwa": "znika", "globalny": False}]
    assert _drzewo(swiat) == przed
    assert not ZAPISY_U_RUNNERA & set(_typy_wywolan(swiat))


async def test_braki_liczone_sa_wzgledem_projektu_docelowego(swiat):
    _skille_testowe(swiat)
    klient = await _klient_z_katalogiem(swiat)
    drugi = await _drugi_projekt(swiat)

    w_zrodle = await _sprawdz_import(klient, swiat.projekt_a, "w", WF_POPRAWNY)
    w_drugim = await _sprawdz_import(klient, drugi, "w", WF_POPRAWNY)

    assert (w_zrodle.status_code, w_drugim.status_code) == (200, 200), w_drugim.text
    assert w_zrodle.json() == {"braki": []}
    assert sorted(b["id"] for b in w_drugim.json()["braki"]) == ["planner", "recenzent"]


async def test_braki_dla_projektu_poza_zakresem_runnera_to_403_a_nie_brak_wszystkiego(swiat):
    obcy = swiat.korzen.parent / "obcy"
    obcy.mkdir()
    async with swiat.maker() as s:
        projekt = Project(tenant_id=swiat.tenant_a, runner_id=swiat.runner_a, path=str(obcy),
                          name="obcy")
        s.add(projekt)
        await s.commit()
    klient = await _klient_z_katalogiem(swiat)

    odp = await _sprawdz_import(klient, projekt.id, "w", WF_POPRAWNY)

    assert (odp.status_code, odp.json()) == (403, {"detail": KOMUNIKAT_POZA_ZAKRESEM})


@pytest.mark.parametrize("frontmatter", [
    "id: zly\nname: zly\nrole: author\nx: !!bool x\n",
    f"id: {LICZBA_NIE_DO_ZAPISANIA}\nname: zly\nrole: author\n",
], ids=["zly_znacznik", "liczba_nie_do_zapisania"])
@pytest.mark.parametrize("rodzaj", ["eksport", "sprawdzenie_importu"])
async def test_zepsuty_skill_nie_blokuje_eksportu_ani_sprawdzenia_importu_workflow(
        swiat, rodzaj, frontmatter):
    tresc = _wf_ze_skillami("zdrowy", "nigdzie")
    _zapisz_wf_na_dysku(swiat, "x", tresc)
    _skill(swiat.korzen, PODKATALOG, "zdrowy")
    klient = await _klient_z_katalogiem(swiat)
    # po odswiezeniu katalogu: zepsuty skill przychodzi dopiero z zywej odpowiedzi runnera
    plik = swiat.korzen / PODKATALOG / "zly" / "SKILL.md"
    plik.parent.mkdir(parents=True)
    plik.write_text(f"---\n{frontmatter}---\nBrief.\n")

    odp = await (_eksportuj(klient, "x", swiat.projekt_a) if rodzaj == "eksport"
                 else _sprawdz_import(klient, swiat.projekt_a, "w", tresc))

    assert odp.status_code == 200, odp.text
    if rodzaj == "eksport":
        assert sorted(odp.json()["skille"], key=lambda s: s["id"]) == [
            {"id": "nigdzie", "nazwa": "nigdzie"},
            {"id": "zdrowy", "nazwa": "Skill zdrowy"}]
    else:
        assert odp.json() == {"braki": [{"id": "nigdzie", "nazwa": "nigdzie", "globalny": False}]}
    assert not _plik_wf(swiat, "kopia").exists()
    assert not ZAPISY_U_RUNNERA & set(_typy_wywolan(swiat))


# --- import: zapis --------------------------------------------------------------------------

async def test_import_pod_ta_sama_nazwa_tworzy_w_drugim_projekcie_plik_bajt_w_bajt(swiat):
    klient = await _klient_z_katalogiem(swiat)
    drugi = await _drugi_projekt(swiat)
    plik = swiat.korzen_b / ".cockpit" / "workflows" / "wydanie.yaml"
    assert not plik.parent.exists()

    odp = await _importuj(klient, drugi, "wydanie", WF_Z_POZYCJAMI)

    # skilli tu nie ma: import po potwierdzeniu i tak zapisuje plik
    assert (odp.status_code, odp.json()) == (201, {"name": "wydanie"}), odp.text
    assert plik.read_bytes() == WF_Z_POZYCJAMI.encode("utf-8")
    assert not _plik_wf(swiat, "wydanie").exists()


@pytest.mark.parametrize(("tresc", "oczekiwana"), ZMIANY_NAZWY.values(), ids=ZMIANY_NAZWY.keys())
async def test_import_pod_inna_nazwa_zmienia_w_tresci_tylko_nazwe(swiat, tresc, oczekiwana):
    klient = await _klient_z_katalogiem(swiat)

    odp = await _importuj(klient, swiat.projekt_a, "kopia", tresc)

    assert (odp.status_code, odp.json()) == (201, {"name": "kopia"}), odp.text
    assert _plik_wf(swiat, "kopia").read_bytes() == oczekiwana.encode("utf-8")


async def test_import_pod_zajeta_nazwa_jest_odmowiony_a_plik_zostaje_bajt_w_bajt(swiat):
    klient, plik = await _swiat_z_plikiem(swiat, WF_POPRAWNY)

    odp = await _importuj(klient, swiat.projekt_a, "x", WF_DWA_BLEDY)

    assert (odp.status_code, odp.json()) == (409, {"detail": KOMUNIKAT_ZAJETA_NAZWA})
    assert plik.read_bytes() == WF_POPRAWNY.encode()


@pytest.mark.parametrize("rodzaj", [_sprawdz_import, _importuj], ids=["sprawdzenie", "zapis"])
@pytest.mark.parametrize("tresc", [WF_NIEPOPRAWNY_YAML, "name: w\n", ""],
                         ids=["yaml", "brak_steps", "pusty"])
async def test_import_tresci_nie_do_wczytania_to_422_i_nic_nie_powstaje(swiat, rodzaj, tresc):
    klient = await _klient_z_katalogiem(swiat)

    odp = await rodzaj(klient, swiat.projekt_a, "w", tresc)

    assert odp.status_code == 422, odp.text
    assert not _plik_wf(swiat, "w").exists()
    assert not ZAPISY_U_RUNNERA & set(_typy_wywolan(swiat))


async def test_import_nazwy_zapisanej_jako_klucz_bez_dwukropka_to_422_i_nic_nie_powstaje(swiat):
    klient = await _klient_z_katalogiem(swiat)

    odp = await _importuj(klient, swiat.projekt_a, "kopia", _KROKI_X + "? name\n")

    assert odp.status_code == 422, odp.text
    assert not _plik_wf(swiat, "kopia").exists()


ZLE_CIALA_IMPORTU = {
    "puste": {},
    "brak_nazwy": {"tresc": WF_POPRAWNY, "skille": []},
    "brak_tresci": {"name": "w", "skille": []},
    "tresc_liczba": _cialo_importu("w", 5),
    "tresc_za_dluga": _cialo_importu("w", WF_POPRAWNY + "#" * LIMIT_TRESCI_WORKFLOWU),
    "skille_napis": {"name": "w", "tresc": WF_POPRAWNY, "skille": "planner"},
    "skill_bez_id": _cialo_importu("w", WF_POPRAWNY, [{"nazwa": "x"}]),
    "skill_z_trescia": _cialo_importu("w", WF_POPRAWNY, [{"id": "a", "nazwa": "a", "brief": "x"}]),
    "za_dluga_lista": _cialo_importu("w", WF_POPRAWNY, [{"id": "a", "nazwa": "a"}] * 100_000),
    "za_dlugie_id": _cialo_importu("w", WF_POPRAWNY, [{"id": "a" * 100_000, "nazwa": "a"}]),
    "za_dluga_nazwa": _cialo_importu("w", WF_POPRAWNY, [{"id": "a", "nazwa": "a" * 100_000}]),
    "obce_pole": {**_cialo_importu("w", WF_POPRAWNY), "nadpisz": True},
}


@pytest.mark.parametrize("trasa", ["/api/workflow-import/check", "/api/workflow-import"],
                         ids=["sprawdzenie", "zapis"])
@pytest.mark.parametrize("cialo", ZLE_CIALA_IMPORTU.values(), ids=ZLE_CIALA_IMPORTU.keys())
async def test_zle_cialo_importu_to_422_bez_pytania_runnera(swiat, trasa, cialo):
    klient = await _klient_z_katalogiem(swiat)

    odp = await klient.post(trasa, params={"project": swiat.projekt_a}, json=cialo)

    assert odp.status_code == 422, odp.text[:300]
    assert swiat.runner.wywolania == []


async def test_dwa_przeplecione_importy_tej_samej_nazwy_wygrywa_dokladnie_jeden(swiat, monkeypatch):
    klient = await _klient_z_katalogiem(swiat)
    czeka: list = []
    obaj = asyncio.Event()

    async def runner_z_bariera(runner_id, typ, dane, timeout_s):
        if typ == "create_file":
            czeka.append(dane)
            if len(czeka) == 2:
                obaj.set()
            await asyncio.wait_for(obaj.wait(), LIMIT_S)
        return await swiat.runner(runner_id, typ, dane, timeout_s)

    monkeypatch.setattr(bus, "zapytaj", runner_z_bariera)
    tresci = [WF_POPRAWNY + "# pierwszy\n", WF_POPRAWNY + "# drugi\n"]

    odpowiedzi = await asyncio.wait_for(asyncio.gather(
        *(_importuj(klient, swiat.projekt_a, "ok", t) for t in tresci)), 2 * LIMIT_S)

    assert sorted(o.status_code for o in odpowiedzi) == [201, 409], [o.text for o in odpowiedzi]
    zwyciezca = tresci[[o.status_code for o in odpowiedzi].index(201)]
    assert _plik_wf(swiat, "ok").read_bytes() == zwyciezca.encode()


# =================================================================================
# HAR-304: blokada projektu, limity struktury, nazwa w pliku, odwolania do skilli
# =================================================================================

@pytest.mark.parametrize("akcja", ["zapis", "zapis_struktury", "usuniecie", "duplikat", "import"])
async def test_kazda_zmiana_pliku_workflow_blokuje_wiersz_projektu_w_postgresql(
    swiat, monkeypatch, akcja,
):
    # SQLite ignoruje FOR UPDATE, wiec sprawdzamy zapytania skompilowane dla PostgreSQL
    _skille_testowe(swiat)
    _zapisz_wf_na_dysku(swiat, "x", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat)
    _SesjaZeSzpiegiem.zapytania = []
    monkeypatch.setattr(db_session, "SessionLocal", async_sessionmaker(
        swiat.maker.kw["bind"], class_=_SesjaZeSzpiegiem, expire_on_commit=False))

    if akcja == "zapis":
        odp = await _zapisz(klient, "x", swiat.projekt_a, WF_POPRAWNY)
    elif akcja == "zapis_struktury":
        odp = await _zapisz_strukture(
            klient, "nowy", swiat.projekt_a, [_k("plan", skill="planner")], wersja=None)
    elif akcja == "usuniecie":
        odp = await _usun(klient, "x", swiat.projekt_a)
    elif akcja == "duplikat":
        odp = await _duplikuj(klient, "x", swiat.projekt_a, "kopia")
    else:
        odp = await _importuj(klient, swiat.projekt_a, "kopia", WF_POPRAWNY)

    assert odp.status_code < 300, odp.text
    sql = [str(z.compile(dialect=postgresql.dialect())) for z in _SesjaZeSzpiegiem.zapytania]
    blokady = [q for q in sql if q.rstrip().endswith("FOR NO KEY UPDATE")]
    assert len(blokady) == 1, sql
    assert "FROM project" in blokady[0]


@pytest.mark.parametrize(("zaleznosci", "status"), [
    (LIMIT_LISTY_STRUKTURY, 200), (LIMIT_LISTY_STRUKTURY + 1, 409),
], ids=["rowno_limit", "ponad_limit"])
async def test_odczyt_kroku_z_zaleznosciami_ponad_limit_struktury_to_odmowa(
    swiat, zaleznosci, status,
):
    tresc = WF_JEDEN_KROK + (
        "  b:\n    skill: planner\n    needs: [" + ", ".join(["a"] * zaleznosci) + "]\n")
    klient, _ = await _swiat_z_plikiem(swiat, tresc)

    odp = await _czytaj(klient, "x", swiat.projekt_a)

    assert odp.status_code == status, odp.text[:300]
    if status == 409:
        assert str(LIMIT_LISTY_STRUKTURY) in odp.json()["detail"]


async def test_plik_rowny_limitowi_wielkosci_da_sie_odczytac_i_sprawdzic(swiat, monkeypatch):
    klient, _ = await _swiat_z_plikiem(swiat)
    monkeypatch.setattr(
        workflowy_api, "LIMIT_PLIKU_WORKFLOW_B", len(WF_Z_POZYCJAMI.encode()))

    odczyt = await _czytaj(klient, "x", swiat.projekt_a)
    assert odczyt.status_code == 200, odczyt.text
    walidacja = await _waliduj_strukture(
        klient, "x", swiat.projekt_a, odczyt.json()["kroki"], odczyt.json()["pozycje"])

    assert walidacja.status_code == 200, walidacja.text


async def test_odczyt_za_duzego_pliku_workflow_podaje_limit_w_kilobajtach(swiat, monkeypatch):
    monkeypatch.setenv("COCKPIT_MAX_READ_KB", "2048")
    klient, _ = await _swiat_z_plikiem(swiat, WF_JEDEN_KROK + "# " + "z" * (512 * 1024) + "\n")

    odp = await _czytaj(klient, "x", swiat.projekt_a)

    assert odp.status_code == 409, odp.text[:300]
    assert "512 KB" in odp.json()["detail"]


async def test_struktura_workflow_ze_skillem_z_katalogu_domowego_czyta_sie_i_sprawdza(swiat):
    _skill(swiat.dom, PODKATALOG, "domowy")
    _zapisz_wf_na_dysku(swiat, "x", "name: x\nsteps:\n  a:\n    skill: domowy\n")
    klient = await _klient_z_katalogiem(swiat)

    odczyt = await _czytaj(klient, "x", swiat.projekt_a)
    assert odczyt.status_code == 200, odczyt.text
    walidacja = await _waliduj_strukture(klient, "x", swiat.projekt_a, [_k("a", skill="domowy")])

    assert walidacja.status_code == 200, walidacja.text


def test_wersja_pliku_z_samotnym_surogatem_da_sie_policzyc():
    assert workflowy_api._wersja("\ud800") == hashlib.sha256(b"\xed\xa0\x80").hexdigest()


_KROK_A = "steps:\n  a:\n    skill: planner\n"


@pytest.mark.parametrize(("tresc", "oczekiwana"), [
    ("steps:\n  a:\n    needs: []\n    name: w-kroku\n    skill: planner\nname: x\n",
     'steps:\n  a:\n    needs: []\n    name: w-kroku\n    skill: planner\nname: "kopia"\n'),
    ("opis: name\nname: x\n" + _KROK_A, 'opis: name\nname: "kopia"\n' + _KROK_A),
    (_KROK_A + "name:\n", _KROK_A + 'name: "kopia"\n'),
], ids=["name_w_kroku_po_pustej_liscie", "wartosc_name_przed_kluczem", "puste_name_po_krokach"])
async def test_import_podmienia_tylko_nazwe_workflow_a_nie_inne_wystapienia_slowa_name(
    swiat, tresc, oczekiwana,
):
    klient = await _klient_z_katalogiem(swiat)

    odp = await _importuj(klient, swiat.projekt_a, "kopia", tresc)

    assert odp.status_code < 300, odp.text
    assert _plik_wf(swiat, "kopia").read_text(encoding="utf-8") == oczekiwana


async def test_import_nazwy_z_kotwica_uzywana_gdzie_indziej_to_422_i_nic_nie_powstaje(swiat):
    klient = await _klient_z_katalogiem(swiat)

    odp = await _importuj(
        klient, swiat.projekt_a, "kopia", "name: &n x\nopis: *n\n" + _KROK_A)

    assert odp.status_code == 422, odp.text
    assert odp.json()["detail"] not in ("", "None")
    assert not _plik_wf(swiat, "kopia").exists()


async def test_eksport_wymienia_skill_takze_gdy_wczesniejszy_krok_nie_ma_skilla(swiat):
    _zapisz_wf_na_dysku(
        swiat, "x", "name: x\nsteps:\n  a:\n    fanout: 2\n  b:\n    skill: planner\n")
    klient = await _klient_z_katalogiem(swiat)

    odp = await _eksportuj(klient, "x", swiat.projekt_a)

    assert odp.status_code == 200, odp.text
    assert [s["id"] for s in odp.json()["skille"]] == ["planner"]


@pytest.mark.parametrize("akcja", ["eksport", "sprawdzenie_importu"])
async def test_nazwa_skilla_nie_do_odeslania_to_409_a_nie_awaria(swiat, akcja):
    tresc = 'name: x\nsteps:\n  a:\n    skill: "\\ud800"\n'
    _zapisz_wf_na_dysku(swiat, "x", tresc)
    klient = await _klient_z_katalogiem(swiat)

    odp = (await _eksportuj(klient, "x", swiat.projekt_a) if akcja == "eksport"
           else await _sprawdz_import(klient, swiat.projekt_a, "kopia", tresc))

    assert odp.status_code == 409, odp.text[:300]
