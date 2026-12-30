"""Zaleznosci krokow runu (HAR-213) z `workflow.yaml` w katalogu runu, czytanego przez runnera.

To wersja definicji, na ktorej run wystartowal, nie plik z kopii roboczej. Brak danych to blad,
nigdy pusta lista: UI nie moze z niej wnioskowac, ze kroki sa rownolegle.
"""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from . import artefakty
from .errors import StanNiemozliwy
from .workflow import ma_bledy, wczytaj_workflow_z_tekstu
from .zapytania_runnera import Wyslij

PLIK = "workflow.yaml"


async def zaleznosci_krokow(
    s: AsyncSession, tenant_id: str, run_id: str, polaczone: frozenset[str], wyslij: Wyslij,
) -> list[dict]:
    """`[{"id", "needs"}]` w kolejnosci z pliku."""
    plik = await artefakty.artefakt_runu(s, tenant_id, run_id, PLIK, polaczone, wyslij)
    if plik["truncated"]:   # przed parsowaniem: sam poczatek pliku bywa poprawnym workflow
        raise StanNiemozliwy("definicja workflow runu jest obcieta, brak danych o zaleznosciach")
    workflow, problemy = wczytaj_workflow_z_tekstu(plik["text"])
    if workflow is None or ma_bledy(problemy) or not workflow.kroki:
        raise StanNiemozliwy("definicja workflow runu ma bledy, brak danych o zaleznosciach")
    return [{"id": k.id, "needs": k.needs} for k in workflow.kroki]
