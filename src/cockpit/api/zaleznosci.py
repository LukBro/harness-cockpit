"""Zaleznosci tras: sesja z ciasteczka i token CSRF (HAR-48).

Brak ciasteczka albo sesja niewazna to 401 (BrakDostepu); brak lub zly naglowek
CSRF przy operacji zmieniajacej stan to 403 (Zabronione). Kolejnosc: najpierw sesja.
Zapis z karty pokazujacej inny zespol niz aktywny w sesji to 409 (HAR-217).
"""
from __future__ import annotations

from fastapi import Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from cockpit.db import session as db_session
from cockpit.db.session import get_session
from cockpit.services import runs as uslugi_runow
from cockpit.services import dostep, sesje
from cockpit.services.dostep import Kontekst
from cockpit.services.errors import BrakDostepu, Zabronione

CIASTECZKO_SESJI = "cockpit_sesja"
NAGLOWEK_CSRF = "X-CSRF-Token"
NAGLOWEK_ZESPOLU = "X-Cockpit-Zespol"
METODY_BEZPIECZNE = frozenset({"GET", "HEAD"})


def identyfikator_sesji(request: Request) -> str:
    identyfikator = request.cookies.get(CIASTECZKO_SESJI)
    if not identyfikator:
        raise BrakDostepu(sesje.KOMUNIKAT_SESJI)
    return identyfikator


async def kontekst_sesji(
    request: Request,
    identyfikator: str = Depends(identyfikator_sesji),
    s: AsyncSession = Depends(get_session),
) -> Kontekst:
    return await _rozstrzygnij_kontekst(request, identyfikator, s)


async def kontekst_sesji_strumienia(
    request: Request,
    identyfikator: str = Depends(identyfikator_sesji),
) -> Kontekst:
    """To samo co `kontekst_sesji`, ale na krotkiej, wlasnej sesji bazy.

    Dla strumieni SSE: polaczenie wraca do puli, zanim strumien sie otworzy,
    zamiast byc trzymane przez zaleznosc do konca odpowiedzi (HAR-147).
    """
    async with db_session.SessionLocal() as s:
        return await _rozstrzygnij_kontekst(request, identyfikator, s)


async def _rozstrzygnij_kontekst(
    request: Request, identyfikator: str, s: AsyncSession
) -> Kontekst:
    kontekst = await sesje.rozstrzygnij(s, identyfikator)
    await _sprawdz_csrf_zapisu(request, identyfikator, s)
    if request.method not in METODY_BEZPIECZNE:
        dostep.sprawdz_aktywny_zespol(kontekst, request.headers.get(NAGLOWEK_ZESPOLU))
    return kontekst


async def kontekst_zapisu_zespolu(
    request: Request, kontekst: Kontekst = Depends(kontekst_sesji)
) -> Kontekst:
    """`kontekst_sesji` dla zapisow w `/api/zespol/*`: tu naglowek zespolu jest obowiazkowy."""
    dostep.sprawdz_aktywny_zespol(kontekst, request.headers.get(NAGLOWEK_ZESPOLU), wymagany=True)
    return kontekst


async def kontekst_uzytkownika(
    request: Request,
    identyfikator: str = Depends(identyfikator_sesji),
    s: AsyncSession = Depends(get_session),
) -> sesje.KontekstUzytkownika:
    """Sesja i CSRF bez wymogu czlonkostwa: usuniety z aktywnego zespolu nie utyka (HAR-217)."""
    kontekst = await sesje.uzytkownik_sesji(s, identyfikator)
    await _sprawdz_csrf_zapisu(request, identyfikator, s)
    return kontekst


async def _sprawdz_csrf_zapisu(request: Request, identyfikator: str, s: AsyncSession) -> None:
    if request.method not in METODY_BEZPIECZNE:
        token = request.headers.get(NAGLOWEK_CSRF)
        if not token:
            raise Zabronione("brak tokenu CSRF")
        try:
            await sesje.sprawdz_csrf(s, identyfikator, token)
        except BrakDostepu:
            raise Zabronione("nieprawidłowy token CSRF") from None


async def runner_z_tokenu(
    authorization: str | None = Header(default=None),
    s: AsyncSession = Depends(get_session),
):
    """Runner uwierzytelniony tokenem z naglowka Authorization; brak lub zly token to 401."""
    return await uslugi_runow.runner_po_tokenie(s, authorization)


def trasa_publiczna() -> None:
    """Znacznik: ta trasa swiadomie dziala bez sesji i bez tokenu runnera.

    Nic nie robi w czasie zadania. Dzieki niemu kazda trasa /api/ ma jawnie
    nazwane zabezpieczenie (`kontekst_sesji`, `kontekst_uzytkownika`, `runner_z_tokenu`
    albo ten znacznik),
    a brak zabezpieczenia da sie wykryc mechanicznie (HAR-110).
    """
