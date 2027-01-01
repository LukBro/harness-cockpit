"""Trasy powiadomien (HAR-218). Reguly zyja w services/powiadomienia.py."""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Response
from sqlalchemy.ext.asyncio import AsyncSession

from cockpit.db.session import get_session
from cockpit.services import dostep, powiadomienia
from cockpit.services.dostep import Kontekst, Uprawnienie

from .schematy import (
    ListaPowiadomien,
    UstawieniaPowiadomien,
    UstawieniaPowiadomienZapisane,
    odpowiedzi_bledow,
)
from .zaleznosci import kontekst_sesji

router = APIRouter(prefix="/api/powiadomienia")

# Zapisy dotycza wylacznie wlasnych danych, wiec wystarcza `podglad` (ma go takze obserwator).


@router.get("", response_model=ListaPowiadomien, responses=odpowiedzi_bledow(401, 403))
async def lista(
    k: Kontekst = Depends(kontekst_sesji), s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await powiadomienia.lista(s, k.tenant_id, k.user_id)


@router.post("/{id}/przeczytane", status_code=204, response_model=None,
             responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def przeczytane(
    id: Annotated[str, Path(max_length=36)],
    k: Kontekst = Depends(kontekst_sesji), s: AsyncSession = Depends(get_session),
) -> Response:
    dostep.wymagaj(k, Uprawnienie.podglad)
    await powiadomienia.oznacz_przeczytane(s, k.tenant_id, k.user_id, id)
    return Response(status_code=204)


@router.get("/ustawienia", response_model=UstawieniaPowiadomienZapisane,
            responses=odpowiedzi_bledow(401, 403))
async def odczytaj_ustawienia(
    k: Kontekst = Depends(kontekst_sesji), s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await powiadomienia.ustawienia(s, k.tenant_id, k.user_id)


@router.put("/ustawienia", response_model=UstawieniaPowiadomienZapisane,
            responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def zapisz_ustawienia(
    body: UstawieniaPowiadomien,
    k: Kontekst = Depends(kontekst_sesji), s: AsyncSession = Depends(get_session),
) -> Any:
    dostep.wymagaj(k, Uprawnienie.podglad)
    return await powiadomienia.zapisz_ustawienia(s, k.tenant_id, k.user_id, body.model_dump())
