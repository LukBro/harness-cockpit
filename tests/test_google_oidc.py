"""Logowanie przez Google (OIDC) i laczenie kont (HAR-216).

Testy przed implementacja. Produkcyjna aplikacja `cockpit.api.app.app`, dostawca to atrapa
`atrapa_oidc` (prawdziwy serwer HTTP), baza SQLite w tmp_path; przeploty na PostgreSQL (marker
`baza`). Kazda asercja o skutku czyta dane w nowej sesji bazy.

Wybory, ktorych kontrakt nie ustala: wylaczone logowanie i niedostepny dostawca na `/start` to
przekierowanie `/#google_blad=wylaczone|dostawca`; token bez uzytecznego adresu to `token`.
"""
from __future__ import annotations

import asyncio
import io
import logging
import socket
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
import uvicorn
from httpx import ASGITransport
from pydantic import SecretStr
from sqlalchemy import event, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from atrapa_oidc import BRAK, CLIENT_ID, CLIENT_SECRET, AtrapaOidc
from cockpit.api.app import app
from cockpit.db.models import (
    Base, BlokadaLogowania, Membership, RolaWZespole, Sesja, Tenant, TokenResetu, User,
)
from cockpit.db.session import get_session
from cockpit.services import google_oidc, konta, reset_hasla, sesje
from cockpit.services.errors import BrakDostepu
from cockpit.settings import Settings, settings
from test_dostep import maker_pg, tylko_postgres
from test_wyscig_logowania import _przeplot, _sesja_z_bramka

FIXTURY_Z_INNYCH_TESTOW = (maker_pg,)

HASLO = "Sekret-Hasl0-Alfa"
NOWE_HASLO = "Nowe-Hasl0-Delta"
JAN = "jan@przyklad.pl"
EWA = "ewa@przyklad.pl"
STARA_DATA = datetime(2020, 1, 1, tzinfo=timezone.utc)
LIMIT_S = 20
CALLBACK = "/api/auth/google/callback"
START = "/api/auth/google/start"
DODAJ = "/api/konto/haslo/dodaj"


# --- swiat testu -------------------------------------------------------------------------------


@pytest.fixture
def atrapa():
    a = AtrapaOidc()
    yield a
    a.zamknij()


def _ustaw(monkeypatch, nazwa: str, wartosc) -> None:
    # setitem na __dict__: dziala jak ustawienie pola, a przed implementacja test pada na trasie
    # (404), nie w fixture; ze pola istnieja i czytaja zmienne, sprawdza osobny test nizej
    monkeypatch.setitem(settings.__dict__, nazwa, wartosc)


@pytest.fixture(autouse=True)
def _konfiguracja(monkeypatch, atrapa):
    _ustaw(monkeypatch, "google_client_id", CLIENT_ID)
    _ustaw(monkeypatch, "google_client_secret", SecretStr(CLIENT_SECRET))
    _ustaw(monkeypatch, "google_issuer", atrapa.url)
    monkeypatch.setattr(settings, "adres_publiczny", None)
    monkeypatch.setattr(settings, "smtp_host", None)
    monkeypatch.setattr(settings, "ciasteczko_secure", True)
    for zmienna in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy",
                    "all_proxy"):
        monkeypatch.delenv(zmienna, raising=False)


@pytest.fixture
async def maker(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'google.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _klient() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=ASGITransport(app=app), base_url="https://test")


@pytest.fixture
async def nowy_klient(maker):
    """Kazdy klient to osobna przegladarka (wlasne ciasteczka)."""
    async def _sesja_testowa():
        async with maker() as s:
            yield s

    klienci: list[httpx.AsyncClient] = []

    def utworz() -> httpx.AsyncClient:
        klienci.append(_klient())
        return klienci[-1]

    app.dependency_overrides[get_session] = _sesja_testowa
    yield utworz
    app.dependency_overrides.pop(get_session, None)
    for k in klienci:
        await k.aclose()


@pytest.fixture
def klient(nowy_klient) -> httpx.AsyncClient:
    return nowy_klient()


async def _zgoda(adres_zgody: str) -> str:
    """Przegladarka u dostawcy: zwraca sciezke z zapytaniem, na ktora dostawca ja odsyla."""
    async with httpx.AsyncClient(trust_env=False, timeout=LIMIT_S) as przegladarka:
        odp = await przegladarka.get(adres_zgody)
    assert odp.status_code == 302, odp.text
    cel = urlsplit(odp.headers["location"])
    return f"{cel.path}?{cel.query}"


async def _start(klient) -> str:
    odp = await klient.get(START)
    assert odp.status_code == 302, odp.text
    assert odp.headers["location"].startswith("http://127.0.0.1:"), odp.headers["location"]
    return odp.headers["location"]


async def _przez_google(klient) -> httpx.Response:
    return await klient.get(await _zgoda(await _start(klient)))


def _ciasteczka(odp: httpx.Response, nazwa: str) -> list[dict[str, str]]:
    """Atrybuty kazdego naglowka Set-Cookie o tej nazwie; pod kluczem "" wartosc ciasteczka."""
    wynik = []
    for naglowek in odp.headers.get_list("set-cookie"):
        para, *atrybuty = [c.strip() for c in naglowek.split(";")]
        klucz, _, wartosc = para.partition("=")
        if klucz == nazwa:
            pola = {a.partition("=")[0].lower(): a.partition("=")[2] for a in atrybuty}
            wynik.append({**pola, "": wartosc.strip('"')})
    return wynik


def _odmowa(odp: httpx.Response, kod: str) -> None:
    assert odp.status_code == 302, odp.text
    assert odp.headers["location"] == f"/#google_blad={kod}"
    assert _ciasteczka(odp, "cockpit_sesja") == []


async def _stan_bazy(maker) -> dict[str, list[str]]:
    async with maker() as s:
        return {
            t.name: sorted(str(tuple(w)) for w in (await s.execute(select(t))).all())
            for t in Base.metadata.sorted_tables
        }


async def _wszystkie(maker, model) -> list:
    async with maker() as s:
        return list((await s.execute(select(model))).scalars())


async def _konto_po_adresie(maker, email: str = JAN) -> User:
    async with maker() as s:
        return (await s.execute(select(User).where(User.email == email))).scalar_one()


async def _rejestruj(maker, email: str = JAN, haslo: str = HASLO) -> User:
    async with maker() as s:
        return await konta.zarejestruj(s, email, haslo)


async def _nowa_sesja(maker, user: User) -> str:
    async with maker() as s:
        return (await sesje.utworz(s, user))[0]


async def _sesje(maker, user_id: str) -> dict[str, datetime | None]:
    async with maker() as s:
        wiersze = (await s.execute(select(Sesja).where(Sesja.user_id == user_id))).scalars()
        return {
            w.skrot: None if w.uniewazniona_at is None else sesje.na_utc(w.uniewazniona_at)
            for w in wiersze
        }


async def _token(maker, user: User, token: str, uzyty_at: datetime | None = None) -> None:
    async with maker() as s:
        s.add(TokenResetu(
            user_id=user.id, skrot=sesje.skrot(token), uzyty_at=uzyty_at,
            wygasa_at=sesje.teraz() + timedelta(hours=1),
        ))
        await s.commit()


async def _uzycia_tokenow(maker) -> dict[str, datetime | None]:
    return {
        t.skrot: None if t.uzyty_at is None else sesje.na_utc(t.uzyty_at)
        for t in await _wszystkie(maker, TokenResetu)
    }


async def _logowanie(klient, email: str, haslo: str) -> int:
    odp = await klient.post("/api/konto/logowanie", json={"email": email, "haslo": haslo})
    return odp.status_code


def _sesja_z_odpowiedzi(odp: httpx.Response) -> str:
    (ciasteczko,) = _ciasteczka(odp, "cockpit_sesja")
    return ciasteczko[""]


async def _csrf(klient) -> dict[str, str]:
    return {"X-CSRF-Token": (await klient.get("/api/konto/ja")).json()["csrf"]}


# --- konfiguracja instancji ----------------------------------------------------------------------


def test_zmienne_srodowiskowe_konfiguruja_logowanie_przez_google_a_sekret_nie_widac_w_repr(
    monkeypatch,
):
    monkeypatch.setenv("COCKPIT_GOOGLE_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("COCKPIT_GOOGLE_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("COCKPIT_GOOGLE_ISSUER", "https://inny.example.invalid")

    ustawienia = Settings(_env_file=None)

    assert ustawienia.google_client_id == CLIENT_ID
    assert ustawienia.google_client_secret.get_secret_value() == CLIENT_SECRET
    assert ustawienia.google_issuer == "https://inny.example.invalid"
    assert CLIENT_SECRET not in repr(ustawienia)


def test_bez_zmiennych_dostawca_to_google_a_aplikacja_oauth_nie_jest_ustawiona(monkeypatch):
    for zmienna in ("CLIENT_ID", "CLIENT_SECRET", "ISSUER"):
        monkeypatch.delenv(f"COCKPIT_GOOGLE_{zmienna}", raising=False)

    ustawienia = Settings(_env_file=None)

    assert ustawienia.google_issuer == "https://accounts.google.com"
    assert ustawienia.google_client_id is None
    assert ustawienia.google_client_secret is None


NIEPELNA_KONFIGURACJA = [
    (None, None), (None, CLIENT_SECRET), (CLIENT_ID, None), ("", CLIENT_SECRET), (CLIENT_ID, ""),
]


@pytest.mark.parametrize(("identyfikator", "sekret"), NIEPELNA_KONFIGURACJA)
async def test_bez_pelnej_konfiguracji_instancja_nie_oferuje_google_a_haslo_dziala(
    klient, maker, atrapa, monkeypatch, identyfikator, sekret
):
    _ustaw(monkeypatch, "google_client_id", identyfikator)
    _ustaw(monkeypatch, "google_client_secret", None if sekret is None else SecretStr(sekret))
    await _rejestruj(maker)

    assert (await klient.get("/api/konto/konfiguracja")).json() == {
        "reset_hasla": False, "google": False,
    }
    _odmowa(await klient.get(START), "wylaczone")
    _odmowa(await klient.get(f"{CALLBACK}?code=x&state=y"), "wylaczone")
    assert atrapa.wywolania == []
    assert await _logowanie(klient, JAN, HASLO) == 200


async def test_z_identyfikatorem_i_sekretem_instancja_oferuje_logowanie_przez_google(klient):
    odp = await klient.get("/api/konto/konfiguracja")

    assert odp.json() == {"reset_hasla": False, "google": True}


@pytest.mark.parametrize(("adres_publiczny", "oczekiwany"), [
    (None, "http://localhost:9911" + CALLBACK),
    ("https://kokpit.przyklad.pl", "https://kokpit.przyklad.pl" + CALLBACK),
    ("https://kokpit.przyklad.pl/", "https://kokpit.przyklad.pl" + CALLBACK),
])
async def test_adres_zwrotny_pochodzi_z_ustawien_a_nie_z_naglowka_host(
    klient, maker, monkeypatch, adres_publiczny, oczekiwany
):
    monkeypatch.setattr(settings, "adres_publiczny", adres_publiczny)
    monkeypatch.setattr(settings, "port", 9911)
    await _rejestruj(maker)
    assert await _logowanie(klient, JAN, HASLO) == 200

    start = await klient.get(
        START, headers={"Host": "zlodziej.example", "X-Forwarded-Host": "zlodziej.example"})
    ustawienia = await klient.get("/api/ustawienia/google",
                                  headers={"Host": "zlodziej.example"})

    zapytanie = parse_qs(urlsplit(start.headers["location"]).query)
    assert zapytanie["redirect_uri"] == [oczekiwany]
    assert ustawienia.json()["adres_zwrotny"] == oczekiwany


async def test_ustawienia_pokazuja_aplikacje_oauth_i_adres_zwrotny_ale_nigdy_sekretu(
    klient, maker
):
    await _rejestruj(maker)
    await _logowanie(klient, JAN, HASLO)

    odp = await klient.get("/api/ustawienia/google")

    assert odp.status_code == 200, odp.text
    assert odp.json() == {
        "skonfigurowana": True, "identyfikator": CLIENT_ID, "sekret_ustawiony": True,
        "adres_zwrotny": f"http://localhost:{settings.port}{CALLBACK}",
    }
    assert CLIENT_SECRET not in odp.text


@pytest.mark.parametrize(("identyfikator", "sekret", "sekret_ustawiony"), [
    (None, None, False), (None, CLIENT_SECRET, True), (CLIENT_ID, None, False),
    (CLIENT_ID, "", False),
])
async def test_ustawienia_niepelnej_konfiguracji_mowia_czego_brakuje(
    klient, maker, monkeypatch, identyfikator, sekret, sekret_ustawiony
):
    _ustaw(monkeypatch, "google_client_id", identyfikator)
    _ustaw(monkeypatch, "google_client_secret", None if sekret is None else SecretStr(sekret))
    await _rejestruj(maker)
    await _logowanie(klient, JAN, HASLO)

    dane = (await klient.get("/api/ustawienia/google")).json()

    assert (dane["skonfigurowana"], dane["identyfikator"], dane["sekret_ustawiony"]) == (
        False, identyfikator, sekret_ustawiony)


async def test_ustawien_google_bez_zalogowania_nie_widac(klient):
    assert (await klient.get("/api/ustawienia/google")).status_code == 401


# --- rozpoczecie logowania -----------------------------------------------------------------------


async def test_rozpoczecie_logowania_odsyla_do_dostawcy_ze_swiezym_state_nonce_i_pkce(
    nowy_klient, maker
):
    zapytania = []
    for _ in range(2):
        odp = await nowy_klient().get(START)
        adres = urlsplit(odp.headers["location"])
        assert (odp.status_code, adres.path) == (302, "/authorize")
        zapytania.append({k: v[0] for k, v in parse_qs(adres.query).items()})

    p = zapytania[0]
    assert (p["client_id"], p["response_type"], p["code_challenge_method"]) == (
        CLIENT_ID, "code", "S256")
    assert set(p["scope"].split()) == {"openid", "email"}
    for pole in ("state", "nonce", "code_challenge"):
        assert p[pole] and p[pole] != zapytania[1][pole], pole
    assert CLIENT_SECRET not in str(p)


@pytest.mark.parametrize("secure", [True, False])
async def test_rozpoczete_logowanie_zapamietuje_przegladarke_w_krotkim_ciasteczku(
    klient, monkeypatch, secure
):
    monkeypatch.setattr(settings, "ciasteczko_secure", secure)

    odp = await klient.get(START)

    (c,) = _ciasteczka(odp, "cockpit_google")
    assert c["path"] == "/api/auth/google"
    assert c["max-age"] == "600"
    assert c["samesite"].lower() == "lax"
    assert "httponly" in c
    assert ("secure" in c) is secure


# --- nowy adres ----------------------------------------------------------------------------------


async def test_nowy_adres_dostaje_konto_bez_hasla_z_wlasnym_zespolem_i_sesje(klient, maker):
    odp = await _przez_google(klient)

    assert odp.status_code == 302, odp.text
    assert odp.headers["location"] == "/"
    (user,) = await _wszystkie(maker, User)
    assert user.email == JAN
    assert user.haslo_skrot == konta.BRAK_HASLA
    assert user.email_zweryfikowany_at is not None
    (zespol,) = await _wszystkie(maker, Tenant)
    assert zespol.name == JAN
    assert [(m.user_id, m.tenant_id, m.rola) for m in await _wszystkie(maker, Membership)] == [
        (user.id, zespol.id, RolaWZespole.owner)]
    assert await _sesje(maker, user.id) == {sesje.skrot(_sesja_z_odpowiedzi(odp)): None}
    profil = (await klient.get("/api/konto/ja")).json()
    assert (profil["email"], profil["zespol"], profil["rola"], profil["ma_haslo"]) == (
        JAN, JAN, "owner", False)


async def test_ciasteczko_sesji_po_google_jest_takie_samo_jak_po_hasle_a_ciasteczko_startu_znika(
    klient, nowy_klient, maker
):
    await _rejestruj(maker, EWA)
    haslem = await nowy_klient().post("/api/konto/logowanie",
                                      json={"email": EWA, "haslo": HASLO})

    odp = await _przez_google(klient)

    (z_google,), (z_hasla,) = _ciasteczka(odp, "cockpit_sesja"), _ciasteczka(haslem, "cockpit_sesja")
    assert {k: v for k, v in z_google.items() if k} == {k: v for k, v in z_hasla.items() if k}
    (skasowane,) = _ciasteczka(odp, "cockpit_google")
    assert (skasowane["max-age"], skasowane["path"]) == ("0", "/api/auth/google")


async def test_bardzo_dlugi_adres_daje_zespol_o_nazwie_skroconej_do_200_znakow(
    klient, maker, atrapa
):
    atrapa.email = "a" * 240 + "@x.pl"

    odp = await _przez_google(klient)

    assert odp.headers["location"] == "/"
    assert [t.name for t in await _wszystkie(maker, Tenant)] == ["a" * 200]


@pytest.mark.parametrize(
    "adres", [BRAK, 123, "", "a" * 316 + "@x.pl"], ids=["brak", "liczba", "pusty", "321_znakow"])
async def test_token_bez_uzytecznego_adresu_jest_odrzucony_bez_zapisu(klient, maker, atrapa, adres):
    atrapa.email = adres
    przed = await _stan_bazy(maker)

    _odmowa(await _przez_google(klient), "token")

    assert await _stan_bazy(maker) == przed


async def test_blad_bazy_inny_niz_zajety_adres_nie_jest_brany_za_wyscig(maker, monkeypatch):
    def _inne_ograniczenie(*args):
        raise IntegrityError("INSERT", {}, Exception("FOREIGN KEY constraint failed"))

    monkeypatch.setattr(konta, "dodaj_wlasciciela", _inne_ograniczenie)
    przed = await _stan_bazy(maker)

    async with maker() as s:
        with pytest.raises(IntegrityError):
            await asyncio.wait_for(konta.zaloguj_przez_google(s, JAN), LIMIT_S)

    assert await _stan_bazy(maker) == przed


# --- istniejace konto z niepotwierdzonym adresem: polaczenie ------------------------------------


async def _swiat_do_polaczenia(maker, nowy_klient):
    """Jan z haslem, zalogowany w przegladarce, z sesjami i tokenami; obok Ewa z tym samym."""
    jan = await _rejestruj(maker, JAN)
    ewa = await _rejestruj(maker, EWA)
    stara_przegladarka = nowy_klient()
    assert await _logowanie(stara_przegladarka, JAN, HASLO) == 200
    async with maker() as s:
        await s.execute(update(User).values(haslo_zmienione_at=STARA_DATA))
        s.add(Sesja(
            skrot=sesje.skrot("dawno-wylogowana"), user_id=jan.id,
            tenant_id=(await s.execute(select(Membership.tenant_id)
                                       .where(Membership.user_id == jan.id))).scalar_one(),
            csrf_skrot=sesje.skrot("x"), wygasa_at=sesje.teraz() + timedelta(days=1),
            uniewazniona_at=STARA_DATA,
        ))
        await s.commit()
    await _nowa_sesja(maker, jan)
    await _nowa_sesja(maker, ewa)
    await _token(maker, jan, "token-jana")
    await _token(maker, jan, "token-jana-zuzyty", STARA_DATA)
    await _token(maker, ewa, "token-ewy")
    return jan, ewa, stara_przegladarka


async def test_google_na_istniejacy_adres_loguje_na_to_samo_konto_i_mowi_o_usunietym_hasle(
    klient, nowy_klient, maker, atrapa
):
    jan, _, _ = await _swiat_do_polaczenia(maker, nowy_klient)
    atrapa.email = "  Jan@Przyklad.PL "
    zespoly = (await _stan_bazy(maker))["tenant"], (await _stan_bazy(maker))["membership"]

    odp = await _przez_google(klient)

    assert odp.headers["location"] == "/#google=polaczono"
    assert len(await _wszystkie(maker, User)) == 2
    assert ((await _stan_bazy(maker))["tenant"], (await _stan_bazy(maker))["membership"]) == zespoly
    assert (await klient.get("/api/konto/ja")).json()["email"] == JAN
    zapisany = await _konto_po_adresie(maker)
    assert zapisany.id == jan.id
    assert zapisany.haslo_skrot == konta.BRAK_HASLA
    assert sesje.na_utc(zapisany.haslo_zmienione_at) > STARA_DATA
    assert zapisany.email_zweryfikowany_at is not None


async def test_po_polaczeniu_stare_haslo_przestaje_logowac(klient, nowy_klient, maker):
    await _swiat_do_polaczenia(maker, nowy_klient)

    await _przez_google(klient)

    assert await _logowanie(nowy_klient(), JAN, HASLO) == 401
    assert await _logowanie(nowy_klient(), EWA, HASLO) == 200


async def test_po_polaczeniu_wazna_jest_tylko_nowa_sesja_a_cudze_zostaja(
    klient, nowy_klient, maker
):
    jan, ewa, stara_przegladarka = await _swiat_do_polaczenia(maker, nowy_klient)
    sesje_ewy = await _sesje(maker, ewa.id)

    odp = await _przez_google(klient)

    nowa = sesje.skrot(_sesja_z_odpowiedzi(odp))
    po = await _sesje(maker, jan.id)
    assert {k for k, v in po.items() if v is None} == {nowa}
    assert po[sesje.skrot("dawno-wylogowana")] == STARA_DATA
    assert await _sesje(maker, ewa.id) == sesje_ewy
    assert (await stara_przegladarka.get("/api/konto/ja")).status_code == 401


async def test_po_polaczeniu_linki_resetu_wyslane_wczesniej_nie_dzialaja(
    klient, nowy_klient, maker
):
    await _swiat_do_polaczenia(maker, nowy_klient)

    await _przez_google(klient)

    uzycia = await _uzycia_tokenow(maker)
    assert uzycia[sesje.skrot("token-jana")] is not None
    assert uzycia[sesje.skrot("token-jana-zuzyty")] == STARA_DATA
    assert uzycia[sesje.skrot("token-ewy")] is None
    async with maker() as s:
        with pytest.raises(BrakDostepu):
            await reset_hasla.uzyj(s, "token-jana", NOWE_HASLO)
    assert (await _konto_po_adresie(maker)).haslo_skrot == konta.BRAK_HASLA


async def test_polaczenie_przerwane_przed_zalozeniem_sesji_nie_zostawia_zadnej_zmiany(
    nowy_klient, maker, monkeypatch
):
    await _swiat_do_polaczenia(maker, nowy_klient)
    przed = await _stan_bazy(maker)

    class Awaria(Exception):
        pass

    async def _pada(s, user):
        raise Awaria

    monkeypatch.setattr(sesje, "utworz", _pada)
    async with maker() as s:
        with pytest.raises(Awaria):
            await asyncio.wait_for(konta.zaloguj_przez_google(s, JAN), LIMIT_S)

    assert await _stan_bazy(maker) == przed


async def _sql_operacji(operacja) -> list[str]:
    zapytania: list = []

    def _zapamietaj(stan):
        zapytania.append(stan.statement)

    event.listen(Session, "do_orm_execute", _zapamietaj)
    try:
        await operacja()
    finally:
        event.remove(Session, "do_orm_execute", _zapamietaj)
    # SQLite pomija FOR UPDATE, wiec blokade widac dopiero w SQL dla PostgreSQL
    return [str(z.compile(dialect=postgresql.dialect())) for z in zapytania]


def _blokada_konta_przed_zapisami(sql: list[str]) -> None:
    blokady = [i for i, q in enumerate(sql)
               if q.startswith("SELECT") and 'FROM "user"' in q and q.endswith("FOR UPDATE")]
    assert blokady, sql
    zapisy = [i for i, q in enumerate(sql) if q.startswith("UPDATE")]
    assert zapisy and blokady[0] < min(zapisy), sql


async def test_polaczenie_blokuje_konto_przed_uniewaznieniem_sesji_i_tokenow(
    nowy_klient, maker
):
    await _swiat_do_polaczenia(maker, nowy_klient)

    async def polacz():
        async with maker() as s:
            await konta.zaloguj_przez_google(s, JAN)

    _blokada_konta_przed_zapisami(await _sql_operacji(polacz))


async def test_zmiana_hasla_blokuje_konto_przed_sprawdzeniem_starego_hasla(maker):
    user = await _rejestruj(maker)
    biezaca = await _nowa_sesja(maker, user)

    async def zmien():
        async with maker() as s:
            await konta.zmien_haslo_uzytkownika(s, user.id, HASLO, NOWE_HASLO, biezaca)

    _blokada_konta_przed_zapisami(await _sql_operacji(zmien))


async def test_dodanie_hasla_blokuje_konto_przed_sprawdzeniem_czy_hasla_brak(klient, maker):
    odp = await _przez_google(klient)
    user = await _konto_po_adresie(maker)

    async def dodaj():
        async with maker() as s:
            await konta.dodaj_haslo(s, user.id, NOWE_HASLO, _sesja_z_odpowiedzi(odp))

    sql = await _sql_operacji(dodaj)

    assert any('FROM "user"' in q and q.endswith("FOR UPDATE") for q in sql), sql


# --- konto z potwierdzonym adresem: nic nie rusza ------------------------------------------------


async def test_google_na_konto_z_potwierdzonym_adresem_nie_rusza_hasla_ani_sesji(
    klient, maker
):
    jan = await _rejestruj(maker)
    await _nowa_sesja(maker, jan)
    await _token(maker, jan, "token-jana")
    async with maker() as s:
        await s.execute(update(User).values(email_zweryfikowany_at=STARA_DATA))
        await s.commit()
    przed = await _stan_bazy(maker)

    odp = await _przez_google(klient)

    assert odp.headers["location"] == "/"
    po = await _stan_bazy(maker)
    assert po["user"] == przed["user"]
    assert po["token_resetu"] == przed["token_resetu"]
    assert sorted((await _sesje(maker, jan.id)).values(), key=str) == [None, None]


async def test_drugie_logowanie_google_zachowuje_haslo_ustawione_po_polaczeniu(
    klient, nowy_klient, maker
):
    await _swiat_do_polaczenia(maker, nowy_klient)
    await _przez_google(klient)
    async with maker() as s:
        konto = (await s.execute(select(User).where(User.email == JAN))).scalar_one()
        await konta.ustaw_haslo(s, konto, NOWE_HASLO)
        await s.commit()
    zapisany = (await _konto_po_adresie(maker)).haslo_skrot

    druga = nowy_klient()
    odp = await _przez_google(druga)

    assert odp.headers["location"] == "/"
    assert (await _konto_po_adresie(maker)).haslo_skrot == zapisany
    assert (await klient.get("/api/konto/ja")).status_code == 200
    assert await _logowanie(nowy_klient(), JAN, NOWE_HASLO) == 200


# --- email_verified ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "wartosc", [False, "true", 1, None, BRAK], ids=["false", "napis", "jeden", "null", "brak"])
@pytest.mark.parametrize("stan", ["brak_konta", "niepolaczone", "polaczone"])
async def test_adres_niepotwierdzony_przez_google_jest_odrzucony_bez_zadnego_zapisu(
    klient, nowy_klient, maker, atrapa, stan, wartosc
):
    if stan == "niepolaczone":
        await _swiat_do_polaczenia(maker, nowy_klient)
    elif stan == "polaczone":
        assert (await _przez_google(nowy_klient())).headers["location"] == "/"
    atrapa.email_verified = wartosc
    przed = await _stan_bazy(maker)

    _odmowa(await _przez_google(klient), "niezweryfikowany")

    assert await _stan_bazy(maker) == przed


# --- zly token i awarie dostawcy -----------------------------------------------------------------


@pytest.mark.parametrize(
    "wada",
    ["podpis", "iss", "aud", "exp", "nonce", "bez_iss", "bez_aud", "bez_exp", "bez_nonce"])
async def test_falszywy_albo_niewazny_token_tozsamosci_nie_loguje_i_nic_nie_zapisuje(
    klient, maker, atrapa, wada
):
    atrapa.wada = wada
    przed = await _stan_bazy(maker)

    odp = await _przez_google(klient)

    _odmowa(odp, "token")
    assert _ciasteczka(odp, "cockpit_google")[0]["max-age"] == "0"
    assert await _stan_bazy(maker) == przed


@pytest.mark.parametrize("tryb", ["500", "nie_json", "pusty_json", "zerwij"])
@pytest.mark.parametrize("punkt", ["token", "jwks"])
async def test_awaria_dostawcy_po_powrocie_daje_komunikat_zamiast_bledu_serwera(
    klient, maker, atrapa, punkt, tryb
):
    powrot = await _zgoda(await _start(klient))
    atrapa.awaria[punkt] = tryb
    przed = await _stan_bazy(maker)

    odp = await klient.get(powrot)

    _odmowa(odp, "dostawca")
    assert await _stan_bazy(maker) == przed


@pytest.mark.parametrize("tryb", ["500", "nie_json", "pusty_json", "zerwij"])
async def test_awaria_konfiguracji_dostawcy_przy_rozpoczeciu_daje_komunikat(klient, atrapa, tryb):
    atrapa.awaria["discovery"] = tryb

    _odmowa(await klient.get(START), "dostawca")


async def test_niedostepny_dostawca_daje_komunikat_zamiast_bledu_serwera(klient, monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    _ustaw(monkeypatch, "google_issuer", f"http://127.0.0.1:{port}")

    _odmowa(await klient.get(START), "dostawca")


@pytest.mark.parametrize("pole", ["authorization_endpoint", "token_endpoint", "jwks_uri"])
async def test_dostawca_bez_jednego_z_wymaganych_adresow_nie_rozpoczyna_logowania(
    klient, maker, atrapa, pole
):
    atrapa.awaria["discovery"] = {k: v for k, v in atrapa._discovery().items() if k != pole}
    przed = await _stan_bazy(maker)

    _odmowa(await klient.get(START), "dostawca")

    assert await _stan_bazy(maker) == przed


async def test_adres_zgody_ktorego_nie_da_sie_zapisac_daje_komunikat_przy_rozpoczeciu(
    klient, maker, atrapa
):
    atrapa.awaria["discovery"] = {
        **atrapa._discovery(), "authorization_endpoint": f"{atrapa.url}/authorize\ud800",
    }
    przed = await _stan_bazy(maker)

    _odmowa(await klient.get(START), "dostawca")

    assert await _stan_bazy(maker) == przed


async def test_odpowiedz_dostawcy_ktora_nie_jest_obiektem_daje_komunikat_przy_rozpoczeciu(
    klient, maker, atrapa
):
    atrapa.awaria["discovery"] = []
    przed = await _stan_bazy(maker)

    _odmowa(await klient.get(START), "dostawca")

    assert await _stan_bazy(maker) == przed


@pytest.mark.parametrize(("punkt", "tresc"), [("token", []), ("jwks", []), ("jwks", {"keys": 1})],
                         ids=["token_lista", "jwks_lista", "klucze_liczba"])
async def test_odpowiedz_dostawcy_o_zlym_ksztalcie_po_powrocie_daje_komunikat(
    klient, maker, atrapa, punkt, tresc
):
    powrot = await _zgoda(await _start(klient))
    atrapa.awaria[punkt] = tresc
    przed = await _stan_bazy(maker)

    _odmowa(await klient.get(powrot), "dostawca")

    assert await _stan_bazy(maker) == przed


async def test_brak_pliku_certyfikatow_serwera_daje_komunikat_przy_rozpoczeciu(
    klient, maker, monkeypatch, tmp_path
):
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "nie-ma.pem"))
    przed = await _stan_bazy(maker)

    _odmowa(await klient.get(START), "dostawca")

    assert await _stan_bazy(maker) == przed


async def test_brak_pliku_certyfikatow_serwera_daje_komunikat_po_powrocie(
    klient, maker, atrapa, monkeypatch, tmp_path
):
    powrot = await _zgoda(await _start(klient))
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "nie-ma.pem"))
    przed = await _stan_bazy(maker)

    _odmowa(await klient.get(powrot), "dostawca")

    assert atrapa.wywolania.count("token") == 0
    assert await _stan_bazy(maker) == przed


# brak obslugi socks, nieznany schemat, port nie bedacy liczba: kazdy pada innym wyjatkiem httpx
ZLE_PROXY = ["socks5://127.0.0.1:1080", "ftp://p:1", "http://p:abc"]


@pytest.mark.parametrize("proxy", ZLE_PROXY, ids=["socks", "ftp", "zly_port"])
async def test_zle_ustawiony_serwer_posredniczacy_daje_komunikat_przy_rozpoczeciu(
    klient, maker, monkeypatch, proxy
):
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    przed = await _stan_bazy(maker)

    _odmowa(await klient.get(START), "dostawca")

    assert await _stan_bazy(maker) == przed


@pytest.mark.parametrize("proxy", ZLE_PROXY, ids=["socks", "ftp", "zly_port"])
async def test_zle_ustawiony_serwer_posredniczacy_daje_komunikat_po_powrocie(
    klient, maker, atrapa, monkeypatch, proxy
):
    powrot = await _zgoda(await _start(klient))
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    przed = await _stan_bazy(maker)

    _odmowa(await klient.get(powrot), "dostawca")

    assert atrapa.wywolania.count("token") == 0
    assert await _stan_bazy(maker) == przed


# port spoza zakresu: klient HTTP przyjmuje adres, a pada dopiero przy laczeniu, w grupie wyjatkow
ZLY_PORT = "http://127.0.0.1:99999"


def _bez_wyjatkow_od_proxy(monkeypatch) -> None:
    for zmienna in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(zmienna, raising=False)


async def test_dostawca_pod_adresem_z_portem_spoza_zakresu_nie_rozpoczyna_logowania(
    klient, maker, monkeypatch
):
    _bez_wyjatkow_od_proxy(monkeypatch)
    _ustaw(monkeypatch, "google_issuer", ZLY_PORT)
    przed = await _stan_bazy(maker)

    _odmowa(await klient.get(START), "dostawca")

    assert await _stan_bazy(maker) == przed


@pytest.mark.parametrize("etap", ["rozpoczecie", "powrot"])
@pytest.mark.parametrize("zmienna", ["HTTP_PROXY", "HTTPS_PROXY"])
async def test_serwer_posredniczacy_z_portem_spoza_zakresu_daje_komunikat(
    klient, maker, atrapa, monkeypatch, zmienna, etap
):
    _bez_wyjatkow_od_proxy(monkeypatch)
    adres = await _zgoda(await _start(klient)) if etap == "powrot" else START
    if zmienna == "HTTPS_PROXY":   # to proxy dotyczy tylko dostawcy pod https
        _ustaw(monkeypatch, "google_issuer", "https://127.0.0.1:1")
    monkeypatch.setenv(zmienna, ZLY_PORT)
    przed = await _stan_bazy(maker)

    _odmowa(await klient.get(adres), "dostawca")

    assert atrapa.wywolania.count("token") == 0
    assert await _stan_bazy(maker) == przed


@pytest.mark.parametrize(
    ("pole", "wymiany_kodu"), [("token_endpoint", 0), ("jwks_uri", 1)],
    ids=["token_endpoint", "jwks_uri"])
async def test_adres_od_dostawcy_z_portem_spoza_zakresu_daje_komunikat_po_powrocie(
    klient, maker, atrapa, monkeypatch, pole, wymiany_kodu
):
    _bez_wyjatkow_od_proxy(monkeypatch)
    powrot = await _zgoda(await _start(klient))
    atrapa.awaria["discovery"] = {**atrapa._discovery(), pole: f"{ZLY_PORT}/x"}
    przed = await _stan_bazy(maker)

    _odmowa(await klient.get(powrot), "dostawca")

    assert atrapa.wywolania.count("token") == wymiany_kodu
    assert atrapa.wywolania.count("jwks") == 0
    assert await _stan_bazy(maker) == przed


@pytest.mark.parametrize("wyjatki", [
    [RuntimeError("blad programu")],
    [OverflowError("connect(): port must be 0-65535."), RuntimeError("blad programu")],
], ids=["tylko_inny_blad", "zly_port_razem_z_innym_bledem"])
async def test_grupa_bledow_z_czyms_wiecej_niz_zly_port_nie_udaje_awarii_dostawcy(
    monkeypatch, wyjatki
):
    grupa = ExceptionGroup("polaczenie", wyjatki)

    def _pada(zadanie: httpx.Request) -> httpx.Response:
        raise grupa

    monkeypatch.setattr(
        google_oidc, "_klient", lambda: httpx.AsyncClient(transport=httpx.MockTransport(_pada)))

    with pytest.raises(ExceptionGroup) as zlapany:
        await asyncio.wait_for(google_oidc.rozpocznij(), LIMIT_S)

    assert zlapany.value is grupa


async def test_blad_dostawcy_inny_niz_rezygnacja_nie_loguje_mimo_waznego_kodu(
    klient, maker, atrapa
):
    powrot = await _zgoda(await _start(klient))
    przed = await _stan_bazy(maker)

    _odmowa(await klient.get(f"{powrot}&error=server_error"), "dostawca")

    assert atrapa.wywolania.count("token") == 0
    assert await _stan_bazy(maker) == przed


async def test_powrot_bez_kodu_jest_odrzucony_bez_pytania_dostawcy(klient, maker, atrapa):
    adres = urlsplit(await _zgoda(await _start(klient)))
    (state,) = parse_qs(adres.query)["state"]
    przed = await _stan_bazy(maker)

    _odmowa(await klient.get(f"{adres.path}?{urlencode({'state': state})}"), "dostawca")

    assert atrapa.wywolania.count("token") == 0
    assert await _stan_bazy(maker) == przed


async def test_adres_ze_znakiem_ktorego_baza_nie_przyjmie_jest_odrzucony_bez_zapisu(
    klient, maker, atrapa
):
    atrapa.email = "jan\x00@przyklad.pl"
    przed = await _stan_bazy(maker)

    _odmowa(await _przez_google(klient), "token")

    assert await _stan_bazy(maker) == przed


async def test_rezygnacja_u_dostawcy_wraca_z_komunikatem_bez_sesji(klient, maker, atrapa):
    atrapa.odmowa = True
    przed = await _stan_bazy(maker)

    odp = await _przez_google(klient)

    _odmowa(odp, "anulowano")
    assert _ciasteczka(odp, "cockpit_google")[0]["max-age"] == "0"
    assert atrapa.wywolania.count("token") == 0
    assert await _stan_bazy(maker) == przed


# --- state zwiazany z przegladarka ---------------------------------------------------------------


def _z_innym_state(powrot: str, state: str | None) -> str:
    adres = urlsplit(powrot)
    zapytanie = {k: v[0] for k, v in parse_qs(adres.query).items()}
    if state is None:
        del zapytanie["state"]
    else:
        zapytanie["state"] = state
    return f"{adres.path}?{urlencode(zapytanie)}"


@pytest.mark.parametrize("state", ["obcy", "", "zażółć", None],
                         ids=["obcy", "pusty", "spoza_ascii", "brak"])
async def test_powrot_z_innym_state_niz_przy_starcie_jest_odrzucony_bez_pytania_dostawcy(
    klient, maker, atrapa, state
):
    powrot = await _zgoda(await _start(klient))
    przed = await _stan_bazy(maker)

    _odmowa(await klient.get(_z_innym_state(powrot, state)), "stan")

    assert atrapa.wywolania.count("token") == 0
    assert await _stan_bazy(maker) == przed


@pytest.mark.parametrize("druga_tez_zaczela", [False, True])
async def test_link_powrotny_otwarty_w_cudzej_przegladarce_nie_loguje(
    nowy_klient, maker, atrapa, druga_tez_zaczela
):
    napastnik, ofiara = nowy_klient(), nowy_klient()
    powrot = await _zgoda(await _start(napastnik))
    if druga_tez_zaczela:
        await _start(ofiara)

    _odmowa(await ofiara.get(powrot), "stan")

    assert atrapa.wywolania.count("token") == 0
    assert await _wszystkie(maker, User) == []


async def test_zepsute_ciasteczko_rozpoczetego_logowania_to_blad_stanu_a_nie_awaria(klient, atrapa):
    powrot = await _zgoda(await _start(klient))
    klient.cookies.clear()

    odp = await klient.get(powrot, headers={"Cookie": "cockpit_google=%%%nie-do-odczytania"})

    _odmowa(odp, "stan")
    assert atrapa.wywolania.count("token") == 0


@pytest.mark.parametrize("zapytanie", ["code=x", "code=x&state="], ids=["bez_state", "pusty_state"])
async def test_ciasteczko_z_pustym_state_nie_przepuszcza_powrotu_bez_state(
    klient, maker, atrapa, zapytanie
):
    przed = await _stan_bazy(maker)

    odp = await klient.get(f"{CALLBACK}?{zapytanie}",
                           headers={"Cookie": "cockpit_google=.nonce.verifier"})

    _odmowa(odp, "stan")
    assert atrapa.wywolania.count("token") == 0
    assert await _stan_bazy(maker) == przed


async def test_powrotnego_linku_nie_da_sie_uzyc_drugi_raz(klient, maker):
    powrot = await _zgoda(await _start(klient))
    assert (await klient.get(powrot)).headers["location"] == "/"

    _odmowa(await klient.get(powrot), "stan")

    assert len(await _wszystkie(maker, Sesja)) == 1


# --- kod i state poza logiem dostepu -------------------------------------------------------------


@pytest.fixture
def log_dostepu():
    """Prawdziwa konfiguracja logow uvicorna; zwraca bufor z tym, co wypisal log dostepu."""
    nazwy = ("uvicorn", "uvicorn.error", "uvicorn.access")
    przed = {n: (list(logging.getLogger(n).handlers), logging.getLogger(n).level,
                 logging.getLogger(n).propagate) for n in nazwy}
    uvicorn.Config(app)   # dictConfig jak przy starcie serwera
    bufor = io.StringIO()
    (handler,) = logging.getLogger("uvicorn.access").handlers
    handler.setStream(bufor)
    yield bufor
    for n, (handlery, poziom, propagacja) in przed.items():
        logger = logging.getLogger(n)
        logger.handlers, logger.propagate = handlery, propagacja
        logger.setLevel(poziom)


def _wpis_dostepu(sciezka: str) -> None:
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "127.0.0.1:50000", "GET", sciezka, "1.1", 302)


def test_log_dostepu_zapisuje_powrot_od_dostawcy_bez_kodu_i_state(log_dostepu):
    _wpis_dostepu(f"{CALLBACK}?code=TAJNY-KOD-123&state=TAJNY-STATE-456")
    _wpis_dostepu(f"{CALLBACK}?state=TAJNY-STATE-789&code=TAJNY-KOD-000")
    _wpis_dostepu("/api/runs/abc?po_seq=5")

    log = log_dostepu.getvalue()
    assert log.count(CALLBACK) == 2, log
    assert "TAJNY" not in log
    assert "/api/runs/abc?po_seq=5" in log   # inne adresy bez zmian


# --- logowanie haslem na konto bez hasla ---------------------------------------------------------


def test_znacznik_braku_hasla_nie_jest_skrotem_i_zadne_haslo_do_niego_nie_pasuje():
    assert not konta.BRAK_HASLA.startswith("$argon2")
    assert len(konta.BRAK_HASLA) <= User.__table__.c.haslo_skrot.type.length
    assert konta._zgodne(konta.BRAK_HASLA, konta.BRAK_HASLA) is False


async def test_logowanie_haslem_na_konto_bez_hasla_trwa_i_odpowiada_jak_przy_zlym_hasle(
    klient, nowy_klient, maker, monkeypatch
):
    await _przez_google(klient)
    sprawdzone: list[str] = []
    zgodne = konta._zgodne

    def _podsluch(skrot: str, haslo: str) -> bool:
        sprawdzone.append(skrot)
        return zgodne(skrot, haslo)

    monkeypatch.setattr(konta, "_zgodne", _podsluch)

    odp = await nowy_klient().post("/api/konto/logowanie",
                                   json={"email": JAN, "haslo": konta.BRAK_HASLA})

    assert (odp.status_code, odp.json()) == (401, {"detail": konta.KOMUNIKAT_LOGOWANIA})
    assert konta._SKROT_ATRAPY in sprawdzone   # pelny koszt argon2, jak dla nieznanego adresu
    assert [w.nieudane for w in await _wszystkie(maker, BlokadaLogowania)] == [1, 1]


# --- dodanie hasla na koncie bez hasla -----------------------------------------------------------


async def test_konto_z_google_dodaje_haslo_bez_poczty_i_bez_starego_hasla(
    klient, nowy_klient, maker
):
    await _przez_google(klient)
    async with maker() as s:
        await s.execute(update(User).values(haslo_zmienione_at=STARA_DATA))
        await s.commit()

    odp = await klient.post(DODAJ, json={"nowe": NOWE_HASLO}, headers=await _csrf(klient))

    assert odp.status_code == 204, odp.text
    zapisany = await _konto_po_adresie(maker)
    assert zapisany.haslo_skrot.startswith("$argon2id$")
    assert sesje.na_utc(zapisany.haslo_zmienione_at) > STARA_DATA
    assert (await klient.get("/api/konto/ja")).json()["ma_haslo"] is True
    assert await _logowanie(nowy_klient(), JAN, NOWE_HASLO) == 200


async def test_konto_z_haslem_nie_ustawi_nowego_bez_podania_obecnego(klient, nowy_klient, maker):
    await _rejestruj(maker)
    await _logowanie(klient, JAN, HASLO)
    przed = (await _konto_po_adresie(maker)).haslo_skrot

    odp = await klient.post(DODAJ, json={"nowe": NOWE_HASLO}, headers=await _csrf(klient))

    assert odp.status_code == 409, odp.text
    assert (await _konto_po_adresie(maker)).haslo_skrot == przed
    assert await _logowanie(nowy_klient(), JAN, NOWE_HASLO) == 401


@pytest.mark.parametrize(("naglowki", "kod"), [
    ({}, 403), ({"X-CSRF-Token": "zly"}, 403),
], ids=["bez_tokenu", "zly_token"])
async def test_dodanie_hasla_bez_tokenu_csrf_jest_odrzucone(klient, maker, naglowki, kod):
    await _przez_google(klient)

    odp = await klient.post(DODAJ, json={"nowe": NOWE_HASLO}, headers=naglowki)

    assert odp.status_code == kod, odp.text
    assert (await _konto_po_adresie(maker)).haslo_skrot == konta.BRAK_HASLA


async def test_dodanie_hasla_bez_sesji_daje_401(klient):
    assert (await klient.post(DODAJ, json={"nowe": NOWE_HASLO})).status_code == 401


@pytest.mark.parametrize(("haslo", "status"), [
    ("1234567", 409), ("12345678", 204), ("h" * 256, 204), ("h" * 257, 422),
], ids=["7", "8", "256", "257"])
async def test_dodawane_haslo_ma_te_same_granice_dlugosci_co_przy_zmianie(
    klient, maker, haslo, status
):
    await _przez_google(klient)

    odp = await klient.post(DODAJ, json={"nowe": haslo}, headers=await _csrf(klient))

    assert odp.status_code == status, odp.text
    assert ((await _konto_po_adresie(maker)).haslo_skrot == konta.BRAK_HASLA) is (status != 204)


async def test_sesja_uniewazniona_w_miedzyczasie_nie_ustawi_hasla(klient, maker):
    odp = await _przez_google(klient)
    identyfikator = _sesja_z_odpowiedzi(odp)
    user = await _konto_po_adresie(maker)
    async with maker() as s:
        await sesje.wyloguj(s, identyfikator)

    async with maker() as s:
        with pytest.raises(BrakDostepu):
            await konta.dodaj_haslo(s, user.id, NOWE_HASLO, identyfikator)
        await s.commit()

    assert (await _konto_po_adresie(maker)).haslo_skrot == konta.BRAK_HASLA


async def test_sesja_innego_uzytkownika_nie_ustawi_hasla_na_cudzym_koncie(klient, maker):
    await _przez_google(klient)
    jan = await _konto_po_adresie(maker)
    sesja_ewy = await _nowa_sesja(maker, await _rejestruj(maker, EWA))
    przed = await _stan_bazy(maker)

    async with maker() as s:
        with pytest.raises(BrakDostepu):
            await konta.dodaj_haslo(s, jan.id, NOWE_HASLO, sesja_ewy)
        await s.commit()

    assert (await _konto_po_adresie(maker)).haslo_skrot == konta.BRAK_HASLA
    assert await _stan_bazy(maker) == przed


async def test_wygasla_sesja_nie_ustawi_hasla(klient, maker):
    identyfikator = _sesja_z_odpowiedzi(await _przez_google(klient))
    user = await _konto_po_adresie(maker)
    async with maker() as s:
        await s.execute(update(Sesja).values(wygasa_at=sesje.teraz() - timedelta(seconds=1)))
        await s.commit()
    przed = await _stan_bazy(maker)

    async with maker() as s:
        with pytest.raises(BrakDostepu):
            await konta.dodaj_haslo(s, user.id, NOWE_HASLO, identyfikator)
        await s.commit()

    assert (await _konto_po_adresie(maker)).haslo_skrot == konta.BRAK_HASLA
    assert await _stan_bazy(maker) == przed


async def test_profil_konta_z_haslem_mowi_ze_ma_haslo(klient, maker):
    await _rejestruj(maker)
    await _logowanie(klient, JAN, HASLO)

    assert (await klient.get("/api/konto/ja")).json()["ma_haslo"] is True


async def test_wylogowanie_po_google_uniewaznia_sesje_w_bazie(klient, maker):
    odp = await _przez_google(klient)
    identyfikator = _sesja_z_odpowiedzi(odp)
    user = await _konto_po_adresie(maker)

    wyloguj = await klient.post("/api/konto/wyloguj", headers=await _csrf(klient))

    assert wyloguj.status_code == 204, wyloguj.text
    assert (await _sesje(maker, user.id))[sesje.skrot(identyfikator)] is not None
    klient.cookies.clear()
    stare = await klient.get("/api/konto/ja", headers={"Cookie": f"cockpit_sesja={identyfikator}"})
    assert stare.status_code == 401


# --- przeploty na PostgreSQL ---------------------------------------------------------------------


async def _przez_serwis(s, email: str = JAN):
    return await konta.zaloguj_przez_google(s, email)


@pytest.mark.baza
@tylko_postgres
@pytest.mark.parametrize("pierwsze", ["polaczenie", "zmiana_hasla"])
async def test_polaczenie_przeplecione_ze_zmiana_hasla_nie_zostawia_hasla_ze_starej_sesji(
    maker_pg, pierwsze
):
    jan = await _rejestruj(maker_pg)
    stara = await _nowa_sesja(maker_pg, jan)
    bramka = _sesja_z_bramka(maker_pg, "UPDATE sesja")

    async def polacz(sesja):
        async with sesja as s:
            return await _przez_serwis(s)

    async def zmien(sesja):
        async with sesja as s:
            try:
                await konta.zmien_haslo_uzytkownika(s, jan.id, HASLO, NOWE_HASLO, stara)
            except konta.NieprawidloweObecneHaslo:
                assert pierwsze == "polaczenie"   # po polaczeniu starego hasla juz nie ma

    a, b = (polacz, zmien) if pierwsze == "polaczenie" else (zmien, polacz)

    await _przeplot(maker_pg, bramka, lambda: a(bramka), lambda: b(maker_pg()))

    assert (await _konto_po_adresie(maker_pg)).haslo_skrot == konta.BRAK_HASLA
    po = await _sesje(maker_pg, jan.id)
    assert po[sesje.skrot(stara)] is not None
    assert list(po.values()).count(None) == 1   # tylko sesja z logowania Google


async def _rejestracja_przez_http(sesja) -> httpx.Response:
    async def _sesja_rejestracji():
        async with sesja:
            yield sesja

    app.dependency_overrides[get_session] = _sesja_rejestracji
    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="https://test"
        ) as k:
            return await k.post("/api/konto/rejestracja", json={"email": JAN, "haslo": HASLO})
    finally:
        app.dependency_overrides.pop(get_session, None)


@pytest.mark.baza
@tylko_postgres
async def test_rejestracja_obcej_osoby_w_trakcie_logowania_google_nie_zostawia_jej_aktywnej_sesji(
    maker_pg,
):
    """Ktos rejestruje cudzy adres z haslem dokladnie wtedy, gdy wlasciciel loguje sie przez Google."""
    # staje przy tworzeniu sesji rejestracji: konto nie moze byc wtedy jeszcze zatwierdzone
    bramka = _sesja_z_bramka(maker_pg, "SELECT membership.tenant_id")

    async def zaloguj():
        async with maker_pg() as s:
            return await _przez_serwis(s)

    odp, wynik = await _przeplot(
        maker_pg, bramka, lambda: _rejestracja_przez_http(bramka), zaloguj)

    assert odp.status_code == 201, odp.text
    (user,) = await _wszystkie(maker_pg, User)
    po = await _sesje(maker_pg, user.id)
    assert po[sesje.skrot(odp.cookies["cockpit_sesja"])] is not None
    assert [skrot for skrot, koniec in po.items() if koniec is None] == [sesje.skrot(wynik[0])]
    assert user.haslo_skrot == konta.BRAK_HASLA
    assert user.email_zweryfikowany_at is not None
    assert wynik[2] is True


@pytest.mark.baza
@tylko_postgres
async def test_rejestracja_po_rozpoczetym_logowaniu_google_jest_odrzucona_i_nic_nie_zostawia(
    maker_pg,
):
    bramka = _sesja_z_bramka(maker_pg, "SELECT membership.tenant_id")

    async def zaloguj():
        async with bramka as s:
            return await _przez_serwis(s)

    wynik, odp = await _przeplot(
        maker_pg, bramka, zaloguj, lambda: _rejestracja_przez_http(maker_pg()))

    assert odp.status_code == 409, odp.text
    (user,) = await _wszystkie(maker_pg, User)
    assert user.haslo_skrot == konta.BRAK_HASLA
    assert len(await _wszystkie(maker_pg, Tenant)) == 1
    assert len(await _wszystkie(maker_pg, Membership)) == 1
    assert await _sesje(maker_pg, user.id) == {sesje.skrot(wynik[0]): None}


@pytest.mark.baza
@tylko_postgres
async def test_dwa_rownolegle_pierwsze_logowania_na_nowy_adres_daja_jedno_konto(maker_pg):
    bramka = _sesja_z_bramka(maker_pg, "SELECT membership.tenant_id")

    async def zaloguj(sesja):
        async with sesja as s:
            return await _przez_serwis(s)

    wyniki = await _przeplot(
        maker_pg, bramka, lambda: zaloguj(bramka), lambda: zaloguj(maker_pg()))

    (user,) = await _wszystkie(maker_pg, User)
    assert len(await _wszystkie(maker_pg, Tenant)) == 1
    assert await _sesje(maker_pg, user.id) == {sesje.skrot(w[0]): None for w in wyniki}
    assert [w[2] for w in wyniki] == [False, False]   # nie bylo hasla, wiec nic nie usunieto
