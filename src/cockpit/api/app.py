"""API kokpitu - szkielet na wylot (BRO-99).

Warstwa HTTP: wejscie, wyjscie, kody odpowiedzi. **Zero zapytan do bazy** -
reguly i dostep do danych zyja w cockpit/services/. Pilnuje tego
`tools/check_layers.py` w CI.

Dwie powierzchnie sieciowe (BRO-76):
  * to API      - faza testowa 127.0.0.1, publicznie za Caddym
  * POST /hook  - NIE tutaj, odbiornik hookow zyje w runnerze (BRO-86)
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi import Path as SciezkaUrl
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from cockpit.db import session as db_session
from cockpit.db.session import get_session
from cockpit.services import (
    artefakty, decyzje, dostep, gotowosc_projektu, graf_runu, katalog, konsensus_runu, kroki,
    odbior, odbior_dowody, pliki_runnera, projekty, sesje, skille_api, tickety, workflowy_api,
    zuzycie,
)
from cockpit.services import powiadomienia as uslugi_powiadomien
from cockpit.services import runs as uslugi
from cockpit.services.dostep import Kontekst, Uprawnienie
from cockpit.services.errors import BrakDostepu, NieZnaleziono
from cockpit.services.workflow import Preset
from cockpit.settings import settings

from . import auth, bus, konta, powiadomienia, runnery, ustawienia, zespol
from .bledy import zarejestruj_obsluge_bledow
from .schematy import (
    _BEZ_NUL,
    Artefakt,
    BrakiImportu,
    CapabilitiesProjektu,
    DecyzjaIn,
    DecyzjaOdbioru,
    DecyzjaOdbioruIn,
    DecyzjaPrzyjeta,
    DiffRunu,
    DowodyRunu,
    DuplikatIn,
    EksportWorkflowu,
    EventIn,
    Gotowosc,
    ImportWorkflowuIn,
    Katalog,
    KatalogOdswiezony,
    KonsensusKroku,
    KrokGrafu,
    KrokRunu,
    ListaPlikow,
    ListaRol,
    ListaSkilli,
    NazwaWorkflowu,
    NowySkill,
    OdpowiedzWalidacji,
    PodsumowaniePresetow,
    OdpowiedzZapisuStruktury,
    OstrzezeniePominiete,
    PlikOdczytany,
    PlikZapisany,
    PokrycieRunu,
    PominiecieIn,
    Projekt,
    RunAnulowany,
    RunnerZameldowany,
    RunnerZespolu,
    RunNaLiscie,
    RunSzczegoly,
    RunUtworzony,
    SkillSzczegoly,
    SkrotTicketu,
    StrukturaWorkflowu,
    SumaZuzycia,
    TicketPobrany,
    WalidacjaStruktury,
    WorkflowNaLiscie,
    WynikSprawdzenia,
    WyborKatalogu,
    Zacommitowano,
    ZakresZapisuSkilla,
    ZapisSkilla,
    ZapisStruktury,
    ZapisWorkflowu,
    ZdarzeniePrzyjete,
    ZdarzenieRunu,
    Zdrowie,
    Zintegrowano,
    ZmianaProjektu,
    ZuzycieZespolu,
    odpowiedzi_bledow,
)
from .zaleznosci import (
    identyfikator_sesji,
    kontekst_sesji,
    kontekst_sesji_strumienia,
    runner_z_tokenu,
    trasa_publiczna,
)

logger = logging.getLogger(__name__)


class _BezKoduGoogle(logging.Filter):
    """Kod i state z powrotu od dostawcy nie trafiaja do logu dostepu (HAR-216)."""

    def filter(self, record: logging.LogRecord) -> bool:
        # args uvicorna: (klient, metoda, sciezka z zapytaniem, wersja HTTP, status)
        a = record.args
        if isinstance(a, tuple) and len(a) == 5 and f"{auth.PREFIKS}/callback?" in str(a[2]):
            record.args = (*a[:2], str(a[2]).split("?")[0], *a[3:])
        return True


# na loggerze, nie na handlerze: konfiguracja logow uvicorna podmienia handlery
logging.getLogger("uvicorn.access").addFilter(_BezKoduGoogle())


async def sprawdz_runnery_offline(teraz: datetime | None = None) -> list[str]:
    """Jeden przebieg: przerwij runy runnerow offline i powiadom przegladarki (HAR-37)."""
    async with db_session.SessionLocal() as s:
        ids = await uslugi.przerwij_runy_offline(
            s, teraz or datetime.now(timezone.utc), bus.connected_runner_ids()
        )
        for run_id, zdarzenie in await uslugi.zdarzenia_przerwania(s, ids):
            await bus.publish_event(run_id, zdarzenie)
        return ids


async def _petla_runnerow_offline() -> None:
    while True:
        await asyncio.sleep(settings.runner_sweep_s)
        try:
            await sprawdz_runnery_offline()
        except Exception:
            # Szeroki except celowo: petla w tle musi przezyc kazdy blad jednego
            # przebiegu (np. baza chwilowo niedostepna). Blad trafia do logu.
            # CancelledError nie dziedziczy z Exception, wiec zamkniecie dziala.
            logger.exception("sprawdzanie runnerow offline nie powiodlo sie")


async def _petla_poczty() -> None:
    while True:
        await asyncio.sleep(uslugi_powiadomien.INTERWAL_WYSYLKI_S)
        try:
            async with db_session.SessionLocal() as s:
                await uslugi_powiadomien.wyslij_oczekujace(s)
        except Exception:
            logger.exception("wysylka powiadomien nie powiodla sie")   # jak petla wyzej


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    zadania = [asyncio.create_task(_petla_runnerow_offline()),
               asyncio.create_task(_petla_poczty())]
    try:
        yield
    finally:
        for zadanie in zadania:
            zadanie.cancel()
        for zadanie in zadania:
            with contextlib.suppress(asyncio.CancelledError):
                await zadanie


# Lifespan jest (petle: runnery offline HAR-37, poczta HAR-218), ale bez create_all:
# schemat buduje `alembic upgrade head` (HAR-1).
app = FastAPI(title="Harness Cockpit", version="0.1.0", lifespan=lifespan)
zarejestruj_obsluge_bledow(app)


class BackendIn(BaseModel):
    nazwa: str
    auth: Literal["subscription", "api_key"]


class RunnerRegister(BaseModel):
    name: str = Field(max_length=200)      # kolumny Runner.name/version: String(n) (HAR-242)
    version: str = Field(default="", max_length=50)
    backends: list[BackendIn] = []


class TicketRunuZProjektu(BaseModel):
    """Ticket do pobrania przez runnera od dostawcy z `project.yaml` projektu (HAR-117)."""
    model_config = ConfigDict(extra="forbid")

    # pola trafiaja do polecenia SSE dla runnera, nie do kolumn; limity jak `project_id` (36)
    # i `ticket_id` (200), zeby polecenie nie niosło wartosci, ktorych kokpit nigdzie indziej nie przyjmie
    projekt: str = Field(min_length=1, max_length=36)
    id: str = Field(min_length=1, max_length=200)


class TicketRunuWklejony(BaseModel):
    """Ticket wklejony przez czlowieka; runner sklada z niego `ticket.json` bez sieci (HAR-117)."""
    model_config = ConfigDict(extra="forbid")

    wklejony: str = Field(min_length=1, max_length=100_000)
    url: str | None = Field(default=None, min_length=1, max_length=2000)


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")   # bez `command`: kokpit nie podaje argv (HAR-159)

    workflow: str = Field(default="szkielet", max_length=200)     # kolumna String(200)
    operacja: str = Field(default="szkielet", max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    ticket_id: str | None = Field(default=None, min_length=1, max_length=200)  # kolumna String(200)
    potwierdz_rownolegly: bool = False
    project_id: str | None = Field(default=None, min_length=1, max_length=36)  # kolumna String(36)
    # ticket zamrazany przez runnera w katalogu runu (HAR-117); nie ustawia `ticket_id` runu
    ticket: TicketRunuZProjektu | TicketRunuWklejony | None = None
    # `Literal`, nie `Preset`: `tools/check_granica.py` liczy z niego limit kolumny String(20)
    preset: Literal[Preset.szybki, Preset.standardowy, Preset.dokladny] | None = None

    @model_validator(mode="after")
    def _preset_wymaga_projektu_runu(self) -> "RunCreate":
        """Preset dostaje tylko silnik workflow; bez `project_id` zostalby po cichu zgubiony."""
        if self.preset is not None and self.project_id is None:
            raise ValueError("preset wymaga project_id")
        return self

    @model_validator(mode="after")
    def _ticket_wymaga_projektu_runu(self) -> "RunCreate":
        """Ticket niesie tylko polecenie `run_workflow`, a to powstaje z `project_id`; ticket
        z projektu musi wskazywac ten sam projekt co run (inaczej runner czytalby cudza konfiguracje)."""
        if self.ticket is None:
            return self
        if self.project_id is None:
            raise ValueError("ticket wymaga project_id")
        if isinstance(self.ticket, TicketRunuZProjektu) and self.ticket.projekt != self.project_id:
            raise ValueError("ticket.projekt musi być projektem runu (project_id)")
        return self


class OdpowiedzRunneraIn(BaseModel):
    req_id: str = Field(min_length=1, max_length=64)
    ok: bool
    wynik: Any = None
    blad: str | None = Field(default=None, max_length=2000)
    kod: str | None = Field(default=None, max_length=64)


@app.get("/api/health", dependencies=[Depends(trasa_publiczna)], response_model=Zdrowie,
         responses=odpowiedzi_bledow())
async def health() -> Zdrowie:
    return Zdrowie(status="ok")


@app.post("/api/runners/register", response_model=RunnerZameldowany,
          responses=odpowiedzi_bledow(401, 422))
async def register_runner(
    body: RunnerRegister,
    r=Depends(runner_z_tokenu),
    s: AsyncSession = Depends(get_session),
) -> RunnerZameldowany:
    r = await uslugi.zamelduj_runnera(
        s, r, body.name, body.version, [b.model_dump() for b in body.backends]
    )
    return RunnerZameldowany(
        runner_id=r.id, tenant_id=r.tenant_id, heartbeat_co_s=settings.heartbeat_co_s)


@app.post("/api/runners/heartbeat", response_model=Zdrowie,
          responses=odpowiedzi_bledow(401, 422))
async def runner_heartbeat(
    r=Depends(runner_z_tokenu),
    s: AsyncSession = Depends(get_session),
) -> Zdrowie:
    await uslugi.odnotuj_heartbeat(s, r)
    return Zdrowie(status="ok")


@app.post("/api/runners/odpowiedzi", status_code=204, response_model=None,
          responses=odpowiedzi_bledow(401, 404, 422))
async def runner_odpowiedz(
    body: OdpowiedzRunneraIn,
    r=Depends(runner_z_tokenu),
    s: AsyncSession = Depends(get_session),
) -> Response:
    """Odpowiedz runnera na zapytanie z `req_id`; cudze albo nieznane zapytanie to 404."""
    przyjeta = bus.odpowiedz(
        r.id, body.req_id,
        {"ok": body.ok, "wynik": body.wynik, "blad": body.blad, "kod": body.kod},
    )
    if not przyjeta:
        raise NieZnaleziono("nieznane zapytanie")
    return Response(status_code=204)


@app.get("/api/runners/stream", response_model=None,
         responses=odpowiedzi_bledow(401, 422))
async def runner_stream(
    request: Request,
    r=Depends(runner_z_tokenu),
    s: AsyncSession = Depends(get_session),
) -> EventSourceResponse:
    """SSE w dol: polecenia dla runnera. Odpowiedzi wracaja POST-em."""
    runner_id, tenant_id = r.id, r.tenant_id

    async def gen():
        pobrane = None   # polecenie pobrane z kolejki, jeszcze niewyslane (HAR-200)
        try:
            # Rejestracja w try, by zdjecie w finally zawsze mialo pare. Nowy strumien
            # zamyka poprzednie strumienie tego runnera: polecenie odbiera tylko najnowszy.
            strumien = bus.otworz_strumien_runnera(runner_id)
            # Sygnal gotowosci: gdy runner go odbierze, kokpit juz uznaje go
            # za dostepnego (runner_online wymaga otwartego strumienia).
            yield {"event": "command", "data": json.dumps({"type": "polaczono"})}
            while True:
                if strumien.zamkniety.is_set() or await request.is_disconnected():
                    break
                pobrane = await bus.nastepne_polecenie(strumien)
                if pobrane is None:
                    break    # strumien zastapiony nowszym
                # zapytanie, na ktore kokpit juz nie czeka (timeout, anulowanie), nie jedzie do
                # runnera: wykonaloby skutek bez odbiorcy odpowiedzi (HAR-201)
                req_id = pobrane.get("req_id")
                if req_id is not None and not bus.oczekuje(req_id):
                    pobrane = None
                    continue
                # polecenie przerwanego runu nie idzie do runnera po powrocie (HAR-37)
                async with db_session.SessionLocal() as s2:
                    aktualne = await uslugi.polecenie_aktualne(
                        s2, pobrane, runner_id, tenant_id
                    )
                if not aktualne:
                    pobrane = None
                    continue
                # Generacje sprawdzamy po ostatnim await przed yield: zamkniety strumien
                # nie wysyla; polecenie wraca do kolejki w finally.
                if strumien.zamkniety.is_set():
                    break
                polecenie, pobrane = pobrane, None
                yield {"event": "command", "data": json.dumps(polecenie)}
        finally:
            if pobrane is not None:
                bus.zwroc_polecenie(runner_id, pobrane)
            bus.zamknij_strumien(strumien)

    return EventSourceResponse(gen())


@app.post("/api/runs", response_model=RunUtworzony,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def create_run(
    body: RunCreate,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> RunUtworzony:
    dostep.wymagaj(k, Uprawnienie.uruchamianie)
    preset = body.preset or Preset.standardowy
    run = await uslugi.utworz_run(
        s, k.tenant_id, body.workflow, polaczone=bus.connected_runner_ids(),
        ticket_id=body.ticket_id, potwierdz_rownolegly=body.potwierdz_rownolegly,
        project_id=body.project_id, user_id=k.user_id, preset=preset,
    )
    if body.project_id is None:
        polecenie = {
            "type": "run_step", "run_id": run.id, "step_id": "s0", "operacja": body.operacja,
        }
    else:
        sciezka = await projekty.sciezka_projektu(s, k.tenant_id, body.project_id)
        polecenie = {
            "type": "run_workflow", "run_id": run.id, "workflow": body.workflow,
            "sciezka": sciezka, "preset": preset,
        }
        if body.ticket is not None:
            polecenie["ticket"] = body.ticket.model_dump(exclude_none=True)
    await bus.send_to_runner(run.runner_id, polecenie)
    return RunUtworzony(run_id=run.id)


@app.post("/api/runs/{run_id}/decision", response_model=DecyzjaPrzyjeta,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def podejmij_decyzje(
    run_id: str,
    body: DecyzjaIn,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> DecyzjaPrzyjeta:
    dostep.wymagaj(k, Uprawnienie.zatwierdzanie)
    wynik = await decyzje.podejmij_decyzje(s, run_id, k.tenant_id, body.decyzja, body.powod)
    ev = wynik.zdarzenie
    if wynik.polecenie is not None:
        await bus.send_to_runner(wynik.run.runner_id, wynik.polecenie)
    await bus.publish_event(wynik.run.id, uslugi.zdarzenie_na_szyne(ev))
    return DecyzjaPrzyjeta(run_id=wynik.run.id, status=wynik.run.status,
                           step_id=wynik.step_id, reason=wynik.run.reason)


@app.post("/api/runs/{run_id}/cancel", response_model=RunAnulowany,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def anuluj_run(
    run_id: str,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> RunAnulowany:
    dostep.wymagaj(k, Uprawnienie.zatwierdzanie)
    run, ev, polecenie = await uslugi.anuluj_run(s, run_id, k.tenant_id, k.user_id)
    await bus.send_to_runner(run.runner_id, polecenie)
    zdarzenie = uslugi.zdarzenie_na_szyne(ev)
    await bus.publish_event(run.id, zdarzenie)
    return RunAnulowany(run_id=run.id, status=run.status, reason=run.reason)


@app.post("/api/runs/{run_id}/pominiecie-ostrzezenia", response_model=OstrzezeniePominiete,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def pomin_ostrzezenie(
    run_id: str,
    body: PominiecieIn,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> OstrzezeniePominiete:
    dostep.wymagaj(k, Uprawnienie.zatwierdzanie)
    ev = await uslugi.pomin_ostrzezenie(s, run_id, k.tenant_id, k.user_id, body.step_id)
    await bus.publish_event(run_id, uslugi.zdarzenie_na_szyne(ev))
    return OstrzezeniePominiete(run_id=run_id, step_id=body.step_id)


@app.post("/api/events", response_model=ZdarzeniePrzyjete,
          responses=odpowiedzi_bledow(401, 404, 409, 422))
async def ingest_event(
    body: EventIn,
    r=Depends(runner_z_tokenu),
    s: AsyncSession = Depends(get_session),
) -> ZdarzeniePrzyjete:
    run = await uslugi.run_runnera(s, body.run_id, r)
    ev, nowe = await uslugi.zapisz_zdarzenie(
        s, run, event_id=body.event_id, kind=body.kind, step_id=body.step_id,
        agent_id=body.agent_id, agent_type=body.agent_type,
        text=body.text, cost_usd=body.cost_usd, cost_source=body.cost_source,
        tokens=body.tokens, duration_ms=body.duration_ms,
        wyslane_output=body.wyslane_output, text_full_len=body.text_full_len,
        attempt=body.attempt, tokens_in=body.tokens_in, tokens_out=body.tokens_out,
        num_turns=body.num_turns, session_id=body.session_id,
        model=body.model, tool_calls=body.tool_calls, bez_agenta=body.bez_agenta,
        kroki_weryfikujace=body.kroki_weryfikujace,
        kroki_z_konsensusem=body.kroki_z_konsensusem, dane=body.dane(),
    )
    if nowe:
        await bus.publish_event(run.id, uslugi.zdarzenie_na_szyne(ev))
    return ZdarzeniePrzyjete(seq=ev.seq)


@app.get("/api/runs/{run_id}", response_model=RunSzczegoly,
         responses=odpowiedzi_bledow(401, 403, 404, 422))
async def get_run(
    run_id: str,
    po_seq: int = Query(default=0, ge=0, le=2**31 - 1),   # tylko zdarzenia nowsze (HAR-202)
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> RunSzczegoly:
    run = await uslugi.run_dla_najemcy(s, run_id, k.tenant_id)
    rows = await uslugi.zdarzenia_runu(s, run, po_seq)
    wiersze_krokow = await kroki.kroki_runu(s, run)
    pokrycie = uslugi.pokrycie_z_kolumn(run)
    return RunSzczegoly(
        id=run.id,
        workflow=run.workflow,
        status=run.status,
        runner_kind=run.runner_kind,
        reason=run.reason,
        events=[ZdarzenieRunu(
            seq=e.seq, kind=e.kind, text=e.text, step_id=e.step_id, agent_type=e.agent_type,
            agent_id=e.agent_id,
            text_truncated=e.text_truncated, text_full_len=e.text_full_len,
            at=uslugi.czas_zdarzenia(e)) for e in rows],
        steps=[KrokRunu(
            step_id=k.step_id, agent_id=k.agent_id, attempt=k.attempt, status=k.status.value,
            reason=k.reason, cost_usd=k.cost_usd, tokens_in=k.tokens_in,
            tokens_out=k.tokens_out, num_turns=k.num_turns, session_id=k.session_id,
        ) for k in wiersze_krokow],
        pokrycie=None if pokrycie is None else PokrycieRunu(**pokrycie),
    )


@app.get("/api/runs/{run_id}/zuzycie", response_model=SumaZuzycia,
         responses=odpowiedzi_bledow(401, 404, 422))
async def zuzycie_runu(
    run_id: str,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    return await zuzycie.zuzycie_runu(s, k, run_id)


@app.get("/api/zuzycie", response_model=ZuzycieZespolu,
         responses=odpowiedzi_bledow(401, 403, 422))
async def zuzycie_zespolu(
    project_id: str | None = Query(default=None, max_length=36, pattern=_BEZ_NUL),
    od: datetime | None = Query(default=None),      # poczatek okresu, wlacznie
    do: datetime | None = Query(default=None),      # koniec okresu, wylacznie
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    return await zuzycie.zuzycie_zespolu(s, k, project_id, od, do)


@app.get("/api/runs/{run_id}/graf", response_model=list[KrokGrafu],
         responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def zaleznosci_runu(
    run_id: str,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await graf_runu.zaleznosci_krokow(
        s, k.tenant_id, run_id, bus.connected_runner_ids(), bus.zapytaj)


@app.get("/api/runs/{run_id}/konsensus/{step_id}", response_model=KonsensusKroku,
         responses=odpowiedzi_bledow(401, 403, 404, 422))
async def konsensus_kroku(
    run_id: str,
    step_id: str,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await konsensus_runu.konsensus_kroku(
        s, k.tenant_id, run_id, step_id, bus.connected_runner_ids(), bus.zapytaj)


@app.get("/api/runs/{run_id}/diff", response_model=DiffRunu,
         responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def diff_runu(
    run_id: str,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> DiffRunu:
    diff, slad = await odbior.diff_runu(
        s, run_id, k.tenant_id, bus.connected_runner_ids(), bus.zapytaj)
    return DiffRunu(diff=diff, slad=slad)


@app.post("/api/runs/{run_id}/integrate", response_model=Zintegrowano,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def integruj_run(
    run_id: str,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Zintegrowano:
    dostep.wymagaj(k, Uprawnienie.zatwierdzanie)
    wynik = await odbior.integruj_run(
        s, run_id, k.tenant_id, k.user_id, bus.connected_runner_ids(), bus.zapytaj)
    ev = wynik.zdarzenie
    await bus.publish_event(run_id, uslugi.zdarzenie_na_szyne(ev))
    return Zintegrowano(run_id=run_id, at=ev.at, pliki=wynik.pliki)


@app.post("/api/runs/{run_id}/commit", response_model=Zacommitowano,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def commituj_run(
    run_id: str,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Zacommitowano:
    dostep.wymagaj(k, Uprawnienie.zatwierdzanie)
    wynik = await odbior.commituj_run(
        s, run_id, k.tenant_id, k.user_id, bus.connected_runner_ids(), bus.zapytaj)
    ev = wynik.zdarzenie
    await bus.publish_event(run_id, uslugi.zdarzenie_na_szyne(ev))
    return Zacommitowano(run_id=run_id, at=ev.at, sha=wynik.sha)


@app.get("/api/runs/{run_id}/dowody", response_model=DowodyRunu,
         responses=odpowiedzi_bledow(401, 403, 404, 422))
async def dowody_runu(
    run_id: str,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> DowodyRunu:
    return DowodyRunu(**await odbior_dowody.dowody_runu(s, run_id, k.tenant_id))


@app.post("/api/runs/{run_id}/decyzja-odbioru", response_model=DecyzjaOdbioru,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def decyzja_odbioru(
    run_id: str,
    body: DecyzjaOdbioruIn,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> DecyzjaOdbioru:
    dostep.wymagaj(k, Uprawnienie.zatwierdzanie)
    zapisane = await odbior_dowody.podejmij_decyzje_odbioru(
        s, run_id, k.tenant_id, k.user_id, body.decyzja, body.uzasadnienie)
    await bus.publish_event(run_id, uslugi.zdarzenie_na_szyne(zapisane))
    return DecyzjaOdbioru(**odbior_dowody.decyzja_z_zdarzenia(zapisane))


def _ramka_runu(ev: dict[str, Any]) -> dict[str, str]:
    return {"id": str(ev["seq"]), "event": "run", "data": json.dumps(ev)}


def _po_seq(naglowek: str | None) -> int | None:
    # isascii: isdecimal() przyjmuje tez cyfry spoza ASCII, a int() je zjada
    if naglowek is None or not (naglowek.isascii() and naglowek.isdecimal()):
        return None
    # dlugosc przed int(): powyzej 4300 cyfr int() rzuca ValueError (limit konwersji Pythona)
    if len(naglowek) > len(str(2**31 - 1)):
        return None
    n = int(naglowek)
    return n if n <= 2**31 - 1 else None


async def _zdarzenia_runu_bez_przerwania(run_ref: Any, po_seq: int | None) -> list[Any]:
    # Wolane przez shield(ensure_future(...)): anulowanie generatora w srodku zapytania
    # unieważnia polaczenie i jego graceful close wisi przy zamknieciu petli.
    async with db_session.SessionLocal() as s:
        return await uslugi.zdarzenia_runu(s, run_ref, po_seq)


@app.get("/api/runs/{run_id}/events", response_model=None,
         responses=odpowiedzi_bledow(401, 403, 404, 422))
async def run_stream(
    run_id: str,
    request: Request,
    k: Kontekst = Depends(kontekst_sesji_strumienia),
    identyfikator: str = Depends(identyfikator_sesji),
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> EventSourceResponse:
    po_seq = _po_seq(last_event_id)
    # cudzy lub nieznany run to 404 przed otwarciem strumienia; sesja bazy
    # tylko na to sprawdzenie, zamknieta przed zwroceniem strumienia (HAR-147)
    async with db_session.SessionLocal() as s:
        run = await uslugi.run_dla_najemcy(s, run_id, k.tenant_id)
    # wyluskane przed zamknieciem sesji; do historii wystarcza id i tenant_id
    run_ref = SimpleNamespace(id=run.id, tenant_id=run.tenant_id)

    async def gen():
        q = None
        try:
            # Subskrypcja w try, bo niewystartowany generator nie wykona finally.
            q = bus.subscribe_run(run_id)
            # Okno kontroli liczymy od subskrypcji, przed odczytem historii (ten oddaje petle).
            ostatnia = time.monotonic()
            # Otwarcie strumienia rozstrzygnelo sesje w zaleznosci kontekst_sesji_strumienia.
            # Historia po subskrypcji: zdarzenie z okna miedzy nimi trafia do obu zrodel,
            # a duplikat odcina `ostatni_seq`. Sesja zamknieta przed czekaniem na kolejke.
            # shortcut: cala historia bez Last-Event-ID na polaczenie - gdy runy beda duze, limit/paginacja
            # id ramki rosnie monotonicznie (Last-Event-ID wznawia bez dziur i duplikatow);
            # seq zapisu idzie pod blokada wiersza runu, wiec kolejnosc commitow = kolejnosc seq.
            ostatni_seq = po_seq or 0
            historia = await asyncio.shield(asyncio.ensure_future(
                _zdarzenia_runu_bez_przerwania(run_ref, po_seq)))
            for h in historia:
                if await request.is_disconnected():
                    return
                ostatni_seq = h.seq
                yield _ramka_runu(uslugi.zdarzenie_na_szyne(h))
            while True:
                if await request.is_disconnected():
                    break
                # Kontrola raz na okno zamiast przy kazdym zdarzeniu (HAR-199): kazda to UPDATE
                # + commit, a 2000 linii x 3 karty dawalo ~6000 UPDATE (audyt 2026-11-03).
                # Czekamy tylko reszte okna i limit czytamy przy kazdym obrocie, wiec ani
                # ciagly ruch, ani cisza w szynie nie odraczaja kontroli dluzej niz o okno.
                pozostalo = sesje.pozostalo_do_kontroli(
                    ostatnia, time.monotonic(), settings.sesja_kontrola_s)
                ev = None
                if pozostalo > 0:
                    try:
                        # timeout, nie wait_for: na 3.11 wait_for polyka anulowanie, gdy kolejka
                        # ma akurat zdarzenie, i strumien zostaje przy zamknieciu petli testow
                        async with asyncio.timeout(pozostalo):
                            ev = await q.get()
                    except TimeoutError:
                        # cisza przez reszte okna: ev zostaje None, nizej kontrola
                        pass
                if sesje.pozostalo_do_kontroli(
                        ostatnia, time.monotonic(), settings.sesja_kontrola_s) <= 0:
                    # Zdarzenie sprzed uplywu okna po uniewaznieniu sesji moze dotrzec do
                    # klienta (decyzja HAR-199, zastepuje gwarancje HAR-70); strumien zamyka
                    # sie najpozniej po oknie.
                    try:
                        async with db_session.SessionLocal() as s2:
                            obecny = await sesje.rozstrzygnij(s2, identyfikator)
                        # przelaczony zespol: ten strumien nalezy do poprzedniego (HAR-217)
                        if obecny.tenant_id != k.tenant_id:
                            raise BrakDostepu(sesje.KOMUNIKAT_SESJI)
                    except BrakDostepu:
                        yield {
                            "event": "sesja_wygasla",
                            "data": json.dumps({"komunikat": sesje.KOMUNIKAT_SESJI}),
                        }
                        break
                    ostatnia = time.monotonic()
                if ev is None:
                    continue
                if ev is bus.KONIEC_STRUMIENIA:
                    break   # kolejka przepelniona: klient wznawia z Last-Event-ID
                # seq <= ostatni_seq pomija koncowy warunek (duplikat lub zdarzenie z historii)
                if ev["seq"] > ostatni_seq + 1:
                    # Dziura (np. 5 przed 4 przy rownoleglych ingest): dociagamy z bazy
                    # i wysylamy rosnaco, zeby id nie cofalo sie po wznowieniu.
                    luka = await asyncio.shield(asyncio.ensure_future(
                        _zdarzenia_runu_bez_przerwania(run_ref, ostatni_seq)))
                    for h in luka:
                        if await request.is_disconnected():
                            return
                        ostatni_seq = h.seq
                        yield _ramka_runu(uslugi.zdarzenie_na_szyne(h))
                if ev["seq"] > ostatni_seq:
                    ostatni_seq = ev["seq"]
                    yield _ramka_runu(ev)
        finally:
            if q is not None:
                bus.unsubscribe_run(run_id, q)

    return EventSourceResponse(gen())


class PlikIn(BaseModel):
    sciezka: str = Field(min_length=1, max_length=4096)
    tresc: str = Field(max_length=3 * 1024 * 1024)


@app.get("/api/pliki", response_model=PlikOdczytany,
         responses=odpowiedzi_bledow(401, 403, 409, 422))
async def czytaj_plik(
    sciezka: str = Query(max_length=4096),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    return await pliki_runnera.czytaj(
        s, k.tenant_id, sciezka, bus.connected_runner_ids(), bus.zapytaj)


@app.get("/api/pliki/lista", response_model=ListaPlikow,
         responses=odpowiedzi_bledow(401, 403, 409, 422))
async def listuj_pliki(
    sciezka: str = Query(max_length=4096),
    wzorzec: str = Query(default="*", max_length=512),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    return await pliki_runnera.listuj(
        s, k.tenant_id, sciezka, wzorzec, bus.connected_runner_ids(), bus.zapytaj)


@app.put("/api/pliki", response_model=PlikZapisany,
         responses=odpowiedzi_bledow(401, 403, 409, 422))
async def zapisz_plik(
    body: PlikIn,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.edycja_definicji)  # przed zapytaniem: viewer nie budzi runnera
    return await pliki_runnera.zapisz(
        s, k.tenant_id, body.sciezka, body.tresc, bus.connected_runner_ids(), bus.zapytaj)


@app.get("/api/runners", response_model=list[RunnerZespolu],
         responses=odpowiedzi_bledow(401, 403))
async def odczytaj_runnery(
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await uslugi.runnery_zespolu(
        s, k.tenant_id, bus.connected_runner_ids(), datetime.now(timezone.utc),
    )


@app.get("/api/runs", response_model=list[RunNaLiscie],
         responses=odpowiedzi_bledow(401, 403, 422))
async def lista_runow(
    project: str | None = Query(default=None, max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await uslugi.runy_zespolu(s, k.tenant_id, project_id=project)


@app.get("/api/katalog", response_model=Katalog,
         responses=odpowiedzi_bledow(401, 403))
async def odczytaj_katalog(
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await katalog.katalog(s, k.tenant_id)


@app.post("/api/katalog/odswiez", response_model=KatalogOdswiezony,
          responses=odpowiedzi_bledow(401, 403, 409))
async def odswiez_katalog(
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)   # odswiezenie nie zmienia plikow uzytkownika
    return await katalog.odswiez_katalog(s, k.tenant_id, bus.connected_runner_ids(), bus.zapytaj)


class NowyProjekt(BaseModel):
    runner_id: str = Field(min_length=1, max_length=36)
    path: str = Field(min_length=1, max_length=4096)


@app.get("/api/projects", response_model=list[Projekt],
         responses=odpowiedzi_bledow(401, 403))
async def lista_projektow(
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await projekty.projekty_zespolu(s, k.tenant_id)


@app.post("/api/projects", response_model=Projekt, status_code=201,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def podlacz_projekt(
    body: NowyProjekt,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podlaczanie_projektow)   # przed zapytaniem runnera
    return await projekty.podlacz_projekt(
        s, k.tenant_id, body.runner_id, body.path, bus.connected_runner_ids(), bus.zapytaj)


@app.post("/api/projects/{project_id}/capabilities/{nazwa:path}/sprawdzenie",
          response_model=WynikSprawdzenia,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def sprawdz_komende_projektu(
    project_id: Annotated[str, SciezkaUrl(max_length=36)],
    nazwa: str,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.uruchamianie)   # przed zapytaniem runnera
    return await gotowosc_projektu.sprawdz_komende(
        s, k.tenant_id, project_id, nazwa, bus.connected_runner_ids(), bus.zapytaj)


@app.post("/api/projects/{project_id}/gotowosc", response_model=Gotowosc,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def gotowosc_projektu_lista(
    project_id: Annotated[str, SciezkaUrl(max_length=36)],
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.uruchamianie)   # uruchamia komendy projektu
    return await gotowosc_projektu.gotowosc(
        s, k.tenant_id, project_id, bus.connected_runner_ids(), bus.zapytaj)


@app.get("/api/projects/{project_id}", response_model=CapabilitiesProjektu,
         responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def capabilities_projektu(
    project_id: Annotated[str, SciezkaUrl(max_length=36)],
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await projekty.capabilities_projektu(
        s, k.tenant_id, project_id, bus.connected_runner_ids(), bus.zapytaj)


class ProsbaOWyborKatalogu(BaseModel):
    runner_id: str = Field(min_length=1, max_length=36)


@app.post("/api/projects/wybor-katalogu", response_model=WyborKatalogu,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def wybor_katalogu(
    body: ProsbaOWyborKatalogu,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podlaczanie_projektow)   # przed zapytaniem runnera
    return await projekty.wybierz_katalog(
        s, k.tenant_id, body.runner_id, bus.connected_runner_ids(), bus.zapytaj)


@app.patch("/api/projects/{project_id}", response_model=CapabilitiesProjektu,
           responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def zmien_projekt(
    project_id: Annotated[str, SciezkaUrl(max_length=36)],
    body: ZmianaProjektu,
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    # capabilities to komendy w .cockpit/project.yaml, obok skilli i workflow: edycja definicji
    dostep.wymagaj(k, Uprawnienie.edycja_definicji)   # przed zapytaniem runnera
    return await projekty.zmien_projekt(
        s, k.tenant_id, project_id, body.capabilities, bus.connected_runner_ids(), bus.zapytaj)


@app.get("/api/role", response_model=ListaRol, responses=odpowiedzi_bledow(401))
async def lista_rol(k: Kontekst = Depends(kontekst_sesji)) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return skille_api.profile_rol()


@app.get("/api/skills", response_model=ListaSkilli,
         responses=odpowiedzi_bledow(401, 403, 404, 422))
async def lista_skilli(
    project: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await skille_api.rejestr_projektu(s, k.tenant_id, project)


@app.get("/api/skills/{skill_id}", response_model=SkillSzczegoly,
         responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def szczegoly_skilla(
    skill_id: str,
    project: str = Query(max_length=36),
    scope: Literal["global"] | None = Query(None),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    odczyt = skille_api.globalny_skill if scope == "global" else skille_api.skill_projektu
    return await odczyt(
        s, k.tenant_id, project, skill_id, bus.connected_runner_ids(), bus.zapytaj)


@app.put("/api/skills/{skill_id}", response_model=SkillSzczegoly,
         responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def zapisz_skill(
    skill_id: str,
    body: ZapisSkilla,
    project: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.edycja_definicji)   # przed zapytaniem: viewer nie budzi runnera
    return await skille_api.zapisz_skill(
        s, k.tenant_id, project, skill_id, body.scope, body.frontmatter, body.brief,
        bus.connected_runner_ids(), bus.zapytaj)


@app.post("/api/skills", response_model=SkillSzczegoly,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422), status_code=201)
async def dodaj_skill(
    body: NowySkill,
    project: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.edycja_definicji)
    return await skille_api.dodaj_skill(
        s, k.tenant_id, project, body.id, body.scope, body.frontmatter, body.brief,
        bus.connected_runner_ids(), bus.zapytaj)


async def usun_skill(
    skill_id: str,
    scope: ZakresZapisuSkilla = Query(),
    project: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Response:
    dostep.wymagaj(k, Uprawnienie.edycja_definicji)
    await skille_api.usun_skill(
        s, k.tenant_id, project, skill_id, scope, bus.connected_runner_ids(), bus.zapytaj)
    return Response(status_code=204)


# `add_api_route` zamiast `@app.delete`: check_layers traktuje kazde `.delete(` w api/ jako
# zapytanie do bazy, a to jest metoda HTTP (trasa ma zero dostepu do bazy)
app.add_api_route(
    "/api/skills/{skill_id}", usun_skill, methods=["DELETE"], status_code=204,
    response_model=None, responses=odpowiedzi_bledow(401, 403, 404, 409, 422))


@app.get("/api/workflows", response_model=list[WorkflowNaLiscie],
         responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def lista_workflow(
    project: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await workflowy_api.lista_workflow(
        s, k.tenant_id, project, bus.connected_runner_ids(), bus.zapytaj)


@app.put("/api/workflows/{name}", response_model=OdpowiedzWalidacji,
         responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def zapisz_workflow(
    name: str,
    body: ZapisWorkflowu,
    project: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.edycja_definicji)
    return await workflowy_api.zapisz(
        s, k.tenant_id, project, name, body.tresc, bus.connected_runner_ids(), bus.zapytaj)


@app.get("/api/workflows/{name}/validate", response_model=OdpowiedzWalidacji,
         responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def waliduj_workflow(
    name: str,
    project: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await workflowy_api.waliduj(
        s, k.tenant_id, project, name, bus.connected_runner_ids(), bus.zapytaj)


@app.get("/api/workflows/{name}", response_model=StrukturaWorkflowu,
         responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def struktura_workflow(
    name: str,
    project: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await workflowy_api.struktura(
        s, k.tenant_id, project, name, bus.connected_runner_ids(), bus.zapytaj)


@app.post("/api/workflows/{name}/validate", response_model=OdpowiedzWalidacji,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def waliduj_strukture_workflow(
    name: str,
    body: WalidacjaStruktury,
    project: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    dane = body.model_dump()
    return await workflowy_api.waliduj_strukture(
        s, k.tenant_id, project, name, dane["kroki"], dane["pozycje"],
        bus.connected_runner_ids(), bus.zapytaj)


@app.put("/api/workflows/{name}/structure", response_model=OdpowiedzZapisuStruktury,
         responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def zapisz_strukture_workflow(
    name: str,
    body: ZapisStruktury,
    project: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.edycja_definicji)
    dane = body.model_dump()
    return await workflowy_api.zapisz_strukture(
        s, k.tenant_id, project, name, dane["kroki"], dane["pozycje"], dane["wersja"],
        bus.connected_runner_ids(), bus.zapytaj)


async def usun_workflow(
    name: str,
    project: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Response:
    dostep.wymagaj(k, Uprawnienie.edycja_definicji)
    await workflowy_api.usun(
        s, k.tenant_id, project, name, bus.connected_runner_ids(), bus.zapytaj)
    return Response(status_code=204)


# `add_api_route` jak przy skillach (check_layers)
app.add_api_route(
    "/api/workflows/{name}", usun_workflow, methods=["DELETE"], status_code=204,
    response_model=None, responses=odpowiedzi_bledow(401, 403, 404, 409, 422))


@app.post("/api/workflows/{name}/duplicate", response_model=NazwaWorkflowu, status_code=201,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def duplikuj_workflow(
    name: str,
    body: DuplikatIn,
    project: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.edycja_definicji)
    return NazwaWorkflowu(name=await workflowy_api.duplikuj(
        s, k.tenant_id, project, name, body.new_name,
        bus.connected_runner_ids(), bus.zapytaj))


@app.get("/api/workflows/{name}/export", response_model=EksportWorkflowu,
         responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def eksportuj_workflow(
    name: str,
    project: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await workflowy_api.eksportuj(
        s, k.tenant_id, project, name, bus.connected_runner_ids(), bus.zapytaj)


@app.post("/api/workflow-import/check", response_model=BrakiImportu,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def sprawdz_import_workflow(
    body: ImportWorkflowuIn,
    project: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.edycja_definicji)
    return await workflowy_api.braki_importu(
        s, k.tenant_id, project, body.name, body.tresc,
        [x.model_dump() for x in body.skille], bus.connected_runner_ids(), bus.zapytaj)


@app.post("/api/workflow-import", response_model=NazwaWorkflowu, status_code=201,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def importuj_workflow(
    body: ImportWorkflowuIn,
    project: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.edycja_definicji)
    return NazwaWorkflowu(name=await workflowy_api.importuj(
        s, k.tenant_id, project, body.name, body.tresc,
        bus.connected_runner_ids(), bus.zapytaj))


@app.post("/api/workflows/{name}/run", response_model=RunUtworzony,
          responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def uruchom_workflow(
    name: str,
    project: str = Query(max_length=36),
    preset: Preset | None = Query(default=None),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.uruchamianie)   # przed zapytaniem: obserwator nie budzi runnera
    run_id = await workflowy_api.uruchom_workflow(
        s, k.tenant_id, project, name, bus.connected_runner_ids(), bus.zapytaj,
        bus.send_to_runner, user_id=k.user_id, preset=preset or Preset.standardowy)
    return RunUtworzony(run_id=run_id)


@app.get("/api/workflows/{name}/presets", response_model=PodsumowaniePresetow,
         responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def podsumowanie_presetow(
    name: str,
    project: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await workflowy_api.podsumowanie_presetow(
        s, k.tenant_id, project, name, bus.connected_runner_ids(), bus.zapytaj)


@app.get("/api/runs/{run_id}/artifacts/{p:path}", response_model=Artefakt,
         responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def artefakt_runu(
    run_id: str,
    p: Annotated[str, SciezkaUrl(max_length=4096)],
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await artefakty.artefakt_runu(
        s, k.tenant_id, run_id, p, bus.connected_runner_ids(), bus.zapytaj)


@app.get("/api/tickety", response_model=list[SkrotTicketu],
         responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def lista_ticketow(
    projekt: str = Query(max_length=36),
    filtr: str | None = Query(default=None, max_length=500),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await tickety.lista(
        s, k.tenant_id, projekt, filtr, bus.connected_runner_ids(), bus.zapytaj)


# `:path`: identyfikator GitHub ma ukosnik (`owner/repo#12`), klient koduje `#` jako `%23`.
@app.get("/api/tickety/{id_ticketu:path}", response_model=TicketPobrany,
         responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def pobierz_ticket(
    id_ticketu: str,
    projekt: str = Query(max_length=36),
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await tickety.pobierz(
        s, k.tenant_id, projekt, id_ticketu, bus.connected_runner_ids(), bus.zapytaj)


STATIC = Path(__file__).resolve().parent.parent / "static"


def zamontuj_front(aplikacja: FastAPI, katalog: Path) -> bool:
    """Front z `npm run build` na tym samym porcie (HAR-2). Bez builda - nic."""
    if not katalog.is_dir():
        return False
    aplikacja.mount("/", StaticFiles(directory=katalog, html=True), name="front")
    return True


app.include_router(konta.router)
app.include_router(auth.router)
app.include_router(ustawienia.router)
app.include_router(runnery.router)
app.include_router(zespol.router)
app.include_router(powiadomienia.router)

# Na samym koncu: mount "/" po wszystkich trasach, wiec /api/* ma pierwszenstwo.
zamontuj_front(app, STATIC)
