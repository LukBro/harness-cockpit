"""HAR-280: sprawdzenie komendy projektu (`run_check`) na runnerze i przez API.

Runner: prawdziwa operacja `runner.operacje.wykonaj`, prawdziwe procesy w katalogu testu.
API: prawdziwa aplikacja, a pod `bus.zapytaj` ta sama prawdziwa operacja runnera.
`Nagrywajacy` i fixture `swiat_z_komendami` uzywa tez `test_gotowosc_projektu.py`.
"""
from __future__ import annotations

import asyncio
import json
import math
import shlex
import sys
from types import SimpleNamespace

import pytest
from ruamel.yaml import YAML
from sqlalchemy import event

from cockpit.api import bus
from cockpit.services import zapytania_runnera
from cockpit.services.errors import NieZnaleziono, PlikPozaZakresem, StanNiemozliwy
from procesy import czekaj, czekaj_na_warunek, czy_zyje, zapamietaj_proces
from runner import operacje
from runner.maskowanie import FiltrSekretow, maskuj_komende, zarejestruj_sekret
from test_projekty_zmiana import RunnerZPlikami, swiat  # noqa: F401

FIXTURY_Z_INNYCH_PLIKOW = (swiat,)   # fixture pytest zaimportowana z innego pliku testow
LIMIT_TESTU_S = 60
SEKRET = "sekret-alfa-0123456789-bravo-charlie-delta"


# --- pomocnicy ----------------------------------------------------------------------------------

def komenda(katalog, nazwa: str, kod: str, *argumenty: str) -> str:
    """Komenda capability: skrypt Pythona zapisany w `katalog`, wolany interpreterem testu."""
    skrypt = katalog / f"{nazwa}.py"
    skrypt.write_text(kod, encoding="utf-8")
    return shlex.join([sys.executable, str(skrypt), *argumenty])


def zapisz_projekt(korzen, capabilities: dict, **sekcje) -> None:
    (korzen / ".cockpit").mkdir(exist_ok=True)
    with open(korzen / ".cockpit" / "project.yaml", "w", encoding="utf-8") as f:
        YAML().dump({**sekcje, "capabilities": capabilities}, f)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    korzen = tmp_path.resolve() / "repo"
    korzen.mkdir()
    konfig = tmp_path / "runner.json"
    konfig.write_text(json.dumps({"projekty": [str(korzen)]}), encoding="utf-8")
    monkeypatch.setenv("COCKPIT_RUNNER_CONFIG", str(konfig))
    return korzen


@pytest.fixture
def uruchomione(monkeypatch):
    """Nagrywa kazdy start procesu (argv, opcje) i przepuszcza go do prawdziwej funkcji."""
    prawdziwa = asyncio.create_subprocess_exec
    nagrane: list[tuple] = []

    async def szpieg(*argv, **kwargs):
        nagrane.append((argv, kwargs))
        return await prawdziwa(*argv, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", szpieg)
    return nagrane


async def sprawdz(korzen, capability="test", limit_s=30, **pola) -> dict:
    polecenie = {"type": "run_check", "req_id": "r-1", "sciezka": str(korzen),
                 "capability": capability, "limit_s": limit_s, **pola}
    return await czekaj(operacje.wykonaj(polecenie), LIMIT_TESTU_S, "run_check")


async def wynik_komendy(korzen, kod: str, *argumenty: str, limit_s=30) -> dict:
    zapisz_projekt(korzen, {"test": komenda(korzen, "cap", kod, *argumenty)})
    odp = await sprawdz(korzen, limit_s=limit_s)
    assert odp["ok"] is True, odp
    assert set(odp["wynik"]) == {"stan", "kod_wyjscia", "wyjscie", "powod"}
    return odp["wynik"]


# =================================================================================================
# 1. Wynik komendy
# =================================================================================================

async def test_komenda_zakonczona_kodem_1_jest_niezaliczona_z_kodem_i_wyjsciem(repo):
    wynik = await wynik_komendy(
        repo, "import sys\nprint('2 testy oblane')\nprint('slad bledu', file=sys.stderr)\n"
        "sys.exit(1)\n")

    assert (wynik["stan"], wynik["kod_wyjscia"]) == ("niezaliczona", 1)
    assert "2 testy oblane" in wynik["wyjscie"]
    assert "slad bledu" in wynik["wyjscie"]
    assert wynik["powod"]


async def test_komenda_z_kodem_0_i_wyjsciem_jest_zaliczona_bez_powodu(repo):
    wynik = await wynik_komendy(repo, "print('wszystko dobrze')\n")

    assert wynik == {"stan": "zaliczona", "kod_wyjscia": 0,
                     "wyjscie": "wszystko dobrze\n", "powod": None}


@pytest.mark.parametrize("kod", ["", "print('   ')\nprint()\n"], ids=["nic", "same biale znaki"])
async def test_komenda_z_kodem_0_bez_wyniku_nie_jest_zaliczona(repo, kod):
    wynik = await wynik_komendy(repo, kod)

    assert (wynik["stan"], wynik["kod_wyjscia"]) == ("niezaliczona", 0)
    assert "puste wyjście" in wynik["powod"]
    assert wynik["wyjscie"] == ("   \n\n" if kod else "")


@pytest.mark.parametrize("tresc", [
    'program "niedomkniety cudzyslow', "/nie/ma/takiego-programu",
], ids=["komenda_nieczytelna", "blad_startu"])
async def test_komenda_ktorej_nie_da_sie_uruchomic_jest_niezaliczona_bez_kodu_wyjscia(repo, tresc):
    zapisz_projekt(repo, {"test": tresc})

    odp = await sprawdz(repo)

    assert odp["ok"] is True, odp
    assert (odp["wynik"]["stan"], odp["wynik"]["kod_wyjscia"]) == ("niezaliczona", None)
    assert odp["wynik"]["powod"]
    assert odp["wynik"]["wyjscie"] == ""


async def test_komenda_ze_znakiem_nul_jest_niezaliczona_bo_nie_da_sie_jej_uruchomic(repo):
    zapisz_projekt(repo, {"test": komenda(repo, "cap", "print('ok')\n", "a\0b")})

    odp = await sprawdz(repo)

    assert odp["ok"] is True, odp
    assert (odp["wynik"]["stan"], odp["wynik"]["kod_wyjscia"]) == ("niezaliczona", None)
    assert "ValueError" in odp["wynik"]["powod"]


async def test_komenda_bez_prawa_wykonania_jest_niezaliczona_bez_kodu_wyjscia(repo):
    (repo / "bez-prawa").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    zapisz_projekt(repo, {"test": str(repo / "bez-prawa")})

    odp = await sprawdz(repo)

    assert odp["ok"] is True, odp
    assert (odp["wynik"]["stan"], odp["wynik"]["kod_wyjscia"]) == ("niezaliczona", None)
    assert odp["wynik"]["powod"]


async def test_wyjscie_ktore_nie_jest_tekstem_utf8_nie_przerywa_sprawdzenia(repo):
    wynik = await wynik_komendy(repo, "import sys\nsys.stdout.buffer.write(b'ok \\xff\\xfe')\n")

    assert wynik["stan"] == "zaliczona"
    assert wynik["wyjscie"].startswith("ok ")


async def test_znaki_potoku_i_przekierowania_docieraja_do_programu_jako_argumenty(repo):
    wypisz_argumenty = komenda(repo, "cap", "import json, sys\nprint(json.dumps(sys.argv[1:]))\n")
    # znaki bez cudzyslowow: powloka potraktowalaby je jako potok i przekierowanie
    zapisz_projekt(repo, {"test": wypisz_argumenty + " a | b > plik-z-przekierowania ; c"})

    wynik = (await sprawdz(repo))["wynik"]

    assert json.loads(wynik["wyjscie"]) == ["a", "|", "b", ">", "plik-z-przekierowania", ";", "c"]
    assert not (repo / "plik-z-przekierowania").exists()


async def test_komenda_dziala_w_korzeniu_projektu_i_dziedziczy_srodowisko_runnera(
    repo, monkeypatch,
):
    monkeypatch.setenv("HAR280_ZMIENNA", "dziedziczona")

    wynik = await wynik_komendy(
        repo, "import os\nprint(os.getcwd())\nprint(os.environ['HAR280_ZMIENNA'])\n")

    assert wynik["wyjscie"].splitlines() == [str(repo), "dziedziczona"]


async def test_komenda_startuje_bez_wejscia_i_we_wlasnej_grupie_procesow(repo, uruchomione):
    await wynik_komendy(repo, "print('ok')\n")

    assert len(uruchomione) == 1
    opcje = uruchomione[0][1]
    assert opcje["stdin"] == asyncio.subprocess.DEVNULL
    assert opcje["start_new_session"] is True


# =================================================================================================
# 2. Co wolno uruchomic
# =================================================================================================

async def test_nazwa_spoza_project_yaml_bedaca_komenda_nie_uruchamia_zadnego_procesu(
    repo, uruchomione,
):
    zapisz_projekt(repo, {"test": "true"})
    znacznik = repo / "znacznik"

    odp = await sprawdz(repo, capability=f"touch {znacznik}")

    assert (odp["ok"], odp["kod"]) == (False, "nie_znaleziono"), odp
    assert uruchomione == []
    assert not znacznik.exists()


async def test_komenda_przyslana_przez_kokpit_jest_ignorowana(repo):
    zapisz_projekt(repo, {"test": komenda(repo, "cap", "print('z pliku projektu')\n")})
    znacznik = repo / "znacznik"

    odp = await sprawdz(repo, komenda=f"touch {znacznik}")

    assert odp["ok"] is True, odp
    assert odp["wynik"]["wyjscie"] == "z pliku projektu\n"
    assert not znacznik.exists()


def _yaml_jako_katalog(plik):
    plik.mkdir()


@pytest.mark.parametrize("zepsuj", [
    lambda plik: None,
    lambda plik: plik.write_bytes(b"\xff\xfe tresc-z-pliku"),
    lambda plik: plik.write_text("capabilities: [tresc-z-pliku\n", encoding="utf-8"),
    lambda plik: plik.write_text("- tresc-z-pliku\n", encoding="utf-8"),
    _yaml_jako_katalog,
    lambda plik: plik.write_text(
        "utworzono: 2024-02-30\ncapabilities:\n  test: 'true'\n", encoding="utf-8"),
    lambda plik: plik.write_text(
        "utworzono: 9999-12-31T23:59:59.999999999-23:59\ncapabilities:\n  test: 'true'\n",
        encoding="utf-8"),
    lambda plik: plik.write_text(
        "? [a, {b: c}]\n: 1\ncapabilities:\n  test: 'true'\n", encoding="utf-8"),
    lambda plik: plik.write_text(
        "stack: !!bool tresc-z-pliku\ncapabilities:\n  test: 'true'\n", encoding="utf-8"),
    lambda plik: plik.write_text(
        "stack: !!set tresc-z-pliku\ncapabilities:\n  test: 'true'\n", encoding="utf-8"),
    lambda plik: plik.write_text(
        "stack: !!int 0b\ncapabilities:\n  test: 'true'\n", encoding="utf-8"),
], ids=["brak_pliku", "nie_utf8", "zly_yaml", "nie_mapa", "katalog", "niepoprawna_data",
        "data_poza_zakresem", "klucz_zlozony", "tag_bool_z_napisem", "tag_zbioru_z_napisem",
        "liczba_bez_cyfr"])
async def test_brak_albo_zepsuty_project_yaml_to_blad_bez_sciezki_i_tresci_pliku(
    repo, uruchomione, zepsuj,
):
    (repo / ".cockpit").mkdir()
    zepsuj(repo / ".cockpit" / "project.yaml")

    odp = await sprawdz(repo)

    assert odp["ok"] is False, odp
    assert odp["kod"] not in ("blad_operacji", "nieznana_operacja"), odp
    assert odp["kod"] == "zla_konfiguracja", odp   # to nie jest „nieznana nazwa”
    assert str(repo) not in odp["blad"]
    assert "tresc-z-pliku" not in odp["blad"]
    assert uruchomione == []


async def test_katalog_poza_zakresem_runnera_nie_jest_sprawdzany(repo, tmp_path, uruchomione):
    obcy = tmp_path.resolve() / "obcy"
    obcy.mkdir()
    zapisz_projekt(obcy, {"test": "true"})

    odp = await sprawdz(obcy)

    assert (odp["ok"], odp["kod"]) == (False, "poza_zakresem"), odp
    assert uruchomione == []


@pytest.mark.parametrize("limit_s", [
    True, 0, -1, 3600.5, math.nan, math.inf, "30", None, 10**400,
], ids=["bool", "zero", "ujemny", "ponad_godzine", "nan", "inf", "napis", "none", "ogromny"])
async def test_niedozwolony_limit_czasu_jest_odrzucony_bez_uruchamiania_komendy(
    repo, uruchomione, limit_s,
):
    zapisz_projekt(repo, {"test": "true"})

    odp = await sprawdz(repo, limit_s=limit_s)

    assert (odp["ok"], odp["kod"]) == (False, "zle_dane"), odp
    assert odp["blad"]
    assert uruchomione == []


async def test_limit_czasu_rowny_godzinie_jest_dozwolony(repo):
    wynik = await wynik_komendy(repo, "print('ok')\n", limit_s=3600)

    assert wynik["stan"] == "zaliczona"


@pytest.mark.parametrize("nazwa", [None, 1, ["test"]], ids=["brak", "liczba", "lista"])
async def test_nazwa_komendy_ktora_nie_jest_napisem_jest_odrzucona(repo, uruchomione, nazwa):
    zapisz_projekt(repo, {"test": "true"})

    odp = await sprawdz(repo, capability=nazwa)

    assert (odp["ok"], odp["kod"]) == (False, "zle_dane"), odp
    assert uruchomione == []


# =================================================================================================
# 3. Limit czasu
# =================================================================================================

async def test_po_limicie_czasu_ginie_takze_potomek_komendy_a_wynik_mowi_o_limicie(repo):
    plik_pid = repo / "potomek.pid"
    kod = (
        "import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "open(sys.argv[1], 'w').write(str(p.pid))\n"
        "print('start potomka', flush=True)\n"
        "time.sleep(120)\n")

    try:
        wynik = await wynik_komendy(repo, kod, str(plik_pid), limit_s=3)
    finally:
        if plik_pid.exists():
            zapamietaj_proces(int(plik_pid.read_text()))   # sprzatanie, gdyby przezyl

    assert (wynik["stan"], wynik["kod_wyjscia"]) == ("limit_czasu", None)
    assert wynik["powod"]
    assert "start potomka" in wynik["wyjscie"]
    pid = int(plik_pid.read_text())
    await czekaj_na_warunek(lambda: not czy_zyje(pid), 10, "koniec potomka komendy")


# =================================================================================================
# 4. Wyjscie: maskowanie i przyciecie
# =================================================================================================

def _wypisz(repo, tekst: str) -> str:
    (repo / "tekst").write_text(tekst, encoding="utf-8")
    return "import sys\nsys.stdout.write(open('tekst', encoding='utf-8').read())\n"


@pytest.mark.parametrize(("przed", "sekret", "znany"), [
    ("", SEKRET, True),
    (" API_TOKEN=", "wartosc-0123456789-echo-foxtrot-golf", False),
    (" Authorization: Bearer ", "naglowek-0123456789-hotel-india-juliet", False),
], ids=["znany_sekret", "przypisanie", "naglowek_bearer"])
async def test_sekret_lezacy_na_granicy_przyciecia_nie_wycieka_w_kawalku(
    repo, przed, sekret, znany,
):
    if znany:
        zarejestruj_sekret(sekret)
    # ogon 4000 znakow surowego wyjscia zaczyna sie 10 znakow przed koncem sekretu
    tekst = "p" * 100 + przed + sekret + " " + "k" * 3989
    assert tekst[-4000:].startswith(sekret[-10:])

    wynik = await wynik_komendy(repo, _wypisz(repo, tekst))

    assert sekret[-10:] not in wynik["wyjscie"]
    assert wynik["wyjscie"] == maskuj_komende(FiltrSekretow().maskuj(tekst))[-4000:]


async def test_wyjscie_jest_przyciete_do_ostatnich_4000_znakow_nie_bajtow(repo):
    wynik = await wynik_komendy(repo, _wypisz(repo, "początek" + "ą" * 5000))

    assert wynik["wyjscie"] == "ą" * 4000


async def test_bardzo_dlugie_wyjscie_zachowuje_swoj_koniec(repo):
    wynik = await wynik_komendy(
        repo, "import sys\nsys.stdout.write(('a' * 99 + '\\n') * 90000)\nprint('KONIEC')\n")

    assert wynik["stan"] == "zaliczona"
    assert len(wynik["wyjscie"]) == 4000
    assert wynik["wyjscie"].endswith("a\nKONIEC\n")


async def test_sekrety_przeciete_poczatkiem_i_marginesem_pelnego_bufora_nie_wyciekaja(repo):
    pierwszy = "pierwszy-kilo-lima-mike-november-oscar-papa-quebec-0123456789"
    drugi = "drugi-romeo-sierra-tango-uniform-victor-whiskey-xray-9876543210"
    zarejestruj_sekret(pierwszy)
    zarejestruj_sekret(drugi)
    bufor_b, margines_b = operacje.LIMIT_BUFORA_CHECKU_B, 16384
    poczatek = pierwszy[15:] + " API_KEY="            # bufor zaczyna sie w srodku sekretu
    start_drugiego = margines_b - 20                   # margines przecina drugi sekret
    poczatek += "v" * (start_drugiego - len(poczatek) - 1) + " "
    reszta = drugi + " API_KEY="
    koniec = "\nKONIEC\n"
    reszta += "w" * (bufor_b - len(poczatek) - len(reszta) - len(koniec)) + koniec
    tekst = "p" * 100 + " " + pierwszy[:15] + poczatek + reszta
    bufor = tekst.encode()[-bufor_b:]
    assert bufor.startswith(pierwszy[15:].encode())
    assert bufor[start_drugiego:].startswith(drugi.encode())

    wynik = await wynik_komendy(repo, _wypisz(repo, tekst))

    # okna po 10 znakow: maska znanego sekretu pokazuje celowo tylko 8 pierwszych
    for sekret in (pierwszy, drugi):
        for i in range(len(sekret) - 9):
            assert sekret[i:i + 10] not in wynik["wyjscie"]
    assert "KONIEC" in wynik["wyjscie"]


@pytest.mark.parametrize(("tekst", "oczekiwane"), [
    ("x" * 60000 + '\nstart\nTOKEN="abc\n' + "linia bledu\n" * 5300, ""),
    ("x" * 10000 + " API_KEY=" + "v" * 60000 + " \nKONIEC 1 failed\n", "KONIEC 1 failed"),
    ("\U0001F600" * 20000 + " KONIEC 1 failed", "KONIEC 1 failed"),
], ids=["niedomkniety_cudzyslow", "bardzo_dluga_wartosc_sekretu", "znaki_czterobajtowe"])
async def test_wyjscie_wieksze_niz_bufor_nie_wraca_puste_ani_bez_swojego_konca(
    repo, tekst, oczekiwane,
):
    assert len(tekst.encode()) > operacje.LIMIT_BUFORA_CHECKU_B

    wynik = await wynik_komendy(repo, _wypisz(repo, tekst))

    assert wynik["wyjscie"]   # przy cudzyslowie dalsze linie sa maskowane celowo
    assert oczekiwane in wynik["wyjscie"]


# HAR-296: kazde wejscie lapie dokladnie jeden nowy wzorzec i zaden dotychczasowy. Tokeny sa
# falszywe i sklejane w kodzie, zeby skaner sekretow nie zatrzymal wypchniecia.
@pytest.mark.parametrize(("tekst", "oczekiwane"), [
    ("blad: postgresql://app:fakehaslo@db:5432/baza odmowa\n",
     "blad: postgresql://app:***@db:5432/baza odmowa\n"),
    ("dsn=redis://:fakehaslo@cache:6379/0 koniec\n", "dsn=redis://:***@cache:6379/0 koniec\n"),
    ("connect postgresql+asyncpg://app:fakehaslo@db/baza failed\n",
     "connect postgresql+asyncpg://app:***@db/baza failed\n"),
    ("amqp://app:fake@haslo@mq/v dla jan@example.org\n",
     "amqp://app:***@mq/v dla jan@example.org\n"),
    ("przed API_KEY: fakewartosc123 po\n", "przed API_KEY: *** po\n"),
    ('odpowiedz {"access_token": "fake wartosc, 123", "id": 7}\n',
     'odpowiedz {"access_token": ***, "id": 7}\n'),
    ("cfg {'password': 'fake haslo', 'user': 'jan'}\n",
     "cfg {'password': ***, 'user': 'jan'}\n"),
    ("> Authorization: Basic ZmFrZTpmYWtl koniec\n", "> Authorization: Basic *** koniec\n"),
    ("blad dla " + "ghp_" + "FAKE" * 5 + " koniec\n", "blad dla *** koniec\n"),
], ids=["url_haslo", "url_pusty_uzytkownik", "url_schemat_z_plusem", "url_malpa_w_hasle",
        "klucz_wartosc", "json", "python_repr", "authorization_basic", "goly_token"])
async def test_sekret_w_wyniku_komendy_jest_zastapiony_gwiazdkami_a_reszta_tekstu_zostaje(
    repo, tekst, oczekiwane,
):
    wynik = await wynik_komendy(repo, _wypisz(repo, tekst))

    assert wynik["wyjscie"] == oczekiwane


async def test_adresy_bez_hasla_i_pola_bez_nazwy_sekretu_zostaja_w_wyniku_komendy_bez_zmian(repo):
    tekst = (
        "http://host:8080/a@b\n"
        "ssh://git@host/repo.git\n"
        "https://example.org/strona\n"
        '{"u":"http://h:80","m":"a@b"}\n'
        "KeyError: 'x'\n"
        "Author: Jan\n"
        "test_x.py::TestAuth::test_y\n"
        "secrets:\n  a: b\n"
        "name: x\n")

    wynik = await wynik_komendy(repo, _wypisz(repo, tekst))

    assert wynik["wyjscie"] == tekst


# =================================================================================================
# 5. API: POST /api/projects/{project_id}/capabilities/{nazwa}/sprawdzenie
# =================================================================================================

class Nagrywajacy(RunnerZPlikami):
    """Jak `RunnerZPlikami`, dodatkowo: limity czekania, odpowiedzi runnera i zaczep przed operacja."""

    def __init__(self) -> None:
        super().__init__()
        self.limity: list[tuple[str, float]] = []
        self.odpowiedzi: list[tuple[str, dict]] = []
        self.przed = None

    async def __call__(self, runner_id, typ, dane, timeout_s):
        self.limity.append((typ, timeout_s))
        if self.przed is not None:
            await self.przed(typ, dane)
        odp = await super().__call__(runner_id, typ, dane, timeout_s)
        self.odpowiedzi.append((typ, odp))
        return odp


@pytest.fixture
async def swiat_z_komendami(swiat, monkeypatch):   # noqa: F811
    runner = Nagrywajacy()
    monkeypatch.setattr(bus, "zapytaj", runner)
    oblana = komenda(swiat.korzen, "oblana", "print('1 test oblany')\nraise SystemExit(1)\n")
    zapisz_projekt(swiat.korzen, {
        "test": komenda(swiat.korzen, "zdana", "print('ok')\n"), "lint": oblana})
    return SimpleNamespace(**{**vars(swiat), "runner": runner})


@pytest.fixture
def polaczenia_z_baza(swiat_z_komendami):
    """Liczy polaczenia wyjete z puli: `w_trakcie` to stan z chwili kazdego pytania runnera."""
    from cockpit.db import session as db_session

    silnik = db_session.engine.sync_engine
    licznik = SimpleNamespace(wyjete=0, razem=0, w_trakcie=[])

    def wyjeto(*_):
        licznik.wyjete += 1
        licznik.razem += 1

    def oddano(*_):
        licznik.wyjete -= 1

    async def przed(typ, dane):
        licznik.w_trakcie.append(licznik.wyjete)

    event.listen(silnik, "checkout", wyjeto)
    event.listen(silnik, "checkin", oddano)
    swiat_z_komendami.runner.przed = przed
    return licznik


async def _sprawdzenie(swiat, nazwa, projekt_id=None):
    klient = await swiat.zalogowany(swiat.czlonek_a)
    return await klient.post(
        f"/api/projects/{projekt_id or swiat.projekt_a}/capabilities/{nazwa}/sprawdzenie")


async def test_czlonek_zespolu_dostaje_kod_wyjscia_i_wyjscie_oblanej_komendy(swiat_z_komendami):
    odp = await _sprawdzenie(swiat_z_komendami, "lint")

    assert odp.status_code == 200, odp.text
    cialo = odp.json()
    assert cialo.pop("powod")
    assert cialo == {"stan": "niezaliczona", "kod_wyjscia": 1, "wyjscie": "1 test oblany\n"}


@pytest.mark.parametrize("w_adresie", ["test/unit", "test%2Funit"], ids=["ukosnik", "zakodowany"])
async def test_komende_z_ukosnikiem_w_nazwie_da_sie_sprawdzic(swiat_z_komendami, w_adresie):
    swiat = swiat_z_komendami
    zapisz_projekt(swiat.korzen, {
        "test/unit": komenda(swiat.korzen, "jednostkowe", "print('ok')\n")})

    odp = await _sprawdzenie(swiat, w_adresie)

    assert odp.status_code == 200, odp.text
    assert odp.json()["stan"] == "zaliczona"
    assert [d["capability"] for _, _, d in swiat.runner.wywolania] == ["test/unit"]


async def test_sprawdzenie_pyta_runnera_projektu_o_nazwe_z_limitem_600_s_i_czeka_615_s(
    swiat_z_komendami,
):
    swiat = swiat_z_komendami

    odp = await _sprawdzenie(swiat, "test", swiat.projekt_a2)

    assert odp.status_code == 200, odp.text
    assert swiat.runner.wywolania == [(swiat.runner_a2, "run_check", {
        "sciezka": str(swiat.korzen), "capability": "test", "limit_s": 600})]
    assert swiat.runner.limity == [("run_check", 615)]


async def test_sprawdzenie_nie_trzyma_polaczenia_z_baza_czekajac_na_runnera(
    swiat_z_komendami, polaczenia_z_baza,
):
    odp = await _sprawdzenie(swiat_z_komendami, "test")

    assert odp.status_code == 200, odp.text
    assert polaczenia_z_baza.razem > 0
    assert polaczenia_z_baza.w_trakcie == [0]


async def test_sprawdzenie_nazwy_spoza_project_yaml_to_404(swiat_z_komendami):
    odp = await _sprawdzenie(swiat_z_komendami, "nie-ma-takiej")

    assert odp.status_code == 404, odp.text
    assert swiat_z_komendami.runner.typy() == ["run_check"]   # 404 od runnera, nie brak trasy


async def test_sprawdzenie_przy_runnerze_projektu_offline_to_409_i_nikt_go_nie_zastepuje(
    swiat_z_komendami,
):
    swiat = swiat_z_komendami
    while swiat.runner_a in bus.connected_runner_ids():
        bus.mark_runner_disconnected(swiat.runner_a)

    odp = await _sprawdzenie(swiat, "test")

    assert odp.status_code == 409, odp.text
    assert "offline" in odp.json()["detail"]
    assert swiat.runner.wywolania == []


@pytest.mark.parametrize("odpowiedz", [
    TimeoutError(),
    {"ok": False, "blad": "runner padl", "kod": "blad_operacji"},
    {"ok": True, "wynik": {}},
    {"ok": True, "wynik": {"stan": "zielono", "kod_wyjscia": 0, "wyjscie": "", "powod": None}},
    {"ok": True, "wynik": None},
], ids=["limit_czasu", "blad_runnera", "pusty_wynik", "nieznany_stan", "brak_wyniku"])
async def test_sprawdzenie_bez_czytelnej_odpowiedzi_runnera_to_409_a_nie_wynik(
    swiat_z_komendami, odpowiedz,
):
    swiat_z_komendami.runner.wymuszone["run_check"] = odpowiedz

    odp = await _sprawdzenie(swiat_z_komendami, "test")

    assert odp.status_code == 409, odp.text


# =================================================================================================
# 6. Kod runnera w bledzie zapytania kokpitu
# =================================================================================================

@pytest.mark.parametrize(("odpowiedz", "wyjatek", "kod"), [
    ({"ok": False, "blad": "b", "kod": "brak_konfiguracji"}, StanNiemozliwy, "brak_konfiguracji"),
    ({"ok": False, "blad": "b", "kod": "poza_zakresem"}, PlikPozaZakresem, "poza_zakresem"),
    ({"ok": False, "blad": "b", "kod": "nie_znaleziono"}, NieZnaleziono, "nie_znaleziono"),
    (TimeoutError(), StanNiemozliwy, "limit_czasu"),
], ids=["brak_konfiguracji", "poza_zakresem", "nie_znaleziono", "przekroczony_limit"])
async def test_blad_zapytania_runnera_niesie_kod_runnera_i_odroznia_przekroczony_limit(
    swiat_z_komendami, odpowiedz, wyjatek, kod,
):
    swiat = swiat_z_komendami

    async def wyslij(runner_id, typ, dane, timeout_s):
        if isinstance(odpowiedz, Exception):
            raise odpowiedz
        return odpowiedz

    async with swiat.maker() as s:
        with pytest.raises(wyjatek) as blad:
            await zapytania_runnera.zapytaj_runnera(
                s, swiat.tenant_a, swiat.runner_a, "ping", {}, bus.connected_runner_ids(), wyslij)

    assert blad.value.kod == kod


# --- HAR-304: pelny bufor, bledna komenda, stan claude --------------------------------------------

async def test_gdy_po_odcieciu_poczatku_nic_nie_zostaje_wyjsciem_sa_same_gwiazdki(repo):
    tekst = "x" * 60000 + '\nstart\nTOKEN="abc\n' + "linia bledu\n" * 5300

    wynik = await wynik_komendy(repo, _wypisz(repo, tekst))

    assert wynik["wyjscie"] == "***"


@pytest.mark.parametrize("surowe", [
    b"\xff" * 70000 + b"\nKONIEC\n",
    # dokladnie 64 KB (caly bufor), a 16 KB marginesu konczy sie w polowie litery
    ("\u0105" * 8191 + "x" + "\u0105" * 24572 + "x\nKONIEC\n").encode(),
], ids=["bajty_nie_utf8", "litera_przecieta_marginesem"])
async def test_pelny_bufor_z_uszkodzonym_tekstem_nie_przerywa_sprawdzenia(repo, surowe):
    assert len(surowe) >= operacje.LIMIT_BUFORA_CHECKU_B
    (repo / "tekst").write_bytes(surowe)

    wynik = await wynik_komendy(
        repo, "import sys\nsys.stdout.buffer.write(open('tekst', 'rb').read())\n")

    assert wynik["stan"] == "zaliczona"
    assert wynik["wyjscie"].endswith("KONIEC\n")


@pytest.mark.parametrize(("capabilities", "sekcje", "kod"), [
    ({"test": ""}, {}, "zla_konfiguracja"),
    (["true"], {}, "zla_konfiguracja"),
    ({"lint": "true"}, {"stack": 5}, "nie_znaleziono"),
], ids=["pusta_komenda", "capabilities_nie_mapa", "bledny_stos_i_nieznana_nazwa"])
async def test_bledna_komenda_to_zla_konfiguracja_a_nieznana_nazwa_to_nie_znaleziono(
    repo, uruchomione, capabilities, sekcje, kod,
):
    zapisz_projekt(repo, capabilities, **sekcje)

    odp = await sprawdz(repo)

    assert (odp["ok"], odp["kod"]) == (False, kod), odp
    assert odp["blad"]
    assert uruchomione == []


# --- stan programu claude na maszynie uzytkownika (HAR-304) ---------------------------------------


def _falszywy_claude(tmp_path, monkeypatch, kod: str) -> None:
    program = tmp_path / "claude"
    program.write_text(f"#!{sys.executable}\n{kod}", encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))


async def _stan_claude() -> dict:
    odp = await czekaj(operacje.wykonaj({"type": "stan_claude", "req_id": "r-1"}),
                       LIMIT_TESTU_S, "stan_claude")
    assert odp["ok"] is True, odp
    return odp["wynik"]


async def test_bez_programu_claude_stan_to_niezainstalowany_i_nieznane_logowanie(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("PATH", str(tmp_path))

    assert await _stan_claude() == {"zainstalowany": False, "zalogowany": None}


@pytest.mark.parametrize("raport", ["[]", '{"loggedIn": "true"}'], ids=["lista", "napis"])
async def test_raport_logowania_o_zlym_ksztalcie_to_nieznane_logowanie(
    tmp_path, monkeypatch, raport,
):
    _falszywy_claude(tmp_path, monkeypatch, f"print({raport!r})\n")

    assert await _stan_claude() == {"zainstalowany": True, "zalogowany": None}


async def test_sprawdzenie_logowania_nie_czyta_wejscia_i_nie_wypisuje_bledow_claude(
    tmp_path, monkeypatch, uruchomione, capfd,
):
    _falszywy_claude(tmp_path, monkeypatch,
                     "import sys\nprint('SLAD-CLAUDE', file=sys.stderr)\n"
                     "print('{\"loggedIn\": true}')\n")

    assert (await _stan_claude())["zalogowany"] is True
    assert uruchomione[0][1]["stdin"] == asyncio.subprocess.DEVNULL
    assert "SLAD-CLAUDE" not in capfd.readouterr().err
