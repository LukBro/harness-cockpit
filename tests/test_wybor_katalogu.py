"""HAR-281: okno wyboru katalogu otwiera runner na maszynie uzytkownika, API oddaje sciezke.

Prawdziwe okno nie otwiera sie nigdy: `PATH` wskazuje wylacznie na katalog z atrapami `#!/bin/sh`
(`zenity`, `kdialog`, `osascript`), a `DISPLAY`, `WAYLAND_DISPLAY` i platforme ustawia test.
Warstwy: operacja runnera `wybierz_katalog`, klient runnera (heartbeat i inne zapytania),
szyna kokpitu i trasa `POST /api/projects/wybor-katalogu`; skutek w bazie czytamy z bazy.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from cockpit.api import bus
from cockpit.api.app import app
from cockpit.db import session as db_session
from cockpit.db.models import Base, Project, RolaWZespole
from cockpit.settings import Settings, settings
from procesy import czekaj, czekaj_na_warunek, czy_zyje, zabij_proces, zadanie_tla
from runner import operacje, wybor_katalogu
from runner.bufor import Bufor
from runner.client import Runner, StrumienZamkniety
from sesja_testowa import zaloguj_klienta, zaloz_czlonka, zaloz_runnera, zaloz_wlasciciela
from transport_asgi import TransportASGIStrumieniujacy

SEKRET = "zxqv7-SEKRET-token-482913"
ZAJETE = "okno wyboru jest już otwarte"
TRASA = "/api/projects/wybor-katalogu"
LIMIT_TESTU_S = 15


# --- atrapy okien ---------------------------------------------------------------------------------


def _zyje(pid: int) -> bool:
    """Proces dziala; zombie czekajacy na odebranie juz nie."""
    if not czy_zyje(pid):
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return czy_zyje(pid)
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


class _Maszyna:
    def __init__(self, baza: Path) -> None:
        self.baza = baza
        self.bin = baza / "bin"
        self.korzen = baza / "projekty"
        self.obcy = baza / "obcy"
        self.dom = baza / "dom"
        for k in (self.bin, self.korzen, self.obcy, self.dom):
            k.mkdir()
        self._pidy = baza / "pidy"
        self._potomki = baza / "potomki"
        self._wywolania = baza / "wywolania"

    def atrapa(self, nazwa: str, tresc: str) -> None:
        plik = self.bin / nazwa
        plik.write_text(
            f"#!/bin/sh\necho $$ >> '{self._pidy}'\n"
            f"echo {nazwa} \"$@\" >> '{self._wywolania}'\n{tresc}\n", encoding="utf-8")
        plik.chmod(0o755)

    def wybiera(self, nazwa: str, sciezka: object, *, stderr: str = "") -> None:
        ostrzezenie = f"echo '{stderr}' >&2\n" if stderr else ""
        self.atrapa(nazwa, f"{ostrzezenie}printf '%s\\n' '{sciezka}'")

    def konczy(self, nazwa: str, kod: int, *, stderr: str = "") -> None:
        ostrzezenie = f"echo '{stderr}' >&2\n" if stderr else ""
        self.atrapa(nazwa, f"{ostrzezenie}exit {kod}")

    def wisi(self, nazwa: str = "zenity") -> None:
        """Okno, ktorego nikt nie zamyka; ma wlasny proces potomny."""
        self.atrapa(nazwa, f"/bin/sleep 30 &\necho $! >> '{self._potomki}'\nwait")

    def wywolania(self) -> list[str]:
        return self._wywolania.read_text().splitlines() if self._wywolania.exists() else []

    def _liczby(self, plik: Path) -> list[int]:
        return [int(x) for x in plik.read_text().split()] if plik.exists() else []

    def procesy(self) -> list[int]:
        return self._liczby(self._pidy) + self._liczby(self._potomki)

    async def okno_otwarte(self) -> list[int]:
        await czekaj_na_warunek(
            lambda: self._liczby(self._pidy) and self._liczby(self._potomki), 5, "otwarcie okna")
        return self.procesy()

    async def wszystko_zamkniete(self) -> None:
        await czekaj_na_warunek(
            lambda: not any(_zyje(p) for p in self.procesy()), 5, "zamkniecie okna")


@pytest.fixture
def maszyna(tmp_path, monkeypatch):
    baza = tmp_path.resolve() / "maszyna"
    baza.mkdir()
    m = _Maszyna(baza)
    konfig = baza / "runner.json"
    konfig.write_text(json.dumps({"projekty": [str(m.korzen)]}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(m.dom))
    monkeypatch.setenv("COCKPIT_RUNNER_CONFIG", str(konfig))
    monkeypatch.setenv("COCKPIT_RUNNER_TOKEN", SEKRET)
    monkeypatch.setenv("PATH", str(m.bin))
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    yield m
    for pid in m.procesy():
        if _zyje(pid):
            zabij_proces(pid)


def _katalog(maszyna, nazwa: str = "app") -> Path:
    katalog = maszyna.korzen / nazwa
    katalog.mkdir()
    return katalog


async def _wybierz(**dane) -> dict:
    return await czekaj(
        operacje.wykonaj({"type": "wybierz_katalog", "req_id": "r-1", **dane}),
        LIMIT_TESTU_S, "wybierz_katalog")


def _wynik(odp: dict, wynik: str, sciezka: str | None = None) -> None:
    assert odp["ok"] is True, odp
    assert odp["wynik"] == {"wynik": wynik, "sciezka": sciezka}


def _blad(odp: dict, kod: str = "blad_okna") -> None:
    """Blad nazwany przez operacje kodem dla kokpitu, nie zlapany wyjatek ani brak operacji."""
    assert odp["ok"] is False, odp
    assert odp["kod"] == kod, odp
    assert odp["blad"]


# =================================================================================================
# 1. Runner: operacja `wybierz_katalog`
# =================================================================================================


async def test_katalog_wybrany_w_oknie_wraca_jako_sciezka(maszyna):
    katalog = _katalog(maszyna)
    maszyna.wybiera("zenity", katalog)

    _wynik(await _wybierz(), "wybrano", str(katalog))

    [wywolanie] = maszyna.wywolania()
    assert wywolanie.split()[0] == "zenity"
    assert {"--file-selection", "--directory"} <= set(wywolanie.split())


async def test_bez_zenity_okno_otwiera_kdialog(maszyna):
    katalog = _katalog(maszyna)
    maszyna.wybiera("kdialog", katalog)

    _wynik(await _wybierz(), "wybrano", str(katalog))

    assert "--getexistingdirectory" in maszyna.wywolania()[0].split()


async def test_gdy_sa_oba_programy_otwiera_sie_tylko_zenity(maszyna):
    katalog = _katalog(maszyna)
    maszyna.wybiera("zenity", katalog)
    maszyna.wybiera("kdialog", katalog)

    _wynik(await _wybierz(), "wybrano", str(katalog))

    assert [w.split()[0] for w in maszyna.wywolania()] == ["zenity"]


async def test_na_macos_okno_otwiera_osascript_i_nie_potrzebuje_zmiennej_display(
    maszyna, monkeypatch,
):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("DISPLAY")
    katalog = _katalog(maszyna)
    maszyna.wybiera("osascript", f"{katalog}/")   # POSIX path katalogu konczy sie ukosnikiem

    odp = await _wybierz()

    assert odp["ok"] is True, odp
    assert odp["wynik"]["wynik"] == "wybrano"
    assert Path(odp["wynik"]["sciezka"]) == katalog
    assert maszyna.wywolania() == ["osascript -e POSIX path of (choose folder)"]


@pytest.mark.parametrize("nazwa", ["app ", " app", "app\n"],
                         ids=["spacja_na_koncu", "spacja_na_poczatku", "nowa_linia_w_nazwie"])
async def test_ze_sciezki_znika_tylko_ostatni_znak_nowej_linii_dodany_przez_program(maszyna, nazwa):
    katalog = _katalog(maszyna, nazwa)
    maszyna.wybiera("zenity", katalog)

    _wynik(await _wybierz(), "wybrano", str(katalog))


async def test_ostrzezenia_programu_okna_nie_trafiaja_do_sciezki(maszyna):
    katalog = _katalog(maszyna)
    maszyna.wybiera("zenity", katalog, stderr="Gtk-WARNING: Theme parsing error")

    _wynik(await _wybierz(), "wybrano", str(katalog))


@pytest.mark.parametrize("program", ["zenity", "kdialog"])
@pytest.mark.parametrize("stderr", ["", "Gtk-WARNING: Theme parsing error"],
                         ids=["cisza", "z_ostrzezeniem"])
async def test_zamkniecie_okna_bez_wyboru_to_anulowanie(maszyna, program, stderr):
    maszyna.konczy(program, 1, stderr=stderr)

    _wynik(await _wybierz(), "anulowano")


async def test_ekran_do_ktorego_nie_da_sie_polaczyc_to_brak_sesji_a_nie_anulowanie(maszyna):
    maszyna.konczy("zenity", 1, stderr="(zenity:1): Gtk-WARNING **: cannot open display: :99")

    _wynik(await _wybierz(), "brak_sesji")


@pytest.mark.parametrize("kod", [2, 5, 127, 134])
async def test_nieznany_kod_wyjscia_programu_okna_to_blad(maszyna, kod):
    maszyna.konczy("zenity", kod)

    _blad(await _wybierz())


@pytest.mark.parametrize("tresc", ["exit 0", "echo"], ids=["nic", "sama_nowa_linia"])
async def test_sukces_programu_bez_sciezki_to_blad_a_nie_wybor(maszyna, tresc):
    maszyna.atrapa("zenity", tresc)

    _blad(await _wybierz())


@pytest.mark.parametrize("komunikat", [
    "0:30: execution error: User canceled. (-128)",
    "0:30: execution error: Uzytkownik anulowal. (-128)",
], ids=["po_angielsku", "w_innym_jezyku"])
async def test_na_macos_anulowanie_rozpoznaje_numer_bledu_a_nie_tekst(
    maszyna, monkeypatch, komunikat,
):
    monkeypatch.setattr(sys, "platform", "darwin")
    maszyna.konczy("osascript", 1, stderr=komunikat)

    _wynik(await _wybierz(), "anulowano")


@pytest.mark.parametrize("komunikat", [
    "execution error: blad (-1700)", "execution error: blad (-1280)", "",
], ids=["inny_numer", "numer_zaczynajacy_sie_podobnie", "bez_komunikatu"])
async def test_na_macos_inny_blad_skryptu_to_blad_a_nie_anulowanie(
    maszyna, monkeypatch, komunikat,
):
    monkeypatch.setattr(sys, "platform", "darwin")
    maszyna.konczy("osascript", 1, stderr=komunikat)

    _blad(await _wybierz())


@pytest.mark.parametrize("zmienne", [{}, {"DISPLAY": "", "WAYLAND_DISPLAY": ""}],
                         ids=["brak_zmiennych", "puste_zmienne"])
async def test_bez_sesji_graficznej_runner_odpowiada_od_razu_i_nie_uruchamia_okna(
    maszyna, monkeypatch, zmienne,
):
    monkeypatch.delenv("DISPLAY")
    for nazwa, wartosc in zmienne.items():
        monkeypatch.setenv(nazwa, wartosc)
    maszyna.wisi()

    _wynik(await _wybierz(limit_s=60), "brak_sesji")

    assert maszyna.wywolania() == []


@pytest.mark.parametrize("zmienna", ["DISPLAY", "WAYLAND_DISPLAY"])
async def test_jedna_ze_zmiennych_sesji_graficznej_wystarcza_do_otwarcia_okna(
    maszyna, monkeypatch, zmienna,
):
    monkeypatch.delenv("DISPLAY")
    monkeypatch.setenv(zmienna, "ekran-0")
    katalog = _katalog(maszyna)
    maszyna.wybiera("zenity", katalog)

    _wynik(await _wybierz(), "wybrano", str(katalog))


@pytest.mark.parametrize(("platforma", "program"), [("linux", "zenity"), ("darwin", "osascript")])
async def test_brak_programu_okna_to_czytelny_blad_a_nie_anulowanie_ani_brak_sesji(
    maszyna, monkeypatch, platforma, program,
):
    monkeypatch.setattr(sys, "platform", platforma)

    odp = await _wybierz()

    _blad(odp, "brak_programu")
    assert program in odp["blad"]


async def test_nieobslugiwana_platforma_to_blad_i_zaden_program_nie_startuje(maszyna, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    for program in ("zenity", "kdialog", "osascript"):
        maszyna.wybiera(program, _katalog(maszyna, program))

    _blad(await _wybierz(), "nieobslugiwana_platforma")

    assert maszyna.wywolania() == []


async def test_program_okna_ktorego_nie_da_sie_uruchomic_to_blad(maszyna):
    plik = maszyna.bin / "zenity"
    plik.write_text("#!/nie/ma/interpretera\n", encoding="utf-8")
    plik.chmod(0o755)

    _blad(await _wybierz())


async def test_sciezka_ktora_nie_jest_tekstem_utf8_to_blad(maszyna):
    maszyna.atrapa("zenity", "printf '/kat\\377\\376\\n'")

    _blad(await _wybierz())


async def test_token_runnera_nie_trafia_do_srodowiska_programu_okna(maszyna):
    zapis = maszyna.baza / "srodowisko"
    maszyna.atrapa("zenity", f"/usr/bin/env > '{zapis}'\nexit 1")

    await _wybierz()

    srodowisko = zapis.read_text()
    assert "DISPLAY=:99" in srodowisko
    assert "COCKPIT_RUNNER_TOKEN" not in srodowisko
    assert SEKRET not in srodowisko


async def test_program_okna_nie_czyta_wejscia_runnera(maszyna):
    zapis = maszyna.baza / "wejscie"
    maszyna.atrapa("zenity", f"/bin/readlink /proc/$$/fd/0 > '{zapis}'\nexit 1")
    czytanie, pisanie = os.pipe()
    poprzednie = os.dup(0)
    os.dup2(czytanie, 0)
    try:
        await _wybierz()
    finally:
        os.dup2(poprzednie, 0)
        for fd in (poprzednie, czytanie, pisanie):
            os.close(fd)

    assert zapis.read_text().strip() == "/dev/null"


async def test_komunikat_okna_w_obcym_kodowaniu_nie_psuje_anulowania(maszyna):
    maszyna.atrapa("zenity", "printf '\\377' >&2\nexit 1")

    _wynik(await _wybierz(), "anulowano")


async def test_bez_limitu_w_zapytaniu_okno_zamyka_sie_po_domyslnym_limicie_okna(
    maszyna, monkeypatch,
):
    monkeypatch.setattr(wybor_katalogu, "DOMYSLNY_LIMIT_OKNA_S", 1)
    monkeypatch.setattr(operacje, "LIMIT_SONDY_S", 60)   # inny limit domyslny przekroczylby czas testu
    maszyna.wisi()

    _wynik(await _wybierz(), "przekroczony_czas")


# --- zakres ---------------------------------------------------------------------------------------


async def test_katalog_spoza_zakresu_runnera_jest_odrzucony_bez_ujawniania_sciezki(maszyna):
    maszyna.wybiera("zenity", maszyna.obcy)

    odp = await _wybierz()

    assert (odp["ok"], odp["kod"]) == (False, "poza_zakresem"), odp
    assert str(maszyna.obcy) not in json.dumps(odp)


async def test_dowiazanie_z_zakresu_na_zewnatrz_jest_odrzucone(maszyna):
    furtka = maszyna.korzen / "furtka"
    furtka.symlink_to(maszyna.obcy, target_is_directory=True)
    maszyna.wybiera("zenity", furtka)

    assert (await _wybierz())["kod"] == "poza_zakresem"


async def test_wybrany_plik_zamiast_katalogu_to_blad(maszyna):
    plik = maszyna.korzen / "plik.txt"
    plik.write_text("x", encoding="utf-8")
    maszyna.wybiera("zenity", plik)

    assert (await _wybierz())["kod"] == "nie_katalog"


async def test_wybrany_katalog_ktory_nie_istnieje_to_blad(maszyna):
    maszyna.wybiera("zenity", maszyna.korzen / "nie-ma")

    assert (await _wybierz())["kod"] == "nie_istnieje"


# --- limit czasu, anulowanie, jedno okno naraz ----------------------------------------------------


@pytest.mark.parametrize("limit", [0, -1, "5", True, None, float("inf"), float("nan"), 10**400],
                         ids=["zero", "ujemny", "napis", "logiczny", "null", "nieskonczony",
                              "nie_liczba", "za_duzy"])
async def test_niepoprawny_limit_okna_to_zle_dane_i_okno_sie_nie_otwiera(maszyna, limit):
    maszyna.wisi()

    odp = await _wybierz(limit_s=limit)

    assert (odp["ok"], odp["kod"]) == (False, "zle_dane"), odp
    assert maszyna.wywolania() == []


async def test_wiszace_okno_jest_zamykane_po_limicie_razem_z_procesami_potomnymi(maszyna):
    maszyna.wisi()

    _wynik(await _wybierz(limit_s=1), "przekroczony_czas")

    assert len(maszyna.procesy()) == 2
    await maszyna.wszystko_zamkniete()


async def test_potomek_ktory_uciekl_z_grupy_nie_zawiesza_zamykania_okna(maszyna):
    maszyna.atrapa(
        "zenity",
        f"/usr/bin/setsid /bin/sleep 30 &\necho $! >> '{maszyna._potomki}'\n/bin/sleep 30")

    _wynik(await _wybierz(limit_s=1), "przekroczony_czas")


async def test_anulowanie_zapytania_zamyka_okno_i_zwalnia_miejsce_na_nastepne(maszyna):
    maszyna.wisi()
    async with zadanie_tla(_wybierz(limit_s=60), "okno") as zadanie:
        procesy = await maszyna.okno_otwarte()
        zadanie.cancel()
        with pytest.raises(asyncio.CancelledError):
            await czekaj(zadanie, 10, "anulowane okno")

    await maszyna.wszystko_zamkniete()
    assert len(procesy) == 2
    maszyna.konczy("zenity", 1)
    _wynik(await _wybierz(), "anulowano")


async def test_drugie_zadanie_przy_otwartym_oknie_dostaje_od_razu_blad_i_nie_otwiera_drugiego(
    maszyna,
):
    maszyna.wisi()
    async with zadanie_tla(_wybierz(limit_s=60), "okno") as pierwsze:
        await maszyna.okno_otwarte()

        drugie = await czekaj(_wybierz(limit_s=60), 3, "drugie zadanie")

        _blad(drugie, "zajete")
        assert drugie["blad"] == ZAJETE
        assert not pierwsze.done()
        assert len(maszyna.wywolania()) == 1


async def test_dwa_rownoczesne_zadania_otwieraja_jedno_okno(maszyna):
    maszyna.wisi()

    wyniki = await czekaj(
        asyncio.gather(_wybierz(limit_s=1), _wybierz(limit_s=1)), LIMIT_TESTU_S, "dwa zadania")

    assert sorted(o["ok"] for o in wyniki) == [False, True], wyniki
    assert [o["blad"] for o in wyniki if not o["ok"]] == [ZAJETE]
    assert len(maszyna.wywolania()) == 1


@pytest.mark.parametrize("pierwsze", [
    "exit 1", "exit 7", "exit 0", "printf '/kat\\377\\n'", "echo /etc", "exec /bin/sleep 30",
], ids=["anulowanie", "nieznany_kod", "pusta_sciezka", "zle_kodowanie", "poza_zakresem", "limit"])
async def test_po_zakonczeniu_okna_w_dowolny_sposob_mozna_otworzyc_nastepne(maszyna, pierwsze):
    maszyna.atrapa("zenity", pierwsze)
    await _wybierz(limit_s=1)
    katalog = _katalog(maszyna)
    maszyna.wybiera("zenity", katalog)

    _wynik(await _wybierz(), "wybrano", str(katalog))


async def test_po_nieudanym_starcie_programu_mozna_otworzyc_nastepne_okno(maszyna):
    (maszyna.bin / "zenity").write_text("#!/nie/ma/interpretera\n", encoding="utf-8")
    (maszyna.bin / "zenity").chmod(0o755)
    _blad(await _wybierz())
    maszyna.konczy("zenity", 1)

    _wynik(await _wybierz(), "anulowano")


# =================================================================================================
# 2. Klient runnera: wiszace okno nie wstrzymuje heartbeatu ani innych zapytan
# =================================================================================================


class _Kokpit:
    """Kokpit dla prawdziwego klienta runnera: strumien polecen z kolejki, zapis heartbeatow
    i odpowiedzi."""

    def __init__(self) -> None:
        self.polecenia: asyncio.Queue = asyncio.Queue()
        self.odpowiedzi: asyncio.Queue = asyncio.Queue()
        self.heartbeaty = 0

    async def __call__(self, zadanie: httpx.Request) -> httpx.Response:
        sciezka = zadanie.url.path
        if sciezka == "/api/runners/register":
            return httpx.Response(200, json={"runner_id": "r-1", "heartbeat_co_s": 1})
        if sciezka == "/api/runners/heartbeat":
            self.heartbeaty += 1
            return httpx.Response(200, json={"status": "ok"})
        if sciezka == "/api/runners/stream":
            return httpx.Response(200, content=self._strumien())
        if sciezka == "/api/runners/odpowiedzi":
            self.odpowiedzi.put_nowait(json.loads(zadanie.content))
        return httpx.Response(204)

    async def _strumien(self):
        while (polecenie := await czekaj(self.polecenia.get(), LIMIT_TESTU_S, "polecenie")) is not None:
            yield f"data: {json.dumps(polecenie)}\n\n".encode()

    def wyslij(self, typ: str, req_id: str, **dane) -> None:
        self.polecenia.put_nowait(
            {"type": typ, "req_id": req_id, "nadano_o": time.time(), "wazne_s": 30, **dane})

    async def odpowiedz(self) -> dict:
        return await czekaj(self.odpowiedzi.get(), LIMIT_TESTU_S, "odpowiedz runnera")


def _runner(kokpit: _Kokpit, tmp_path: Path) -> Runner:
    return Runner("http://kokpit", "token", transport=httpx.MockTransport(kokpit),
                  bufor=Bufor(tmp_path / "bufor"))


async def test_przy_wiszacym_oknie_runner_wysyla_heartbeat_i_obsluguje_inne_zapytania(
    maszyna, tmp_path,
):
    maszyna.wisi()
    kokpit = _Kokpit()
    async with zadanie_tla(_runner(kokpit, tmp_path)._nasluchuj(), "nasluch"):
        kokpit.wyslij("wybierz_katalog", "okno", limit_s=4)
        procesy = await maszyna.okno_otwarte()
        przed = kokpit.heartbeaty

        kokpit.wyslij("ping", "ping")

        assert (await kokpit.odpowiedz())["req_id"] == "ping"
        await czekaj_na_warunek(lambda: kokpit.heartbeaty > przed, 3, "heartbeat przy oknie")
        assert all(_zyje(p) for p in procesy)   # okno nadal otwarte
        odp = await kokpit.odpowiedz()
        assert (odp["req_id"], odp["wynik"]) == (
            "okno", {"wynik": "przekroczony_czas", "sciezka": None})
        await maszyna.wszystko_zamkniete()


async def test_zerwanie_polaczenia_z_kokpitem_zamyka_otwarte_okno(maszyna, tmp_path):
    maszyna.wisi()
    kokpit = _Kokpit()
    async with zadanie_tla(_runner(kokpit, tmp_path)._nasluchuj(), "nasluch") as nasluch:
        kokpit.wyslij("wybierz_katalog", "okno", limit_s=60)
        await maszyna.okno_otwarte()

        kokpit.polecenia.put_nowait(None)

        with pytest.raises(StrumienZamkniety):
            await czekaj(asyncio.shield(nasluch), 10, "koniec nasluchu")
        await maszyna.wszystko_zamkniete()


# =================================================================================================
# 3. Kokpit: ustawienie, szyna i trasa
# =================================================================================================


def test_limit_okna_wyboru_to_domyslnie_dwie_minuty():
    assert Settings(_env_file=None).runner_wybor_katalogu_timeout_s == 120


@pytest.mark.parametrize("wartosc", [0, -1])
def test_limit_okna_wyboru_musi_byc_dodatni(wartosc):
    with pytest.raises(ValidationError) as e:
        Settings(_env_file=None, runner_wybor_katalogu_timeout_s=wartosc)

    assert [(b["loc"], b["type"]) for b in e.value.errors()] == [
        (("runner_wybor_katalogu_timeout_s",), "greater_than")]


@pytest.mark.parametrize(("czekanie", "waznosc"), [(100.0, 5), (2.0, 2.0)],
                         ids=["dlugie_czekanie", "krotkie_czekanie"])
async def test_runner_nie_wykona_zapytania_doreczonego_pozniej_niz_zwykly_limit(
    monkeypatch, czekanie, waznosc,
):
    monkeypatch.setattr(settings, "runner_zapytanie_timeout_s", 5)
    runner_id = f"waznosc-{czekanie}"
    async with zadanie_tla(bus.zapytaj(runner_id, "ping", {}, czekanie), "zapytanie") as zadanie:
        polecenie = await czekaj(bus.runner_queue(runner_id).get(), 5, "polecenie")

        assert polecenie["wazne_s"] == waznosc
        bus.odpowiedz(runner_id, polecenie["req_id"], {"ok": True})
        await czekaj(asyncio.shield(zadanie), 5, "odpowiedz")


async def test_kokpit_czeka_na_odpowiedz_dluzej_niz_trwa_waznosc_doreczenia(monkeypatch):
    monkeypatch.setattr(settings, "runner_zapytanie_timeout_s", 0.05)
    async with zadanie_tla(bus.zapytaj("dlugie", "ping", {}, 10), "zapytanie") as zadanie:
        polecenie = await czekaj(bus.runner_queue("dlugie").get(), 5, "polecenie")
        await asyncio.sleep(0.3)

        assert bus.odpowiedz("dlugie", polecenie["req_id"], {"ok": True}) is True
        assert await czekaj(asyncio.shield(zadanie), 5, "odpowiedz") == {"ok": True}


class _Wysylka:
    """Podstawka `bus.zapytaj`: zapisuje zapytania i czas czekania kokpitu."""

    def __init__(self) -> None:
        self.wywolania: list[tuple] = []
        self.odpowiedz: object = {"ok": True, "wynik": {"wynik": "anulowano", "sciezka": None}}
        self.wyjatek: Exception | None = None
        self.przy_wywolaniu = lambda: None

    async def __call__(self, runner_id, typ, dane, timeout_s):
        self.wywolania.append((runner_id, typ, dane, timeout_s))
        self.przy_wywolaniu()
        if self.wyjatek is not None:
            raise self.wyjatek
        return self.odpowiedz


@pytest.fixture
async def swiat(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'wybor.db'}")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_session, "engine", engine)
    monkeypatch.setattr(db_session, "SessionLocal", maker)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    _, tenant_b = await zaloz_wlasciciela(maker, "b@example.com", nazwa_zespolu="Piekarnia")
    wlasciciel_a, tenant_a = await zaloz_wlasciciela(
        maker, "a@example.com", nazwa_zespolu="Browarek")
    czlonek_a = await zaloz_czlonka(maker, tenant_a, RolaWZespole.member, "czl-a@example.com")
    runner_a = await zaloz_runnera(maker, tenant_a, "laptop-a", "token-a")
    runner_b = await zaloz_runnera(maker, tenant_b, "laptop-b", "token-b")
    wysylka = _Wysylka()
    monkeypatch.setattr(bus, "zapytaj", wysylka)
    for rid in (runner_a, runner_b):
        bus.mark_runner_connected(rid)
    klient = AsyncClient(transport=TransportASGIStrumieniujacy(app), base_url="http://127.0.0.1")
    await zaloguj_klienta(klient, maker, wlasciciel_a)
    yield SimpleNamespace(
        engine=engine, maker=maker, klient=klient, wysylka=wysylka, czlonek_a=czlonek_a,
        runner_a=runner_a, runner_b=runner_b)
    await klient.aclose()
    for rid in (runner_a, runner_b):
        while rid in bus.connected_runner_ids():
            bus.mark_runner_disconnected(rid)
        getattr(bus, "_rozlaczone", {}).pop(rid, None)
    await engine.dispose()


async def _popros(swiat, runner_id: str | None = None):
    return await czekaj(
        swiat.klient.post(TRASA, json={"runner_id": runner_id or swiat.runner_a}),
        LIMIT_TESTU_S, "trasa wyboru katalogu")


async def _liczba_projektow(swiat) -> int:
    async with swiat.maker() as s:
        return (await s.execute(select(func.count()).select_from(Project))).scalar_one()


def _przez_prawdziwego_runnera(monkeypatch) -> None:
    async def zapytaj(runner_id, typ, dane, timeout_s):
        return await operacje.wykonaj({"type": typ, "req_id": "r-1", **dane})

    monkeypatch.setattr(bus, "zapytaj", zapytaj)


async def test_wybrany_w_oknie_katalog_wraca_do_api_jako_sciezka_a_projekt_jeszcze_nie_powstaje(
    swiat, maszyna, monkeypatch,
):
    katalog = _katalog(maszyna)
    maszyna.wybiera("zenity", katalog)
    _przez_prawdziwego_runnera(monkeypatch)

    odp = await _popros(swiat)

    assert odp.status_code == 200, odp.text
    assert odp.json() == {"wynik": "wybrano", "sciezka": str(katalog)}
    assert await _liczba_projektow(swiat) == 0


async def test_anulowanie_okna_to_osobny_wynik_i_projekt_nie_powstaje(swiat, maszyna, monkeypatch):
    maszyna.konczy("zenity", 1)
    _przez_prawdziwego_runnera(monkeypatch)

    odp = await _popros(swiat)

    assert odp.status_code == 200, odp.text
    assert odp.json() == {"wynik": "anulowano", "sciezka": None}
    assert await _liczba_projektow(swiat) == 0


async def test_maszyna_bez_sesji_graficznej_daje_w_api_osobny_wynik(swiat, maszyna, monkeypatch):
    monkeypatch.delenv("DISPLAY")
    _przez_prawdziwego_runnera(monkeypatch)

    odp = await _popros(swiat)

    assert (odp.status_code, odp.json()) == (200, {"wynik": "brak_sesji", "sciezka": None})


async def test_katalog_spoza_zakresu_wybrany_w_oknie_daje_403_i_projekt_nie_powstaje(
    swiat, maszyna, monkeypatch,
):
    maszyna.wybiera("zenity", maszyna.obcy)
    _przez_prawdziwego_runnera(monkeypatch)

    odp = await _popros(swiat)

    assert odp.status_code == 403, odp.text
    assert str(maszyna.obcy) not in odp.text
    assert await _liczba_projektow(swiat) == 0


@pytest.mark.parametrize("wynik", ["anulowano", "brak_sesji", "przekroczony_czas"])
async def test_wynik_bez_wyboru_przechodzi_przez_api_bez_sciezki(swiat, wynik):
    swiat.wysylka.odpowiedz = {"ok": True, "wynik": {"wynik": wynik, "sciezka": None}}

    odp = await _popros(swiat)

    assert (odp.status_code, odp.json()) == (200, {"wynik": wynik, "sciezka": None})
    assert await _liczba_projektow(swiat) == 0


async def test_kokpit_daje_runnerowi_limit_okna_i_czeka_dluzej_o_zwykly_limit_i_zapas(
    swiat, monkeypatch,
):
    monkeypatch.setattr(settings, "runner_zapytanie_timeout_s", 7)
    monkeypatch.setattr(settings, "runner_wybor_katalogu_timeout_s", 33)

    await _popros(swiat)

    assert swiat.wysylka.wywolania == [
        (swiat.runner_a, "wybierz_katalog", {"limit_s": 33}, 7 + 33 + 10)]


async def test_dlugi_limit_okna_nie_wydluza_czekania_na_inne_zapytania(swiat, monkeypatch):
    monkeypatch.setattr(settings, "runner_zapytanie_timeout_s", 7)
    swiat.wysylka.odpowiedz = {"ok": True, "wynik": {"sciezka": "/r/a", "nazwa": "a", "stack": []}}

    await swiat.klient.post("/api/projects", json={"runner_id": swiat.runner_a, "path": "/r/a"})

    assert [w[3] for w in swiat.wysylka.wywolania] == [7]


async def test_na_czas_otwartego_okna_kokpit_nie_trzyma_polaczenia_z_baza(swiat):
    zajete = 0

    def wydane(*_):
        nonlocal zajete
        zajete += 1

    def oddane(*_):
        nonlocal zajete
        zajete -= 1

    pula = swiat.engine.sync_engine.pool
    event.listen(pula, "checkout", wydane)
    event.listen(pula, "checkin", oddane)
    w_trakcie: list[int] = []
    swiat.wysylka.przy_wywolaniu = lambda: w_trakcie.append(zajete)

    await _popros(swiat)

    assert w_trakcie == [0]


ZLE_ODPOWIEDZI = {
    "brak_wyniku": None,
    "lista": [],
    "napis": "wybrano",
    "pusty_slownik": {},
    "brak_sciezki": {"wynik": "wybrano"},
    "brak_klucza_sciezki_przy_anulowaniu": {"wynik": "anulowano"},
    "wybrano_bez_sciezki": {"wynik": "wybrano", "sciezka": None},
    "wybrano_z_pusta_sciezka": {"wynik": "wybrano", "sciezka": ""},
    "wybrano_z_liczba": {"wynik": "wybrano", "sciezka": 5},
    "anulowano_ze_sciezka": {"wynik": "anulowano", "sciezka": "/a"},
    "anulowano_z_pusta_sciezka": {"wynik": "anulowano", "sciezka": ""},
    "brak_sesji_ze_sciezka": {"wynik": "brak_sesji", "sciezka": "/a"},
    "limit_ze_sciezka": {"wynik": "przekroczony_czas", "sciezka": "/a"},
    "nieznany_wynik": {"wynik": "inne", "sciezka": None},
    "wynik_lista": {"wynik": ["wybrano"], "sciezka": "/a"},
}


@pytest.mark.parametrize("wynik", ZLE_ODPOWIEDZI.values(), ids=ZLE_ODPOWIEDZI.keys())
async def test_odpowiedz_runnera_spoza_uzgodnionego_ksztaltu_to_409(swiat, wynik):
    swiat.wysylka.odpowiedz = {"ok": True, "wynik": wynik}

    odp = await _popros(swiat)

    assert odp.status_code == 409, odp.text
    assert isinstance(odp.json()["detail"], str)


async def test_odmowa_drugiego_okna_przez_runnera_to_409_z_jego_komunikatem(swiat):
    swiat.wysylka.odpowiedz = {"ok": False, "blad": ZAJETE, "kod": "zajete"}

    odp = await _popros(swiat)

    assert (odp.status_code, odp.json()) == (409, {"detail": ZAJETE})


async def test_brak_odpowiedzi_runnera_na_prosbe_o_okno_to_409(swiat):
    swiat.wysylka.wyjatek = TimeoutError()

    assert (await _popros(swiat)).status_code == 409


async def test_czlonek_zespolu_moze_otworzyc_okno_wyboru(swiat):
    await zaloguj_klienta(swiat.klient, swiat.maker, swiat.czlonek_a)

    assert (await _popros(swiat)).status_code == 200


@pytest.mark.parametrize("ktory", ["cudzy", "nieistniejacy"])
async def test_runner_spoza_zespolu_daje_404_i_okno_sie_nie_otwiera(swiat, ktory):
    runner_id = swiat.runner_b if ktory == "cudzy" else "nie-ma-takiego"

    odp = await _popros(swiat, runner_id)

    assert (odp.status_code, odp.json()) == (404, {"detail": "runner nie istnieje"})
    assert swiat.wysylka.wywolania == []


async def test_runner_offline_daje_409_i_nikt_nie_jest_pytany(swiat):
    bus.mark_runner_disconnected(swiat.runner_a)

    odp = await _popros(swiat)

    assert odp.status_code == 409
    assert "runner offline" in odp.json()["detail"]
    assert swiat.wysylka.wywolania == []


@pytest.mark.parametrize("cialo", [{}, {"runner_id": ""}, {"runner_id": "r" * 37}],
                         ids=["brak_pola", "puste", "za_dlugie"])
async def test_prosba_o_okno_bez_poprawnego_identyfikatora_runnera_to_422(swiat, cialo):
    odp = await swiat.klient.post(TRASA, json=cialo)

    assert odp.status_code == 422
    assert swiat.wysylka.wywolania == []


async def test_identyfikator_runnera_o_dlugosci_kolumny_przechodzi_walidacje(swiat):
    odp = await _popros(swiat, "r" * 36)

    assert odp.status_code == 404
    assert odp.json() == {"detail": "runner nie istnieje"}
