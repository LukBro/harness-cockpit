"""Zespół: zaproszenia, członkowie, własność i przełącznik zespołu (HAR-217).

Świat: zespół "Browarek" (dwóch właścicieli, admin, członek, obserwator) i "Piekarnia"
(właściciel oraz "gość", którego Browarek zaprasza). Wszystko przez prawdziwą aplikację,
skutki czytamy z bazy. SMTP nigdy prawdziwy: podmieniony jest tylko ostatni krok wysyłki.
"""
from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import false, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from cockpit.api.app import app
from cockpit.api.zaleznosci import CIASTECZKO_SESJI, NAGLOWEK_CSRF, NAGLOWEK_ZESPOLU
from cockpit.db import session as db_session
from cockpit.db.models import (
    Base, Membership, RolaWZespole, Run, Runner, RunStatus, Sesja, User, Zaproszenie,
)
from cockpit.services import dostep, konta, poczta, sesje, zespol
from cockpit.services.dostep import OSTATNI_WLASCICIEL, ZESPOL_ZMIENIONY, Kontekst
from cockpit.services.errors import (
    BrakCzlonkostwa, NiespojneDane, NieZnaleziono, StanNiemozliwy, Zabronione,
)
from cockpit.settings import settings
from sesja_testowa import HASLO_TESTOWE, zaloguj_klienta, zaloz_czlonka, zaloz_wlasciciela
from test_dostep import (  # noqa: F401 - maker_pg to fixture
    _czlonek, _ctx, _liczba_wlascicieli, _przeplot, _rola_w_bazie, _zespol, maker_pg, tylko_postgres,
)

OWNER, ADMIN = RolaWZespole.owner, RolaWZespole.admin
MEMBER, VIEWER = RolaWZespole.member, RolaWZespole.viewer
ZAPROSZENIA = "/api/zespol/zaproszenia"
CZLONKOWIE = "/api/zespol/czlonkowie"
PRZYJMIJ = "/api/zaproszenia/przyjmij"
GOSC = "gosc@example.com"
LIMIT_S = 10


@pytest.fixture
async def swiat(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'zaproszenia.db'}")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_session, "engine", engine)
    monkeypatch.setattr(db_session, "SessionLocal", maker)
    monkeypatch.setattr(settings, "smtp_host", None)
    monkeypatch.setattr(settings, "adres_publiczny", None)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    owner, a = await zaloz_wlasciciela(maker, "owner@example.com", nazwa_zespolu="Browarek")
    obcy_owner, b = await zaloz_wlasciciela(maker, "b@example.com", nazwa_zespolu="Piekarnia")
    owner2 = await zaloz_czlonka(maker, a, OWNER, "owner2@example.com")
    admin = await zaloz_czlonka(maker, a, ADMIN, "admin@example.com")
    member = await zaloz_czlonka(maker, a, MEMBER, "member@example.com")
    viewer = await zaloz_czlonka(maker, a, VIEWER, "viewer@example.com")
    gosc = await zaloz_czlonka(maker, b, MEMBER, GOSC)
    async with maker() as s:
        run_a = Run(tenant_id=a, status=RunStatus.to_accept)
        run_b = Run(tenant_id=b, status=RunStatus.to_accept)
        s.add_all([run_a, run_b])
        await s.commit()

    klienci: list[AsyncClient] = []

    def anonim() -> AsyncClient:
        k = AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1")
        klienci.append(k)
        return k

    async def jako(user) -> AsyncClient:
        k = anonim()
        await zaloguj_klienta(k, maker, user)
        # jak karta przeglądarki: zapamiętuje zespół z chwili wejścia i odsyła go przy zapisie
        async with maker() as s:
            k.headers[NAGLOWEK_ZESPOLU] = (await s.execute(select(Sesja.tenant_id).where(
                Sesja.skrot == sesje.skrot(k.cookies[CIASTECZKO_SESJI])))).scalar_one()
        return k

    yield SimpleNamespace(
        maker=maker, a=a, b=b, jako=jako, anonim=anonim, run_a=run_a.id, run_b=run_b.id,
        owner=owner, owner2=owner2, admin=admin, member=member, viewer=viewer,
        obcy_owner=obcy_owner, gosc=gosc,
    )
    for k in klienci:
        await k.aclose()
    await engine.dispose()


# --- pomocnicy ----------------------------------------------------------------------------------


async def _rola(swiat, tenant_id: str, user) -> RolaWZespole | None:
    async with swiat.maker() as s:
        return (await s.execute(select(Membership.rola).where(
            Membership.tenant_id == tenant_id, Membership.user_id == user.id,
        ))).scalar_one_or_none()


async def _zaproszenia(swiat) -> list[Zaproszenie]:
    async with swiat.maker() as s:
        return list((await s.execute(select(Zaproszenie))).scalars().all())


async def _aktywne(swiat) -> list[Zaproszenie]:
    return [z for z in await _zaproszenia(swiat) if z.przyjete_at is None and z.odwolane_at is None]


async def _zespol_sesji(swiat, klient) -> str:
    skrot = sesje.skrot(klient.cookies[CIASTECZKO_SESJI])
    async with swiat.maker() as s:
        return (await s.execute(select(Sesja.tenant_id).where(Sesja.skrot == skrot))).scalar_one()


async def _dodaj_czlonkostwo(swiat, tenant_id: str, user, rola: RolaWZespole) -> None:
    async with swiat.maker() as s:
        s.add(Membership(tenant_id=tenant_id, user_id=user.id, rola=rola))
        await s.commit()


def _token(link: str) -> str:
    _, znacznik, token = link.partition("/#zaproszenie=")
    assert znacznik and token, link
    return token


async def _zapros(klient, email: str = GOSC, rola: str = "member") -> dict:
    odp = await klient.post(ZAPROSZENIA, json={"email": email, "rola": rola})
    assert odp.status_code == 201, odp.text
    return odp.json()


async def _przyjmij(klient, token: str):
    return await klient.post(PRZYJMIJ, json={"token": token})


async def _postarz(swiat, dni: int) -> None:
    """Cofa zapisane daty zaproszeń o `dni`: termin nadaje produkcyjny kod, nie test."""
    async with swiat.maker() as s:
        for z in (await s.execute(select(Zaproszenie))).scalars():
            z.created_at = sesje.na_utc(z.created_at) - timedelta(days=dni)
            z.wygasa_at = sesje.na_utc(z.wygasa_at) - timedelta(days=dni)
        await s.commit()


# --- AC1: jedno zaproszenie, jedno członkostwo ---------------------------------------------------


@pytest.fixture
def obaj_po_odczycie(monkeypatch):
    """Oba przyjęcia czytają zaproszenie po skrócie tokenu, zanim którekolwiek coś zapisze."""
    stan = {"odczyty": 0}
    obaj = asyncio.Event()

    def opakuj(nazwa: str) -> None:
        oryginal = getattr(AsyncSession, nazwa)

        async def z_bramka(self, statement, *args, **kwargs):
            wynik = await oryginal(self, statement, *args, **kwargs)
            sql = str(statement)
            if sql.startswith("SELECT") and "zaproszenie.token_skrot = " in sql:
                stan["odczyty"] += 1
                if stan["odczyty"] >= 2:
                    obaj.set()
                await asyncio.wait_for(obaj.wait(), LIMIT_S / 2)
            return wynik

        monkeypatch.setattr(AsyncSession, nazwa, z_bramka)

    for nazwa in ("execute", "scalar", "scalars"):
        opakuj(nazwa)
    return stan


async def test_dwa_rownolegle_przyjecia_tego_samego_zaproszenia_daja_jedno_czlonkostwo(
    swiat, request
):
    token = _token((await _zapros(await swiat.jako(swiat.owner)))["link"])
    pierwsza, druga = await swiat.jako(swiat.gosc), await swiat.jako(swiat.gosc)
    bramka = request.getfixturevalue("obaj_po_odczycie")

    odpowiedzi = await asyncio.wait_for(
        asyncio.gather(_przyjmij(pierwsza, token), _przyjmij(druga, token)), LIMIT_S)

    assert bramka["odczyty"] >= 2, "przyjęcia się nie przeplotły"
    assert sorted(o.status_code for o in odpowiedzi) == [200, 404]
    async with swiat.maker() as s:
        czlonkostwa = (await s.execute(select(Membership).where(
            Membership.tenant_id == swiat.a, Membership.user_id == swiat.gosc.id))).scalars().all()
    assert [c.rola for c in czlonkostwa] == [MEMBER]


# --- AC2: siedem dni --------------------------------------------------------------------------


async def test_zaproszenie_wygasa_po_siedmiu_dniach_od_wystawienia(swiat, monkeypatch):
    klient = await swiat.jako(swiat.owner)
    chwila = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)
    monkeypatch.setattr(sesje, "teraz", lambda: chwila)   # obie daty z jednego zegara

    await _zapros(klient)

    [z] = await _zaproszenia(swiat)
    assert sesje.na_utc(z.created_at) == chwila
    assert sesje.na_utc(z.wygasa_at) == chwila + timedelta(days=7)


async def test_zaproszenie_sprzed_szesciu_dni_jest_przyjmowane(swiat):
    token = _token((await _zapros(await swiat.jako(swiat.owner)))["link"])
    await _postarz(swiat, 6)

    odp = await _przyjmij(await swiat.jako(swiat.gosc), token)

    assert odp.status_code == 200
    assert await _rola(swiat, swiat.a, swiat.gosc) == MEMBER


async def test_zaproszenie_sprzed_osmiu_dni_jest_odrzucone(swiat):
    token = _token((await _zapros(await swiat.jako(swiat.owner)))["link"])
    await _postarz(swiat, 8)

    odp = await _przyjmij(await swiat.jako(swiat.gosc), token)

    assert odp.status_code == 404
    assert odp.json() != {"detail": "Not Found"}
    assert await _rola(swiat, swiat.a, swiat.gosc) is None
    assert (await _zaproszenia(swiat))[0].przyjete_at is None


# --- AC3 i przyjęcie --------------------------------------------------------------------------


async def test_konto_o_innym_adresie_nie_przyjmuje_zaproszenia_i_nie_zuzywa_linku(swiat):
    token = _token((await _zapros(await swiat.jako(swiat.owner)))["link"])

    odp = await _przyjmij(await swiat.jako(swiat.obcy_owner), token)

    assert odp.status_code == 403
    assert await _rola(swiat, swiat.a, swiat.obcy_owner) is None
    assert (await _zaproszenia(swiat))[0].przyjete_at is None
    assert (await _przyjmij(await swiat.jako(swiat.gosc), token)).status_code == 200


async def test_przyjecie_daje_role_z_zaproszenia_i_przelacza_tylko_te_sesje(swiat):
    token = _token((await _zapros(await swiat.jako(swiat.owner), rola="viewer"))["link"])
    klient, inne_urzadzenie = await swiat.jako(swiat.gosc), await swiat.jako(swiat.gosc)

    odp = await _przyjmij(klient, token)

    assert (odp.status_code, odp.json()) == (200, {"zespol_id": swiat.a})
    assert await _rola(swiat, swiat.a, swiat.gosc) == VIEWER
    assert await _rola(swiat, swiat.b, swiat.gosc) == MEMBER
    assert await _zespol_sesji(swiat, klient) == swiat.a
    assert await _zespol_sesji(swiat, inne_urzadzenie) == swiat.b
    assert (await _zaproszenia(swiat))[0].przyjete_at is not None
    async with swiat.maker() as s:
        assert (await s.get(User, swiat.gosc.id)).email_zweryfikowany_at is None


async def test_zaproszenie_wpisane_wielkimi_literami_i_ze_spacjami_trafia_do_wlasciwego_konta(swiat):
    token = _token((await _zapros(await swiat.jako(swiat.owner), f"  {GOSC.upper()} "))["link"])

    assert [z.email for z in await _zaproszenia(swiat)] == [GOSC]
    assert (await _przyjmij(await swiat.jako(swiat.gosc), token)).status_code == 200


async def test_przyjete_zaproszenie_nie_dziala_drugi_raz_nawet_po_usunieciu_z_zespolu(swiat):
    wlasciciel = await swiat.jako(swiat.owner)
    token = _token((await _zapros(wlasciciel))["link"])
    gosc = await swiat.jako(swiat.gosc)
    assert (await _przyjmij(gosc, token)).status_code == 200
    assert (await wlasciciel.delete(f"{CZLONKOWIE}/{swiat.gosc.id}")).status_code == 204

    odp = await _przyjmij(gosc, token)

    assert odp.status_code == 404
    assert await _rola(swiat, swiat.a, swiat.gosc) is None


async def test_osoba_usunieta_z_zespolu_przyjmuje_nowe_zaproszenie_na_starej_sesji(swiat):
    wlasciciel = await swiat.jako(swiat.owner)
    czlonek = await swiat.jako(swiat.member)  # jedyny zespół: Browarek
    assert (await wlasciciel.delete(f"{CZLONKOWIE}/{swiat.member.id}")).status_code == 204
    token = _token((await _zapros(wlasciciel, swiat.member.email))["link"])

    odp = await _przyjmij(czlonek, token)

    assert odp.status_code == 200
    assert (await czlonek.get("/api/runs")).status_code == 200


async def _zaloguj_haslem(klient, email: str):
    """Prawdziwa trasa logowania; ciasteczko i token CSRF zostają na kliencie."""
    odp = await klient.post("/api/konto/logowanie", json={"email": email, "haslo": HASLO_TESTOWE})
    assert odp.status_code == 200, odp.text
    klient.headers[NAGLOWEK_CSRF] = odp.json()["csrf"]


async def _usuniety_z_jedynego_zespolu_loguje_sie_ponownie(swiat, monkeypatch):
    """Członek Browarka (i tylko jego): loguje się, zostaje usunięty, wylogowuje i loguje znowu."""
    # klient testowy chodzi po http: ciasteczko z flagą Secure nie wróciłoby do serwera
    monkeypatch.setattr(settings, "ciasteczko_secure", False)
    async with swiat.maker() as s:
        (await s.get(User, swiat.member.id)).haslo_skrot = konta._HASHER.hash(HASLO_TESTOWE)
        await s.commit()
    wlasciciel = await swiat.jako(swiat.owner)
    czlonek = swiat.anonim()
    await _zaloguj_haslem(czlonek, swiat.member.email)
    assert (await wlasciciel.delete(f"{CZLONKOWIE}/{swiat.member.id}")).status_code == 204
    assert (await czlonek.post("/api/konto/wyloguj")).status_code == 204

    await _zaloguj_haslem(czlonek, swiat.member.email)
    return wlasciciel, czlonek


async def test_osoba_usunieta_z_jedynego_zespolu_po_ponownym_zalogowaniu_przyjmuje_nowe_zaproszenie(
    swiat, monkeypatch
):
    wlasciciel, czlonek = await _usuniety_z_jedynego_zespolu_loguje_sie_ponownie(swiat, monkeypatch)
    token = _token((await _zapros(wlasciciel, swiat.member.email, rola="viewer"))["link"])

    odp = await _przyjmij(czlonek, token)

    assert odp.status_code == 200, odp.text
    assert await _rola(swiat, swiat.a, swiat.member) == VIEWER
    assert (await czlonek.get("/api/runs")).status_code == 200


async def test_po_ponownym_zalogowaniu_bez_czlonkostwa_nie_widac_runow_dawnego_zespolu(
    swiat, monkeypatch
):
    _, czlonek = await _usuniety_z_jedynego_zespolu_loguje_sie_ponownie(swiat, monkeypatch)

    odp = await czlonek.get("/api/runs")

    assert odp.status_code == 403, odp.text
    assert await _rola(swiat, swiat.a, swiat.member) is None


async def test_czlonek_przyjmujacy_zaproszenie_zachowuje_role_a_link_sie_zuzywa(swiat):
    token = _token((await _zapros(await swiat.jako(swiat.owner), rola="viewer"))["link"])
    await _dodaj_czlonkostwo(swiat, swiat.a, swiat.gosc, MEMBER)

    odp = await _przyjmij(await swiat.jako(swiat.gosc), token)

    assert (odp.status_code, odp.json()) == (200, {"zespol_id": swiat.a})
    assert await _rola(swiat, swiat.a, swiat.gosc) == MEMBER
    assert (await _zaproszenia(swiat))[0].przyjete_at is not None


@pytest.mark.parametrize(("token", "kod"), [
    ('"nie-ma-takiego"', 404), ('"\\ud800"', 422),   # surogat odrzuca juz model wejscia
], ids=["nieznany", "niezapisywalny"])
async def test_nieznany_link_zaproszenia_jest_odrzucony_bez_bledu_serwera(swiat, token, kod):
    gosc = await swiat.jako(swiat.gosc)

    odp = await gosc.post(PRZYJMIJ, content='{"token": %s}' % token,
                          headers={"content-type": "application/json"})

    assert odp.status_code == kod
    assert odp.json() != {"detail": "Not Found"}
    assert await _rola(swiat, swiat.a, swiat.gosc) is None


async def test_niezapisywalny_token_zaproszenia_to_nieznany_link_takze_bez_modelu_wejscia(swiat):
    async with swiat.maker() as s:
        with pytest.raises(NieZnaleziono) as odmowa:
            await zespol.przyjmij(s, "sesja", swiat.gosc.id, "\ud800")
    assert odmowa.value.args == (zespol.KOMUNIKAT_LINKU,)


@pytest.mark.parametrize(("sesja", "kod"), [(False, 401), (True, 403)], ids=["bez_sesji", "bez_csrf"])
async def test_przyjecie_bez_sesji_albo_tokenu_csrf_nie_tworzy_czlonkostwa(swiat, sesja, kod):
    token = _token((await _zapros(await swiat.jako(swiat.owner)))["link"])
    klient = swiat.anonim()
    if sesja:
        klient = await swiat.jako(swiat.gosc)
        del klient.headers[NAGLOWEK_CSRF]

    odp = await _przyjmij(klient, token)

    assert odp.status_code == kod
    assert await _rola(swiat, swiat.a, swiat.gosc) is None


# --- wystawianie zaproszeń --------------------------------------------------------------------


async def test_w_bazie_lezy_tylko_skrot_linku_zaproszenia(swiat):
    wynik = await _zapros(await swiat.jako(swiat.admin))

    token = _token(wynik["link"])
    [z] = await _zaproszenia(swiat)
    assert z.token_skrot == hashlib.sha256(token.encode()).hexdigest()
    assert token not in [getattr(z, k.key) for k in Zaproszenie.__table__.columns]
    assert (z.tenant_id, z.email, z.rola) == (swiat.a, GOSC, MEMBER)
    assert wynik["id"] == z.id


@pytest.mark.parametrize(("adres", "poczatek"), [
    (None, "/#zaproszenie="),
    ("https://kokpit.example.test/", "https://kokpit.example.test/#zaproszenie="),
], ids=["wzgledny", "publiczny"])
async def test_link_zaproszenia_prowadzi_pod_adres_kokpitu(swiat, monkeypatch, adres, poczatek):
    monkeypatch.setattr(settings, "adres_publiczny", adres)

    wynik = await _zapros(await swiat.jako(swiat.owner))

    assert wynik["link"].startswith(poczatek), wynik["link"]
    assert wynik["wyslano"] is False  # poczta nieskonfigurowana


@pytest.fixture
def smtp(swiat, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.test")
    monkeypatch.setattr(settings, "smtp_nadawca", "kokpit@example.test")
    monkeypatch.setattr(settings, "smtp_uzytkownik", None)
    monkeypatch.setattr(settings, "adres_publiczny", "https://kokpit.example.test")
    listy: list[tuple[str, str]] = []
    monkeypatch.setattr(poczta, "_wyslij_blokujaco",
                        lambda wiadomosc, host, do: listy.append((do, wiadomosc.get_content())))
    return listy


async def test_przy_dzialajacej_poczcie_zaproszony_dostaje_list_z_linkiem(swiat, smtp):
    wynik = await _zapros(await swiat.jako(swiat.owner))

    assert wynik["wyslano"] is True
    [(do, tresc)] = smtp
    assert do == GOSC
    assert wynik["link"] in tresc


async def test_awaria_poczty_nie_gubi_zaproszenia_a_link_dziala(swiat, smtp, monkeypatch):
    def padnij(*_):
        raise ConnectionRefusedError

    monkeypatch.setattr(poczta, "_wyslij_blokujaco", padnij)

    wynik = await _zapros(await swiat.jako(swiat.owner))

    assert wynik["wyslano"] is False
    assert len(await _aktywne(swiat)) == 1
    odp = await _przyjmij(await swiat.jako(swiat.gosc), _token(wynik["link"]))
    assert odp.status_code == 200


async def test_ponowne_zaproszenie_tego_samego_adresu_uniewaznia_poprzedni_link(swiat):
    wlasciciel = await swiat.jako(swiat.owner)
    stary = _token((await _zapros(wlasciciel))["link"])
    nowy = _token((await _zapros(wlasciciel, GOSC.upper(), "viewer"))["link"])
    gosc = await swiat.jako(swiat.gosc)

    assert len(await _aktywne(swiat)) == 1
    assert (await _przyjmij(gosc, stary)).status_code == 404
    assert (await _przyjmij(gosc, nowy)).status_code == 200
    assert await _rola(swiat, swiat.a, swiat.gosc) == VIEWER


async def test_zaproszenie_przegrywajace_wyscig_o_ten_sam_adres_dostaje_konflikt(swiat, monkeypatch):
    """Konkurent zapisał zaproszenie po naszym unieważnieniu: unieważnienie nic nie widzi."""
    wlasciciel = await swiat.jako(swiat.owner)
    await _zapros(wlasciciel)
    [pierwsze] = await _zaproszenia(swiat)
    oryginal = AsyncSession.execute

    async def slepe_uniewaznienie(self, statement, *args, **kwargs):
        if str(statement).startswith("UPDATE zaproszenie"):
            statement = statement.where(false())
        return await oryginal(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", slepe_uniewaznienie)

    odp = await wlasciciel.post(ZAPROSZENIA, json={"email": GOSC, "rola": "member"})

    assert odp.status_code == 409
    assert odp.json()["detail"] not in (None, "", "None")
    assert [z.id for z in await _aktywne(swiat)] == [pierwsze.id]


@pytest.mark.parametrize("zamkniecie", [None, "przyjete_at", "odwolane_at"],
                         ids=["czynne", "przyjete", "odwolane"])
async def test_baza_dopuszcza_jedno_czynne_zaproszenie_adresu_w_zespole(swiat, zamkniecie):
    def nowe(skrot: str, **pola) -> Zaproszenie:
        return Zaproszenie(tenant_id=swiat.a, email=GOSC, rola=MEMBER, token_skrot=skrot,
                           wygasa_at=sesje.teraz(), **pola)

    async with swiat.maker() as s:
        s.add(nowe("1" * 64, **({zamkniecie: sesje.teraz()} if zamkniecie else {})))
        await s.commit()
        s.add(nowe("2" * 64))
        if zamkniecie:
            await s.commit()
        else:
            with pytest.raises(IntegrityError):
                await s.commit()


async def test_admin_nie_zastepuje_czynnego_zaproszenia_na_admina(swiat):
    wystawione = await _zapros(await swiat.jako(swiat.owner), rola="admin")
    [przed] = await _zaproszenia(swiat)

    odp = await (await swiat.jako(swiat.admin)).post(
        ZAPROSZENIA, json={"email": GOSC, "rola": "member"})

    assert odp.status_code == 403
    [po] = await _zaproszenia(swiat)
    assert (po.id, po.rola, po.token_skrot, po.odwolane_at) == (
        przed.id, ADMIN, przed.token_skrot, None)
    gosc = await swiat.jako(swiat.gosc)
    assert (await _przyjmij(gosc, _token(wystawione["link"]))).status_code == 200


async def test_ponowne_wyslanie_w_trakcie_przyjmowania_uniewaznia_stary_link(swiat, monkeypatch):
    wlasciciel = await swiat.jako(swiat.owner)
    pierwsze = await _zapros(wlasciciel)
    gosc = await swiat.jako(swiat.gosc)
    oryginal = AsyncSession.execute
    ponowienia: list = []

    async def ponow_po_odczycie(self, statement, *args, **kwargs):
        wynik = await oryginal(self, statement, *args, **kwargs)
        sql = str(statement)
        if not ponowienia and sql.startswith("SELECT") and "zaproszenie.token_skrot = " in sql:
            ponowienia.append(None)   # przed żądaniem: samo ponowienie też czyta bazę
            ponowienia[0] = await asyncio.wait_for(
                wlasciciel.post(f"{ZAPROSZENIA}/{pierwsze['id']}/ponow"), LIMIT_S)
        return wynik

    monkeypatch.setattr(AsyncSession, "execute", ponow_po_odczycie)

    odp = await asyncio.wait_for(_przyjmij(gosc, _token(pierwsze["link"])), LIMIT_S)

    assert [p.status_code for p in ponowienia] == [200], "ponowienie nie weszło w środek przyjęcia"
    assert odp.status_code == 404
    assert await _rola(swiat, swiat.a, swiat.gosc) is None
    assert (await _zaproszenia(swiat))[0].przyjete_at is None
    nowy = _token(ponowienia[0].json()["link"])
    assert (await _przyjmij(gosc, nowy)).status_code == 200


@pytest.mark.parametrize("email", [
    "bez-malpy", "a\x00@example.com", "\u0130" * 160 + "@example.com",   # lower() wydłuża do 332
], ids=["bez_malpy", "znak_nul", "za_dlugi_po_zmniejszeniu_liter"])
async def test_adres_ktory_nie_jest_adresem_email_nie_dostaje_zaproszenia(swiat, email):
    odp = await (await swiat.jako(swiat.owner)).post(
        ZAPROSZENIA, json={"email": email, "rola": "member"})

    assert odp.status_code == 422
    assert await _zaproszenia(swiat) == []


async def test_bez_adresu_kokpitu_list_z_wzglednym_linkiem_nie_wychodzi(swiat, smtp, monkeypatch):
    monkeypatch.setattr(settings, "adres_publiczny", None)

    wynik = await _zapros(await swiat.jako(swiat.owner))

    assert (wynik["wyslano"], smtp) == (False, [])


async def test_zaproszenie_osoby_ktora_juz_jest_w_zespole_dostaje_konflikt(swiat):
    odp = await (await swiat.jako(swiat.owner)).post(
        ZAPROSZENIA, json={"email": swiat.member.email.upper(), "rola": "viewer"})

    assert odp.status_code == 409
    assert await _zaproszenia(swiat) == []


@pytest.mark.parametrize(("kto", "rola"), [
    ("admin", "admin"), ("admin", "owner"), ("owner", "owner"),
    ("member", "viewer"), ("viewer", "viewer"),
])
async def test_zaproszenie_na_role_ponad_uprawnienia_jest_zabronione(swiat, kto, rola):
    klient = await swiat.jako(getattr(swiat, kto))

    odp = await klient.post(ZAPROSZENIA, json={"email": GOSC, "rola": rola})

    assert odp.status_code == 403
    assert await _zaproszenia(swiat) == []


@pytest.mark.parametrize(("kto", "rola"), [("admin", "viewer"), ("owner", "admin")])
async def test_admin_zaprasza_ponizej_siebie_a_wlasciciel_takze_admina(swiat, kto, rola):
    await _zapros(await swiat.jako(getattr(swiat, kto)), rola=rola)

    assert [z.rola.value for z in await _zaproszenia(swiat)] == [rola]


@pytest.mark.parametrize("cialo", [
    {"email": GOSC, "rola": "krol"},
    {"email": "a" * 309 + "@example.com", "rola": "member"},   # 321 znaków
], ids=["nieznana_rola", "adres_dluzszy_niz_kolumna"])
async def test_niepoprawne_zaproszenie_nie_jest_zapisywane(swiat, cialo):
    odp = await (await swiat.jako(swiat.owner)).post(ZAPROSZENIA, json=cialo)

    assert odp.status_code == 422
    assert await _zaproszenia(swiat) == []


# --- lista, ponowienie, odwołanie -------------------------------------------------------------


async def test_lista_oczekujacych_pokazuje_wygasle_a_pomija_przyjete_odwolane_i_cudze(swiat):
    wlasciciel = await swiat.jako(swiat.owner)
    wygasle = await _zapros(wlasciciel, "wygasle@example.com")
    await _postarz(swiat, 8)
    przyjete = await _zapros(wlasciciel)
    odwolane = await _zapros(wlasciciel, "odwolane@example.com")
    await _zapros(await swiat.jako(swiat.obcy_owner), "cudze@example.com")
    assert (await _przyjmij(await swiat.jako(swiat.gosc), _token(przyjete["link"]))).status_code == 200
    assert (await wlasciciel.delete(f"{ZAPROSZENIA}/{odwolane['id']}")).status_code == 204

    odp = await wlasciciel.get(ZAPROSZENIA)

    assert odp.status_code == 200
    [pozycja] = odp.json()
    assert set(pozycja) == {"id", "email", "rola", "wygasa_at"}
    assert (pozycja["id"], pozycja["email"], pozycja["rola"]) == (
        wygasle["id"], "wygasle@example.com", "member")


@pytest.mark.parametrize("kto", ["member", "viewer"])
async def test_bez_prawa_zapraszania_nie_widac_ani_nie_zmienia_sie_zaproszen(swiat, kto):
    wystawione = await _zapros(await swiat.jako(swiat.owner))
    [przed] = await _zaproszenia(swiat)
    klient = await swiat.jako(getattr(swiat, kto))

    kody = [
        (await klient.get(ZAPROSZENIA)).status_code,
        (await klient.post(f"{ZAPROSZENIA}/{wystawione['id']}/ponow")).status_code,
        (await klient.delete(f"{ZAPROSZENIA}/{wystawione['id']}")).status_code,
    ]

    assert kody == [403, 403, 403]
    [po] = await _zaproszenia(swiat)
    assert (po.token_skrot, po.odwolane_at) == (przed.token_skrot, None)


async def test_wyslij_ponownie_ozywia_wygasle_zaproszenie_i_zabija_stary_link(swiat):
    wlasciciel = await swiat.jako(swiat.owner)
    pierwsze = await _zapros(wlasciciel)
    await _postarz(swiat, 8)

    odp = await wlasciciel.post(f"{ZAPROSZENIA}/{pierwsze['id']}/ponow")

    assert odp.status_code == 200
    assert set(odp.json()) == {"id", "link", "wyslano"}
    [z] = await _aktywne(swiat)
    assert sesje.na_utc(z.wygasa_at) - sesje.teraz() > timedelta(days=6, hours=23)
    gosc = await swiat.jako(swiat.gosc)
    assert (await _przyjmij(gosc, _token(pierwsze["link"]))).status_code == 404
    assert (await _przyjmij(gosc, _token(odp.json()["link"]))).status_code == 200


async def test_odwolane_zaproszenie_nie_daje_czlonkostwa(swiat):
    wlasciciel = await swiat.jako(swiat.owner)
    wystawione = await _zapros(wlasciciel)

    assert (await wlasciciel.delete(f"{ZAPROSZENIA}/{wystawione['id']}")).status_code == 204

    odp = await _przyjmij(await swiat.jako(swiat.gosc), _token(wystawione["link"]))
    assert odp.status_code == 404
    assert await _rola(swiat, swiat.a, swiat.gosc) is None
    assert (await _zaproszenia(swiat))[0].odwolane_at is not None


@pytest.mark.parametrize("zamkniete", ["przyjete", "odwolane"])
async def test_wyslij_ponownie_nie_wskrzesza_zamknietego_zaproszenia(swiat, zamkniete):
    wlasciciel = await swiat.jako(swiat.owner)
    wystawione = await _zapros(wlasciciel)
    if zamkniete == "przyjete":
        gosc = await swiat.jako(swiat.gosc)
        assert (await _przyjmij(gosc, _token(wystawione["link"]))).status_code == 200
    else:
        assert (await wlasciciel.delete(f"{ZAPROSZENIA}/{wystawione['id']}")).status_code == 204

    odp = await wlasciciel.post(f"{ZAPROSZENIA}/{wystawione['id']}/ponow")

    assert odp.status_code in (404, 409)
    assert await _aktywne(swiat) == []


@pytest.mark.parametrize(("kto", "kod"), [("admin", 403), ("obcy_owner", 404)])
async def test_admin_i_obcy_zespol_nie_ponawiaja_ani_nie_odwoluja_zaproszenia_admina(swiat, kto, kod):
    wystawione = await _zapros(await swiat.jako(swiat.owner), rola="admin")
    [przed] = await _zaproszenia(swiat)
    klient = await swiat.jako(getattr(swiat, kto))

    ponowienie = await klient.post(f"{ZAPROSZENIA}/{wystawione['id']}/ponow")
    odwolanie = await klient.delete(f"{ZAPROSZENIA}/{wystawione['id']}")

    assert (ponowienie.status_code, odwolanie.status_code) == (kod, kod)
    [po] = await _zaproszenia(swiat)
    assert (po.token_skrot, po.odwolane_at) == (przed.token_skrot, None)


# --- członkowie -------------------------------------------------------------------------------


async def test_kazdy_w_zespole_widzi_czlonkow_tylko_swojego_zespolu(swiat):
    odp = await (await swiat.jako(swiat.viewer)).get(CZLONKOWIE)

    assert odp.status_code == 200
    assert {(c["user_id"], c["email"], c["rola"]) for c in odp.json()} == {
        (u.id, u.email, rola) for u, rola in (
            (swiat.owner, "owner"), (swiat.owner2, "owner"), (swiat.admin, "admin"),
            (swiat.member, "member"), (swiat.viewer, "viewer"))}
    assert all(set(c) == {"user_id", "email", "rola", "dolaczyl_at"} for c in odp.json())


@pytest.mark.parametrize(("kto", "cel", "nowa"), [
    ("admin", "member", VIEWER), ("admin", "viewer", MEMBER),
    ("owner", "member", ADMIN), ("owner", "admin", MEMBER),
])
async def test_zmiana_roli_w_granicach_uprawnien_zapisuje_nowa_role(swiat, kto, cel, nowa):
    osoba = getattr(swiat, cel)

    odp = await (await swiat.jako(getattr(swiat, kto))).patch(
        f"{CZLONKOWIE}/{osoba.id}", json={"rola": nowa.value})

    assert odp.status_code == 200
    assert (odp.json()["user_id"], odp.json()["rola"]) == (osoba.id, nowa.value)
    assert await _rola(swiat, swiat.a, osoba) == nowa


# AC4: dwóch właścicieli, więc odmowa nie może wynikać z ochrony ostatniego właściciela
@pytest.mark.parametrize(("kto", "cel", "nowa", "zostaje"), [
    ("admin", "member", "owner", MEMBER),
    ("admin", "admin", "owner", ADMIN),
    ("admin", "owner2", "member", OWNER),
    ("admin", "member", "admin", MEMBER),
    ("admin", "admin", "member", ADMIN),
    ("member", "viewer", "member", VIEWER),
    ("viewer", "member", "viewer", MEMBER),
])
async def test_zmiana_roli_ponad_uprawnienia_jest_zabroniona_i_rola_zostaje(
    swiat, kto, cel, nowa, zostaje
):
    osoba = getattr(swiat, cel)

    odp = await (await swiat.jako(getattr(swiat, kto))).patch(
        f"{CZLONKOWIE}/{osoba.id}", json={"rola": nowa})

    assert odp.status_code == 403
    assert await _rola(swiat, swiat.a, osoba) == zostaje


@pytest.mark.parametrize(("kto", "cel", "zostaje"), [
    ("admin", "owner2", OWNER), ("admin", "admin", ADMIN),
    ("member", "viewer", VIEWER), ("viewer", "member", MEMBER),
])
async def test_usuniecie_ponad_uprawnienia_jest_zabronione_i_czlonek_zostaje(
    swiat, kto, cel, zostaje
):
    osoba = getattr(swiat, cel)

    odp = await (await swiat.jako(getattr(swiat, kto))).delete(f"{CZLONKOWIE}/{osoba.id}")

    assert odp.status_code == 403
    assert await _rola(swiat, swiat.a, osoba) == zostaje


@pytest.mark.parametrize(("kto", "cel"), [("admin", "member"), ("owner", "admin")])
async def test_usuniecie_zabiera_czlonkostwo_tylko_w_tym_zespole(swiat, kto, cel):
    osoba = getattr(swiat, cel)
    await _dodaj_czlonkostwo(swiat, swiat.b, osoba, VIEWER)

    odp = await (await swiat.jako(getattr(swiat, kto))).delete(f"{CZLONKOWIE}/{osoba.id}")

    assert odp.status_code == 204
    assert await _rola(swiat, swiat.a, osoba) is None
    assert await _rola(swiat, swiat.b, osoba) == VIEWER


async def test_nie_da_sie_zmienic_ani_usunac_czlonka_cudzego_zespolu(swiat):
    wlasciciel = await swiat.jako(swiat.owner)

    zmiana = await wlasciciel.patch(f"{CZLONKOWIE}/{swiat.gosc.id}", json={"rola": "viewer"})
    usuniecie = await wlasciciel.delete(f"{CZLONKOWIE}/{swiat.gosc.id}")

    assert (zmiana.status_code, usuniecie.status_code) == (404, 404)
    assert zmiana.json() != {"detail": "Not Found"}
    assert usuniecie.json() != {"detail": "Not Found"}
    assert await _rola(swiat, swiat.b, swiat.gosc) == MEMBER


# AC5
async def test_usuniety_czlonek_traci_runy_zespolu_przy_nastepnym_zadaniu(swiat):
    czlonek = await swiat.jako(swiat.member)
    przed = await czlonek.get("/api/runs")
    assert [r["id"] for r in przed.json()] == [swiat.run_a]

    wlasciciel = await swiat.jako(swiat.owner)
    assert (await wlasciciel.delete(f"{CZLONKOWIE}/{swiat.member.id}")).status_code == 204
    po = await czlonek.get("/api/runs")

    assert po.status_code == 403
    assert po.json() == {"detail": sesje.KOMUNIKAT_SESJI}


async def test_usuniety_z_aktywnego_zespolu_przelacza_sie_na_inny_i_pracuje_dalej(swiat):
    await _dodaj_czlonkostwo(swiat, swiat.a, swiat.gosc, MEMBER)
    gosc = await swiat.jako(swiat.gosc)  # starsze członkostwo: Piekarnia
    assert (await gosc.post("/api/zespoly/aktywny", json={"zespol_id": swiat.a})).status_code == 204
    wlasciciel = await swiat.jako(swiat.owner)
    assert (await wlasciciel.delete(f"{CZLONKOWIE}/{swiat.gosc.id}")).status_code == 204
    assert (await gosc.get("/api/runs")).status_code == 403

    lista = await gosc.get("/api/zespoly")
    przelaczenie = await gosc.post("/api/zespoly/aktywny", json={"zespol_id": swiat.b})

    assert [(z["id"], z["aktywny"]) for z in lista.json()] == [(swiat.b, False)]
    assert przelaczenie.status_code == 204
    assert [r["id"] for r in (await gosc.get("/api/runs")).json()] == [swiat.run_b]


# --- przełącznik zespołu ------------------------------------------------------------------------


async def test_lista_zespolow_pokazuje_tylko_swoje_z_rola_i_aktywnym(swiat):
    await _dodaj_czlonkostwo(swiat, swiat.a, swiat.gosc, VIEWER)

    odp = await (await swiat.jako(swiat.gosc)).get("/api/zespoly")

    assert odp.status_code == 200
    assert sorted(odp.json(), key=lambda z: z["nazwa"]) == [
        {"id": swiat.a, "nazwa": "Browarek", "rola": "viewer", "aktywny": False},
        {"id": swiat.b, "nazwa": "Piekarnia", "rola": "member", "aktywny": True},
    ]


async def test_przelaczenie_zespolu_zmienia_widoczne_runy_tylko_w_tej_sesji(swiat):
    await _dodaj_czlonkostwo(swiat, swiat.a, swiat.gosc, VIEWER)
    klient, inne_urzadzenie = await swiat.jako(swiat.gosc), await swiat.jako(swiat.gosc)

    odp = await klient.post("/api/zespoly/aktywny", json={"zespol_id": swiat.a})

    assert odp.status_code == 204
    assert [r["id"] for r in (await klient.get("/api/runs")).json()] == [swiat.run_a]
    assert [r["id"] for r in (await inne_urzadzenie.get("/api/runs")).json()] == [swiat.run_b]


@pytest.mark.parametrize("cel", ["cudzy", "nieistniejacy"])
async def test_nie_da_sie_przelaczyc_na_zespol_do_ktorego_sie_nie_nalezy(swiat, cel):
    gosc = await swiat.jako(swiat.gosc)

    odp = await gosc.post("/api/zespoly/aktywny",
                          json={"zespol_id": swiat.a if cel == "cudzy" else "nie-ma"})

    assert odp.status_code == 404
    assert odp.json() != {"detail": "Not Found"}
    assert await _zespol_sesji(swiat, gosc) == swiat.b


async def test_przelaczenie_bez_tokenu_csrf_nie_zmienia_zespolu(swiat):
    await _dodaj_czlonkostwo(swiat, swiat.a, swiat.gosc, VIEWER)
    gosc = await swiat.jako(swiat.gosc)
    del gosc.headers[NAGLOWEK_CSRF]

    odp = await gosc.post("/api/zespoly/aktywny", json={"zespol_id": swiat.a})

    assert odp.status_code == 403
    assert await _zespol_sesji(swiat, gosc) == swiat.b


async def test_bez_sesji_nie_widac_zespolow(swiat):
    assert (await swiat.anonim().get("/api/zespoly")).status_code == 401
    assert (await swiat.anonim().get("/api/zespoly/token")).status_code == 401


async def test_usuniety_z_aktywnego_zespolu_dostaje_nowy_token_i_nim_przelacza_zespol(swiat):
    await _dodaj_czlonkostwo(swiat, swiat.a, swiat.gosc, MEMBER)
    gosc = await swiat.jako(swiat.gosc)
    assert (await gosc.post("/api/zespoly/aktywny", json={"zespol_id": swiat.a})).status_code == 204
    wlasciciel = await swiat.jako(swiat.owner)
    assert (await wlasciciel.delete(f"{CZLONKOWIE}/{swiat.gosc.id}")).status_code == 204
    del gosc.headers[NAGLOWEK_CSRF]   # po przeładowaniu strony front nie ma już tokenu

    odp = await gosc.get("/api/zespoly/token")

    assert odp.status_code == 200, odp.text
    gosc.headers[NAGLOWEK_CSRF] = odp.json()["csrf"]
    assert (await gosc.post("/api/zespoly/aktywny", json={"zespol_id": swiat.b})).status_code == 204
    assert await _zespol_sesji(swiat, gosc) == swiat.b


# --- opuszczenie zespołu i przeniesienie własności ----------------------------------------------


@pytest.mark.parametrize("kto", ["viewer", "member", "admin", "owner2"])
async def test_kazdy_moze_opuscic_zespol_w_ktorym_zostaje_wlasciciel(swiat, kto):
    osoba = getattr(swiat, kto)

    odp = await (await swiat.jako(osoba)).post("/api/zespol/opusc")

    assert odp.status_code == 204
    assert await _rola(swiat, swiat.a, osoba) is None
    assert await _rola(swiat, swiat.a, swiat.owner) == OWNER


async def test_ostatni_wlasciciel_nie_moze_opuscic_zespolu(swiat):
    odp = await (await swiat.jako(swiat.obcy_owner)).post("/api/zespol/opusc")

    assert (odp.status_code, odp.json()) == (409, {"detail": OSTATNI_WLASCICIEL})
    assert await _rola(swiat, swiat.b, swiat.obcy_owner) == OWNER


async def test_przeniesienie_wlasnosci_robi_z_celu_wlasciciela_a_z_oddajacego_admina(swiat):
    odp = await (await swiat.jako(swiat.owner)).post(
        "/api/zespol/wlasnosc", json={"user_id": swiat.viewer.id})

    assert odp.status_code == 204
    assert await _rola(swiat, swiat.a, swiat.viewer) == OWNER
    assert await _rola(swiat, swiat.a, swiat.owner) == ADMIN


async def test_ostatni_wlasciciel_przenosi_wlasnosc_i_zespol_ma_nadal_jednego_wlasciciela(swiat):
    dawny = await swiat.jako(swiat.obcy_owner)

    odp = await dawny.post("/api/zespol/wlasnosc", json={"user_id": swiat.gosc.id})

    assert odp.status_code == 204
    assert await _rola(swiat, swiat.b, swiat.gosc) == OWNER
    assert await _rola(swiat, swiat.b, swiat.obcy_owner) == ADMIN
    nowy = await swiat.jako(swiat.gosc)
    assert (await nowy.post("/api/zespol/opusc")).status_code == 409
    assert (await dawny.post("/api/zespol/opusc")).status_code == 204


async def test_wlasciciel_ktory_w_miedzyczasie_stracil_wlasnosc_juz_jej_nie_przenosi(swiat):
    """Rola z kontekstu pochodzi sprzed blokady: liczy się ta z bazy."""
    nieaktualny = Kontekst(user_id=swiat.admin.id, tenant_id=swiat.a, rola=OWNER)

    async with swiat.maker() as s:
        with pytest.raises(Zabronione):
            await dostep.przenies_wlasnosc(s, nieaktualny, swiat.member.id)

    assert await _rola(swiat, swiat.a, swiat.member) == MEMBER
    assert await _rola(swiat, swiat.a, swiat.admin) == ADMIN


@pytest.mark.parametrize(("kto", "cel", "kod"), [
    ("admin", "member", 403),
    ("owner", "owner", 409),
    ("owner", "gosc", 404),
])
async def test_odrzucone_przeniesienie_wlasnosci_nie_zmienia_rol(swiat, kto, cel, kod):
    osoby = (swiat.owner, swiat.owner2, swiat.admin, swiat.member)
    przed = [await _rola(swiat, swiat.a, u) for u in osoby]

    odp = await (await swiat.jako(getattr(swiat, kto))).post(
        "/api/zespol/wlasnosc", json={"user_id": getattr(swiat, cel).id})

    assert odp.status_code == kod
    assert odp.json() != {"detail": "Not Found"}
    assert [await _rola(swiat, swiat.a, u) for u in osoby] == przed
    assert await _rola(swiat, swiat.b, swiat.gosc) == MEMBER


@pytest.mark.baza
@tylko_postgres
@pytest.mark.parametrize("operacja", ["opuszczenie", "degradacja", "usuniecie"])
async def test_zespol_ma_wlasciciela_gdy_nowy_wlasciciel_traci_role_w_trakcie_przenoszenia_wlasnosci(
    maker_pg, operacja  # noqa: F811 - fixture z test_dostep
):
    """Druga operacja czeka na pierwszą i ocenia role już po niej: wykonujący nie jest właścicielem."""
    t = await _zespol(maker_pg, "A")
    o1 = await _czlonek(maker_pg, t, OWNER, "o1@przyklad.pl")
    m = await _czlonek(maker_pg, t, MEMBER, "m@przyklad.pl")

    async def druga(s: AsyncSession):
        if operacja == "opuszczenie":
            return await dostep.opusc(s, _ctx(t, m, MEMBER))
        stary = _ctx(t, o1, OWNER)  # kontekst rozstrzygniety przed przeniesieniem
        if operacja == "degradacja":
            return await dostep.zmien_role(s, stary, m, MEMBER)
        return await dostep.usun_czlonka(s, stary, m)

    wyniki = await _przeplot(
        maker_pg, lambda s: dostep.przenies_wlasnosc(s, _ctx(t, o1, OWNER), m), druga)

    assert await _liczba_wlascicieli(maker_pg, t) == 1, wyniki
    assert await _rola_w_bazie(maker_pg, t, m) == OWNER
    # opuszczenie: m jest już jedynym właścicielem; reszta: o1 jest już tylko administratorem
    odmowa = StanNiemozliwy if operacja == "opuszczenie" else Zabronione
    assert wyniki[0] is None and type(wyniki[1]) is odmowa, wyniki


@pytest.mark.parametrize("trasa", ["wyloguj", "wyloguj-wszedzie"])
async def test_usuniety_z_aktywnego_zespolu_moze_sie_wylogowac_i_sesja_przestaje_dzialac(
    swiat, trasa
):
    czlonek, inne_urzadzenie = await swiat.jako(swiat.member), await swiat.jako(swiat.member)
    wlasciciel = await swiat.jako(swiat.owner)
    assert (await wlasciciel.delete(f"{CZLONKOWIE}/{swiat.member.id}")).status_code == 204
    skroty = [sesje.skrot(k.cookies[CIASTECZKO_SESJI]) for k in (czlonek, inne_urzadzenie)]

    odp = await czlonek.post(f"/api/konto/{trasa}")

    assert odp.status_code == 204, odp.text
    async with swiat.maker() as s:
        uniewaznione = [
            (await s.execute(select(Sesja.uniewazniona_at).where(Sesja.skrot == skrot))).scalar_one()
            is not None
            for skrot in skroty
        ]
    assert uniewaznione == [True, trasa == "wyloguj-wszedzie"]


@pytest.mark.parametrize("operacja", ["opuszczenie", "przeniesienie"])
async def test_opuszczenie_i_przeniesienie_wlasnosci_blokuja_wiersze_wlascicieli(
    swiat, monkeypatch, operacja
):
    """SQLite ignoruje FOR UPDATE, więc sprawdzamy zapytanie skompilowane dla PostgreSQL."""
    klient = await swiat.jako(swiat.owner)
    zapytania: list = []
    oryginal = AsyncSession.execute

    async def szpieg(self, statement, *args, **kwargs):
        zapytania.append(statement)
        return await oryginal(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", szpieg)

    if operacja == "opuszczenie":
        odp = await klient.post("/api/zespol/opusc")
    else:
        odp = await klient.post("/api/zespol/wlasnosc", json={"user_id": swiat.member.id})

    assert odp.status_code == 204
    o_wlascicieli = [str(z.compile(dialect=postgresql.dialect())).rstrip()
                     for z in zapytania if "membership.rola =" in str(z) and str(z).startswith("SELECT")]
    assert o_wlascicieli
    assert all(sql.endswith("FOR UPDATE") for sql in o_wlascicieli), o_wlascicieli


# --- rola wykonującego liczy się z chwili zapisu, nie z chwili wejścia żądania -------------------


@pytest.mark.baza
@tylko_postgres
@pytest.mark.parametrize("operacja", ["nadanie_wlasnosci", "usuniecie_wlasciciela"])
async def test_wlasciciel_degradowany_w_trakcie_swojej_operacji_nie_wykonuje_jej_jako_wlasciciel(
    maker_pg, operacja  # noqa: F811
):
    """Trzech właścicieli: odmowa nie może wynikać z ochrony ostatniego właściciela."""
    t = await _zespol(maker_pg, "A")
    degradujacy = await _czlonek(maker_pg, t, OWNER, "o1@przyklad.pl")
    wykonujacy = await _czlonek(maker_pg, t, OWNER, "o2@przyklad.pl")
    trzeci = await _czlonek(maker_pg, t, OWNER, "o3@przyklad.pl")
    czlonek = await _czlonek(maker_pg, t, MEMBER, "c@przyklad.pl")
    stary = _ctx(t, wykonujacy, OWNER)   # rola z wejścia żądania, sprzed degradacji

    async def operacja_b(s: AsyncSession):
        if operacja == "nadanie_wlasnosci":
            return await dostep.zmien_role(s, stary, czlonek, OWNER)
        return await dostep.usun_czlonka(s, stary, trzeci)

    wyniki = await _przeplot(
        maker_pg,
        lambda s: dostep.zmien_role(s, _ctx(t, degradujacy, OWNER), wykonujacy, ADMIN),
        operacja_b,
    )

    assert await _rola_w_bazie(maker_pg, t, wykonujacy) == ADMIN, wyniki
    assert await _rola_w_bazie(maker_pg, t, czlonek) == MEMBER, wyniki
    assert await _rola_w_bazie(maker_pg, t, trzeci) == OWNER, wyniki
    assert type(wyniki[1]) is Zabronione, wyniki


@pytest.mark.baza
@tylko_postgres
async def test_zaproszenie_wystawiane_w_trakcie_przyjmowania_nie_zostawia_linku_po_usunieciu_osoby(
    maker_pg, monkeypatch  # noqa: F811
):
    monkeypatch.setattr(settings, "smtp_host", None)
    monkeypatch.setattr(settings, "adres_publiczny", None)
    t = await _zespol(maker_pg, "A")
    wlasciciel = await _czlonek(maker_pg, t, OWNER, "o@przyklad.pl")
    gosc = await _czlonek(maker_pg, await _zespol(maker_pg, "B"), OWNER, GOSC)
    ctx = _ctx(t, wlasciciel, OWNER)
    async with maker_pg() as s:
        sesja_goscia, _ = await sesje.utworz(s, await s.get(User, gosc))
    async with maker_pg() as s:
        pierwszy = _token((await zespol.zapros(s, ctx, GOSC, "member")).link)

    async def przyjmij(token: str):
        async with maker_pg() as s:
            return await zespol.przyjmij(s, sesja_goscia, gosc, token)

    # A staje po zużyciu zaproszenia, przed założeniem członkostwa i commitem
    wyniki = await _przeplot(
        maker_pg,
        lambda s: zespol.przyjmij(s, sesja_goscia, gosc, pierwszy),
        lambda s: zespol.zapros(s, ctx, GOSC, "member"),
        znacznik="UPDATE zaproszenie",
    )
    assert wyniki[0] == t, wyniki
    async with maker_pg() as s:
        await dostep.usun_czlonka(s, ctx, gosc)

    linki = [pierwszy] + [_token(w.link) for w in wyniki[1:] if isinstance(w, zespol.Wystawione)]
    for token in linki:
        with pytest.raises(NieZnaleziono):
            await przyjmij(token)

    assert await _rola_w_bazie(maker_pg, t, gosc) is None, wyniki
    async with maker_pg() as s:
        czynne = (await s.execute(select(Zaproszenie.id).where(
            Zaproszenie.przyjete_at.is_(None), Zaproszenie.odwolane_at.is_(None)))).all()
    assert czynne == [], wyniki
    assert type(wyniki[1]) is StanNiemozliwy, wyniki


async def _wiersze(swiat) -> tuple[list, list]:
    """Pełne wiersze członkostw i zaproszeń: odmowa nie może zmienić żadnej kolumny."""
    async with swiat.maker() as s:
        return tuple([
            list((await s.execute(select(model.__table__).order_by(model.id))).all())
            for model in (Membership, Zaproszenie)
        ])


@pytest.mark.parametrize(("los", "odmowa"), [
    ("zdegradowany", Zabronione), ("usuniety", BrakCzlonkostwa),
])
@pytest.mark.parametrize("operacja", ["zapros", "ponow", "odwolaj"])
async def test_byly_administrator_nie_rusza_zaproszen_mimo_roli_zapamietanej_w_zadaniu(
    swiat, operacja, los, odmowa
):
    wystawione = await _zapros(await swiat.jako(swiat.owner))
    stary = Kontekst(user_id=swiat.admin.id, tenant_id=swiat.a, rola=ADMIN)
    async with swiat.maker() as s:
        wiersz = (await s.execute(select(Membership).where(
            Membership.tenant_id == swiat.a, Membership.user_id == swiat.admin.id))).scalar_one()
        if los == "usuniety":
            await s.delete(wiersz)
        else:
            wiersz.rola = MEMBER
        await s.commit()
    przed = await _wiersze(swiat)

    async with swiat.maker() as s:
        with pytest.raises(odmowa):
            if operacja == "zapros":
                await zespol.zapros(s, stary, GOSC, "member")   # zastąpiłoby czynne zaproszenie
            else:
                await getattr(zespol, operacja)(s, stary, wystawione["id"])

    assert await _wiersze(swiat) == przed


async def test_usuniecie_ocenia_role_celu_z_bazy_a_nie_te_wczytana_wczesniej(swiat):
    async with swiat.maker() as s:
        # referencja trzymana: mapa tożsamości sesji jest słaba i bez niej obiekt znika
        wczytany = await dostep.czlonkostwo(s, swiat.member.id, swiat.a)
        async with swiat.maker() as inna:
            wiersz = await dostep.czlonkostwo(inna, swiat.member.id, swiat.a)
            wiersz.rola = OWNER
            await inna.commit()
        assert wczytany.rola == MEMBER
        with pytest.raises(Zabronione):
            await dostep.usun_czlonka(
                s, Kontekst(user_id=swiat.admin.id, tenant_id=swiat.a, rola=ADMIN), swiat.member.id)

    assert await _rola(swiat, swiat.a, swiat.member) == OWNER


# --- karta pokazująca inny zespół niż aktywny w sesji ---------------------------------------------


def _zapisy_zespolu(swiat, zaproszenie_id: str) -> dict[str, tuple]:
    return {
        "opuszczenie": ("POST", "/api/zespol/opusc", None),
        "usuniecie": ("DELETE", f"{CZLONKOWIE}/{swiat.gosc.id}", None),
        "zmiana_roli": ("PATCH", f"{CZLONKOWIE}/{swiat.gosc.id}", {"rola": "viewer"}),
        "przekazanie_wlasnosci": ("POST", "/api/zespol/wlasnosc", {"user_id": swiat.gosc.id}),
        "zaproszenie": ("POST", ZAPROSZENIA, {"email": "nowa@example.com", "rola": "member"}),
        "ponowienie": ("POST", f"{ZAPROSZENIA}/{zaproszenie_id}/ponow", None),
        "odwolanie": ("DELETE", f"{ZAPROSZENIA}/{zaproszenie_id}", None),
    }


@pytest.mark.parametrize("naglowek", ["zespol_z_karty", "brak"])
@pytest.mark.parametrize("operacja", [
    "opuszczenie", "usuniecie", "zmiana_roli", "przekazanie_wlasnosci", "zaproszenie",
    "ponowienie", "odwolanie",
])
async def test_zapis_w_zespole_z_karty_pokazujacej_inny_zespol_albo_bez_wskazania_jest_odrzucony(
    swiat, operacja, naglowek
):
    await _dodaj_czlonkostwo(swiat, swiat.b, swiat.owner, OWNER)
    w_b = await _zapros(await swiat.jako(swiat.obcy_owner), "cudzy@example.com")
    karta = await swiat.jako(swiat.owner)   # pokazuje zespół A
    assert karta.headers[NAGLOWEK_ZESPOLU] == swiat.a
    przelaczenie = await karta.post("/api/zespoly/aktywny", json={"zespol_id": swiat.b})
    assert przelaczenie.status_code == 204
    if naglowek == "brak":
        del karta.headers[NAGLOWEK_ZESPOLU]
    metoda, adres, cialo = _zapisy_zespolu(swiat, w_b["id"])[operacja]
    przed = await _wiersze(swiat)

    odp = await karta.request(metoda, adres, json=cialo)

    assert (odp.status_code, odp.json()) == (409, {"detail": ZESPOL_ZMIENIONY})
    assert await _wiersze(swiat) == przed
    # ten sam zapis z właściwym zespołem przechodzi: odmowę dał wyłącznie nagłówek
    karta.headers[NAGLOWEK_ZESPOLU] = swiat.b
    assert (await karta.request(metoda, adres, json=cialo)).is_success
    assert await _wiersze(swiat) != przed


async def _liczba_runnerow(swiat) -> int:
    async with swiat.maker() as s:
        return len((await s.execute(select(Runner.id))).all())


async def test_zwykly_zapis_z_karty_pokazujacej_inny_zespol_niczego_nie_tworzy(swiat):
    karta = await swiat.jako(swiat.owner)
    karta.headers[NAGLOWEK_ZESPOLU] = swiat.b

    odp = await karta.post("/api/runnery", json={"nazwa": "laptop"})

    assert (odp.status_code, odp.json()) == (409, {"detail": ZESPOL_ZMIENIONY})
    assert await _liczba_runnerow(swiat) == 0
    assert (await karta.get("/api/runs")).status_code == 200   # odczytu to nie dotyczy


async def test_zwykly_zapis_poza_zespolem_nie_wymaga_wskazania_zespolu(swiat):
    karta = await swiat.jako(swiat.owner)
    del karta.headers[NAGLOWEK_ZESPOLU]

    odp = await karta.post("/api/runnery", json={"nazwa": "laptop"})

    assert odp.is_success, odp.text
    assert await _liczba_runnerow(swiat) == 1


# --- luki z przebiegu mutacyjnego (HAR-304) ------------------------------------------------------


def _wlasciciel(swiat) -> Kontekst:
    return Kontekst(user_id=swiat.owner.id, tenant_id=swiat.a, rola=OWNER)


@pytest.mark.parametrize(("operacja", "odmowa"), [
    ("zly_adres", NiespojneDane), ("juz_czlonek", StanNiemozliwy),
    ("cudza_rola", Zabronione), ("nieznane_id", NieZnaleziono),
    ("nieznany_token", NieZnaleziono), ("inny_adres", Zabronione),
])
async def test_odmowa_w_sprawie_zaproszenia_zawsze_podaje_powod(swiat, operacja, odmowa):
    wystawione = await _zapros(await swiat.jako(swiat.owner), rola="admin")
    admin = Kontekst(user_id=swiat.admin.id, tenant_id=swiat.a, rola=ADMIN)

    async with swiat.maker() as s:
        with pytest.raises(odmowa) as blad:
            if operacja == "zly_adres":
                await zespol.zapros(s, _wlasciciel(swiat), "bez-malpy", "member")
            elif operacja == "juz_czlonek":
                await zespol.zapros(s, _wlasciciel(swiat), swiat.member.email, "member")
            elif operacja == "cudza_rola":
                await zespol.zapros(s, admin, GOSC, "member")
            elif operacja == "nieznane_id":
                await zespol.odwolaj(s, _wlasciciel(swiat), "nie-ma")
            elif operacja == "nieznany_token":
                await zespol.przyjmij(s, "sesja", swiat.gosc.id, "nie-ma")
            else:
                await zespol.przyjmij(s, "sesja", swiat.obcy_owner.id, _token(wystawione["link"]))

    [powod] = blad.value.args
    assert isinstance(powod, str) and powod


async def test_adres_o_dlugosci_320_znakow_dostaje_zaproszenie(swiat):
    adres = "a" * (320 - len("@example.com")) + "@example.com"

    async with swiat.maker() as s:
        await zespol.zapros(s, _wlasciciel(swiat), adres, "member")

    assert [z.email for z in await _zaproszenia(swiat)] == [adres]


async def test_adres_ktory_po_zmniejszeniu_liter_ma_321_znakow_nie_dostaje_zaproszenia(swiat):
    adres = "\u0130" + "a" * (319 - len("@example.com")) + "@example.com"
    assert (len(adres), len(adres.lower())) == (320, 321)

    async with swiat.maker() as s:
        with pytest.raises(NiespojneDane):
            await zespol.zapros(s, _wlasciciel(swiat), adres, "member")

    assert await _zaproszenia(swiat) == []


async def test_zaproszenie_tego_samego_adresu_w_innym_zespole_nie_przeszkadza_i_zostaje_czynne(swiat):
    cudze = await _zapros(await swiat.jako(swiat.obcy_owner), "nowa@example.com", "admin")

    nasze = await _zapros(await swiat.jako(swiat.admin), "nowa@example.com", "member")

    assert {(z.id, z.tenant_id) for z in await _aktywne(swiat)} == {
        (cudze["id"], swiat.b), (nasze["id"], swiat.a)}


@pytest.mark.parametrize("operacja", ["ponow", "odwolaj"])
async def test_administrator_nie_dowiaduje_sie_o_zaproszeniu_na_admina_w_cudzym_zespole(swiat, operacja):
    cudze = await _zapros(await swiat.jako(swiat.obcy_owner), "nowa@example.com", "admin")
    przed = await _wiersze(swiat)
    admin = Kontekst(user_id=swiat.admin.id, tenant_id=swiat.a, rola=ADMIN)

    async with swiat.maker() as s:
        with pytest.raises(NieZnaleziono):
            await getattr(zespol, operacja)(s, admin, cudze["id"])

    assert await _wiersze(swiat) == przed


async def test_zaproszenie_zamkniete_w_trakcie_ponawiania_nie_dostaje_nowego_linku(swiat, monkeypatch):
    wystawione = await _zapros(await swiat.jako(swiat.owner))
    przed = await _wiersze(swiat)
    oryginal = AsyncSession.execute
    zamkniecia: list = []

    async def zamknij_po_odczycie(self, statement, *args, **kwargs):
        wynik = await oryginal(self, statement, *args, **kwargs)
        if str(statement).startswith("SELECT zaproszenie.email, zaproszenie.rola"):
            zamkniecia.append(await oryginal(
                self, update(Zaproszenie).values(przyjete_at=sesje.teraz())))
        return wynik

    monkeypatch.setattr(AsyncSession, "execute", zamknij_po_odczycie)

    async with swiat.maker() as s:
        with pytest.raises(NieZnaleziono) as odmowa:
            await zespol.ponow(s, _wlasciciel(swiat), wystawione["id"])

    assert len(zamkniecia) == 1, "zamknięcie nie weszło między odczyt a zapis"
    [powod] = odmowa.value.args
    assert isinstance(powod, str) and powod
    assert await _wiersze(swiat) == przed


async def test_ponowne_wyslanie_trafia_na_adres_zaproszonego_z_tematem(swiat, smtp, monkeypatch):
    wlasciciel = await swiat.jako(swiat.owner)
    wystawione = await _zapros(wlasciciel)
    listy: list = []
    monkeypatch.setattr(poczta, "_wyslij_blokujaco",
                        lambda wiadomosc, host, do: listy.append((do, wiadomosc["Subject"])))

    odp = await wlasciciel.post(f"{ZAPROSZENIA}/{wystawione['id']}/ponow")

    assert odp.status_code == 200, odp.text
    [(do, temat)] = listy
    assert do == GOSC
    assert str(temat) not in ("", "None")


async def test_zaproszenie_w_chwili_uplywu_terminu_nie_jest_juz_przyjmowane(swiat, monkeypatch):
    token = _token((await _zapros(await swiat.jako(swiat.owner)))["link"])
    async with swiat.maker() as s:
        sesja, _ = await sesje.utworz(s, await s.get(User, swiat.gosc.id))
    [z] = await _zaproszenia(swiat)
    termin = sesje.na_utc(z.wygasa_at)
    monkeypatch.setattr(sesje, "teraz", lambda: termin)

    async with swiat.maker() as s:
        with pytest.raises(NieZnaleziono) as odmowa:
            await zespol.przyjmij(s, sesja, swiat.gosc.id, token)

    assert odmowa.value.args == (zespol.KOMUNIKAT_LINKU,)
    assert await _rola(swiat, swiat.a, swiat.gosc) is None


async def test_przyjecie_zaproszenia_blokuje_zespol_ktory_zaprasza(swiat, monkeypatch):
    """SQLite ignoruje blokady, więc sprawdzamy zapytanie i jego parametry."""
    token = _token((await _zapros(await swiat.jako(swiat.owner)))["link"])
    klient = await swiat.jako(swiat.gosc)
    zapytania: list = []
    oryginal = AsyncSession.execute

    async def szpieg(self, statement, *args, **kwargs):
        zapytania.append(statement)
        return await oryginal(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", szpieg)

    assert (await _przyjmij(klient, token)).status_code == 200

    blokady = [z.compile(dialect=postgresql.dialect()) for z in zapytania
               if " ".join(str(z).split()).startswith("SELECT tenant.id FROM tenant ")]
    assert [list(b.params.values()) for b in blokady] == [[swiat.a]]
    assert str(blokady[0]).rstrip().endswith("FOR NO KEY UPDATE")


async def test_link_z_zaproszenia_i_z_ponowienia_niesie_token_z_32_losowych_bajtow(swiat):
    wlasciciel = await swiat.jako(swiat.owner)
    pierwsze = await _zapros(wlasciciel)

    ponowione = await wlasciciel.post(f"{ZAPROSZENIA}/{pierwsze['id']}/ponow")

    assert ponowione.status_code == 200, ponowione.text
    # 32 bajty w base64 URL bez dopelnienia to 43 znaki
    assert [len(_token(w["link"])) for w in (pierwsze, ponowione.json())] == [43, 43]


def _kolizja_w_slowach_postgresql(monkeypatch, model, ograniczenie: str) -> None:
    """PostgreSQL podaje w błędzie nazwę ograniczenia, bez kolumn; SQLite odwrotnie."""
    oryginal = Session.flush

    def flush(self, *args, **kwargs):
        if any(isinstance(obiekt, model) for obiekt in self.new):
            raise IntegrityError("INSERT", {}, Exception(
                f'duplicate key value violates unique constraint "{ograniczenie}"'))
        return oryginal(self, *args, **kwargs)

    monkeypatch.setattr(Session, "flush", flush)


async def test_kolizja_czynnych_zaproszen_zgloszona_przez_postgresql_to_konflikt(swiat, monkeypatch):
    _kolizja_w_slowach_postgresql(monkeypatch, Zaproszenie, "uq_zaproszenie_czynne")

    async with swiat.maker() as s:
        with pytest.raises(StanNiemozliwy):
            await zespol.zapros(s, _wlasciciel(swiat), GOSC, "member")

    assert await _zaproszenia(swiat) == []


async def test_inny_blad_zapisu_zaproszenia_nie_udaje_kolizji_adresow(swiat, monkeypatch):
    _kolizja_w_slowach_postgresql(monkeypatch, Zaproszenie, "uq_zaproszenie_token_skrot")

    async with swiat.maker() as s:
        with pytest.raises(IntegrityError):
            await zespol.zapros(s, _wlasciciel(swiat), GOSC, "member")


async def test_czlonkostwo_zgloszone_przez_postgresql_jako_istniejace_zuzywa_link(swiat, monkeypatch):
    token = _token((await _zapros(await swiat.jako(swiat.owner)))["link"])
    async with swiat.maker() as s:
        sesja, _ = await sesje.utworz(s, await s.get(User, swiat.gosc.id))
    _kolizja_w_slowach_postgresql(monkeypatch, Membership, "uq_membership_tenant_user")

    async with swiat.maker() as s:
        assert await zespol.przyjmij(s, sesja, swiat.gosc.id, token) == swiat.a

    assert (await _zaproszenia(swiat))[0].przyjete_at is not None


async def test_oczekujace_zaproszenia_sa_w_kolejnosci_wystawienia_a_remis_rozstrzyga_identyfikator(
    swiat,
):
    dawniej, pozniej = (datetime(2026, 1, d, tzinfo=timezone.utc) for d in (1, 2))
    async with swiat.maker() as s:
        # kolejność zapisu i adresów przeciwna do oczekiwanej przy remisie
        for id_, adres, kiedy in (("z3", "c", dawniej), ("z2", "a", pozniej), ("z1", "b", pozniej)):
            s.add(Zaproszenie(id=id_, tenant_id=swiat.a, email=f"{adres}@example.com", rola=MEMBER,
                              token_skrot=id_, created_at=kiedy, wygasa_at=kiedy))
            await s.flush()
        await s.commit()

    async with swiat.maker() as s:
        lista = await zespol.oczekujace(s, _wlasciciel(swiat))

    assert [z.id for z in lista] == ["z3", "z1", "z2"]
