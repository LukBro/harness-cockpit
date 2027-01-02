"""Reset hasla i poczta w Ustawieniach w prawdziwej przegladarce na PostgreSQL (HAR-118).

Poczta to atrapa SMTP na surowych gniazdach w watku testu (smtpd nie istnieje w Pythonie 3.12,
nowych zaleznosci nie dokladamy). Atrapa nie oferuje STARTTLS, a kokpit ma go wylaczony.
Selektory UI wg kontraktu: "Nie pamiętam hasła", "Wyślij wiadomość testową", sekcja "Poczta"
(aria-label), przyciski "Ustawienia" i "Workflowy", pole "Nowe hasło".
"""
from __future__ import annotations

import asyncio
import os
import re
import socket
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from email import message_from_bytes, policy

import httpx
import pytest
from playwright.sync_api import Page, expect
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

LIMIT_S = 10
LIMIT_MS = LIMIT_S * 1000
ADRES_PUBLICZNY = "http://kokpit.example.invalid"
NOWE_HASLO = "nowe-haslo-po-resecie-1"
INNE_HASLO = "inne-haslo-z-drugiego-uzycia-2"
KOMUNIKAT_TOKENU = "link do zmiany hasła jest nieprawidłowy albo wygasł"
KOMUNIKAT_RESETU = "jeśli adres ma konto, wysłaliśmy na niego link do zmiany hasła"


class AtrapaSmtp:
    """Serwer SMTP bez TLS i bez AUTH: przyjmuje listy i odklada je w `wiadomosci`."""

    def __init__(self) -> None:
        self.wiadomosci: list[bytes] = []
        self._gniazdo = socket.socket()
        self._gniazdo.bind(("127.0.0.1", 0))
        self._gniazdo.listen(5)
        self._gniazdo.settimeout(0.2)
        self.port: int = self._gniazdo.getsockname()[1]
        self._stop = threading.Event()
        self._watek = threading.Thread(target=self._petla, name="atrapa-smtp", daemon=True)
        self._watek.start()

    def _petla(self) -> None:
        while not self._stop.is_set():
            try:
                polaczenie, _ = self._gniazdo.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with polaczenie:
                polaczenie.settimeout(LIMIT_S)
                try:
                    self._rozmowa(polaczenie)
                except OSError:
                    pass   # klient zerwal rozmowe: nastepne polaczenie

    def _rozmowa(self, polaczenie: socket.socket) -> None:
        plik = polaczenie.makefile("rwb")
        plik.write(b"220 atrapa gotowa\r\n")
        plik.flush()
        while True:
            linia = plik.readline()
            if not linia:
                return
            polecenie = linia[:4].upper()
            if polecenie == b"DATA":
                plik.write(b"354 pisz\r\n")
                plik.flush()
                tresc = []
                while (czesc := plik.readline()) not in (b".\r\n", b""):
                    tresc.append(czesc[1:] if czesc.startswith(b"..") else czesc)
                self.wiadomosci.append(b"".join(tresc))
                odpowiedz = b"250 przyjeto\r\n"
            elif polecenie == b"QUIT":
                plik.write(b"221 do widzenia\r\n")
                plik.flush()
                return
            elif polecenie in (b"EHLO", b"HELO"):
                odpowiedz = b"250 atrapa\r\n"
            else:   # MAIL, RCPT, RSET, NOOP
                odpowiedz = b"250 ok\r\n"
            plik.write(odpowiedz)
            plik.flush()

    def zamknij(self) -> None:
        self._stop.set()
        self._gniazdo.close()
        self._watek.join(timeout=LIMIT_S)
        assert not self._watek.is_alive(), "atrapa SMTP nie zakonczyla pracy"

    def tresc_ostatniej_wiadomosci(self) -> str:
        wiadomosc = message_from_bytes(self.wiadomosci[-1], policy=policy.default)
        return wiadomosc.get_body(("plain",)).get_content()


@pytest.fixture
def atrapa_smtp():
    atrapa = AtrapaSmtp()
    yield atrapa
    atrapa.zamknij()


@pytest.fixture
def port_bez_serwera() -> int:
    """Port, na ktorym nikt nie sluchuje: polaczenie jest odrzucane."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _env_poczty(port: int) -> dict[str, str]:
    return {
        "COCKPIT_SMTP_HOST": "127.0.0.1",
        "COCKPIT_SMTP_PORT": str(port),
        "COCKPIT_SMTP_NADAWCA": "kokpit@example.com",
        "COCKPIT_SMTP_STARTTLS": "0",
        "COCKPIT_SMTP_TIMEOUT_S": "5",
    }


@pytest.fixture
def dodatkowe_env_kokpitu(request) -> dict[str, str]:
    """Bez atrapy: kokpit bez poczty. Z atrapa SMTP: poczta i adres publiczny. Z martwym portem: poczta odrzuca."""
    if "atrapa_smtp" in request.fixturenames:
        atrapa = request.getfixturevalue("atrapa_smtp")
        return {**_env_poczty(atrapa.port), "COCKPIT_ADRES_PUBLICZNY": ADRES_PUBLICZNY}
    if "port_bez_serwera" in request.fixturenames:
        return _env_poczty(request.getfixturevalue("port_bez_serwera"))
    return {}


def _otworz_logowanie(strona: Page, adres: str) -> None:
    """Ekran logowania po odpowiedzi konfiguracji: bez niej brak linku nic by nie dowodzil."""
    with strona.expect_response(
        lambda r: r.url.endswith("/api/konto/konfiguracja"), timeout=LIMIT_MS
    ):
        strona.goto(adres)
    expect(strona.get_by_role("heading", name="Logowanie")).to_be_visible(timeout=LIMIT_MS)


def _zaloguj(strona: Page, adres: str, email: str, haslo: str) -> None:
    _otworz_logowanie(strona, adres)
    strona.get_by_label("Adres e-mail", exact=True).fill(email)
    strona.get_by_label("Hasło", exact=True).fill(haslo)
    strona.get_by_role("button", name="Zaloguj się", exact=True).click()
    expect(strona.get_by_role("button", name="Uruchom")).to_be_visible(timeout=LIMIT_MS)


def _sekcja_poczty(strona: Page):
    strona.get_by_role("button", name="Ustawienia", exact=True).click()
    sekcja = strona.get_by_label("Poczta", exact=True)
    expect(sekcja).to_be_visible(timeout=LIMIT_MS)
    return sekcja


def _status_logowania(adres: str, email: str, haslo: str) -> int:
    odpowiedz = httpx.post(
        f"{adres}/api/konto/logowanie", json={"email": email, "haslo": haslo}, timeout=LIMIT_S
    )
    return odpowiedz.status_code


def _baza(zapytanie: str, parametry: dict | None = None) -> list[tuple]:
    async def _pytaj():
        engine = create_async_engine(os.environ["COCKPIT_TEST_DATABASE_URL"])
        try:
            async with engine.begin() as conn:
                wynik = await conn.execute(text(zapytanie), parametry or {})
                return [tuple(w) for w in wynik.fetchall()] if wynik.returns_rows else []
        finally:
            await engine.dispose()

    # sync API playwrighta trzyma petle zdarzen w watku testu: osobny watek i petla
    with ThreadPoolExecutor(max_workers=1) as pula:
        return pula.submit(lambda: asyncio.run(_pytaj())).result(timeout=60)


def _zaloguj_jako_czlonek_o_roli(strona: Page, adres: str, rola: str) -> None:
    """Nowe konto (wlasciciel wlasnego zespolu) z rola zmieniona w bazie, zalogowane formularzem."""
    email, haslo = f"{rola}-{uuid.uuid4().hex[:10]}@example.com", f"haslo-{uuid.uuid4().hex}"
    odpowiedz = httpx.post(
        f"{adres}/api/konto/rejestracja", json={"email": email, "haslo": haslo}, timeout=LIMIT_S
    )
    assert odpowiedz.status_code == 201, odpowiedz.text
    _baza(
        'UPDATE membership SET rola = :rola WHERE user_id IN (SELECT id FROM "user" WHERE email = :e)',
        {"rola": rola, "e": email},
    )
    assert _baza(
        'SELECT rola FROM membership WHERE user_id IN (SELECT id FROM "user" WHERE email = :e)',
        {"e": email},
    ) == [(rola,)]
    _zaloguj(strona, adres, email, haslo)


def _ustaw_nowe_haslo_z_linku(strona: Page, link: str, haslo: str = NOWE_HASLO) -> None:
    strona.goto(link)
    strona.get_by_label("Nowe hasło").fill(haslo)
    strona.get_by_role(
        "button", name=re.compile(r"zmień hasło|ustaw|zapisz", re.I)
    ).click()


def test_kokpit_bez_poczty_nie_oferuje_resetu_hasla_i_w_ustawieniach_mowi_dlaczego(
    zalogowana_strona_bez_resetu, adres_kokpitu
):
    strona = zalogowana_strona_bez_resetu
    stan = strona.request.get(f"{adres_kokpitu}/api/ustawienia/poczta", timeout=LIMIT_MS).json()
    assert stan["skonfigurowana"] is False
    assert stan["powod"]   # dowod, ze serwer podaje powod: bez niego asercja nizej byla pusta

    sekcja = _sekcja_poczty(strona)

    expect(sekcja).to_contain_text("Poczta nieskonfigurowana.", timeout=LIMIT_MS)
    expect(sekcja).to_contain_text(stan["powod"], timeout=LIMIT_MS)


@pytest.fixture
def zalogowana_strona_bez_resetu(page, adres_kokpitu, dane_wlasciciela):
    """Najpierw ekran logowania bez linku resetu (kokpit bez poczty), potem zalogowanie."""
    email, haslo = dane_wlasciciela
    _otworz_logowanie(page, adres_kokpitu)
    expect(page.get_by_text("Nie pamiętam hasła")).to_have_count(0)
    page.get_by_label("Adres e-mail", exact=True).fill(email)
    page.get_by_label("Hasło", exact=True).fill(haslo)
    page.get_by_role("button", name="Zaloguj się", exact=True).click()
    expect(page.get_by_role("button", name="Uruchom")).to_be_visible(timeout=LIMIT_MS)
    return page


def test_reset_hasla_linkiem_z_listu_zmienia_haslo_a_drugie_uzycie_linku_jest_odrzucone(
    page, browser, adres_kokpitu, atrapa_smtp, dane_wlasciciela
):
    email, haslo = dane_wlasciciela
    _otworz_logowanie(page, adres_kokpitu)

    page.get_by_text("Nie pamiętam hasła").click()
    page.get_by_label("Adres e-mail", exact=True).fill(email)
    page.get_by_role("button", name=re.compile(r"wyślij|reset|link", re.I)).click()
    expect(page.get_by_role("status")).to_have_text(KOMUNIKAT_RESETU, timeout=LIMIT_MS)

    koniec = LIMIT_MS
    while not atrapa_smtp.wiadomosci and koniec > 0:
        page.wait_for_timeout(100)
        koniec -= 100
    assert atrapa_smtp.wiadomosci, "kokpit nie wyslal listu z linkiem resetu"
    tresc = atrapa_smtp.tresc_ostatniej_wiadomosci()
    trafienie = re.search(rf"{re.escape(ADRES_PUBLICZNY)}/#reset=([A-Za-z0-9_-]+)", tresc)
    assert trafienie, f"w liscie brak linku z fragmentem #reset=: {tresc!r}"
    link = f"{adres_kokpitu}/#reset={trafienie.group(1)}"

    pierwsza = browser.new_page()
    drugi = browser.new_page()
    try:
        _ustaw_nowe_haslo_z_linku(pierwsza, link)
        expect(pierwsza).not_to_have_url(re.compile("#reset"), timeout=LIMIT_MS)   # token znika z paska
        expect(pierwsza.get_by_role("status")).to_have_text(
            "Hasło zmienione. Możesz się zalogować.", timeout=LIMIT_MS
        )
        pierwsza.get_by_role("button", name="Przejdź do logowania").click()
        expect(pierwsza.get_by_role("heading", name="Logowanie")).to_be_visible(timeout=LIMIT_MS)
        # skutek w danych: nowe haslo loguje, stare juz nie
        for _ in range(100):
            if _status_logowania(adres_kokpitu, email, NOWE_HASLO) == 200:
                break
            pierwsza.wait_for_timeout(100)
        assert _status_logowania(adres_kokpitu, email, NOWE_HASLO) == 200
        assert _status_logowania(adres_kokpitu, email, haslo) == 401
        _zaloguj(pierwsza, adres_kokpitu, email, NOWE_HASLO)

        # inne haslo przy drugim uzyciu: gdyby link zadzialal, INNE_HASLO zaczeloby logowac
        _ustaw_nowe_haslo_z_linku(drugi, link, INNE_HASLO)

        expect(drugi.get_by_role("alert")).to_have_text(KOMUNIKAT_TOKENU, timeout=LIMIT_MS)
        assert _status_logowania(adres_kokpitu, email, INNE_HASLO) == 401
        assert _status_logowania(adres_kokpitu, email, NOWE_HASLO) == 200
    finally:
        pierwsza.close()
        drugi.close()


def test_odrzucone_polaczenie_z_poczta_daje_w_ustawieniach_czytelny_blad_bez_tracebacku(
    zalogowana_strona, port_bez_serwera
):
    strona = zalogowana_strona
    sekcja = _sekcja_poczty(strona)

    strona.get_by_role("button", name="Wyślij wiadomość testową", exact=True).click()

    expect(sekcja).to_contain_text("serwer poczty odmówił połączenia", timeout=LIMIT_MS)
    expect(sekcja).not_to_contain_text("Traceback")
    assert "Traceback" not in strona.content()


def test_wejscie_z_linkiem_resetu_przyjmuje_poprawny_token_we_fragmencie(page, adres_kokpitu):
    page.goto(f"{adres_kokpitu}/#reset=Ab_9-Z")

    expect(page.get_by_role("heading", name="Nowe hasło")).to_be_visible(timeout=LIMIT_MS)
    expect(page).not_to_have_url(re.compile("#reset"), timeout=LIMIT_MS)


def test_powrot_z_ekranu_nowego_hasla_prowadzi_do_logowania(page, adres_kokpitu):
    page.goto(f"{adres_kokpitu}/#reset=Ab_9-Z")
    expect(page.get_by_role("heading", name="Nowe hasło")).to_be_visible(timeout=LIMIT_MS)

    page.get_by_role("button", name="Wróć do logowania").click()

    expect(page.get_by_role("heading", name="Logowanie")).to_be_visible(timeout=LIMIT_MS)
    expect(page.get_by_role("heading", name="Nowe hasło")).to_have_count(0, timeout=LIMIT_MS)


@pytest.mark.parametrize("fragment", ["#reset=abc&x", "#reset=a.b", "#reset=", "#x#reset=abc"])
def test_niepoprawny_fragment_linku_resetu_zostawia_ekran_logowania(page, adres_kokpitu, fragment):
    page.goto(f"{adres_kokpitu}/{fragment}")

    expect(page.get_by_role("heading", name="Logowanie")).to_be_visible(timeout=LIMIT_MS)
    expect(page.get_by_role("heading", name="Nowe hasło")).to_have_count(0)


def test_link_resetu_otwarty_w_zalogowanej_karcie_pokazuje_nowe_haslo_a_nie_widok_runu(
    zalogowana_strona, adres_kokpitu
):
    druga = zalogowana_strona.context.new_page()   # ta sama sesja (ciasteczko)
    try:
        druga.goto(f"{adres_kokpitu}/#reset=abc")

        expect(druga.get_by_role("heading", name="Nowe hasło")).to_be_visible(timeout=LIMIT_MS)
        expect(druga.get_by_role("button", name="Uruchom")).to_have_count(0)
    finally:
        druga.close()


def test_po_prosbie_o_link_komunikat_i_blad_znikaja_przy_kolejnej_prosbie_i_po_powrocie(
    page, adres_kokpitu, atrapa_smtp, dane_wlasciciela
):
    email, _ = dane_wlasciciela
    # kolejne prosby o link: blad serwera, prawdziwa odpowiedz, blad serwera
    przebieg = iter(["blad", "ok", "blad"])

    def obsluz(trasa):
        if next(przebieg) == "blad":
            trasa.fulfill(status=500, json={"detail": "poczta chwilowo nie dziala"})
        else:
            trasa.continue_()

    page.route("**/api/konto/reset", obsluz)
    _otworz_logowanie(page, adres_kokpitu)
    page.get_by_text("Nie pamiętam hasła").click()
    page.get_by_label("Adres e-mail", exact=True).fill(email)
    wyslij = page.get_by_role("button", name="Wyślij link")
    alert, status = page.get_by_role("alert"), page.get_by_role("status")

    wyslij.click()
    expect(alert).to_have_text("poczta chwilowo nie dziala", timeout=LIMIT_MS)
    expect(status).to_have_count(0)

    wyslij.click()   # udana prosba czysci wczesniejszy blad
    expect(status).to_have_text(KOMUNIKAT_RESETU, timeout=LIMIT_MS)
    expect(alert).to_have_count(0)

    wyslij.click()   # nieudana prosba czysci wczesniejszy komunikat
    expect(alert).to_have_text("poczta chwilowo nie dziala", timeout=LIMIT_MS)
    expect(status).to_have_count(0)

    page.get_by_role("button", name="Wróć do logowania").click()
    expect(page.get_by_role("heading", name="Logowanie")).to_be_visible(timeout=LIMIT_MS)
    page.get_by_text("Nie pamiętam hasła").click()
    expect(alert).to_have_count(0)


def test_powrot_z_ekranu_prosby_o_link_czysci_komunikat_o_wyslanym_linku(
    page, adres_kokpitu, atrapa_smtp, dane_wlasciciela
):
    email, _ = dane_wlasciciela
    _otworz_logowanie(page, adres_kokpitu)
    page.get_by_text("Nie pamiętam hasła").click()
    page.get_by_label("Adres e-mail", exact=True).fill(email)
    page.get_by_role("button", name="Wyślij link").click()
    expect(page.get_by_role("status")).to_have_text(KOMUNIKAT_RESETU, timeout=LIMIT_MS)

    page.get_by_role("button", name="Wróć do logowania").click()
    expect(page.get_by_role("heading", name="Logowanie")).to_be_visible(timeout=LIMIT_MS)
    page.get_by_text("Nie pamiętam hasła").click()

    expect(page.get_by_role("status")).to_have_count(0)


def test_link_zapomnialem_hasla_nie_pojawia_sie_przed_odpowiedzia_konfiguracji(
    page, adres_kokpitu, atrapa_smtp
):
    wstrzymane = []
    page.route("**/api/konto/konfiguracja", lambda trasa: wstrzymane.append(trasa))
    page.goto(adres_kokpitu)
    expect(page.get_by_role("heading", name="Logowanie")).to_be_visible(timeout=LIMIT_MS)
    page.wait_for_timeout(300)   # odpowiedz wstrzymana: czas, w ktorym bledny stan poczatkowy pokazalby link
    assert len(wstrzymane) == 1
    expect(page.get_by_text("Nie pamiętam hasła")).to_have_count(0)

    wstrzymane[0].continue_()   # serwer ma poczte i adres publiczny: odpowiada reset_hasla=true

    expect(page.get_by_text("Nie pamiętam hasła")).to_be_visible(timeout=LIMIT_MS)


@pytest.mark.parametrize(
    ("status", "tresc"),
    [(500, {"reset_hasla": True}), (200, {"reset_hasla": "tak"})],
    ids=["odpowiedz_bledu_serwera", "wartosc_inna_niz_prawda"],
)
def test_konfiguracja_bez_jednoznacznego_resetu_nie_pokazuje_linku_zapomnialem_hasla(
    page, adres_kokpitu, status, tresc
):
    page.route(
        "**/api/konto/konfiguracja", lambda trasa: trasa.fulfill(status=status, json=tresc)
    )
    _otworz_logowanie(page, adres_kokpitu)
    page.wait_for_timeout(300)   # czas na przetworzenie odpowiedzi przez front

    expect(page.get_by_text("Nie pamiętam hasła")).to_have_count(0)


def test_w_trybie_rejestracji_nie_ma_linku_zapomnialem_hasla_a_po_powrocie_wraca(
    page, adres_kokpitu, atrapa_smtp
):
    _otworz_logowanie(page, adres_kokpitu)
    link = page.get_by_text("Nie pamiętam hasła")
    expect(link).to_be_visible(timeout=LIMIT_MS)

    page.get_by_role("button", name="Załóż konto").click()
    expect(page.get_by_role("heading", name="Rejestracja")).to_be_visible(timeout=LIMIT_MS)
    expect(link).to_have_count(0)

    page.get_by_role("button", name="Mam już konto").click()
    expect(link).to_be_visible(timeout=LIMIT_MS)


def test_wlasciciel_widzi_poczte_skonfigurowana_i_wysyla_wiadomosc_testowa_na_swoj_adres(
    zalogowana_strona, atrapa_smtp, dane_wlasciciela
):
    email, _ = dane_wlasciciela
    sekcja = _sekcja_poczty(zalogowana_strona)
    expect(sekcja).to_contain_text("Poczta skonfigurowana.", timeout=LIMIT_MS)

    zalogowana_strona.get_by_role("button", name="Wyślij wiadomość testową", exact=True).click()

    expect(sekcja.get_by_role("status")).to_have_text(
        f"Wysłano wiadomość testową do {email}.", timeout=LIMIT_MS
    )
    assert len(atrapa_smtp.wiadomosci) == 1
    wiadomosc = message_from_bytes(atrapa_smtp.wiadomosci[0], policy=policy.default)
    assert wiadomosc["To"] == email


def test_czlonek_zespolu_nie_ma_przycisku_wiadomosci_testowej_a_administrator_ma(
    page, adres_kokpitu, atrapa_smtp
):
    _zaloguj_jako_czlonek_o_roli(page, adres_kokpitu, "member")
    sekcja = _sekcja_poczty(page)
    expect(sekcja).to_contain_text("Poczta skonfigurowana.", timeout=LIMIT_MS)   # dane sie zaladowaly
    expect(sekcja.get_by_role("button", name="Wyślij wiadomość testową")).to_have_count(0)

    kontekst = page.context.browser.new_context()
    admin = kontekst.new_page()
    try:
        _zaloguj_jako_czlonek_o_roli(admin, adres_kokpitu, "admin")
        sekcja_admina = _sekcja_poczty(admin)
        expect(sekcja_admina).to_contain_text("Poczta skonfigurowana.", timeout=LIMIT_MS)
        expect(
            sekcja_admina.get_by_role("button", name="Wyślij wiadomość testową")
        ).to_be_visible(timeout=LIMIT_MS)
    finally:
        kontekst.close()


def test_blad_pobrania_ustawien_poczty_jest_komunikatem_a_nie_wiecznym_ladowaniem(
    zalogowana_strona
):
    zalogowana_strona.route(
        "**/api/ustawienia/poczta", lambda trasa: trasa.fulfill(status=500, json={"detail": "x"})
    )
    sekcja = _sekcja_poczty(zalogowana_strona)

    expect(sekcja.get_by_role("alert")).to_have_text(
        "Nie udało się pobrać ustawień poczty.", timeout=LIMIT_MS
    )
    expect(sekcja).not_to_contain_text("Ładowanie")


def test_udana_wysylka_testowa_po_nieudanym_pobraniu_poczty_nie_zamienia_bledu_w_ladowanie(
    zalogowana_strona
):
    zalogowana_strona.route(
        "**/api/ustawienia/poczta", lambda trasa: trasa.fulfill(status=500, json={"detail": "x"})
    )
    zalogowana_strona.route(
        "**/api/ustawienia/poczta/test",
        lambda trasa: trasa.fulfill(status=200, json={"do": "wlasciciel@example.com"}),
    )
    sekcja = _sekcja_poczty(zalogowana_strona)
    expect(sekcja.get_by_role("alert")).to_have_text(
        "Nie udało się pobrać ustawień poczty.", timeout=LIMIT_MS
    )

    zalogowana_strona.get_by_role("button", name="Wyślij wiadomość testową", exact=True).click()

    expect(sekcja.get_by_role("status")).to_have_text(
        "Wysłano wiadomość testową do wlasciciel@example.com.", timeout=LIMIT_MS
    )
    expect(sekcja.get_by_role("alert")).to_have_text("Nie udało się pobrać ustawień poczty.")
    expect(sekcja).not_to_contain_text("Ładowanie")


def test_link_resetu_wklejony_w_tej_samej_karcie_otwiera_nowe_haslo_i_znika_z_paska_adresu(
    page, adres_kokpitu
):
    _otworz_logowanie(page, adres_kokpitu)

    page.goto(f"{adres_kokpitu}/#reset=Ab_9-Z")   # zmienia sie tylko fragment: bez przeladowania strony

    expect(page.get_by_role("heading", name="Nowe hasło")).to_be_visible(timeout=LIMIT_MS)
    expect(page).not_to_have_url(re.compile("#reset"), timeout=LIMIT_MS)


def test_drugi_link_resetu_w_tej_samej_karcie_pokazuje_puste_pole_nowego_hasla(
    page, adres_kokpitu
):
    page.goto(f"{adres_kokpitu}/#reset=Ab_9-Z")
    expect(page.get_by_role("heading", name="Nowe hasło")).to_be_visible(timeout=LIMIT_MS)
    pole = page.get_by_label("Nowe hasło")
    pole.fill("wpisane-dla-pierwszego-linku")
    expect(pole).to_have_value("wpisane-dla-pierwszego-linku", timeout=LIMIT_MS)
    expect(page).not_to_have_url(re.compile("#reset"), timeout=LIMIT_MS)

    page.goto(f"{adres_kokpitu}/#reset=Cd_8-Y")   # ta sama karta, inny token

    expect(page).not_to_have_url(re.compile("#reset"), timeout=LIMIT_MS)
    expect(page.get_by_role("heading", name="Nowe hasło")).to_be_visible(timeout=LIMIT_MS)
    expect(page.get_by_label("Nowe hasło")).to_have_value("", timeout=LIMIT_MS)


def test_zmiana_fragmentu_bez_tokenu_resetu_nie_zamyka_ekranu_nowego_hasla_ani_nie_czysci_pola(
    page, adres_kokpitu
):
    page.goto(f"{adres_kokpitu}/#reset=Ab_9-Z")
    expect(page.get_by_role("heading", name="Nowe hasło")).to_be_visible(timeout=LIMIT_MS)
    pole = page.get_by_label("Nowe hasło")
    pole.fill("wpisane-przed-zmiana-fragmentu")
    page.evaluate(
        "window.addEventListener('hashchange', () => { window.__hashchange = true; })"
    )

    page.goto(f"{adres_kokpitu}/#inny")   # sam fragment: bez przeladowania, aplikacja dostaje hashchange

    page.wait_for_function("window.__hashchange === true", timeout=LIMIT_MS)
    expect(page.get_by_role("heading", name="Nowe hasło")).to_be_visible(timeout=LIMIT_MS)
    expect(page.get_by_label("Nowe hasło")).to_have_value(
        "wpisane-przed-zmiana-fragmentu", timeout=LIMIT_MS
    )


def test_widok_runu_zachowuje_wpisany_ticket_po_przejsciu_do_ustawien_i_z_powrotem(
    runner_online, zalogowana_strona   # bez runnera pole ticketu jest wylaczone (HAR-122)
):
    strona = zalogowana_strona
    strona.get_by_label("Ticket").fill("HAR-777")

    _sekcja_poczty(strona)
    expect(strona.get_by_label("Ticket")).to_be_hidden()
    strona.get_by_role("button", name="Workflowy", exact=True).click()

    expect(strona.get_by_label("Ticket")).to_have_value("HAR-777", timeout=LIMIT_MS)
