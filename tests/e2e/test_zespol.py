"""Zespol w przegladarce (HAR-217): przelacznik w belce, zaproszenie z linku, usuniecie czlonka."""
from __future__ import annotations

import asyncio
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace

import pytest
from argon2 import PasswordHasher
from playwright.sync_api import expect
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from cockpit.db.models import (
    Membership,
    Project,
    RolaWZespole,
    Run,
    RunStatus,
    Sesja,
    Tenant,
    User,
    Zaproszenie,
)
from sesja_testowa import zaloz_runnera

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

LIMIT_MS = 10000

# Kazdy napis wystepuje tylko w jednym zespole i nie jest nazwa zespolu
DANE_A = {"projekt": "repo-alfa-7131", "workflow": "budowa-alfa-7131", "ticket": "ALFA-7131"}
DANE_B = {"projekt": "repo-beta-9242", "workflow": "budowa-beta-9242", "ticket": "BETA-9242"}
NAZWA_A = "Browarek"
NAZWA_B = "Piekarnia"


def _w_bazie(url: str, operacja):
    """`operacja(maker)` na prawdziwej bazie; osobny watek, bo playwright trzyma petle w watku testu."""
    async def _wykonaj():
        engine = create_async_engine(url)
        try:
            return await operacja(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()

    with ThreadPoolExecutor(max_workers=1) as pula:
        return pula.submit(lambda: asyncio.run(_wykonaj())).result(timeout=60)


async def _uzytkownik(s, email: str) -> str:
    return (await s.execute(select(User.id).where(User.email == email))).scalar_one()


def _zespoly_sesji(url: str, email: str) -> set[str]:
    async def op(maker):
        async with maker() as s:
            zapytanie = select(Sesja.tenant_id).where(Sesja.user_id == await _uzytkownik(s, email))
            return set((await s.execute(zapytanie)).scalars())

    return _w_bazie(url, op)


def _rola(url: str, email: str, tenant_id: str) -> RolaWZespole | None:
    async def op(maker):
        async with maker() as s:
            zapytanie = select(Membership.rola).where(
                Membership.tenant_id == tenant_id,
                Membership.user_id == await _uzytkownik(s, email))
            return (await s.execute(zapytanie)).scalar_one_or_none()

    return _w_bazie(url, op)


async def _projekt_i_run(maker, tenant_id: str, dane: dict[str, str]) -> None:
    runner_id = await zaloz_runnera(
        maker, tenant_id, f"runner-{dane['ticket']}", f"token-{uuid.uuid4().hex}")
    async with maker() as s:
        projekt = Project(tenant_id=tenant_id, runner_id=runner_id,
                          path=f"/repo/{dane['projekt']}", name=dane["projekt"])
        s.add(projekt)
        await s.flush()
        s.add(Run(tenant_id=tenant_id, runner_id=runner_id, project_id=projekt.id,
                  workflow=dane["workflow"], ticket_id=dane["ticket"], status=RunStatus.to_accept))
        await s.commit()


def _dwa_zespoly(url: str, email: str) -> tuple[str, str]:
    """Zespol z zasiewu dostaje nazwe A; wlasciciel jest tez czlonkiem B. Kazdy ma projekt i run."""
    async def op(maker):
        async with maker() as s:
            user_id = await _uzytkownik(s, email)
            a = (await s.execute(
                select(Membership.tenant_id).where(Membership.user_id == user_id))).scalar_one()
            (await s.get(Tenant, a)).name = NAZWA_A
            zespol_b = Tenant(name=NAZWA_B)
            s.add(zespol_b)
            await s.flush()
            s.add(Membership(tenant_id=zespol_b.id, user_id=user_id, rola=RolaWZespole.member))
            await s.commit()
            b = zespol_b.id
        await _projekt_i_run(maker, a, DANE_A)
        await _projekt_i_run(maker, b, DANE_B)
        return a, b

    return _w_bazie(url, op)


def _przelacznik(page):
    return page.get_by_test_id("belka-gorna").get_by_role("combobox", name="Zespół", exact=True)


def _aktywny_w_przelaczniku(page, nazwa: str) -> None:
    expect(_przelacznik(page).locator("option:checked")).to_have_text(nazwa, timeout=LIMIT_MS)


def _przelacz_na(page, nazwa: str) -> None:
    with page.expect_navigation(timeout=LIMIT_MS):
        _przelacznik(page).select_option(label=nazwa, timeout=LIMIT_MS)
    _aktywny_w_przelaczniku(page, nazwa)


def _otworz_zakladke(page, nazwa: str) -> None:
    """Zakladka w juz otwartych Ustawieniach (HAR-321)."""
    zakladka = page.get_by_role("tablist", name="Sekcje ustawień", exact=True).get_by_role(
        "tab", name=nazwa, exact=True)
    zakladka.click(timeout=LIMIT_MS)
    expect(zakladka).to_have_attribute("aria-selected", "true", timeout=LIMIT_MS)


def _otworz_zespol(page):
    """Ustawienia → zakladka Zespół; zwraca sekcje zespolu."""
    page.get_by_role("button", name="Ustawienia", exact=True).click(timeout=LIMIT_MS)
    _otworz_zakladke(page, "Zespół")
    return page.get_by_role("region", name="Zespół", exact=True)


def _widac_dane_zespolu(page, dane: dict[str, str]) -> None:
    belka = page.get_by_test_id("belka-gorna")
    expect(belka.locator("option", has_text=dane["projekt"])).to_have_count(1, timeout=LIMIT_MS)
    page.get_by_role("button", name="Runy", exact=True).click(timeout=LIMIT_MS)
    lista = page.get_by_role("region", name="Lista runów", exact=True)
    for napis in dane.values():
        expect(lista).to_contain_text(napis, timeout=LIMIT_MS)


def test_po_przelaczeniu_zespolu_nie_widac_projektow_ani_runow_poprzedniego(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela
):
    page = zalogowana_strona
    email, _ = dane_wlasciciela
    _, zespol_b = _dwa_zespoly(czysta_baza, email)
    page.goto(adres_kokpitu)
    _aktywny_w_przelaczniku(page, NAZWA_A)
    _widac_dane_zespolu(page, DANE_A)
    page.get_by_role("region", name="Lista runów", exact=True).get_by_text(
        DANE_A["ticket"]).click(timeout=LIMIT_MS)    # otwarty run A: ?run= nie moze przetrwac
    expect(page.get_by_role("region", name="Panel runu", exact=True)).to_be_visible(timeout=LIMIT_MS)
    assert "?run=" in page.url

    _przelacz_na(page, NAZWA_B)

    expect(page).to_have_url(f"{adres_kokpitu}/", timeout=LIMIT_MS)
    _widac_dane_zespolu(page, DANE_B)
    dom = page.content()
    for napis in DANE_A.values():
        assert napis not in dom, f"po przelaczeniu w DOM zostalo {napis!r} z poprzedniego zespolu"
    expect(_przelacznik(page).locator("option", has_text=NAZWA_A)).to_have_count(1)
    assert _zespoly_sesji(czysta_baza, email) == {zespol_b}


def _druga_karta_przelacza_na(page, adres_kokpitu: str, nazwa: str) -> None:
    """Druga karta tej samej sesji (to samo ciasteczko) przelacza zespol."""
    druga = page.context.new_page()
    druga.goto(adres_kokpitu)
    _aktywny_w_przelaczniku(druga, NAZWA_A)
    _przelacz_na(druga, nazwa)


def test_opuszczenie_zespolu_w_starej_karcie_nie_zabiera_czlonkostwa_w_zespole_z_drugiej_karty(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela
):
    page = zalogowana_strona
    email, _ = dane_wlasciciela
    zespol_a, zespol_b = _dwa_zespoly(czysta_baza, email)
    page.goto(adres_kokpitu)
    _aktywny_w_przelaczniku(page, NAZWA_A)
    opusc = _otworz_zespol(page).get_by_role("button", name="Opuść zespół", exact=True)
    expect(opusc).to_be_visible(timeout=LIMIT_MS)
    _druga_karta_przelacza_na(page, adres_kokpitu, NAZWA_B)

    page.once("dialog", lambda okno: okno.accept())
    # stara karta: 403 CSRF, ciche odnowienie tokenu, ponowienie, przeladowanie
    with page.expect_navigation(timeout=LIMIT_MS):
        opusc.click(timeout=LIMIT_MS)

    assert _rola(czysta_baza, email, zespol_b) == RolaWZespole.member
    assert _rola(czysta_baza, email, zespol_a) == RolaWZespole.owner
    _aktywny_w_przelaczniku(page, NAZWA_B)
    expect(page).to_have_url(f"{adres_kokpitu}/", timeout=LIMIT_MS)


@pytest.mark.parametrize("dodatkowe_env_kokpitu", [{"COCKPIT_SESJA_KONTROLA_S": "1"}])
def test_przelaczenie_w_drugiej_karcie_przy_otwartym_runie_pokazuje_nowy_zespol_nie_logowanie(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela
):
    page = zalogowana_strona
    email, _ = dane_wlasciciela
    _, zespol_b = _dwa_zespoly(czysta_baza, email)

    async def w_toku(maker):
        async with maker() as s:
            run = (await s.execute(select(Run).where(Run.ticket_id == DANE_A["ticket"]))).scalar_one()
            run.status = RunStatus.running
            await s.commit()

    _w_bazie(czysta_baza, w_toku)
    page.goto(adres_kokpitu)
    _aktywny_w_przelaczniku(page, NAZWA_A)
    _widac_dane_zespolu(page, DANE_A)
    with page.expect_response(lambda r: r.url.endswith("/events"), timeout=LIMIT_MS) as strumien:
        page.get_by_role("region", name="Lista runów", exact=True).get_by_text(
            DANE_A["ticket"]).click(timeout=LIMIT_MS)
    assert strumien.value.status == 200, "widok runu nie otworzyl strumienia"

    with page.expect_navigation(timeout=LIMIT_MS):   # pierwsza karta przeladuje sie sama
        _druga_karta_przelacza_na(page, adres_kokpitu, NAZWA_B)

    _aktywny_w_przelaczniku(page, NAZWA_B)
    expect(page).to_have_url(f"{adres_kokpitu}/", timeout=LIMIT_MS)
    expect(page.get_by_role("button", name="Zaloguj się", exact=True)).to_have_count(0)
    expect(page.get_by_text("Sesja wygasła")).to_have_count(0)
    assert _zespoly_sesji(czysta_baza, email) == {zespol_b}


def _czlonek_tylko_jednego_zespolu(url: str, tenant_id: str, email: str, haslo: str) -> None:
    """Konto z prawdziwym haslem i jedynym czlonkostwem: bez wlasnego zespolu z rejestracji."""
    async def op(maker):
        async with maker() as s:
            user = User(email=email, haslo_skrot=PasswordHasher().hash(haslo))
            s.add(user)
            await s.flush()
            s.add(Membership(tenant_id=tenant_id, user_id=user.id, rola=RolaWZespole.member))
            await s.commit()

    _w_bazie(url, op)


def _zaloguj(page, email: str, haslo: str) -> None:
    page.get_by_label("Adres e-mail", exact=True).fill(email, timeout=LIMIT_MS)
    page.get_by_label("Hasło", exact=True).fill(haslo, timeout=LIMIT_MS)
    with page.expect_response(
            lambda r: r.url.endswith("/api/konto/logowanie"), timeout=LIMIT_MS) as odpowiedz:
        page.get_by_role("button", name="Zaloguj się", exact=True).click(timeout=LIMIT_MS)
    assert odpowiedz.value.status == 200, odpowiedz.value.text()


def test_usunieta_i_wylogowana_osoba_loguje_sie_z_linku_i_przyjmuje_nowe_zaproszenie(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela, browser
):
    wlasciciel = zalogowana_strona
    email_wlasciciela, _ = dane_wlasciciela
    zespol_a, _ = _dwa_zespoly(czysta_baza, email_wlasciciela)
    email = f"gosc-{uuid.uuid4().hex[:10]}@example.com"
    haslo = f"haslo-{uuid.uuid4().hex}"
    _czlonek_tylko_jednego_zespolu(czysta_baza, zespol_a, email, haslo)

    kontekst = browser.new_context()
    try:
        gosc = kontekst.new_page()
        gosc.goto(adres_kokpitu)
        _zaloguj(gosc, email, haslo)
        _aktywny_w_przelaczniku(gosc, NAZWA_A)
        gosc.get_by_test_id("wejscie-w-konto").click(timeout=LIMIT_MS)
        gosc.get_by_role("button", name="Wyloguj", exact=True).click(timeout=LIMIT_MS)
        expect(gosc.get_by_role("button", name="Zaloguj się", exact=True)).to_be_visible(timeout=LIMIT_MS)
        gosc.close()

        wlasciciel.goto(adres_kokpitu)
        sekcja = _otworz_zespol(wlasciciel)
        wiersz = sekcja.get_by_role("row").filter(has_text=email)
        wlasciciel.once("dialog", lambda okno: okno.accept())
        wiersz.get_by_role("button", name="Usuń", exact=True).click(timeout=LIMIT_MS)
        expect(wiersz).to_have_count(0, timeout=LIMIT_MS)
        assert _rola(czysta_baza, email, zespol_a) is None
        formularz = sekcja.get_by_role("form", name="Zaproś do zespołu", exact=True)
        formularz.get_by_label("E-mail").fill(email, timeout=LIMIT_MS)
        formularz.get_by_role("combobox").select_option(label="obserwator", timeout=LIMIT_MS)
        formularz.get_by_role("button", name="Zaproś", exact=True).click(timeout=LIMIT_MS)
        pole_linku = sekcja.get_by_label("Link zaproszenia")
        expect(pole_linku).to_be_visible(timeout=LIMIT_MS)

        gosc = kontekst.new_page()
        gosc.goto(pole_linku.input_value(timeout=LIMIT_MS))
        _zaloguj(gosc, email, haslo)
        przyjmij = gosc.get_by_role("button", name="Przyjmij zaproszenie", exact=True)
        expect(przyjmij).to_be_visible(timeout=LIMIT_MS)
        assert _rola(czysta_baza, email, zespol_a) is None, "czlonkostwo przed przyjeciem"
        with gosc.expect_navigation(timeout=LIMIT_MS):
            przyjmij.click(timeout=LIMIT_MS)

        _aktywny_w_przelaczniku(gosc, NAZWA_A)
        assert _rola(czysta_baza, email, zespol_a) == RolaWZespole.viewer
    finally:
        kontekst.close()


def test_zaproszona_osoba_dolacza_z_linku_a_po_usunieciu_wraca_do_swojego_zespolu(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela, browser
):
    wlasciciel = zalogowana_strona
    email_wlasciciela, _ = dane_wlasciciela
    zespol_a, _ = _dwa_zespoly(czysta_baza, email_wlasciciela)
    email = f"gosc-{uuid.uuid4().hex[:10]}@example.com"
    haslo = f"haslo-{uuid.uuid4().hex}"
    wlasny = "Warsztat"
    wlasciciel.goto(adres_kokpitu)
    sekcja = _otworz_zespol(wlasciciel)
    formularz = sekcja.get_by_role("form", name="Zaproś do zespołu", exact=True)

    formularz.get_by_label("E-mail").fill(email, timeout=LIMIT_MS)
    # rola inna niz domyslna: inaczej test nie widzi, czy wybor w formularzu dziala
    formularz.get_by_role("combobox").select_option(label="obserwator", timeout=LIMIT_MS)
    formularz.get_by_role("button", name="Zaproś", exact=True).click(timeout=LIMIT_MS)
    pole_linku = sekcja.get_by_label("Link zaproszenia")
    expect(pole_linku).to_be_visible(timeout=LIMIT_MS)
    link = pole_linku.input_value(timeout=LIMIT_MS)
    assert link.startswith(f"{adres_kokpitu}/#zaproszenie="), link

    kontekst = browser.new_context()
    try:
        gosc = kontekst.new_page()
        gosc.goto(link)
        gosc.get_by_role("button", name="Załóż konto", exact=True).click(timeout=LIMIT_MS)
        gosc.get_by_label("Adres e-mail", exact=True).fill(email, timeout=LIMIT_MS)
        gosc.get_by_label("Hasło", exact=True).fill(haslo, timeout=LIMIT_MS)
        gosc.get_by_label("Nazwa zespołu").fill(wlasny, timeout=LIMIT_MS)
        gosc.get_by_role("button", name="Zarejestruj", exact=True).click(timeout=LIMIT_MS)
        przyjmij = gosc.get_by_role("button", name="Przyjmij zaproszenie", exact=True)
        expect(przyjmij).to_be_visible(timeout=LIMIT_MS)
        assert _rola(czysta_baza, email, zespol_a) is None, "czlonkostwo przed przyjeciem"

        with gosc.expect_navigation(timeout=LIMIT_MS):
            przyjmij.click(timeout=LIMIT_MS)

        _aktywny_w_przelaczniku(gosc, NAZWA_A)
        expect(gosc).to_have_url(f"{adres_kokpitu}/", timeout=LIMIT_MS)
        assert _rola(czysta_baza, email, zespol_a) == RolaWZespole.viewer
        assert _zespoly_sesji(czysta_baza, email) == {zespol_a}

        async def przyjete(maker):
            async with maker() as s:
                return (await s.execute(select(Zaproszenie.przyjete_at).where(
                    Zaproszenie.tenant_id == zespol_a, Zaproszenie.email == email))).scalar_one()

        assert _w_bazie(czysta_baza, przyjete) is not None

        wlasciciel.goto(adres_kokpitu)
        _otworz_zespol(wlasciciel)
        wiersz = sekcja.get_by_role("row").filter(has_text=email)
        wlasciciel.once("dialog", lambda okno: okno.accept())
        wiersz.get_by_role("button", name="Usuń", exact=True).click(timeout=LIMIT_MS)
        expect(wiersz).to_have_count(0, timeout=LIMIT_MS)
        assert _rola(czysta_baza, email, zespol_a) is None

        gosc.reload()

        _aktywny_w_przelaczniku(gosc, wlasny)
        expect(_przelacznik(gosc).locator("option", has_text=NAZWA_A)).to_have_count(0)
        zespoly = _zespoly_sesji(czysta_baza, email)
        assert len(zespoly) == 1 and zespol_a not in zespoly
        assert _rola(czysta_baza, email, zespoly.pop()) == RolaWZespole.owner
    finally:
        kontekst.close()


# ------------------------------------------- co widac na liscie zaproszen i czlonkow (HAR-321)


def test_zaproszenie_na_liscie_oczekujacych_mowi_kiedy_wygasa_w_dniach_kalendarzowych(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela
):
    page = zalogowana_strona
    (zespol,) = _zespoly_sesji(czysta_baza, dane_wlasciciela[0])
    # zegar przegladarki stoi na 8:00, zeby wynik nie zalezal od godziny uruchomienia
    teraz = datetime.combine(date.today(), time(8)).astimezone()

    def termin(za_dni: int, godzina: int) -> datetime:
        return datetime.combine(teraz.date() + timedelta(days=za_dni), time(godzina)).astimezone()

    przypadki = {
        "po-terminie@example.com": (termin(0, 7), "wygasło"),
        "dzis@example.com": (termin(0, 23), "wygasa dzisiaj"),
        "jutro@example.com": (termin(1, 1), "wygasa jutro"),    # mniej niz doba od "teraz"
        "pozniej@example.com": (termin(3, 1), "wygasa za 3 dni"),
    }

    async def zasiej(maker):
        async with maker() as s:
            s.add_all([
                Zaproszenie(tenant_id=zespol, email=email, rola=RolaWZespole.member,
                            token_skrot=uuid.uuid4().hex, wygasa_at=wygasa_at)
                for email, (wygasa_at, _) in przypadki.items()
            ])
            await s.commit()

    _w_bazie(czysta_baza, zasiej)
    page.clock.set_fixed_time(teraz)
    page.goto(adres_kokpitu)

    lista = _otworz_zespol(page).get_by_role("list", name="Oczekujące zaproszenia", exact=True)

    for email, (_, napis) in przypadki.items():
        expect(lista.get_by_role("listitem").filter(has_text=email)).to_contain_text(
            napis, use_inner_text=True, timeout=LIMIT_MS)


@pytest.mark.parametrize("szerokosc", [1360, 390])
@pytest.mark.parametrize("rola", [RolaWZespole.owner, RolaWZespole.member])
def test_dopisek_to_ty_widac_tylko_przy_wlasnym_wierszu_na_liscie_czlonkow(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela, rola, szerokosc
):
    page = zalogowana_strona
    email, _ = dane_wlasciciela
    (zespol,) = _zespoly_sesji(czysta_baza, email)
    druga_osoba, _ = _osoba_w_zespole(czysta_baza, zespol)

    async def ustaw_role(maker):
        async with maker() as s:
            (await s.execute(select(Membership).where(
                Membership.tenant_id == zespol,
                Membership.user_id == await _uzytkownik(s, email)))).scalar_one().rola = rola
            await s.commit()

    _w_bazie(czysta_baza, ustaw_role)
    page.set_viewport_size({"width": szerokosc, "height": 900})
    page.goto(f"{adres_kokpitu}/ustawienia")    # na 390 px nie ma przycisku "Ustawienia"
    _otworz_zakladke(page, "Zespół")
    sekcja = page.get_by_role("region", name="Zespół", exact=True)
    wlasny = sekcja.get_by_role("row").filter(has_text=email)
    cudzy = sekcja.get_by_role("row").filter(has_text=druga_osoba)
    expect(wlasny).to_be_visible(timeout=LIMIT_MS)
    expect(cudzy).to_be_visible(timeout=LIMIT_MS)

    # inner_text pomija napisy ukryte dla tej szerokosci
    assert wlasny.inner_text().count("to Ty") == 1, wlasny.inner_text()
    assert "to Ty" not in cudzy.inner_text()


# ------------------------------------------- stara karta po zmianie osoby w drugiej karcie (HAR-292)


def _osoba_w_zespole(url: str, tenant_id: str) -> tuple[str, str]:
    """Druga osoba, czlonek tylko tego zespolu (wiec logowanie wybiera wlasnie ten)."""
    email = f"druga-{uuid.uuid4().hex[:10]}@example.com"
    haslo = f"haslo-{uuid.uuid4().hex}"

    async def op(maker):
        async with maker() as s:
            osoba = User(email=email, haslo_skrot=PasswordHasher().hash(haslo))
            s.add(osoba)
            await s.flush()
            s.add(Membership(tenant_id=tenant_id, user_id=osoba.id, rola=RolaWZespole.member))
            await s.commit()

    _w_bazie(url, op)
    return email, haslo


def _wstrzymaj_odpytywanie(page) -> None:
    """Odpytywanie starej karty nie dostaje odpowiedzi: 401 miedzy wylogowaniem a logowaniem
    przenioslby ja na ekran logowania i test przechodzilby bez badanej reguly."""
    page.route(re.compile(r"/api/(runners|runs)(\?|$)"), lambda trasa: None)


def _druga_karta_loguje(page, adres_kokpitu: str, email: str, haslo: str) -> None:
    """To samo ciasteczko: wylogowanie obecnej osoby i logowanie innej. Karta zostaje zamknieta,
    zeby jej wlasne zadania nie obracaly tokenu CSRF w trakcie testu."""
    druga = page.context.new_page()
    druga.goto(adres_kokpitu)
    druga.get_by_test_id("wejscie-w-konto").click(timeout=LIMIT_MS)
    druga.get_by_role("button", name="Wyloguj", exact=True).click(timeout=LIMIT_MS)
    druga.get_by_label("Adres e-mail", exact=True).fill(email, timeout=LIMIT_MS)
    druga.get_by_label("Hasło", exact=True).fill(haslo, timeout=LIMIT_MS)
    druga.get_by_role("button", name="Zaloguj się", exact=True).click(timeout=LIMIT_MS)
    expect(druga.get_by_test_id("wejscie-w-konto")).to_contain_text(email, timeout=LIMIT_MS)
    druga.close()


def test_opuszczenie_zespolu_w_karcie_poprzedniej_osoby_nie_usuwa_czlonkostwa_osoby_zalogowanej_teraz(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela
):
    page = zalogowana_strona
    email, _ = dane_wlasciciela
    (zespol,) = _zespoly_sesji(czysta_baza, email)
    druga_osoba, haslo = _osoba_w_zespole(czysta_baza, zespol)
    opusc = _otworz_zespol(page).get_by_role("button", name="Opuść zespół", exact=True)
    expect(opusc).to_be_visible(timeout=LIMIT_MS)
    _wstrzymaj_odpytywanie(page)
    _druga_karta_loguje(page, adres_kokpitu, druga_osoba, haslo)
    zadania: list[str] = []
    page.on("request", lambda z: zadania.append(z.url) if z.url.endswith("/api/zespol/opusc") else None)

    page.once("dialog", lambda okno: okno.accept())
    with page.expect_navigation(timeout=LIMIT_MS):
        opusc.click(timeout=LIMIT_MS)

    assert _rola(czysta_baza, druga_osoba, zespol) == RolaWZespole.member
    assert len(zadania) == 1, f"zapis wyslany raz i nieponowiony: {zadania}"
    expect(page.get_by_test_id("wejscie-w-konto")).to_contain_text(druga_osoba, timeout=LIMIT_MS)
    expect(page).to_have_url(f"{adres_kokpitu}/", timeout=LIMIT_MS)


def test_zapis_udaje_sie_po_jednym_ponowieniu_gdy_ta_sama_osoba_otworzyla_kokpit_w_drugiej_karcie(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela
):
    page = zalogowana_strona
    email, _ = dane_wlasciciela
    (zespol,) = _zespoly_sesji(czysta_baza, email)
    adresat = f"gosc-{uuid.uuid4().hex[:10]}@example.com"
    sekcja = _otworz_zespol(page)
    formularz = sekcja.get_by_role("form", name="Zaproś do zespołu", exact=True)
    formularz.get_by_label("E-mail").fill(adresat, timeout=LIMIT_MS)
    druga = page.context.new_page()
    druga.goto(adres_kokpitu)   # "ja" drugiej karty obraca token CSRF
    expect(druga.get_by_role("button", name="Uruchom", exact=True)).to_be_visible(timeout=LIMIT_MS)
    statusy: list[int] = []
    page.on("response", lambda o: statusy.append(o.status)
            if o.request.method == "POST" and o.url.endswith("/api/zespol/zaproszenia") else None)

    formularz.get_by_role("button", name="Zaproś", exact=True).click(timeout=LIMIT_MS)

    expect(sekcja.get_by_label("Link zaproszenia")).to_be_visible(timeout=LIMIT_MS)

    async def zaproszone(maker):
        async with maker() as s:
            return (await s.execute(select(Zaproszenie.email).where(
                Zaproszenie.tenant_id == zespol))).scalars().all()

    assert _w_bazie(czysta_baza, zaproszone) == [adresat]
    assert len(statusy) == 2 and statusy[0] == 403 and statusy[1] < 300, statusy


def test_wyloguj_w_karcie_poprzedniej_osoby_nie_konczy_sesji_osoby_bez_czlonkostwa(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela
):
    page = zalogowana_strona
    email, _ = dane_wlasciciela
    (zespol,) = _zespoly_sesji(czysta_baza, email)
    druga_osoba, haslo = _osoba_w_zespole(czysta_baza, zespol)
    _wstrzymaj_odpytywanie(page)
    _druga_karta_loguje(page, adres_kokpitu, druga_osoba, haslo)

    async def odbierz_czlonkostwo(maker):
        async with maker() as s:
            await s.execute(delete(Membership).where(
                Membership.tenant_id == zespol,
                Membership.user_id == await _uzytkownik(s, druga_osoba)))
            await s.commit()

    async def uniewaznienia(maker):
        async with maker() as s:
            return (await s.execute(select(Sesja.uniewazniona_at).where(
                Sesja.user_id == await _uzytkownik(s, druga_osoba)))).scalars().all()

    _w_bazie(czysta_baza, odbierz_czlonkostwo)

    page.get_by_test_id("wejscie-w-konto").click(timeout=LIMIT_MS)
    page.get_by_role("button", name="Wyloguj", exact=True).click(timeout=LIMIT_MS)

    # ekran logowania pojawia sie z poprawka i bez niej, wiec rozstrzyga asercja na sesji
    expect(page.get_by_role("button", name="Zaloguj się", exact=True)).to_be_visible(timeout=LIMIT_MS)
    assert _w_bazie(czysta_baza, uniewaznienia) == [None], "sesja drugiej osoby zakonczona"
    expect(page.get_by_text("Twoje konto nie należy do żadnego zespołu.")).to_be_visible(
        timeout=LIMIT_MS)


def test_zapis_niezapisanych_zmian_w_karcie_poprzedniej_osoby_nie_wykonuje_sie_i_widac_ostrzezenie(
    adres_kokpitu, token_runnera, czysta_baza, dane_wlasciciela, tmp_path, request
):
    import test_builder as tb   # w funkcji: test_builder importuje ten modul

    repo = tb._repozytorium(tmp_path / "projekt", "start")
    for skill in ("zbieracz", "planista"):
        tb._zapisz_skill(repo, skill)
    tb._zasiej_projekt(repo, tb.NAZWA_PROJEKTU)
    with tb._runner(adres_kokpitu, token_runnera, tmp_path / "runner", [repo]):
        page = request.getfixturevalue("zalogowana_strona")
        page.set_viewport_size({"width": 1600, "height": 1000})
        tb._rozwin_definicje(page)
        with page.expect_response("**/api/katalog/odswiez", timeout=LIMIT_MS) as odswiezenie:
            page.get_by_role("region", name="Definicje").get_by_role(
                "button", name="Odśwież", exact=True).click(timeout=LIMIT_MS)
        assert odswiezenie.value.status == 200, odswiezenie.value.text()
        email, _ = dane_wlasciciela
        (zespol,) = _zespoly_sesji(czysta_baza, email)
        druga_osoba, haslo = _osoba_w_zespole(czysta_baza, zespol)
        builder = SimpleNamespace(page=page, adres=adres_kokpitu, repo=repo)
        plik = tb._para(builder, "pierwszy")
        przed = plik.read_bytes()
        tb._otworz_pare(builder, "pierwszy")
        tb._zmien_niezapisana_i_poczekaj(page)
        _wstrzymaj_odpytywanie(page)
        _druga_karta_loguje(page, adres_kokpitu, druga_osoba, haslo)
        zapisy: list[str] = []
        page.on("request", lambda z: zapisy.append(z.url)
                if z.method == "PUT" and "/structure" in z.url else None)
        ostrzezenie = page.get_by_role("alert").filter(
            has=page.get_by_role("button", name=re.compile("Przeładuj")))

        tb._przycisk_zapisz(page).click(timeout=LIMIT_MS)

        expect(ostrzezenie.or_(page.get_by_text("Zapisano", exact=True)).first).to_be_visible(
            timeout=LIMIT_MS)
        assert plik.read_bytes() == przed, "zapis wykonal sie jako druga osoba"
        expect(ostrzezenie).to_be_visible(timeout=LIMIT_MS)
        expect(page.get_by_test_id("wezel-plan")).to_contain_text("×3")
        assert len(zapisy) == 1, f"zapis ponowiony: {zapisy}"
        # drugi klik pod ostrzezeniem: karta nie moze zostac z tokenem drugiej osoby
        expect(tb._przycisk_zapisz(page)).to_be_enabled(timeout=LIMIT_MS)
        tb._zapisz_z_odpowiedzia(page)   # odpowiedz = zapis, gdyby przeszedl, juz jest w pliku
        assert len(zapisy) == 2, f"drugi zapis nie wyszedl albo byl ponowiony: {zapisy}"
        assert plik.read_bytes() == przed, "drugi zapis wykonal sie jako druga osoba"
        expect(ostrzezenie).to_be_visible(timeout=LIMIT_MS)
