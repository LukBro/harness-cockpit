"""Stan krokow runu ze zdarzen (HAR-78).

Jedyne miejsce, ktore zapisuje i czyta wiersze `StepRun`. Status runu wylicza `runs.py`
ze stanow krokow i ze zdarzenia `run_finished`, nie z ostatniego zdarzenia kroku.
"""
from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cockpit.db.models import Run, StepRun, StepStatus
from cockpit.settings import settings

MAPA_KROKOW: dict[str, StepStatus] = {
    "step_started": StepStatus.running,
    "step_finished": StepStatus.finished,
    "step_failed": StepStatus.failed,
    "step_aborted": StepStatus.failed,
    "step_skipped": StepStatus.skipped,
    "step_waiting": StepStatus.waiting,
}

KONCZACE_KROK = frozenset({"step_finished", "step_failed"})


def _szacunek(model: str | None, tokens_in: int | None, tokens_out: int | None) -> float | None:
    """Koszt z cennika w chwili zapisu; brak modelu, ceny albo tokenow to None, nie 0."""
    cena = None if model is None else settings.cennik.get(model)
    if cena is None or tokens_in is None or tokens_out is None:
        return None
    # shortcut: `tokens_in` to input_tokens bez cache, wiec szacunek jest dolny; doliczyc
    # tokeny cache, gdy runner zacznie je przesylac
    return (tokens_in * cena.wejscie_usd_za_mln + tokens_out * cena.wyjscie_usd_za_mln) / 1_000_000


def _zapisz_pomiar(
    wiersz: StepRun, cost_usd: float | None = None, cost_source: str = "unavailable",
    tokens_in: int | None = None, tokens_out: int | None = None, num_turns: int | None = None,
    session_id: str | None = None, model: str | None = None, duration_ms: int | None = None,
    tool_calls: int | None = None, bez_agenta: bool = False,
) -> None:
    wiersz.cost_usd = cost_usd
    # zdarzenie mowi `measured`, w kroku to `native`; liste wartosci sprawdzil `sprawdz_pomiar`
    wiersz.cost_source = (
        "bez_agenta" if bez_agenta else "native" if cost_source == "measured" else "unavailable")
    wiersz.tokens_in = tokens_in
    wiersz.tokens_out = tokens_out
    wiersz.num_turns = num_turns
    wiersz.session_id = session_id
    wiersz.model = model
    wiersz.duration_ms = duration_ms
    wiersz.tool_calls = tool_calls
    wiersz.cost_estimate_usd = _szacunek(model, tokens_in, tokens_out)


async def zastosuj_zdarzenie_kroku(
    s: AsyncSession, run: Run, kind: str, step_id: str, agent_id: str,
    attempt: int | None, text: str, **pomiar,
) -> None:
    """Ustawia stan proby kroku wynikajacy ze zdarzenia; bez `commit`.

    Wolane pod blokada wiersza runu w `zapisz_zdarzenie`, wiec odczyt i zapis
    wiersza kroku jest atomowy wzgledem innych zdarzen tego runu."""
    status = MAPA_KROKOW.get(kind)
    if status is None:
        return
    proba = 1 if attempt is None else attempt
    powod = text if status == StepStatus.failed else None
    # pomiar (HAR-174) tylko z konca kroku; None to brak pomiaru (NULL), nigdy 0
    koniec = kind in KONCZACE_KROK
    wiersz = (
        await s.execute(
            select(StepRun).where(
                StepRun.run_id == run.id, StepRun.tenant_id == run.tenant_id,
                StepRun.step_id == step_id, StepRun.agent_id == agent_id,
                StepRun.attempt == proba,
            )
        )
    ).scalar_one_or_none()
    if wiersz is None:
        nowy = StepRun(tenant_id=run.tenant_id, run_id=run.id, step_id=step_id,
                       agent_id=agent_id, attempt=proba, status=status, reason=powod)
        if koniec:
            _zapisz_pomiar(nowy, **pomiar)
        s.add(nowy)
        return
    wiersz.status = status
    wiersz.reason = powod
    if koniec:
        _zapisz_pomiar(wiersz, **pomiar)


async def kroki_runu(s: AsyncSession, run: Run) -> list[StepRun]:
    return list(
        (
            await s.execute(
                select(StepRun)
                .where(StepRun.run_id == run.id, StepRun.tenant_id == run.tenant_id)
                .order_by(StepRun.step_id, StepRun.agent_id, StepRun.attempt)
            )
        ).scalars().all()
    )


def ostatnie_proby(wiersze: Sequence[StepRun]) -> dict[tuple[str, str], StepRun]:
    """Ostatnia proba kazdej pary (step_id, agent_id); pozniejsza zastepuje wczesniejsza.

    `wiersze` w porzadku `kroki_runu` (rosnaco po probie)."""
    return {(w.step_id, w.agent_id): w for w in wiersze}


async def nieudane_kroki(
    s: AsyncSession, run: Run, wiersze: Sequence[StepRun] | None = None,
    z_konsensusem: Sequence[str] | None = None,
) -> list[str]:
    """Posortowane `step_id` krokow, ktorych ostatnia proba (ktoregos agenta) jest `failed`.

    `wiersze`: juz przeczytane `kroki_runu` tego runu; bez nich funkcja czyta je sama.
    `z_konsensusem`: kroki ze spelnionym `consensus` wg runnera (HAR-320); wypadaja z listy tylko,
    gdy maja wsrod ostatnich prob wiersz `finished` (evidence_required).
    Porazka wiersza z pustym `agent_id` (pseudokrok silnika) nigdy nie wypada z listy."""
    ostatnie = ostatnie_proby(await kroki_runu(s, run) if wiersze is None else wiersze)
    zdane = {k for (k, _), w in ostatnie.items() if w.status == StepStatus.finished}
    wybaczone = zdane.intersection(z_konsensusem or ())
    return sorted({
        krok for (krok, agent), w in ostatnie.items()
        if w.status == StepStatus.failed and (not agent or krok not in wybaczone)
    })


# Lista dozwolona: kazdy nowy `StepStatus` domyslnie nie jest dowodem ukonczenia.
# `failed` rozstrzyga `nieudane_kroki` (pierwszenstwo przed brakiem dowodu).
_STANY_DOWODU = frozenset({StepStatus.finished, StepStatus.skipped, StepStatus.failed})


def brak_dowodu_ukonczenia(wiersze: Sequence[StepRun]) -> bool:
    """Brak dowodu ukonczenia (`evidence_required`): run bez zadnego kroku albo z ostatnia
    proba kroku inna niz `finished`/`skipped`/`failed`. Brak wierszy to brak dowodu."""
    ostatnie = ostatnie_proby(wiersze)
    return not ostatnie or any(w.status not in _STANY_DOWODU for w in ostatnie.values())
