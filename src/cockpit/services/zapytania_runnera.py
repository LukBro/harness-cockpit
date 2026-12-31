"""Zapytania kokpitu do runnera (HAR-49): jedyna droga kokpitu do plikow i integracji uzytkownika.

Wysylka jest wstrzykiwana (`wyslij`): serwis nie importuje `cockpit.api.*`.
"""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cockpit.db.models import Runner
from cockpit.settings import settings

from .errors import NieZnaleziono, PlikPozaZakresem, RunnerOffline, StanNiemozliwy
from .runs import pierwszy_runner_online, runner_online

Wyslij = Callable[[str, str, dict[str, Any], float], Awaitable[dict[str, Any]]]


async def zapytaj_runnera_zespolu(
    s: AsyncSession, tenant_id: str, typ: str, dane: dict[str, Any],
    polaczone: frozenset[str], wyslij: Wyslij,
) -> Any:
    _, wynik = await zapytaj_runnera_online(s, tenant_id, typ, dane, polaczone, wyslij)
    return wynik


async def zapytaj_runnera_online(
    s: AsyncSession, tenant_id: str, typ: str, dane: dict[str, Any],
    polaczone: frozenset[str], wyslij: Wyslij, runner_id: str | None = None,
) -> tuple[str, Any]:
    """(runner_id, wynik) pierwszego runnera zespolu, ktory jest online (HAR-67).

    Z `runner_id` pytany jest wylacznie ten runner (HAR-79): brak, obcy zespol albo offline
    to RunnerOffline, nigdy zastepstwo innym runnerem."""
    runner = await pierwszy_runner_online(s, tenant_id, polaczone, runner_id)
    if runner is None:
        raise RunnerOffline("runner offline — tryb tylko do odczytu")
    return runner.id, await _wyslij_i_sprawdz(runner.id, typ, dane, wyslij)


async def zapytaj_runnera(
    s: AsyncSession, tenant_id: str, runner_id: str, typ: str, dane: dict[str, Any],
    polaczone: frozenset[str], wyslij: Wyslij,
) -> Any:
    """Wynik zapytania do KONKRETNEGO runnera zespolu (HAR-89): brak, cudzy albo offline = RunnerOffline."""
    runner = (await s.execute(
        select(Runner).where(Runner.id == runner_id, Runner.tenant_id == tenant_id)
    )).scalar_one_or_none()
    if runner is None or not runner_online(runner, polaczone):
        raise RunnerOffline("runner runu jest offline")
    return await _wyslij_i_sprawdz(runner.id, typ, dane, wyslij)


def _z_kodem(blad: Exception, kod: object) -> Exception:
    """Doklada `kod` runnera do bledu dziedziny (atrybut; kod HTTP bez zmian)."""
    blad.kod = kod
    return blad


async def _wyslij_i_sprawdz(
    runner_id: str, typ: str, dane: dict[str, Any], wyslij: Wyslij,
    limit_czekania_s: float | None = None,
) -> Any:
    """Bez bazy: serwisy, ktore nie moga trzymac polaczenia podczas czekania, wolaja to wprost."""
    try:
        cialo = await wyslij(
            runner_id, typ, dane,
            settings.runner_zapytanie_timeout_s if limit_czekania_s is None else limit_czekania_s)
    except TimeoutError:
        raise _z_kodem(
            StanNiemozliwy("runner nie odpowiedzial w limicie czasu"), "limit_czasu") from None
    if len(json.dumps(cialo).encode()) > settings.runner_odpowiedz_max_kb * 1024:
        raise StanNiemozliwy(
            f"odpowiedz runnera jest za duza (limit {settings.runner_odpowiedz_max_kb} KB)")
    if cialo.get("ok") is not True:
        kod = cialo.get("kod")
        if kod == "poza_zakresem":
            raise _z_kodem(
                PlikPozaZakresem(cialo.get("blad") or "sciezka poza zakresem runnera"), kod)
        if kod == "nie_znaleziono":   # brak ticketu u dostawcy to 404, nie 409
            raise _z_kodem(NieZnaleziono(cialo.get("blad") or "runner zglosil blad"), kod)
        blad = _z_kodem(StanNiemozliwy(cialo.get("blad") or "runner zglosil blad"), kod)
        # HAR-279: tylko jawny brak pliku pozwala utworzyc nowy; atrybut, nie tresc komunikatu
        blad.brak_pliku = kod == "nie_istnieje"
        raise blad
    return cialo.get("wynik")
