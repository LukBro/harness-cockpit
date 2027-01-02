"""HAR-218: powiadomienia, gdy run czeka na decyzje - licznik w aplikacji i e-mail.

Kontrakt testow: run zaklada `POST /api/runs`, zdarzenia wysyla runner (`POST /api/events`), poczte
wykonuje jeden przebieg `powiadomienia.wyslij_oczekujace`. Prawdziwy SMTP nigdy (atrapa z test_poczta).
Skutki czytamy z bazy, z atrapy i z `GET /api/powiadomienia`.

Modul `cockpit.services.powiadomienia` importujemy w funkcjach, zeby brak implementacji oblewal
kazdy test osobno, a nie zbieranie pliku.
"""
from __future__ import annotations

import asyncio
import os
import smtplib
import sqlite3
import threading
import time
import uuid
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from cockpit.api import app as app_mod
from cockpit.api import bus
from cockpit.db import session as db_session
from cockpit.db.models import (
    Base, Membership, Powiadomienie, RolaWZespole, Run, Runner, RunStatus, Tenant,
)
from cockpit.services import poczta
from cockpit.services import runs as uslugi
from cockpit.services.errors import BladPoczty, NieZnaleziono
from cockpit.services.sesje import na_utc
from cockpit.settings import settings
from sesja_testowa import zaloguj_klienta, zaloz_czlonka, zaloz_runnera, zaloz_wlasciciela
from test_poczta import atrapa_smtp, poczta_skonfigurowana
from test_projekty_zmiana import swiat as swiat_projektow
from test_skille_api import _klient_z_katalogiem
from test_workflowy_api import WF_POPRAWNY, _skille_testowe, _zapisz_wf_na_dysku

FIXTURY_Z_INNYCH_TESTOW = (atrapa_smtp, poczta_skonfigurowana, swiat_projektow)

URL_PG = os.environ.get("COCKPIT_TEST_DATABASE_URL", "")
ADRES = "https://kokpit.example.test"
WORKFLOW = "wydanie"
TICKET = "HAR-218"
BRAMKA = "wdrozenie"
RODZAJE = ("approval", "do_odbioru", "przerwany", "nieudany")
DOMYSLNE = {
    "zdarzenia": {"approval": True, "do_odbioru": False, "przerwany": True, "nieudany": False},
    "email": True,
    "cisza": None,
}
NOC = {"od": "22:00", "do": "07:00", "strefa": "Europe/Warsaw"}


def _o(godzina: int, minuta: int = 0) -> datetime:
    """Chwila w UTC w styczniu (Warszawa = UTC+1), zawsze w przyszlosci wzgledem zapisu rekordu."""
    return datetime(2030, 1, 15, godzina, minuta, tzinfo=timezone.utc)


# --- swiat ------------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _szyna_i_adres(monkeypatch):
    monkeypatch.setattr(settings, "adres_publiczny", ADRES)
    przed = set(bus._runner_queues)
    yield
    for runner_id in set(bus._runner_queues) - przed:
        bus._runner_queues.pop(runner_id, None)


async def _zbuduj_swiat(url: str, monkeypatch):
    engine = create_async_engine(url)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_session, "engine", engine)
    monkeypatch.setattr(db_session, "SessionLocal", maker)
    async with engine.begin() as conn:
        if url.startswith("postgresql"):
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
        await conn.run_sync(Base.metadata.create_all)

    wlasciciel_b, tenant_b = await zaloz_wlasciciela(maker, "b@example.com", nazwa_zespolu="Piekarnia")
    wlasciciel, tenant = await zaloz_wlasciciela(maker, "a@example.com", nazwa_zespolu="Browarek")
    czlonek = await zaloz_czlonka(maker, tenant, RolaWZespole.member, "czlonek@example.com")
    obserwator = await zaloz_czlonka(maker, tenant, RolaWZespole.viewer, "obs@example.com")
    runner_a = await zaloz_runnera(maker, tenant, "runner-a", "token-a")
    runner_b = await zaloz_runnera(maker, tenant_b, "runner-b", "token-b")
    for rid in (runner_a, runner_b):
        bus.mark_runner_connected(rid)
    klienci: list[AsyncClient] = []

    def klient_bez_sesji() -> AsyncClient:
        k = AsyncClient(transport=ASGITransport(app=app_mod.app), base_url="http://127.0.0.1")
        klienci.append(k)
        return k

    async def klient(user) -> AsyncClient:
        k = klient_bez_sesji()
        await zaloguj_klienta(k, maker, user)
        return k

    swiat = SimpleNamespace(
        maker=maker, tenant=tenant, tenant_b=tenant_b, wlasciciel=wlasciciel, czlonek=czlonek,
        obserwator=obserwator, wlasciciel_b=wlasciciel_b, runner_a=runner_a, runner_b=runner_b,
        tokeny={tenant: "token-a", tenant_b: "token-b"}, klient=klient,
        klient_bez_sesji=klient_bez_sesji,
    )

    async def zamknij():
        for k in klienci:
            await k.aclose()
        for rid in (runner_a, runner_b):
            while rid in bus.connected_runner_ids():
                bus.mark_runner_disconnected(rid)
            bus._rozlaczone.pop(rid, None)
        if url.startswith("postgresql"):
            # e2e i testy migracji zakladaja schemat bez tabel spoza Alembica
            async with engine.begin() as conn:
                await conn.execute(text("DROP SCHEMA public CASCADE"))
                await conn.execute(text("CREATE SCHEMA public"))
        await engine.dispose()

    return swiat, zamknij


@pytest.fixture
async def swiat(tmp_path, monkeypatch):
    s, zamknij = await _zbuduj_swiat(f"sqlite+aiosqlite:///{tmp_path / 'powiadomienia.db'}", monkeypatch)
    s.plik_bazy = tmp_path / "powiadomienia.db"
    yield s
    await zamknij()


@pytest.fixture
async def swiat_pg(monkeypatch):
    if not URL_PG.startswith("postgresql"):
        pytest.skip("test wymaga PostgreSQL: ustaw COCKPIT_TEST_DATABASE_URL")
    s, zamknij = await _zbuduj_swiat(URL_PG, monkeypatch)
    yield s
    await zamknij()


# --- pomocnicy --------------------------------------------------------------------------------


async def _start(klient, workflow: str = WORKFLOW, ticket: str = TICKET) -> str:
    odp = await klient.post("/api/runs", json={"workflow": workflow, "ticket_id": ticket})
    assert odp.status_code == 200, odp.text
    return odp.json()["run_id"]


async def _zdarzenie(klient, token: str, run_id: str, step_id: str, kind: str) -> None:
    odp = await klient.post(
        "/api/events", headers={"Authorization": f"Bearer {token}"},
        json={"run_id": run_id, "event_id": str(uuid.uuid4()), "step_id": step_id,
              "agent_id": step_id, "kind": kind})
    assert odp.status_code == 200, odp.text


async def _na_bramce(swiat, klient, workflow: str = WORKFLOW, ticket: str = TICKET) -> str:
    run_id = await _start(klient, workflow, ticket)
    await _zdarzenie(klient, "token-a", run_id, BRAMKA, "step_waiting")
    assert await _status(swiat, run_id) == RunStatus.waiting
    return run_id


async def _status(swiat, run_id: str) -> RunStatus:
    async with swiat.maker() as s:
        return (await s.execute(select(Run.status).where(Run.id == run_id))).scalar_one()


async def _rekordy(swiat) -> list[tuple[str, str]]:
    """(rodzaj, run_id) wszystkich rekordow w bazie, takze cudzych."""
    async with swiat.maker() as s:
        return sorted(tuple(w) for w in (await s.execute(
            text("SELECT rodzaj, run_id FROM powiadomienie"))).all())


async def _moje(klient) -> dict:
    odp = await klient.get("/api/powiadomienia")
    assert odp.status_code == 200, odp.text
    return odp.json()


async def _ustaw(klient, *, email: bool = True, cisza: dict | None = None, **zdarzenia: bool) -> None:
    cialo = {"zdarzenia": {**DOMYSLNE["zdarzenia"], **zdarzenia}, "email": email, "cisza": cisza}
    odp = await klient.put("/api/powiadomienia/ustawienia", json=cialo)
    assert odp.status_code == 200, odp.text


async def _poczta(swiat, teraz: datetime | None = None) -> int:
    from cockpit.services import powiadomienia

    async with swiat.maker() as s:
        return await asyncio.wait_for(powiadomienia.wyslij_oczekujace(s, teraz), timeout=10)


def _adresaci(atrapa) -> list[str]:
    return sorted(w["To"] for w in atrapa.wiadomosci)


def _calosc(wiadomosc) -> str:
    return f"{wiadomosc['Subject']}\n{wiadomosc.get_content()}"


# =============================================================================================
# 1. Rekord powiadomienia (kryterium 7aaedd08)
# =============================================================================================


async def test_run_z_piecioma_krokami_i_jedna_bramka_daje_dokladnie_jedno_powiadomienie(swiat):
    klient = await swiat.klient(swiat.wlasciciel)
    run_id = await _start(klient)
    for krok in ("plan", "testy"):
        await _zdarzenie(klient, "token-a", run_id, krok, "step_started")
        await _zdarzenie(klient, "token-a", run_id, krok, "step_finished")
    await _zdarzenie(klient, "token-a", run_id, BRAMKA, "step_waiting")
    odp = await klient.post(f"/api/runs/{run_id}/decision", json={"decyzja": "approve"})
    assert odp.status_code == 200, odp.text
    for krok in (BRAMKA, "przeglad", "raport"):
        await _zdarzenie(klient, "token-a", run_id, krok, "step_started")
        await _zdarzenie(klient, "token-a", run_id, krok, "step_finished")
    await _zdarzenie(klient, "token-a", run_id, "koniec", "run_finished")

    assert await _status(swiat, run_id) == RunStatus.to_accept
    assert await _rekordy(swiat) == [("approval", run_id)]
    moje = await _moje(klient)
    assert moje["nieprzeczytane"] == 1
    (p,) = moje["powiadomienia"]
    assert (p["rodzaj"], p["run_id"], p["step_id"], p["workflow"], p["ticket"], p["przeczytane_at"]) == (
        "approval", run_id, BRAMKA, WORKFLOW, TICKET, None)
    assert p["id"] and p["utworzone_at"]


async def test_run_uruchomiony_z_workflow_projektu_powiadamia_czlowieka_ktory_go_uruchomil(
    swiat_projektow, monkeypatch,
):
    async def bez_wysylki(runner_id, polecenie):
        return None

    monkeypatch.setattr(bus, "send_to_runner", bez_wysylki)
    _skille_testowe(swiat_projektow)
    _zapisz_wf_na_dysku(swiat_projektow, "ok", WF_POPRAWNY)
    klient = await _klient_z_katalogiem(swiat_projektow, swiat_projektow.czlonek_a)
    async with swiat_projektow.maker() as s:
        projekt = (await s.execute(text("SELECT id FROM project WHERE runner_id = :r"),
                                   {"r": swiat_projektow.runner_a})).scalar_one()

    odp = await klient.post("/api/workflows/ok/run", params={"project": projekt})
    assert odp.status_code == 200, odp.text
    run_id = odp.json()["run_id"]
    await _zdarzenie(klient, "token-a", run_id, BRAMKA, "step_waiting")

    (p,) = (await _moje(klient))["powiadomienia"]
    assert (p["run_id"], p["workflow"], p["ticket"]) == (run_id, "ok", None)


async def test_druga_bramka_tego_samego_runu_nie_daje_drugiego_powiadomienia_a_zdarzenie_jest_przyjete(
    swiat,
):
    klient = await swiat.klient(swiat.wlasciciel)
    run_id = await _na_bramce(swiat, klient)
    odp = await klient.post(f"/api/runs/{run_id}/decision", json={"decyzja": "approve"})
    assert odp.status_code == 200, odp.text
    await _zdarzenie(klient, "token-a", run_id, BRAMKA, "step_started")

    await _zdarzenie(klient, "token-a", run_id, "publikacja", "step_waiting")   # 200 mimo duplikatu

    assert await _status(swiat, run_id) == RunStatus.waiting
    async with swiat.maker() as s:
        czekania = (await s.execute(text(
            "SELECT count(*) FROM event WHERE run_id = :r AND kind = 'step_waiting'"),
            {"r": run_id})).scalar_one()
    assert czekania == 2
    assert await _rekordy(swiat) == [("approval", run_id)]


async def test_baza_nie_przyjmuje_drugiego_powiadomienia_o_tym_samym_runie_i_rodzaju(swiat):
    klient = await swiat.klient(swiat.wlasciciel)
    await _na_bramce(swiat, klient)

    async with swiat.maker() as s:
        wiersz = dict((await s.execute(text("SELECT * FROM powiadomienie"))).mappings().one())
        wiersz["id"] = str(uuid.uuid4())
        with pytest.raises(IntegrityError):
            await s.execute(text(
                f"INSERT INTO powiadomienie ({', '.join(wiersz)}) "
                f"VALUES ({', '.join(':' + k for k in wiersz)})"), wiersz)


ZAKONCZENIA = {
    "do_odbioru": [("a", "step_started"), ("a", "step_finished"), ("koniec", "run_finished")],
    "nieudany": [("a", "step_started"), ("a", "step_failed"), ("koniec", "run_finished")],
    "przerwany": [("a", "step_started"), ("a", "step_aborted")],
}


@pytest.mark.parametrize("rodzaj", list(ZAKONCZENIA))
async def test_wlaczone_zdarzenie_konca_runu_daje_powiadomienie_swojego_rodzaju(swiat, rodzaj):
    klient = await swiat.klient(swiat.wlasciciel)
    await _ustaw(klient, **{rodzaj: True})
    run_id = await _start(klient)

    for krok, kind in ZAKONCZENIA[rodzaj]:
        await _zdarzenie(klient, "token-a", run_id, krok, kind)

    assert await _rekordy(swiat) == [(rodzaj, run_id)]


@pytest.mark.parametrize(("rodzaj", "powstaje"), [
    ("do_odbioru", False), ("nieudany", False), ("przerwany", True)])
async def test_bez_wlasnych_ustawien_powiadamia_tylko_bramka_i_przerwanie(swiat, rodzaj, powstaje):
    klient = await swiat.klient(swiat.wlasciciel)
    run_id = await _start(klient)

    for krok, kind in ZAKONCZENIA[rodzaj]:
        await _zdarzenie(klient, "token-a", run_id, krok, kind)

    assert await _rekordy(swiat) == ([(rodzaj, run_id)] if powstaje else [])


async def test_wylaczone_zdarzenie_bramki_nie_tworzy_powiadomienia(swiat):
    klient = await swiat.klient(swiat.wlasciciel)
    await _ustaw(klient, approval=False)

    await _na_bramce(swiat, klient)

    assert await _rekordy(swiat) == []


async def test_ponowione_zakonczenie_runu_bez_zmiany_stanu_nie_tworzy_powiadomienia(swiat):
    klient = await swiat.klient(swiat.wlasciciel)
    run_id = await _start(klient)
    for krok, kind in ZAKONCZENIA["do_odbioru"]:
        await _zdarzenie(klient, "token-a", run_id, krok, kind)
    await _ustaw(klient, do_odbioru=True)

    await _zdarzenie(klient, "token-a", run_id, "koniec", "run_finished")

    assert await _rekordy(swiat) == []


async def test_anulowanie_wlasnego_runu_nie_tworzy_powiadomienia(swiat):
    klient = await swiat.klient(swiat.wlasciciel)
    await _ustaw(klient, do_odbioru=True, nieudany=True)
    run_id = await _na_bramce(swiat, klient)

    odp = await klient.post(f"/api/runs/{run_id}/cancel")

    assert odp.status_code == 200, odp.text
    assert await _status(swiat, run_id) == RunStatus.aborted
    assert await _rekordy(swiat) == [("approval", run_id)]     # tylko to z bramki


async def test_anulowanie_cudzego_runu_powiadamia_o_przerwaniu_tego_kto_go_uruchomil(swiat):
    uruchamiajacy = await swiat.klient(swiat.czlonek)
    kolega = await swiat.klient(swiat.wlasciciel)
    run_id = await _start(uruchamiajacy)

    odp = await kolega.post(f"/api/runs/{run_id}/cancel")

    assert odp.status_code == 200, odp.text
    assert await _status(swiat, run_id) == RunStatus.aborted
    assert await _rekordy(swiat) == [("przerwany", run_id)]
    assert [p["rodzaj"] for p in (await _moje(uruchamiajacy))["powiadomienia"]] == ["przerwany"]
    assert (await _moje(kolega))["powiadomienia"] == []


async def test_odrzucone_anulowanie_zakonczonego_cudzego_runu_nie_tworzy_powiadomienia(swiat):
    uruchamiajacy = await swiat.klient(swiat.czlonek)
    run_id = await _start(uruchamiajacy)
    for krok, kind in ZAKONCZENIA["do_odbioru"]:
        await _zdarzenie(uruchamiajacy, "token-a", run_id, krok, kind)

    odp = await (await swiat.klient(swiat.wlasciciel)).post(f"/api/runs/{run_id}/cancel")

    assert odp.status_code == 409, odp.text
    assert await _rekordy(swiat) == []


async def test_odrzucenie_na_bramce_nie_tworzy_powiadomienia(swiat):
    klient = await swiat.klient(swiat.wlasciciel)
    await _ustaw(klient, do_odbioru=True, nieudany=True)
    run_id = await _na_bramce(swiat, klient)

    odp = await klient.post(f"/api/runs/{run_id}/decision", json={"decyzja": "reject", "powod": "nie"})

    assert odp.status_code == 200, odp.text
    assert await _status(swiat, run_id) == RunStatus.rejected
    assert await _rekordy(swiat) == [("approval", run_id)]


async def test_run_bez_uruchamiajacego_czlowieka_nie_tworzy_powiadomienia(swiat):
    klient = await swiat.klient(swiat.wlasciciel)
    async with swiat.maker() as s:
        bezpanski = Run(tenant_id=swiat.tenant, runner_id=swiat.runner_a, status=RunStatus.running)
        s.add(bezpanski)
        await s.commit()
    await _zdarzenie(klient, "token-a", bezpanski.id, BRAMKA, "step_waiting")
    moj = await _na_bramce(swiat, klient)       # kontrola: zwykly run powiadamia

    assert await _rekordy(swiat) == [("approval", moj)]


async def test_wyjscie_runnera_offline_powiadamia_tylko_o_runie_ktory_wtedy_przerwano(swiat):
    klient = await swiat.klient(swiat.wlasciciel)
    zakonczony = await _start(klient, ticket="T-1")
    for krok, kind in ZAKONCZENIA["do_odbioru"]:
        await _zdarzenie(klient, "token-a", zakonczony, krok, kind)
    trwajacy = await _start(klient, ticket="T-2")
    async with swiat.maker() as s:
        await s.execute(update(Runner).where(Runner.id == swiat.runner_a).values(
            last_seen_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        await s.commit()

    assert await app_mod.sprawdz_runnery_offline() == [trwajacy]

    assert await _rekordy(swiat) == [("przerwany", trwajacy)]


async def test_run_ktory_skonczyl_sie_tuz_przed_przerwaniem_offline_nie_daje_powiadomienia(
    swiat, monkeypatch,
):
    klient = await swiat.klient(swiat.wlasciciel)
    wyscig = await _start(klient, ticket="T-1")
    przerwany = await _start(klient, ticket="T-2")

    def offline_i_run_konczy_sie_obok(runner, polaczone, teraz=None):
        # miedzy odczytem listy a zapisem przerwania inna sesja konczy pierwszy run
        with sqlite3.connect(swiat.plik_bazy, timeout=5) as obok:
            obok.execute("UPDATE run SET status = 'to_accept' WHERE id = ?", (wyscig,))
        return False

    monkeypatch.setattr(uslugi, "runner_online", offline_i_run_konczy_sie_obok)

    async with swiat.maker() as s:
        assert await uslugi.przerwij_runy_offline(s, datetime.now(timezone.utc), set()) == [przerwany]

    assert await _rekordy(swiat) == [("przerwany", przerwany)]


# =============================================================================================
# 2. E-mail (kryterium 2bdf5bee)
# =============================================================================================


async def test_list_idzie_w_przebiegu_w_tle_a_nie_w_trakcie_przyjmowania_zdarzenia(
    swiat, poczta_skonfigurowana, atrapa_smtp,
):
    klient = await swiat.klient(swiat.czlonek)

    run_id = await _na_bramce(swiat, klient)

    assert atrapa_smtp.liczba_polaczen == 0
    assert await _poczta(swiat) == 1
    (list_,) = atrapa_smtp.wiadomosci
    assert list_["To"] == "czlonek@example.com"       # uruchamiajacy, nie wlasciciel zespolu
    for czesc in (str(list_["Subject"]), list_.get_content()):
        assert WORKFLOW in czesc and TICKET in czesc, czesc
    assert f"{ADRES}/?zespol={swiat.tenant}&run={run_id}&step_id={BRAMKA}" in list_.get_content()
    assert "Browarek" in list_.get_content()
    assert await _poczta(swiat) == 0                  # wyslanego nie ponawiamy
    assert len(atrapa_smtp.wiadomosci) == 1


async def test_bez_adresu_publicznego_list_wychodzi_bez_linku(
    swiat, poczta_skonfigurowana, atrapa_smtp, monkeypatch,
):
    monkeypatch.setattr(settings, "adres_publiczny", None)
    await _na_bramce(swiat, await swiat.klient(swiat.wlasciciel))

    assert await _poczta(swiat) == 1

    (list_,) = atrapa_smtp.wiadomosci
    tresc = list_.get_content()
    assert "run=" not in tresc and "zespol=" not in tresc
    assert "://" not in tresc and "None" not in tresc
    assert "Browarek" in tresc                       # bez linku tylko nazwa mowi, gdzie szukac
    assert WORKFLOW in _calosc(list_) and TICKET in _calosc(list_)


async def test_po_wylaczeniu_e_maila_kolejna_bramka_nie_wysyla_listu_a_licznik_nadal_rosnie(
    swiat, poczta_skonfigurowana, atrapa_smtp,
):
    klient = await swiat.klient(swiat.wlasciciel)
    await _na_bramce(swiat, klient, ticket="T-1")
    assert await _poczta(swiat) == 1
    await _ustaw(klient, email=False)

    await _na_bramce(swiat, klient, ticket="T-2")

    assert await _poczta(swiat) == 0
    assert len(atrapa_smtp.wiadomosci) == 1
    assert (await _moje(klient))["nieprzeczytane"] == 2
    await _ustaw(klient, email=True)
    assert await _poczta(swiat) == 0                  # bez zaleglej paczki
    assert len(atrapa_smtp.wiadomosci) == 1


async def test_powiadomienie_z_czasu_bez_skonfigurowanej_poczty_nie_wychodzi_po_jej_wlaczeniu(
    swiat, poczta_skonfigurowana, atrapa_smtp, monkeypatch,
):
    host = settings.smtp_host
    monkeypatch.setattr(settings, "smtp_host", None)
    klient = await swiat.klient(swiat.wlasciciel)
    await _na_bramce(swiat, klient)
    assert await _poczta(swiat) == 0
    monkeypatch.setattr(settings, "smtp_host", host)

    assert await _poczta(swiat) == 0

    assert atrapa_smtp.liczba_polaczen == 0
    assert (await _moje(klient))["nieprzeczytane"] == 1


def _wpisy_w_dzienniku(caplog) -> list[tuple[str, str]]:
    return [(r.levelname, r.getMessage()) for r in caplog.records
            if r.name == "cockpit.services.powiadomienia"]


async def test_nieudana_wysylka_jest_ponawiana_w_nastepnym_przebiegu(
    swiat, poczta_skonfigurowana, atrapa_smtp, caplog,
):
    await _na_bramce(swiat, await swiat.klient(swiat.wlasciciel))
    atrapa_smtp.rzuc["wysylka"] = smtplib.SMTPException("chwilowa awaria")
    assert await _poczta(swiat) == 0
    assert _wpisy_w_dzienniku(caplog) == [
        ("WARNING", "powiadomienie nie wyslane: serwer poczty odrzucił wysyłkę listu")]
    (wpis,) = [r for r in caplog.records if r.name == "cockpit.services.powiadomienia"]
    assert isinstance(wpis.args[0], BladPoczty)
    async with swiat.maker() as s:
        assert (await s.execute(text("SELECT wyslane_at FROM powiadomienie"))).scalar_one() is None
    del atrapa_smtp.rzuc["wysylka"]

    assert await _poczta(swiat) == 1

    assert _adresaci(atrapa_smtp) == ["a@example.com"]


@pytest.mark.parametrize("zepsuty", ["a@example.com", "czlonek@example.com"])
async def test_blad_u_jednego_adresata_nie_zatrzymuje_listow_do_pozostalych(
    swiat, poczta_skonfigurowana, atrapa_smtp, monkeypatch, zepsuty,
):
    await _na_bramce(swiat, await swiat.klient(swiat.wlasciciel), ticket="T-1")
    await _na_bramce(swiat, await swiat.klient(swiat.czlonek), ticket="T-2")
    zdrowy = ({"a@example.com", "czlonek@example.com"} - {zepsuty}).pop()
    atrapa = poczta.smtplib.SMTP

    class OdrzucaJednego(atrapa):
        def send_message(self, wiadomosc, from_addr=None, to_addrs=None, *a, **k):
            if to_addrs == [zepsuty]:
                raise smtplib.SMTPException("zla skrzynka")
            return super().send_message(wiadomosc, from_addr, to_addrs, *a, **k)

    monkeypatch.setattr(poczta.smtplib, "SMTP", OdrzucaJednego)
    assert await _poczta(swiat) == 1
    assert _adresaci(atrapa_smtp) == [zdrowy]
    monkeypatch.setattr(poczta.smtplib, "SMTP", atrapa)

    assert await _poczta(swiat) == 1

    assert _adresaci(atrapa_smtp) == ["a@example.com", "czlonek@example.com"]


async def test_ticket_ze_znakiem_nowej_linii_nie_zatrzymuje_listow_do_pozostalych(
    swiat, poczta_skonfigurowana, atrapa_smtp,
):
    await _na_bramce(swiat, await swiat.klient(swiat.wlasciciel), ticket="T-1\nX")
    await _na_bramce(swiat, await swiat.klient(swiat.czlonek), ticket="T-2")

    await _poczta(swiat)

    assert _adresaci(atrapa_smtp) == ["a@example.com", "czlonek@example.com"]


async def test_nazwa_zespolu_ze_znakiem_nowej_linii_stoi_w_liscie_w_jednej_linii(
    swiat, poczta_skonfigurowana, atrapa_smtp,
):
    async with swiat.maker() as s:
        await s.execute(update(Tenant).where(Tenant.id == swiat.tenant).values(name="Bro\nwarek"))
        await s.commit()
    await _na_bramce(swiat, await swiat.klient(swiat.wlasciciel))

    assert await _poczta(swiat) == 1

    assert "Bro warek" in atrapa_smtp.wiadomosci[0].get_content()


async def test_list_z_czasu_ciszy_przetrwal_brak_poczty_i_wychodzi_po_jej_naprawieniu(
    swiat, poczta_skonfigurowana, atrapa_smtp, monkeypatch,
):
    klient = await swiat.klient(swiat.wlasciciel)
    await _ustaw(klient, cisza=NOC)
    await _na_bramce(swiat, klient)
    assert await _poczta(swiat, _o(23)) == 0
    host = settings.smtp_host
    monkeypatch.setattr(settings, "smtp_host", None)       # restart bez konfiguracji
    assert await _poczta(swiat, _o(23, 30)) == 0
    monkeypatch.setattr(settings, "smtp_host", host)
    rano = _o(6, 30) + timedelta(days=1)

    assert await _poczta(swiat, rano) == 1

    assert _adresaci(atrapa_smtp) == ["a@example.com"]


async def test_adresat_usuniety_z_zespolu_przed_wysylka_nie_dostaje_listu(
    swiat, poczta_skonfigurowana, atrapa_smtp,
):
    wlasciciel = await swiat.klient(swiat.wlasciciel)
    await _na_bramce(swiat, wlasciciel, ticket="T-1")
    await _na_bramce(swiat, await swiat.klient(swiat.czlonek), ticket="T-2")
    odp = await wlasciciel.delete(f"/api/zespol/czlonkowie/{swiat.czlonek.id}",
                                  headers={"X-Cockpit-Zespol": swiat.tenant})
    assert odp.status_code == 204, odp.text

    assert await _poczta(swiat) == 1

    assert _adresaci(atrapa_smtp) == ["a@example.com"]
    async with swiat.maker() as s:      # list usunietego jest zamkniety, nie czeka w kolejce
        assert (await s.execute(select(Powiadomienie.pominiete_at).where(
            Powiadomienie.user_id == swiat.czlonek.id))).scalar_one() is not None


@pytest.mark.baza
async def test_dwa_rownolegle_przebiegi_poczty_wysylaja_list_tylko_raz(
    swiat_pg, poczta_skonfigurowana, atrapa_smtp, monkeypatch,
):
    swiat = swiat_pg
    await _na_bramce(swiat, await swiat.klient(swiat.wlasciciel))
    w_wysylce, zwolnij = threading.Event(), threading.Event()

    class Wolna(poczta.smtplib.SMTP):
        def send_message(self, *a, **k):
            w_wysylce.set()
            assert zwolnij.wait(timeout=5), "nikt nie zwolnil wysylki (blokuje petle zdarzen?)"
            return super().send_message(*a, **k)

    monkeypatch.setattr(poczta.smtplib, "SMTP", Wolna)
    pierwszy = asyncio.create_task(_poczta(swiat))
    for _ in range(500):
        if w_wysylce.is_set() or pierwszy.done():
            break
        await asyncio.sleep(0.01)
    assert w_wysylce.is_set(), pierwszy
    drugi = asyncio.create_task(_poczta(swiat))
    await asyncio.wait([drugi], timeout=1)        # drugi albo konczy od razu, albo czeka na blokade
    zwolnij.set()

    wyniki = await asyncio.wait_for(asyncio.gather(pierwszy, drugi), timeout=10)

    assert sorted(wyniki) == [0, 1]
    assert len(atrapa_smtp.wiadomosci) == 1


async def test_dzialajacy_kokpit_wysyla_list_w_niecala_minute_od_bramki(
    swiat, poczta_skonfigurowana, atrapa_smtp, monkeypatch,
):
    """Zegar petli w tle jest udawany: test przesuwa go o 59 s od bramki."""
    prawdziwy_sen = asyncio.sleep
    teraz = 0.0
    spiacy: list[tuple[float, asyncio.Future]] = []

    async def sen(delay, result=None):      # nazwy argumentow jak w asyncio.sleep
        if delay <= 0:
            return await prawdziwy_sen(0, result)
        obudz = asyncio.get_running_loop().create_future()
        spiacy.append((teraz + delay, obudz))
        await obudz
        return result

    klient = await swiat.klient(swiat.wlasciciel)
    monkeypatch.setattr(asyncio, "sleep", sen)
    async with app_mod.lifespan(app_mod.app):
        await prawdziwy_sen(0.1)
        await _na_bramce(swiat, klient)
        koniec = 59.0
        while True:
            await prawdziwy_sen(0.1)
            czekajacy = [(t, f) for t, f in spiacy if t <= koniec and not f.done()]
            if not czekajacy:
                break
            teraz, obudz = min(czekajacy, key=lambda p: p[0])
            obudz.set_result(None)
        for _ in range(50):
            if atrapa_smtp.wiadomosci:
                break
            await prawdziwy_sen(0.1)

    assert _adresaci(atrapa_smtp) == ["a@example.com"]


# =============================================================================================
# 3. Cisza nocna (kryterium 8e45e31c)
# =============================================================================================


@pytest.mark.parametrize(("cisza", "chwila", "wyslane"), [
    (NOC, _o(20, 30), 1),      # 21:30 w Warszawie
    (NOC, _o(21, 30), 0),      # 22:30
    (NOC, _o(0, 30), 0),       # 01:30, po polnocy
    (NOC, _o(5, 30), 0),       # 06:30
    (NOC, _o(6, 30), 1),       # 07:30
    ({**NOC, "od": "12:00", "do": "14:00"}, _o(12, 0), 0),     # 13:00, zakres w jednej dobie
    ({**NOC, "od": "12:00", "do": "14:00"}, _o(14, 0), 1),     # 15:00
    ({**NOC, "od": "12:00", "do": "14:00"}, _o(9, 0), 1),      # 10:00
    ({**NOC, "strefa": "Asia/Tokyo"}, _o(14, 0), 0),           # 23:00 w Tokio, 15:00 w Warszawie
    ({**NOC, "od": "12:00", "do": "12:00"}, _o(11, 0), 1),     # pusty zakres to brak ciszy
    ({**NOC, "od": "12:00", "do": "14:00"}, _o(11, 0), 0),     # rowno 12:00: cisza juz trwa
    ({**NOC, "od": "12:00", "do": "14:00"}, _o(13, 0), 1),     # rowno 14:00: cisza juz sie skonczyla
    (NOC, _o(21, 0), 0),                                       # rowno 22:00
    (NOC, _o(6, 0), 1),                                        # rowno 07:00
], ids=["przed_noca", "wieczorem", "po_polnocy", "nad_ranem", "rano",
        "w_przerwie", "po_przerwie", "przed_przerwa", "noc_w_tokio", "pusty_zakres",
        "poczatek_przerwy", "koniec_przerwy", "poczatek_nocy", "koniec_nocy"])
async def test_w_ciszy_nocnej_liczonej_w_strefie_uzytkownika_list_nie_wychodzi(
    swiat, poczta_skonfigurowana, atrapa_smtp, cisza, chwila, wyslane,
):
    klient = await swiat.klient(swiat.wlasciciel)
    await _ustaw(klient, cisza=cisza)
    await _na_bramce(swiat, klient)

    assert await _poczta(swiat, chwila) == wyslane

    assert len(atrapa_smtp.wiadomosci) == wyslane


async def test_po_ciszy_wszystkie_zalegle_powiadomienia_ida_jedna_zbiorcza_wiadomoscia(
    swiat, poczta_skonfigurowana, atrapa_smtp,
):
    klient = await swiat.klient(swiat.wlasciciel)
    await _ustaw(klient, cisza=NOC)
    pierwszy = await _na_bramce(swiat, klient, workflow="wydanie", ticket="T-1")
    drugi = await _na_bramce(swiat, klient, workflow="porzadki", ticket="T-2")
    assert await _poczta(swiat, _o(23)) == 0

    rano = _o(6, 30) + timedelta(days=1)
    assert await _poczta(swiat, rano) == 1

    (list_,) = atrapa_smtp.wiadomosci
    for fragment in ("wydanie", "porzadki", "T-1", "T-2",
                     f"?zespol={swiat.tenant}&run={pierwszy}&step_id={BRAMKA}",
                     f"?zespol={swiat.tenant}&run={drugi}&step_id={BRAMKA}"):
        assert fragment in _calosc(list_), fragment
    assert await _poczta(swiat, rano + timedelta(minutes=30)) == 0
    assert len(atrapa_smtp.wiadomosci) == 1


async def test_cisza_jednego_uzytkownika_nie_wstrzymuje_listow_drugiego(
    swiat, poczta_skonfigurowana, atrapa_smtp,
):
    spiacy = await swiat.klient(swiat.wlasciciel)
    await _ustaw(spiacy, cisza=NOC)
    await _na_bramce(swiat, spiacy, ticket="T-1")
    await _na_bramce(swiat, await swiat.klient(swiat.czlonek), ticket="T-2")

    assert await _poczta(swiat, _o(23)) == 1

    assert _adresaci(atrapa_smtp) == ["czlonek@example.com"]


# =============================================================================================
# 4. Ustawienia
# =============================================================================================


async def test_bez_zapisanych_ustawien_wlaczone_sa_bramka_przerwanie_i_e_mail_bez_ciszy(swiat):
    klient = await swiat.klient(swiat.wlasciciel)

    odp = await klient.get("/api/powiadomienia/ustawienia")

    assert (odp.status_code, odp.json()) == (200, DOMYSLNE)


async def test_zapisane_ustawienia_wracaja_i_naleza_tylko_do_tego_uzytkownika(swiat):
    klient = await swiat.klient(swiat.wlasciciel)
    nowe = {"zdarzenia": {r: r in ("do_odbioru", "nieudany") for r in RODZAJE},
            "email": False, "cisza": NOC}

    for cialo in (nowe, {**nowe, "email": True}):       # drugi zapis nadpisuje pierwszy
        assert (await klient.put("/api/powiadomienia/ustawienia", json=cialo)).status_code == 200

    assert (await klient.get("/api/powiadomienia/ustawienia")).json() == {**nowe, "email": True}
    obcy = await swiat.klient(swiat.czlonek)
    assert (await obcy.get("/api/powiadomienia/ustawienia")).json() == DOMYSLNE


@pytest.mark.parametrize("cisza", [
    {**NOC, "strefa": "Mars/Olympus"},
    {**NOC, "strefa": ""},
    {**NOC, "strefa": "../x"},
    {**NOC, "strefa": "Europe"},          # katalog bazy stref, nie strefa
    {**NOC, "od": "24:00"},
    {**NOC, "do": "12:60"},
    {**NOC, "od": "noc"},
    {"od": "22:00", "do": "07:00"},
], ids=["nieznana_strefa", "pusta_strefa", "sciezka", "katalog", "godzina_24", "minuta_60",
        "nie_godzina", "bez_strefy"])
async def test_zla_strefa_albo_godzina_ciszy_jest_odrzucona_a_ustawienia_zostaja(swiat, cisza):
    klient = await swiat.klient(swiat.wlasciciel)
    await _ustaw(klient, cisza=NOC)

    odp = await klient.put("/api/powiadomienia/ustawienia", json={**DOMYSLNE, "cisza": cisza})

    assert odp.status_code == 422, odp.text
    assert (await klient.get("/api/powiadomienia/ustawienia")).json() == {**DOMYSLNE, "cisza": NOC}


async def test_zapis_ustawien_po_utracie_czlonkostwa_jest_bledem_a_nie_potwierdzeniem(swiat):
    from cockpit.services import powiadomienia

    async with swiat.maker() as s:
        await s.execute(delete(Membership).where(Membership.user_id == swiat.czlonek.id))
        await s.commit()

    async with swiat.maker() as s:
        with pytest.raises(NieZnaleziono) as blad:
            await powiadomienia.zapisz_ustawienia(
                s, swiat.tenant, swiat.czlonek.id, {**DOMYSLNE, "email": False})
    assert str(blad.value) == "czlonkostwo nieznane"


ZNIKLA_STREFA = {**DOMYSLNE, "cisza": {**NOC, "strefa": "Mars/Olympus"}}


async def _wpisz_wprost(swiat, user_id: str, ustawienia: dict) -> None:
    """Strefa, ktora byla poprawna przy zapisie, a potem znikla z bazy stref."""
    async with swiat.maker() as s:
        await s.execute(update(Membership).where(
            Membership.tenant_id == swiat.tenant, Membership.user_id == user_id,
        ).values(powiadomienia=ustawienia))
        await s.commit()


async def test_nieznana_juz_zapisana_strefa_nie_blokuje_odczytu_ani_poprawienia_ustawien(swiat):
    klient = await swiat.klient(swiat.wlasciciel)
    await _wpisz_wprost(swiat, swiat.wlasciciel.id, ZNIKLA_STREFA)

    odp = await klient.get("/api/powiadomienia/ustawienia")

    assert (odp.status_code, odp.json()) == (200, ZNIKLA_STREFA)
    await _ustaw(klient, cisza=NOC)
    assert (await klient.get("/api/powiadomienia/ustawienia")).json() == {**DOMYSLNE, "cisza": NOC}


async def test_nieznana_strefa_jednego_odbiorcy_nie_zatrzymuje_listu_do_drugiego(
    swiat, poczta_skonfigurowana, atrapa_smtp, caplog,
):
    await _na_bramce(swiat, await swiat.klient(swiat.wlasciciel), ticket="T-1")
    await _na_bramce(swiat, await swiat.klient(swiat.czlonek), ticket="T-2")
    await _wpisz_wprost(swiat, swiat.wlasciciel.id, ZNIKLA_STREFA)

    await _poczta(swiat)

    assert "czlonek@example.com" in _adresaci(atrapa_smtp)
    assert _wpisy_w_dzienniku(caplog) == [("ERROR", "powiadomienie nie wyslane: blad odbiorcy")]
    (wpis,) = [r for r in caplog.records if r.name == "cockpit.services.powiadomienia"]
    assert wpis.exc_info is not None      # slad bledu zostaje w dzienniku


async def _klient_w_drugim_zespole(swiat) -> AsyncClient:
    """Wlasciciel zespolu A jest tez czlonkiem zespolu B i ma go jako aktywny."""
    async with swiat.maker() as s:
        s.add(Membership(tenant_id=swiat.tenant_b, user_id=swiat.wlasciciel.id,
                         rola=RolaWZespole.member))
        await s.commit()
    klient = await swiat.klient(swiat.wlasciciel)
    odp = await klient.post("/api/zespoly/aktywny", json={"zespol_id": swiat.tenant_b})
    assert odp.status_code == 204, odp.text
    return klient


async def test_ustawienia_z_jednego_zespolu_nie_obowiazuja_w_drugim(swiat):
    w_a = await swiat.klient(swiat.wlasciciel)
    await _ustaw(w_a, email=False)

    w_b = await _klient_w_drugim_zespole(swiat)

    assert (await w_b.get("/api/powiadomienia/ustawienia")).json() == DOMYSLNE


# =============================================================================================
# 5. Lista, przeczytane, izolacja (kryterium e83dbd6a)
# =============================================================================================


async def test_zespol_b_nie_widzi_powiadomien_zespolu_a(swiat):
    a = await swiat.klient(swiat.wlasciciel)
    b = await swiat.klient(swiat.wlasciciel_b)
    run_a = await _na_bramce(swiat, a)

    assert await _moje(b) == {"nieprzeczytane": 0, "powiadomienia": []}
    assert [p["run_id"] for p in (await _moje(a))["powiadomienia"]] == [run_a]


async def test_ten_sam_czlowiek_w_drugim_zespole_nie_widzi_powiadomien_pierwszego(swiat):
    w_a = await swiat.klient(swiat.wlasciciel)
    await _na_bramce(swiat, w_a)
    ident = (await _moje(w_a))["powiadomienia"][0]["id"]

    w_b = await _klient_w_drugim_zespole(swiat)

    assert await _moje(w_b) == {"nieprzeczytane": 0, "powiadomienia": []}
    assert (await w_b.post(f"/api/powiadomienia/{ident}/przeczytane")).status_code == 404
    assert (await _moje(w_a))["nieprzeczytane"] == 1


async def test_kolega_z_zespolu_nie_widzi_ani_nie_oznacza_cudzego_powiadomienia(swiat):
    a = await swiat.klient(swiat.wlasciciel)
    await _na_bramce(swiat, a)
    ident = (await _moje(a))["powiadomienia"][0]["id"]
    kolega = await swiat.klient(swiat.czlonek)

    assert await _moje(kolega) == {"nieprzeczytane": 0, "powiadomienia": []}
    assert (await kolega.post(f"/api/powiadomienia/{ident}/przeczytane")).status_code == 404
    assert (await _moje(a))["powiadomienia"][0]["przeczytane_at"] is None


async def test_powiadomienia_ida_od_najnowszego_a_przeczytane_znika_z_licznika(swiat):
    klient = await swiat.klient(swiat.wlasciciel)
    starszy = await _na_bramce(swiat, klient, ticket="T-1")
    nowszy = await _na_bramce(swiat, klient, ticket="T-2")
    lista = (await _moje(klient))["powiadomienia"]
    assert [p["run_id"] for p in lista] == [nowszy, starszy]

    odp = await klient.post(f"/api/powiadomienia/{lista[0]['id']}/przeczytane")

    assert odp.status_code == 204, odp.text
    po = await _moje(klient)
    assert po["nieprzeczytane"] == 1
    assert [p["przeczytane_at"] is None for p in po["powiadomienia"]] == [False, True]


async def test_nieistniejacego_powiadomienia_nie_da_sie_oznaczyc(swiat):
    klient = await swiat.klient(swiat.wlasciciel)
    await _na_bramce(swiat, klient)        # trasa istnieje: 404 nie oznacza braku trasy
    moje = (await _moje(klient))["powiadomienia"][0]["id"]

    assert (await klient.post(f"/api/powiadomienia/{uuid.uuid4()}/przeczytane")).status_code == 404
    assert (await klient.post(f"/api/powiadomienia/{moje}/przeczytane")).status_code == 204


async def test_obserwator_czyta_i_oznacza_swoje_powiadomienie_i_zmienia_swoje_ustawienia(swiat):
    klient = await swiat.klient(swiat.obserwator)
    async with swiat.maker() as s:
        run = Run(tenant_id=swiat.tenant, runner_id=swiat.runner_a, status=RunStatus.running,
                  workflow=WORKFLOW, user_id=swiat.obserwator.id)
        s.add(run)
        await s.commit()
    await _zdarzenie(klient, "token-a", run.id, BRAMKA, "step_waiting")
    (p,) = (await _moje(klient))["powiadomienia"]

    assert (await klient.post(f"/api/powiadomienia/{p['id']}/przeczytane")).status_code == 204
    await _ustaw(klient, email=False)
    assert (await _moje(klient))["nieprzeczytane"] == 0


# =============================================================================================
# 6. Lista i tresc listu co do znaku (HAR-339)
# =============================================================================================


def _chwila(godzina: int) -> datetime:
    return datetime(2026, 1, 15, godzina, tzinfo=timezone.utc)


async def _wpisz_pola(swiat, run_id: str, **pola) -> None:
    async with swiat.maker() as s:
        await s.execute(update(Powiadomienie).where(Powiadomienie.run_id == run_id).values(**pola))
        await s.commit()


async def _pole(swiat, kolumna):
    async with swiat.maker() as s:
        return (await s.execute(select(kolumna))).scalar_one()


def _akapit(swiat, run_id: str, ticket: str | None) -> str:
    opis = f"Run czeka na decyzję: workflow {WORKFLOW}" + (f", ticket {ticket}" if ticket else "")
    return f"{opis}\n{ADRES}/?zespol={swiat.tenant}&run={run_id}&step_id={BRAMKA}"


async def test_przy_pelnej_liscie_nieprzeczytane_nie_znika_za_nowszym_przeczytanym(
    swiat, monkeypatch,
):
    from cockpit.services import powiadomienia

    monkeypatch.setattr(powiadomienia, "LIMIT_LISTY", 1)
    klient = await swiat.klient(swiat.wlasciciel)
    nieprzeczytany = await _na_bramce(swiat, klient, ticket="T-1")
    przeczytany = await _na_bramce(swiat, klient, ticket="T-2")
    await _wpisz_pola(swiat, nieprzeczytany, utworzone_at=_chwila(1))
    await _wpisz_pola(swiat, przeczytany, utworzone_at=_chwila(2), przeczytane_at=_chwila(3))

    assert [p["run_id"] for p in (await _moje(klient))["powiadomienia"]] == [nieprzeczytany]


@pytest.mark.parametrize("nowszy", [0, 1], ids=["nowszy_zapisany_wczesniej", "nowszy_zapisany_pozniej"])
async def test_przy_pelnej_liscie_zostaje_najnowsze_powiadomienie(swiat, monkeypatch, nowszy):
    from cockpit.services import powiadomienia

    monkeypatch.setattr(powiadomienia, "LIMIT_LISTY", 1)
    klient = await swiat.klient(swiat.wlasciciel)
    runy = [await _na_bramce(swiat, klient, ticket=t) for t in ("T-1", "T-2")]
    await _wpisz_pola(swiat, runy[nowszy], utworzone_at=_chwila(2))
    await _wpisz_pola(swiat, runy[1 - nowszy], utworzone_at=_chwila(1))

    assert [p["run_id"] for p in (await _moje(klient))["powiadomienia"]] == [runy[nowszy]]


async def test_powiadomienie_wskazujace_run_innego_zespolu_nie_jest_pokazane_ani_wyslane(
    swiat, poczta_skonfigurowana, atrapa_smtp,
):
    cudzy_run = await _start(await swiat.klient(swiat.wlasciciel_b))
    async with swiat.maker() as s:
        s.add(Powiadomienie(tenant_id=swiat.tenant, user_id=swiat.wlasciciel.id,
                            run_id=cudzy_run, rodzaj="approval"))
        await s.commit()

    assert (await _moje(await swiat.klient(swiat.wlasciciel)))["powiadomienia"] == []
    assert await _poczta(swiat) == 0
    assert atrapa_smtp.wiadomosci == []


async def test_list_o_runie_bez_ticketu_ma_dokladnie_ten_temat_i_tresc(
    swiat, poczta_skonfigurowana, atrapa_smtp,
):
    klient = await swiat.klient(swiat.wlasciciel)
    run_id = await _na_bramce(swiat, klient)
    await _start(klient, ticket="T-INNY")       # drugi run zespolu, bez powiadomienia
    async with swiat.maker() as s:
        await s.execute(update(Run).where(Run.id == run_id).values(ticket_id=None))
        await s.commit()

    assert await _poczta(swiat) == 1

    (list_,) = atrapa_smtp.wiadomosci
    assert str(list_["Subject"]) == f"Harness Cockpit: run czeka na decyzję: {WORKFLOW}"
    assert list_.get_content() == f"Zespół: Browarek\n\n{_akapit(swiat, run_id, None)}\n"


@pytest.mark.parametrize("starszy", [0, 1], ids=["starszy_zapisany_wczesniej", "starszy_zapisany_pozniej"])
async def test_zbiorczy_list_wymienia_runy_od_najstarszego(
    swiat, poczta_skonfigurowana, atrapa_smtp, starszy,
):
    klient = await swiat.klient(swiat.wlasciciel)
    tickety = ("T-1", "T-2")
    runy = [await _na_bramce(swiat, klient, ticket=t) for t in tickety]
    await _wpisz_pola(swiat, runy[starszy], utworzone_at=_chwila(1))
    await _wpisz_pola(swiat, runy[1 - starszy], utworzone_at=_chwila(2))

    assert await _poczta(swiat) == 1

    (list_,) = atrapa_smtp.wiadomosci
    akapity = [_akapit(swiat, runy[i], tickety[i]) for i in (starszy, 1 - starszy)]
    assert str(list_["Subject"]) == "Harness Cockpit: powiadomienia o runach (2)"
    assert list_.get_content() == "\n\n".join(["Zespół: Browarek", *akapity]) + "\n"


async def test_kolejny_list_nie_powtarza_juz_wyslanego_powiadomienia(
    swiat, poczta_skonfigurowana, atrapa_smtp,
):
    klient = await swiat.klient(swiat.wlasciciel)
    await _na_bramce(swiat, klient, ticket="T-1")
    assert await _poczta(swiat) == 1
    await _na_bramce(swiat, klient, ticket="T-2")

    assert await _poczta(swiat) == 1

    drugi = _calosc(atrapa_smtp.wiadomosci[1])
    assert "T-2" in drugi and "T-1" not in drugi


async def test_przebieg_wysylki_liczy_listy_do_wszystkich_odbiorcow(
    swiat, poczta_skonfigurowana, atrapa_smtp,
):
    await _na_bramce(swiat, await swiat.klient(swiat.wlasciciel), ticket="T-1")
    await _na_bramce(swiat, await swiat.klient(swiat.czlonek), ticket="T-2")

    assert await _poczta(swiat) == 2


async def test_ponowne_oznaczenie_nie_zmienia_chwili_pierwszego_przeczytania(swiat):
    klient = await swiat.klient(swiat.wlasciciel)
    run_id = await _na_bramce(swiat, klient)
    await _wpisz_pola(swiat, run_id, przeczytane_at=_chwila(1))
    ident = await _pole(swiat, Powiadomienie.id)

    assert (await klient.post(f"/api/powiadomienia/{ident}/przeczytane")).status_code == 204

    assert na_utc(await _pole(swiat, Powiadomienie.przeczytane_at)) == _chwila(1)


async def test_oznaczenie_nieznanego_powiadomienia_mowi_ze_jest_nieznane(swiat):
    from cockpit.services import powiadomienia

    async with swiat.maker() as s:
        with pytest.raises(NieZnaleziono) as blad:
            await powiadomienia.oznacz_przeczytane(
                s, swiat.tenant, swiat.wlasciciel.id, str(uuid.uuid4()))

    assert str(blad.value) == "powiadomienie nieznane"


async def test_zmiana_odczytanych_ustawien_domyslnych_nie_zmienia_domyslnych_dla_innych(
    swiat, monkeypatch,
):
    from cockpit.services import powiadomienia

    monkeypatch.setattr(powiadomienia, "DOMYSLNE", deepcopy(DOMYSLNE))

    async with swiat.maker() as s:
        moje = await powiadomienia.ustawienia(s, swiat.tenant, swiat.wlasciciel.id)
    moje["zdarzenia"]["approval"] = False

    assert powiadomienia.DOMYSLNE == DOMYSLNE


# =============================================================================================
# 7. Czas zapisu niezalezny od strefy serwera (HAR-339)
# =============================================================================================


@pytest.fixture
def serwer_w_strefie_innej_niz_utc():
    # wlasny MonkeyPatch: tzset musi pojsc po przywroceniu zmiennej
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TZ", "JST-9")
        time.tzset()
        yield
    time.tzset()


def _przed_chwila(zapisane: datetime) -> bool:
    return abs(datetime.now(timezone.utc) - na_utc(zapisane)) < timedelta(minutes=1)


async def test_chwila_pominiecia_listu_jest_zapisana_w_utc(
    swiat, serwer_w_strefie_innej_niz_utc, monkeypatch,
):
    monkeypatch.setattr(settings, "smtp_host", None)

    await _na_bramce(swiat, await swiat.klient(swiat.wlasciciel))

    assert _przed_chwila(await _pole(swiat, Powiadomienie.pominiete_at))


async def test_chwila_przeczytania_jest_zapisana_w_utc(swiat, serwer_w_strefie_innej_niz_utc):
    klient = await swiat.klient(swiat.wlasciciel)
    await _na_bramce(swiat, klient)
    ident = await _pole(swiat, Powiadomienie.id)

    assert (await klient.post(f"/api/powiadomienia/{ident}/przeczytane")).status_code == 204

    assert _przed_chwila(await _pole(swiat, Powiadomienie.przeczytane_at))


async def test_chwila_wyslania_listu_jest_zapisana_w_utc(
    swiat, serwer_w_strefie_innej_niz_utc, poczta_skonfigurowana, atrapa_smtp,
):
    await _na_bramce(swiat, await swiat.klient(swiat.wlasciciel))

    assert await _poczta(swiat) == 1

    assert _przed_chwila(await _pole(swiat, Powiadomienie.wyslane_at))


# =============================================================================================
# 8. Zapytania, ktorych skutek widac tylko na PostgreSQL (HAR-339) - sprawdzane bez serwera
# =============================================================================================


def _jak_dla_postgresql(zapytanie) -> str:
    return str(zapytanie.compile(dialect=postgresql.dialect()))


async def test_powtorzone_powiadomienie_o_tym_samym_runie_i_rodzaju_jest_pomijane_a_nie_jest_bledem():
    from cockpit.services import powiadomienia

    zapytania = []

    class SesjaPostgresql:
        def get_bind(self):
            return SimpleNamespace(dialect=postgresql.dialect())

        async def execute(self, zapytanie):
            zapytania.append(zapytanie)
            return SimpleNamespace(one_or_none=lambda: (None,))    # czlonek bez wlasnych ustawien

    await powiadomienia.dodaj(SesjaPostgresql(), tenant_id="zespol", user_id="czlowiek",
                              run_id="run", status=RunStatus.waiting)

    _, wstawienie = zapytania
    assert _jak_dla_postgresql(wstawienie).endswith("ON CONFLICT (run_id, rodzaj) DO NOTHING")


async def test_wysylka_blokuje_tylko_powiadomienia_i_omija_zajete_przez_rownolegly_przebieg(
    swiat, poczta_skonfigurowana, atrapa_smtp, monkeypatch,
):
    from cockpit.services import powiadomienia

    await _na_bramce(swiat, await swiat.klient(swiat.wlasciciel))
    zapytania = []
    async with swiat.maker() as s:
        wykonaj = s.execute

        async def zapamietaj(zapytanie, *a, **k):
            zapytania.append(zapytanie)
            return await wykonaj(zapytanie, *a, **k)

        monkeypatch.setattr(s, "execute", zapamietaj)
        assert await asyncio.wait_for(powiadomienia.wyslij_oczekujace(s), timeout=10) == 1

    blokady = [sql[sql.index("FOR UPDATE"):] for sql in map(_jak_dla_postgresql, zapytania)
               if "FOR UPDATE" in sql]
    assert blokady == ["FOR UPDATE OF powiadomienie SKIP LOCKED"]
