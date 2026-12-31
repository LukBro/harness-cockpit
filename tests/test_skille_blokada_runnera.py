"""HAR-195 (blad z HAR-181): zapis i usuniecie skilla nie moga blokowac odpowiedzi wlasnego runnera.

Kazda odpowiedz runnera (`POST /api/runners/odpowiedzi`) najpierw uwierzytelnia token, czyli robi
UPDATE wiersza Runner. Zapis skilla czeka na te odpowiedz we wlasnej transakcji, wiec jesli trzyma
na tym wierszu blokade kolidujaca z UPDATE, obie strony stoja do limitu czasu runnera. Dlatego
szyna `bus` i trasa odpowiedzi sa tu PRAWDZIWE (bez podmiany `bus.zapytaj`), a runner to petla,
ktora bierze polecenia z kolejki i wykonuje prawdziwe operacje na plikach w katalogu testu.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from transport_asgi import TransportASGIStrumieniujacy

from cockpit.api import bus
from cockpit.api.app import app
from cockpit.db import session as db_session
from cockpit.db.models import Definicja, Project
from cockpit.settings import settings
from runner import operacje
from sesja_testowa import zaloguj_klienta, zaloz_runnera, zaloz_wlasciciela
from test_dostep import maker_pg, tylko_postgres
from test_skille_api import _skill

FIXTURY_Z_INNYCH_TESTOW = (maker_pg,)

PODKATALOG = ".cockpit/skills"
TOKEN = "token-blokada"
LIMIT_RUNNERA_S = 20   # tyle kokpit czeka na odpowiedz runnera
LIMIT_S = 8            # kazde czekanie testu jest krotsze niz limit odpowiedzi runnera
LIMIT_PETLI_S = 14     # dluzej niz LIMIT_S, zeby diagnoza zdazyla zobaczyc zablokowany UPDATE


async def _runner(runner_id: str, klient: AsyncClient, kody: list[int]) -> None:
    """Petla runnera: polecenie z szyny, operacja na dysku, odpowiedz prawdziwa trasa HTTP."""
    while True:
        polecenie = await asyncio.wait_for(bus.runner_queue(runner_id).get(), LIMIT_PETLI_S)
        odpowiedz = await asyncio.wait_for(operacje.wykonaj(polecenie), LIMIT_S)
        odp = await asyncio.wait_for(klient.post(
            "/api/runners/odpowiedzi", json=odpowiedz,
            headers={"Authorization": f"Bearer {TOKEN}"}), LIMIT_PETLI_S)
        kody.append(odp.status_code)


async def _zablokowane_zapytania(maker) -> list[str]:
    async with maker() as s:
        return list((await s.execute(text(
            "SELECT query FROM pg_stat_activity "
            "WHERE wait_event_type = 'Lock' AND datname = current_database()"))).scalars().all())


async def _w_limicie(maker, zadanie: asyncio.Task, petla: asyncio.Task, co: str):
    gotowe, _ = await asyncio.wait({zadanie, petla}, timeout=LIMIT_S,
                                   return_when=asyncio.FIRST_COMPLETED)
    if petla in gotowe:
        petla.result()   # runner padl: to blad testu, nie blokada
    if zadanie not in gotowe:
        czekaja = await asyncio.wait_for(_zablokowane_zapytania(maker), LIMIT_S)
        pytest.fail(f"{co} nie skonczyl sie w {LIMIT_S} s; zapytania czekajace na blokade: {czekaja}")
    return zadanie.result()


async def _nazwy_w_katalogu(maker, tenant_id, runner_id, projekt: str) -> list[str]:
    async with maker() as s:
        return list((await s.execute(select(Definicja.nazwa).where(
            Definicja.tenant_id == tenant_id, Definicja.runner_id == runner_id,
            Definicja.projekt == projekt, Definicja.rodzaj == "skill",
            Definicja.klucz == "x"))).scalars().all())


@pytest.mark.baza
@tylko_postgres
@pytest.mark.parametrize("zakres", ["project", "global"])
@pytest.mark.parametrize("akcja", ["zapis", "usuniecie"])
async def test_skill_zmienia_sie_na_dysku_i_w_katalogu_gdy_runner_odpowiada_wlasnym_tokenem(
    maker_pg, tmp_path, monkeypatch, akcja, zakres,
):
    baza = tmp_path.resolve()
    korzen, dom = baza / "projekt", baza / "dom"
    (korzen / ".cockpit").mkdir(parents=True)
    dom.mkdir()
    konfig = baza / "runner.json"
    konfig.write_text(json.dumps({"projekty": [str(korzen)]}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(dom))
    monkeypatch.setenv("COCKPIT_RUNNER_CONFIG", str(konfig))
    monkeypatch.delenv("COCKPIT_MAX_READ_KB", raising=False)
    monkeypatch.setattr(settings, "runner_zapytanie_timeout_s", LIMIT_RUNNERA_S)
    monkeypatch.setattr(db_session, "SessionLocal", maker_pg)
    plik = _skill(dom if zakres == "global" else korzen, PODKATALOG, "x", name="Przed")

    wlasciciel, tenant = await zaloz_wlasciciela(maker_pg, "pg-blokada@example.com")
    runner = await zaloz_runnera(maker_pg, tenant, "laptop-blokada", TOKEN)
    async with maker_pg() as s:
        projekt = Project(tenant_id=tenant, runner_id=runner, path=str(korzen), name="app")
        s.add(projekt)
        await s.commit()
    bus.mark_runner_connected(runner)
    klient = AsyncClient(transport=TransportASGIStrumieniujacy(app), base_url="http://127.0.0.1")
    klient_runnera = AsyncClient(
        transport=TransportASGIStrumieniujacy(app), base_url="http://127.0.0.1")
    kody: list[int] = []
    zadania = []
    try:
        petla = asyncio.create_task(_runner(runner, klient_runnera, kody))
        zadania.append(petla)
        await zaloguj_klienta(klient, maker_pg, wlasciciel)

        async def wywolaj(co, zadanie_http):
            zadanie = asyncio.create_task(zadanie_http)
            zadania.insert(0, zadanie)   # anulowane przed petla: zwalnia blokade, na ktorej stoi
            return await _w_limicie(maker_pg, zadanie, petla, co)

        odp = await wywolaj("odswiezenie katalogu", klient.post("/api/katalog/odswiez"))
        assert odp.status_code == 200, odp.text
        assert await _nazwy_w_katalogu(maker_pg, tenant, runner, str(korzen)) == ["Przed"]

        if akcja == "zapis":
            odp = await wywolaj("zapis skilla", klient.put(
                "/api/skills/x", params={"project": projekt.id},
                json={"scope": zakres, "frontmatter": "id: x\nname: Po\nrole: author\n",
                      "brief": "Nowy.\n"}))
            assert odp.status_code == 200, odp.text
            assert plik.read_bytes() == b"---\nid: x\nname: Po\nrole: author\n---\nNowy.\n"
            assert await _nazwy_w_katalogu(maker_pg, tenant, runner, str(korzen)) == ["Po"]
        else:
            odp = await wywolaj("usuniecie skilla", klient.delete(
                "/api/skills/x", params={"project": projekt.id, "scope": zakres}))
            assert odp.status_code == 204, odp.text
            assert not plik.exists()
            assert await _nazwy_w_katalogu(maker_pg, tenant, runner, str(korzen)) == []
        assert kody and set(kody) == {204}, kody
    finally:
        for zadanie in zadania:
            zadanie.cancel()
            await asyncio.wait({zadanie}, timeout=LIMIT_S)
        await klient.aclose()
        await klient_runnera.aclose()
        while runner in bus.connected_runner_ids():
            bus.mark_runner_disconnected(runner)
        getattr(bus, "_rozlaczone", {}).pop(runner, None)
        getattr(bus, "_runner_queues", {}).pop(runner, None)
