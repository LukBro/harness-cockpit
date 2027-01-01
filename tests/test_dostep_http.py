"""Dostep do API: kazda trasa za sesja lub tokenem runnera, zespol z sesji (HAR-57).

Swiat: dwa zespoly, B zalozony PIERWSZY, A drugi, kazdy z wlasnym runnerem online.
Dzieki temu wynik "pierwszy zespol w bazie" (stara atrapa `domyslny_tenant`) rozni sie
od wyniku "zespol z sesji". Skutki sprawdzamy w bazie, nie tylko w kodzie odpowiedzi.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.routing import Mount, Route

from cockpit.api import bus
from cockpit.api.app import app
from cockpit.api.zaleznosci import (
    NAGLOWEK_CSRF,
    kontekst_sesji,
    kontekst_sesji_strumienia,
    kontekst_uzytkownika,
    runner_z_tokenu,
    trasa_publiczna,
)
from cockpit.db import session as db_session
from cockpit.db.models import Base, Event, Project, RolaWZespole, Run, RunStatus
from sesja_testowa import (
    HASLO_TESTOWE,
    zaloguj_klienta,
    zaloz_czlonka,
    zaloz_runnera,
    zaloz_wlasciciela,
)
from transport_asgi import TransportASGIStrumieniujacy

LOCALHOST = "http://127.0.0.1"
TOKEN_A, TOKEN_B = "token-zespolu-a", "token-zespolu-b"


@pytest.fixture
async def swiat(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'dostep_http.db'}")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_session, "engine", engine)
    monkeypatch.setattr(db_session, "SessionLocal", maker)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    wlasciciel_b, tenant_b = await zaloz_wlasciciela(maker, "b@example.com", nazwa_zespolu="Piekarnia")
    wlasciciel_a, tenant_a = await zaloz_wlasciciela(maker, "a@example.com", nazwa_zespolu="Browarek")
    obserwator_a = await zaloz_czlonka(maker, tenant_a, RolaWZespole.viewer, "obserwator-a@example.com")
    czlonek_a = await zaloz_czlonka(maker, tenant_a, RolaWZespole.member, "czlonek-a@example.com")
    runner_a = await zaloz_runnera(maker, tenant_a, "runner-a", TOKEN_A)
    runner_b = await zaloz_runnera(maker, tenant_b, "runner-b", TOKEN_B)

    async with maker() as s:
        run_a = Run(tenant_id=tenant_a, runner_id=runner_a, status=RunStatus.running)
        run_b = Run(tenant_id=tenant_b, runner_id=runner_b, status=RunStatus.running)
        s.add_all([run_a, run_b])
        await s.commit()
        run_a_id, run_b_id = run_a.id, run_b.id

    polaczone = [runner_a, runner_b]
    for rid in polaczone:
        bus.mark_runner_connected(rid)
    klienci: list[AsyncClient] = []

    def nowy_klient() -> AsyncClient:
        k = AsyncClient(transport=TransportASGIStrumieniujacy(app), base_url=LOCALHOST)
        klienci.append(k)
        return k

    yield SimpleNamespace(
        maker=maker, nowy_klient=nowy_klient,
        tenant_a=tenant_a, tenant_b=tenant_b, run_a=run_a_id, run_b=run_b_id,
        runner_a=runner_a, runner_b=runner_b,
        wlasciciel_a=wlasciciel_a, wlasciciel_b=wlasciciel_b,
        obserwator_a=obserwator_a, czlonek_a=czlonek_a,
    )
    for k in klienci:
        await k.aclose()
    for rid in polaczone:
        while rid in bus.connected_runner_ids():
            bus.mark_runner_disconnected(rid)
        getattr(bus, "_rozlaczone", {}).pop(rid, None)
    for rid in (run_a_id, run_b_id):
        bus._run_subscribers.pop(rid, None)
    await engine.dispose()


async def _zalogowany(swiat, user) -> AsyncClient:
    k = swiat.nowy_klient()
    await zaloguj_klienta(k, swiat.maker, user)
    return k


async def _liczba_runow(swiat, tenant_id: str | None = None) -> int:
    async with swiat.maker() as s:
        q = select(func.count()).select_from(Run)
        if tenant_id is not None:
            q = q.where(Run.tenant_id == tenant_id)
        return (await s.execute(q)).scalar_one()


async def _odczyt(klient: AsyncClient, metoda: str, sciezka: str) -> int:
    """Kod odpowiedzi; strumien czytamy tylko do naglowkow i zamykamy (rozlaczenie klienta)."""
    if sciezka.endswith(("/stream", "/events")):
        async with klient.stream(metoda, sciezka) as odp:
            return odp.status_code
    return (await klient.request(metoda, sciezka, json={} if metoda == "POST" else None)).status_code


TRASY_RUNU = {
    "uruchomienie_runu": ("POST", "/api/runs"),
    "odczyt_runu": ("GET", "/api/runs/{run}"),
    "strumien_runu": ("GET", "/api/runs/{run}/events"),
    "integracja_runu": ("POST", "/api/runs/{run}/integrate"),
    "commit_runu": ("POST", "/api/runs/{run}/commit"),
    "anulowanie_runu": ("POST", "/api/runs/{run}/cancel"),
    "pominiecie_ostrzezenia": ("POST", "/api/runs/{run}/pominiecie-ostrzezenia"),
    "zuzycie_runu": ("GET", "/api/runs/{run}/zuzycie"),       # HAR-248
    "zuzycie_zespolu": ("GET", "/api/zuzycie"),
}


# --- brak sesji: 401, takze na localhoscie ----------------------------------------------------


@pytest.mark.parametrize("trasa", TRASY_RUNU.values(), ids=TRASY_RUNU.keys())
async def test_bez_sesji_trasy_runow_dostaja_401_takze_na_localhoscie(swiat, trasa):
    metoda, wzor = trasa
    klient = swiat.nowy_klient()
    assert klient.base_url.host == "127.0.0.1"
    przed = await _liczba_runow(swiat)

    # run istnieje, wiec 401 nie da sie pomylic z 404
    assert await _odczyt(klient, metoda, wzor.format(run=swiat.run_a)) == 401
    assert await _liczba_runow(swiat) == przed


async def test_bez_sesji_lista_runnerow_dostaje_401_takze_na_localhoscie(swiat):
    klient = swiat.nowy_klient()
    assert klient.base_url.host == "127.0.0.1"
    assert (await klient.get("/api/runners")).status_code == 401


async def test_token_runnera_nie_zastepuje_sesji_przy_uruchamianiu_runu(swiat):
    przed = await _liczba_runow(swiat)
    odp = await swiat.nowy_klient().post(
        "/api/runs", json={}, headers={"Authorization": f"Bearer {TOKEN_A}"})
    assert odp.status_code == 401
    assert await _liczba_runow(swiat) == przed


# --- izolacja zespolow: cudzy run to 404, wlasny to 200 -----------------------------------------


@pytest.mark.parametrize("wzor", ["/api/runs/{run}", "/api/runs/{run}/events",
                                  "/api/runs/{run}/zuzycie"],
                         ids=["odczyt_runu", "strumien_runu", "zuzycie_runu"])
async def test_czlonek_zespolu_nie_widzi_runu_cudzego_zespolu(swiat, wzor):
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    assert await _odczyt(klient, "GET", wzor.format(run=swiat.run_b)) == 404


@pytest.mark.parametrize("wzor", ["/api/runs/{run}", "/api/runs/{run}/events",
                                  "/api/runs/{run}/zuzycie"],
                         ids=["odczyt_runu", "strumien_runu", "zuzycie_runu"])
async def test_czlonek_zespolu_widzi_wlasny_run(swiat, wzor):
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    assert await _odczyt(klient, "GET", wzor.format(run=swiat.run_a)) == 200


async def test_odczyt_runu_zwraca_run_zespolu_z_sesji(swiat):
    klient = await _zalogowany(swiat, swiat.wlasciciel_b)
    odp = await klient.get(f"/api/runs/{swiat.run_b}")
    assert odp.status_code == 200
    assert odp.json()["id"] == swiat.run_b


async def test_strumien_cudzego_runu_nie_zostawia_subskrypcji(swiat):
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    assert await _odczyt(klient, "GET", f"/api/runs/{swiat.run_b}/events") == 404
    assert bus._run_subscribers.get(swiat.run_b, []) == []


async def test_lista_runnerow_zawiera_tylko_runnery_zespolu_z_sesji(swiat):
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)

    odp = await klient.get("/api/runners")

    assert odp.status_code == 200
    assert [r["id"] for r in odp.json()] == [swiat.runner_a]


# --- zespol runu pochodzi z sesji -------------------------------------------------------------


async def test_run_uruchomiony_przez_czlonka_powstaje_w_jego_zespole_nie_w_pierwszym_w_bazie(swiat):
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    przed_b = await _liczba_runow(swiat, swiat.tenant_b)

    odp = await klient.post("/api/runs", json={})

    assert odp.status_code == 200
    async with swiat.maker() as s:
        run = (await s.execute(select(Run).where(Run.id == odp.json()["run_id"]))).scalar_one()
    assert run.tenant_id == swiat.tenant_a
    assert run.runner_id == swiat.runner_a
    assert await _liczba_runow(swiat, swiat.tenant_b) == przed_b


async def test_czlonek_zespolu_uruchamia_run_i_run_powstaje(swiat):
    klient = await _zalogowany(swiat, swiat.czlonek_a)
    przed = await _liczba_runow(swiat, swiat.tenant_a)

    odp = await klient.post("/api/runs", json={})

    assert odp.status_code == 200
    assert await _liczba_runow(swiat, swiat.tenant_a) == przed + 1


async def test_obserwator_nie_uruchamia_runu_i_run_nie_powstaje(swiat):
    klient = await _zalogowany(swiat, swiat.obserwator_a)
    przed = await _liczba_runow(swiat)

    odp = await klient.post("/api/runs", json={})

    # runner zespolu A jest online, wiec 403 to odmowa roli, nie brak runnera (409)
    assert odp.status_code == 403
    assert await _liczba_runow(swiat) == przed


async def test_obserwator_widzi_run_swojego_zespolu(swiat):
    klient = await _zalogowany(swiat, swiat.obserwator_a)
    assert (await klient.get(f"/api/runs/{swiat.run_a}")).status_code == 200


# --- odbior runu (HAR-179): integrate i commit to akcje czlowieka z uprawnieniem --------------

ODBIOR_RUNU = ["integrate", "commit"]


async def _liczba_zdarzen(swiat, run_id: str) -> int:
    async with swiat.maker() as s:
        return (await s.execute(
            select(func.count()).select_from(Event).where(Event.run_id == run_id))).scalar_one()


@pytest.mark.parametrize("akcja", ODBIOR_RUNU)
async def test_obserwator_nie_integruje_ani_nie_commituje_runu_swojego_zespolu(swiat, akcja):
    """Run jest `running`, wiec bez odmowy roli wynikiem byloby 409, nie 403."""
    klient = await _zalogowany(swiat, swiat.obserwator_a)

    odp = await klient.post(f"/api/runs/{swiat.run_a}/{akcja}")

    assert odp.status_code == 403
    assert await _liczba_zdarzen(swiat, swiat.run_a) == 0


@pytest.mark.parametrize("akcja", ODBIOR_RUNU)
async def test_czlonek_zespolu_nie_odbiera_runu_cudzego_zespolu(swiat, akcja):
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)

    odp = await klient.post(f"/api/runs/{swiat.run_b}/{akcja}")

    assert odp.status_code == 404
    assert await _liczba_zdarzen(swiat, swiat.run_b) == 0


@pytest.mark.parametrize("akcja", ODBIOR_RUNU)
async def test_bez_sesji_odbior_runu_dostaje_401_i_nie_zapisuje_zdarzen(swiat, akcja):
    klient = swiat.nowy_klient()

    odp = await klient.post(f"/api/runs/{swiat.run_a}/{akcja}")

    assert odp.status_code == 401
    assert await _liczba_zdarzen(swiat, swiat.run_a) == 0


@pytest.mark.parametrize("akcja", ODBIOR_RUNU)
async def test_odbior_runu_bez_tokenu_csrf_dostaje_403_z_komunikatem_o_braku_tokenu(swiat, akcja):
    """Run jest `running`, wiec bez kontroli CSRF wynikiem byloby 409, nie 403."""
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    del klient.headers[NAGLOWEK_CSRF]

    odp = await klient.post(f"/api/runs/{swiat.run_a}/{akcja}")

    assert odp.status_code == 403
    assert odp.json() == {"detail": "brak tokenu CSRF"}
    assert await _liczba_zdarzen(swiat, swiat.run_a) == 0


@pytest.mark.parametrize("akcja", ODBIOR_RUNU)
async def test_odbior_runu_ze_zlym_tokenem_csrf_dostaje_403_z_komunikatem_o_zlym_tokenie(
    swiat, akcja,
):
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    klient.headers[NAGLOWEK_CSRF] = "zly-token"

    odp = await klient.post(f"/api/runs/{swiat.run_a}/{akcja}")

    assert odp.status_code == 403
    assert odp.json() == {"detail": "nieprawidłowy token CSRF"}
    assert await _liczba_zdarzen(swiat, swiat.run_a) == 0


@pytest.mark.parametrize("akcja", ODBIOR_RUNU)
async def test_odbior_runu_ktory_jeszcze_trwa_dostaje_409_a_zdarzenie_nie_powstaje(swiat, akcja):
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)

    odp = await klient.post(f"/api/runs/{swiat.run_a}/{akcja}")

    assert odp.status_code == 409
    assert await _liczba_zdarzen(swiat, swiat.run_a) == 0


# --- HAR-126: anulowanie runu to akcja czlowieka z uprawnieniem `zatwierdzanie` ------------------

async def _status_i_powod_runu(swiat, run_id: str) -> tuple[RunStatus, str | None]:
    async with swiat.maker() as s:
        run = (await s.execute(select(Run).where(Run.id == run_id))).scalar_one()
        return run.status, run.reason


async def test_obserwator_nie_anuluje_runu_swojego_zespolu_i_run_trwa_dalej(swiat):
    """Run jest `running`, wiec bez odmowy roli wynikiem byloby 200, nie 403."""
    klient = await _zalogowany(swiat, swiat.obserwator_a)

    odp = await klient.post(f"/api/runs/{swiat.run_a}/cancel")

    assert odp.status_code == 403
    # pelna tresc: nazwa czynnosci zalezy od wymaganego uprawnienia (`zatwierdzanie`)
    assert odp.json() == {"detail": "rola viewer nie może zatwierdzać bramek"}
    assert await _status_i_powod_runu(swiat, swiat.run_a) == (RunStatus.running, None)
    assert await _liczba_zdarzen(swiat, swiat.run_a) == 0
    assert bus.runner_queue(swiat.runner_a).empty()


async def test_czlonek_zespolu_anuluje_wlasny_run_a_run_dostaje_status_aborted(swiat):
    klient = await _zalogowany(swiat, swiat.czlonek_a)

    odp = await klient.post(f"/api/runs/{swiat.run_a}/cancel")

    assert odp.status_code == 200
    assert await _status_i_powod_runu(swiat, swiat.run_a) == (
        RunStatus.aborted, "anulowany przez człowieka")
    assert bus.runner_queue(swiat.runner_a).get_nowait() == {
        "type": "cancel_run", "run_id": swiat.run_a}


async def test_czlonek_zespolu_nie_anuluje_runu_cudzego_zespolu(swiat):
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    assert (await klient.post(f"/api/runs/{swiat.run_a}/cancel")).status_code == 200  # nie brak trasy
    bus.runner_queue(swiat.runner_a).get_nowait()

    odp = await klient.post(f"/api/runs/{swiat.run_b}/cancel")

    assert odp.status_code == 404
    assert await _status_i_powod_runu(swiat, swiat.run_b) == (RunStatus.running, None)
    assert await _liczba_zdarzen(swiat, swiat.run_b) == 0
    assert bus.runner_queue(swiat.runner_b).empty()


async def test_bez_sesji_anulowanie_runu_dostaje_401_i_run_trwa_dalej(swiat):
    klient = swiat.nowy_klient()

    odp = await klient.post(f"/api/runs/{swiat.run_a}/cancel")

    assert odp.status_code == 401
    assert await _status_i_powod_runu(swiat, swiat.run_a) == (RunStatus.running, None)
    assert await _liczba_zdarzen(swiat, swiat.run_a) == 0


async def test_anulowanie_runu_bez_tokenu_csrf_dostaje_403_a_run_trwa_dalej(swiat):
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    del klient.headers[NAGLOWEK_CSRF]

    odp = await klient.post(f"/api/runs/{swiat.run_a}/cancel")

    assert odp.status_code == 403
    assert odp.json() == {"detail": "brak tokenu CSRF"}
    assert await _status_i_powod_runu(swiat, swiat.run_a) == (RunStatus.running, None)


async def test_anulowanie_runu_ze_zlym_tokenem_csrf_dostaje_403_a_run_trwa_dalej(swiat):
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    klient.headers[NAGLOWEK_CSRF] = "zly-token"

    odp = await klient.post(f"/api/runs/{swiat.run_a}/cancel")

    assert odp.status_code == 403
    assert odp.json() == {"detail": "nieprawidłowy token CSRF"}
    assert await _status_i_powod_runu(swiat, swiat.run_a) == (RunStatus.running, None)


# --- HAR-246: pominiecie ostrzezenia o atrapie to decyzja czlowieka (`zatwierdzanie`) ----------

SCIEZKA_POMINIECIA = "/api/runs/{run}/pominiecie-ostrzezenia"


async def _ostrzezenie_atrapy(swiat, run_id: str, tenant_id: str) -> None:
    """Bez odmowy dostepu pominiecie by sie udalo: kod 401/403/404 to nie brak ostrzezenia."""
    async with swiat.maker() as s:
        s.add(Event(tenant_id=tenant_id, run_id=run_id, seq=1, kind="warning", step_id="test",
                    text="atrapa bramki — lint bez reguł: „select = []”. Co poprawić: dodaj regułę."))
        await s.commit()


def _pominiecie(klient, run_id: str):
    return klient.post(SCIEZKA_POMINIECIA.format(run=run_id), json={"step_id": "test"})


async def test_czlonek_zespolu_pomija_ostrzezenie_atrapy_na_wlasnym_runie(swiat):
    await _ostrzezenie_atrapy(swiat, swiat.run_a, swiat.tenant_a)
    klient = await _zalogowany(swiat, swiat.czlonek_a)

    odp = await _pominiecie(klient, swiat.run_a)

    assert odp.status_code == 200, odp.text
    assert await _liczba_zdarzen(swiat, swiat.run_a) == 2


async def test_obserwator_nie_pomija_ostrzezenia_atrapy_swojego_zespolu(swiat):
    await _ostrzezenie_atrapy(swiat, swiat.run_a, swiat.tenant_a)
    klient = await _zalogowany(swiat, swiat.obserwator_a)

    odp = await _pominiecie(klient, swiat.run_a)

    assert odp.status_code == 403
    assert odp.json() == {"detail": "rola viewer nie może zatwierdzać bramek"}
    assert await _liczba_zdarzen(swiat, swiat.run_a) == 1


async def test_czlonek_zespolu_nie_pomija_ostrzezenia_na_runie_cudzego_zespolu(swiat):
    await _ostrzezenie_atrapy(swiat, swiat.run_a, swiat.tenant_a)
    await _ostrzezenie_atrapy(swiat, swiat.run_b, swiat.tenant_b)
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    assert (await _pominiecie(klient, swiat.run_a)).status_code == 200  # nie brak trasy

    odp = await _pominiecie(klient, swiat.run_b)

    assert odp.status_code == 404
    assert await _liczba_zdarzen(swiat, swiat.run_b) == 1


@pytest.mark.parametrize(
    ("token", "komunikat"),
    [(None, "brak tokenu CSRF"), ("zly-token", "nieprawidłowy token CSRF")],
    ids=["bez tokenu", "zly token"])
async def test_pominiecie_ostrzezenia_bez_poprawnego_tokenu_csrf_dostaje_403_i_nic_nie_zapisuje(
    swiat, token, komunikat,
):
    await _ostrzezenie_atrapy(swiat, swiat.run_a, swiat.tenant_a)
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    if token is None:
        del klient.headers[NAGLOWEK_CSRF]
    else:
        klient.headers[NAGLOWEK_CSRF] = token

    odp = await _pominiecie(klient, swiat.run_a)

    assert odp.status_code == 403
    assert odp.json() == {"detail": komunikat}
    assert await _liczba_zdarzen(swiat, swiat.run_a) == 1


# --- HAR-180: capabilities projektu (PATCH) i skille projektu (GET) ----------------------------

async def _projekt_zespolu(swiat, tenant_id: str, runner_id: str, path: str = "/repo/app") -> str:
    async with swiat.maker() as s:
        projekt = Project(tenant_id=tenant_id, runner_id=runner_id, path=path, name="app")
        s.add(projekt)
        await s.commit()
        return projekt.id


@pytest.fixture
def runner_nie_jest_pytany(monkeypatch):
    """Odmowa dostepu musi zapasc PRZED pytaniem runnera: kazde zapytanie to porazka testu."""
    wywolania: list[tuple] = []

    async def zapytaj(*args, **kwargs):
        wywolania.append(args)
        raise AssertionError("runner nie moze byc pytany przy odmowie dostepu")

    monkeypatch.setattr(bus, "zapytaj", zapytaj)
    return wywolania


async def test_obserwator_nie_zmienia_capabilities_projektu_swojego_zespolu(
    swiat, runner_nie_jest_pytany,
):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    klient = await _zalogowany(swiat, swiat.obserwator_a)

    odp = await klient.patch(f"/api/projects/{projekt}", json={"capabilities": {"test": "pytest"}})

    # runner zespolu A jest online, wiec 403 to odmowa roli, nie brak runnera (409)
    assert odp.status_code == 403
    assert runner_nie_jest_pytany == []


async def test_czlonek_zespolu_nie_zmienia_capabilities_projektu_cudzego_zespolu(
    swiat, runner_nie_jest_pytany,
):
    cudzy = await _projekt_zespolu(swiat, swiat.tenant_b, swiat.runner_b, "/repo/cudzy")
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)

    odp = await klient.patch(f"/api/projects/{cudzy}", json={"capabilities": {"test": "pytest"}})

    assert odp.status_code == 404
    assert runner_nie_jest_pytany == []


async def test_bez_sesji_zmiana_capabilities_projektu_dostaje_401_takze_na_localhoscie(
    swiat, runner_nie_jest_pytany,
):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    klient = swiat.nowy_klient()
    assert klient.base_url.host == "127.0.0.1"

    odp = await klient.patch(f"/api/projects/{projekt}", json={"capabilities": {"test": "pytest"}})

    assert odp.status_code == 401
    assert runner_nie_jest_pytany == []


async def test_zmiana_capabilities_bez_tokenu_csrf_dostaje_403_z_komunikatem_o_braku_tokenu(
    swiat, runner_nie_jest_pytany,
):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    del klient.headers[NAGLOWEK_CSRF]

    odp = await klient.patch(f"/api/projects/{projekt}", json={"capabilities": {"test": "pytest"}})

    assert odp.status_code == 403
    assert odp.json() == {"detail": "brak tokenu CSRF"}
    assert runner_nie_jest_pytany == []


async def test_bez_sesji_odczyt_skilli_projektu_dostaje_401_takze_na_localhoscie(swiat):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    klient = swiat.nowy_klient()
    assert klient.base_url.host == "127.0.0.1"

    lista = await klient.get("/api/skills", params={"project": projekt})
    szczegoly = await klient.get("/api/skills/x", params={"project": projekt})

    assert (lista.status_code, szczegoly.status_code) == (401, 401)


async def test_obserwator_widzi_liste_skilli_projektu_swojego_zespolu(swiat):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    klient = await _zalogowany(swiat, swiat.obserwator_a)

    odp = await klient.get("/api/skills", params={"project": projekt})

    assert (odp.status_code, odp.json()) == (200, {"odswiezono_at": None, "skille": []})


@pytest.mark.parametrize("sciezka", ["/api/skills", "/api/skills/x"], ids=["lista", "szczegoly"])
async def test_czlonek_zespolu_nie_widzi_skilli_projektu_cudzego_zespolu(swiat, sciezka):
    cudzy = await _projekt_zespolu(swiat, swiat.tenant_b, swiat.runner_b, "/repo/cudzy")
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)

    odp = await klient.get(sciezka, params={"project": cudzy})

    assert odp.status_code == 404


# --- HAR-195: profile rol i podglad globalnej wersji skilla -----------------------------------

async def test_bez_sesji_lista_rol_i_globalna_wersja_skilla_daja_401_takze_na_localhoscie(
    swiat, runner_nie_jest_pytany,
):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    klient = swiat.nowy_klient()
    assert klient.base_url.host == "127.0.0.1"

    role = await klient.get("/api/role")
    globalna = await klient.get("/api/skills/x", params={"project": projekt, "scope": "global"})

    assert (role.status_code, globalna.status_code) == (401, 401)
    assert runner_nie_jest_pytany == []


async def test_token_runnera_nie_zastepuje_sesji_przy_liscie_rol(swiat):
    klient = swiat.nowy_klient()

    odp = await klient.get("/api/role", headers={"Authorization": f"Bearer {TOKEN_A}"})

    assert odp.status_code == 401


async def test_czlonek_zespolu_nie_podglada_globalnego_skilla_przez_projekt_cudzego_zespolu(
    swiat, runner_nie_jest_pytany,
):
    cudzy = await _projekt_zespolu(swiat, swiat.tenant_b, swiat.runner_b, "/repo/cudzy")
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)

    odp = await klient.get("/api/skills/x", params={"project": cudzy, "scope": "global"})

    assert (odp.status_code, odp.json()) == (404, {"detail": "projekt nieznany"})
    assert runner_nie_jest_pytany == []


# --- HAR-181: zapis skilli i workflow z UI (PUT/POST/DELETE) oraz lista i walidacja workflow ----

_FM_NOWY = "id: x\nname: X\nrole: author\n"
_TRESC_WORKFLOW = "name: x\nsteps:\n  a:\n    skill: x\n"

_STRUKTURA = {"kroki": [{"id": "a", "skill": "x"}], "pozycje": {}}

# nazwa -> (metoda, adres, parametry zapytania poza `project`, cialo)
TRASY_ZMIENIAJACE_DEFINICJE = {
    "zapis_skilla": ("PUT", "/api/skills/x", {},
                     {"scope": "project", "frontmatter": _FM_NOWY, "brief": "B\n"}),
    "nowy_skill": ("POST", "/api/skills", {},
                   {"id": "x", "scope": "project", "frontmatter": _FM_NOWY, "brief": "B\n"}),
    "usuniecie_skilla": ("DELETE", "/api/skills/x", {"scope": "project"}, None),
    "zapis_workflow": ("PUT", "/api/workflows/x", {}, {"tresc": _TRESC_WORKFLOW}),
    "zapis_struktury": ("PUT", "/api/workflows/x/structure", {},   # HAR-279
                        {**_STRUKTURA, "wersja": None}),
    # HAR-282; obie fazy importu wymagaja `edycja_definicji`, takze ta bez zapisu
    "usuniecie_workflow": ("DELETE", "/api/workflows/x", {}, None),
    "duplikat_workflow": ("POST", "/api/workflows/x/duplicate", {}, {"new_name": "y"}),
    "sprawdzenie_importu": ("POST", "/api/workflow-import/check", {},
                            {"name": "y", "tresc": _TRESC_WORKFLOW, "skille": []}),
    "import_workflow": ("POST", "/api/workflow-import", {},
                        {"name": "y", "tresc": _TRESC_WORKFLOW, "skille": []}),
}
TRASY_ODCZYTU_WORKFLOW = {
    "lista_workflow": ("GET", "/api/workflows", {}, None),
    "walidacja_workflow": ("GET", "/api/workflows/x/validate", {}, None),
    "odczyt_struktury": ("GET", "/api/workflows/x", {}, None),   # HAR-279
    "walidacja_struktury": ("POST", "/api/workflows/x/validate", {}, _STRUKTURA),
    "eksport_workflow": ("GET", "/api/workflows/x/export", {}, None),   # HAR-282
    "podsumowanie_presetow": ("GET", "/api/workflows/x/presets", {}, None),   # HAR-248
}
NOWE_TRASY_DEFINICJI = {**TRASY_ZMIENIAJACE_DEFINICJE, **TRASY_ODCZYTU_WORKFLOW}
# walidacja struktury nic nie zmienia, ale to POST: token CSRF jest wymagany
TRASY_Z_CSRF = {**TRASY_ZMIENIAJACE_DEFINICJE,
                "walidacja_struktury": TRASY_ODCZYTU_WORKFLOW["walidacja_struktury"]}


async def _wywolaj_nowa_trase(klient, trasa, projekt):
    metoda, adres, parametry, cialo = trasa
    return await klient.request(
        metoda, adres, params={"project": projekt, **parametry}, json=cialo)


@pytest.mark.parametrize("trasa", TRASY_ZMIENIAJACE_DEFINICJE.values(),
                         ids=TRASY_ZMIENIAJACE_DEFINICJE.keys())
async def test_obserwator_nie_zapisuje_ani_nie_usuwa_skilli_i_workflow_swojego_zespolu(
    swiat, runner_nie_jest_pytany, trasa,
):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    klient = await _zalogowany(swiat, swiat.obserwator_a)

    odp = await _wywolaj_nowa_trase(klient, trasa, projekt)

    # runner zespolu A jest online, wiec 403 to odmowa roli, nie brak runnera (409)
    assert odp.status_code == 403
    assert runner_nie_jest_pytany == []


@pytest.mark.parametrize("trasa", NOWE_TRASY_DEFINICJI.values(), ids=NOWE_TRASY_DEFINICJI.keys())
async def test_czlonek_zespolu_nie_dotyka_skilli_i_workflow_projektu_cudzego_zespolu(
    swiat, runner_nie_jest_pytany, trasa,
):
    cudzy = await _projekt_zespolu(swiat, swiat.tenant_b, swiat.runner_b, "/repo/cudzy")
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)

    odp = await _wywolaj_nowa_trase(klient, trasa, cudzy)

    assert odp.status_code == 404
    assert odp.json() == {"detail": "projekt nieznany"}   # odmowa trasy, nie brak trasy
    assert runner_nie_jest_pytany == []


@pytest.mark.parametrize("trasa", NOWE_TRASY_DEFINICJI.values(), ids=NOWE_TRASY_DEFINICJI.keys())
async def test_bez_sesji_nowe_trasy_skilli_i_workflow_daja_401_takze_na_localhoscie(
    swiat, runner_nie_jest_pytany, trasa,
):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    klient = swiat.nowy_klient()
    assert klient.base_url.host == "127.0.0.1"

    odp = await _wywolaj_nowa_trase(klient, trasa, projekt)

    assert odp.status_code == 401
    assert runner_nie_jest_pytany == []


@pytest.mark.parametrize("trasa", TRASY_Z_CSRF.values(), ids=TRASY_Z_CSRF.keys())
async def test_zapis_i_usuniecie_definicji_bez_tokenu_csrf_dostaje_403_z_komunikatem_o_braku_tokenu(
    swiat, runner_nie_jest_pytany, trasa,
):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    del klient.headers[NAGLOWEK_CSRF]

    odp = await _wywolaj_nowa_trase(klient, trasa, projekt)

    assert odp.status_code == 403
    assert odp.json() == {"detail": "brak tokenu CSRF"}
    assert runner_nie_jest_pytany == []


@pytest.mark.parametrize("trasa", TRASY_Z_CSRF.values(), ids=TRASY_Z_CSRF.keys())
async def test_zapis_i_usuniecie_definicji_ze_zlym_tokenem_csrf_dostaje_403_z_komunikatem_o_zlym_tokenie(
    swiat, runner_nie_jest_pytany, trasa,
):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    klient.headers[NAGLOWEK_CSRF] = "zly-token"

    odp = await _wywolaj_nowa_trase(klient, trasa, projekt)

    assert odp.status_code == 403
    assert odp.json() == {"detail": "nieprawidłowy token CSRF"}
    assert runner_nie_jest_pytany == []


# --- HAR-182: start runu workflow z API i podglad artefaktu runu -----------------------------

@pytest.fixture
def polecenia_dla_runnera(monkeypatch):
    """Nagrywa polecenia kokpitu dla runnera: odmowa dostepu nie moze nic wyslac."""
    nagrane: list[tuple] = []

    async def zapisz(runner_id, polecenie):
        nagrane.append((runner_id, polecenie))

    monkeypatch.setattr(bus, "send_to_runner", zapisz)
    return nagrane


async def _start_workflow(klient, projekt):
    return await klient.post("/api/workflows/x/run", params={"project": projekt})


async def test_obserwator_nie_uruchamia_workflow_projektu_swojego_zespolu_a_run_nie_powstaje(
    swiat, runner_nie_jest_pytany, polecenia_dla_runnera,
):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    klient = await _zalogowany(swiat, swiat.obserwator_a)
    przed = await _liczba_runow(swiat)

    odp = await _start_workflow(klient, projekt)

    # runner zespolu A jest online, wiec 403 to odmowa roli, nie brak runnera (409)
    assert odp.status_code == 403
    assert await _liczba_runow(swiat) == przed
    assert runner_nie_jest_pytany == []
    assert polecenia_dla_runnera == []


async def test_czlonek_zespolu_nie_uruchamia_workflow_projektu_cudzego_zespolu(
    swiat, runner_nie_jest_pytany, polecenia_dla_runnera,
):
    cudzy = await _projekt_zespolu(swiat, swiat.tenant_b, swiat.runner_b, "/repo/cudzy")
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    przed = await _liczba_runow(swiat)

    odp = await _start_workflow(klient, cudzy)

    assert odp.status_code == 404
    assert odp.json() == {"detail": "projekt nieznany"}   # odmowa trasy, nie brak trasy
    assert await _liczba_runow(swiat) == przed
    assert runner_nie_jest_pytany == []
    assert polecenia_dla_runnera == []


async def test_bez_sesji_start_workflow_daje_401_takze_na_localhoscie_a_run_nie_powstaje(
    swiat, runner_nie_jest_pytany, polecenia_dla_runnera,
):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    klient = swiat.nowy_klient()
    assert klient.base_url.host == "127.0.0.1"
    przed = await _liczba_runow(swiat)

    odp = await _start_workflow(klient, projekt)

    assert odp.status_code == 401
    assert await _liczba_runow(swiat) == przed
    assert runner_nie_jest_pytany == []
    assert polecenia_dla_runnera == []


async def test_token_runnera_nie_zastepuje_sesji_przy_starcie_workflow(
    swiat, runner_nie_jest_pytany, polecenia_dla_runnera,
):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    przed = await _liczba_runow(swiat)

    odp = await swiat.nowy_klient().post(
        "/api/workflows/x/run", params={"project": projekt},
        headers={"Authorization": f"Bearer {TOKEN_A}"})

    assert odp.status_code == 401
    assert await _liczba_runow(swiat) == przed
    assert polecenia_dla_runnera == []


@pytest.mark.parametrize(("naglowek", "komunikat"), [
    (None, "brak tokenu CSRF"), ("zly-token", "nieprawidłowy token CSRF")],
    ids=["brak_tokenu", "zly_token"])
async def test_start_workflow_bez_poprawnego_tokenu_csrf_dostaje_403_a_run_nie_powstaje(
    swiat, runner_nie_jest_pytany, polecenia_dla_runnera, naglowek, komunikat,
):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    if naglowek is None:
        del klient.headers[NAGLOWEK_CSRF]
    else:
        klient.headers[NAGLOWEK_CSRF] = naglowek
    przed = await _liczba_runow(swiat)

    odp = await _start_workflow(klient, projekt)

    assert odp.status_code == 403
    assert odp.json() == {"detail": komunikat}
    assert await _liczba_runow(swiat) == przed
    assert runner_nie_jest_pytany == []
    assert polecenia_dla_runnera == []


async def test_bez_sesji_podglad_artefaktu_daje_401_takze_na_localhoscie(swiat, runner_nie_jest_pytany):
    klient = swiat.nowy_klient()
    assert klient.base_url.host == "127.0.0.1"

    odp = await klient.get(f"/api/runs/{swiat.run_a}/artifacts/plan.md")

    # run istnieje, wiec 401 nie da sie pomylic z 404
    assert odp.status_code == 401
    assert runner_nie_jest_pytany == []


async def test_token_runnera_nie_zastepuje_sesji_przy_podgladzie_artefaktu(swiat, runner_nie_jest_pytany):
    odp = await swiat.nowy_klient().get(
        f"/api/runs/{swiat.run_a}/artifacts/plan.md",
        headers={"Authorization": f"Bearer {TOKEN_A}"})

    assert odp.status_code == 401
    assert runner_nie_jest_pytany == []


async def test_czlonek_zespolu_nie_czyta_artefaktow_runu_cudzego_zespolu(swiat, runner_nie_jest_pytany):
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)

    odp = await klient.get(f"/api/runs/{swiat.run_b}/artifacts/plan.md")

    assert odp.status_code == 404
    assert odp.json() == {"detail": "run nieznany"}   # odmowa trasy, nie brak trasy
    assert runner_nie_jest_pytany == []


# --- HAR-280: sprawdzenie komendy projektu i lista gotowosci (`uruchamianie`) -------------------

TRASY_GOTOWOSCI = {
    "sprawdzenie_komendy": "/api/projects/{projekt}/capabilities/test/sprawdzenie",
    "lista_gotowosci": "/api/projects/{projekt}/gotowosc",
}


@pytest.mark.parametrize("wzor", TRASY_GOTOWOSCI.values(), ids=TRASY_GOTOWOSCI.keys())
async def test_obserwator_nie_uruchamia_komend_projektu_a_runner_nie_jest_pytany(
    swiat, runner_nie_jest_pytany, wzor,
):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    klient = await _zalogowany(swiat, swiat.obserwator_a)

    odp = await klient.post(wzor.format(projekt=projekt))

    assert odp.status_code == 403
    assert odp.json() == {"detail": "rola viewer nie może uruchamiać runów"}
    assert runner_nie_jest_pytany == []


@pytest.mark.parametrize("wzor", TRASY_GOTOWOSCI.values(), ids=TRASY_GOTOWOSCI.keys())
async def test_czlonek_zespolu_nie_uruchamia_komend_projektu_cudzego_zespolu(
    swiat, runner_nie_jest_pytany, wzor,
):
    cudzy = await _projekt_zespolu(swiat, swiat.tenant_b, swiat.runner_b, "/repo/cudzy")
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)

    odp = await klient.post(wzor.format(projekt=cudzy))

    assert odp.status_code == 404
    assert odp.json() == {"detail": "projekt nieznany"}   # odmowa trasy, nie brak trasy
    assert runner_nie_jest_pytany == []


@pytest.mark.parametrize("wzor", TRASY_GOTOWOSCI.values(), ids=TRASY_GOTOWOSCI.keys())
async def test_bez_sesji_komendy_projektu_daja_401_takze_na_localhoscie(
    swiat, runner_nie_jest_pytany, wzor,
):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    klient = swiat.nowy_klient()
    assert klient.base_url.host == "127.0.0.1"

    odp = await klient.post(wzor.format(projekt=projekt))

    assert odp.status_code == 401
    assert runner_nie_jest_pytany == []


@pytest.mark.parametrize(("naglowek", "komunikat"), [
    (None, "brak tokenu CSRF"), ("zly-token", "nieprawidłowy token CSRF")],
    ids=["brak_tokenu", "zly_token"])
@pytest.mark.parametrize("wzor", TRASY_GOTOWOSCI.values(), ids=TRASY_GOTOWOSCI.keys())
async def test_komendy_projektu_bez_poprawnego_tokenu_csrf_dostaja_403_a_runner_nie_jest_pytany(
    swiat, runner_nie_jest_pytany, wzor, naglowek, komunikat,
):
    projekt = await _projekt_zespolu(swiat, swiat.tenant_a, swiat.runner_a)
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    if naglowek is None:
        del klient.headers[NAGLOWEK_CSRF]
    else:
        klient.headers[NAGLOWEK_CSRF] = naglowek

    odp = await klient.post(wzor.format(projekt=projekt))

    assert odp.status_code == 403
    assert odp.json() == {"detail": komunikat}
    assert runner_nie_jest_pytany == []


# --- HAR-281: okno wyboru katalogu na maszynie runnera ----------------------------------------


async def _popros_o_okno(klient, runner_id: str, naglowki=None):
    return await klient.post(
        "/api/projects/wybor-katalogu", json={"runner_id": runner_id}, headers=naglowki)


async def test_obserwator_nie_otwiera_okna_wyboru_katalogu(swiat, runner_nie_jest_pytany):
    klient = await _zalogowany(swiat, swiat.obserwator_a)

    odp = await _popros_o_okno(klient, swiat.runner_a)

    # runner zespolu A jest online, wiec 403 to odmowa roli, nie brak runnera (409)
    assert odp.status_code == 403
    assert odp.json() == {"detail": "rola viewer nie może podłączać projektów"}
    assert runner_nie_jest_pytany == []


@pytest.mark.parametrize("naglowki", [None, {"Authorization": f"Bearer {TOKEN_A}"}],
                         ids=["bez_niczego", "token_runnera"])
async def test_bez_sesji_okno_wyboru_katalogu_daje_401_takze_na_localhoscie(
    swiat, runner_nie_jest_pytany, naglowki,
):
    klient = swiat.nowy_klient()
    assert klient.base_url.host == "127.0.0.1"

    odp = await _popros_o_okno(klient, swiat.runner_a, naglowki)

    assert odp.status_code == 401
    assert runner_nie_jest_pytany == []


@pytest.mark.parametrize(("token", "komunikat"), [
    (None, "brak tokenu CSRF"), ("zly-token", "nieprawidłowy token CSRF")],
    ids=["brak_tokenu", "zly_token"])
async def test_okno_wyboru_katalogu_bez_poprawnego_tokenu_csrf_dostaje_403(
    swiat, runner_nie_jest_pytany, token, komunikat,
):
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    if token is None:
        del klient.headers[NAGLOWEK_CSRF]
    else:
        klient.headers[NAGLOWEK_CSRF] = token

    odp = await _popros_o_okno(klient, swiat.runner_a)

    assert odp.status_code == 403
    assert odp.json() == {"detail": komunikat}
    assert runner_nie_jest_pytany == []


# --- HAR-218: powiadomienia (tylko sesja; zapis wymaga CSRF) -----------------------------------

_USTAWIENIA = {"zdarzenia": {"approval": False, "do_odbioru": True, "przerwany": False,
                             "nieudany": True}, "email": False, "cisza": None}
TRASY_POWIADOMIEN = {
    "lista": ("GET", "/api/powiadomienia", None),
    "przeczytane": ("POST", "/api/powiadomienia/x/przeczytane", None),
    "odczyt_ustawien": ("GET", "/api/powiadomienia/ustawienia", None),
    "zapis_ustawien": ("PUT", "/api/powiadomienia/ustawienia", _USTAWIENIA),
}


@pytest.mark.parametrize("trasa", TRASY_POWIADOMIEN.values(), ids=TRASY_POWIADOMIEN.keys())
async def test_bez_sesji_powiadomienia_daja_401_takze_na_localhoscie(swiat, trasa):
    metoda, adres, cialo = trasa
    klient = swiat.nowy_klient()
    assert klient.base_url.host == "127.0.0.1"

    odp = await klient.request(
        metoda, adres, json=cialo, headers={"Authorization": f"Bearer {TOKEN_A}"})

    assert odp.status_code == 401


@pytest.mark.parametrize(("naglowek", "komunikat"), [
    (None, "brak tokenu CSRF"), ("zly-token", "nieprawidłowy token CSRF")],
    ids=["brak_tokenu", "zly_token"])
@pytest.mark.parametrize("trasa", ["przeczytane", "zapis_ustawien"])
async def test_zmiana_powiadomien_bez_poprawnego_tokenu_csrf_dostaje_403_i_nic_nie_zmienia(
    swiat, trasa, naglowek, komunikat,
):
    metoda, adres, cialo = TRASY_POWIADOMIEN[trasa]
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    przed = (await klient.get("/api/powiadomienia/ustawienia")).json()
    token = klient.headers.pop(NAGLOWEK_CSRF)
    if naglowek is not None:
        klient.headers[NAGLOWEK_CSRF] = naglowek

    odp = await klient.request(metoda, adres, json=cialo)

    assert (odp.status_code, odp.json()) == (403, {"detail": komunikat})
    klient.headers[NAGLOWEK_CSRF] = token
    assert (await klient.get("/api/powiadomienia/ustawienia")).json() == przed


# --- haslo konta z Google i ustawienia Google (HAR-216) --------------------------------------

TRASY_GOOGLE_Z_SESJA = {
    "dodanie_hasla": ("POST", "/api/konto/haslo/dodaj", {"nowe": "Nowe-Hasl0-Delta"}),
    "ustawienia": ("GET", "/api/ustawienia/google", None),
}


@pytest.mark.parametrize("trasa", TRASY_GOOGLE_Z_SESJA.values(), ids=TRASY_GOOGLE_Z_SESJA.keys())
async def test_bez_sesji_haslo_i_ustawienia_google_daja_401_takze_na_localhoscie(swiat, trasa):
    metoda, adres, cialo = trasa
    klient = swiat.nowy_klient()
    assert klient.base_url.host == "127.0.0.1"

    odp = await klient.request(
        metoda, adres, json=cialo, headers={"Authorization": f"Bearer {TOKEN_A}"})

    assert odp.status_code == 401


# --- trasy publiczne dzialaja bez sesji -------------------------------------------------------


async def test_trasy_publiczne_dzialaja_bez_sesji(swiat):
    klient = swiat.nowy_klient()
    assert (await klient.get("/api/health")).status_code == 200
    odp = await klient.post("/api/konto/logowanie",
                            json={"email": "a@example.com", "haslo": HASLO_TESTOWE})
    assert odp.status_code == 200
    odp = await klient.post("/api/konto/rejestracja",
                            json={"email": "nowy@example.com", "haslo": HASLO_TESTOWE})
    assert odp.status_code == 201


# --- trasy runnera: token, nie sesja ---------------------------------------------------------

TRASY_RUNNERA = {
    "meldunek": ("POST", "/api/runners/register", {"name": "x"}),
    "heartbeat": ("POST", "/api/runners/heartbeat", None),
    "odpowiedz": ("POST", "/api/runners/odpowiedzi", {"req_id": "r", "ok": True}),
    "zdarzenie": ("POST", "/api/events",
                  {"run_id": "x", "event_id": "e", "step_id": "s", "kind": "output"}),
    "strumien_polecen": ("GET", "/api/runners/stream", None),
}


async def _wywolaj(klient, metoda, sciezka, cialo, naglowki=None) -> int:
    if sciezka.endswith("/stream"):
        async with klient.stream(metoda, sciezka, headers=naglowki) as odp:
            return odp.status_code
    return (await klient.request(metoda, sciezka, json=cialo, headers=naglowki)).status_code


@pytest.mark.parametrize("trasa", TRASY_RUNNERA.values(), ids=TRASY_RUNNERA.keys())
async def test_trasa_runnera_bez_tokenu_dostaje_401_nawet_z_sesja_uzytkownika(swiat, trasa):
    metoda, sciezka, cialo = trasa
    klient = await _zalogowany(swiat, swiat.wlasciciel_a)
    assert await _wywolaj(klient, metoda, sciezka, cialo) == 401


async def test_heartbeat_z_tokenem_runnera_dziala_a_z_nieznanym_tokenem_nie(swiat):
    klient = swiat.nowy_klient()
    zly = await _wywolaj(klient, "POST", "/api/runners/heartbeat", None,
                         {"Authorization": "Bearer nieznany"})
    dobry = await _wywolaj(klient, "POST", "/api/runners/heartbeat", None,
                           {"Authorization": f"Bearer {TOKEN_A}"})
    assert (zly, dobry) == (401, 200)


# --- test wyliczajacy: zadna trasa /api/ bez zabezpieczenia -------------------------------------

ZNACZNIKI = {
    "kontekst_sesji": kontekst_sesji,
    "kontekst_sesji_strumienia": kontekst_sesji_strumienia,
    "runner_z_tokenu": runner_z_tokenu,
    "trasa_publiczna": trasa_publiczna,
    "kontekst_uzytkownika": kontekst_uzytkownika,   # HAR-217: sesja bez wymogu członkostwa
}


def _wywolania(zaleznosc) -> set:
    wynik = set()
    for d in zaleznosc.dependencies:
        wynik.add(d.call)
        wynik |= _wywolania(d)
    return wynik


def _znaczniki_trasy(route: APIRoute) -> set[str]:
    wywolania = _wywolania(route.dependant)
    return {nazwa for nazwa, wywolanie in ZNACZNIKI.items() if wywolanie in wywolania}


def _trasy_aplikacji(trasy) -> list[APIRoute]:
    """Plaska lista `APIRoute`; schodzi do routerow dolaczonych (`original_router`).

    FastAPI nie splaszcza `include_router` do `app.routes`. Element nierozpoznany to blad,
    nie pominiecie: pominiecie dalo juz raz falszywie zielony wynik (evidence_required).
    """
    wynik: list[APIRoute] = []
    for route in trasy:
        if isinstance(route, APIRoute):
            wynik.append(route)
        elif hasattr(route, "original_router"):
            wynik.extend(_trasy_aplikacji(route.original_router.routes))
        elif isinstance(route, (Route, Mount)):
            continue  # docs/openapi i front statyczny, poza /api/
        else:
            pytest.fail(
                f"Wyliczenie tras nie rozpoznaje elementu {type(route).__name__} "
                f"({getattr(route, 'path', '?')}); nie wolno go pominac po cichu"
            )
    return wynik


def _trasy_api(aplikacja: FastAPI = app) -> dict[tuple[str, str], set[str]]:
    wynik = {}
    for route in _trasy_aplikacji(aplikacja.routes):
        if route.path.startswith("/api/"):
            for metoda in route.methods:
                wynik[(metoda, route.path)] = _znaczniki_trasy(route)
    return wynik


def test_kazda_trasa_api_ma_sesje_token_runnera_albo_jawna_publicznosc():
    bez_zabezpieczenia = sorted(t for t, z in _trasy_api().items() if not z)
    assert bez_zabezpieczenia == []


def test_wyliczenie_tras_obejmuje_znane_trasy_i_odroznia_zabezpieczenia():
    trasy = _trasy_api()
    oczekiwane = {
        ("GET", "/api/health"): {"trasa_publiczna"},
        ("POST", "/api/konto/rejestracja"): {"trasa_publiczna"},
        ("POST", "/api/konto/logowanie"): {"trasa_publiczna"},
        ("POST", "/api/konto/reset"): {"trasa_publiczna"},            # HAR-105
        ("POST", "/api/konto/reset/potwierdz"): {"trasa_publiczna"},  # HAR-105
        ("GET", "/api/konto/konfiguracja"): {"trasa_publiczna"},      # HAR-105
        ("GET", "/api/auth/google/start"): {"trasa_publiczna"},       # HAR-216
        ("GET", "/api/auth/google/callback"): {"trasa_publiczna"},    # HAR-216
        ("POST", "/api/konto/haslo/dodaj"): {"kontekst_sesji"},       # HAR-216
        ("GET", "/api/ustawienia/google"): {"kontekst_sesji"},        # HAR-216
        ("POST", "/api/events"): {"runner_z_tokenu"},
        ("POST", "/api/runners/register"): {"runner_z_tokenu"},
        ("POST", "/api/runners/heartbeat"): {"runner_z_tokenu"},
        ("POST", "/api/runners/odpowiedzi"): {"runner_z_tokenu"},
        ("GET", "/api/runners/stream"): {"runner_z_tokenu"},
        ("GET", "/api/runners"): {"kontekst_sesji"},
        ("GET", "/api/runs"): {"kontekst_sesji"},
        ("POST", "/api/runs"): {"kontekst_sesji"},
        ("GET", "/api/runs/{run_id}"): {"kontekst_sesji"},
        ("GET", "/api/runs/{run_id}/events"): {"kontekst_sesji_strumienia"},
        ("GET", "/api/runs/{run_id}/diff"): {"kontekst_sesji"},
        ("POST", "/api/runs/{run_id}/decision"): {"kontekst_sesji"},
        ("POST", "/api/runs/{run_id}/integrate"): {"kontekst_sesji"},
        ("POST", "/api/runs/{run_id}/commit"): {"kontekst_sesji"},
        ("GET", "/api/runs/{run_id}/dowody"): {"kontekst_sesji"},
        ("POST", "/api/runs/{run_id}/decyzja-odbioru"): {"kontekst_sesji"},
        ("POST", "/api/runs/{run_id}/cancel"): {"kontekst_sesji"},
        ("POST", "/api/runs/{run_id}/pominiecie-ostrzezenia"): {"kontekst_sesji"},   # HAR-246
        ("GET", "/api/konto/ja"): {"kontekst_sesji"},
        ("GET", "/api/pliki"): {"kontekst_sesji"},
        ("GET", "/api/pliki/lista"): {"kontekst_sesji"},
        ("PUT", "/api/pliki"): {"kontekst_sesji"},
        ("GET", "/api/katalog"): {"kontekst_sesji"},
        ("POST", "/api/katalog/odswiez"): {"kontekst_sesji"},
        ("GET", "/api/projects"): {"kontekst_sesji"},
        ("POST", "/api/projects"): {"kontekst_sesji"},
        ("POST", "/api/projects/wybor-katalogu"): {"kontekst_sesji"},   # HAR-281
        ("PATCH", "/api/projects/{project_id}"): {"kontekst_sesji"},
        ("GET", "/api/projects/{project_id}"): {"kontekst_sesji"},   # HAR-278
        ("GET", "/api/role"): {"kontekst_sesji"},   # HAR-195
        ("GET", "/api/skills"): {"kontekst_sesji"},
        ("GET", "/api/skills/{skill_id}"): {"kontekst_sesji"},
        ("PUT", "/api/skills/{skill_id}"): {"kontekst_sesji"},
        ("POST", "/api/skills"): {"kontekst_sesji"},
        ("DELETE", "/api/skills/{skill_id}"): {"kontekst_sesji"},
        ("GET", "/api/workflows"): {"kontekst_sesji"},
        ("PUT", "/api/workflows/{name}"): {"kontekst_sesji"},
        ("GET", "/api/workflows/{name}/validate"): {"kontekst_sesji"},
        ("GET", "/api/workflows/{name}/presets"): {"kontekst_sesji"},   # HAR-248
        ("POST", "/api/workflows/{name}/run"): {"kontekst_sesji"},   # HAR-182
        ("GET", "/api/workflows/{name}"): {"kontekst_sesji"},   # HAR-279
        ("POST", "/api/workflows/{name}/validate"): {"kontekst_sesji"},
        ("PUT", "/api/workflows/{name}/structure"): {"kontekst_sesji"},
        ("DELETE", "/api/workflows/{name}"): {"kontekst_sesji"},            # HAR-282
        ("POST", "/api/workflows/{name}/duplicate"): {"kontekst_sesji"},
        ("GET", "/api/workflows/{name}/export"): {"kontekst_sesji"},
        ("POST", "/api/workflow-import/check"): {"kontekst_sesji"},
        ("POST", "/api/workflow-import"): {"kontekst_sesji"},
        ("GET", "/api/runs/{run_id}/artifacts/{p:path}"): {"kontekst_sesji"},   # HAR-182
        ("GET", "/api/runs/{run_id}/graf"): {"kontekst_sesji"},                  # HAR-213
        ("GET", "/api/runs/{run_id}/konsensus/{step_id}"): {"kontekst_sesji"},   # HAR-215
        ("POST", "/api/konto/wyloguj"): {"kontekst_uzytkownika"},           # HAR-217
        ("POST", "/api/konto/wyloguj-wszedzie"): {"kontekst_uzytkownika"},  # HAR-217
        ("POST", "/api/konto/haslo"): {"kontekst_sesji"},
        ("GET", "/api/ustawienia/poczta"): {"kontekst_sesji"},         # HAR-91
        ("POST", "/api/ustawienia/poczta/test"): {"kontekst_sesji"},   # HAR-91
        ("POST", "/api/runnery"): {"kontekst_sesji"},                  # HAR-119
        ("GET", "/api/runnery"): {"kontekst_sesji"},                   # HAR-119
        ("DELETE", "/api/runnery/{runner_id}"): {"kontekst_sesji"},    # HAR-119
        # HAR-217
        ("GET", "/api/zespoly"): {"kontekst_uzytkownika"},
        ("GET", "/api/zespoly/token"): {"kontekst_uzytkownika"},
        ("POST", "/api/zespoly/aktywny"): {"kontekst_uzytkownika"},
        ("POST", "/api/zaproszenia/przyjmij"): {"kontekst_uzytkownika"},
        ("GET", "/api/zespol/czlonkowie"): {"kontekst_sesji"},
        ("PATCH", "/api/zespol/czlonkowie/{user_id}"): {"kontekst_sesji"},
        ("DELETE", "/api/zespol/czlonkowie/{user_id}"): {"kontekst_sesji"},
        ("POST", "/api/zespol/opusc"): {"kontekst_sesji"},
        ("POST", "/api/zespol/wlasnosc"): {"kontekst_sesji"},
        ("GET", "/api/zespol/zaproszenia"): {"kontekst_sesji"},
        ("POST", "/api/zespol/zaproszenia"): {"kontekst_sesji"},
        ("POST", "/api/zespol/zaproszenia/{id}/ponow"): {"kontekst_sesji"},
        ("DELETE", "/api/zespol/zaproszenia/{id}"): {"kontekst_sesji"},
        ("POST", "/api/projects/{project_id}/capabilities/{nazwa:path}/sprawdzenie"):
            {"kontekst_sesji"},                                        # HAR-280
        ("POST", "/api/projects/{project_id}/gotowosc"): {"kontekst_sesji"},   # HAR-280
        ("GET", "/api/powiadomienia"): {"kontekst_sesji"},                         # HAR-218
        ("POST", "/api/powiadomienia/{id}/przeczytane"): {"kontekst_sesji"},
        ("GET", "/api/powiadomienia/ustawienia"): {"kontekst_sesji"},
        ("PUT", "/api/powiadomienia/ustawienia"): {"kontekst_sesji"},
        ("GET", "/api/runs/{run_id}/zuzycie"): {"kontekst_sesji"},   # HAR-248
        ("GET", "/api/zuzycie"): {"kontekst_sesji"},
    }
    assert {k: trasy.get(k) for k in oczekiwane} == oczekiwane


def test_wyliczone_trasy_api_to_dokladnie_znany_zbior_nowa_trasa_wymusza_aktualizacje():
    assert set(_trasy_api()) == {
        ("GET", "/api/health"),
        ("POST", "/api/runners/register"),
        ("POST", "/api/runners/heartbeat"),
        ("POST", "/api/runners/odpowiedzi"),
        ("GET", "/api/runners/stream"),
        ("GET", "/api/runners"),
        ("GET", "/api/runs"),
        ("POST", "/api/runs"),
        ("POST", "/api/events"),
        ("GET", "/api/runs/{run_id}"),
        ("GET", "/api/runs/{run_id}/events"),
        ("GET", "/api/runs/{run_id}/diff"),
        ("POST", "/api/runs/{run_id}/decision"),
        ("POST", "/api/runs/{run_id}/integrate"),
        ("POST", "/api/runs/{run_id}/commit"),
        ("GET", "/api/runs/{run_id}/dowody"),
        ("POST", "/api/runs/{run_id}/decyzja-odbioru"),
        ("POST", "/api/runs/{run_id}/cancel"),
        ("POST", "/api/runs/{run_id}/pominiecie-ostrzezenia"),   # HAR-246
        ("GET", "/api/pliki"),
        ("GET", "/api/pliki/lista"),
        ("PUT", "/api/pliki"),
        ("GET", "/api/katalog"),
        ("POST", "/api/katalog/odswiez"),
        ("GET", "/api/projects"),
        ("POST", "/api/projects"),
        ("POST", "/api/projects/wybor-katalogu"),   # HAR-281
        ("PATCH", "/api/projects/{project_id}"),
        ("GET", "/api/projects/{project_id}"),   # HAR-278
        ("GET", "/api/role"),   # HAR-195
        ("GET", "/api/skills"),
        ("GET", "/api/skills/{skill_id}"),
        ("PUT", "/api/skills/{skill_id}"),
        ("POST", "/api/skills"),
        ("DELETE", "/api/skills/{skill_id}"),
        ("GET", "/api/workflows"),
        ("PUT", "/api/workflows/{name}"),
        ("GET", "/api/workflows/{name}/validate"),
        ("GET", "/api/workflows/{name}/presets"),   # HAR-248
        ("POST", "/api/workflows/{name}/run"),
        ("GET", "/api/workflows/{name}"),   # HAR-279
        ("POST", "/api/workflows/{name}/validate"),
        ("PUT", "/api/workflows/{name}/structure"),
        ("DELETE", "/api/workflows/{name}"),            # HAR-282
        ("POST", "/api/workflows/{name}/duplicate"),
        ("GET", "/api/workflows/{name}/export"),
        ("POST", "/api/workflow-import/check"),
        ("POST", "/api/workflow-import"),
        ("GET", "/api/runs/{run_id}/artifacts/{p:path}"),
        ("GET", "/api/runs/{run_id}/graf"),       # HAR-213
        ("GET", "/api/runs/{run_id}/konsensus/{step_id}"),   # HAR-215
        ("GET", "/api/tickety"),
        ("GET", "/api/tickety/{id_ticketu:path}"),
        ("POST", "/api/konto/rejestracja"),
        ("POST", "/api/konto/logowanie"),
        ("POST", "/api/konto/reset"),
        ("POST", "/api/konto/reset/potwierdz"),
        ("GET", "/api/konto/konfiguracja"),
        ("GET", "/api/konto/ja"),
        ("POST", "/api/konto/wyloguj"),
        ("POST", "/api/konto/wyloguj-wszedzie"),
        ("POST", "/api/konto/haslo"),
        ("POST", "/api/konto/haslo/dodaj"),          # HAR-216
        ("GET", "/api/auth/google/start"),           # HAR-216
        ("GET", "/api/auth/google/callback"),        # HAR-216
        ("GET", "/api/ustawienia/google"),           # HAR-216
        ("GET", "/api/ustawienia/poczta"),
        ("POST", "/api/ustawienia/poczta/test"),
        ("POST", "/api/runnery"),                 # HAR-119
        ("GET", "/api/runnery"),                  # HAR-119
        ("DELETE", "/api/runnery/{runner_id}"),   # HAR-119
        ("GET", "/api/zespoly"),                              # HAR-217
        ("GET", "/api/zespoly/token"),
        ("POST", "/api/zespoly/aktywny"),
        ("POST", "/api/zaproszenia/przyjmij"),
        ("GET", "/api/zespol/czlonkowie"),
        ("PATCH", "/api/zespol/czlonkowie/{user_id}"),
        ("DELETE", "/api/zespol/czlonkowie/{user_id}"),
        ("POST", "/api/zespol/opusc"),
        ("POST", "/api/zespol/wlasnosc"),
        ("GET", "/api/zespol/zaproszenia"),
        ("POST", "/api/zespol/zaproszenia"),
        ("POST", "/api/zespol/zaproszenia/{id}/ponow"),
        ("DELETE", "/api/zespol/zaproszenia/{id}"),
        ("POST", "/api/projects/{project_id}/capabilities/{nazwa:path}/sprawdzenie"),   # HAR-280
        ("POST", "/api/projects/{project_id}/gotowosc"),                           # HAR-280
        ("GET", "/api/powiadomienia"),                              # HAR-218
        ("POST", "/api/powiadomienia/{id}/przeczytane"),
        ("GET", "/api/powiadomienia/ustawienia"),
        ("PUT", "/api/powiadomienia/ustawienia"),
        ("GET", "/api/runs/{run_id}/zuzycie"),   # HAR-248
        ("GET", "/api/zuzycie"),
    }


def test_detektor_widzi_trase_bez_zabezpieczenia_na_dolaczonym_routerze():
    probna = FastAPI()
    router = APIRouter(prefix="/api/x")

    @router.get("/otwarta")
    async def otwarta() -> dict:
        return {}

    probna.include_router(router)

    trasy = _trasy_api(probna)

    assert trasy == {("GET", "/api/x/otwarta"): set()}


def test_wyliczenie_tras_oblewa_na_nierozpoznanym_elemencie_zamiast_go_pominac():
    class Obcy:
        path = "/api/obcy"

    with pytest.raises(pytest.fail.Exception, match="Obcy"):
        _trasy_aplikacji([Obcy()])


def test_detektor_zabezpieczen_widzi_brak_zabezpieczenia_na_trasie_bez_zaleznosci():
    probna = FastAPI()

    @probna.get("/api/otwarta")
    async def otwarta() -> dict:
        return {}

    route = next(r for r in probna.routes if isinstance(r, APIRoute) and r.path == "/api/otwarta")
    assert _znaczniki_trasy(route) == set()
