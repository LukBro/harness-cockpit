"""Maskowanie sekretow w logach runnera i kokpitu (HAR-86, BRO-98).

Kazdy rekord `logging` przechodzi przez filtr, ktory zamienia znane sekrety na
prefiks + gwiazdki. Zapis idzie przez wlasny handler `StringIO` (nie caplog:
handler caplog pojawia sie po instalacji maskowania).
"""
from __future__ import annotations

import io
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from procesy import uruchom_proces_sync, zakoncz_proces_sync

import cockpit.__main__ as kokpit_main
import runner.__main__ as runner_main
from runner import secrets
from runner.maskowanie import (
    _FILTR,
    _LOGGERY_MASKOWANE,
    _SEKRETY,
    FiltrSekretow,
    maskuj_komende,
    zainstaluj_maskowanie,
    zarejestruj_sekret,
)
from runner.secrets import get_token, mask

TOKEN = "rnr_" + "a1b2c3d4" * 4
KORZEN = Path(__file__).resolve().parent.parent
WZORZEC_ZMIENNEJ = re.compile(r"COCKPIT_.*_TOKEN")


def _wszystkie_loggery() -> list[logging.Logger]:
    return [logging.getLogger(), *(logging.getLogger(n) for n in _LOGGERY_MASKOWANE)]


def _zdejmij_filtry() -> None:
    for logger in _wszystkie_loggery():
        for obiekt in (logger, *logger.handlers):
            for f in [f for f in obiekt.filters if isinstance(f, FiltrSekretow)]:
                obiekt.removeFilter(f)
    if logging.lastResort is not None:
        for f in [f for f in logging.lastResort.filters if isinstance(f, FiltrSekretow)]:
            logging.lastResort.removeFilter(f)


@pytest.fixture(autouse=True)
def czysty_stan_sekretow(monkeypatch):
    """Stan globalny (rejestr, filtry loggerow, zmienne srodowiska) nie przecieka miedzy testami."""
    for nazwa in list(os.environ):
        if WZORZEC_ZMIENNEJ.fullmatch(nazwa):
            monkeypatch.delenv(nazwa, raising=False)
    _SEKRETY.clear()
    _zdejmij_filtry()
    yield
    _SEKRETY.clear()
    _zdejmij_filtry()


class Zapis:
    """Prywatny logger z handlerem StringIO i wlasnym filtrem (bez instalacji globalnej)."""

    def __init__(self, nazwa: str, filtr: logging.Filter | None) -> None:
        self.bufor = io.StringIO()
        self.handler = logging.StreamHandler(self.bufor)
        self.handler.setFormatter(logging.Formatter("%(message)s"))
        if filtr is not None:
            self.handler.addFilter(filtr)
        self.logger = logging.getLogger(nazwa)
        self.logger.propagate = False
        self.logger.setLevel(logging.DEBUG)
        self.logger.addHandler(self.handler)

    @property
    def tekst(self) -> str:
        return self.bufor.getvalue()

    def zamknij(self) -> None:
        self.logger.removeHandler(self.handler)


@pytest.fixture
def zapis():
    otwarte: list[Zapis] = []

    def utworz(filtr: logging.Filter | None = None) -> Zapis:
        z = Zapis(f"test.sekrety.{len(otwarte)}", FiltrSekretow() if filtr is None else filtr)
        otwarte.append(z)
        return z

    yield utworz
    for z in otwarte:
        z.zamknij()


# --- trzy drogi maskowania ---------------------------------------------------


def test_zarejestrowany_token_w_tresci_logu_jest_zamaskowany(zapis):
    z = zapis()
    zarejestruj_sekret(TOKEN)
    z.logger.warning("polaczono z tokenem " + TOKEN)
    assert mask(TOKEN) in z.tekst
    assert TOKEN not in z.tekst


def test_zarejestrowany_token_w_argumentach_logu_jest_zamaskowany(zapis):
    z = zapis()
    zarejestruj_sekret(TOKEN)
    z.logger.warning("token %s", TOKEN)
    assert z.tekst.strip() == "token " + mask(TOKEN)


def test_zarejestrowany_token_w_argumentach_slownikowych_jest_zamaskowany(zapis):
    z = zapis()
    zarejestruj_sekret(TOKEN)
    z.logger.warning("token %(t)s", {"t": TOKEN})
    assert z.tekst.strip() == "token " + mask(TOKEN)


def test_naglowek_bearer_z_niezarejestrowanym_tokenem_jest_zamaskowany(zapis):
    z = zapis()
    z.logger.warning("Authorization: Bearer " + TOKEN)
    assert z.tekst.strip() == "Authorization: Bearer " + mask(TOKEN)


def test_naglowek_bearer_z_tokenem_z_kropkami_i_myslnikiem_jest_zamaskowany_w_calosci(zapis):
    z = zapis()
    jwt = "eyJhbGciOi.eyJzdWIiOi-abc.sig_123"
    z.logger.warning("Authorization: Bearer " + jwt)
    assert z.tekst.strip() == "Authorization: Bearer " + mask(jwt)


def test_naglowek_bearer_z_kilkoma_spacjami_jest_zamaskowany(zapis):
    z = zapis()
    z.logger.warning("Authorization: Bearer  \t" + TOKEN)
    assert TOKEN not in z.tekst
    assert mask(TOKEN) in z.tekst


def test_krotki_token_w_naglowku_bearer_jest_zastapiony_samymi_gwiazdkami(zapis):
    z = zapis()
    z.logger.warning("Authorization: Bearer abc12345")
    assert z.tekst.strip() == "Authorization: Bearer ********"


def test_naglowek_bearer_przekazany_w_argumentach_jest_zamaskowany(zapis):
    z = zapis()
    z.logger.warning("naglowek %s", "Authorization: Bearer " + TOKEN)
    assert z.tekst.strip() == "naglowek Authorization: Bearer " + mask(TOKEN)


def test_zwykly_tekst_bez_sekretu_przechodzi_bez_zmian(zapis):
    z = zapis()
    z.logger.warning("run %s zakonczony", "r-1")
    assert z.tekst.strip() == "run r-1 zakonczony"


# --- zmienne srodowiska COCKPIT_*_TOKEN --------------------------------------


def test_token_ze_zmiennej_runnera_jest_maskowany_bez_rejestracji(zapis, monkeypatch):
    z = zapis()
    monkeypatch.setenv("COCKPIT_RUNNER_TOKEN", TOKEN)
    z.logger.warning("token " + TOKEN)
    assert z.tekst.strip() == "token " + mask(TOKEN)


def test_token_z_innej_zmiennej_cockpit_token_jest_maskowany(zapis, monkeypatch):
    z = zapis()
    monkeypatch.setenv("COCKPIT_JIRA_TOKEN", TOKEN)
    z.logger.warning("token " + TOKEN)
    assert z.tekst.strip() == "token " + mask(TOKEN)


def test_zmienna_spoza_wzorca_token_nie_jest_maskowana(zapis, monkeypatch):
    z = zapis()
    adres = "http://kokpit.example.invalid:8765/dlugi/adres"
    monkeypatch.setenv("COCKPIT_URL", adres)
    z.logger.warning("laczenie z " + adres)
    assert adres in z.tekst


def test_zmienna_z_sufiksem_token_bez_prefiksu_cockpit_nie_jest_maskowana(zapis, monkeypatch):
    z = zapis()
    wartosc = "obca_wartosc_" + "z9y8x7w6" * 3
    monkeypatch.setenv("INNY_SERWIS_TOKEN", wartosc)
    z.logger.warning("wartosc " + wartosc)
    assert z.tekst.strip() == "wartosc " + wartosc


def test_zmienna_cockpit_token_z_pustym_srodkiem_nazwy_jest_maskowana(zapis, monkeypatch):
    z = zapis()
    monkeypatch.setenv("COCKPIT__TOKEN", TOKEN)
    z.logger.warning("token " + TOKEN)
    assert z.tekst.strip() == "token " + mask(TOKEN)


def test_zmienna_ustawiona_po_utworzeniu_filtra_tez_jest_maskowana(zapis, monkeypatch):
    z = zapis()                 # filtr istnieje, zmiennej jeszcze nie ma
    z.logger.warning("pierwszy wpis")
    monkeypatch.setenv("COCKPIT_RUNNER_TOKEN", TOKEN)
    z.logger.warning("token " + TOKEN)
    assert "token " + mask(TOKEN) in z.tekst
    assert TOKEN not in z.tekst


# --- zachowanie filtra --------------------------------------------------------


def test_argument_niebedacy_napisem_nie_psuje_formatowania_logu(zapis):
    z = zapis()
    zarejestruj_sekret(TOKEN)
    z.logger.warning("licznik %d token %s", 7, TOKEN)
    assert z.tekst.strip() == "licznik 7 token " + mask(TOKEN)


def test_filtr_nie_odrzuca_rekordu_i_zwraca_prawde():
    zarejestruj_sekret(TOKEN)
    rekord = logging.makeLogRecord({"msg": "token " + TOKEN, "args": ()})
    assert FiltrSekretow().filter(rekord) is True


def test_filtr_nie_odrzuca_rekordu_bez_sekretu(zapis):
    z = zapis()
    z.logger.warning("zwykly wpis")
    assert z.tekst.strip() == "zwykly wpis"


def test_pusta_zmienna_tokenu_w_srodowisku_nie_zmienia_tekstu_logu(zapis, monkeypatch):
    z = zapis()
    monkeypatch.setenv("COCKPIT_RUNNER_TOKEN", "")
    z.logger.warning("zwykly komunikat")
    assert z.tekst.strip() == "zwykly komunikat"


def test_tresc_logu_niebedaca_napisem_przechodzi_bez_zmian_i_bez_wyjatku(zapis):
    z = zapis()
    zarejestruj_sekret(TOKEN)
    z.logger.warning(123)
    z.logger.error(ValueError("x"))
    assert z.tekst.splitlines() == ["123", "x"]


def test_dluzszy_sekret_zawierajacy_krotszy_jest_maskowany_w_calosci(zapis):
    z = zapis()
    krotki = "rnr_" + "abcd1234" * 2
    dlugi = krotki + "XYZ123"
    zarejestruj_sekret(krotki)
    zarejestruj_sekret(dlugi)
    z.logger.warning("token " + dlugi)
    assert "XYZ123" not in z.tekst
    assert z.tekst.strip() == "token " + mask(dlugi)


def test_dluzszy_sekret_maskowany_w_calosci_takze_gdy_jest_alfabetycznie_przed_krotszym(zapis):
    z = zapis()
    krotki = "zz_sekret_krotki_1"
    dlugi = "AA_" + krotki          # zawiera krotki, ale alfabetycznie jest przed nim
    zarejestruj_sekret(krotki)
    zarejestruj_sekret(dlugi)
    z.logger.warning("token " + dlugi)
    assert z.tekst.strip() == "token " + mask(dlugi)
    assert "AA_" + mask(krotki) not in z.tekst


def test_rejestracja_pustego_sekretu_nie_zmienia_tekstu_logu(zapis):
    z = zapis()
    zarejestruj_sekret("")
    z.logger.warning("zwykly wpis o runie")
    assert z.tekst.strip() == "zwykly wpis o runie"


# --- get_token rejestruje sekret ----------------------------------------------


def test_token_odczytany_ze_zmiennej_jest_maskowany_nawet_po_jej_usunieciu(zapis, monkeypatch):
    z = zapis()
    monkeypatch.setenv("COCKPIT_RUNNER_TOKEN", TOKEN)
    assert get_token("runner") == TOKEN
    monkeypatch.delenv("COCKPIT_RUNNER_TOKEN")
    z.logger.warning("token " + TOKEN)
    assert z.tekst.strip() == "token " + mask(TOKEN)


def test_token_odczytany_z_pliku_jest_zwrocony_bez_zmian_i_maskowany(zapis, monkeypatch, tmp_path):
    z = zapis()
    plik = tmp_path / "credentials.json"
    plik.write_text('{"runner": "%s"}' % TOKEN)
    monkeypatch.setattr(secrets, "CONFIG", plik)
    assert get_token("runner") == TOKEN
    z.logger.warning("token " + TOKEN)
    assert z.tekst.strip() == "token " + mask(TOKEN)


def test_brak_tokenu_nie_dodaje_niczego_do_rejestru_sekretow(monkeypatch, tmp_path):
    monkeypatch.setattr(secrets, "CONFIG", tmp_path / "nie-ma-pliku.json")
    assert get_token("runner") is None
    assert _SEKRETY == set()


# --- instalacja maskowania ----------------------------------------------------


def test_filtr_sekretow_jest_filtrem_biblioteki_logowania():
    assert isinstance(_FILTR, logging.Filter)


def test_lista_maskowanych_loggerow_to_uvicorn_i_httpx():
    assert _LOGGERY_MASKOWANE == ("uvicorn", "uvicorn.error", "uvicorn.access", "httpx")


def test_po_instalacji_log_z_loggera_potomnego_korzenia_jest_zamaskowany():
    bufor = io.StringIO()
    handler = logging.StreamHandler(bufor)
    handler.setFormatter(logging.Formatter("%(message)s"))
    korzen = logging.getLogger()
    korzen.addHandler(handler)           # handler istnieje PRZED instalacja
    try:
        zarejestruj_sekret(TOKEN)
        zainstaluj_maskowanie()
        logging.getLogger("cockpit.cos").warning("token " + TOKEN)
    finally:
        korzen.removeHandler(handler)
    assert bufor.getvalue().strip() == "token " + mask(TOKEN)


def test_po_instalacji_filtr_jest_na_ostatecznym_handlerze_logowania():
    zainstaluj_maskowanie()
    assert _FILTR in logging.lastResort.filters


def test_korzen_bez_handlerow_wypisuje_log_potomnego_z_zamaskowanym_tokenem(monkeypatch, capsys):
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    zarejestruj_sekret(TOKEN)
    zainstaluj_maskowanie()
    logging.getLogger("cockpit.api.bledy").error("token %s", TOKEN)
    wypisane = capsys.readouterr().err
    assert "token " + mask(TOKEN) in wypisane
    assert TOKEN not in wypisane


def test_po_instalacji_filtr_jest_na_loggerze_korzenia():
    zainstaluj_maskowanie()
    assert _FILTR in logging.getLogger().filters


@pytest.mark.parametrize("nazwa", ["uvicorn", "uvicorn.error", "uvicorn.access", "httpx"])
def test_po_instalacji_filtr_jest_na_loggerze_serwera_i_klienta_http(nazwa):
    zainstaluj_maskowanie()
    assert _FILTR in logging.getLogger(nazwa).filters


@pytest.mark.parametrize("nazwa", ["uvicorn", "uvicorn.error", "uvicorn.access", "httpx"])
def test_po_instalacji_filtr_jest_na_handlerze_loggera_serwera_i_klienta_http(nazwa):
    logger = logging.getLogger(nazwa)
    handler = logging.StreamHandler(io.StringIO())
    logger.addHandler(handler)
    try:
        zainstaluj_maskowanie()
        assert _FILTR in handler.filters
    finally:
        logger.removeHandler(handler)


def test_po_instalacji_filtr_jest_na_handlerze_korzenia():
    handler = logging.StreamHandler(io.StringIO())
    korzen = logging.getLogger()
    korzen.addHandler(handler)
    try:
        zainstaluj_maskowanie()
        assert _FILTR in handler.filters
    finally:
        korzen.removeHandler(handler)


def test_dwukrotna_instalacja_nie_dubluje_filtra_na_loggerach():
    zainstaluj_maskowanie()
    zainstaluj_maskowanie()
    for logger in _wszystkie_loggery():
        liczba = sum(isinstance(f, FiltrSekretow) for f in logger.filters)
        assert liczba == 1, logger.name or "root"


def test_dwukrotna_instalacja_nie_dubluje_filtra_na_handlerze():
    handler = logging.StreamHandler(io.StringIO())
    korzen = logging.getLogger()
    korzen.addHandler(handler)
    try:
        zainstaluj_maskowanie()
        zainstaluj_maskowanie()
        assert sum(isinstance(f, FiltrSekretow) for f in handler.filters) == 1
    finally:
        korzen.removeHandler(handler)


# --- dictConfig uvicorna (w podprocesie: dictConfig zamyka globalnie handlery) ---


SKRYPT_DICTCONFIG = """
import copy, io, logging, logging.config, sys
sys.path.insert(0, "src")
import uvicorn.config
from runner import maskowanie
token = sys.argv[1]
maskowanie.zarejestruj_sekret(token)
maskowanie.zainstaluj_maskowanie()
logging.config.dictConfig(copy.deepcopy(uvicorn.config.LOGGING_CONFIG))
bufor = io.StringIO()
handler = logging.StreamHandler(bufor)
handler.setFormatter(logging.Formatter("%(message)s"))
logger = logging.getLogger("uvicorn.access")
logger.addHandler(handler)
logger.warning("token %s", token)
sys.stdout.write("WYNIK:" + bufor.getvalue())
"""


def test_maskowanie_przetrwa_konfiguracje_logowania_uvicorna():
    srodowisko = {k: v for k, v in os.environ.items() if not WZORZEC_ZMIENNEJ.fullmatch(k)}
    proc = uruchom_proces_sync(
        [sys.executable, "-c", SKRYPT_DICTCONFIG, TOKEN],
        cwd=KORZEN,
        env=srodowisko,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wyjscie, bledy = proc.communicate(timeout=60)
    finally:
        zakoncz_proces_sync(proc, nazwa="dictConfig uvicorna")
    assert proc.returncode == 0, bledy
    assert wyjscie.strip() == "WYNIK:token " + mask(TOKEN)


# --- start procesow -------------------------------------------------------------


def test_start_runnera_instaluje_maskowanie_logow_klienta_http(monkeypatch):
    monkeypatch.setattr(runner_main, "get_token", lambda n: None)
    with pytest.raises(SystemExit):
        runner_main.main()
    assert _FILTR in logging.getLogger("httpx").filters


def test_start_kokpitu_instaluje_maskowanie_logow_serwera(monkeypatch):
    monkeypatch.setattr(kokpit_main.uvicorn, "run", lambda *a, **k: None)
    kokpit_main.main([])
    assert _FILTR in logging.getLogger("uvicorn").filters


@pytest.mark.parametrize(
    "kolejnosc",
    [("runner.maskowanie", "runner.secrets"), ("runner.secrets", "runner.maskowanie")],
    ids=["maskowanie_pierwsze", "secrets_pierwsze"],
)
def test_moduly_sekretow_i_maskowania_importuja_sie_w_dowolnej_kolejnosci(kolejnosc):
    skrypt = "import sys; sys.path.insert(0, 'src'); " + "; ".join(f"import {m}" for m in kolejnosc)
    proc = uruchom_proces_sync(
        [sys.executable, "-c", skrypt],
        cwd=KORZEN,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _, bledy = proc.communicate(timeout=60)
    finally:
        zakoncz_proces_sync(proc, nazwa="import " + kolejnosc[0])
    assert proc.returncode == 0, bledy


def test_maskowanie_dziala_gdy_logging_nie_ma_handlera_ostatniej_szansy(monkeypatch):
    monkeypatch.setattr(logging, "lastResort", None)
    zainstaluj_maskowanie()
    assert _FILTR in logging.getLogger().filters


# --- HAR-219: maskowanie sekretow w komendzie zdarzenia ToolDenied -------------------------


@pytest.mark.parametrize(
    "nazwa",
    [
        pytest.param("GH_TOKEN", id="TOKEN"),
        pytest.param("MOJ_SECRET", id="SECRET"),
        pytest.param("DB_PASSWORD", id="PASSWORD"),
        pytest.param("DB_PASSWD", id="PASSWD"),
        pytest.param("API_KEY", id="KEY"),
        pytest.param("HTTP_AUTH", id="AUTH"),
    ],
)
def test_wartosc_przypisania_ze_zmienna_o_nazwie_sekretu_jest_zastapiona_gwiazdkami(nazwa):
    assert maskuj_komende(f"{nazwa}=sekret12345 ls -la") == f"{nazwa}=*** ls -la"


@pytest.mark.parametrize(
    "nazwa", ["gh_token", "Moj_Secret", "db_password", "db_passwd", "api_key", "http_auth"]
)
def test_nazwa_zmiennej_sekretu_jest_rozpoznawana_bez_rozroznienia_wielkosci_liter(nazwa):
    assert maskuj_komende(f"{nazwa}=sekret12345 ls") == f"{nazwa}=*** ls"


def test_nazwa_zawierajaca_czlon_sekretu_w_srodku_tez_maskuje_wartosc():
    assert maskuj_komende("MONKEY=banan ls") == "MONKEY=*** ls"


def test_kilka_przypisan_sekretow_w_jednej_komendzie_jest_zamaskowanych_kazde_osobno():
    wynik = maskuj_komende("GH_TOKEN=a1 DB_PASSWORD=b2 ls")

    assert wynik == "GH_TOKEN=*** DB_PASSWORD=*** ls"


def test_przypisanie_zmiennej_o_nazwie_niebedacej_sekretem_zostaje_bez_zmian():
    assert maskuj_komende("PATH=/usr/bin GH_TOKEN=x ls") == "PATH=/usr/bin GH_TOKEN=*** ls"


@pytest.mark.parametrize(
    "komenda,oczekiwana",
    [
        pytest.param("deploy --token abc123 -v", "deploy --token *** -v", id="token-spacja"),
        pytest.param("deploy --token=abc123 -v", "deploy --token=*** -v", id="token-rowna-sie"),
        pytest.param("deploy --password pw1 -v", "deploy --password *** -v", id="password-spacja"),
        pytest.param("deploy --password=pw1 -v", "deploy --password=*** -v", id="password-eq"),
        pytest.param("deploy --secret s3 -v", "deploy --secret *** -v", id="secret-spacja"),
        pytest.param("deploy --secret=s3 -v", "deploy --secret=*** -v", id="secret-rowna-sie"),
    ],
)
def test_wartosc_opcji_token_password_secret_jest_zastapiona_gwiazdkami(komenda, oczekiwana):
    assert maskuj_komende(komenda) == oczekiwana


def test_znany_sekret_z_rejestru_jest_zamaskowany_w_komendzie():
    zarejestruj_sekret(TOKEN)

    wynik = maskuj_komende("curl https://x/" + TOKEN + " -v")

    assert wynik == "curl https://x/" + mask(TOKEN) + " -v"


def test_naglowek_bearer_w_komendzie_jest_zamaskowany():
    assert maskuj_komende("echo Bearer abc12345 koniec") == "echo Bearer ******** koniec"


def test_zmienna_cockpit_token_ze_srodowiska_jest_zamaskowana_w_komendzie(monkeypatch):
    monkeypatch.setenv("COCKPIT_RUNNER_TOKEN", TOKEN)

    assert maskuj_komende("echo " + TOKEN) == "echo " + mask(TOKEN)


@pytest.mark.parametrize(
    "komenda",
    [
        "git status --short",
        "ls -la src",
        "echo git is great",
        "pytest -q --name x",
        "",
    ],
)
def test_komenda_bez_sekretu_zostaje_bez_zmian(komenda):
    assert maskuj_komende(komenda) == komenda


@pytest.mark.parametrize(
    "komenda,oczekiwana",
    [
        pytest.param('GH_TOKEN="ab cd" ls', "GH_TOKEN=*** ls", id="cudzyslow-ze-spacja"),
        pytest.param("GH_TOKEN='ab cd' ls", "GH_TOKEN=*** ls", id="apostrofy-ze-spacja"),
        pytest.param("MY_PASSWD='p q' ls", "MY_PASSWD=*** ls", id="apostrofy-passwd"),
        pytest.param('X_AUTH="a b" ls', "X_AUTH=*** ls", id="cudzyslow-auth"),
    ],
)
def test_wartosc_przypisania_sekretu_w_cudzyslowach_ze_spacja_jest_zamaskowana_cala(
    komenda, oczekiwana
):
    assert maskuj_komende(komenda) == oczekiwana


@pytest.mark.parametrize(
    "nazwa", ["API_KEY_ID", "GH_TOKEN_NEW", "DB_PASSWORD_FILE", "X_SECRET_2", "A_AUTH_B", "K_PASSWD_X"]
)
def test_nazwa_zmiennej_z_czlonem_sekretu_i_dalszym_ciagiem_tez_maskuje_wartosc(nazwa):
    assert maskuj_komende(f"{nazwa}=abc ls") == f"{nazwa}=*** ls"


@pytest.mark.parametrize(
    "komenda,oczekiwana",
    [
        pytest.param("deploy --token  abc123 -v", "deploy --token  *** -v", id="dwie-spacje"),
        pytest.param('deploy --token "a b" -v', "deploy --token *** -v", id="cudzyslow-ze-spacja"),
        pytest.param("deploy --token 'a b' -v", "deploy --token *** -v", id="apostrofy-ze-spacja"),
        pytest.param("deploy --TOKEN abc123 -v", "deploy --TOKEN *** -v", id="wielkie-litery"),
        pytest.param("deploy --Password pw1 -v", "deploy --Password *** -v", id="mieszane-litery"),
        pytest.param("deploy --SECRET s3 -v", "deploy --SECRET *** -v", id="secret-wielkimi"),
    ],
)
def test_wartosc_opcji_z_sekretem_po_spacji_jest_zamaskowana_niezaleznie_od_ksztaltu(
    komenda, oczekiwana
):
    assert maskuj_komende(komenda) == oczekiwana


@pytest.mark.parametrize(
    "komenda",
    [
        pytest.param("mytool --token='abc'def", id="apostrofy-sklejone-z-dalszymi-znakami"),
        pytest.param('mytool --token="abc"def', id="cudzyslow-sklejony-z-dalszymi-znakami"),
    ],
)
def test_opcja_z_wartoscia_po_rownasie_w_cudzyslowie_sklejona_z_reszta_tokenu_jest_zamaskowana_cala(
    komenda
):
    assert maskuj_komende(komenda) == "mytool --token=***"


@pytest.mark.parametrize("komenda", ["echo --token", "ls --tokens", "deploy --secretive x"])
def test_opcja_bez_wartosci_albo_o_innej_nazwie_nie_jest_zmieniana(komenda):
    assert maskuj_komende(komenda) == komenda


# HAR-239: powłoka skleja sąsiednie fragmenty w jeden token; maskujemy go do pierwszej spacji
# spoza cudzysłowu, inaczej reszta sekretu zostaje w logu.
@pytest.mark.parametrize(
    "komenda,oczekiwana",
    [
        pytest.param("X TOKEN='abc'def", "X TOKEN=***", id="apostrofy-potem-znaki"),
        pytest.param('X TOKEN="abc"def', "X TOKEN=***", id="cudzyslow-potem-znaki"),
        pytest.param("X TOKEN=ab'cd ef'gh ls", "X TOKEN=*** ls", id="znaki-apostrofy-znaki"),
        pytest.param("X TOKEN='ab cd'ef gh", "X TOKEN=*** gh", id="spacja-w-apostrofach-i-ogon"),
        pytest.param('X TOKEN="ab cd"ef gh', "X TOKEN=*** gh", id="spacja-w-cudzyslowie-i-ogon"),
        pytest.param("X TOKEN='ab'\"cd ef\" ls", "X TOKEN=*** ls", id="apostrofy-potem-cudzyslow"),
        pytest.param("X TOKEN=ab\\ cd ls", "X TOKEN=*** ls", id="ucieczka-spacji"),
        pytest.param("X TOKEN=ab\\ cd\\ ef ls", "X TOKEN=*** ls", id="dwie-ucieczki-spacji"),
        pytest.param("X TOKEN=a\\'b ls", "X TOKEN=*** ls", id="ucieczka-apostrofu"),
        pytest.param('X TOKEN=a\\"b c', "X TOKEN=*** c", id="ucieczka-cudzyslowu"),
        pytest.param("X TOKEN='' ls", "X TOKEN=*** ls", id="puste-apostrofy"),
        pytest.param("X TOKEN=abc ls", "X TOKEN=*** ls", id="zwykla-wartosc-bez-cudzyslowu"),
        pytest.param("X TOKEN='ab cd", "X TOKEN=***", id="niedomkniety-apostrof-do-konca"),
        pytest.param('X TOKEN="ab cd ef', "X TOKEN=***", id="niedomkniety-cudzyslow-do-konca"),
        pytest.param("X TOKEN=ab'cd ef gh", "X TOKEN=***", id="niedomkniety-apostrof-w-srodku"),
        pytest.param('X TOKEN="a\\"b c" d', "X TOKEN=*** d", id="ucieczka-cudzyslowu-w-cudzyslowie"),
        pytest.param("X TOKEN=ab\\", "X TOKEN=***", id="ukosnik-na-koncu-napisu"),
        pytest.param('X TOKEN="ab\\', "X TOKEN=***", id="ukosnik-na-koncu-w-niedomknietym-cudzyslowie"),
        pytest.param('X TOKEN=""abc ls', "X TOKEN=*** ls", id="pusty-cudzyslow-potem-znaki"),
    ],
)
def test_wartosc_przypisania_sekretu_zlozona_z_fragmentow_jest_zamaskowana_do_konca_tokenu(
    komenda, oczekiwana
):
    assert maskuj_komende(komenda) == oczekiwana


@pytest.mark.parametrize(
    "komenda,oczekiwana",
    [
        pytest.param("mytool --token x'a b'", "mytool --token ***", id="znak-potem-apostrofy"),
        pytest.param('mytool --token x"a b"', "mytool --token ***", id="znak-potem-cudzyslow"),
        pytest.param("mytool --token 'a b'x -v", "mytool --token *** -v", id="apostrofy-potem-znak"),
        pytest.param('mytool --token "a b"x -v', "mytool --token *** -v", id="cudzyslow-potem-znak"),
        pytest.param("mytool --token a\\ b -v", "mytool --token *** -v", id="ucieczka-spacji"),
        pytest.param("mytool --token a\\'b -v", "mytool --token *** -v", id="ucieczka-apostrofu"),
        pytest.param("mytool --token='a b'c -v", "mytool --token=*** -v", id="rowna-sie-apostrofy"),
        pytest.param('mytool --password=p"q r"s -v', "mytool --password=*** -v", id="password-rowna-sie"),
        pytest.param("mytool --secret x'a b'y -v", "mytool --secret *** -v", id="secret-spacja"),
        pytest.param("mytool --token x'a b", "mytool --token ***", id="niedomkniety-apostrof"),
        pytest.param('mytool --token "a b', "mytool --token ***", id="niedomkniety-cudzyslow"),
        pytest.param("mytool --token=ab\\ cd", "mytool --token=***", id="rowna-sie-ucieczka-spacji"),
        pytest.param('mytool --token "a\\"b c" -v', "mytool --token *** -v", id="ucieczka-w-cudzyslowie"),
        pytest.param("mytool --token=ab\\", "mytool --token=***", id="ukosnik-na-koncu-napisu"),
        pytest.param('mytool --token "ab\\', "mytool --token ***", id="ukosnik-na-koncu-w-niedomknietym-cudzyslowie"),
        pytest.param('mytool --token ""x -v', "mytool --token *** -v", id="pusty-cudzyslow-potem-znak"),
        pytest.param("mytool --token '' -v", "mytool --token *** -v", id="puste-apostrofy"),
        pytest.param("mytool --token ab\\", "mytool --token ***", id="spacja-ukosnik-na-koncu-napisu"),
    ],
)
def test_wartosc_opcji_z_sekretem_zlozona_z_fragmentow_jest_zamaskowana_do_konca_tokenu(
    komenda, oczekiwana
):
    assert maskuj_komende(komenda) == oczekiwana


@pytest.mark.parametrize(
    "komenda",
    [
        pytest.param("X TOKEN= ls", id="przypisanie-z-pusta-wartoscia"),
        pytest.param("mytool --token= -v", id="opcja-z-pusta-wartoscia"),
    ],
)
def test_pusta_wartosc_sekretu_nie_jest_maskowana_bo_nie_ma_czego_ukrywac(komenda):
    assert maskuj_komende(komenda) == komenda


# HAR-296: haslo w adresie URL, zapis „klucz: wartość” i goly token. Tokeny sa falszywe i sklejane
# w kodzie, zeby skaner sekretow nie zatrzymal wypchniecia.


@pytest.mark.parametrize(
    "tekst,oczekiwany",
    [
        pytest.param("u http://jan:fakehaslo@h/x", "u http://jan:***@h/x", id="uzytkownik-i-haslo"),
        pytest.param("redis://:fakehaslo@h", "redis://:***@h", id="pusty-uzytkownik"),
        pytest.param(
            "postgresql+asyncpg://app:fakehaslo@h/b", "postgresql+asyncpg://app:***@h/b",
            id="schemat-z-plusem",
        ),
        pytest.param("http://jan:fake@haslo@h/x", "http://jan:***@h/x", id="malpa-w-hasle"),
        pytest.param(
            "http://a:fake1@h1 i http://b:fake2@h2", "http://a:***@h1 i http://b:***@h2",
            id="dwa-adresy",
        ),
        pytest.param("http://jan:fa:ke@h/x", "http://jan:***@h/x", id="dwukropek-w-hasle"),
    ],
)
def test_haslo_w_adresie_jest_zamaskowane_a_uzytkownik_i_host_zostaja(tekst, oczekiwany):
    assert maskuj_komende(tekst) == oczekiwany


@pytest.mark.parametrize(
    "tekst",
    [
        pytest.param("http://host:8080/a@b", id="malpa-w-sciezce"),
        pytest.param("http://host:8080?do=a@b", id="malpa-w-parametrach"),
        pytest.param("http://host:8080#a@b", id="malpa-we-fragmencie"),
        pytest.param("ssh://git@host", id="sam-uzytkownik"),
        pytest.param("https://example.org/strona", id="zwykly-adres"),
        pytest.param("http://host:80 jan@example.org", id="email-po-spacji"),
        pytest.param('{"u":"http://h:80","m":"a@b"}', id="zminifikowany-json"),
    ],
)
def test_adres_bez_hasla_zostaje_bez_zmian(tekst):
    assert maskuj_komende(tekst) == tekst


@pytest.mark.parametrize(
    "nazwa",
    [
        "ACCESS_TOKEN", "CLIENT_SECRET", "DB_PASSWORD", "DB_PASSWD", "API_KEY", "HTTP_AUTH",
        "TOKENS", "secrets", "PASSWORDS", "KEYS",
        "API_KEY_ID", "KEY-2", "client-secret-id", "KEY2", "keys_old", "apiKey",
        "api_key-old-1",
    ],
)
def test_wartosc_po_dwukropku_przy_nazwie_sekretu_jest_zamaskowana(nazwa):
    assert maskuj_komende(f"a {nazwa}: fakewartosc b") == f"a {nazwa}: *** b"


@pytest.mark.parametrize(
    "tekst,oczekiwany",
    [
        pytest.param("token:\tfakewartosc b", "token:\t*** b", id="tabulator-po-dwukropku"),
        pytest.param("password: fa,ke}w]a b", "password: *** b", id="bez-cudzyslowu-do-spacji"),
        pytest.param("password: fakewartosc\nreszta", "password: ***\nreszta", id="do-konca-linii"),
        pytest.param('password: "fake a b" c', "password: *** c", id="goly-klucz-cudzyslow"),
        pytest.param('{"token":"fake a,b}"}', '{"token":***}', id="json-bez-spacji"),
        pytest.param('{"token": "fake a,b}", "x":1}', '{"token": ***, "x":1}', id="json-ze-spacja"),
        pytest.param("{'token': 'fake a,b}', 'x': 1}", "{'token': ***, 'x': 1}", id="python-repr"),
        pytest.param('{"token": "fa\\"ke b", "x":1}', '{"token": ***, "x":1}', id="ucieczka"),
        pytest.param('{"client_secret_2": "fake"}', '{"client_secret_2": ***}', id="przyrostek"),
        pytest.param('{"token":null,"x":1}', '{"token":***,"x":1}', id="goła-do-przecinka"),
        pytest.param('{"x":1,"token":12345}', '{"x":1,"token":***}', id="goła-do-klamry"),
        pytest.param('["token": 12345] dalej', '["token": ***] dalej', id="goła-do-nawiasu"),
        pytest.param('{\n  "token": 12345\n}', '{\n  "token": ***\n}', id="goła-do-konca-linii"),
        pytest.param(
            'password: "fake abc def\nnastepna linia', "password: ***\nnastepna linia",
            id="niedomkniety-cudzyslow",
        ),
        pytest.param(
            "{'token': 'fake abc def\nnastepna linia", "{'token': ***\nnastepna linia",
            id="niedomkniety-apostrof",
        ),
        pytest.param('"token":\t"fake"', '"token":\t***', id="tabulator-po-dwukropku-json"),
        pytest.param('"token"\t: "fake"', '"token"\t: ***', id="tabulator-przed-dwukropkiem-json"),
        pytest.param("password\t: fake b", "password\t: *** b", id="tabulator-przed-dwukropkiem"),
    ],
)
def test_maska_po_dwukropku_obejmuje_cala_wartosc_i_nic_wiecej(tekst, oczekiwany):
    assert maskuj_komende(tekst) == oczekiwany


@pytest.mark.parametrize(
    "tekst",
    [
        "KeyError: 'x'",
        "Author: Jan",
        "test_x.py::TestAuth::test_y",
        "secrets:\n  a: b",
        "name: x",
        "keyspace: x",
        "token:abc",
        "password:\nwidoczne",
        '{"token":\n"widoczne"}',
    ],
)
def test_tekst_z_dwukropkiem_ktory_nie_jest_sekretem_zostaje_bez_zmian(tekst):
    assert maskuj_komende(tekst) == tekst


@pytest.mark.parametrize(
    "tekst,oczekiwany",
    [
        pytest.param("Authorization: Basic ZmFrZQ== b", "Authorization: Basic *** b", id="basic"),
        pytest.param("authorization: token fake1 b", "authorization: token *** b", id="token-male"),
        pytest.param("Authorization: token x", "Authorization: token ***", id="token-jeden-znak"),
        pytest.param(
            "{'Authorization': 'Basic ZmFrZQ=='}", "{'Authorization': 'Basic ***'}",
            id="basic-w-slowniku",
        ),
        pytest.param(
            "Authorization: Basic fa-ke b", "Authorization: Basic *** b", id="myslnik-w-wartosci"
        ),
        pytest.param(
            "Authorization: Basic fa.ke b", "Authorization: Basic *** b", id="kropka-w-wartosci"
        ),
        pytest.param(
            "Authorization: Basic fa~ke b", "Authorization: Basic *** b", id="tylda-w-wartosci"
        ),
        pytest.param(
            "Authorization: Basic fa+ke b", "Authorization: Basic *** b", id="plus-w-wartosci"
        ),
        pytest.param(
            "Authorization: Basic fa/ke b", "Authorization: Basic *** b", id="ukosnik-w-wartosci"
        ),
    ],
)
def test_w_naglowku_authorization_schemat_zostaje_a_poswiadczenie_jest_zamaskowane(
    tekst, oczekiwany
):
    assert maskuj_komende(tekst) == oczekiwany


def test_naglowek_authorization_bearer_daje_ten_sam_wynik_co_dotad():
    wynik = maskuj_komende("Authorization: Bearer fake-abcdefghij koniec")

    assert wynik == "Authorization: Bearer fake-abc******** koniec"


@pytest.mark.parametrize(
    "token",
    [
        pytest.param("ghp_" + "FAKE000000", id="ghp"),
        pytest.param("gho_" + "FAKE000000", id="gho"),
        pytest.param("ghu_" + "FAKE000000", id="ghu"),
        pytest.param("ghs_" + "FAKE000000", id="ghs"),
        pytest.param("ghr_" + "FAKE000000", id="ghr"),
        pytest.param("github_pat_" + "FAKE000000_FAKE000000", id="github-pat"),
        pytest.param("lin_api_" + "FAKE000000", id="lin-api"),
        pytest.param("sk-ant-" + "api03-FAKE000000_FAKE-0000", id="sk-ant"),
        pytest.param("ghp_" + "fake000000", id="ghp-male-litery"),
        pytest.param("github_pat_" + "fake000000_fake000000", id="github-pat-male-litery"),
        pytest.param("lin_api_" + "fake000000", id="lin-api-male-litery"),
    ],
)
def test_goly_token_o_znanym_przedrostku_jest_zamaskowany_w_calosci(token):
    assert maskuj_komende(f"blad ({token}) koniec") == "blad (***) koniec"


@pytest.mark.parametrize(
    "tekst",
    [
        pytest.param("x " + "ghp_" + "FAKE00000" + " y", id="za-krotki"),
        pytest.param("x" + "ghp_" + "FAKE000000" + " y", id="sklejony-z-litera"),
    ],
)
def test_napis_tylko_podobny_do_tokenu_zostaje_bez_zmian(tekst):
    assert maskuj_komende(tekst) == tekst


def test_token_zamaskowany_jako_znany_sekret_nie_jest_maskowany_drugi_raz():
    token = "ghp_" + "FAKEREJESTR" * 2
    zarejestruj_sekret(token)

    assert maskuj_komende(f"x {token} y") == "x ghp_FAKE******** y"


@pytest.mark.parametrize(
    "tekst,oczekiwany",
    [
        pytest.param(
            "authorization: bearer fake123 b", "authorization: bearer *** b", id="bearer-male"
        ),
        pytest.param(
            "Authorization: BEARER fake123 b", "Authorization: BEARER *** b", id="bearer-wielkie"
        ),
        pytest.param("Authorization: Digest fake123 b", "Authorization: Digest *** b", id="digest"),
        pytest.param("Authorization: ApiKey fake123 b", "Authorization: ApiKey *** b", id="apikey"),
        pytest.param(
            '{"Authorization": "fake123", "x": 1}', '{"Authorization": ***, "x": 1}',
            id="cudzyslow-bez-schematu",
        ),
        pytest.param(
            "{'Authorization': 'fake123', 'x': 1}", "{'Authorization': ***, 'x': 1}",
            id="apostrofy-bez-schematu",
        ),
        pytest.param(
            "Authorization : token fake123 b", "Authorization : token *** b",
            id="spacja-przed-dwukropkiem",
        ),
        pytest.param(
            '{"Authorization" : "fake123"}', '{"Authorization" : ***}',
            id="spacja-przed-dwukropkiem-json",
        ),
        pytest.param(
            "Authorization:\tBasic fake b", "Authorization:\tBasic *** b",
            id="tabulator-po-dwukropku",
        ),
        pytest.param(
            "Authorization: Basic\tfake b", "Authorization: Basic\t*** b",
            id="tabulator-po-schemacie",
        ),
        pytest.param(
            '"Authorization":\t"Basic fake"', '"Authorization":\t"Basic ***"',
            id="tabulator-po-dwukropku-json",
        ),
        pytest.param(
            "Authorization\t: Basic fake b", "Authorization\t: Basic *** b",
            id="tabulator-przed-dwukropkiem",
        ),
        pytest.param(
            '"Authorization"\t: "Basic fake"', '"Authorization"\t: "Basic ***"',
            id="tabulator-przed-dwukropkiem-json",
        ),
    ],
)
def test_poswiadczenie_authorization_jest_zamaskowane_przy_kazdym_znanym_zapisie(
    tekst, oczekiwany
):
    assert maskuj_komende(tekst) == oczekiwany


@pytest.mark.parametrize(
    "tekst,oczekiwany",
    [
        pytest.param("password : fakewartosc b", "password : *** b", id="spacja-przed-dwukropkiem"),
        pytest.param('{"token" : "fake"}', '{"token" : ***}', id="spacja-przed-dwukropkiem-json"),
        pytest.param("{'token': 'fa\\'ke b'}", "{'token': ***}", id="ucieczka-w-apostrofach"),
        pytest.param("{'token': b'fake b', 'y': 1}", "{'token': ***, 'y': 1}", id="repr-bajtow"),
        pytest.param('{\'token\': b"fake b", \'y\': 1}', "{'token': ***, 'y': 1}", id="b-cudz"),
        pytest.param("{'token': r'fake b', 'y': 1}", "{'token': ***, 'y': 1}", id="repr-raw"),
        pytest.param("{'token': u'fake b', 'y': 1}", "{'token': ***, 'y': 1}", id="repr-unicode"),
        pytest.param("password: fa'ke b", "password: *** b", id="apostrof-w-srodku"),
        pytest.param('password: fa"ke b', "password: *** b", id="cudzyslow-w-srodku"),
        pytest.param("password: [fake b", "password: ***", id="od-nawiasu-kwadratowego"),
        pytest.param("password: {fake b", "password: ***", id="od-klamry"),
        pytest.param(
            '{\\"password\\": \\"fake haslo\\", \\"id\\": 7}', '{\\"password\\": ***, \\"id\\": 7}',
            id="json-z-ucieczkami",
        ),
        pytest.param(
            r'{\\\"password\\\": \\\"fake haslo\\\", \\\"id\\\": 7}',
            r'{\\\"password\\\": ***, \\\"id\\\": 7}',
            id="json-zagniezdzony-dwukrotnie",
        ),
    ],
)
def test_sekret_w_zapisie_repr_i_json_z_ucieczkami_jest_zamaskowany_w_calosci(tekst, oczekiwany):
    assert maskuj_komende(tekst) == oczekiwany


@pytest.mark.parametrize(
    "tekst",
    [
        "secrets: {",
        "secrets: [",
        'secrets: {\n  "a": "b"\n}',
        '"secrets": {',
        '"secrets": [  ',
        '"secrets": [\n  "fake"\n]',
        "secrets: [   ",
        "secrets: {\t ",
        "secrets: [\r\n",
        "Authorization: [",
        "Authorization: [ \t ",
        'Authorization: {\n  "a": "b"\n}',
        "Authorization: [\r\n",
    ],
)
def test_otwarcie_struktury_pod_nazwa_sekretu_zostaje_bez_zmian(tekst):
    assert maskuj_komende(tekst) == tekst


def test_poswiadczenie_authorization_w_repr_bajtow_zachowuje_schemat():
    wynik = maskuj_komende("{'Authorization': b'Basic ZmFrZQ==', 'y': 1}")

    assert wynik == "{'Authorization': b'Basic ***', 'y': 1}"


@pytest.mark.parametrize(
    "tekst,oczekiwany",
    [
        pytest.param(
            "Authorization: Negotiate fake123 b\nreszta", "Authorization: ***\nreszta",
            id="nieznany-schemat",
        ),
        pytest.param(
            "Authorization: AWS4-HMAC-SHA256 Credential=FAKE/x, Signature=fake123\nreszta",
            "Authorization: ***\nreszta",
            id="aws",
        ),
        pytest.param(
            'Authorization: Digest username="jan", response="fake123"\nreszta',
            "Authorization: ***\nreszta",
            id="digest-z-parametrami",
        ),
        pytest.param(
            "{'Authorization': 'Negotiate fake123 b', 'x': 1}", "{'Authorization': ***, 'x': 1}",
            id="nieznany-schemat-do-zamykajacego-apostrofu",
        ),
    ],
)
def test_authorization_o_nieznanym_ksztalcie_jest_zamaskowany_w_calosci(tekst, oczekiwany):
    assert maskuj_komende(tekst) == oczekiwany


@pytest.mark.parametrize(
    "przed",
    [
        pytest.param("\x1b[32m", id="kod-ansi"),
        pytest.param("\x1b[1;32m", id="kod-ansi-z-srednikiem"),
        pytest.param("a\\n", id="doslowne-n"),
        pytest.param("a\\t", id="doslowne-t"),
        pytest.param("a\\r", id="doslowne-r"),
        pytest.param("\x1b[01;31m\x1b[K", id="kolor-i-czyszczenie-linii-grep"),
    ],
)
def test_goly_token_po_kodzie_koloru_i_doslownym_znaku_konca_linii_jest_zamaskowany(przed):
    assert maskuj_komende(przed + "ghp_" + "FAKE000000" + " y") == przed + "*** y"


@pytest.mark.parametrize("przed", ["an", "at", "ar", "x32m"])
def test_token_sklejony_z_literami_bez_ukosnika_i_kodu_koloru_zostaje_bez_zmian(przed):
    tekst = przed + "ghp_" + "FAKE000000" + " y"

    assert maskuj_komende(tekst) == tekst


@pytest.mark.parametrize(
    "tekst,oczekiwany",
    [
        pytest.param("auth: Basic fake b", "auth: *** b", id="basic"),
        pytest.param("auth: Bearer fake b", "auth: *** b", id="bearer"),
        pytest.param("auth: bearer fake b", "auth: *** b", id="bearer-male"),
        pytest.param("auth: Digest fake b", "auth: *** b", id="digest"),
        pytest.param("auth: Token fake b", "auth: *** b", id="token"),
        pytest.param("auth: ApiKey fake b", "auth: *** b", id="apikey"),
        pytest.param("X-Auth-Token: Token abc b", "X-Auth-Token: *** b", id="x-auth-token"),
        pytest.param("auth: Basic\tfake b", "auth: *** b", id="tabulator-po-schemacie"),
    ],
)
def test_schemat_przed_poswiadczeniem_pod_nazwa_sekretu_znika_razem_z_nim(tekst, oczekiwany):
    assert maskuj_komende(tekst) == oczekiwany


@pytest.mark.parametrize(
    "tekst,oczekiwany",
    [
        pytest.param("{'X-Api-Key': ['fake a'], 'y': 1}", "{'X-Api-Key': ***", id="lista-w-repr"),
        pytest.param('secrets: ["fake a", "fake b"]', "secrets: ***", id="lista"),
        pytest.param('password: {"a": "fake b"}', "password: ***", id="slownik"),
        pytest.param('secrets: [ "fake a" ]', "secrets: ***", id="spacje-w-liscie"),
        pytest.param("{'tokens': [b'fake a']}", "{'tokens': ***", id="lista-bajtow"),
        pytest.param('{\\"tokens\\": [\\"fake a\\"]}', '{\\"tokens\\": ***', id="z-ukosnikami"),
        pytest.param('{"tokens": {"a": "fake b"}}', '{"tokens": ***', id="klucz-w-cudz-slownik"),
        pytest.param("{'tokens': [ 'fake a' ]}", "{'tokens': ***", id="klucz-w-cudz-spacje"),
    ],
)
def test_struktura_z_napisami_pod_nazwa_sekretu_znika_do_konca_linii(tekst, oczekiwany):
    assert maskuj_komende(tekst) == oczekiwany


@pytest.mark.parametrize(
    "tekst,oczekiwany",
    [
        pytest.param('{"secrets": [{"a": "fake b"}]}', '{"secrets": ***', id="slownik-w-liscie"),
        pytest.param('{"tokens": [["fake a"]]}', '{"tokens": ***', id="lista-w-liscie"),
        pytest.param('{"tokens": [1, "fake a"]}', '{"tokens": ***', id="napis-po-liczbie"),
        pytest.param('{"password": {a: "fake b"}}', '{"password": ***', id="goly-klucz-w-srodku"),
        pytest.param('{"token": [fake1, fake2]}', '{"token": ***', id="bez-napisow"),
        pytest.param('"tokens": [1, 2]', '"tokens": ***', id="same-liczby"),
    ],
)
def test_zagniezdzona_struktura_po_nazwie_sekretu_w_cudzyslowie_znika_do_konca_linii(
    tekst, oczekiwany
):
    assert maskuj_komende(tekst) == oczekiwany


@pytest.mark.parametrize(
    "tekst,oczekiwany",
    [
        pytest.param('password: "fa"ke b', "password: ***", id="po-cudzyslowie"),
        pytest.param("password: 'fa'ke b", "password: ***", id="po-apostrofie"),
        pytest.param('password: \\"fa\\"ke b', "password: ***", id="po-cudzyslowie-z-ukosnikiem"),
        pytest.param('Authorization: "Basic fa"ke b', "Authorization: ***", id="authorization"),
        pytest.param("Authorization: 'fa'ke b", "Authorization: ***", id="authorization-apostrof"),
        pytest.param('{\\"password\\": \\"fake abc', '{\\"password\\": ***', id="niedomkniety"),
        pytest.param('{"token": fa\'ke b', '{"token": ***', id="apostrof-w-golej"),
        pytest.param('{"token": fa"ke b', '{"token": ***', id="cudzyslow-w-golej"),
    ],
)
def test_sekret_z_ogonem_albo_niedomkniety_znika_do_konca_linii(tekst, oczekiwany):
    assert maskuj_komende(tekst) == oczekiwany


@pytest.mark.parametrize(
    "tekst,oczekiwany",
    [
        pytest.param('token: "fake"; x', "token: ***; x", id="srednik"),
        pytest.param('["token": "fake"] b', '["token": ***] b', id="nawias-kwadratowy"),
        pytest.param('f(token: "fake") b', "f(token: ***) b", id="nawias"),
    ],
)
def test_separator_po_zamknietym_sekrecie_zachowuje_reszte_linii(tekst, oczekiwany):
    assert maskuj_komende(tekst) == oczekiwany


@pytest.mark.parametrize(
    "tekst,oczekiwany",
    [
        pytest.param("secrets: [fake1, fake2]", "secrets: ***", id="lista"),
        pytest.param("secrets: {a: fake1, b: fake2}", "secrets: ***", id="slownik"),
        pytest.param("secrets: [ fake1, fake2 ]", "secrets: ***", id="lista-ze-spacjami"),
        pytest.param("Authorization: [ fake ]", "Authorization: ***", id="authorization-lista"),
        pytest.param("Authorization: { a: fake }", "Authorization: ***", id="authorization-slownik"),
    ],
)
def test_struktura_bez_napisow_po_nazwie_sekretu_bez_cudzyslowu_znika_cala(tekst, oczekiwany):
    assert maskuj_komende(tekst) == oczekiwany


@pytest.mark.parametrize(
    "tekst,oczekiwany",
    [
        pytest.param(
            '{\\"Authorization\\": \\"Basic ZmFrZQ==\\", \\"x\\": 1}',
            '{\\"Authorization\\": \\"Basic ***\\", \\"x\\": 1}',
            id="authorization-z-ukosnikami",
        ),
        pytest.param(
            r'{\\\"Authorization\\\": \\\"Basic ZmFrZQ==\\\", \\\"x\\\": 1}',
            r'{\\\"Authorization\\\": \\\"Basic ***\\\", \\\"x\\\": 1}',
            id="authorization-zagniezdzony-dwukrotnie",
        ),
    ],
)
def test_poswiadczenie_authorization_w_json_zapisanym_w_napisie_jest_zamaskowane(
    tekst, oczekiwany
):
    assert maskuj_komende(tekst) == oczekiwany


@pytest.mark.parametrize(
    "tekst,oczekiwany",
    [
        pytest.param("{'tokens': (1, 'fake a')}", "{'tokens': ***", id="krotka-w-repr"),
        pytest.param(
            "{'token': Cred(id=1, value='fake')}", "{'token': ***", id="wywolanie-w-repr"
        ),
        pytest.param("{'token': <Cred value='fake'>}", "{'token': ***", id="obiekt-w-repr"),
        pytest.param("secrets: ('fake a', 'fake b')", "secrets: ***", id="krotka"),
        pytest.param("token: Cred(id=1, value='fake')", "token: ***", id="wywolanie"),
    ],
)
def test_krotka_wywolanie_i_opis_obiektu_pod_nazwa_sekretu_znikaja_do_konca_linii(
    tekst, oczekiwany
):
    assert maskuj_komende(tekst) == oczekiwany


@pytest.mark.parametrize(
    "tekst,oczekiwany",
    [
        pytest.param(
            "password: fakewartosc (komentarz)", "password: *** (komentarz)",
            id="nawias-po-spacji",
        ),
        pytest.param(
            '{"token": fake1, "x": (1)}', '{"token": ***, "x": (1)}', id="nawias-po-przecinku"
        ),
    ],
)
def test_nawias_stojacy_za_sekretem_nie_rozszerza_maski_na_reszte_linii(tekst, oczekiwany):
    assert maskuj_komende(tekst) == oczekiwany


@pytest.mark.parametrize(
    "tekst,oczekiwany",
    [
        pytest.param(
            '-H "Authorization: Basic abc" host/1', '-H "Authorization: Basic ***" host/1',
            id="naglowek-w-cudzyslowie",
        ),
        pytest.param(
            "curl -H 'Authorization: Basic abc' https://h && git push",
            "curl -H 'Authorization: Basic ***' https://h && git push",
            id="naglowek-i-dalsze-polecenie",
        ),
    ],
)
def test_ponowne_maskowanie_zamaskowanej_komendy_niczego_nie_zmienia(tekst, oczekiwany):
    pierwszy = maskuj_komende(tekst)

    assert pierwszy == oczekiwany
    assert maskuj_komende(pierwszy) == oczekiwany
