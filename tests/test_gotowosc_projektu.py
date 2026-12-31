"""HAR-280: lista gotowosci projektu (`POST /api/projects/{project_id}/gotowosc`).

Prawdziwa aplikacja i prawdziwe operacje runnera. Atrapy: program `claude` na PATH i transport
dostawcy ticketow. Swiat wyjsciowy ma kazdy warunek na `tak`; test psuje jedna rzecz i porownuje
cala mape warunek -> stan.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from types import SimpleNamespace

import httpx
import pytest

from cockpit.api import bus
from cockpit.db.models import Event, Run, RunStatus
from runner.tickety import operacje as tickety
from test_projekty_zmiana import swiat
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


async def _run_z_hookiem(swiat, *, tenant_id, project_id, kind="hook:PreToolUse") -> None:
    async with swiat.maker() as s:
        run = Run(tenant_id=tenant_id, runner_id=swiat.runner_a, status=RunStatus.to_accept,
                  project_id=project_id)
        s.add(run)
        await s.flush()
        s.add(Event(tenant_id=tenant_id, run_id=run.id, seq=1, kind=kind))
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
], ids=["napis_true", "liczba_1", "null", "brak_pola", "pusto", "tekst", "lista", "stare_cli",
        "pusty_obiekt_z_kodem_1"])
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


@pytest.mark.parametrize("odpowiedz", [
    {"ok": True, "wynik": {"stan": "limit_czasu", "kod_wyjscia": None, "wyjscie": "",
                           "powod": "limit czasu"}},
    TimeoutError(),
    *map(blad_runnera, BLEDY_RUNNERA),
    {"ok": True, "wynik": {}},
    {"ok": True, "wynik": {"stan": "zielono"}},
    {"ok": True, "wynik": None},
], ids=["limit_komendy", "limit_zapytania", *BLEDY_RUNNERA, "pusty_wynik", "nieznany_stan",
        "brak_wyniku"])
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
], ids=["brak_pliku", "zly_yaml"])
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
        "projekt": str(zdrowy.korzen), "workflow": [], "skille": [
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
