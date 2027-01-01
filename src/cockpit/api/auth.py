"""Trasy logowania przez Google (HAR-216). Reguly: services/google_oidc.py i konta.py.

Obie trasy otwiera przegladarka nawigacja, wiec porazka to przekierowanie z kodem w fragmencie.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from cockpit.db.session import get_session
from cockpit.services import google_oidc, konta
from cockpit.services.errors import BladLogowaniaGoogle
from cockpit.settings import settings

from .konta import _ustaw_ciasteczko
from .schematy import odpowiedzi_bledow
from .zaleznosci import trasa_publiczna

logger = logging.getLogger(__name__)

PREFIKS = "/api/auth/google"
CIASTECZKO_STARTU = "cockpit_google"
WAZNOSC_STARTU_S = 600

router = APIRouter(prefix=PREFIKS)


def _odmowa(blad: BladLogowaniaGoogle) -> RedirectResponse:
    # sam typ przyczyny: tresc wyjatku moglaby niesc token
    logger.warning("logowanie Google: %s (%s)", blad.kod, type(blad.__cause__).__name__)
    return RedirectResponse(f"/#google_blad={blad.kod}", status_code=302)


def _ciasteczko() -> dict:
    return {"path": PREFIKS, "secure": settings.ciasteczko_secure, "httponly": True,
            "samesite": "lax"}


@router.get("/start", status_code=302, response_class=RedirectResponse, response_model=None,
            dependencies=[Depends(trasa_publiczna)], responses=odpowiedzi_bledow())
async def start() -> RedirectResponse:
    try:
        adres, pamiec = await google_oidc.rozpocznij()
    except BladLogowaniaGoogle as blad:
        return _odmowa(blad)
    odp = RedirectResponse(adres, status_code=302)
    odp.set_cookie(CIASTECZKO_STARTU, pamiec, max_age=WAZNOSC_STARTU_S, **_ciasteczko())
    return odp


@router.get("/callback", status_code=302, response_class=RedirectResponse, response_model=None,
            dependencies=[Depends(trasa_publiczna)], responses=odpowiedzi_bledow(422))
async def callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    s: AsyncSession = Depends(get_session),
) -> RedirectResponse:
    try:
        kod, verifier, nonce = google_oidc.sprawdz_powrot(
            request.cookies.get(CIASTECZKO_STARTU), state, error, code)
        email = await google_oidc.zakoncz(kod, verifier, nonce)
        identyfikator, _csrf, polaczono = await konta.zaloguj_przez_google(s, email)
    except BladLogowaniaGoogle as blad:
        odp = _odmowa(blad)
    else:
        odp = RedirectResponse("/#google=polaczono" if polaczono else "/", status_code=302)
        _ustaw_ciasteczko(odp, identyfikator)
    odp.delete_cookie(CIASTECZKO_STARTU, **_ciasteczko())
    return odp
