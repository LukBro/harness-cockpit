"""Warianty kroku z `consensus` do obejrzenia (HAR-215), tylko odczyt.

Ostatnia proba kroku: model, backend i sciezka ze zdarzen `context_manifest`, werdykt ze zdarzen
konca wariantu, status i powod z zapisanych wierszy kroku. Brak danych to None, nigdy zgadywanie.
"""
from __future__ import annotations

from collections import Counter

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cockpit.db.models import Event, StepStatus

from . import graf_runu, kroki, runs
from .errors import NieZnaleziono, PlikPozaZakresem, StanNiemozliwy
from .workflow import Krok, Preset, zastosuj_preset
from .zapytania_runnera import Wyslij


def _status(stany: set[StepStatus], krok: Krok | None) -> str | None:
    """Stan kroku z zapisanych wierszy wariantow; None, gdy same wiersze go nie rozstrzygaja."""
    if stany & {StepStatus.running, StepStatus.waiting}:
        return "w_toku"
    if stany == {StepStatus.finished}:
        return "zdany"
    if stany == {StepStatus.failed}:
        return "nieudany"
    if krok is None:
        return None
    # mieszane: przy niespelnionym `consensus` silnik konczy porazka wszystkie warianty, wiec
    # zdany wiersz obok nieudanego to zdany krok; bez `consensus` jeden nieudany oblewa krok
    return "zdany" if krok.consensus is not None else "nieudany"


def _oznacz_odstajace(warianty: list[dict], zdane: set[str]) -> int | None:
    """Ustawia `odstaje` i zwraca liczebnosc najwiekszej grupy glosow; bez glosow None.

    Glosuja tylko warianty z `zdane` (wiersz `finished`), ale wzgledem ich grupy oznaczany jest
    kazdy wariant ze znanym werdyktem, takze nieudany.
    Przy remisie najwiekszych grup nikt nie jest oznaczony ani jako zgodny, ani jako odstajacy."""
    grupy = Counter(w["werdykt"].casefold() for w in warianty
                    if w["werdykt"] is not None and w["agent_id"] in zdane)
    if not grupy:
        return None
    zgodne = max(grupy.values())
    najwieksze = [g for g, liczba in grupy.items() if liczba == zgodne]
    if len(najwieksze) == 1:
        for w in warianty:
            if w["werdykt"] is not None:
                w["odstaje"] = w["werdykt"].casefold() != najwieksze[0]
    return zgodne


async def konsensus_kroku(
    s: AsyncSession, tenant_id: str, run_id: str, step_id: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> dict:
    """Run cudzy albo nieznany i krok bez wariantow to NieZnaleziono, bez pytania runnera."""
    run = await runs.run_dla_najemcy(s, run_id, tenant_id)
    wiersze = [w for w in await kroki.kroki_runu(s, run) if w.step_id == step_id]
    proba = max((w.attempt for w in wiersze), default=None)
    # pominiety krok ma wiersz, ale zaden wariant w nim nie biegl
    wiersze = [w for w in wiersze if w.attempt == proba and w.status != StepStatus.skipped]
    if not wiersze:
        raise NieZnaleziono("krok nie ma wariantów w tym runie")
    warianty = {
        w.agent_id: {"agent_id": w.agent_id, "model": None, "backend": None, "werdykt": None,
                     "powod": w.reason or None, "sciezka": None, "odstaje": None}
        for w in sorted(wiersze, key=lambda w: (len(w.agent_id), w.agent_id))   # a2 przed a10
    }
    zdarzenia = (await s.execute(
        select(Event.kind, Event.agent_id, Event.attempt, Event.dane).where(
            Event.run_id == run.id, Event.tenant_id == tenant_id, Event.step_id == step_id,
            Event.kind.in_((runs.KIND_MANIFESTU, "step_finished", "step_failed")),
        ).order_by(Event.seq)
    )).all()
    for kind, agent_id, attempt, dane in zdarzenia:
        wariant = warianty.get(agent_id)
        # brak numeru proby to proba 1, jak w wierszach krokow
        if wariant is None or (1 if attempt is None else attempt) != proba:
            continue
        dane = dane or {}
        if kind == runs.KIND_MANIFESTU:
            wariant.update(model=dane.get("model_profilu"),backend=dane.get("backend"),
                           sciezka=dane.get("artefakt"))
        else:
            wariant["werdykt"] = dane.get("verdict")
    lista = list(warianty.values())
    stany = {w.status for w in wiersze}
    try:
        workflow = await graf_runu.definicja_runu(s, tenant_id, run.id, polaczone, wyslij)
        # plik runu jest sprzed presetu; K i N liczy sie tak, jak biegl silnik (HAR-248)
        workflow, _ = zastosuj_preset(workflow, run.preset or Preset.standardowy)   # NULL: run sprzed presetow
        krok = next((k for k in workflow.kroki if k.id == step_id), None)
    except (StanNiemozliwy, NieZnaleziono, PlikPozaZakresem):
        krok = None     # runner offline, brak albo zly plik: K i N to brak danych
    # zwykly krok z jednym agentem nie ma wariantow; `consensus` z fanout 1 tez glosuje
    if krok is not None and krok.consensus is None and set(warianty) == {step_id}:
        raise NieZnaleziono("krok nie ma wariantów w tym runie")
    wynik = {"step_id": step_id, "k": None, "n": None, "status": _status(stany, krok),
             "zgodne": _oznacz_odstajace(
                 lista, {w.agent_id for w in wiersze if w.status == StepStatus.finished}),
             "warianty": lista}
    if krok is not None:
        wynik["k"] = krok.consensus
        # `foreach` ma tyle wariantow, ile pozycji listy, a nie `fanout`
        wynik["n"] = len(lista) if krok.foreach is not None else krok.fanout
    return wynik
