"""Trasy zespolu i zaproszen (HAR-217). Reguly w services/dostep.py, zespol.py, sesje.py."""
from __future__ import annotations

from dataclasses import asdict
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Response
from sqlalchemy.ext.asyncio import AsyncSession

from cockpit.db.session import get_session
from cockpit.services import dostep, sesje
from cockpit.services import zespol as uslugi
from cockpit.services.dostep import Kontekst
from cockpit.services.errors import NieZnaleziono
from cockpit.services.sesje import KontekstUzytkownika

from .schematy import (
    AktywnyZespolIn,
    CzlonekZespolu,
    PrzeniesienieWlasnosciIn,
    PrzyjeteZaproszenie,
    PrzyjmijZaproszenieIn,
    TokenCsrf,
    ZaproszenieIn,
    ZaproszenieOczekujace,
    ZaproszenieWystawione,
    ZespolUzytkownika,
    ZmianaRoliIn,
    odpowiedzi_bledow,
)
from .zaleznosci import (
    identyfikator_sesji, kontekst_sesji, kontekst_uzytkownika,
    kontekst_zapisu_zespolu,
)

router = APIRouter(prefix="/api")

Id = Annotated[str, Path(max_length=36, pattern=r"^[^\x00]*$")]


def _czlonek(w: dict[str, Any]) -> CzlonekZespolu:
    return CzlonekZespolu(**{**w, "dolaczyl_at": sesje.na_utc(w["dolaczyl_at"])})


@router.get("/zespoly", response_model=list[ZespolUzytkownika],
            responses=odpowiedzi_bledow(401))
async def moje_zespoly(
    u: KontekstUzytkownika = Depends(kontekst_uzytkownika),
    s: AsyncSession = Depends(get_session),
) -> Any:
    return await dostep.lista_zespolow(s, u.user_id, u.tenant_id)


@router.get("/zespoly/token", response_model=TokenCsrf, responses=odpowiedzi_bledow(401))
async def token_csrf(
    _: KontekstUzytkownika = Depends(kontekst_uzytkownika),
    identyfikator: str = Depends(identyfikator_sesji),
    s: AsyncSession = Depends(get_session),
) -> TokenCsrf:
    # bez czlonkostwa /api/konto/ja daje 403, a token CSRF front trzyma tylko w pamieci
    return TokenCsrf(csrf=await sesje.odnow_csrf(s, identyfikator))


@router.post("/zespoly/aktywny", status_code=204, response_model=None,
             responses=odpowiedzi_bledow(401, 403, 404, 422))
async def przelacz_zespol(
    body: AktywnyZespolIn,
    u: KontekstUzytkownika = Depends(kontekst_uzytkownika),
    identyfikator: str = Depends(identyfikator_sesji),
    s: AsyncSession = Depends(get_session),
) -> Response:
    await sesje.przelacz_zespol(s, identyfikator, u.user_id, body.zespol_id)
    return Response(status_code=204)


@router.post("/zaproszenia/przyjmij", response_model=PrzyjeteZaproszenie,
             responses=odpowiedzi_bledow(401, 403, 404, 422))
async def przyjmij_zaproszenie(
    body: PrzyjmijZaproszenieIn,
    u: KontekstUzytkownika = Depends(kontekst_uzytkownika),
    identyfikator: str = Depends(identyfikator_sesji),
    s: AsyncSession = Depends(get_session),
) -> PrzyjeteZaproszenie:
    return PrzyjeteZaproszenie(
        zespol_id=await uslugi.przyjmij(s, identyfikator, u.user_id, body.token))


@router.get("/zespol/czlonkowie", response_model=list[CzlonekZespolu],
            responses=odpowiedzi_bledow(401, 403))
async def czlonkowie(
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> list[CzlonekZespolu]:
    return [_czlonek(w) for w in await dostep.lista_czlonkow(s, k)]


@router.patch("/zespol/czlonkowie/{user_id}", response_model=CzlonekZespolu,
              responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def zmien_role_czlonka(
    user_id: Id,
    body: ZmianaRoliIn,
    k: Kontekst = Depends(kontekst_zapisu_zespolu),
    s: AsyncSession = Depends(get_session),
) -> CzlonekZespolu:
    await dostep.zmien_role(s, k, user_id, body.rola)
    wiersze = await dostep.lista_czlonkow(s, k, user_id)
    if not wiersze:   # usuniety tuz po zapisie roli
        raise NieZnaleziono("członek nieznany")
    return _czlonek(wiersze[0])


async def usun_czlonka(
    user_id: Id,
    k: Kontekst = Depends(kontekst_zapisu_zespolu),
    s: AsyncSession = Depends(get_session),
) -> Response:
    await dostep.usun_czlonka(s, k, user_id)
    return Response(status_code=204)


@router.post("/zespol/opusc", status_code=204, response_model=None,
             responses=odpowiedzi_bledow(401, 403, 409))
async def opusc_zespol(
    k: Kontekst = Depends(kontekst_zapisu_zespolu),
    s: AsyncSession = Depends(get_session),
) -> Response:
    await dostep.opusc(s, k)
    return Response(status_code=204)


@router.post("/zespol/wlasnosc", status_code=204, response_model=None,
             responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def przenies_wlasnosc(
    body: PrzeniesienieWlasnosciIn,
    k: Kontekst = Depends(kontekst_zapisu_zespolu),
    s: AsyncSession = Depends(get_session),
) -> Response:
    await dostep.przenies_wlasnosc(s, k, body.user_id)
    return Response(status_code=204)


@router.get("/zespol/zaproszenia", response_model=list[ZaproszenieOczekujace],
            responses=odpowiedzi_bledow(401, 403))
async def zaproszenia(
    k: Kontekst = Depends(kontekst_sesji),
    s: AsyncSession = Depends(get_session),
) -> list[ZaproszenieOczekujace]:
    return [
        ZaproszenieOczekujace(
            id=z.id, email=z.email, rola=z.rola.value, wygasa_at=sesje.na_utc(z.wygasa_at))
        for z in await uslugi.oczekujace(s, k)
    ]


@router.post("/zespol/zaproszenia", status_code=201, response_model=ZaproszenieWystawione,
             responses=odpowiedzi_bledow(401, 403, 409, 422))
async def zapros(
    body: ZaproszenieIn,
    k: Kontekst = Depends(kontekst_zapisu_zespolu),
    s: AsyncSession = Depends(get_session),
) -> ZaproszenieWystawione:
    return ZaproszenieWystawione(**asdict(await uslugi.zapros(s, k, body.email, body.rola)))


@router.post("/zespol/zaproszenia/{id}/ponow", response_model=ZaproszenieWystawione,
             responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
async def ponow_zaproszenie(
    id: Id,
    k: Kontekst = Depends(kontekst_zapisu_zespolu),
    s: AsyncSession = Depends(get_session),
) -> ZaproszenieWystawione:
    return ZaproszenieWystawione(**asdict(await uslugi.ponow(s, k, id)))


async def odwolaj_zaproszenie(
    id: Id,
    k: Kontekst = Depends(kontekst_zapisu_zespolu),
    s: AsyncSession = Depends(get_session),
) -> Response:
    await uslugi.odwolaj(s, k, id)
    return Response(status_code=204)


# `add_api_route` zamiast `@router.delete`: check_layers traktuje `.delete(` w api/ jako zapytanie
router.add_api_route(
    "/zespol/czlonkowie/{user_id}", usun_czlonka, methods=["DELETE"], status_code=204,
    response_model=None, responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
router.add_api_route(
    "/zespol/zaproszenia/{id}", odwolaj_zaproszenie, methods=["DELETE"], status_code=204,
    response_model=None, responses=odpowiedzi_bledow(401, 403, 404, 409, 422))
