"""Suma zuzycia runu i zespolu (HAR-248).

Liczone sa wszystkie proby i warianty, takze nieudane. Suma jest `pelna` tylko, gdy kazda
skladowa ma koszt natywny i tokeny, a zaden run nie jest w toku ani przerwany (`aborted` nie
dowodzi, ze dotarly wszystkie kroki); brak pomiaru to None, nigdy 0.
Sume runu widzi uruchamiajacy i wlasciciel zespolu, agregaty tylko wlasciciel.
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from cockpit.db.models import Run, RunStatus, StepRun, StepStatus

from .dostep import Kontekst, czy_wlasciciel
from .errors import NiespojneDane, Zabronione
from .runs import STATUSY_AKTYWNE, run_dla_najemcy
from .sesje import na_utc

LIMIT_NAJDROZSZYCH = 10
_POLA = ("tokens_in", "tokens_out", "cost_usd", "cost_estimate_usd")
# przy tych statusach czesc zdarzen mogla jeszcze nie dotrzec
_STATUSY_NIEPEWNE = (*STATUSY_AKTYWNE, RunStatus.aborted)


def _jest_skladowa():
    """Wiersze, w ktorych agent ruszyl albo mogl ruszyc. Wypadaja jawnie oznaczone `bez_agenta`
    oraz `skipped` i `waiting` bez zadnego konca kroku (agent nie wystartowal)."""
    return and_(
        # is_distinct_from: zwykle `!=` po cichu odrzuciloby NULL i dalo falszywa sume pelna
        StepRun.cost_source.is_distinct_from("bez_agenta"),
        or_(
            StepRun.status.not_in((StepStatus.skipped, StepStatus.waiting)),
            StepRun.cost_source.is_not(None),
        ),
    )


def _sumy(wiersze: Sequence[StepRun]) -> dict:
    sumy = {}
    for pole in _POLA:
        znane = [v for w in wiersze if (v := getattr(w, pole)) is not None]
        sumy[pole] = sum(znane) if znane else None
    return sumy


def _suma(wiersze: Sequence[StepRun], w_toku: bool) -> dict:
    if not wiersze:
        stan = "nieraportowane"
    elif w_toku or any(
            w.cost_source != "native" or w.tokens_in is None or w.tokens_out is None
            for w in wiersze):   # suma tokenow z luka tez nie jest zmierzona
        stan = "niepelna"
    else:
        stan = "pelna"
    return {"stan": stan, **_sumy(wiersze)}


async def _wiersze(s: AsyncSession, tenant_id: str, *warunki) -> list[tuple]:
    """(run_id, status runu, krok albo None, czy run ma jakikolwiek wiersz kroku) jednym
    zapytaniem; run bez skladowych tez wraca, zeby nie zniknal z oceny pelnosci agregatu."""
    inny = aliased(StepRun)
    ma_kroki = exists().where(inny.run_id == Run.id, inny.tenant_id == tenant_id)
    # shortcut: wszystkie kroki okresu w pamieci; agregowac w SQL, gdy okres urosnie do tysiecy runow
    return list((await s.execute(
        select(Run.id, Run.status, StepRun, ma_kroki)
        .outerjoin(StepRun, and_(
            StepRun.run_id == Run.id, StepRun.tenant_id == tenant_id, _jest_skladowa()))
        .where(Run.tenant_id == tenant_id, *warunki)
    )).all())


async def zuzycie_runu(s: AsyncSession, kontekst: Kontekst, run_id: str) -> dict:
    run = await run_dla_najemcy(s, run_id, kontekst.tenant_id)
    if not czy_wlasciciel(kontekst) and run.user_id != kontekst.user_id:
        return {"stan": "brak_uprawnien", **dict.fromkeys(_POLA)}
    wiersze = await _wiersze(s, kontekst.tenant_id, Run.id == run.id)
    return _suma(
        [k for _, _, k, _ in wiersze if k is not None],
        any(status in _STATUSY_NIEPEWNE for _, status, _, _ in wiersze))


def _utc(chwila: datetime) -> datetime:
    try:
        return na_utc(chwila).astimezone(timezone.utc)
    except OverflowError as e:      # rok 1 albo 9999 ze strefa wychodzi poza zakres dat
        raise NiespojneDane("data spoza zakresu") from e


async def zuzycie_zespolu(
    s: AsyncSession, kontekst: Kontekst, project_id: str | None = None,
    od: datetime | None = None, do: datetime | None = None,
) -> dict:
    """Agregaty zespolu dla runow utworzonych w [od, do)."""
    if not czy_wlasciciel(kontekst):
        raise Zabronione("zużycie zespołu widzi tylko właściciel")
    warunki = []
    if project_id is not None:
        warunki.append(Run.project_id == project_id)
    if od is not None:
        warunki.append(Run.created_at >= _utc(od))
    if do is not None:
        warunki.append(Run.created_at < _utc(do))
    wiersze = await _wiersze(s, kontekst.tenant_id, *warunki)

    wszystkie: list[StepRun] = []
    modele: dict[str | None, list[StepRun]] = {}
    runy: dict[str, list[StepRun]] = {}
    statusy = {}
    for run_id, status, krok, _ in wiersze:
        statusy[run_id] = status
        if krok is not None:
            wszystkie.append(krok)
            modele.setdefault(krok.model, []).append(krok)
            runy.setdefault(run_id, []).append(krok)

    # run w toku albo przerwany moze jeszcze dolozyc krok kazdego modelu; run bez zadnego wiersza
    # kroku to brak dowodu, nie zero (agent mogl wydac, a zdarzenia nie dotarly)
    luka = (any(st in _STATUSY_NIEPEWNE for st in statusy.values())
            or not all(ma_kroki for *_, ma_kroki in wiersze))
    # niezmierzona proba bez modelu (agent zabity przed `result`) mogla byc na kazdym modelu
    luka_modeli = luka or any(k.model is None and k.cost_source != "native" for k in wszystkie)
    najdrozsze = [
        {"run_id": run_id, **_suma(kroki, statusy[run_id] in _STATUSY_NIEPEWNE)}
        for run_id, kroki in runy.items()]
    # od najdrozszego; runy bez znanego kosztu na koncu, remis rozstrzyga id
    najdrozsze.sort(key=lambda r: (
        r["cost_usd"] is None, -(r["cost_usd"] or 0), r["run_id"]))
    return {
        "suma": _suma(wszystkie, luka),
        "modele": [
            {"model": model, **_suma(modele[model], luka_modeli)}
            for model in sorted(modele, key=lambda m: (m is None, m or ""))],
        "najdrozsze": najdrozsze[:LIMIT_NAJDROZSZYCH],
    }
