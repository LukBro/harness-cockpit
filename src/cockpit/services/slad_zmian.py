"""Slad zapisow narzedzi obok `git diff` przy odbiorze runu (HAR-266). Tylko odczyt.

Zapis to wylacznie zdarzenie `hook:PostToolUse` ze sciezka (udany Write/Edit/MultiEdit/
NotebookEdit). `poza_sladem` to pliki z diffu, ktorych zadne z tych narzedzi nie zapisalo.
Nie wykrywamy: zmian przez Bash w pliku zapisanym tez narzedziem, kolizji z udzialem zmian
przez Bash oraz zmian przez Bash w plikach ignorowanych przez .gitignore.
Kolizja ostrzega, niczego nie blokuje.
"""
from __future__ import annotations

import math
import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cockpit.db.models import Event

from .runs import KIND_ZAPISU_NARZEDZIEM

_START = "step_started"
_KONCE = ("step_finished", "step_failed")

_CYTOWANA_NA_KONCU = re.compile(r'"((?:[^"\\]|\\.)*)"$')
_SEKWENCJA = re.compile(rb'\\([0-7]{3}|[abtnvfr"\\])')
_ZNAKI = {b"a": b"\a", b"b": b"\b", b"t": b"\t", b"n": b"\n", b"v": b"\v", b"f": b"\f",
          b"r": b"\r", b'"': b'"', b"\\": b"\\"}


def _bajt(m: re.Match[bytes]) -> bytes:
    kod = m.group(1)
    return _ZNAKI[kod] if kod in _ZNAKI else bytes([int(kod, 8) & 0xFF])


def _nazwa_z_naglowka(reszta: str) -> str:
    """Nazwa pliku z reszty linii `diff --git`. Nierozpoznany naglowek zwraca cala reszte:
    plik ma byc widoczny jako poza sladem, nie zniknac po cichu."""
    cytowana = _CYTOWANA_NA_KONCU.search(reszta)
    if cytowana:
        surowa = _SEKWENCJA.sub(_bajt, cytowana.group(1).encode(errors="replace"))
        return surowa.decode(errors="replace").removeprefix("b/")
    # obie nazwy sa rowne (diff-index bez wykrywania zmian nazw), wiec nazwa moze miec ` b/`
    nazwa = reszta[2:2 + (len(reszta) - 5) // 2]
    if reszta == f"a/{nazwa} b/{nazwa}":
        return nazwa
    return reszta.rpartition(" b/")[2] or reszta


def _pliki_z_diffu(diff: str) -> set[str]:
    # split("\n"), nie splitlines(): U+2028 w tresci pliku nie moze udawac naglowka
    return {
        nazwa for linia in diff.split("\n")
        if linia.startswith("diff --git ") and (nazwa := _nazwa_z_naglowka(linia[11:]))
    }


def _przedzialy(zdarzenia: list) -> dict[str, list[tuple[int, float]]]:
    """step_id -> przedzialy (seq startu, seq konca); bez konca krok liczy sie jako pracujacy.
    `agent_id` paruje start z koncem (warianty fanoutu)."""
    otwarte: dict[tuple[str, str], int] = {}
    wynik: dict[str, list[tuple[int, float]]] = {}
    for z in zdarzenia:
        if z.kind != _START and z.kind not in _KONCE:
            continue
        klucz = (z.step_id, z.agent_id)
        start = otwarte.pop(klucz, None)
        if start is not None:
            wynik.setdefault(z.step_id, []).append((start, z.seq))
        if z.kind == _START:
            otwarte[klucz] = z.seq
    for (krok, _), start in otwarte.items():
        wynik.setdefault(krok, []).append((start, math.inf))
    return wynik


def _nakladaja_sie(a: list[tuple[int, float]], b: list[tuple[int, float]]) -> bool:
    return any(s1 < k2 and s2 < k1 for s1, k1 in a for s2, k2 in b)


async def slad_zmian(s: AsyncSession, run_id: str, tenant_id: str, diff: str) -> dict:
    zdarzenia = (await s.execute(
        select(Event.seq, Event.kind, Event.step_id, Event.agent_id, Event.dane)
        .where(
            Event.tenant_id == tenant_id, Event.run_id == run_id,
            Event.kind.in_((KIND_ZAPISU_NARZEDZIEM, _START, *_KONCE)),
        )
        .order_by(Event.seq)
    )).all()

    # dict jako zbior z kolejnoscia pierwszego zapisu
    zapisy = dict.fromkeys(
        (z.dane["sciezka"], z.step_id, z.agent_id) for z in zdarzenia
        if z.kind == KIND_ZAPISU_NARZEDZIEM and z.dane and "sciezka" in z.dane
    )
    przedzialy = _przedzialy(zdarzenia)
    piszacy: dict[str, set[str]] = {}
    for sciezka, krok, _ in zapisy:
        piszacy.setdefault(sciezka, set()).add(krok)
    kolizje = []
    for sciezka, kroki in piszacy.items():
        kolidujace = sorted(
            a for a in kroki
            if any(a != b and _nakladaja_sie(przedzialy.get(a, []), przedzialy.get(b, []))
                   for b in kroki)
        )
        if kolidujace:
            kolizje.append({"sciezka": sciezka, "kroki": kolidujace})
    return {
        "zapisy": [
            {"sciezka": p, "step_id": krok, "agent_id": agent} for p, krok, agent in zapisy
        ],
        "poza_sladem": sorted(_pliki_z_diffu(diff) - piszacy.keys()),
        "kolizje": kolizje,
    }
