"""Powiadomienia o runach (HAR-218): rekord w aplikacji, ustawienia i przebieg poczty.

Rekord powstaje w transakcji, ktora zmienia stan runu (`dodaj`, wola `services/runs.py`).
List wychodzi osobno, z petli w tle (`wyslij_oczekujace`), nigdy z zadania HTTP.
"""
from __future__ import annotations

import copy
import logging
from datetime import datetime, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from cockpit.db.models import Membership, Powiadomienie, Run, RunStatus, Tenant, User

from . import poczta, reset_hasla
from .errors import BladPoczty, NieZnaleziono
from .sesje import na_utc

logger = logging.getLogger(__name__)

INTERWAL_WYSYLKI_S = 10      # kryterium: list w ciagu minuty od bramki
LIMIT_LISTY = 100

RODZAJ_STATUSU = {
    RunStatus.waiting: "approval",
    RunStatus.to_accept: "do_odbioru",
    RunStatus.aborted: "przerwany",
    RunStatus.failed: "nieudany",
}
OPISY = {
    "approval": "run czeka na decyzję",
    "do_odbioru": "run do odbioru",
    "przerwany": "run przerwany",
    "nieudany": "run nieudany",
}
DOMYSLNE = {
    "zdarzenia": {"approval": True, "do_odbioru": False, "przerwany": True, "nieudany": False},
    "email": True,
    "cisza": None,
}


def _czlonkostwo(tenant_id: str, user_id: str) -> tuple:
    return (Membership.tenant_id == tenant_id, Membership.user_id == user_id)


def _moje(tenant_id: str, user_id: str) -> tuple:
    return (Powiadomienie.tenant_id == tenant_id, Powiadomienie.user_id == user_id)


async def dodaj(
    s: AsyncSession, *, tenant_id: str, user_id: str | None, run_id: str,
    status: RunStatus, step_id: str | None = None,
) -> None:
    """Rekord dla czlowieka, ktory uruchomil run; bez commitu. Drugi rekord o tym samym runie
    i rodzaju jest pomijany przez baze, wiec duplikat nie odrzuca zdarzenia runnera."""
    rodzaj = RODZAJ_STATUSU.get(status)
    if rodzaj is None or user_id is None:
        return
    czlonek = (await s.execute(
        select(Membership.powiadomienia).where(*_czlonkostwo(tenant_id, user_id))
    )).one_or_none()
    if czlonek is None or not (czlonek[0] or DOMYSLNE)["zdarzenia"][rodzaj]:
        return
    # bez poczty rekord zostaje w aplikacji, ale nie czeka na list: po wlaczeniu nie ma zaleglej
    # paczki, a brak konfiguracji nie kasuje listow wstrzymanych wczesniej cisza
    pominiete_at = None if poczta.stan().skonfigurowana else datetime.now(timezone.utc)
    wstaw = sqlite.insert if s.get_bind().dialect.name == "sqlite" else postgresql.insert
    await s.execute(
        wstaw(Powiadomienie)
        .values(tenant_id=tenant_id, user_id=user_id, run_id=run_id, rodzaj=rodzaj,
                step_id=step_id or None, pominiete_at=pominiete_at)
        .on_conflict_do_nothing(index_elements=["run_id", "rodzaj"])
    )


async def ustawienia(s: AsyncSession, tenant_id: str, user_id: str) -> dict:
    zapisane = (await s.execute(
        select(Membership.powiadomienia).where(*_czlonkostwo(tenant_id, user_id))
    )).scalar_one_or_none()
    return zapisane or copy.deepcopy(DOMYSLNE)


async def zapisz_ustawienia(s: AsyncSession, tenant_id: str, user_id: str, nowe: dict) -> dict:
    wynik = await s.execute(
        update(Membership).where(*_czlonkostwo(tenant_id, user_id)).values(powiadomienia=nowe))
    if wynik.rowcount == 0:
        raise NieZnaleziono("czlonkostwo nieznane")
    await s.commit()
    return nowe


async def lista(s: AsyncSession, tenant_id: str, user_id: str) -> dict:
    nieprzeczytane = (await s.execute(
        select(func.count()).select_from(Powiadomienie)
        .where(*_moje(tenant_id, user_id), Powiadomienie.przeczytane_at.is_(None))
    )).scalar_one()
    wiersze = (await s.execute(
        select(Powiadomienie, Run.workflow, Run.ticket_id)
        .join(Run, (Run.id == Powiadomienie.run_id) & (Run.tenant_id == Powiadomienie.tenant_id))
        .where(*_moje(tenant_id, user_id))
        # limit nie moze ukryc nieprzeczytanych, bo licznik utknalby powyzej zera
        .order_by(Powiadomienie.przeczytane_at.is_(None).desc(), Powiadomienie.utworzone_at.desc())
        .limit(LIMIT_LISTY)
    )).all()
    wiersze = sorted(wiersze, key=lambda w: w[0].utworzone_at, reverse=True)
    return {
        "nieprzeczytane": nieprzeczytane,
        "powiadomienia": [{
            "id": p.id, "rodzaj": p.rodzaj, "run_id": p.run_id, "step_id": p.step_id,
            "workflow": workflow, "ticket": ticket,
            "utworzone_at": na_utc(p.utworzone_at),
            "przeczytane_at": None if p.przeczytane_at is None else na_utc(p.przeczytane_at),
        } for p, workflow, ticket in wiersze],
    }


async def oznacz_przeczytane(s: AsyncSession, tenant_id: str, user_id: str, ident: str) -> None:
    wynik = await s.execute(
        update(Powiadomienie)
        .where(*_moje(tenant_id, user_id), Powiadomienie.id == ident)
        .values(przeczytane_at=func.coalesce(
            Powiadomienie.przeczytane_at, datetime.now(timezone.utc)))
        .execution_options(synchronize_session=False)
    )
    if wynik.rowcount == 0:
        raise NieZnaleziono("powiadomienie nieznane")
    await s.commit()


def _trwa_cisza(cisza: dict | None, teraz: datetime) -> bool:
    if cisza is None:
        return False
    godzina = teraz.astimezone(ZoneInfo(cisza["strefa"])).strftime("%H:%M")
    od, do = cisza["od"], cisza["do"]
    if od <= do:
        return od <= godzina < do
    return godzina >= od or godzina < do     # przez polnoc


def _jedna_linia(tekst: str) -> str:
    """Ticket i workflow pochodza od uzytkownika; znak nowej linii wysadzilby naglowek Subject."""
    return " ".join(tekst.split())


def _list(wiersze: list, zespol: str) -> tuple[str, str]:
    adres = reset_hasla._adres_publiczny()
    tematy, akapity = [], []
    for p, workflow, ticket in wiersze:
        nazwa = _jedna_linia(f"{workflow} {ticket or ''}")
        tematy.append(f"{OPISY[p.rodzaj]}: {nazwa}")
        akapit = f"{OPISY[p.rodzaj].capitalize()}: workflow {_jedna_linia(workflow)}"
        if ticket:
            akapit += f", ticket {_jedna_linia(ticket)}"
        if adres:
            parametry = {"zespol": p.tenant_id, "run": p.run_id}
            if p.step_id:
                parametry["step_id"] = p.step_id
            akapit += f"\n{adres}/?{urlencode(parametry)}"
        akapity.append(akapit)
    temat = tematy[0] if len(tematy) == 1 else f"powiadomienia o runach ({len(tematy)})"
    naglowek = f"Zespół: {_jedna_linia(zespol)}"
    return f"Harness Cockpit: {temat}", "\n\n".join([naglowek, *akapity]) + "\n"


async def wyslij_oczekujace(s: AsyncSession, teraz: datetime | None = None) -> int:
    """Jeden przebieg poczty: jeden list na (zespol, uzytkownik); zwraca liczbe wyslanych.

    Wiersze odbiorcy sa zablokowane (`SKIP LOCKED`) od odczytu do zapisu `wyslane_at`, wiec
    rownolegly przebieg ich nie bierze. SQLite nie blokuje: tam dziala jedna petla.
    shortcut: blokada trwa przez SMTP, wiec "przeczytane" tego odbiorcy czeka do `smtp_timeout_s`;
    gdy to zacznie przeszkadzac, rezerwacja z terminem w osobnej kolumnie.
    """
    teraz = teraz or datetime.now(timezone.utc)
    oczekuje = (Powiadomienie.wyslane_at.is_(None), Powiadomienie.pominiete_at.is_(None))
    if not poczta.stan().skonfigurowana:
        return 0
    odbiorcy = (await s.execute(
        select(Powiadomienie.tenant_id, Powiadomienie.user_id).where(*oczekuje).distinct()
    )).all()
    await s.commit()

    wyslane = 0
    for tenant_id, user_id in odbiorcy:
        try:
            wyslane += await _wyslij_odbiorcy(s, tenant_id, user_id, oczekuje, teraz)
        except Exception:
            # Szeroki except celowo: blad danych jednego odbiorcy (np. strefa znikla z bazy
            # stref) nie moze zatrzymac listow do pozostalych, takze z innych zespolow.
            await s.rollback()
            logger.exception("powiadomienie nie wyslane: blad odbiorcy")
    return wyslane


async def _wyslij_odbiorcy(
    s: AsyncSession, tenant_id: str, user_id: str, oczekuje: tuple, teraz: datetime,
) -> bool:
    """Transakcja jednego odbiorcy; True, gdy list wyszedl."""
    wiersze = (await s.execute(
        select(Powiadomienie, Run.workflow, Run.ticket_id)
        .join(Run, (Run.id == Powiadomienie.run_id) & (Run.tenant_id == Powiadomienie.tenant_id))
        .where(*_moje(tenant_id, user_id), *oczekuje)
        .order_by(Powiadomienie.utworzone_at)
        .with_for_update(of=Powiadomienie, skip_locked=True)
    )).all()
    czlonek = (await s.execute(
        select(User.email, Membership.powiadomienia, Tenant.name)
        .join(Membership, Membership.user_id == User.id)
        .join(Tenant, Tenant.id == Membership.tenant_id)
        .where(*_czlonkostwo(tenant_id, user_id))
    )).one_or_none()
    ustawione = None if czlonek is None else czlonek[1] or DOMYSLNE
    if not wiersze:
        await s.rollback()
    elif ustawione is None or not ustawione["email"]:
        for p, _, _ in wiersze:
            p.pominiete_at = teraz
        await s.commit()
    elif _trwa_cisza(ustawione["cisza"], teraz):
        await s.rollback()
    else:
        try:
            await poczta.wyslij(czlonek[0], *_list(wiersze, czlonek[2]))
        except BladPoczty as e:
            await s.rollback()      # zostaje oczekujace: ponowienie w nastepnym przebiegu
            logger.warning("powiadomienie nie wyslane: %s", e)
            return False
        for p, _, _ in wiersze:
            p.wyslane_at = teraz
        await s.commit()
        return True
    return False
