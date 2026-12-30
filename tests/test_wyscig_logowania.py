"""Logowanie rownolegle ze zmiana hasla nie zostawia waznej sesji ze starym haslem (HAR-265).

Dwie przeplecione sesje PostgreSQL: pierwsza operacja staje w wybranym zapytaniu (przed commitem),
druga biegnie, az sie skonczy albo stanie na blokadzie wiersza. Logowanie idzie prawdziwa trasa.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from httpx import ASGITransport
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from cockpit.api.app import app
from cockpit.db.models import Sesja, TokenResetu, User
from cockpit.db.session import get_session
from cockpit.services import konsola_hasla, konta, reset_hasla, sesje
from test_dostep import LIMIT_S, _czeka_na_blokade_wiersza, maker_pg, tylko_postgres

FIXTURY_Z_INNYCH_TESTOW = (maker_pg,)   # fixture pytest zaimportowana z innego pliku testow

pytestmark = [pytest.mark.baza, tylko_postgres]

EMAIL = "jan@przyklad.pl"
STARE = "Sekret-Hasl0-Alfa"
NOWE = "Nowe-Hasl0-Delta"
TOKEN = "token-resetu-z-listu"

DROGI_ZMIANY = ["konsola", "reset", "ustawienia-konta"]

# punkty, w ktorych zatrzymujemy operacje (poczatek zapytania SQL, juz po jego wykonaniu)
PO_ODCZYCIE_KONTA = 'SELECT "user".'                      # logowanie przeczytalo skrot hasla
PRZY_TWORZENIU_SESJI = "SELECT membership.tenant_id"      # haslo sprawdzone, sesji jeszcze nie ma
PO_UNIEWAZNIENIU_SESJI = "UPDATE sesja"                   # zmiana hasla tuz przed commitem


class SesjaZBramka(AsyncSession):
    """Po zapytaniu zaczynajacym sie od `staje_na` zglasza to i czeka, az test ja zwolni."""

    def __init__(self, *args, staje_na: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.staje_na = staje_na
        self.stoi, self.zwolnij = asyncio.Event(), asyncio.Event()

    async def execute(self, statement, *args, **kwargs):
        wynik = await super().execute(statement, *args, **kwargs)
        if str(statement).startswith(self.staje_na):
            self.stoi.set()
            await asyncio.wait_for(self.zwolnij.wait(), LIMIT_S)
        return wynik


def _sesja_z_bramka(maker, staje_na: str) -> SesjaZBramka:
    return SesjaZBramka(bind=maker.kw["bind"], expire_on_commit=False, staje_na=staje_na)


async def _przeplot(maker, bramka: SesjaZBramka, pierwsza, druga):
    """`pierwsza` staje na bramce, `druga` biegnie do konca albo do blokady; potem zwalniamy."""
    zadania = [asyncio.create_task(pierwsza())]
    try:
        czekanie = asyncio.create_task(asyncio.wait_for(bramka.stoi.wait(), LIMIT_S))
        await asyncio.wait(
            {czekanie, zadania[0]}, timeout=LIMIT_S, return_when=asyncio.FIRST_COMPLETED
        )
        czekanie.cancel()
        if zadania[0].done():
            zadania[0].result()   # blad pierwszej operacji ma byc widoczny, nie przykryty
        assert bramka.stoi.is_set(), "pierwsza operacja nie doszla do punktu zatrzymania"
        zadania.append(asyncio.create_task(druga()))
        koniec = asyncio.get_running_loop().time() + LIMIT_S
        while not zadania[1].done() and not await _czeka_na_blokade_wiersza(maker):
            assert asyncio.get_running_loop().time() < koniec, "druga ani nie skonczyla, ani nie czeka"
            await asyncio.sleep(0.05)
    finally:
        bramka.zwolnij.set()
        wyniki = await asyncio.wait_for(
            asyncio.gather(*zadania, return_exceptions=True), LIMIT_S
        )
    for w in wyniki:
        if isinstance(w, BaseException):
            raise w
    return wyniki


async def _konto(maker) -> str:
    async with maker() as s:
        return (await konta.zarejestruj(s, EMAIL, STARE)).id


async def _zmiana_hasla(maker, droga: str, user_id: str):
    """Przygotowuje droge zmiany hasla; zwraca (operacja na sesji, skrot sesji, ktora ma zostac)."""
    if droga == "konsola":
        return lambda s: konsola_hasla.ustaw_haslo_z_konsoli(s, EMAIL, NOWE), None
    async with maker() as s:
        if droga == "reset":
            s.add(
                TokenResetu(
                    user_id=user_id,
                    skrot=sesje.skrot(TOKEN),
                    wygasa_at=sesje.teraz() + timedelta(hours=1),
                )
            )
            await s.commit()
            return lambda s2: reset_hasla.uzyj(s2, TOKEN, NOWE), None
        biezaca, _ = await sesje.utworz(s, await s.get(User, user_id))
    return (
        lambda s2: konta.zmien_haslo_uzytkownika(s2, user_id, STARE, NOWE, biezaca),
        sesje.skrot(biezaca),
    )


async def _zaloguj_przez_http(sesja: AsyncSession) -> httpx.Response:
    async def _sesja_logowania():
        async with sesja:
            yield sesja

    app.dependency_overrides[get_session] = _sesja_logowania
    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="https://test"
        ) as k:
            return await k.post("/api/konto/logowanie", json={"email": EMAIL, "haslo": STARE})
    finally:
        app.dependency_overrides.pop(get_session, None)


async def _wazne_sesje(maker, poza: str | None = None) -> list[str]:
    async with maker() as s:
        skroty = (
            await s.execute(select(Sesja.skrot).where(Sesja.uniewazniona_at.is_(None)))
        ).scalars()
        return [x for x in skroty if x != poza]


async def _zapisane_haslo_to(maker, haslo: str) -> bool:
    async with maker() as s:
        skrot = (await s.execute(select(User.haslo_skrot).where(User.email == EMAIL))).scalar_one()
    try:
        return PasswordHasher().verify(skrot, haslo)
    except VerifyMismatchError:
        return False


@pytest.mark.parametrize("droga", DROGI_ZMIANY)
async def test_zmiana_hasla_w_trakcie_logowania_starym_haslem_uniewaznia_te_sesje(maker_pg, droga):
    user_id = await _konto(maker_pg)
    zmiana, zostaje = await _zmiana_hasla(maker_pg, droga, user_id)
    logowanie = _sesja_z_bramka(maker_pg, PRZY_TWORZENIU_SESJI)

    async def zmien():
        async with maker_pg() as s:
            return await zmiana(s)

    odp, _ = await _przeplot(maker_pg, logowanie, lambda: _zaloguj_przez_http(logowanie), zmien)

    assert await _zapisane_haslo_to(maker_pg, NOWE)
    assert await _wazne_sesje(maker_pg, poza=zostaje) == []
    # logowanie bylo pierwsze, wiec sie udalo; jego sesja istnieje i jest uniewazniona
    assert odp.status_code == 200, odp.text
    async with maker_pg() as s:
        sesja = (
            await s.execute(
                select(Sesja).where(Sesja.skrot == sesje.skrot(odp.cookies["cockpit_sesja"]))
            )
        ).scalar_one()
    assert sesja.uniewazniona_at is not None


@pytest.mark.parametrize("droga", DROGI_ZMIANY)
async def test_logowanie_starym_haslem_w_trakcie_zmiany_hasla_nie_daje_waznej_sesji(maker_pg, droga):
    user_id = await _konto(maker_pg)
    zmiana, zostaje = await _zmiana_hasla(maker_pg, droga, user_id)
    w_trakcie_zmiany = _sesja_z_bramka(maker_pg, PO_UNIEWAZNIENIU_SESJI)

    async def zmien():
        async with w_trakcie_zmiany as s:
            return await zmiana(s)

    async def zaloguj():
        return await _zaloguj_przez_http(maker_pg())

    _, odp = await _przeplot(maker_pg, w_trakcie_zmiany, zmien, zaloguj)

    assert await _zapisane_haslo_to(maker_pg, NOWE)
    assert await _wazne_sesje(maker_pg, poza=zostaje) == []
    assert odp.status_code == 401, odp.text


async def test_odswiezenie_skrotu_przy_logowaniu_nie_przywraca_starego_hasla(maker_pg):
    user_id = await _konto(maker_pg)
    slaby = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash(STARE)
    async with maker_pg() as s:
        await s.execute(update(User).where(User.id == user_id).values(haslo_skrot=slaby))
        await s.commit()
    logowanie = _sesja_z_bramka(maker_pg, PO_ODCZYCIE_KONTA)

    async def zmien():
        async with maker_pg() as s:
            return await konsola_hasla.ustaw_haslo_z_konsoli(s, EMAIL, NOWE)

    odp, _ = await _przeplot(maker_pg, logowanie, lambda: _zaloguj_przez_http(logowanie), zmien)

    assert await _zapisane_haslo_to(maker_pg, NOWE)
    assert await _wazne_sesje(maker_pg) == []
    assert odp.status_code == 200, odp.text


async def test_logowanie_bez_rownoleglej_zmiany_hasla_zaklada_jedna_wazna_sesje(maker_pg):
    await _konto(maker_pg)

    odp = await _zaloguj_przez_http(maker_pg())

    assert odp.status_code == 200, odp.text
    assert await _wazne_sesje(maker_pg) == [sesje.skrot(odp.cookies["cockpit_sesja"])]
