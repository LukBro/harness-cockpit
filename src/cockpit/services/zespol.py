"""Zaproszenia do zespolu (HAR-217): wystawienie, ponowienie, odwolanie, przyjecie.

Token zyje wylacznie w linku (fragment `#zaproszenie=`); w bazie tylko jego sha256.
Kazda zmiana stanu zaproszenia to UPDATE z warunkiem w samym zapisie, pod blokada
zespolu (`dostep.zablokuj_zespol`). Reguly rol sa w services/dostep.py.
"""
from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from cockpit.db.models import Membership, User, Zaproszenie
from cockpit.services import dostep, konta, poczta, reset_hasla, sesje
from cockpit.services.dostep import Kontekst, Uprawnienie
from cockpit.services.errors import (
    BladPoczty, NiespojneDane, NieZnaleziono, StanNiemozliwy, Zabronione,
)

logger = logging.getLogger(__name__)

WAZNOSC = timedelta(days=7)
KOMUNIKAT_LINKU = "zaproszenie jest nieprawidłowe, wygasło albo zostało już użyte"
_NIEZNANE = "zaproszenie nieznane"
_TEMAT = "Zaproszenie do zespołu w Harness Cockpit"


@dataclass(frozen=True)
class Wystawione:
    id: str
    link: str
    wyslano: bool


def _czynne(tenant_id: str) -> tuple:
    return (
        Zaproszenie.tenant_id == tenant_id,
        Zaproszenie.przyjete_at.is_(None),
        Zaproszenie.odwolane_at.is_(None),
    )


def _kolizja(blad: IntegrityError, ograniczenie: str, kolumny: str) -> bool:
    # PostgreSQL podaje nazwe ograniczenia, SQLite kolumny
    return ograniczenie in str(blad.orig) or kolumny in str(blad.orig)


async def _wyslij(email: str, identyfikator: str, token: str) -> Wystawione:
    adres = reset_hasla._adres_publiczny()
    link = f"{adres}/#zaproszenie={token}"
    wyslano = False
    if adres:   # link wzgledny w liscie nigdzie nie prowadzi
        tresc = (
            "Zapraszamy do zespołu w Harness Cockpit.\n\n"
            f"Przyjmij zaproszenie tym linkiem (jednorazowy, ważny {WAZNOSC.days} dni):\n{link}\n"
        )
        try:
            await poczta.wyslij(email, _TEMAT, tresc)
            wyslano = True
        except BladPoczty:
            logger.warning("wysylka zaproszenia nie powiodla sie")
    return Wystawione(identyfikator, link, wyslano)


async def zapros(s: AsyncSession, kontekst: Kontekst, email: str, rola: str) -> Wystawione:
    kontekst = await dostep.zablokuj_i_odswiez(s, kontekst)
    dostep.wymagaj_zaproszenia(kontekst, rola)
    adres = konta._normalizuj(email)
    # lower() potrafi wydluzyc napis ponad String(320); NUL wywraca PostgreSQL
    if "@" not in adres or not adres.isprintable() or len(adres) > 320:
        raise NiespojneDane("nieprawidłowy adres e-mail")
    czlonek = await s.execute(
        select(Membership.id)
        .join(User, User.id == Membership.user_id)
        .where(Membership.tenant_id == kontekst.tenant_id, User.email == adres)
    )
    if czlonek.first() is not None:
        raise StanNiemozliwy("ta osoba już należy do zespołu")
    moje = dostep.zarzadzane_role(kontekst)
    obecne = (await s.execute(
        select(Zaproszenie.rola).where(*_czynne(kontekst.tenant_id), Zaproszenie.email == adres)
    )).scalar_one_or_none()
    if obecne is not None and obecne not in moje:
        raise Zabronione("ten adres ma zaproszenie na rolę, którą zarządza tylko właściciel")
    teraz = sesje.teraz()
    await s.execute(
        update(Zaproszenie)
        .where(*_czynne(kontekst.tenant_id), Zaproszenie.email == adres)
        .values(odwolane_at=teraz)
    )
    token = secrets.token_urlsafe(32)
    nowe = Zaproszenie(
        tenant_id=kontekst.tenant_id, email=adres, rola=rola, token_skrot=sesje.skrot(token),
        created_at=teraz, wygasa_at=teraz + WAZNOSC,
    )
    s.add(nowe)
    try:
        await s.commit()
    except IntegrityError as e:
        if not _kolizja(e, "uq_zaproszenie_czynne", "zaproszenie.tenant_id, zaproszenie.email"):
            raise
        await s.rollback()
        raise StanNiemozliwy("ten adres właśnie dostał inne zaproszenie, spróbuj ponownie") from None
    return await _wyslij(adres, nowe.id, token)


async def oczekujace(s: AsyncSession, kontekst: Kontekst) -> list[Zaproszenie]:
    dostep.wymagaj(kontekst, Uprawnienie.zaproszenia_i_role)
    wiersze = await s.execute(
        select(Zaproszenie)
        .where(*_czynne(kontekst.tenant_id))
        .order_by(Zaproszenie.created_at, Zaproszenie.id)
    )
    return list(wiersze.scalars().all())


async def _zmien_czynne(s: AsyncSession, kontekst: Kontekst, id_: str, **wartosci) -> str:
    """Zapis w czynnym zaproszeniu wlasnego zespolu; zwraca jego adres."""
    kontekst = await dostep.zablokuj_i_odswiez(s, kontekst)
    dostep.wymagaj(kontekst, Uprawnienie.zaproszenia_i_role)
    wiersz = (await s.execute(
        select(Zaproszenie.email, Zaproszenie.rola)
        .where(*_czynne(kontekst.tenant_id), Zaproszenie.id == id_)
    )).one_or_none()
    if wiersz is None:
        raise NieZnaleziono(_NIEZNANE)
    dostep.wymagaj_zaproszenia(kontekst, wiersz.rola)   # rola zaproszenia nigdy sie nie zmienia
    zmienione = await s.execute(
        update(Zaproszenie)
        .where(*_czynne(kontekst.tenant_id), Zaproszenie.id == id_)
        .values(**wartosci)
    )
    if zmienione.rowcount != 1:
        await s.rollback()
        raise NieZnaleziono(_NIEZNANE)
    await s.commit()
    return wiersz.email


async def ponow(s: AsyncSession, kontekst: Kontekst, id_: str) -> Wystawione:
    token = secrets.token_urlsafe(32)
    email = await _zmien_czynne(
        s, kontekst, id_, token_skrot=sesje.skrot(token), wygasa_at=sesje.teraz() + WAZNOSC)
    return await _wyslij(email, id_, token)


async def odwolaj(s: AsyncSession, kontekst: Kontekst, id_: str) -> None:
    await _zmien_czynne(s, kontekst, id_, odwolane_at=sesje.teraz())


async def przyjmij(s: AsyncSession, identyfikator: str, user_id: str, token: str) -> str:
    """Zuzywa zaproszenie, zaklada czlonkostwo i przelacza te sesje; zwraca id zespolu."""
    try:
        skrot = sesje.skrot(token)
    except UnicodeEncodeError:   # samotny surogat: taki token nie mogl wyjsc z kokpitu
        raise NieZnaleziono(KOMUNIKAT_LINKU) from None
    # jedyne zapytanie bez tenant_id: zespol poznajemy dopiero po skrocie tokenu
    z = (await s.execute(
        select(Zaproszenie.id, Zaproszenie.tenant_id, Zaproszenie.email, Zaproszenie.rola)
        .where(Zaproszenie.token_skrot == skrot)
    )).one_or_none()
    if z is None:
        raise NieZnaleziono(KOMUNIKAT_LINKU)
    adres = (await s.execute(select(User.email).where(User.id == user_id))).scalar_one()
    if adres != z.email:
        raise Zabronione("zaproszenie wystawiono na inny adres e-mail")
    await dostep.zablokuj_zespol(s, z.tenant_id)   # jeszcze nie czlonek: bez odczytu roli
    teraz = sesje.teraz()
    zuzyte = await s.execute(
        update(Zaproszenie)
        .where(
            *_czynne(z.tenant_id), Zaproszenie.id == z.id,
            Zaproszenie.token_skrot == skrot,   # rownolegle "wyslij ponownie" zmienia token
            Zaproszenie.wygasa_at > teraz,
        )
        .values(przyjete_at=teraz)
    )
    if zuzyte.rowcount != 1:
        await s.rollback()
        raise NieZnaleziono(KOMUNIKAT_LINKU)
    try:
        async with s.begin_nested():
            s.add(Membership(tenant_id=z.tenant_id, user_id=user_id, rola=z.rola))
    except IntegrityError as e:   # juz czlonek: link zuzyty, rola bez zmian
        if not _kolizja(e, "uq_membership_tenant_user", "membership.tenant_id, membership.user_id"):
            raise
    await sesje.ustaw_zespol(s, identyfikator, z.tenant_id)
    await s.commit()
    return z.tenant_id
