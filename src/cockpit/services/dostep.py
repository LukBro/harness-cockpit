"""Dostep: macierz czterech rol i ochrona ostatniego wlasciciela (HAR-38, BRO-118).

Jedno miejsce rozstrzyga, czy czlonek zespolu moze wykonac operacje. Brak
czlonkostwa to `NieZnaleziono` o tej samej tresci dla zespolu istniejacego
i nieistniejacego - nie zdradzamy, czy zasob jest.

HAR-206: liczenie wlascicieli i zapis sa atomowe - wiersze wlascicieli zespolu
sa blokowane (`FOR UPDATE`) w tej samej transakcji przed decyzja, wiec dwie
rownolegle degradacje albo usuniecia nie zostawia zespolu bez wlasciciela.

HAR-217: kazda zmiana czlonkow i zaproszen najpierw blokuje wiersz zespolu
(`zablokuj_zespol`), dopiero potem cokolwiek innego - stala kolejnosc, bez
zakleszczen. Uprawnienia ocenia sie na roli przeczytanej pod ta blokada.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cockpit.db.models import Membership, RolaWZespole, Tenant, User
from cockpit.services.errors import (
    BrakCzlonkostwa, NieZnaleziono, StanNiemozliwy, Zabronione,
)


class Uprawnienie(StrEnum):
    podglad = "podglad"
    uruchamianie = "uruchamianie"
    zatwierdzanie = "zatwierdzanie"
    edycja_definicji = "edycja_definicji"
    podlaczanie_projektow = "podlaczanie_projektow"
    zaproszenia_i_role = "zaproszenia_i_role"
    usuniecie_zespolu = "usuniecie_zespolu"
    przeniesienie_wlasnosci = "przeniesienie_wlasnosci"


_U = Uprawnienie
_MEMBER = frozenset({_U.podglad, _U.uruchamianie, _U.zatwierdzanie, _U.edycja_definicji, _U.podlaczanie_projektow})

MACIERZ_ROL = MappingProxyType({
    RolaWZespole.owner: frozenset(Uprawnienie),
    RolaWZespole.admin: _MEMBER | {_U.zaproszenia_i_role},
    RolaWZespole.member: _MEMBER,
    RolaWZespole.viewer: frozenset({_U.podglad}),
})

OSTATNI_WLASCICIEL = "nie można usunąć ani zdegradować ostatniego właściciela zespołu"
ZESPOL_ZMIENIONY = "aktywny zespół się zmienił"

_CZYNNOSCI = {
    _U.podglad: "przeglądać runów i definicji",
    _U.uruchamianie: "uruchamiać runów",
    _U.zatwierdzanie: "zatwierdzać bramek",
    _U.edycja_definicji: "edytować skilli i workflow",
    _U.podlaczanie_projektow: "podłączać projektów",
    _U.zaproszenia_i_role: "zapraszać członków ani zmieniać ról",
    _U.usuniecie_zespolu: "usunąć zespołu",
    _U.przeniesienie_wlasnosci: "przenosić własności zespołu",
}


@dataclass(frozen=True)
class Kontekst:
    user_id: str
    tenant_id: str
    rola: RolaWZespole


async def czlonkostwo(s: AsyncSession, user_id: str, tenant_id: str) -> Membership:
    m = (
        await s.execute(
            select(Membership).where(Membership.user_id == user_id, Membership.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()
    if m is None:
        raise NieZnaleziono("zespół nieznany")
    return m


async def rola_czlonka(s: AsyncSession, user_id: str, tenant_id: str) -> RolaWZespole | None:
    return (
        await s.execute(
            select(Membership.rola).where(
                Membership.user_id == user_id, Membership.tenant_id == tenant_id
            )
        )
    ).scalar_one_or_none()


async def zablokuj_zespol(s: AsyncSession, tenant_id: str) -> None:
    # FOR NO KEY UPDATE: szereguje zmiany w zespole, nie wstrzymuje wstawiania wierszy z FK
    await s.execute(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update(key_share=True))


async def zablokuj_i_odswiez(s: AsyncSession, kontekst: Kontekst) -> Kontekst:
    """Blokada zespolu i rola wykonujacego przeczytana pod nia: ta z zadania moze byc nieaktualna."""
    await zablokuj_zespol(s, kontekst.tenant_id)
    rola = await rola_czlonka(s, kontekst.user_id, kontekst.tenant_id)   # kolumna: zawsze z bazy
    if rola is None:
        raise BrakCzlonkostwa("nie należysz już do tego zespołu")
    return Kontekst(user_id=kontekst.user_id, tenant_id=kontekst.tenant_id, rola=rola)


def sprawdz_aktywny_zespol(
    kontekst: Kontekst, zespol_id: str | None, *, wymagany: bool = False
) -> None:
    """`zespol_id` to zespol, ktory widzi karta wysylajaca zapis (HAR-217)."""
    if zespol_id is None and not wymagany:
        return
    if zespol_id != kontekst.tenant_id:
        raise StanNiemozliwy(ZESPOL_ZMIENIONY)


def rola_tekstem(kontekst: Kontekst) -> str:
    return kontekst.rola.value


def dodaj_wlasciciela(s: AsyncSession, tenant_id: str, user_id: str) -> None:
    s.add(Membership(tenant_id=tenant_id, user_id=user_id, rola=RolaWZespole.owner))


def czy_wlasciciel(kontekst: Kontekst) -> bool:
    """Agregaty kosztu zespolu i sume cudzego runu widzi tylko wlasciciel (HAR-248)."""
    return kontekst.rola == RolaWZespole.owner


def wymagaj(kontekst: Kontekst, uprawnienie: Uprawnienie) -> None:
    if uprawnienie not in MACIERZ_ROL[kontekst.rola]:
        raise Zabronione(f"rola {kontekst.rola.value} nie może {_CZYNNOSCI[uprawnienie]}")


_PONIZEJ_ADMINA = frozenset({RolaWZespole.member, RolaWZespole.viewer})


def zarzadzane_role(kontekst: Kontekst) -> frozenset[RolaWZespole]:
    """Role, na ktore kontekst moze zapraszac: owner nigdy (wlasnosc tylko przez przeniesienie)."""
    wymagaj(kontekst, Uprawnienie.zaproszenia_i_role)
    if kontekst.rola == RolaWZespole.admin:
        return _PONIZEJ_ADMINA
    return _PONIZEJ_ADMINA | {RolaWZespole.admin}


def wymagaj_zaproszenia(kontekst: Kontekst, rola: str) -> None:
    if rola not in zarzadzane_role(kontekst):
        raise Zabronione(f"rola {kontekst.rola.value} nie może zapraszać na rolę {RolaWZespole(rola).value}")


def _wymagaj_ponizej(kontekst: Kontekst, *role: RolaWZespole) -> None:
    # admin rusza tylko member/viewer i tylko takie role nadaje
    if kontekst.rola == RolaWZespole.admin and not _PONIZEJ_ADMINA.issuperset(role):
        raise Zabronione("administrator zarządza tylko członkami i obserwatorami")


async def _cel(s: AsyncSession, kontekst: Kontekst, user_id: str) -> Membership:
    m = (
        await s.execute(
            select(Membership).where(
                Membership.user_id == user_id, Membership.tenant_id == kontekst.tenant_id
            ).with_for_update()   # rola celu nie zmieni sie miedzy sprawdzeniem a zapisem
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if m is None:
        raise NieZnaleziono("członek nieznany")
    return m


async def _zablokuj_wlascicieli(s: AsyncSession, tenant_id: str) -> int:
    # FOR UPDATE nie laczy sie z agregatem, wiec liczymy w Pythonie; ORDER BY
    # daje stala kolejnosc blokad. Wolane po `zablokuj_i_odswiez`, przed `_cel`.
    wiersze = (
        await s.execute(
            select(Membership.id)
            .where(Membership.tenant_id == tenant_id, Membership.rola == RolaWZespole.owner)
            .order_by(Membership.id)
            .with_for_update()
        )
    ).scalars().all()
    return len(wiersze)


async def _sprawdz_wlasnosc(
    kontekst: Kontekst, cel: Membership, nowa_rola: RolaWZespole | None, wlasciciele: int
) -> None:
    # Wszystkie odmowy przed zapisem: po rollback obiekty sesji async wygasaja.
    if cel.rola == RolaWZespole.owner or nowa_rola == RolaWZespole.owner:
        wymagaj(kontekst, Uprawnienie.przeniesienie_wlasnosci)
    traci_wlasciciela = cel.rola == RolaWZespole.owner and nowa_rola != RolaWZespole.owner
    # licznik pochodzi spod blokady zespolu; <= 1, bo zespol bez wlasciciela tez zostaje nietkniety
    if traci_wlasciciela and wlasciciele <= 1:
        raise StanNiemozliwy(OSTATNI_WLASCICIEL)


async def zmien_role(s: AsyncSession, kontekst: Kontekst, user_id: str, nowa_rola: RolaWZespole) -> Membership:
    kontekst = await zablokuj_i_odswiez(s, kontekst)
    wymagaj(kontekst, Uprawnienie.zaproszenia_i_role)
    wlasciciele = await _zablokuj_wlascicieli(s, kontekst.tenant_id)
    cel = await _cel(s, kontekst, user_id)
    nowa_rola = RolaWZespole(nowa_rola)
    await _sprawdz_wlasnosc(kontekst, cel, nowa_rola, wlasciciele)
    _wymagaj_ponizej(kontekst, cel.rola, nowa_rola)
    cel.rola = nowa_rola
    await s.commit()
    return cel


async def usun_czlonka(s: AsyncSession, kontekst: Kontekst, user_id: str) -> None:
    kontekst = await zablokuj_i_odswiez(s, kontekst)
    wymagaj(kontekst, Uprawnienie.zaproszenia_i_role)
    wlasciciele = await _zablokuj_wlascicieli(s, kontekst.tenant_id)
    cel = await _cel(s, kontekst, user_id)
    await _sprawdz_wlasnosc(kontekst, cel, None, wlasciciele)
    _wymagaj_ponizej(kontekst, cel.rola)
    await s.delete(cel)
    await s.commit()


async def opusc(s: AsyncSession, kontekst: Kontekst) -> None:
    kontekst = await zablokuj_i_odswiez(s, kontekst)
    wlasciciele = await _zablokuj_wlascicieli(s, kontekst.tenant_id)
    ja = await _cel(s, kontekst, kontekst.user_id)
    if ja.rola == RolaWZespole.owner and wlasciciele <= 1:
        raise StanNiemozliwy(OSTATNI_WLASCICIEL)
    await s.delete(ja)
    await s.commit()


async def przenies_wlasnosc(s: AsyncSession, kontekst: Kontekst, user_id: str) -> None:
    kontekst = await zablokuj_i_odswiez(s, kontekst)
    wymagaj(kontekst, Uprawnienie.przeniesienie_wlasnosci)
    if user_id == kontekst.user_id:
        raise StanNiemozliwy("własności nie można przenieść na siebie")
    await _zablokuj_wlascicieli(s, kontekst.tenant_id)
    ja = await _cel(s, kontekst, kontekst.user_id)
    cel = await _cel(s, kontekst, user_id)
    cel.rola = RolaWZespole.owner
    ja.rola = RolaWZespole.admin
    await s.commit()


async def lista_czlonkow(
    s: AsyncSession, kontekst: Kontekst, user_id: str | None = None
) -> list[dict]:
    wymagaj(kontekst, Uprawnienie.podglad)
    zapytanie = (
        select(Membership.user_id, User.email, Membership.rola, Membership.created_at)
        .join(User, User.id == Membership.user_id)
        .where(Membership.tenant_id == kontekst.tenant_id)
        .order_by(Membership.created_at, Membership.id)
    )
    if user_id is not None:
        zapytanie = zapytanie.where(Membership.user_id == user_id)
    return [
        {"user_id": w.user_id, "email": w.email, "rola": w.rola.value, "dolaczyl_at": w.created_at}
        for w in (await s.execute(zapytanie)).all()
    ]


async def lista_zespolow(s: AsyncSession, user_id: str, aktywny_tenant_id: str) -> list[dict]:
    # swiadomie przez zespoly: zakres to czlonkostwa zalogowanej osoby, nie jeden tenant_id
    wiersze = await s.execute(
        select(Tenant.id, Tenant.name, Membership.rola)
        .join(Membership, Membership.tenant_id == Tenant.id)
        .where(Membership.user_id == user_id)
        .order_by(Membership.created_at, Membership.id)
    )
    return [
        {"id": w.id, "nazwa": w.name, "rola": w.rola.value, "aktywny": w.id == aktywny_tenant_id}
        for w in wiersze.all()
    ]
