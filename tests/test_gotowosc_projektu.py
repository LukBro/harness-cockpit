"""HAR-280: lista gotowosci projektu (`POST /api/projects/{project_id}/gotowosc`).

Prawdziwa aplikacja i prawdziwe operacje runnera. Atrapy: program `claude` na PATH i transport
dostawcy ticketow. Swiat wyjsciowy ma kazdy warunek na `tak`; test psuje jedna rzecz i porownuje
cala mape warunek -> stan.
"""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from cockpit.api import bus
from cockpit.db.models import Event, Run, RunStatus
from cockpit.services import gotowosc_projektu
from procesy import czekaj, zapamietaj_proces
from runner import operacje
from runner.tickety import operacje as tickety
from test_projekty_zmiana import LICZBA_NIE_DO_ZAPISANIA, swiat
from test_run_check import komenda, polaczenia_z_baza, swiat_z_komendami, zapisz_projekt

# fixture pytest zaimportowane z innych plikow testow
FIXTURY_Z_INNYCH_PLIKOW = (swiat, swiat_z_komendami, polaczenia_z_baza)
BLEDY_RUNNERA = ("blad_operacji", "nie_znaleziono", "poza_zakresem")


def blad_runnera(kod: str) -> dict:
    return {"ok": False, "blad": "runner padl", "kod": kod}

ZDROWY = {
    "runner_online": "tak", "claude": "tak", "capability:test": "tak",
    "integracja_ticketowa": "tak", "skille": "tak", "hooki": "tak",
}
# tagi, na ktorych parser rzuca KeyError, AttributeError, IndexError i AssertionError
ZLE_TAGI = ("!!bool x", "!!set x", "!!int 0b", "!!omap [{a: 1}, {a: 2}]")
ZLE_TAGI_IDS = ("tag_bool_z_napisem", "tag_zbioru_z_napisem", "liczba_bez_cyfr",
                "lista_uporzadkowana_z_powtorzonym_kluczem")
EMAIL = "ktos@example.com"
ORGANIZACJA = "Tajna Organizacja"
SCIEZKA_W_WYJSCIU = "/home/ktos/.claude/credentials"
# Operacje znane przed HAR-280 (i `run_check`): nowa operacja sprawdzajaca `claude` jest poza lista.
ZNANE_OPERACJE = {
    "ping", "read_file", "list_files", "detect_stack", "katalog_definicji", "ticket_lista",
    "ticket_pobierz", "run_check",
}
LINEAR_PUSTA_LISTA = {"data": {"issues": {
    "nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}


def atrapa_claude(katalog, stdout: str, kod: int = 0) -> None:
    """Program `claude`, ktory zna wylacznie `auth status --json` (bez wywolania modelu)."""
    plik = katalog / "claude"
    plik.write_text(
        f"#!{sys.executable}\nimport sys\n"
        "if sys.argv[1:] != ['auth', 'status', '--json']:\n"
        "    print('nieoczekiwane wywolanie', sys.argv[1:])\n    sys.exit(97)\n"
        f"sys.stdout.write({stdout!r})\nsys.exit({kod})\n", encoding="utf-8")
    plik.chmod(0o755)


def status_claude(logged_in) -> str:
    return json.dumps({"loggedIn": logged_in, "email": EMAIL, "orgName": ORGANIZACJA,
                       "configPath": SCIEZKA_W_WYJSCIU})


def skill(katalog_bazowy, nazwa: str, needs: list[str], zrodlo: str = ".cockpit/skills") -> None:
    katalog = katalog_bazowy / zrodlo / nazwa
    katalog.mkdir(parents=True, exist_ok=True)
    (katalog / "SKILL.md").write_text(
        f"---\nid: {nazwa}\nname: {nazwa}\nrole: author\nneeds: {json.dumps(needs)}\n---\nBrief.\n",
        encoding="utf-8")


async def _run_z_hookiem(
    swiat, *, tenant_id, project_id, kind="hook:PreToolUse", at: datetime | None = None,
) -> None:
    async with swiat.maker() as s:
        run = Run(tenant_id=tenant_id, runner_id=swiat.runner_a, status=RunStatus.to_accept,
                  project_id=project_id)
        s.add(run)
        await s.flush()
        s.add(Event(tenant_id=tenant_id, run_id=run.id, seq=1, kind=kind,
                    at=at or datetime.now(timezone.utc)))
        await s.commit()


@pytest.fixture
async def przed_hookami(swiat_z_komendami, tmp_path, monkeypatch):
    """Zdrowy swiat bez zadnego runu projektu (warunek `hooki` jeszcze niesprawdzony)."""
    swiat = swiat_z_komendami
    programy = tmp_path / "programy"
    programy.mkdir()
    monkeypatch.setenv("PATH", str(programy))   # prawdziwy `claude` z maszyny jest niewidoczny
    atrapa_claude(programy, status_claude(True))

    dostawca = SimpleNamespace(kod=200)
    monkeypatch.setenv("COCKPIT_LINEAR_TOKEN", "lin_api_atrapa")
    monkeypatch.setattr(tickety, "TRANSPORT", httpx.MockTransport(
        lambda zadanie: httpx.Response(dostawca.kod, json=LINEAR_PUSTA_LISTA)))

    def projekt(capabilities: dict | None = None, tickets: bool = True) -> None:
        zapisz_projekt(
            swiat.korzen,
            {"test": komenda(swiat.korzen, "zdana", "print('ok')\n")}
            if capabilities is None else capabilities,
            **({"tickets": {"source": "linear"}} if tickets else {}))

    projekt()
    skill(swiat.korzen, "testuje", ["test"])
    return SimpleNamespace(**vars(swiat), programy=programy, dostawca=dostawca, projekt=projekt)


@pytest.fixture
async def zdrowy(przed_hookami):
    swiat = przed_hookami
    await _run_z_hookiem(swiat, tenant_id=swiat.tenant_a, project_id=swiat.projekt_a)
    return swiat


async def _warunki(swiat) -> dict[str, dict]:
    klient = await swiat.zalogowany(swiat.czlonek_a)
    odp = await klient.post(f"/api/projects/{swiat.projekt_a}/gotowosc")
    assert odp.status_code == 200, odp.text
    assert set(odp.json()) == {"warunki"}
    lista = odp.json()["warunki"]
    warunki = {w["warunek"]: w for w in lista}
    assert len(warunki) == len(lista), f"powtorzony warunek: {lista}"
    for w in lista:
        assert set(w) == {"warunek", "stan", "powod"}
        assert w["stan"] in ("tak", "nie", "nie_sprawdzono")
        assert w["stan"] == "tak" or w["powod"], f"brak powodu: {w}"
        assert w["powod"] != "None", f"powod zgubiony po drodze: {w}"
    return warunki


async def _stany(swiat) -> dict[str, str]:
    return {nazwa: w["stan"] for nazwa, w in (await _warunki(swiat)).items()}


async def test_projekt_ze_wszystkim_na_miejscu_ma_kazdy_warunek_spelniony(zdrowy):
    assert await _stany(zdrowy) == ZDROWY


async def test_lista_gotowosci_nie_trzyma_polaczenia_z_baza_czekajac_na_runnera(
    zdrowy, polaczenia_z_baza,
):
    await _warunki(zdrowy)

    assert polaczenia_z_baza.razem > 0
    assert polaczenia_z_baza.w_trakcie
    assert set(polaczenia_z_baza.w_trakcie) == {0}


# --- runner offline ------------------------------------------------------------------------------

async def test_runner_projektu_offline_to_nie_a_warunki_zalezne_od_niego_sa_niesprawdzone(zdrowy):
    while zdrowy.runner_a in bus.connected_runner_ids():
        bus.mark_runner_disconnected(zdrowy.runner_a)
    assert zdrowy.runner_a2 in bus.connected_runner_ids()   # inny runner zespolu nie zastepuje

    stany = await _stany(zdrowy)

    assert stany.pop("runner_online") == "nie"
    assert stany.pop("hooki") == "tak"   # z bazy, nie od runnera
    assert stany == {"claude": "nie_sprawdzono", "capabilities": "nie_sprawdzono",
                     "integracja_ticketowa": "nie_sprawdzono", "skille": "nie_sprawdzono"}
    assert zdrowy.runner.wywolania == []


# --- claude ---------------------------------------------------------------------------------------

async def test_brak_programu_claude_to_warunek_niespelniony(zdrowy):
    (zdrowy.programy / "claude").unlink()

    assert await _stany(zdrowy) == {**ZDROWY, "claude": "nie"}


async def test_niezalogowany_claude_to_warunek_niespelniony_mimo_kodu_1(zdrowy):
    atrapa_claude(zdrowy.programy, status_claude(False), kod=1)

    assert await _stany(zdrowy) == {**ZDROWY, "claude": "nie"}


@pytest.mark.parametrize(("stdout", "kod"), [
    (status_claude("true"), 0),
    (status_claude(1), 0),
    (status_claude(None), 0),
    ('{"email": "ktos@example.com"}', 0),
    ("", 0),
    ("Logged in as ktos@example.com", 0),
    ("[true]", 0),
    ("error: unknown command 'auth'", 1),
    ("{}", 1),
    (status_claude(True), 1),
], ids=["napis_true", "liczba_1", "null", "brak_pola", "pusto", "tekst", "lista", "stare_cli",
        "pusty_obiekt_z_kodem_1", "zalogowany_ale_z_kodem_1"])
async def test_nieczytelny_stan_logowania_claude_to_warunek_niesprawdzony(zdrowy, stdout, kod):
    atrapa_claude(zdrowy.programy, stdout, kod)

    assert await _stany(zdrowy) == {**ZDROWY, "claude": "nie_sprawdzono"}


async def test_brak_odpowiedzi_o_logowaniu_claude_w_limicie_to_warunek_niesprawdzony(zdrowy):
    async def przed(typ, dane):
        if typ not in ZNANE_OPERACJE:
            raise TimeoutError

    zdrowy.runner.przed = przed

    assert await _stany(zdrowy) == {**ZDROWY, "claude": "nie_sprawdzono"}


@pytest.mark.parametrize("odpowiedz", [
    blad_runnera("nieznana_operacja"), {"ok": True, "wynik": {}}, {"ok": True, "wynik": None},
], ids=["starszy_runner", "pusty_wynik", "brak_wyniku"])
async def test_nieczytelna_odpowiedz_runnera_o_claude_to_warunek_niesprawdzony(zdrowy, odpowiedz):
    async def przed(typ, dane):
        if typ not in ZNANE_OPERACJE:
            zdrowy.runner.wymuszone[typ] = odpowiedz

    zdrowy.runner.przed = przed

    assert await _stany(zdrowy) == {**ZDROWY, "claude": "nie_sprawdzono"}


@pytest.mark.parametrize(("logged_in", "kod"), [(True, 0), (False, 1)], ids=["zalogowany", "nie"])
async def test_ani_runner_ani_kokpit_nie_oddaja_emaila_organizacji_ani_sciezek_z_claude(
    zdrowy, logged_in, kod,
):
    atrapa_claude(zdrowy.programy, status_claude(logged_in), kod)

    warunki = await _warunki(zdrowy)

    od_runnera = json.dumps(zdrowy.runner.odpowiedzi, ensure_ascii=False)
    od_kokpitu = json.dumps(warunki, ensure_ascii=False)
    for tajne in (EMAIL, ORGANIZACJA, SCIEZKA_W_WYJSCIU, str(zdrowy.programy)):
        assert tajne not in od_runnera
        assert tajne not in od_kokpitu


# --- capabilities ---------------------------------------------------------------------------------

async def test_oblana_komenda_to_warunek_niespelniony_tylko_dla_niej(zdrowy):
    zdrowy.projekt({
        "test": komenda(zdrowy.korzen, "zdana", "print('ok')\n"),
        "lint": komenda(zdrowy.korzen, "oblana", "raise SystemExit(1)\n")})

    assert await _stany(zdrowy) == {**ZDROWY, "capability:lint": "nie"}


def zaliczona_od_runnera(**zmiany) -> dict:
    return {"ok": True, "wynik": {
        "stan": "zaliczona", "kod_wyjscia": 0, "wyjscie": "ok\n", "powod": None, **zmiany}}


@pytest.mark.parametrize("odpowiedz", [
    {"ok": True, "wynik": {"stan": "limit_czasu", "kod_wyjscia": None, "wyjscie": "",
                           "powod": "limit czasu"}},
    TimeoutError(),
    *map(blad_runnera, BLEDY_RUNNERA),
    {"ok": True, "wynik": {}},
    {"ok": True, "wynik": {"stan": "zielono"}},
    {"ok": True, "wynik": None},
    zaliczona_od_runnera(kod_wyjscia=1),
    zaliczona_od_runnera(kod_wyjscia=None),
    zaliczona_od_runnera(wyjscie=""),
], ids=["limit_komendy", "limit_zapytania", *BLEDY_RUNNERA, "pusty_wynik", "nieznany_stan",
        "brak_wyniku", "zaliczona_z_kodem_1", "zaliczona_bez_kodu", "zaliczona_bez_wyjscia"])
async def test_komenda_bez_rozstrzygajacego_wyniku_to_warunek_niesprawdzony(zdrowy, odpowiedz):
    zdrowy.runner.wymuszone["run_check"] = odpowiedz

    assert await _stany(zdrowy) == {**ZDROWY, "capability:test": "nie_sprawdzono"}


async def test_komendy_ida_po_jednej_z_limitem_120_s_i_czekaniem_135_s(zdrowy):
    zdrowy.projekt({
        nazwa: komenda(zdrowy.korzen, nazwa, "print('ok')\n") for nazwa in ("test", "lint", "build")})
    w_locie: list[int] = []
    teraz = 0

    async def przed(typ, dane):
        nonlocal teraz
        if typ == "run_check":
            teraz += 1
            w_locie.append(teraz)
            await asyncio.sleep(0.05)
            teraz -= 1

    zdrowy.runner.przed = przed

    stany = await _stany(zdrowy)

    assert {n: s for n, s in stany.items() if n.startswith("capability:")} == {
        "capability:test": "tak", "capability:lint": "tak", "capability:build": "tak"}
    assert w_locie == [1, 1, 1]
    assert [d["limit_s"] for _, t, d in zdrowy.runner.wywolania if t == "run_check"] == [120] * 3
    assert [s for t, s in zdrowy.runner.limity if t == "run_check"] == [135] * 3


async def test_po_wyczerpaniu_budzetu_300_s_kolejne_komendy_sa_niesprawdzone_i_nieuruchomione(
    zdrowy, monkeypatch,
):
    """Zegar przeskakuje o 160 s na komende: po dwoch budzet jest wyczerpany."""
    nazwy = ("a", "b", "c", "d")
    zdrowy.projekt({n: komenda(zdrowy.korzen, n, "print('ok')\n") for n in nazwy})
    przesuniecie = [0.0]
    for zegar in ("monotonic", "perf_counter"):
        prawdziwy = getattr(time, zegar)
        monkeypatch.setattr(time, zegar, lambda p=prawdziwy: p() + przesuniecie[0])

    async def przed(typ, dane):
        if typ == "run_check":
            przesuniecie[0] += 160

    zdrowy.runner.przed = przed

    stany = await _stany(zdrowy)

    assert [stany[f"capability:{n}"] for n in nazwy] == [
        "tak", "tak", "nie_sprawdzono", "nie_sprawdzono"]
    assert zdrowy.runner.typy().count("run_check") == 2


async def test_projekt_bez_komend_ma_jeden_niesprawdzony_warunek_o_komendach(zdrowy):
    zdrowy.projekt({})
    skill(zdrowy.korzen, "testuje", [])

    stany = await _stany(zdrowy)

    oczekiwane = {k: v for k, v in ZDROWY.items() if k != "capability:test"}
    assert stany == {**oczekiwane, "capabilities": "nie_sprawdzono"}
    assert "run_check" not in zdrowy.runner.typy()


@pytest.mark.parametrize("zepsuj", [
    lambda plik: plik.unlink(),
    lambda plik: plik.write_text("capabilities: [\n", encoding="utf-8"),
    *[lambda plik, tag=tag: plik.write_text(
        f"stack: {tag}\ncapabilities:\n  test: 'true'\n", encoding="utf-8") for tag in ZLE_TAGI],
    # sekwencja ucieczki YAML dajaca samotny surogat - w pliku sam ASCII
    *[lambda plik, tresc=tresc: plik.write_text(tresc, encoding="utf-8") for tresc in (
        r'capabilities: {test: "\ud800"}',
        r'capabilities: {"\ud800": ls}',
        r'stack: ["\ud800"]',
    )],
    lambda plik: plik.write_text(
        "stack: +0.e+1\ncapabilities:\n  test: 'true'\n", encoding="utf-8"),
], ids=["brak_pliku", "zly_yaml", *ZLE_TAGI_IDS,
        "surogat_w_komendzie", "surogat_w_nazwie", "surogat_w_stosie",
        "liczba_z_plusem_i_dodatnim_wykladnikiem"])
async def test_brak_albo_zepsuty_project_yaml_to_niesprawdzone_komendy_a_nie_blad_listy(
    zdrowy, zepsuj,
):
    zepsuj(zdrowy.plik)

    stany = await _stany(zdrowy)

    assert stany["capabilities"] == "nie_sprawdzono"
    assert not [n for n in stany if n.startswith("capability:")]
    assert (stany["runner_online"], stany["claude"], stany["hooki"]) == ("tak", "tak", "tak")


# --- integracja ticketowa --------------------------------------------------------------------------

async def test_odmowa_dostawcy_ticketow_to_warunek_niespelniony(zdrowy):
    zdrowy.dostawca.kod = 401

    assert await _stany(zdrowy) == {**ZDROWY, "integracja_ticketowa": "nie"}


async def test_brak_sekcji_tickets_to_warunek_niesprawdzony(zdrowy):
    zdrowy.projekt(tickets=False)

    assert await _stany(zdrowy) == {**ZDROWY, "integracja_ticketowa": "nie_sprawdzono"}


async def test_dostawca_ktory_nie_odpowiada_w_limicie_to_warunek_niesprawdzony(zdrowy):
    zdrowy.runner.wymuszone["ticket_lista"] = TimeoutError()

    assert await _stany(zdrowy) == {**ZDROWY, "integracja_ticketowa": "nie_sprawdzono"}


async def test_sprawdzenie_integracji_ticketowej_tylko_czyta(zdrowy):
    await _warunki(zdrowy)

    assert [t for t in zdrowy.runner.typy() if t.startswith("ticket_")] == ["ticket_lista"]
    assert "write_file" not in zdrowy.runner.typy()


# --- skille ----------------------------------------------------------------------------------------

async def test_skill_wymagajacy_brakujacej_komendy_to_warunek_niespelniony_z_nazwa_skilla(zdrowy):
    skill(zdrowy.korzen, "wdraza", ["deploy"])

    warunki = await _warunki(zdrowy)

    assert {n: w["stan"] for n, w in warunki.items()} == {**ZDROWY, "skille": "nie"}
    assert "wdraza" in warunki["skille"]["powod"]
    assert "testuje" not in warunki["skille"]["powod"]


async def test_skill_z_katalogu_domowego_wymagajacy_brakujacej_komendy_tez_odpada(zdrowy):
    skill(zdrowy.dom, "domowy", ["deploy"])

    assert await _stany(zdrowy) == {**ZDROWY, "skille": "nie"}


@pytest.mark.parametrize(("w_repo", "w_domu", "stan"), [
    ([], ["deploy"], "tak"),
    (["deploy"], [], "nie"),
], ids=["dobry_w_repo", "zly_w_repo"])
async def test_skill_z_repozytorium_przeslania_skill_domowy_o_tym_samym_id(
    zdrowy, w_repo, w_domu, stan,
):
    skill(zdrowy.korzen, "wspolny", w_repo)
    skill(zdrowy.dom, "wspolny", w_domu)

    assert await _stany(zdrowy) == {**ZDROWY, "skille": stan}


async def test_skill_innego_projektu_runnera_nie_wplywa_na_ten_projekt(zdrowy):
    skill(zdrowy.korzen_b, "obcy", ["deploy"])

    assert await _stany(zdrowy) == ZDROWY


async def test_zepsuty_skill_to_warunek_niesprawdzony(zdrowy):
    katalog = zdrowy.korzen / ".cockpit" / "skills" / "zepsuty"
    katalog.mkdir(parents=True)
    (katalog / "SKILL.md").write_text("---\nid: zepsuty\nname: [\n---\n", encoding="utf-8")

    assert await _stany(zdrowy) == {**ZDROWY, "skille": "nie_sprawdzono"}


@pytest.mark.parametrize("zrodlo", [".cockpit/skills", ".claude/skills"])
@pytest.mark.parametrize("tag", ZLE_TAGI, ids=ZLE_TAGI_IDS)
async def test_skill_ze_zlym_tagiem_yaml_w_naglowku_to_skille_niesprawdzone_a_nie_blad_listy(
    zdrowy, zrodlo, tag,
):
    plik = zdrowy.korzen / zrodlo / "zly" / "SKILL.md"
    plik.parent.mkdir(parents=True)
    plik.write_text(
        f"---\nid: zly\nname: zly\nrole: author\nopis: {tag}\n---\nBrief.\n", encoding="utf-8")

    warunki = await _warunki(zdrowy)

    assert {n: w["stan"] for n, w in warunki.items()} == {**ZDROWY, "skille": "nie_sprawdzono"}
    assert "'zly'" in warunki["skille"]["powod"]


@pytest.mark.parametrize("naglowek", [
    "&r {id: zly, name: zly, role: *r}",
    "&r {id: *r, name: zly, role: author}",
    "&r {id: zly, name: zly, role: author, needs: [*r]}",
    "&r {id: zly, name: zly, role: author, tier: *r}",
    f"id: zly\nname: zly\nrole: {LICZBA_NIE_DO_ZAPISANIA}",
    f"id: {LICZBA_NIE_DO_ZAPISANIA}\nname: zly\nrole: author",
    f"id: zly\nname: zly\nrole: author\nneeds: [{LICZBA_NIE_DO_ZAPISANIA}]",
    f"id: zly\nname: zly\nrole: author\nverdict:\n  ? {LICZBA_NIE_DO_ZAPISANIA}\n  : x",
], ids=["rola_wskazuje_na_naglowek", "id_wskazuje_na_naglowek", "wymagania_wskazuja_na_naglowek",
        "tier_wskazuje_na_naglowek", "rola_to_liczba_nie_do_zapisania",
        "id_to_liczba_nie_do_zapisania", "wymaganie_to_liczba_nie_do_zapisania",
        "klucz_werdyktu_to_liczba_nie_do_zapisania"])
async def test_naglowek_skilla_ktorego_nie_da_sie_odczytac_to_skille_niesprawdzone_a_nie_blad_listy(
    zdrowy, naglowek,
):
    plik = zdrowy.korzen / ".cockpit" / "skills" / "zly" / "SKILL.md"
    plik.parent.mkdir(parents=True)
    plik.write_text(f"---\n{naglowek}\n---\nBrief.\n", encoding="utf-8")

    assert await _stany(zdrowy) == {**ZDROWY, "skille": "nie_sprawdzono"}


@pytest.mark.parametrize(("tresc", "warunek"), [
    (f"capabilities:\n  ? {LICZBA_NIE_DO_ZAPISANIA}\n  : ls\n", "capabilities"),
    (f"tickets:\n  source: linear\n  ? {LICZBA_NIE_DO_ZAPISANIA}\n  : x\n",
     "integracja_ticketowa"),
], ids=["nazwa_komendy", "klucz_tickets"])
async def test_klucz_w_project_yaml_nie_do_zapisania_to_warunek_niesprawdzony_a_nie_blad_listy(
    zdrowy, tresc, warunek,
):
    zdrowy.plik.write_text(tresc, encoding="utf-8")

    stany = await _stany(zdrowy)

    assert stany[warunek] == "nie_sprawdzono"
    assert (stany["runner_online"], stany["claude"], stany["hooki"]) == ("tak", "tak", "tak")


@pytest.mark.parametrize("naglowek", [
    r'id: "\ud800"' + "\nrole: author",
    "id: zly\n" + r'role: "\ud800"',
], ids=["id", "rola"])
async def test_skill_z_naglowkiem_nie_do_zapisania_to_skille_niesprawdzone_a_nie_blad_listy(
    zdrowy, naglowek,
):
    plik = zdrowy.korzen / ".cockpit" / "skills" / "zly" / "SKILL.md"
    plik.parent.mkdir(parents=True)
    plik.write_text(f"---\n{naglowek}\nname: zly\n---\nBrief.\n", encoding="utf-8")

    assert await _stany(zdrowy) == {**ZDROWY, "skille": "nie_sprawdzono"}


@pytest.mark.parametrize("odpowiedz", [
    TimeoutError(),
    *map(blad_runnera, BLEDY_RUNNERA),
    {"ok": True, "wynik": {}},
    {"ok": True, "wynik": {"projekty": [{"projekt": "/inny", "skille": [], "workflow": []}]}},
], ids=["limit_czasu", *BLEDY_RUNNERA, "zly_ksztalt", "brak_listy_tego_projektu"])
async def test_brak_listy_skilli_to_warunek_niesprawdzony(zdrowy, odpowiedz):
    zdrowy.runner.wymuszone["katalog_definicji"] = odpowiedz

    assert await _stany(zdrowy) == {**ZDROWY, "skille": "nie_sprawdzono"}


async def test_zwykle_skille_claude_bez_roli_nie_sa_uznane_za_nieczytelne(zdrowy):
    for nazwa, tresc in (("bez-roli", "---\nname: bez-roli\ndescription: x\n---\nBrief.\n"),
                         ("bez-naglowka", "Sam opis.\n")):
        katalog = zdrowy.korzen / ".claude" / "skills" / nazwa
        katalog.mkdir(parents=True)
        (katalog / "SKILL.md").write_text(tresc, encoding="utf-8")

    assert await _stany(zdrowy) == ZDROWY


_NAGLOWEK = b"---\nname: zwykly\ndescription: x\n---\n"   # bez `role`: czytelny nie psuje `skille`
_NIECZYTELNE = {
    "nie_utf8": _NAGLOWEK + b"Brief \xff\n",
    "za_duzy": _NAGLOWEK + b"x" * (600 * 1024),   # domyslny limit odczytu to 512 KB
    "brak_praw": _NAGLOWEK,
    "urwany_naglowek": b"---\nname: zwykly\n",
    "zepsuty_yaml": b"---\nname: [\n---\nBrief.\n",
}


@pytest.mark.parametrize("zrodlo", [".claude/skills", ".agents/skills"])
@pytest.mark.parametrize("wada", list(_NIECZYTELNE))
async def test_nieczytelny_skill_obok_czytelnego_to_warunek_niesprawdzony(zdrowy, zrodlo, wada):
    plik = zdrowy.korzen / zrodlo / "zwykly" / "SKILL.md"
    plik.parent.mkdir(parents=True)
    plik.write_bytes(_NIECZYTELNE[wada])
    if wada == "brak_praw":
        plik.chmod(0)
        if os.access(plik, os.R_OK):
            pytest.skip("root czyta plik bez praw odczytu")

    assert await _stany(zdrowy) == {**ZDROWY, "skille": "nie_sprawdzono"}


@pytest.mark.parametrize(("pole", "stan"), [
    ({"nieczytelny": False}, "tak"),   # kontrola: ten sam ksztalt, plik bez naglowka
    ({}, "nie_sprawdzono"),            # starszy runner nie mowi, dlaczego brak frontmattera
], ids=["bez_naglowka", "starszy_runner"])
async def test_brak_frontmattera_bez_informacji_o_odczycie_to_warunek_niesprawdzony(
    zdrowy, pole, stan,
):
    def wpis(podkatalog, nazwa, frontmatter, **reszta):
        return {"zrodlo": "repo", "podkatalog": podkatalog, "katalog": nazwa,
                "sciezka": f"{podkatalog}/{nazwa}/SKILL.md", "frontmatter": frontmatter, **reszta}

    zdrowy.runner.wymuszone["katalog_definicji"] = {"ok": True, "wynik": {"projekty": [{
        "projekt": str(zdrowy.korzen), "workflow": [], "pominiete_skille": [], "skille": [
            wpis(".cockpit/skills", "testuje",
                 'id: testuje\nname: testuje\nrole: author\nneeds: ["test"]', nieczytelny=False),
            wpis(".claude/skills", "zwykly", None, **pole),
        ]}]}}

    assert await _stany(zdrowy) == {**ZDROWY, "skille": stan}


@pytest.mark.parametrize("bledna", ["", "   ", 5], ids=["pusta", "same_spacje", "liczba"])
async def test_bledny_wpis_komendy_jest_niesprawdzony_a_pozostale_komendy_i_skille_bez_zmian(
    zdrowy, bledna,
):
    zdrowy.projekt({"test": komenda(zdrowy.korzen, "zdana", "print('ok')\n"), "zepsuta": bledna})

    warunki = await _warunki(zdrowy)

    # runner nie wykonuje operacji ticketowych przy zadnym bledzie w project.yaml
    assert {n: w["stan"] for n, w in warunki.items()} == {
        **ZDROWY, "capability:zepsuta": "nie_sprawdzono",
        "integracja_ticketowa": "nie_sprawdzono"}
    assert "project.yaml" in warunki["integracja_ticketowa"]["powod"]
    assert [d["capability"] for _, t, d in zdrowy.runner.wywolania if t == "run_check"] == ["test"]


async def test_projekt_z_samymi_blednymi_komendami_nie_udaje_ze_nie_ma_zadnych(zdrowy):
    zdrowy.projekt({"zepsuta": ""})
    skill(zdrowy.korzen, "testuje", [])

    stany = await _stany(zdrowy)

    assert stany["capability:zepsuta"] == "nie_sprawdzono"
    assert "capabilities" not in stany


async def test_bledna_komenda_o_nazwie_nie_do_zapisania_jest_na_liscie_z_nazwa_zapisana_zastepczo(
    zdrowy,
):
    zdrowy.plik.write_text(r'capabilities: {"\ud800": ""}', encoding="utf-8")

    stany = await _stany(zdrowy)

    assert stany[r"capability:\ud800"] == "nie_sprawdzono"
    assert "capabilities" not in stany


@pytest.mark.parametrize("tresc", [
    r'capabilities: {!!str "\ud800": ""}',
    r'capabilities: {!x "\ud800": ls}',
], ids=["tag_napisu", "tag_wlasny"])
async def test_komenda_o_otagowanej_nazwie_nie_do_zapisania_nie_przewraca_listy(zdrowy, tresc):
    zdrowy.plik.write_text(tresc, encoding="utf-8")

    stany = await _stany(zdrowy)

    assert stany[r"capability:\ud800"] == "nie_sprawdzono"


async def test_klucz_tickets_ktorego_nie_da_sie_zamienic_na_napis_nie_chowa_listy_komend(zdrowy):
    zdrowy.plik.write_text(
        f"tickets:\n  ? {LICZBA_NIE_DO_ZAPISANIA}\n  : x\n"
        'capabilities:\n  test: make test\n  zepsuta: ""\n', encoding="utf-8")
    # runner odrzuca caly taki plik; atrapa pozwala zobaczyc, co z pliku wyczytal sam kokpit
    zdrowy.runner.wymuszone["run_check"] = zaliczona_od_runnera()
    zdrowy.runner.wymuszone["ticket_lista"] = {"ok": True, "wynik": []}

    assert await _stany(zdrowy) == {**ZDROWY, "capability:zepsuta": "nie_sprawdzono"}


# --- odpornosc: blad jednego zapytania nie przewraca listy ------------------------------------------

@pytest.mark.parametrize("kod", ["nie_znaleziono", "poza_zakresem"])
async def test_odmowa_runnera_przy_tickecie_nie_przewraca_listy(zdrowy, kod):
    zdrowy.runner.wymuszone["ticket_lista"] = blad_runnera(kod)

    stany = await _stany(zdrowy)

    assert stany.pop("integracja_ticketowa") != "tak"
    assert stany == {k: v for k, v in ZDROWY.items() if k != "integracja_ticketowa"}


@pytest.mark.parametrize("odpowiedz", [
    TimeoutError(), blad_runnera("blad_operacji"), blad_runnera("poza_zakresem"),
], ids=["limit_czasu", "blad_operacji", "poza_zakresem"])
async def test_nieodczytany_project_yaml_to_niesprawdzone_komendy_a_nie_blad_listy(
    zdrowy, odpowiedz,
):
    zdrowy.runner.wymuszone["read_file"] = odpowiedz

    stany = await _stany(zdrowy)

    assert stany["capabilities"] == "nie_sprawdzono"
    assert (stany["runner_online"], stany["claude"], stany["hooki"]) == ("tak", "tak", "tak")


async def test_rozlaczenie_runnera_w_trakcie_sprawdzania_nie_przewraca_listy(zdrowy):
    async def przed(typ, dane):
        if typ == "run_check":
            while zdrowy.runner_a in bus.connected_runner_ids():
                bus.mark_runner_disconnected(zdrowy.runner_a)

    zdrowy.runner.przed = przed

    stany = await _stany(zdrowy)

    assert stany["hooki"] == "tak"


# --- hooki -----------------------------------------------------------------------------------------

async def test_projekt_bez_zdarzen_hookow_ma_hooki_niesprawdzone_a_nie_niespelnione(przed_hookami):
    assert await _stany(przed_hookami) == {**ZDROWY, "hooki": "nie_sprawdzono"}


@pytest.mark.parametrize(("zespol", "projekt", "kind"), [
    ("tenant_a", "projekt_a2", "hook:PreToolUse"),
    ("tenant_b", "projekt_a", "hook:PreToolUse"),
    ("tenant_a", "projekt_a", "output"),
    ("tenant_a", None, "hook:PreToolUse"),
], ids=["inny_projekt", "inny_zespol", "zdarzenie_nie_z_hooka", "run_bez_projektu"])
async def test_cudze_albo_inne_zdarzenia_nie_dowodza_dzialania_hookow(
    przed_hookami, zespol, projekt, kind,
):
    swiat = przed_hookami
    await _run_z_hookiem(
        swiat, tenant_id=getattr(swiat, zespol),
        project_id=getattr(swiat, projekt) if projekt else None, kind=kind)

    assert await _stany(swiat) == {**ZDROWY, "hooki": "nie_sprawdzono"}


# --- rework: skill poza zakresem runnera -----------------------------------------------------------

def skill_dowiazany_poza_zakres(
    swiat, katalog_bazowy, nazwa: str, zrodlo: str = ".cockpit/skills",
) -> None:
    """Poprawny skill w katalogu spoza zakresu runnera, podlaczony dowiazaniem jak z dotfiles."""
    dotfiles = swiat.korzen.parent / "dotfiles"
    skill(dotfiles, nazwa, ["deploy"], zrodlo=".")
    (katalog_bazowy / zrodlo).mkdir(parents=True, exist_ok=True)
    (katalog_bazowy / zrodlo / nazwa).symlink_to(dotfiles / nazwa, target_is_directory=True)


def _pominiete_od_runnera(swiat) -> list:
    wynik = dict(swiat.runner.odpowiedzi)["katalog_definicji"]["wynik"]
    wpis = next(p for p in wynik["projekty"] if p["projekt"] == str(swiat.korzen))
    return wpis["pominiete_skille"]


@pytest.mark.parametrize("gdzie", ["korzen", "dom"], ids=["w_repozytorium", "w_katalogu_domowym"])
async def test_skill_ktorego_runner_nie_moze_przeczytac_bo_lezy_poza_zakresem_to_skille_niesprawdzone(
    zdrowy, gdzie,
):
    skill_dowiazany_poza_zakres(zdrowy, getattr(zdrowy, gdzie), "wdraza")

    warunki = await _warunki(zdrowy)

    assert {n: w["stan"] for n, w in warunki.items()} == {**ZDROWY, "skille": "nie_sprawdzono"}
    assert "wdraza" in warunki["skille"]["powod"]


async def test_runner_podaje_posortowane_nazwy_pominietych_skilli_z_repozytorium_i_domu(zdrowy):
    skill_dowiazany_poza_zakres(zdrowy, zdrowy.korzen, "gamma")
    skill_dowiazany_poza_zakres(zdrowy, zdrowy.korzen, "alfa", zrodlo=".claude/skills")
    skill_dowiazany_poza_zakres(zdrowy, zdrowy.dom, "beta")

    await _warunki(zdrowy)

    assert _pominiete_od_runnera(zdrowy) == ["alfa", "beta", "gamma"]


async def test_katalog_bez_pliku_skilla_nie_jest_liczony_jako_pominiety_skill(zdrowy):
    (zdrowy.korzen / ".cockpit" / "skills" / "notatki").mkdir()

    assert await _stany(zdrowy) == ZDROWY
    assert _pominiete_od_runnera(zdrowy) == []


@pytest.mark.parametrize(("pole", "stan"), [
    ({"pominiete_skille": []}, "tak"),
    ({}, "nie_sprawdzono"),
    ({"pominiete_skille": None}, "nie_sprawdzono"),
    ({"pominiete_skille": ""}, "nie_sprawdzono"),
    ({"pominiete_skille": [5]}, "nie_sprawdzono"),
], ids=["nic_nie_pominieto", "starszy_runner", "null", "napis", "nazwa_nie_jest_napisem"])
async def test_bez_czytelnej_listy_pominietych_skilli_warunek_o_skillach_jest_niesprawdzony(
    zdrowy, pole, stan,
):
    zdrowy.runner.wymuszone["katalog_definicji"] = {"ok": True, "wynik": {"projekty": [{
        "projekt": str(zdrowy.korzen), "workflow": [], **pole, "skille": [{
            "zrodlo": "repo", "podkatalog": ".cockpit/skills", "katalog": "testuje",
            "sciezka": ".cockpit/skills/testuje/SKILL.md", "nieczytelny": False,
            "frontmatter": 'id: testuje\nname: testuje\nrole: author\nneeds: ["test"]'}]}]}}

    assert await _stany(zdrowy) == {**ZDROWY, "skille": stan}


async def test_wiszace_dowiazanie_poza_zakres_nie_jest_liczone_jako_pominiety_skill(zdrowy):
    katalog = zdrowy.korzen / ".cockpit" / "skills" / "wiszacy"
    katalog.mkdir()
    (katalog / "SKILL.md").symlink_to(zdrowy.korzen.parent / "nie-ma" / "SKILL.md")

    assert await _stany(zdrowy) == ZDROWY
    assert _pominiete_od_runnera(zdrowy) == []


async def test_katalog_o_nazwie_pliku_skilla_nie_jest_liczony_jako_pominiety_skill(zdrowy):
    (zdrowy.korzen / ".cockpit" / "skills" / "notatki" / "SKILL.md").mkdir(parents=True)

    assert await _stany(zdrowy) == ZDROWY
    assert _pominiete_od_runnera(zdrowy) == []


# --- rework: data dowodu dzialania hookow ----------------------------------------------------------

def _dzien(miesiac: int) -> datetime:
    return datetime(2026, miesiac, 15, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize("miesiace", [(1, 3), (3, 1)], ids=["starszy_zapisany_pierwszy",
                                                            "nowszy_zapisany_pierwszy"])
async def test_dzialajace_hooki_podaja_date_najnowszego_zdarzenia_hooka_tego_projektu(
    przed_hookami, miesiace,
):
    swiat = przed_hookami
    for miesiac in miesiace:
        await _run_z_hookiem(
            swiat, tenant_id=swiat.tenant_a, project_id=swiat.projekt_a, at=_dzien(miesiac))
    # nowsze od nich, ale nie dowodza hookow tego projektu
    for zespol, projekt, kind, miesiac in (
        ("tenant_a", "projekt_a", "output", 5),
        ("tenant_a", "projekt_a2", "hook:PreToolUse", 6),
        ("tenant_b", "projekt_a", "hook:PreToolUse", 7),
    ):
        await _run_z_hookiem(
            swiat, tenant_id=getattr(swiat, zespol), project_id=getattr(swiat, projekt),
            kind=kind, at=_dzien(miesiac))

    hooki = (await _warunki(swiat))["hooki"]

    assert hooki["stan"] == "tak"
    assert "2026-03-15" in hooki["powod"]
    for inna in ("2026-01-15", "2026-05-15", "2026-06-15", "2026-07-15"):
        assert inna not in hooki["powod"]


# --- rework: claude, ktorego stanu nie da sie ustalic ----------------------------------------------

def _claude_od_runnera(swiat) -> tuple:
    odp = dict(swiat.runner.odpowiedzi)["stan_claude"]
    return odp["ok"], odp.get("wynik")


NIEZNANY_STAN_CLAUDE = (True, {"zainstalowany": True, "zalogowany": None})


async def test_claude_ktorego_nie_da_sie_uruchomic_to_warunek_niesprawdzony(zdrowy):
    program = zdrowy.programy / "claude"
    program.write_text("#!/nie/ma/takiego-interpretera\n", encoding="utf-8")   # prawo wykonania zostaje

    assert await _stany(zdrowy) == {**ZDROWY, "claude": "nie_sprawdzono"}
    assert _claude_od_runnera(zdrowy) == NIEZNANY_STAN_CLAUDE


async def test_claude_ktory_nie_konczy_sie_w_limicie_to_warunek_niesprawdzony_mimo_wypisanego_stanu(
    zdrowy, monkeypatch,
):
    monkeypatch.setattr(operacje, "LIMIT_STANU_CLAUDE_S", 2.0)
    plik_pid = zdrowy.programy / "claude.pid"
    # `false`, bo przerwany proces ma kod inny niz 0, przy ktorym `true` i tak byloby „nieznane”
    (zdrowy.programy / "claude").write_text(
        f"#!/bin/sh\necho $$ > {shlex.quote(str(plik_pid))}\n"
        f"echo {shlex.quote(status_claude(False))}\nexec /bin/sleep 60\n", encoding="utf-8")

    try:
        stany = await czekaj(_stany(zdrowy), 30, "lista gotowosci przy wiszacym claude")
    finally:
        if plik_pid.exists():
            zapamietaj_proces(int(plik_pid.read_text()))   # sprzatanie, gdyby przezyl

    assert stany == {**ZDROWY, "claude": "nie_sprawdzono"}
    assert _claude_od_runnera(zdrowy) == NIEZNANY_STAN_CLAUDE


# --- rework: integracja ticketowa i budzet komend --------------------------------------------------

@pytest.mark.parametrize("kod", ["brak_tokenu", "token_odrzucony", "nie_znaleziono", "blad_dostawcy"])
async def test_kazda_odmowa_integracji_ticketowej_to_warunek_niespelniony(zdrowy, kod):
    zdrowy.runner.wymuszone["ticket_lista"] = blad_runnera(kod)

    assert await _stany(zdrowy) == {**ZDROWY, "integracja_ticketowa": "nie"}


async def test_ostatnia_komenda_dostaje_tylko_tyle_czasu_ile_zostalo_z_budzetu(zdrowy, monkeypatch):
    zdrowy.projekt({n: komenda(zdrowy.korzen, n, "print('ok')\n") for n in ("a", "b")})
    zegar = [1000.0]
    monkeypatch.setattr(gotowosc_projektu, "time", SimpleNamespace(monotonic=lambda: zegar[0]))

    async def przed(typ, dane):
        if typ == "run_check" and dane["capability"] == "a":
            zegar[0] += 200

    zdrowy.runner.przed = przed

    stany = await _stany(zdrowy)

    assert [d["limit_s"] for _, t, d in zdrowy.runner.wywolania if t == "run_check"] == [120, 100]
    assert [s for t, s in zdrowy.runner.limity if t == "run_check"] == [135, 115]
    assert stany["capability:b"] == "tak"


# --- HAR-304: do kogo i z czym idzie pytanie ------------------------------------------------------

async def test_wszystkie_pytania_listy_gotowosci_ida_do_runnera_projektu_ze_swoim_limitem(zdrowy):
    await _warunki(zdrowy)

    wywolania = zdrowy.runner.wywolania
    assert {t for _, t, _ in wywolania} == {
        "stan_claude", "read_file", "run_check", "ticket_lista", "katalog_definicji"}
    assert {r for r, _, _ in wywolania} == {zdrowy.runner_a}
    assert [s for t, s in zdrowy.runner.limity if t == "stan_claude"] == [25]
    assert [d for _, t, d in wywolania if t == "ticket_lista"] == [
        {"projekt": str(zdrowy.korzen), "filtr": None}]


@pytest.mark.parametrize(("wynik", "stan"), [
    ([{"id": "A-1", "tytul": "t", "stan": "todo"}], "tak"),
    ([{}], "nie_sprawdzono"),
    ({}, "nie_sprawdzono"),
], ids=["lista_ticketow", "ticket_bez_pol", "nie_lista"])
async def test_integracja_ticketowa_dziala_tylko_gdy_runner_oddal_czytelna_liste_ticketow(
    zdrowy, wynik, stan,
):
    zdrowy.runner.wymuszone["ticket_lista"] = {"ok": True, "wynik": wynik}

    assert await _stany(zdrowy) == {**ZDROWY, "integracja_ticketowa": stan}


async def test_projekt_bez_zadnego_skilla_ma_skille_niesprawdzone(zdrowy):
    (zdrowy.korzen / ".cockpit" / "skills" / "testuje" / "SKILL.md").unlink()

    assert await _stany(zdrowy) == {**ZDROWY, "skille": "nie_sprawdzono"}


@pytest.mark.parametrize("tresc", [
    "Sam opis.\n", "---\nid: kulawy\nname: kulawy\n---\nBrief.\n",
], ids=["bez_naglowka", "bez_roli"])
async def test_skill_kokpitu_bez_naglowka_albo_roli_obok_poprawnego_to_skille_niesprawdzone(
    zdrowy, tresc,
):
    plik = zdrowy.korzen / ".cockpit" / "skills" / "kulawy" / "SKILL.md"
    plik.parent.mkdir(parents=True)
    plik.write_text(tresc, encoding="utf-8")

    assert await _stany(zdrowy) == {**ZDROWY, "skille": "nie_sprawdzono"}


async def test_zwykly_plik_bez_naglowka_nie_konczy_sprawdzania_dalszych_skilli(zdrowy):
    def wpis(nazwa, frontmatter):
        return {"zrodlo": "repo", "podkatalog": ".claude/skills", "katalog": nazwa,
                "sciezka": f".claude/skills/{nazwa}/SKILL.md", "frontmatter": frontmatter,
                "nieczytelny": False}

    zdrowy.runner.wymuszone["katalog_definicji"] = {"ok": True, "wynik": {"projekty": [{
        "projekt": str(zdrowy.korzen), "workflow": [], "pominiete_skille": [], "skille": [
            wpis("zwykly", None),
            wpis("wdraza", "id: wdraza\nname: wdraza\nrole: author\nneeds: [deploy]"),
        ]}]}}

    assert await _stany(zdrowy) == {**ZDROWY, "skille": "nie"}


# --- HAR-304: wynik komendy i budzet ---------------------------------------------------------------

async def test_komenda_przerwana_limitem_czasu_podaje_powod_od_runnera(zdrowy):
    zdrowy.runner.wymuszone["run_check"] = zaliczona_od_runnera(
        stan="limit_czasu", kod_wyjscia=None, wyjscie="", powod="przerwana po 120 s")

    assert (await _warunki(zdrowy))["capability:test"]["powod"] == "przerwana po 120 s"


async def test_niezaliczona_komenda_bez_powodu_jest_niesprawdzona(zdrowy):
    zdrowy.runner.wymuszone["run_check"] = zaliczona_od_runnera(
        stan="niezaliczona", kod_wyjscia=1, powod="")

    assert await _stany(zdrowy) == {**ZDROWY, "capability:test": "nie_sprawdzono"}


@pytest.mark.parametrize(("uplynelo", "druga", "uruchomien"), [
    (300, "nie_sprawdzono", 1), (299, "tak", 2),
], ids=["budzet_wyczerpany_co_do_sekundy", "zostala_sekunda"])
async def test_druga_komenda_startuje_dopoki_zostal_jakikolwiek_czas_z_budzetu(
    zdrowy, monkeypatch, uplynelo, druga, uruchomien,
):
    zdrowy.projekt({n: "true" for n in ("a", "b")})
    zdrowy.runner.wymuszone["run_check"] = zaliczona_od_runnera()
    zegar = [1000.0]
    monkeypatch.setattr(gotowosc_projektu, "time", SimpleNamespace(monotonic=lambda: zegar[0]))

    async def przed(typ, dane):
        if typ == "run_check" and dane["capability"] == "a":
            zegar[0] += uplynelo

    zdrowy.runner.przed = przed

    assert (await _stany(zdrowy))["capability:b"] == druga
    assert zdrowy.runner.typy().count("run_check") == uruchomien


async def test_blad_sprawdzenia_jednej_komendy_nie_przerywa_sprawdzania_nastepnych(zdrowy):
    zdrowy.projekt({n: "true" for n in ("a", "b")})

    async def przed(typ, dane):
        if typ == "run_check":
            zdrowy.runner.wymuszone["run_check"] = (
                blad_runnera("blad_operacji") if dane["capability"] == "a"
                else zaliczona_od_runnera())

    zdrowy.runner.przed = przed

    stany = await _stany(zdrowy)

    assert (stany["capability:a"], stany["capability:b"]) == ("nie_sprawdzono", "tak")


async def test_nieczytelna_odpowiedz_na_odczyt_project_yaml_to_niesprawdzone_komendy(zdrowy):
    zdrowy.runner.wymuszone["read_file"] = {"ok": True, "wynik": None}

    stany = await _stany(zdrowy)

    # bez listy komend nie da sie tez ocenic skilli
    assert (stany["capabilities"], stany["skille"]) == ("nie_sprawdzono", "nie_sprawdzono")


# --- HAR-304: hooki a zespol -----------------------------------------------------------------------

@pytest.mark.parametrize(("zespol_runu", "zespol_zdarzenia"), [
    ("tenant_a", "tenant_b"), ("tenant_b", "tenant_a"),
], ids=["obce_zdarzenie_w_naszym_runie", "nasze_zdarzenie_w_obcym_runie"])
async def test_hooki_dowodzi_tylko_zdarzenie_i_run_tego_samego_zespolu(
    przed_hookami, zespol_runu, zespol_zdarzenia,
):
    swiat = przed_hookami
    async with swiat.maker() as s:
        run = Run(tenant_id=getattr(swiat, zespol_runu), runner_id=swiat.runner_a,
                  status=RunStatus.to_accept, project_id=swiat.projekt_a)
        s.add(run)
        await s.flush()
        s.add(Event(tenant_id=getattr(swiat, zespol_zdarzenia), run_id=run.id, seq=1,
                    kind="hook:PreToolUse", at=datetime.now(timezone.utc)))
        await s.commit()

    assert await _stany(swiat) == {**ZDROWY, "hooki": "nie_sprawdzono"}
