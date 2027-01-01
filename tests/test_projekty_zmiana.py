"""HAR-180: zmiana capabilities projektu z UI zapisuje `.cockpit/project.yaml` w repozytorium
uzytkownika wylacznie przez runnera tego projektu (`PATCH /api/projects/{project_id}`).

Przelot HTTP przez prawdziwa aplikacje. Runner jest podstawiony w `bus.zapytaj`, ale domyslnie
wykonuje PRAWDZIWE operacje runnera (`read_file`, `write_file`) na plikach w katalogu testu, wiec
asercje czytaja skutek z dysku, a nie tylko kod odpowiedzi. Zespol B jest zakladany PIERWSZY.
Fixture `swiat` i podstawka `RunnerZPlikami` uzywa tez `test_skille_api.py`.
Nazwy testow w jezyku dziedziny, nie technologii (CLAUDE.md).
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from ruamel.yaml import YAML
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from transport_asgi import TransportASGIStrumieniujacy

from cockpit.api import bus
from cockpit.api.app import app
from cockpit.db import session as db_session
from cockpit.db.models import Base, Project, RolaWZespole, Run
from runner import operacje
from sesja_testowa import zaloguj_klienta, zaloz_czlonka, zaloz_runnera, zaloz_wlasciciela
from test_dostep import LIMIT_S, _czeka_na_blokade_wiersza, maker_pg, tylko_postgres
from test_projekt import (
    LIMIT_POWTORZONEGO_KLUCZA_S,
    TICKETS_ZE_SCALENIEM,
    bomba_odwolan,
    bomba_z_kluczem_w_kluczu,
    bomba_z_powtorzonym_kluczem,
    bomba_ze_scaleniem,
)

KOMUNIKAT_OFFLINE = "runner offline — tryb tylko do odczytu"
KOMUNIKAT_PROJEKT_NIEZNANY = "projekt nieznany"
KOMUNIKAT_CAPABILITIES_NIE_MAPA = "capabilities musi byc mapa nazwa: komenda"
KOMUNIKAT_PLIK_NIE_MAPA = "project.yaml musi byc mapa"
KOMUNIKAT_POZA_ZAKRESEM = "sciezka poza zakresem runnera"
MAX_NAZWA_CAPABILITY = 100
MAX_KOMENDA_CAPABILITY = 1000

PROJECT_YAML = """\
# Konfiguracja projektu Browarek (ten komentarz musi przetrwac zapis z UI)
stack:
  - python   # glowny jezyk
  - node
tickets:
  # zrodlo ticketow, nie ruszamy
  source: linear
  team: "HAR"
capabilities:
  # komendy projektu
  test: pytest -q   # szybkie testy
  lint: ruff check .
  build: make build   # budowanie
"""

PROJECT_YAML_BEZ_CAPABILITIES = """\
# Projekt bez komend
stack:
  - go   # jedyny jezyk
tickets:
  source: jira
"""


class RunnerZPlikami:
    """Podstawka `bus.zapytaj`: zapisuje kazde zapytanie, a odpowiada prawdziwa operacja runnera
    na plikach z katalogu testu. `wymuszone[typ]` podmienia odpowiedz (slownik) albo rzuca (wyjatek)."""

    def __init__(self) -> None:
        self.wywolania: list[tuple] = []
        self.wymuszone: dict[str, dict | Exception] = {}

    async def __call__(self, runner_id, typ, dane, timeout_s):
        self.wywolania.append((runner_id, typ, dane))
        wymuszona = self.wymuszone.get(typ)
        if isinstance(wymuszona, Exception):
            raise wymuszona
        if wymuszona is not None:
            return wymuszona
        return await operacje.wykonaj({"type": typ, "req_id": "r-1", **dane})

    def typy(self) -> list[str]:
        return [w[1] for w in self.wywolania]


@pytest.fixture
async def swiat(tmp_path, monkeypatch):
    baza = tmp_path.resolve()   # macOS: /tmp to dowiazanie do /private/tmp
    korzen, korzen_b, dom = baza / "projekt", baza / "projekt-b", baza / "dom"
    for katalog in (korzen, korzen_b, dom):
        katalog.mkdir()
    (korzen / ".cockpit").mkdir()
    (korzen_b / ".cockpit").mkdir()
    konfig = baza / "runner.json"
    konfig.write_text(json.dumps({"projekty": [str(korzen), str(korzen_b)]}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(dom))
    monkeypatch.setenv("COCKPIT_RUNNER_CONFIG", str(konfig))
    monkeypatch.delenv("COCKPIT_MAX_READ_KB", raising=False)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'zmiana.db'}")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_session, "engine", engine)
    monkeypatch.setattr(db_session, "SessionLocal", maker)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    wlasciciel_b, tenant_b = await zaloz_wlasciciela(
        maker, "b@example.com", nazwa_zespolu="Piekarnia")   # B pierwszy
    wlasciciel_a, tenant_a = await zaloz_wlasciciela(
        maker, "a@example.com", nazwa_zespolu="Browarek")
    obserwator_a = await zaloz_czlonka(maker, tenant_a, RolaWZespole.viewer, "obs-a@example.com")
    czlonek_a = await zaloz_czlonka(maker, tenant_a, RolaWZespole.member, "czl-a@example.com")
    runner_a = await zaloz_runnera(maker, tenant_a, "laptop-a", "token-a")
    runner_a2 = await zaloz_runnera(maker, tenant_a, "laptop-a2", "token-a2")
    runner_b = await zaloz_runnera(maker, tenant_b, "laptop-b", "token-b")
    async with maker() as s:
        projekt_a = Project(tenant_id=tenant_a, runner_id=runner_a, path=str(korzen), name="app")
        projekt_a2 = Project(tenant_id=tenant_a, runner_id=runner_a2, path=str(korzen), name="app")
        projekt_b = Project(tenant_id=tenant_b, runner_id=runner_b, path=str(korzen_b), name="app")
        s.add_all([projekt_a, projekt_a2, projekt_b])
        await s.commit()
    falszywy = RunnerZPlikami()
    monkeypatch.setattr(bus, "zapytaj", falszywy)
    polaczone = [runner_a, runner_a2, runner_b]
    for rid in polaczone:
        bus.mark_runner_connected(rid)
    klienci: list[AsyncClient] = []

    def nowy_klient() -> AsyncClient:
        k = AsyncClient(transport=TransportASGIStrumieniujacy(app), base_url="http://127.0.0.1")
        klienci.append(k)
        return k

    async def zalogowany(user) -> AsyncClient:
        k = nowy_klient()
        await zaloguj_klienta(k, maker, user)
        return k

    yield SimpleNamespace(
        maker=maker, nowy_klient=nowy_klient, zalogowany=zalogowany, runner=falszywy,
        korzen=korzen, korzen_b=korzen_b, dom=dom, plik=korzen / ".cockpit" / "project.yaml",
        plik_b=korzen_b / ".cockpit" / "project.yaml",
        tenant_a=tenant_a, tenant_b=tenant_b, runner_a=runner_a, runner_a2=runner_a2,
        runner_b=runner_b, projekt_a=projekt_a.id, projekt_a2=projekt_a2.id,
        projekt_b=projekt_b.id, wlasciciel_a=wlasciciel_a, wlasciciel_b=wlasciciel_b,
        obserwator_a=obserwator_a, czlonek_a=czlonek_a)
    for k in klienci:
        await k.aclose()
    for rid in polaczone:
        while rid in bus.connected_runner_ids():
            bus.mark_runner_disconnected(rid)
        getattr(bus, "_rozlaczone", {}).pop(rid, None)
    await engine.dispose()


def _zapisz(plik: Path, tekst: str) -> None:
    plik.write_bytes(tekst.encode("utf-8"))


def _tekst(plik: Path) -> str:
    return plik.read_bytes().decode("utf-8")


def _dane(tekst: str) -> dict:
    """Zwykle dane YAML (kolejnosc kluczy zachowana), bez komentarzy."""
    return YAML(typ="safe").load(tekst)


async def _patch(swiat, klient, capabilities, projekt_id=None):
    return await klient.patch(
        f"/api/projects/{projekt_id or swiat.projekt_a}", json={"capabilities": capabilities})


@pytest.fixture
async def plik_projektu(swiat):
    _zapisz(swiat.plik, PROJECT_YAML)
    return swiat.plik


# =================================================================================
# 1. Zapis przez runnera projektu
# =================================================================================

async def test_zmiana_capability_z_ui_zapisuje_project_yaml_w_repo_przez_runnera_projektu(
    swiat, plik_projektu,
):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest -q -n 4", "deploy": "make deploy"})

    assert odp.status_code == 200, odp.text
    sciezka = str(swiat.plik)
    assert swiat.runner.typy() == ["read_file", "write_file"]
    odczyt, zapis = swiat.runner.wywolania
    assert odczyt == (swiat.runner_a, "read_file", {"sciezka": sciezka})
    assert zapis[:2] == (swiat.runner_a, "write_file")
    assert set(zapis[2]) == {"sciezka", "tresc"}
    assert zapis[2]["sciezka"] == sciezka
    assert _tekst(swiat.plik) == zapis[2]["tresc"]   # skutek w pliku, nie tylko w odpowiedzi
    assert _dane(_tekst(swiat.plik))["capabilities"] == {
        "test": "pytest -q -n 4", "lint": "ruff check .", "build": "make build",
        "deploy": "make deploy"}


async def test_odpowiedz_na_zmiane_niesie_projekt_i_pelna_mape_capabilities_z_pliku(
    swiat, plik_projektu,
):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest -q -n 4", "deploy": "make deploy"})

    assert odp.json() == {
        "project_id": swiat.projekt_a,
        "capabilities": {"test": "pytest -q -n 4", "lint": "ruff check .",
                         "build": "make build", "deploy": "make deploy"}}
    assert list(odp.json()["capabilities"]) == ["test", "lint", "build", "deploy"]


async def test_zmiana_capability_z_ui_zachowuje_komentarze_w_project_yaml(swiat, plik_projektu):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest -q -n 4", "deploy": "make deploy"})

    assert odp.status_code == 200, odp.text
    tekst = _tekst(swiat.plik)
    assert tekst.splitlines()[0] == (
        "# Konfiguracja projektu Browarek (ten komentarz musi przetrwac zapis z UI)")
    assert "# glowny jezyk" in tekst
    assert "# zrodlo ticketow, nie ruszamy" in tekst
    assert "# komendy projektu" in tekst
    assert "# budowanie" in tekst
    linia_testu = next(w for w in tekst.splitlines() if w.strip().startswith("test:"))
    assert "pytest -q -n 4" in linia_testu     # komentarz przy zmienionej capability zostaje
    assert "# szybkie testy" in linia_testu


async def test_zmiana_capability_zachowuje_kolejnosc_kluczy_pliku_a_nowa_trafia_na_koniec(
    swiat, plik_projektu,
):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    await _patch(swiat, klient, {"build": "make all", "deploy": "make deploy", "test": "pytest"})

    dane = _dane(_tekst(swiat.plik))
    assert list(dane) == ["stack", "tickets", "capabilities"]
    assert list(dane["capabilities"]) == ["test", "lint", "build", "deploy"]


async def test_zmiana_capability_nie_zmienia_pozostalych_sekcji_pliku_ani_ich_formatowania(
    swiat, plik_projektu,
):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    await _patch(swiat, klient, {"test": "pytest -q -n 4"})

    przed = PROJECT_YAML.split("capabilities:")[0]
    po = _tekst(swiat.plik).split("capabilities:")[0]
    assert po == przed     # w tym cudzyslow przy `team: "HAR"` i wciecia listy
    assert _dane(_tekst(swiat.plik))["tickets"] == {"source": "linear", "team": "HAR"}
    assert _dane(_tekst(swiat.plik))["stack"] == ["python", "node"]


async def test_zmiana_jednej_capability_zostawia_linie_pozostalych_bez_zmian(
    swiat, plik_projektu,
):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    await _patch(swiat, klient, {"test": "pytest -q -n 4"})

    tekst = _tekst(swiat.plik)
    assert "\n  lint: ruff check .\n" in tekst
    assert "\n  build: make build   # budowanie\n" in tekst


async def test_dluga_komenda_capability_zostaje_w_jednej_linii_pliku(swiat, plik_projektu):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)
    dluga = "pytest -q -n 4 --cov=src --cov-report=term-missing --maxfail=1 -p no:cacheprovider tests/ -k smoke"
    assert len(dluga) > 80

    await _patch(swiat, klient, {"test": dluga})

    wiersze = _tekst(swiat.plik).splitlines()
    linia = next(w for w in wiersze if w.lstrip().startswith("test:"))
    assert dluga in linia                                   # bez zawijania na kilka linii
    assert "# szybkie testy" in linia
    assert wiersze[wiersze.index(linia) + 1] == "  lint: ruff check ."


@pytest.mark.parametrize("komenda", [
    "pytest -k 'a: b' # nie komentarz",
    'echo "x" && ls',
    "- zaczyna sie od myslnika",
    "{a: b}",
    "123",
    "yes",
    "null",
    "true",
    "ze znakiem # w srodku",
    "zażółć gęślą jaźń && echo ✓",
], ids=["dwukropek_i_hash", "cudzyslow", "myslnik", "klamry", "liczba", "yes", "null", "true",
        "hash_w_srodku", "znaki_nie_ascii"])
async def test_komenda_ze_znakami_specjalnymi_yaml_wraca_z_pliku_bez_zmian_jako_ten_sam_napis(
    swiat, plik_projektu, komenda,
):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"deploy": komenda})

    assert odp.status_code == 200, odp.text
    assert _dane(_tekst(swiat.plik))["capabilities"]["deploy"] == komenda
    assert odp.json()["capabilities"]["deploy"] == komenda


async def test_dodanie_capability_do_pliku_bez_sekcji_capabilities_tworzy_sekcje_i_zostawia_reszte(
    swiat,
):
    _zapisz(swiat.plik, PROJECT_YAML_BEZ_CAPABILITIES)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest -q"})

    assert odp.status_code == 200, odp.text
    tekst = _tekst(swiat.plik)
    assert tekst.startswith(PROJECT_YAML_BEZ_CAPABILITIES)   # komentarze i sekcje bez zmian
    assert _dane(tekst) == {**_dane(PROJECT_YAML_BEZ_CAPABILITIES),
                            "capabilities": {"test": "pytest -q"}}
    assert odp.json()["capabilities"] == {"test": "pytest -q"}


async def test_zmiana_nie_ruszy_sekcji_tickets_nawet_gdy_plik_ma_tam_dane_pasujace_do_nazwy_capability(
    swiat,
):
    _zapisz(swiat.plik, "tickets:\n  test: zrodlo\ncapabilities:\n  lint: ruff\n")
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    await _patch(swiat, klient, {"test": "pytest"})

    assert _dane(_tekst(swiat.plik)) == {
        "tickets": {"test": "zrodlo"}, "capabilities": {"lint": "ruff", "test": "pytest"}}


# =================================================================================
# 2. Pusta komenda usuwa capability
# =================================================================================

@pytest.mark.parametrize("pusta", ["", None], ids=["pusty_napis", "null"])
async def test_pusta_komenda_usuwa_capability_z_pliku_a_pozostale_zostaja_z_komentarzami(
    swiat, plik_projektu, pusta,
):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"lint": pusta})

    assert odp.status_code == 200, odp.text
    tekst = _tekst(swiat.plik)
    assert _dane(tekst)["capabilities"] == {"test": "pytest -q", "build": "make build"}
    assert "lint" not in tekst
    assert "# szybkie testy" in tekst
    assert "# budowanie" in tekst
    assert "# komendy projektu" in tekst
    assert odp.json()["capabilities"] == {"test": "pytest -q", "build": "make build"}
    assert tekst.split("capabilities:")[0] == PROJECT_YAML.split("capabilities:")[0]


@pytest.mark.parametrize("pusta", ["", None], ids=["pusty_napis", "null"])
async def test_usuniecie_nieistniejacej_capability_to_200_a_plik_zostaje_bez_zmian(
    swiat, plik_projektu, pusta,
):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"nie-ma-takiej": pusta})

    assert odp.status_code == 200, odp.text
    assert _tekst(swiat.plik) == PROJECT_YAML
    assert odp.json()["capabilities"] == {
        "test": "pytest -q", "lint": "ruff check .", "build": "make build"}


@pytest.mark.parametrize("pusta", ["", None], ids=["pusty_napis", "null"])
async def test_usuniecie_capability_z_pliku_bez_sekcji_capabilities_to_200_bez_bledu(
    swiat, pusta,
):
    _zapisz(swiat.plik, PROJECT_YAML_BEZ_CAPABILITIES)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": pusta})

    assert odp.status_code == 200, odp.text
    assert _dane(_tekst(swiat.plik)) == _dane(PROJECT_YAML_BEZ_CAPABILITIES)
    assert odp.json()["capabilities"] == {}


async def test_w_jednym_zadaniu_capability_moze_byc_dodana_zmieniona_i_usunieta(
    swiat, plik_projektu,
):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest", "lint": "", "deploy": "make deploy"})

    assert odp.status_code == 200, odp.text
    assert _dane(_tekst(swiat.plik))["capabilities"] == {
        "test": "pytest", "build": "make build", "deploy": "make deploy"}


async def test_usuniecie_ostatniej_capability_zostawia_plik_poprawny_a_mape_pusta(swiat):
    _zapisz(swiat.plik, "stack: [go]\ncapabilities:\n  test: go test ./...\n")
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": ""})

    assert odp.status_code == 200, odp.text
    dane = _dane(_tekst(swiat.plik))
    assert dane["stack"] == ["go"]
    assert not dane.get("capabilities")
    assert odp.json()["capabilities"] == {}


# =================================================================================
# 3. Zespol i runner projektu
# =================================================================================

async def test_projekt_innego_zespolu_daje_404_a_runner_nie_dostaje_zadnego_zapisu(swiat):
    _zapisz(swiat.plik_b, PROJECT_YAML)
    klient_a = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient_a, {"test": "obce"}, projekt_id=swiat.projekt_b)

    assert odp.status_code == 404
    assert odp.json() == {"detail": KOMUNIKAT_PROJEKT_NIEZNANY}
    assert swiat.runner.wywolania == []
    assert _tekst(swiat.plik_b) == PROJECT_YAML


async def test_projekt_swojego_zespolu_dziala_mimo_projektu_innego_zespolu_zalozonego_pierwszego(
    swiat, plik_projektu,
):
    _zapisz(swiat.plik_b, PROJECT_YAML)
    klient_b = await swiat.zalogowany(swiat.wlasciciel_b)

    odp = await _patch(swiat, klient_b, {"test": "zmienione-b"}, projekt_id=swiat.projekt_b)

    assert odp.status_code == 200, odp.text
    assert _dane(_tekst(swiat.plik_b))["capabilities"]["test"] == "zmienione-b"
    assert _tekst(swiat.plik) == PROJECT_YAML    # plik zespolu A nietkniety
    assert [w[0] for w in swiat.runner.wywolania] == [swiat.runner_b, swiat.runner_b]


async def test_nieistniejacy_projekt_daje_404_bez_zapytania_runnera(swiat):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "x"}, projekt_id="nie-ma-takiego")

    assert odp.status_code == 404
    assert odp.json() == {"detail": KOMUNIKAT_PROJEKT_NIEZNANY}
    assert swiat.runner.wywolania == []


async def test_identyfikator_projektu_dluzszy_niz_36_znakow_to_422_a_dokladnie_36_to_404(swiat):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    za_dlugi = await _patch(swiat, klient, {"test": "x"}, projekt_id="p" * 37)
    graniczny = await _patch(swiat, klient, {"test": "x"}, projekt_id="p" * 36)

    assert za_dlugi.status_code == 422
    assert graniczny.status_code == 404   # walidacja przeszla; takiego projektu nie ma
    assert swiat.runner.wywolania == []


async def test_runner_projektu_offline_daje_409_z_pelnym_komunikatem_i_brak_zapisu(
    swiat, plik_projektu,
):
    for rid in (swiat.runner_a, swiat.runner_a2):
        bus.mark_runner_disconnected(rid)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest -q -n 4"})

    assert odp.status_code == 409
    assert odp.json() == {"detail": KOMUNIKAT_OFFLINE}
    assert swiat.runner.wywolania == []
    assert _tekst(swiat.plik) == PROJECT_YAML


async def test_runner_projektu_offline_to_409_choc_inny_runner_zespolu_jest_online(
    swiat, plik_projektu,
):
    bus.mark_runner_disconnected(swiat.runner_a)   # runner_a2 tego samego zespolu zyje
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest -q -n 4"})

    assert odp.status_code == 409
    assert odp.json() == {"detail": KOMUNIKAT_OFFLINE}
    assert swiat.runner.wywolania == []
    assert _tekst(swiat.plik) == PROJECT_YAML


async def test_zapis_idzie_do_runnera_projektu_a_nie_do_pierwszego_runnera_zespolu_po_id(swiat):
    # projekt na runnerze o WYZSZYM id: "pierwszy online po id" wybralby drugi runner
    wyzszy_runner, wyzszy_projekt = max(
        (swiat.runner_a, swiat.projekt_a), (swiat.runner_a2, swiat.projekt_a2))
    _zapisz(swiat.plik, PROJECT_YAML)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "inne"}, projekt_id=wyzszy_projekt)

    assert odp.status_code == 200, odp.text
    assert [w[0] for w in swiat.runner.wywolania] == [wyzszy_runner, wyzszy_runner]


# =================================================================================
# 4. Zly plik projektu: blad dziedziny, nigdy zapis ani 500
# =================================================================================

@pytest.mark.parametrize("tresc", [
    "capabilities:\n  - test\n  - lint\n",
    "capabilities: pytest\n",
], ids=["lista", "napis"])
async def test_capabilities_w_pliku_niebedace_mapa_to_422_i_plik_zostaje_bez_zmian(swiat, tresc):
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 422
    assert odp.json() == {"detail": KOMUNIKAT_CAPABILITIES_NIE_MAPA}
    assert swiat.runner.typy() == ["read_file"]
    assert _tekst(swiat.plik) == tresc


async def test_plik_projektu_niebedacy_mapa_to_422_i_plik_zostaje_bez_zmian(swiat):
    _zapisz(swiat.plik, "- stack\n- capabilities\n")
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 422
    assert odp.json() == {"detail": KOMUNIKAT_PLIK_NIE_MAPA}
    assert swiat.runner.typy() == ["read_file"]
    assert _tekst(swiat.plik) == "- stack\n- capabilities\n"


async def test_niepoprawny_yaml_w_pliku_to_422_z_komunikatem_dziedziny_i_bez_zapisu(swiat):
    _zapisz(swiat.plik, "capabilities: [niezamkniete\n")
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 422
    assert odp.json()["detail"] == "niepoprawny YAML (linia 2)"
    assert swiat.runner.typy() == ["read_file"]
    assert _tekst(swiat.plik) == "capabilities: [niezamkniete\n"


async def test_zduplikowany_klucz_w_pliku_to_422_z_komunikatem_dziedziny_i_bez_zapisu(swiat):
    tresc = "stack: [go]\nstack: [python]\n"
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 422
    assert odp.json()["detail"] == "zduplikowany klucz (linia 2)"
    assert swiat.runner.typy() == ["read_file"]
    assert _tekst(swiat.plik) == tresc


async def test_brak_pliku_projektu_to_409_z_komunikatem_runnera_i_plik_nie_powstaje(swiat):
    assert not swiat.plik.exists()
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 409
    assert odp.json()["detail"]
    assert swiat.runner.typy() == ["read_file"]
    assert not swiat.plik.exists()


async def test_odmowa_odczytu_przez_runnera_to_403_a_zapis_nie_jest_probowany(swiat, plik_projektu):
    swiat.runner.wymuszone["read_file"] = {
        "ok": False, "blad": KOMUNIKAT_POZA_ZAKRESEM, "kod": "poza_zakresem"}
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 403
    assert odp.json() == {"detail": KOMUNIKAT_POZA_ZAKRESEM}
    assert swiat.runner.typy() == ["read_file"]


async def test_zly_ksztalt_odpowiedzi_odczytu_to_409_a_zapis_nie_jest_probowany(
    swiat, plik_projektu,
):
    swiat.runner.wymuszone["read_file"] = {"ok": True, "wynik": {"sciezka": str(swiat.plik)}}
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 409
    assert odp.json()["detail"].startswith("odpowiedz runnera ma zly ksztalt")
    assert swiat.runner.typy() == ["read_file"]
    assert _tekst(swiat.plik) == PROJECT_YAML


async def test_odpowiedz_odczytu_z_trescia_niebedaca_napisem_to_409_a_zapis_nie_jest_probowany(
    swiat, plik_projektu,
):
    swiat.runner.wymuszone["read_file"] = {
        "ok": True, "wynik": {"sciezka": str(swiat.plik), "tresc": 5, "rozmiar": 1}}
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 409
    assert odp.json()["detail"].startswith("odpowiedz runnera ma zly ksztalt")
    assert swiat.runner.typy() == ["read_file"]


async def test_odmowa_zapisu_przez_runnera_poza_zakresem_to_403_a_plik_zostaje_bez_zmian(
    swiat, plik_projektu,
):
    swiat.runner.wymuszone["write_file"] = {
        "ok": False, "blad": KOMUNIKAT_POZA_ZAKRESEM, "kod": "poza_zakresem"}
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 403
    assert odp.json() == {"detail": KOMUNIKAT_POZA_ZAKRESEM}
    assert _tekst(swiat.plik) == PROJECT_YAML


async def test_inna_porazka_zapisu_u_runnera_to_409_z_jego_komunikatem(swiat, plik_projektu):
    swiat.runner.wymuszone["write_file"] = {
        "ok": False, "blad": "brak miejsca na dysku", "kod": "blad_dysku"}
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 409
    assert odp.json() == {"detail": "brak miejsca na dysku"}
    assert _tekst(swiat.plik) == PROJECT_YAML


async def test_brak_odpowiedzi_runnera_w_limicie_czasu_to_409_a_nie_500(swiat, plik_projektu):
    swiat.runner.wymuszone["read_file"] = TimeoutError()
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 409
    assert _tekst(swiat.plik) == PROJECT_YAML


async def test_zapis_opiera_sie_na_tresci_odczytanej_od_runnera_a_nie_na_innej(swiat, plik_projektu):
    # runner oddaje inna tresc niz ta na dysku testu: zapis musi ja wziac z odpowiedzi runnera
    swiat.runner.wymuszone["read_file"] = {"ok": True, "wynik": {
        "sciezka": str(swiat.plik), "rozmiar": 40,
        "tresc": "# tylko od runnera\ncapabilities:\n  lint: ruff\n"}}
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 200, odp.text
    tekst = _tekst(swiat.plik)
    assert tekst.startswith("# tylko od runnera\n")
    assert _dane(tekst) == {"capabilities": {"lint": "ruff", "test": "pytest"}}
    assert odp.json()["capabilities"] == {"lint": "ruff", "test": "pytest"}


# =================================================================================
# 5. Walidacja wejscia: zadne zapytanie do runnera
# =================================================================================

ZLE_CIALA = {
    "brak_capabilities": {},
    "capabilities_null": {"capabilities": None},
    "capabilities_lista": {"capabilities": ["test"]},
    "capabilities_napis": {"capabilities": "test"},
    "pusta_nazwa": {"capabilities": {"": "make"}},
    "komenda_liczba": {"capabilities": {"test": 5}},
    "komenda_lista": {"capabilities": {"test": ["make"]}},
    "komenda_bool": {"capabilities": {"test": True}},
    "komenda_same_biale_znaki": {"capabilities": {"test": "   "}},
    "pole_dodatkowe": {"capabilities": {"test": "make"}, "stack": ["go"]},
    "zmiana_tickets_poza_zakresem": {
        "capabilities": {"test": "make"}, "tickets": {"source": "jira"}},
    "nazwa_za_dluga": {"capabilities": {"n" * (MAX_NAZWA_CAPABILITY + 1): "make"}},
    "komenda_za_dluga": {"capabilities": {"test": "k" * (MAX_KOMENDA_CAPABILITY + 1)}},
}


@pytest.mark.parametrize("cialo", ZLE_CIALA.values(), ids=ZLE_CIALA.keys())
async def test_zle_cialo_zmiany_to_422_bez_pytania_runnera_i_bez_zmiany_pliku(
    swiat, plik_projektu, cialo,
):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await klient.patch(f"/api/projects/{swiat.projekt_a}", json=cialo)

    assert odp.status_code == 422
    assert swiat.runner.wywolania == []
    assert _tekst(swiat.plik) == PROJECT_YAML


async def test_komenda_z_samych_bialych_znakow_jest_odrzucona_z_komunikatem_o_tej_capability(
    swiat, plik_projektu,
):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"deploy": "   \t"})

    assert odp.status_code == 422
    assert "komenda capability deploy sklada sie z samych bialych znakow" in odp.text


async def test_nazwa_capability_dlugosci_limitu_jest_przyjeta(swiat, plik_projektu):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)
    nazwa = "n" * MAX_NAZWA_CAPABILITY

    odp = await _patch(swiat, klient, {nazwa: "make"})

    assert odp.status_code == 200, odp.text
    assert _dane(_tekst(swiat.plik))["capabilities"][nazwa] == "make"


async def test_komenda_capability_dlugosci_limitu_jest_przyjeta(swiat, plik_projektu):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)
    komenda = "k" * MAX_KOMENDA_CAPABILITY

    odp = await _patch(swiat, klient, {"deploy": komenda})

    assert odp.status_code == 200, odp.text
    assert _dane(_tekst(swiat.plik))["capabilities"]["deploy"] == komenda


async def test_cialo_z_jednym_blednym_polem_nie_dopuszcza_czesciowego_zapisu(
    swiat, plik_projektu,
):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest -q -n 4", "": "zle"})

    assert odp.status_code == 422
    assert _tekst(swiat.plik) == PROJECT_YAML


# =================================================================================
# 6. Uprawnienia i uwierzytelnianie
# =================================================================================

async def test_obserwator_nie_zmieni_capabilities_a_runner_nie_jest_nawet_pytany(
    swiat, plik_projektu,
):
    klient = await swiat.zalogowany(swiat.obserwator_a)

    odp = await _patch(swiat, klient, {"test": "pytest -q -n 4"})

    assert odp.status_code == 403
    assert swiat.runner.wywolania == []
    assert _tekst(swiat.plik) == PROJECT_YAML


async def test_czlonek_zespolu_moze_zmienic_capabilities_projektu(swiat, plik_projektu):
    klient = await swiat.zalogowany(swiat.czlonek_a)

    odp = await _patch(swiat, klient, {"test": "pytest -q -n 4"})

    assert odp.status_code == 200, odp.text
    assert _dane(_tekst(swiat.plik))["capabilities"]["test"] == "pytest -q -n 4"


async def test_bez_sesji_zmiana_capabilities_daje_401_a_runner_nie_jest_pytany(
    swiat, plik_projektu,
):
    klient = swiat.nowy_klient()

    odp = await _patch(swiat, klient, {"test": "pytest -q -n 4"})

    assert odp.status_code == 401
    assert swiat.runner.wywolania == []
    assert _tekst(swiat.plik) == PROJECT_YAML


# =================================================================================
# 7. Runda poprawek: kazdy typ bledu parsera, null i pusty plik, ksztalt odpowiedzi runnera
# =================================================================================

KOMUNIKAT_NIEPOPRAWNA_WARTOSC = "niepoprawny YAML: niepoprawna wartosc"
KOMUNIKAT_ZA_GLEBOKO = "niepoprawny YAML: zbyt gleboko zagniezdzona struktura"
KOMUNIKAT_ZLY_KSZTALT_TRESCI = "odpowiedz runnera ma zly ksztalt (pole tresc nie jest napisem)"
# parser czyta te liczbe, ale Python nie zamieni jej na napis (ponad 4300 cyfr dziesietnych)
LICZBA_NIE_DO_ZAPISANIA = "0x" + "f" * 4000
_OGROMNY_KLUCZ = f"  ? {LICZBA_NIE_DO_ZAPISANIA}\n  : x\n"

# Wejscia, ktore wywracaja dopiero przetwarzanie sparsowanej tresci; wspolne dla PATCH i GET.
ZLE_STRUKTURY = [
    pytest.param("x: !!omap [{a: 1}, {a: 2}]\n", KOMUNIKAT_NIEPOPRAWNA_WARTOSC,
                 id="powtorzony_klucz_w_omap"),
    pytest.param("capabilities:\n" + _OGROMNY_KLUCZ, KOMUNIKAT_NIEPOPRAWNA_WARTOSC,
                 id="ogromny_klucz_w_capabilities"),
]


@pytest.mark.parametrize(("tresc", "komunikat"), [
    *[pytest.param(tresc, KOMUNIKAT_NIEPOPRAWNA_WARTOSC, id=nazwa) for nazwa, tresc in [
        ("niepoprawna_data", "utworzono: 2024-02-30\n"),             # parser rzuca ValueError
        ("data_poza_zakresem",
         "utworzono: 9999-12-31T23:59:59.999999999-23:59\n"),        # parser rzuca OverflowError
        ("klucz_zlozony", "? [a, {b: c}]\n: 1\n"),                   # parser rzuca TypeError
        ("tag_logiczny", "wartosc: !!bool x\n"),
        ("tag_zbioru", "wartosc: !!set x\n"),
        ("tag_liczby", "wartosc: !!int 0b\n"),
        # samotny surogat; `lint`, bo zmieniana komende `test` PATCH by nadpisal
        ("surogat_w_komendzie", r'capabilities: {lint: "\ud800"}' + "\n"),
        ("surogat_w_nazwie", r'capabilities: {"\ud800": ls}' + "\n"),
        ("surogat_w_stosie", r'stack: ["\ud800"]' + "\n"),
    ]],
    *ZLE_STRUKTURY,
])
async def test_plik_z_wartoscia_ktorej_parser_nie_zbuduje_to_422_z_pelnym_komunikatem_i_bez_zapisu(
    swiat, tresc, komunikat,
):
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 422
    assert odp.json() == {"detail": komunikat}
    assert swiat.runner.typy() == ["read_file"]
    assert _tekst(swiat.plik) == tresc


async def test_plik_zagniezdzony_ponad_stos_parsera_to_422_z_pelnym_komunikatem_i_bez_zapisu(swiat):
    tresc = "x: " + "[" * 5000 + "]" * 5000 + "\n"
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 422
    assert odp.json() == {"detail": KOMUNIKAT_ZA_GLEBOKO}
    assert swiat.runner.typy() == ["read_file"]
    assert _tekst(swiat.plik) == tresc


@pytest.mark.parametrize("tresc", [
    "capabilities:\n",
    "capabilities: null\n",
], ids=["klucz_bez_wartosci", "jawny_null"])
async def test_capabilities_bedace_nullem_w_pliku_to_422_z_pelnym_komunikatem_i_bez_zapisu(
    swiat, tresc,
):
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 422
    assert odp.json() == {"detail": KOMUNIKAT_CAPABILITIES_NIE_MAPA}
    assert swiat.runner.typy() == ["read_file"]
    assert _tekst(swiat.plik) == tresc


@pytest.mark.parametrize("tresc", ["", "# sam komentarz bez zadnych kluczy\n"],
                         ids=["pusty_plik", "sam_komentarz"])
async def test_pusty_plik_projektu_albo_sam_komentarz_to_422_z_pelnym_komunikatem_i_bez_zapisu(
    swiat, tresc,
):
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 422
    assert odp.json() == {"detail": KOMUNIKAT_PLIK_NIE_MAPA}
    assert swiat.runner.typy() == ["read_file"]
    assert _tekst(swiat.plik) == tresc


@pytest.mark.parametrize("wynik", [None, [], ["tresc"], "tresc"],
                         ids=["brak_wyniku", "pusta_lista", "lista_napisow", "napis"])
async def test_odpowiedz_odczytu_niebedaca_slownikiem_to_409_z_pelnym_komunikatem_a_nie_500(
    swiat, plik_projektu, wynik,
):
    swiat.runner.wymuszone["read_file"] = {"ok": True, "wynik": wynik}
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 409
    assert odp.json() == {"detail": KOMUNIKAT_ZLY_KSZTALT_TRESCI}
    assert swiat.runner.typy() == ["read_file"]
    assert _tekst(swiat.plik) == PROJECT_YAML


@pytest.mark.parametrize("wynik", [
    {"sciezka": "x"},
    {"sciezka": "x", "tresc": 5, "rozmiar": 1},
    {"sciezka": "x", "tresc": None, "rozmiar": 1},
], ids=["brak_tresci", "tresc_liczba", "tresc_null"])
async def test_slownik_z_trescia_niebedaca_napisem_to_409_z_pelnym_komunikatem(
    swiat, plik_projektu, wynik,
):
    swiat.runner.wymuszone["read_file"] = {"ok": True, "wynik": wynik}
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert odp.status_code == 409
    assert odp.json() == {"detail": KOMUNIKAT_ZLY_KSZTALT_TRESCI}
    assert swiat.runner.typy() == ["read_file"]


# --- HAR-180: ksztalt zapisu YAML (wciecia sekwencji, szerokosc linii) -----------------------

PROJECT_YAML_Z_LISTA_MAP = """\
stack:
  - python
tickets:
  zrodla:
    - nazwa: linear
      ustawienia:
        team: HAR
    - nazwa: jira
capabilities:
  test: pytest -q
"""


async def test_zmiana_capability_zachowuje_wciecia_listy_map_w_innej_sekcji_pliku(swiat):
    _zapisz(swiat.plik, PROJECT_YAML_Z_LISTA_MAP)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    await _patch(swiat, klient, {"lint": "ruff check ."})

    assert _tekst(swiat.plik) == PROJECT_YAML_Z_LISTA_MAP + "  lint: ruff check .\n"
    assert _dane(_tekst(swiat.plik))["tickets"] == {
        "zrodla": [{"nazwa": "linear", "ustawienia": {"team": "HAR"}}, {"nazwa": "jira"}]}


def _tekst_z_komenda(komenda: str) -> str:
    return f"capabilities:\n  test: {komenda}\n"


def test_komenda_dajaca_linie_dokladnie_na_szerokosci_4096_znakow_zostaje_w_jednej_linii():
    from cockpit.services.projekt import zmien_capabilities

    komenda = ("ab " * 2000)[:4087] + "z"
    assert len(f"  test: {komenda}") == 4096
    tekst = _tekst_z_komenda(komenda)

    nowy, _ = zmien_capabilities(tekst, {"lint": "ruff"})

    assert nowy == tekst + "  lint: ruff\n"


def test_komenda_dluzsza_o_znak_niz_szerokosc_4096_jest_zawijana_a_wartosc_zostaje_ta_sama():
    from cockpit.services.projekt import zmien_capabilities

    komenda = ("ab " * 2000)[:4088] + "z"
    assert len(f"  test: {komenda}") == 4097
    tekst = _tekst_z_komenda(komenda)

    nowy, capabilities = zmien_capabilities(tekst, {"lint": "ruff"})

    assert nowy != tekst + "  lint: ruff\n"
    assert capabilities == {"test": komenda, "lint": "ruff"}
    assert _dane(nowy)["capabilities"] == {"test": komenda, "lint": "ruff"}


# --- HAR-180: rownolegle zmiany tego samego projektu nie gubia sie (PostgreSQL) -----------------

FIXTURY_Z_TEST_DOSTEP = (maker_pg,)   # fixture pytest zaimportowana z innego pliku testow


class RunnerPrzeplatany:
    """Podstawka runnera z trescia pliku w pamieci. Pierwszy odczyt zglasza sie i stoi, az test go
    zwolni; kazdy odczyt oddaje tresc z chwili odczytu, a zapis nadpisuje cala tresc."""

    def __init__(self, tresc: str) -> None:
        self.tresc = tresc
        self.odczyty = 0
        self.pierwszy_odczyt = asyncio.Event()
        self.drugi_odczyt = asyncio.Event()
        self.zwolnij = asyncio.Event()

    async def __call__(self, runner_id, typ, dane, timeout_s):
        if typ == "write_file":
            self.tresc = dane["tresc"]
            return {"ok": True, "wynik": {"sciezka": dane["sciezka"], "rozmiar": len(self.tresc)}}
        odczytana = self.tresc
        self.odczyty += 1
        if self.odczyty == 1:
            self.pierwszy_odczyt.set()
            await asyncio.wait_for(self.zwolnij.wait(), LIMIT_S)
        else:
            self.drugi_odczyt.set()
        return {"ok": True, "wynik": {"sciezka": dane["sciezka"], "tresc": odczytana,
                                      "rozmiar": len(odczytana)}}


@pytest.mark.baza
@tylko_postgres
async def test_dwie_rownolegle_zmiany_capabilities_tego_samego_projektu_zostawiaja_w_pliku_obie(
    maker_pg, monkeypatch
):
    # Pierwszy PATCH odczytal plik i stoi przed zapisem. Bez blokady wiersza projektu drugi czyta
    # ten sam oryginal, zapisuje pierwszy, a zapis pierwszego gubi jego zmiane. Z blokada drugi
    # czeka i czyta plik juz ze zmiana pierwszego.
    monkeypatch.setattr(db_session, "SessionLocal", maker_pg)
    runner_atrapa = RunnerPrzeplatany(PROJECT_YAML)
    monkeypatch.setattr(bus, "zapytaj", runner_atrapa)
    wlasciciel, tenant = await zaloz_wlasciciela(maker_pg, "pg-zmiana@example.com")
    runner = await zaloz_runnera(maker_pg, tenant, "laptop-pg", "token-pg")
    async with maker_pg() as s:
        projekt = Project(tenant_id=tenant, runner_id=runner, path="/pg/projekt", name="app")
        s.add(projekt)
        await s.commit()
    bus.mark_runner_connected(runner)
    klient_a = AsyncClient(transport=TransportASGIStrumieniujacy(app), base_url="http://127.0.0.1")
    klient_b = AsyncClient(transport=TransportASGIStrumieniujacy(app), base_url="http://127.0.0.1")
    zadania = []
    try:
        await zaloguj_klienta(klient_a, maker_pg, wlasciciel)
        await zaloguj_klienta(klient_b, maker_pg, wlasciciel)
        zadanie_a = asyncio.create_task(
            klient_a.patch(f"/api/projects/{projekt.id}", json={"capabilities": {"alfa": "make a"}}))
        zadania.append(zadanie_a)
        await asyncio.wait_for(runner_atrapa.pierwszy_odczyt.wait(), LIMIT_S)
        zadanie_b = asyncio.create_task(
            klient_b.patch(f"/api/projects/{projekt.id}", json={"capabilities": {"beta": "make b"}}))
        zadania.append(zadanie_b)
        # drugi PATCH albo dochodzi do odczytu (brak blokady), albo staje na blokadzie wiersza
        koniec = asyncio.get_running_loop().time() + LIMIT_S
        while not runner_atrapa.drugi_odczyt.is_set() and not await _czeka_na_blokade_wiersza(maker_pg):
            assert asyncio.get_running_loop().time() < koniec, "drugi PATCH ani nie czyta, ani nie czeka"
            await asyncio.sleep(0.05)
        runner_atrapa.zwolnij.set()
        odp_a, odp_b = await asyncio.wait_for(asyncio.gather(*zadania), LIMIT_S)
    finally:
        runner_atrapa.zwolnij.set()
        for zadanie in zadania:
            zadanie.cancel()
        await asyncio.gather(*zadania, return_exceptions=True)
        await klient_a.aclose()
        await klient_b.aclose()
        while runner in bus.connected_runner_ids():
            bus.mark_runner_disconnected(runner)
        getattr(bus, "_rozlaczone", {}).pop(runner, None)

    assert (odp_a.status_code, odp_b.status_code) == (200, 200), (odp_a.text, odp_b.text)
    assert _dane(runner_atrapa.tresc)["capabilities"] == {
        "test": "pytest -q", "lint": "ruff check .", "build": "make build",
        "alfa": "make a", "beta": "make b"}   # plik u runnera, nie tylko kody odpowiedzi


# --- HAR-180: blokada wiersza projektu trzymana przez PATCH nie wstrzymuje innych operacji ------

LIMIT_ODPOWIEDZI_S = 5   # operacja bez blokady odpowiada w ulamku sekundy; to margines na wolne CI


@asynccontextmanager
async def _patch_stojacy_u_runnera(maker_pg, monkeypatch, email):
    """PATCH capabilities stoi na odczycie u runnera, czyli trzyma blokade wiersza projektu."""
    monkeypatch.setattr(db_session, "SessionLocal", maker_pg)
    runner_atrapa = RunnerPrzeplatany(PROJECT_YAML)
    monkeypatch.setattr(bus, "zapytaj", runner_atrapa)
    wlasciciel, tenant = await zaloz_wlasciciela(maker_pg, email)
    runner = await zaloz_runnera(maker_pg, tenant, "laptop-pg", "token-pg")
    async with maker_pg() as s:
        projekt = Project(tenant_id=tenant, runner_id=runner, path="/pg/projekt", name="app")
        s.add(projekt)
        await s.commit()
    bus.mark_runner_connected(runner)
    klient_patch = AsyncClient(transport=TransportASGIStrumieniujacy(app), base_url="http://127.0.0.1")
    klient = AsyncClient(transport=TransportASGIStrumieniujacy(app), base_url="http://127.0.0.1")
    zadanie = None
    try:
        await zaloguj_klienta(klient_patch, maker_pg, wlasciciel)
        await zaloguj_klienta(klient, maker_pg, wlasciciel)
        zadanie = asyncio.create_task(klient_patch.patch(
            f"/api/projects/{projekt.id}", json={"capabilities": {"alfa": "make a"}}))
        await asyncio.wait_for(runner_atrapa.pierwszy_odczyt.wait(), LIMIT_S)
        yield SimpleNamespace(klient=klient, projekt=projekt.id, tenant=tenant, patch=zadanie)
    finally:
        runner_atrapa.zwolnij.set()
        if zadanie is not None:
            zadanie.cancel()
            await asyncio.gather(zadanie, return_exceptions=True)
        await klient_patch.aclose()
        await klient.aclose()
        while runner in bus.connected_runner_ids():
            bus.mark_runner_disconnected(runner)
        getattr(bus, "_rozlaczone", {}).pop(runner, None)


@pytest.mark.baza
@tylko_postgres
async def test_odczyt_skilli_projektu_nie_czeka_na_zmiane_capabilities_trwajaca_u_runnera(
    maker_pg, monkeypatch
):
    # Blokada wiersza projektu jest tylko dla zmian capabilities: lista i szczegoly skilli
    # (projekt_zespolu bez blokady) odpowiadaja, gdy PATCH stoi u runnera.
    async with _patch_stojacy_u_runnera(maker_pg, monkeypatch, "pg-odczyt@example.com") as w:
        lista = await asyncio.wait_for(
            w.klient.get("/api/skills", params={"project": w.projekt}), LIMIT_ODPOWIEDZI_S)
        szczegoly = await asyncio.wait_for(
            w.klient.get("/api/skills/nie-ma-takiego", params={"project": w.projekt}),
            LIMIT_ODPOWIEDZI_S)

        assert not w.patch.done()   # PATCH nadal trzyma blokade, a odczyty i tak odpowiedzialy
    assert lista.status_code == 200, lista.text
    assert lista.json()["skille"] == []
    assert (szczegoly.status_code, szczegoly.json()) == (404, {"detail": "skill nieznany"})


@pytest.mark.baza
@tylko_postgres
async def test_start_runu_w_projekcie_nie_czeka_na_zmiane_capabilities_trwajaca_u_runnera(
    maker_pg, monkeypatch
):
    # Run z project_id bierze FOR KEY SHARE na wierszu projektu (klucz obcy); blokada PATCH
    # to FOR NO KEY UPDATE, wiec wstawienie runu przechodzi, choc PATCH jeszcze stoi.
    async with _patch_stojacy_u_runnera(maker_pg, monkeypatch, "pg-run@example.com") as w:
        async with maker_pg() as s:
            await s.execute(text("SET LOCAL lock_timeout = '2s'"))
            run = Run(tenant_id=w.tenant, project_id=w.projekt)
            s.add(run)
            await asyncio.wait_for(s.commit(), LIMIT_ODPOWIEDZI_S)
        assert not w.patch.done()
        async with maker_pg() as s:
            zapisane = (await s.execute(
                select(Run.id).where(Run.project_id == w.projekt))).scalars().all()

    assert zapisane == [run.id]   # wiersz w bazie, nie tylko brak bledu


async def test_projekt_zespolu_bez_jawnej_prosby_nie_blokuje_wiersza():
    # Odczyty (lista i szczegoly skilli) nie biora blokady wiersza projektu; bez tego czekalyby
    # na PATCH capabilities stojacy u runnera. Zapytanie czytamy w dialekcie PostgreSQL.
    from sqlalchemy.dialects import postgresql

    from cockpit.services.projekty import projekt_zespolu

    zapytania = []

    class Sesja:
        async def execute(self, zapytanie):
            zapytania.append(str(zapytanie.compile(dialect=postgresql.dialect())))
            return SimpleNamespace(scalar_one_or_none=lambda: object())

    await projekt_zespolu(Sesja(), "t", "p")
    await projekt_zespolu(Sesja(), "t", "p", blokuj=True)
    assert "FOR" not in zapytania[0]
    assert zapytania[1].rstrip().endswith("FOR NO KEY UPDATE")


# =================================================================================
# HAR-278: odczyt capabilities projektu (`GET /api/projects/{project_id}`)
# =================================================================================

async def _get(swiat, klient, projekt_id=None):
    return await klient.get(f"/api/projects/{projekt_id or swiat.projekt_a}")


async def test_odczyt_capabilities_oddaje_mape_z_pliku_w_kolejnosci_pliku_i_nic_nie_zapisuje(
    swiat, plik_projektu,
):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _get(swiat, klient)

    assert odp.status_code == 200, odp.text
    assert odp.json() == {
        "project_id": swiat.projekt_a,
        "capabilities": {"test": "pytest -q", "lint": "ruff check .", "build": "make build"}}
    assert list(odp.json()["capabilities"]) == ["test", "lint", "build"]   # nie alfabetycznie
    assert swiat.runner.wywolania == [
        (swiat.runner_a, "read_file", {"sciezka": str(swiat.plik)})]
    assert _tekst(swiat.plik) == PROJECT_YAML


@pytest.mark.parametrize("tresc", [None, PROJECT_YAML_BEZ_CAPABILITIES],
                         ids=["brak_pliku", "plik_bez_sekcji_capabilities"])
async def test_projekt_bez_komend_ma_pusta_mape_capabilities_a_plik_nie_powstaje_ani_sie_nie_zmienia(
    swiat, tresc,
):
    if tresc is not None:
        _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _get(swiat, klient)

    assert odp.status_code == 200, odp.text
    assert odp.json() == {"project_id": swiat.projekt_a, "capabilities": {}}
    assert swiat.runner.typy() == ["read_file"]
    assert (_tekst(swiat.plik) if swiat.plik.exists() else None) == tresc


async def test_odczyt_capabilities_pomija_pozycje_z_bledna_komenda_i_oddaje_poprawne(swiat):
    tresc = "capabilities:\n  test: 5\n  lint: ruff check .\n"
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _get(swiat, klient)

    assert odp.status_code == 200, odp.text
    assert odp.json()["capabilities"] == {"lint": "ruff check ."}
    assert _tekst(swiat.plik) == tresc


async def test_katalog_w_miejscu_pliku_projektu_to_blad_a_nie_pusta_mapa(swiat):
    swiat.plik.mkdir()
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _get(swiat, klient)

    assert odp.status_code == 409
    assert odp.json() == {"detail": "sciezka jest katalogiem"}


@pytest.mark.parametrize(("odpowiedz", "kod", "komunikat"), [
    ({"ok": False, "blad": KOMUNIKAT_POZA_ZAKRESEM, "kod": "poza_zakresem"}, 403,
     KOMUNIKAT_POZA_ZAKRESEM),
    ({"ok": False, "blad": "brak uprawnien do pliku lub katalogu", "kod": "brak_uprawnien"}, 409,
     "brak uprawnien do pliku lub katalogu"),
    ({"ok": True, "wynik": {"sciezka": "x"}}, 409,
     "odpowiedz runnera ma zly ksztalt (pole tresc nie jest napisem)"),
], ids=["poza_zakresem", "brak_uprawnien", "zly_ksztalt"])
async def test_odmowa_albo_zla_odpowiedz_runnera_to_blad_odczytu_a_nie_pusta_mapa(
    swiat, plik_projektu, odpowiedz, kod, komunikat,
):
    swiat.runner.wymuszone["read_file"] = odpowiedz
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _get(swiat, klient)

    assert (odp.status_code, odp.json()) == (kod, {"detail": komunikat})


async def test_brak_odpowiedzi_runnera_w_limicie_czasu_przy_odczycie_to_409_a_nie_pusta_mapa(
    swiat, plik_projektu,
):
    swiat.runner.wymuszone["read_file"] = TimeoutError()
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _get(swiat, klient)

    assert odp.status_code == 409
    assert set(odp.json()) == {"detail"}


@pytest.mark.parametrize(("tresc", "komunikat"), [
    ("capabilities: [niezamkniete\n", "niepoprawny YAML (linia 2)"),
    ("capabilities:\n  - test\n", KOMUNIKAT_CAPABILITIES_NIE_MAPA),
    ("", KOMUNIKAT_PLIK_NIE_MAPA),
    ("wartosc: !!bool x\n", KOMUNIKAT_NIEPOPRAWNA_WARTOSC),
    ("wartosc: !!set x\n", KOMUNIKAT_NIEPOPRAWNA_WARTOSC),
    ("wartosc: !!int 0b\n", KOMUNIKAT_NIEPOPRAWNA_WARTOSC),
    ('capabilities:\n  test: "\\ud800"\n', KOMUNIKAT_NIEPOPRAWNA_WARTOSC),
    *ZLE_STRUKTURY,
], ids=["zly_yaml", "capabilities_lista", "pusty_plik",
        "tag_logiczny", "tag_zbioru", "tag_liczby", "komenda_z_polowka_znaku",
        *[p.id for p in ZLE_STRUKTURY]])
async def test_zepsuty_plik_projektu_przy_odczycie_to_422_a_nie_pusta_mapa(swiat, tresc, komunikat):
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _get(swiat, klient)

    assert (odp.status_code, odp.json()) == (422, {"detail": komunikat})
    assert _tekst(swiat.plik) == tresc


KOMUNIKAT_NIE_DA_SIE_ZAPISAC = "nie da sie zapisac pliku projektu: zmien go recznie"

# Poprawne YAML, ktore parser wczytuje, a zapis ruamel sie na nich wywraca (rozne wyjatki).
LICZBY_NIE_DO_ZAPISANIA = pytest.mark.parametrize(
    "liczba", ["+0.e1", "-0e3"], ids=["zero_z_plusem_i_kropka", "ujemne_zero_z_wykladnikiem"])


def _plik_z_liczba(liczba: str) -> str:
    return f"x: {liczba}\ncapabilities:\n  test: pytest -q\n  lint: ruff check .\n"


@LICZBY_NIE_DO_ZAPISANIA
async def test_odczyt_capabilities_dziala_choc_inna_liczba_w_pliku_nie_da_sie_zapisac(swiat, liczba):
    tresc = _plik_z_liczba(liczba)
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _get(swiat, klient)

    assert odp.status_code == 200, odp.text
    assert odp.json()["capabilities"] == {"test": "pytest -q", "lint": "ruff check ."}
    assert _tekst(swiat.plik) == tresc


@LICZBY_NIE_DO_ZAPISANIA
async def test_zmiana_pliku_ktorego_nie_da_sie_zapisac_to_422_z_prosba_o_reczna_zmiane(swiat, liczba):
    tresc = _plik_z_liczba(liczba)
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert (odp.status_code, odp.json()) == (422, {"detail": KOMUNIKAT_NIE_DA_SIE_ZAPISAC})
    assert swiat.runner.typy() == ["read_file"]
    assert _tekst(swiat.plik) == tresc


async def test_zmiana_pliku_z_liczba_z_dodatnim_wykladnikiem_to_422_z_prosba_o_reczna_zmiane(swiat):
    tresc = "stack: +0.e+1\ncapabilities:\n  test: pytest -q\n"
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": "pytest"})

    assert (odp.status_code, odp.json()) == (422, {"detail": KOMUNIKAT_NIE_DA_SIE_ZAPISAC})
    assert swiat.runner.typy() == ["read_file"]
    assert _tekst(swiat.plik) == tresc


async def test_usuniecie_komendy_wspoldzielonej_z_inna_sekcja_to_422_z_prosba_o_reczna_zmiane(swiat):
    tresc = "capabilities: &c {test: ls}\nx: {<<: *c}\n"
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {"test": ""})

    assert (odp.status_code, odp.json()) == (422, {"detail": KOMUNIKAT_NIE_DA_SIE_ZAPISAC})
    assert swiat.runner.typy() == ["read_file"]
    assert _tekst(swiat.plik) == tresc


async def test_odczyt_capabilities_przy_runnerze_projektu_offline_to_blad_offline_bez_pytania_innego(
    swiat, plik_projektu,
):
    bus.mark_runner_disconnected(swiat.runner_a)   # runner_a2 tego samego zespolu zyje
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _get(swiat, klient)

    assert (odp.status_code, odp.json()) == (409, {"detail": KOMUNIKAT_OFFLINE})
    assert swiat.runner.wywolania == []


@pytest.mark.parametrize("projekt", ["projekt_b", "nieznany"])
async def test_odczyt_capabilities_obcego_albo_nieznanego_projektu_to_404_bez_pytania_runnera(
    swiat, projekt,
):
    _zapisz(swiat.plik_b, PROJECT_YAML)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _get(swiat, klient, getattr(swiat, projekt, "nie-ma-takiego"))

    assert (odp.status_code, odp.json()) == (404, {"detail": KOMUNIKAT_PROJEKT_NIEZNANY})
    assert swiat.runner.wywolania == []


async def test_identyfikator_projektu_w_odczycie_capabilities_ma_najwyzej_36_znakow(swiat):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    za_dlugi = await _get(swiat, klient, "p" * 37)
    graniczny = await _get(swiat, klient, "p" * 36)

    assert (za_dlugi.status_code, graniczny.status_code) == (422, 404)


async def test_obserwator_zespolu_widzi_capabilities_projektu(swiat, plik_projektu):
    klient = await swiat.zalogowany(swiat.obserwator_a)

    odp = await _get(swiat, klient)

    assert odp.status_code == 200, odp.text
    assert odp.json()["capabilities"]["test"] == "pytest -q"


async def test_bez_sesji_odczyt_capabilities_daje_401_a_runner_nie_jest_pytany(
    swiat, plik_projektu,
):
    odp = await _get(swiat, swiat.nowy_klient())

    assert odp.status_code == 401
    assert swiat.runner.wywolania == []


@pytest.mark.baza
@tylko_postgres
async def test_odczyt_capabilities_nie_czeka_na_zmiane_capabilities_trwajaca_u_runnera(
    maker_pg, monkeypatch
):
    async with _patch_stojacy_u_runnera(maker_pg, monkeypatch, "pg-cap@example.com") as w:
        odp = await asyncio.wait_for(
            w.klient.get(f"/api/projects/{w.projekt}"), LIMIT_ODPOWIEDZI_S)

        assert not w.patch.done()   # PATCH nadal trzyma blokade, a odczyt i tak odpowiedzial
    assert odp.status_code == 200, odp.text
    assert list(odp.json()["capabilities"]) == ["test", "lint", "build"]


# =================================================================================
# Zapis i usuniecie pliku projektu przez runnera projektu (HAR-181), bez trasy HTTP
# =================================================================================

class _NagrywarkaRunnera:
    """Atrapa `wyslij`: zapisuje, kto i o co zostal zapytany, i odpowiada sukcesem."""

    def __init__(self) -> None:
        self.wywolania: list[tuple] = []

    async def __call__(self, runner_id, typ, dane, timeout_s):
        self.wywolania.append((runner_id, typ, dane))
        return {"ok": True, "wynik": {"sciezka": dane["sciezka"]}}


@pytest.mark.parametrize("runner_projektu", ["runner_a", "runner_a2"])
async def test_zapis_pliku_projektu_wysyla_runnerowi_projektu_write_file_z_trescia_i_tworzeniem_katalogow(
    swiat, runner_projektu,
):
    from cockpit.services import projekty

    runner_id = getattr(swiat, runner_projektu)
    projekt = SimpleNamespace(path="/repo", runner_id=runner_id)
    nagrywarka = _NagrywarkaRunnera()

    async with swiat.maker() as s:
        await projekty.zapisz_plik_projektu(
            s, swiat.tenant_a, projekt, ".cockpit/skills/x/SKILL.md", "tresc\n",
            frozenset({swiat.runner_a, swiat.runner_a2, swiat.runner_b}), nagrywarka)

    assert nagrywarka.wywolania == [(runner_id, "write_file", {
        "sciezka": "/repo/.cockpit/skills/x/SKILL.md", "tresc": "tresc\n",
        "utworz_katalogi": True})]
    assert nagrywarka.wywolania[0][2]["utworz_katalogi"] is True


@pytest.mark.parametrize("runner_projektu", ["runner_a", "runner_a2"])
async def test_usuniecie_pliku_projektu_wysyla_runnerowi_projektu_delete_file_ze_sciezka(
    swiat, runner_projektu,
):
    from cockpit.services import projekty

    runner_id = getattr(swiat, runner_projektu)
    projekt = SimpleNamespace(path="/repo", runner_id=runner_id)
    nagrywarka = _NagrywarkaRunnera()

    async with swiat.maker() as s:
        await projekty.usun_plik_projektu(
            s, swiat.tenant_a, projekt, ".cockpit/skills/x/SKILL.md",
            frozenset({swiat.runner_a, swiat.runner_a2, swiat.runner_b}), nagrywarka)

    assert nagrywarka.wywolania == [(
        runner_id, "delete_file", {"sciezka": "/repo/.cockpit/skills/x/SKILL.md"})]


# =================================================================================
# HAR-286: kokpit nie rozwija `tickets`, a komendy ze scalenia `<<` nie da sie usunac
# =================================================================================

@pytest.mark.parametrize(("tresc", "po_zmianie", "komendy"), [
    ("&r {capabilities: {test: ls}, tickets: {x: *r}}\n",
     "&r {capabilities: {test: pytest}, tickets: {x: *r}}\n", {"test": "ls"}),
    ("--- &r\ntickets: *r\n", "&r\ntickets: *r\ncapabilities:\n  test: pytest\n", {}),
], ids=["odwolanie_w_tickets", "tickets_to_caly_plik"])
async def test_plik_odwolujacy_sie_do_siebie_w_tickets_daje_odczytac_i_zmienic_komendy(
    swiat, tresc, po_zmianie, komendy,
):
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odczyt = await _get(swiat, klient)
    zmiana = await _patch(swiat, klient, {"test": "pytest"})

    assert (odczyt.status_code, odczyt.json().get("capabilities")) == (200, komendy), odczyt.text
    assert zmiana.status_code == 200, zmiana.text
    assert _tekst(swiat.plik) == po_zmianie


async def test_ogromna_liczba_jako_klucz_w_tickets_nie_blokuje_odczytu_ani_zmiany_komend(swiat):
    _zapisz(swiat.plik, "tickets:\n" + _OGROMNY_KLUCZ)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odczyt = await _get(swiat, klient)
    zmiana = await _patch(swiat, klient, {"test": "pytest"})

    assert (odczyt.status_code, odczyt.json().get("capabilities")) == (200, {}), odczyt.text
    assert zmiana.status_code == 200, zmiana.text
    assert _tekst(swiat.plik).endswith("capabilities:\n  test: pytest\n")


LIMIT_PLIKU_Z_ODWOLANIAMI_S = 2   # bez rozwijania to ulamek sekundy; rozwijanie trwa ponad 4 s


@pytest.mark.parametrize("operacja", ["odczyt", "zmiana"])
async def test_komendy_z_pliku_z_ogromnymi_odwolaniami_w_tickets_sa_obslugiwane_od_razu(
    swiat, operacja,
):
    tresc = bomba_odwolan("listy") + "capabilities:\n  test: pytest\n"
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    start = time.monotonic()
    odp = await (_get(swiat, klient) if operacja == "odczyt"
                 else _patch(swiat, klient, {"lint": "ruff"}))
    trwalo = time.monotonic() - start

    assert trwalo < LIMIT_PLIKU_Z_ODWOLANIAMI_S
    assert odp.status_code == 200, odp.text
    dopisane = {} if operacja == "odczyt" else {"lint": "ruff"}
    assert odp.json()["capabilities"] == {"test": "pytest", **dopisane}
    # zapis gubi kotwice ostatniego poziomu, do ktorej nic sie nie odwoluje
    po = tresc if operacja == "odczyt" else tresc.replace("&a6 ", "") + "  lint: ruff\n"
    assert _tekst(swiat.plik) == po


@pytest.mark.parametrize("wlasny_klucz", [False, True], ids=["scalona_pusta", "scalona_z_wlasnym_kluczem"])
@pytest.mark.parametrize("operacja", ["odczyt", "zmiana"])
async def test_komendy_z_pliku_z_rownymi_mapami_ze_scaleniem_w_tickets_sa_obslugiwane_od_razu(
    swiat, operacja, wlasny_klucz,
):
    tresc = bomba_ze_scaleniem(wlasny_klucz)
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    start = time.monotonic()
    odp = await (_get(swiat, klient) if operacja == "odczyt"
                 else _patch(swiat, klient, {"lint": "ruff"}))
    trwalo = time.monotonic() - start

    assert trwalo < LIMIT_PLIKU_Z_ODWOLANIAMI_S
    assert odp.status_code == 200, odp.text
    dopisane = {} if operacja == "odczyt" else {"lint": "ruff"}
    assert odp.json()["capabilities"] == {"test": "pytest", **dopisane}
    po = tresc if operacja == "odczyt" else tresc + "  lint: ruff\n"
    assert _tekst(swiat.plik) == po


async def test_zmiana_komend_nie_rusza_sekcji_tickets_ze_scaleniem(swiat):
    _zapisz(swiat.plik, TICKETS_ZE_SCALENIEM)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odczyt = await _get(swiat, klient)
    zmiana = await _patch(swiat, klient, {"lint": "ruff"})

    assert (odczyt.status_code, odczyt.json().get("capabilities")) == (200, {"test": "pytest"}), odczyt.text
    assert zmiana.status_code == 200, zmiana.text
    assert _tekst(swiat.plik) == TICKETS_ZE_SCALENIEM + "  lint: ruff\n"


@pytest.mark.parametrize("operacja", ["odczyt", "zmiana"])
async def test_powtorzony_klucz_z_ogromnymi_odwolaniami_to_od_razu_422_i_plik_bez_zmian(
    swiat, operacja,
):
    tresc = bomba_z_powtorzonym_kluczem()
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    start = time.monotonic()
    odp = await (_get(swiat, klient) if operacja == "odczyt"
                 else _patch(swiat, klient, {"lint": "ruff"}))
    trwalo = time.monotonic() - start

    assert trwalo < LIMIT_POWTORZONEGO_KLUCZA_S
    assert (odp.status_code, odp.json()) == (422, {"detail": "zduplikowany klucz (linia 10)"})
    assert swiat.runner.typy() == ["read_file"]
    assert _tekst(swiat.plik) == tresc


@pytest.mark.parametrize("operacja", ["odczyt", "zmiana"])
async def test_klucz_zlozony_w_kluczu_zlozonym_to_od_razu_422_i_plik_bez_zmian(swiat, operacja):
    tresc = bomba_z_kluczem_w_kluczu()
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    start = time.monotonic()
    odp = await (_get(swiat, klient) if operacja == "odczyt"
                 else _patch(swiat, klient, {"lint": "ruff"}))
    trwalo = time.monotonic() - start

    assert trwalo < LIMIT_POWTORZONEGO_KLUCZA_S
    assert (odp.status_code, odp.json()) == (422, {"detail": "niepoprawny YAML: niepoprawna wartosc"})
    assert swiat.runner.typy() == ["read_file"]
    assert _tekst(swiat.plik) == tresc


async def test_plaski_klucz_zlozony_w_tickets_nie_blokuje_odczytu_komend(swiat):
    _zapisz(swiat.plik, "tickets:\n  ? [a, b]\n  : 1\ncapabilities:\n  test: pytest\n")
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _get(swiat, klient)

    assert (odp.status_code, odp.json().get("capabilities")) == (200, {"test": "pytest"}), odp.text


@pytest.mark.parametrize(("tresc", "zmiany"), [
    ("baza: &b {lint: ruff}\ncapabilities: {<<: *b, test: pytest}\n", {"lint": ""}),
    ("baza: &b {lint: ruff}\ncapabilities: {<<: [*b], test: pytest}\n", {"lint": None}),
    ("baza: &b {lint: ruff}\ncapabilities: {<<: *b, lint: x}\n", {"lint": ""}),
    ("a: &a {lint: ruff}\nb: &b {<<: *a}\ncapabilities: {<<: *b, test: pytest}\n", {"lint": ""}),
    ("capabilities: &c {test: pytest}\ninne: {<<: *c}\n", {"test": ""}),
    ("baza: &b {lint: ruff}\ncapabilities: {<<: *b, test: pytest}\n",
     {"build": "make", "lint": ""}),
], ids=["ze_scalenia", "ze_scalenia_listy", "wlasna_przeslaniajaca_scalona",
        "ze_scalenia_dwustopniowego", "bedaca_zrodlem_scalenia", "razem_z_dodaniem_innej"])
async def test_usuniecie_komendy_ktora_wrocilaby_ze_scalenia_to_422_i_plik_bez_zmian(
    swiat, tresc, zmiany,
):
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, zmiany)

    assert (odp.status_code, odp.json()) == (422, {"detail": KOMUNIKAT_NIE_DA_SIE_ZAPISAC})
    assert swiat.runner.typy() == ["read_file"]
    assert _tekst(swiat.plik) == tresc


@pytest.mark.parametrize(("nazwa", "po_zmianie", "komendy"), [
    ("test", "baza: &b {lint: ruff}\ncapabilities: {<<: *b}\n", {"lint": "ruff"}),
    ("nieznana", "baza: &b {lint: ruff}\ncapabilities: {<<: *b, test: pytest}\n",
     {"lint": "ruff", "test": "pytest"}),
], ids=["wlasna_komenda", "nieistniejaca_nazwa"])
async def test_usuniecie_komendy_spoza_scalenia_w_pliku_ze_scaleniem_dziala(
    swiat, nazwa, po_zmianie, komendy,
):
    _zapisz(swiat.plik, "baza: &b {lint: ruff}\ncapabilities: {<<: *b, test: pytest}\n")
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await _patch(swiat, klient, {nazwa: ""})

    assert odp.status_code == 200, odp.text
    assert _tekst(swiat.plik) == po_zmianie
    assert (await _get(swiat, klient)).json()["capabilities"] == komendy


async def test_zmiana_po_ktorej_plik_bylby_za_gleboki_do_zapisania_to_422_i_plik_bez_zmian(swiat):
    # plik sie wczytuje, bo kazde odwolanie jest plytkie; po usunieciu `x`, ktore je definiuje,
    # zapis musialby rozpisac caly lancuch naraz pod `z`
    n = sys.getrecursionlimit()
    lancuch = ", ".join(["&a0 [q]"] + [f"&a{i} [*a{i - 1}]" for i in range(1, n)])
    tresc = f"capabilities:\n  x: [{lancuch}]\n  test: pytest\nz: *a{n - 1}\n"
    _zapisz(swiat.plik, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odczyt = await _get(swiat, klient)
    odp = await _patch(swiat, klient, {"x": ""})

    assert odczyt.status_code == 200, odczyt.text
    assert (odp.status_code, odp.json()) == (422, {"detail": KOMUNIKAT_ZA_GLEBOKO})
    assert swiat.runner.typy() == ["read_file", "read_file"]
    assert _tekst(swiat.plik) == tresc
