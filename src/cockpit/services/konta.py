"""Konta: rejestracja z wlasnym zespolem, logowanie argon2id, zmiana hasla (HAR-44).

BRO-115: cienka warstwa, argon2id. BRO-118: kazdy dostaje wlasny zespol.
D18: zajety adres przy rejestracji ujawniamy. Haslo nie trafia do logow ani do
komunikatow wyjatkow.
"""
from __future__ import annotations

import math
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TypeVar

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from cockpit.db.models import BlokadaLogowania, Sesja, Tenant, TokenResetu, User
from cockpit.services import sesje
from cockpit.services.dostep import Kontekst, dodaj_wlasciciela, rola_tekstem
from cockpit.services.errors import (
    BrakDostepu,
    NieprawidloweObecneHaslo,
    StanNiemozliwy,
    ZbytWieleProb,
)
from cockpit.settings import settings

KOMUNIKAT_LOGOWANIA = "nieprawidłowy adres lub hasło"
KOMUNIKAT_BLOKADY = "zbyt wiele nieudanych prób, spróbuj za {minuty} min"
MIN_DLUGOSC_HASLA = 8
_ZA_KROTKIE = "hasło musi mieć co najmniej 8 znaków"
_NIEKODOWALNE = "hasło zawiera znaki, których nie da się zapisać"
_ZAJETY_ADRES = "adres jest już zajęty"
_MA_HASLO = "konto ma już hasło, zmień je, podając obecne"
# W `haslo_skrot` konta bez hasla (HAR-216); nie jest skrotem argon2, wiec nic do niego nie pasuje
BRAK_HASLA = "brak-hasla"

T = TypeVar("T")

_HASHER = PasswordHasher()
# Skrot atrapy dla nieistniejacego adresu: wyrownuje czas odpowiedzi z istniejacym
_SKROT_ATRAPY = _HASHER.hash(secrets.token_urlsafe(32))


def _normalizuj(email: str) -> str:
    # walidator modelu dziala tylko przez ORM, a tu szukamy zapytaniem
    return email.strip().lower()


def _zgodne(skrot: str, haslo: str) -> bool:
    try:
        _HASHER.verify(skrot, haslo)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False
    return True


def _dotyczy_adresu(blad: IntegrityError) -> bool:
    # PostgreSQL podaje nazwe ograniczenia, SQLite kolumne
    opis = str(blad.orig)
    return "uq_user_email" in opis or "user.email" in opis


async def _zablokuj_konto(s: AsyncSession, warunek) -> User | None:
    # populate_existing: po blokadzie czytamy stan z bazy, nie obiekt juz wczytany w tej sesji
    return (
        await s.execute(
            select(User).where(warunek).with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def zarejestruj(
    s: AsyncSession, email: str, haslo: str, nazwa_zespolu: str | None = None
) -> User:
    user, _ = await _zaloz_konto(s, email, haslo, nazwa_zespolu, lambda _: s.commit())
    return user


async def zarejestruj_i_utworz_sesje(
    s: AsyncSession, email: str, haslo: str, nazwa_zespolu: str | None = None
) -> tuple[str, str]:
    # bez commitu pomiedzy: logowanie Google widzi konto dopiero z sesja, wiec ja uniewazni
    _, sesja = await _zaloz_konto(
        s, email, haslo, nazwa_zespolu, lambda user: sesje.utworz(s, user)
    )
    return sesja


async def _zaloz_konto(
    s: AsyncSession,
    email: str,
    haslo: str,
    nazwa_zespolu: str | None,
    zatwierdz: Callable[[User], Awaitable[T]],
) -> tuple[User, T]:
    """Konto, zespol i czlonkostwo; `zatwierdz` konczy te sama transakcje commitem."""
    adres = _normalizuj(email)
    if len(haslo) < MIN_DLUGOSC_HASLA:
        raise StanNiemozliwy(_ZA_KROTKIE)
    nazwa = ((nazwa_zespolu or "").strip() or adres)[:200]
    tenant = Tenant(name=nazwa)
    user = User(email=adres, haslo_skrot=_HASHER.hash(haslo))
    s.add(tenant)
    s.add(user)
    try:
        await s.flush()
        # czlonkostwo dopiero po flush: id zespolu i uzytkownika musza juz istniec
        dodaj_wlasciciela(s, tenant.id, user.id)
        wynik = await zatwierdz(user)
    except IntegrityError as blad:
        await s.rollback()
        if _dotyczy_adresu(blad):
            raise StanNiemozliwy(_ZAJETY_ADRES) from None
        raise
    except Exception:
        await s.rollback()
        raise
    return user, wynik


def klucz_pary(email: str, ip: str) -> str:
    # w bazie tylko skrot: ani adres, ani IP nie leza jawnie
    return sesje.skrot("para\0" + _normalizuj(email) + "\0" + ip)


def klucz_adresu(email: str) -> str:
    return sesje.skrot("adres\0" + _normalizuj(email))


def _aktywna(wiersz: BlokadaLogowania | None, teraz: datetime) -> bool:
    # scisle: dokladnie w chwili zablokowane_do blokada juz nie dziala
    return (
        wiersz is not None
        and wiersz.zablokowane_do is not None
        and sesje.na_utc(wiersz.zablokowane_do) > teraz
    )


def _zapisz_nieudana(
    s: AsyncSession,
    wiersz: BlokadaLogowania | None,
    klucz: str,
    teraz: datetime,
    limit: int,
    okno_s: int,
) -> None:
    if wiersz is None:
        wiersz = BlokadaLogowania(klucz=klucz, nieudane=1, pierwsza_at=teraz)
        s.add(wiersz)
    elif (
        sesje.na_utc(wiersz.pierwsza_at) + timedelta(seconds=okno_s) <= teraz
        or wiersz.zablokowane_do is not None
    ):
        # nowe liczenie: okno minelo albo wygasla blokada (aktywnej tu nie ma)
        wiersz.nieudane = 1
        wiersz.pierwsza_at = teraz
        wiersz.zablokowane_do = None
    else:
        wiersz.nieudane += 1
    if wiersz.nieudane >= limit:
        wiersz.zablokowane_do = teraz + timedelta(seconds=settings.logowanie_blokada_s)


async def _wiersz(s: AsyncSession, klucz: str) -> BlokadaLogowania | None:
    # FOR UPDATE: rownolegle proby tej samej pary czekaja na siebie (SQLite to ignoruje)
    return (
        await s.execute(
            select(BlokadaLogowania).where(BlokadaLogowania.klucz == klucz).with_for_update()
        )
    ).scalar_one_or_none()


async def zaloguj(s: AsyncSession, email: str, haslo: str, ip: str) -> User:
    user = await _sprawdz_logowanie(s, email, haslo, ip)
    await s.commit()
    return user


async def zaloguj_i_utworz_sesje(
    s: AsyncSession, email: str, haslo: str, ip: str
) -> tuple[str, str]:
    # bez commitu pomiedzy: blokada konta trwa do zapisu sesji, wiec zmiana hasla ja uniewazni
    user = await _sprawdz_logowanie(s, email, haslo, ip)
    return await sesje.utworz(s, user)


async def _sprawdz_logowanie(s: AsyncSession, email: str, haslo: str, ip: str) -> User:
    """Nieudana probe zatwierdza od razu; po udanej transakcja i blokada konta zostaja otwarte."""
    teraz = sesje.teraz()
    k_pary = klucz_pary(email, ip)
    k_adresu = klucz_adresu(email)
    para = await _wiersz(s, k_pary)
    adres = await _wiersz(s, k_adresu)

    koniec = [sesje.na_utc(w.zablokowane_do) for w in (para, adres) if _aktywna(w, teraz)]
    if koniec:
        # bez weryfikacji hasla i bez zmiany licznikow, takze przy poprawnym hasle
        minuty = max(1, math.ceil((max(koniec) - teraz).total_seconds() / 60))
        raise ZbytWieleProb(KOMUNIKAT_BLOKADY.format(minuty=minuty))

    # FOR UPDATE: rownolegla zmiana hasla czeka, a po niej czytamy juz nowy skrot
    user = (
        await s.execute(select(User).where(User.email == _normalizuj(email)).with_for_update())
    ).scalar_one_or_none()
    # konto bez hasla odrzuca od razu, wiec dokladamy pelny koszt argon2
    if user is None or user.haslo_skrot == BRAK_HASLA:
        _zgodne(_SKROT_ATRAPY, haslo)
    if user is None or not _zgodne(user.haslo_skrot, haslo):
        _zapisz_nieudana(
            s, para, k_pary, teraz, settings.logowanie_limit_prob, settings.logowanie_okno_s
        )
        _zapisz_nieudana(
            s,
            adres,
            k_adresu,
            teraz,
            settings.logowanie_limit_globalny,
            settings.logowanie_okno_globalne_s,
        )
        # commit przed wyjatkiem: rollback wolajacego nie moze skasowac licznika
        await s.commit()
        raise BrakDostepu(KOMUNIKAT_LOGOWANIA)
    # sukces zeruje licznik pary; licznik adresu zostaje, inaczej omijalby limit globalny
    if para is not None:
        await s.delete(para)
    if _HASHER.check_needs_rehash(user.haslo_skrot):
        user.haslo_skrot = _HASHER.hash(haslo)
    return user


async def ustaw_haslo(s: AsyncSession, user: User, nowe: str) -> None:
    """Ustawia haslo bez commitu: o transakcji decyduje wolajacy (zmiana i reset hasla)."""
    if len(nowe) < MIN_DLUGOSC_HASLA:
        raise StanNiemozliwy(_ZA_KROTKIE)
    try:
        nowe.encode("utf-8")   # argon2 koduje UTF-8; samotny surogat ("\ud800") rzucilby UnicodeEncodeError
    except UnicodeEncodeError:
        raise StanNiemozliwy(_NIEKODOWALNE) from None
    user.haslo_skrot = _HASHER.hash(nowe)
    user.haslo_zmienione_at = sesje.teraz()


async def zmien_haslo(
    s: AsyncSession, user: User, stare: str, nowe: str, biezaca_sesja_id: str
) -> None:
    # user moze pochodzic z innej sesji SQLAlchemy, wiec bierzemy go z tej
    # FOR UPDATE: polaczenie z Google w toku konczy sie przed sprawdzeniem starego hasla
    zapisany = await _zablokuj_konto(s, User.id == user.id)
    if not _zgodne(zapisany.haslo_skrot, stare):
        raise NieprawidloweObecneHaslo("nieprawidłowe hasło")
    await ustaw_haslo(s, zapisany, nowe)
    teraz = zapisany.haslo_zmienione_at
    await s.execute(
        update(Sesja)
        .where(
            Sesja.user_id == zapisany.id,
            Sesja.skrot != sesje.skrot(biezaca_sesja_id),
            Sesja.uniewazniona_at.is_(None),
        )
        .values(uniewazniona_at=teraz)
    )
    await s.commit()


async def zaloguj_przez_google(s: AsyncSession, email: str) -> tuple[str, str, bool]:
    """Adres potwierdzony przez Google; zwraca (identyfikator sesji, csrf, czy usunieto haslo).

    Jedna transakcja, zatwierdza ja dopiero `sesje.utworz`.
    """
    adres = _normalizuj(email)
    user = await _zablokuj_konto(s, User.email == adres)
    if user is None:
        tenant = Tenant(name=adres[:200])
        nowy = User(email=adres, haslo_skrot=BRAK_HASLA, email_zweryfikowany_at=sesje.teraz())
        s.add_all([tenant, nowy])
        try:
            await s.flush()
            dodaj_wlasciciela(s, tenant.id, nowy.id)
            user = nowy
        except IntegrityError as blad:
            await s.rollback()
            if not _dotyczy_adresu(blad):
                raise
            # ktos zalozyl to konto w miedzyczasie: dalej jak z istniejacym
            user = await _zablokuj_konto(s, User.email == adres)
    polaczono = user.email_zweryfikowany_at is None
    if polaczono:
        # adres byl niepotwierdzony, wiec haslo i sesje mogl zalozyc ktos obcy
        teraz = sesje.teraz()
        user.haslo_skrot = BRAK_HASLA
        user.haslo_zmienione_at = teraz
        user.email_zweryfikowany_at = teraz
        await s.execute(
            update(Sesja)
            .where(Sesja.user_id == user.id, Sesja.uniewazniona_at.is_(None))
            .values(uniewazniona_at=teraz)
        )
        await s.execute(
            update(TokenResetu)
            .where(TokenResetu.user_id == user.id, TokenResetu.uzyty_at.is_(None))
            .values(uzyty_at=teraz)
        )
    identyfikator, csrf = await sesje.utworz(s, user)
    return identyfikator, csrf, polaczono


async def dodaj_haslo(
    s: AsyncSession, user_id: str, nowe: str, identyfikator_sesji: str
) -> None:
    """Pierwsze haslo konta bez hasla; konto z haslem zmienia je tylko przez `zmien_haslo`."""
    user = await _zablokuj_konto(s, User.id == user_id)
    # kolumna, nie obiekt: sesja wczytana przed blokada siedzi w mapie tozsamosci i bywa nieaktualna
    aktywna = (
        await s.execute(
            select(Sesja.id).where(
                Sesja.skrot == sesje.skrot(identyfikator_sesji),
                Sesja.user_id == user_id,
                Sesja.uniewazniona_at.is_(None),
                Sesja.wygasa_at > sesje.teraz(),
            )
        )
    ).scalar_one_or_none()
    if user is None or aktywna is None:
        raise BrakDostepu(sesje.KOMUNIKAT_SESJI)
    if user.haslo_skrot != BRAK_HASLA:
        raise StanNiemozliwy(_MA_HASLO)
    await ustaw_haslo(s, user, nowe)
    await s.commit()


@dataclass(frozen=True)
class Profil:
    email: str
    zespol: str
    rola: str
    zespol_id: str
    ma_haslo: bool


async def profil(s: AsyncSession, kontekst: Kontekst) -> Profil:
    user = await s.get(User, kontekst.user_id)
    # filtr po tenant_id z kontekstu: nigdy "pierwszy zespol" uzytkownika
    nazwa = (
        await s.execute(select(Tenant.name).where(Tenant.id == kontekst.tenant_id))
    ).scalar_one_or_none()
    if user is None or nazwa is None:
        raise BrakDostepu(sesje.KOMUNIKAT_SESJI)
    return Profil(email=user.email, zespol=nazwa, rola=rola_tekstem(kontekst),
                  zespol_id=kontekst.tenant_id, ma_haslo=user.haslo_skrot != BRAK_HASLA)


async def zmien_haslo_uzytkownika(
    s: AsyncSession, user_id: str, stare: str, nowe: str, biezaca_sesja_id: str
) -> None:
    user = await s.get(User, user_id)
    if user is None:
        raise BrakDostepu(sesje.KOMUNIKAT_SESJI)
    await zmien_haslo(s, user, stare, nowe, biezaca_sesja_id)
