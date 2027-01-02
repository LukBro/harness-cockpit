"""Plan wykonania grafu krokow: needs, pominiecia, porazka galezi (HAR-43).

Czysta funkcja, bez I/O: z workflow, rejestru, capabilities runnera i stanow krokow
mowi, ktore kroki wystartowac, ktore pominac (i dlaczego) oraz czy run jest skonczony.
Pominiecie propaguje sie w jednym wywolaniu do punktu stalego.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum

from cockpit.services.skills import Rejestr
from cockpit.services.workflow import Workflow
from cockpit.services.workflow_walidacja import kaskada_pominiec, producenci_wejsc


class StanKroku(StrEnum):
    OCZEKUJE = "oczekuje"
    W_TOKU = "w_toku"
    ZAKONCZONY = "zakonczony"
    NIEUDANY = "nieudany"
    POMINIETY = "pominiety"


class PowodPominiecia(StrEnum):
    """Zamknieta lista D4; `PUSTY_FOREACH` zarezerwowany dla foreach, graf go nie zwraca."""

    BRAK_CAPABILITY = "brak_capability"
    PUSTY_FOREACH = "pusty_foreach"
    BRAK_WEJSCIA = "brak_wejscia"
    ZALEZNOSC_NIEUDANA = "zaleznosc_nieudana"
    WYLACZONY_PRESETEM = "wylaczony_presetem"    # HAR-248


@dataclass(frozen=True)
class Plan:
    do_startu: list[str]
    do_pominiecia: dict[str, str]
    powody: dict[str, PowodPominiecia]
    # kroki pominiete przez preset (takze kaskadowo); nie dostarczyly artefaktow
    pominiete_presetem: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Podsumowanie:
    skonczony: bool
    nieudane: list[str]


def _przodkowie(start: str, needs: Mapping[str, list[str]]) -> set[str]:
    """Domkniecie przechodnie `needs` od `start`, bez `start`."""
    odwiedzeni: set[str] = set()
    stos = list(needs[start])
    while stos:
        id_kroku = stos.pop()
        if id_kroku in odwiedzeni:
            continue
        odwiedzeni.add(id_kroku)
        stos.extend(needs[id_kroku])
    return odwiedzeni


def kroki_do_powtorzenia(workflow: Workflow, cel: str, krok: str) -> list[str]:
    """Kroki petli naprawczej: sciezka `needs` od `cel` do nieudanego `krok` (HAR-109, D28).

    Zwraca kroki z `{krok} + przodkowie(krok)`, ktore sa `cel` albo maja `cel` wsrod przodkow,
    w kolejnosci `workflow.kroki`. `cel` musi byc przodkiem `krok` (nie nim samym); inaczej
    `ValueError`."""
    needs = {k.id: list(k.needs) for k in workflow.kroki}
    if krok not in needs:
        raise ValueError(f"nieznany krok: {krok}")
    if cel not in _przodkowie(krok, needs):
        raise ValueError(f"cel {cel} nie jest przodkiem kroku {krok}")
    zakres = _przodkowie(krok, needs) | {krok}
    return [
        id_kroku for id_kroku in needs
        if id_kroku in zakres and (id_kroku == cel or cel in _przodkowie(id_kroku, needs))
    ]


def nastepne(
    workflow: Workflow,
    rejestr: Rejestr,
    capabilities: Collection[str],
    stany: Mapping[str, StanKroku],
    *,
    wylaczone: Collection[str] = frozenset(),
) -> Plan:
    """Plan: kroki do startu i do pominiecia (z powodem). Planuje tylko kroki `oczekuje`."""
    ids = [krok.id for krok in workflow.kroki]
    needs = {krok.id: list(krok.needs) for krok in workflow.kroki}
    pominiecia, presetem = kaskada_pominiec(workflow, rejestr, capabilities, stany, wylaczone)
    lokalne = {i: stany.get(i, StanKroku.OCZEKUJE) for i in ids}
    lokalne.update({i: StanKroku.POMINIETY for i in pominiecia})

    zatwierdzenia = {krok.id for krok in workflow.kroki if krok.approval}
    zamkniete = (StanKroku.ZAKONCZONY, StanKroku.POMINIETY)
    producenci = producenci_wejsc(workflow, rejestr)
    trwa = (StanKroku.OCZEKUJE, StanKroku.W_TOKU)

    def gotowy(id_kroku: str) -> bool:
        """`needs` zakonczone albo pominiete. Przez krok pominiety presetem patrzymy dalej na jego
        `needs`; za krokiem pominietym z innego powodu czekamy tylko na niezamkniete zatwierdzenia
        wsrod jego przodkow (approval_required). Zawsze czekamy na producentow wejsc kroku, takze
        dalszych: inaczej czytalby plik, ktorego autor jeszcze nie zapisal (HAR-328)."""
        if any(lokalne[p] in trwa for lista in producenci[id_kroku].values() for p in lista):
            return False
        stos, widziane = list(needs[id_kroku]), set()
        while stos:
            n = stos.pop()
            if n in widziane:
                continue
            widziane.add(n)
            if lokalne[n] not in zamkniete:
                return False
            if n in presetem:
                stos.extend(needs[n])
            elif lokalne[n] == StanKroku.POMINIETY and any(
                    lokalne[p] not in zamkniete for p in _przodkowie(n, needs) & zatwierdzenia):
                return False
        return True

    return Plan(
        do_startu=[i for i in ids if lokalne[i] == StanKroku.OCZEKUJE and gotowy(i)],
        do_pominiecia={i: tekst for i, (_, tekst) in pominiecia.items()},
        powody={i: PowodPominiecia(powod.value) for i, (powod, _) in pominiecia.items()},
        pominiete_presetem=presetem,
    )


def podsumowanie(stany: Mapping[str, StanKroku]) -> Podsumowanie:
    """Run skonczony, gdy nic nie oczekuje ani nie jest w toku; lista nieudanych w kolejnosci `stany`."""
    trwa = (StanKroku.OCZEKUJE, StanKroku.W_TOKU)
    return Podsumowanie(
        skonczony=not any(stan in trwa for stan in stany.values()),
        nieudane=[i for i, stan in stany.items() if stan == StanKroku.NIEUDANY],
    )
