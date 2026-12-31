"""Operacje runnera na zapytania kokpitu (HAR-49, HAR-55). Nowa operacja = nowy wpis w `OPERACJE`.

Pliki uzytkownika: kazda sciezka przechodzi przez `Zakres.rozwiaz` (twardy zakres, sekrety, .git
przy zapisie). Runner oddaje surowy plik, bez parsowania (D23). Komunikaty bledow sa stale:
bez `str(OSError)`, sciezek i tresci pliku (moga niesc sekret).
"""
from __future__ import annotations

import asyncio
import codecs
import contextlib
import fnmatch
import json
import math
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from frontmatter.default_handlers import YAMLHandler

from cockpit.services.errors import BlednySkill
from cockpit.services.projekt import BRAK_PROJEKTU, wczytaj_projekt
from cockpit.services.skills import NAZWA_PLIKU, ZRODLA, _podziel
from runner.dowody import _uruchom, _Wyjscie, opcje_komendy, rozbij_komende
from runner.maskowanie import maskuj_komende
from runner.odbior import (
    SHA_PELNY,
    BladIntegracji,
    BladOdbioru,
    BrakZmianRunu,
    commituj,
    integruj,
    pliki_runu,
    zbierz_diff,
)
from runner.worktree import BladWorktree, katalog_runu
from runner.zakres import PozaZakresem, Zakres, ZlaKonfiguracjaZakresu, _jest_sekretem

# Pola ramki zapytania, nie argumenty operacji (HAR-201: `nadano_o`, `wazne_s`).
POLA_PROTOKOLU = ("type", "req_id", "nadano_o", "wazne_s")
LIMIT_WYNIKOW = 2000
# Kandydaci zebrani przed filtrami zakresu/sekretow/znikniec; po ich osiagnieciu przechodzenie
# drzewa sie konczy (HAR-204). Margines 2x: odfiltrowane wpisy nie zjadaja limitu wynikow.
LIMIT_KANDYDATOW = 2 * LIMIT_WYNIKOW + 1
LIMIT_DEFINICJI = 2000   # skille i workflow ze wszystkich projektow lacznie (HAR-67)
DOMYSLNY_LIMIT_ODCZYTU_KB = 512
# Podglad artefaktu (HAR-182): bajty. Najgorszy rozrost w JSON to 6x (znak sterujacy C0, np.
# "\x01" -> "\u0001"), wiec 6 * 512 KB = 3072 KB miesci sie w `runner_odpowiedz_max_kb`
# kokpitu (4096 KB) z zapasem na ramke odpowiedzi.
LIMIT_ARTEFAKTU_B = 512 * 1024
LIMIT_SONDY_S = 60.0   # domyslny limit czasu jednej komendy sondy (HAR-171)
MAKS_LIMIT_CHECKU_S = 3600
LIMIT_WYJSCIA_CHECKU = 4000            # znakow w wyniku `run_check`
LIMIT_BUFORA_CHECKU_B = 64 * 1024      # bufor do maskowania przed przycieciem
# shortcut: kawalek sekretu dluzszego niz margines moze przezyc na poczatku uciętego bufora
MARGINES_BUFORA = 16 * 1024
# z 5 s drenazu `_uruchom` miesci sie w czekaniu kokpitu (HAR-280)
LIMIT_STANU_CLAUDE_S = 10.0
_ZMIENNA_LIMITU = "COCKPIT_MAX_READ_KB"
_CYFRY_ASCII = re.compile(r"[0-9]{1,12}")   # fullmatch: "$" przepuscilby "5\n"
_TRYB_NOWEGO_PLIKU = 0o644
KOMUNIKAT_POZA_ZAKRESEM = "sciezka poza zakresem runnera"
# nazwa pliku w korzeniu projektu -> stos (HAR-79); tylko nazwy, tresc plikow nie jest czytana
ZNACZNIKI_STOSU = {
    "pyproject.toml": "python",
    "requirements.txt": "python",
    "setup.py": "python",
    "package.json": "node",
    "Gemfile": "ruby",
    "go.mod": "go",
    "Cargo.toml": "rust",
}


class BladOperacji(Exception):
    """Blad z kodem dla kokpitu; `komunikat` jest staly i nie niesie tresci pliku."""

    def __init__(self, kod: str, komunikat: str) -> None:
        self.kod = kod
        self.komunikat = komunikat
        super().__init__(komunikat)


def _blad_dysku(e: OSError, *, brak_to_katalog: bool = False) -> BladOperacji:
    """Tlumaczy OSError na kod dziedziny; `str(e)` nigdy nie wychodzi na zewnatrz."""
    if isinstance(e, PermissionError):
        return BladOperacji("brak_uprawnien", "brak uprawnien do pliku lub katalogu")
    if isinstance(e, FileNotFoundError):
        if brak_to_katalog:
            return BladOperacji("brak_katalogu", "katalog nadrzedny nie istnieje")
        return BladOperacji("nie_istnieje", "sciezka nie istnieje")
    if isinstance(e, IsADirectoryError):
        return BladOperacji("to_katalog", "sciezka jest katalogiem")
    if isinstance(e, NotADirectoryError):
        return BladOperacji("nie_katalog", "element sciezki nie jest katalogiem")
    return BladOperacji("blad_dysku", "blad dysku przy operacji na pliku")


def _rozwiaz(zakres: Zakres, sciezka, **opcje) -> Path:
    """`rozwiaz` dotyka dysku (resolve, is_symlink): OSError tlumaczymy, PozaZakresem idzie dalej."""
    try:
        return zakres.rozwiaz(sciezka, **opcje)
    except OSError as e:
        raise _blad_dysku(e) from None


def _tekst(dane: dict, klucz: str) -> str:
    wartosc = dane.get(klucz)
    if not isinstance(wartosc, str):
        raise BladOperacji("zle_dane", f"pole {klucz} musi byc napisem")
    return wartosc


def _limit_odczytu() -> int:
    """Limit w bajtach, czytany przy kazdym wywolaniu. Zla wartosc to blad, nie powrot do domyslnej."""
    surowa = os.environ.get(_ZMIENNA_LIMITU)
    if not surowa:
        return DOMYSLNY_LIMIT_ODCZYTU_KB * 1024
    if not _CYFRY_ASCII.fullmatch(surowa) or int(surowa) == 0:
        raise BladOperacji(
            "zla_konfiguracja", f"{_ZMIENNA_LIMITU} musi byc liczba calkowita > 0 (cyfry ASCII)")
    return int(surowa) * 1024


def _czytaj_plik(sciezka: str, limit: int) -> dict:
    cel = _rozwiaz(Zakres.z_konfiguracji(), sciezka)
    try:
        tryb = os.stat(cel).st_mode
        if stat.S_ISDIR(tryb):
            raise BladOperacji("to_katalog", "sciezka jest katalogiem")
        if not stat.S_ISREG(tryb):   # FIFO czy urzadzenie: open() moglby zawisnac
            raise BladOperacji("blad_dysku", "sciezka nie jest zwyklym plikiem")
        with open(cel, "rb") as f:
            surowe = f.read(limit + 1)
    except OSError as e:
        raise _blad_dysku(e) from None
    if len(surowe) > limit:
        raise BladOperacji("za_duzy", f"plik jest wiekszy niz limit {limit // 1024} KB")
    try:
        tresc = surowe.decode("utf-8")
    except UnicodeDecodeError:
        raise BladOperacji("binarny", "plik nie jest tekstem UTF-8") from None
    if "\0" in tresc:
        raise BladOperacji("binarny", "plik nie jest tekstem (zawiera bajt NUL)")
    return {"sciezka": str(cel), "tresc": tresc, "rozmiar": len(surowe)}


def _czytaj_artefakt(run_id: str, sciezka: str, limit: int) -> dict:
    """Artefakt z katalogu runu (HAR-182). Katalog liczy runner z `run_id`; sciezka jest wzgledna,
    a zakres to wylacznie ten katalog (dowiazanie na zewnatrz i sekret to odmowa). Plik wiekszy
    niz limit wraca obciety, z pelnym rozmiarem w bajtach; sciezek dysku runnera nie zwracamy."""
    if "\0" in run_id:   # Zakres([katalog]) rzucilby z resolve() ValueError, nie zle_dane
        raise BladOperacji("zle_dane", "niedozwolony identyfikator runu")
    try:
        katalog = katalog_runu(run_id)
    except BladWorktree:
        raise BladOperacji("zle_dane", "niedozwolony identyfikator runu") from None
    if not sciezka or "\0" in sciezka:
        raise BladOperacji("zle_dane", "sciezka artefaktu jest pusta albo zawiera znak NUL")
    if (sciezka.startswith("/") or os.path.isabs(sciezka)
            or ".." in sciezka.replace("\\", "/").split("/")):
        raise BladOperacji("poza_zakresem", KOMUNIKAT_POZA_ZAKRESEM)
    try:
        katalog = katalog.absolute()
        zakres = Zakres([katalog])   # resolve() katalogu runu: petla dowiazan to RuntimeError
    except RuntimeError:
        raise BladOperacji("poza_zakresem", KOMUNIKAT_POZA_ZAKRESEM) from None
    except OSError as e:
        raise _blad_dysku(e) from None
    cel = _rozwiaz(zakres, str(katalog / sciezka))
    try:
        tryb = os.stat(cel).st_mode
        if stat.S_ISDIR(tryb):
            raise BladOperacji("to_katalog", "sciezka jest katalogiem")
        if not stat.S_ISREG(tryb):   # FIFO czy urzadzenie: open() moglby zawisnac
            raise BladOperacji("blad_dysku", "sciezka nie jest zwyklym plikiem")
        with open(cel, "rb") as f:
            rozmiar = os.fstat(f.fileno()).st_size
            surowe = f.read(limit)
    except OSError as e:
        raise _blad_dysku(e) from None
    obciety = rozmiar > limit
    if b"\0" in surowe:
        raise BladOperacji("binarny", "plik nie jest tekstem (zawiera bajt NUL)")
    try:
        # przy obcieciu urwany na koncu znak wielobajtowy odpada, a nie robi z tekstu binarnego
        # mutant UTF-8 jest rownowazny (nazwa kodeka bez rozroznienia wielkosci liter)
        tekst = codecs.getincrementaldecoder("utf-8")().decode(surowe, final=not obciety)  # pragma: no mutate
    except UnicodeDecodeError:
        raise BladOperacji("binarny", "plik nie jest tekstem UTF-8") from None
    return {"text": tekst, "truncated": obciety, "full_len": max(rozmiar, len(surowe))}


def _wykryj_stos(sciezka: str) -> dict:
    """Katalog w zakresie runnera, jeden przeglad jego korzenia (bez rekurencji i bez tresci)."""
    cel = _rozwiaz(Zakres.z_konfiguracji(), sciezka)
    try:
        if not stat.S_ISDIR(os.stat(cel).st_mode):
            raise BladOperacji("nie_katalog", "sciezka nie jest katalogiem")
        with os.scandir(cel) as wpisy:
            nazwy = [w.name for w in wpisy]
    except OSError as e:
        raise _blad_dysku(e) from None
    stos = sorted({ZNACZNIKI_STOSU[n] for n in nazwy if n in ZNACZNIKI_STOSU})
    return {"sciezka": str(cel), "nazwa": cel.name, "stack": stos}


def _sprawdz_wzorzec(wzorzec: str) -> None:
    skladniki = wzorzec.split("/")
    zly = (
        not wzorzec
        or "\0" in wzorzec
        or wzorzec.startswith("/")
        or os.path.isabs(wzorzec)
        or ".." in skladniki
        # "**" tylko jako caly skladnik; "a**" rozni sie miedzy wersjami Pythona
        or any("**" in s and s != "**" for s in skladniki)
    )
    if zly:
        raise BladOperacji("zly_wzorzec", "wzorzec jest pusty, bezwzgledny albo niedozwolony")


def _podkatalogi_w_glab(korzen: Path, widziane: set[Path], limit: int) -> list[Path]:
    """Korzen i podkatalogi, bez dowiazan do katalogow; blad dowolnego katalogu to wyjatek.
    `widziane` wspolne dla calego skladnika: poddrzewo przejrzane raz nie jest przegladane drugi.
    Po `limit` katalogach przerywa i nie schodzi dalej w drzewo."""
    wynik: list[Path] = []
    do_przejrzenia = [korzen]
    while do_przejrzenia and len(wynik) < limit:
        katalog = do_przejrzenia.pop()
        if katalog not in widziane:
            widziane.add(katalog)
            wynik.append(katalog)
            with os.scandir(katalog) as wpisy:
                for wpis in wpisy:
                    # HAR-148/HAR-55: katalog sekretu pomijamy jak `*/*`; bez filtra po kropce.
                    # is_dir() podaza za dowiazaniem, wiec dowiazania wykluczamy jawnie
                    if (not wpis.is_symlink() and wpis.is_dir()
                            and not _jest_sekretem(wpis.name)):
                        do_przejrzenia.append(katalog / wpis.name)
    return wynik


def _w_zakresie(zakres: Zakres, sciezka: Path) -> bool:
    try:
        _rozwiaz(zakres, sciezka)
    except PozaZakresem:
        return False
    return True


def _dopasuj(zakres: Zakres, baza: Path, wzorzec: str) -> tuple[list[Path], bool]:
    """Wlasny glob: `Path.glob` polyka OSError w podkatalogach, a brak praw to nie pusta lista.
    Zakres sprawdzamy przed wejsciem do katalogu, a koszt wzorca ograniczamy: kolejne `**`
    to jedno, a duplikaty znikaja po kazdym skladniku. Po `LIMIT_KANDYDATOW` kandydatach w
    skladniku przerywa; drugi element wyniku mowi, czy przerwano."""
    przerwano = False
    skladniki: list[str] = []
    for s in wzorzec.split("/"):
        if s in ("", ".") or (s == "**" and skladniki[-1:] == ["**"]):
            continue
        skladniki.append(s)
    biezace = [baza]
    for i, skladnik in enumerate(skladniki):
        ostatni = i == len(skladniki) - 1
        nastepne: list[Path] = []
        widziane: set[Path] = set()
        try:
            for katalog in biezace:
                if len(nastepne) >= LIMIT_KANDYDATOW:
                    break
                if skladnik == "**":
                    nastepne.extend(_podkatalogi_w_glab(
                        katalog, widziane, LIMIT_KANDYDATOW - len(nastepne)))
                    continue
                with os.scandir(katalog) as wpisy:
                    for wpis in wpisy:
                        if len(nastepne) >= LIMIT_KANDYDATOW:
                            break
                        if not fnmatch.fnmatchcase(wpis.name, skladnik):
                            continue
                        sciezka = katalog / wpis.name
                        # skladnik posredni: tylko katalogi i tylko w zakresie
                        if ostatni or (_w_zakresie(zakres, sciezka) and wpis.is_dir()):
                            nastepne.append(sciezka)
        except OSError as e:
            raise _blad_dysku(e) from None
        biezace = list(dict.fromkeys(nastepne))
        przerwano = przerwano or len(nastepne) >= LIMIT_KANDYDATOW
    return biezace, przerwano


def _listuj_pliki(sciezka: str, wzorzec: str) -> dict:
    zakres = Zakres.z_konfiguracji()
    baza = _rozwiaz(zakres, sciezka)
    try:
        if not stat.S_ISDIR(os.stat(baza).st_mode):
            raise BladOperacji("nie_katalog", "sciezka nie jest katalogiem")
    except OSError as e:
        raise _blad_dysku(e) from None
    wpisy, przerwano = _dopasuj(zakres, baza, wzorzec)
    pliki: dict[str, bool] = {}
    for wpis in wpisy:
        try:
            cel = _rozwiaz(zakres, wpis)
        except PozaZakresem:
            continue   # sekret albo dowiazanie poza zakres: pomijamy po cichu
        try:
            pliki[str(cel)] = stat.S_ISDIR(os.stat(cel).st_mode)
        except FileNotFoundError:
            continue   # zniknal w trakcie albo wiszace dowiazanie
        except OSError as e:
            raise _blad_dysku(e) from None
    posortowane = sorted(pliki)
    return {
        "pliki": [{"sciezka": p, "katalog": pliki[p]} for p in posortowane[:LIMIT_WYNIKOW]],
        "obcieto": przerwano or len(posortowane) > LIMIT_WYNIKOW,
    }


def _zapisz_plik(sciezka: str, dane: bytes, utworz_katalogi: bool = False) -> dict:
    cel = _rozwiaz(Zakres.z_konfiguracji(), sciezka, do_zapisu=True)
    try:
        if utworz_katalogi:
            # dopiero po sprawdzeniu zakresu (HAR-181): odmowa nie zostawia po sobie katalogow
            os.makedirs(cel.parent, exist_ok=True)
        try:
            istniejacy = os.stat(cel)
        except FileNotFoundError:
            tryb = _TRYB_NOWEGO_PLIKU
        else:
            if stat.S_ISDIR(istniejacy.st_mode):
                raise BladOperacji("to_katalog", "sciezka jest katalogiem")
            tryb = stat.S_IMODE(istniejacy.st_mode)
        fd, tymczasowy = tempfile.mkstemp(dir=cel.parent, prefix=f".{cel.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(dane)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tymczasowy, tryb)
            os.replace(tymczasowy, cel)
        except BaseException:   # tymczasowy po udanym replace juz nie istnieje, wiec tu nie wchodzimy
            with contextlib.suppress(OSError):
                os.unlink(tymczasowy)
            raise
    except OSError as e:
        raise _blad_dysku(e, brak_to_katalog=True) from None
    return {"sciezka": str(cel), "rozmiar": len(dane)}


def _utworz_plik(sciezka: str, dane: bytes, utworz_katalogi: bool = False) -> dict:
    """Nowy plik, NIGDY nadpisanie (HAR-282): `os.link` z pliku tymczasowego jest atomowy
    i odmawia, gdy nazwa jest zajeta."""
    zajete = BladOperacji("istnieje", "plik o tej nazwie juz istnieje")
    try:
        cel = _rozwiaz(Zakres.z_konfiguracji(), sciezka, do_zapisu=True)
    except PozaZakresem as e:
        # dowiazanie to zajeta nazwa; ta odmowa pada dopiero po sprawdzeniu zakresu katalogu
        if e.powod == "dowiazanie":
            raise zajete from None
        raise
    try:
        if utworz_katalogi:
            os.makedirs(cel.parent, exist_ok=True)
        fd, tymczasowy = tempfile.mkstemp(dir=cel.parent, prefix=f".{cel.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(dane)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tymczasowy, _TRYB_NOWEGO_PLIKU)
            try:
                os.link(tymczasowy, cel)
            except FileExistsError:
                raise zajete from None
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tymczasowy)
    except OSError as e:
        raise _blad_dysku(e, brak_to_katalog=True) from None
    return {"sciezka": str(cel), "rozmiar": len(dane)}


def _usun_plik(sciezka: str) -> dict:
    """Usuwa sam plik (HAR-181): zakres jak przy zapisie, katalog i dowiazanie to odmowa."""
    cel = _rozwiaz(Zakres.z_konfiguracji(), sciezka, do_zapisu=True)
    try:
        if stat.S_ISDIR(os.stat(cel).st_mode):
            raise BladOperacji("to_katalog", "sciezka jest katalogiem")
        os.unlink(cel)
    except OSError as e:
        raise _blad_dysku(e) from None
    return {"sciezka": str(cel)}


def _nazwy_podkatalogow(katalog: Path) -> list[str]:
    """Posortowane nazwy wpisow katalogu; brak katalogu to pusta lista, inny blad dysku to wyjatek."""
    try:
        with os.scandir(katalog) as wpisy:
            return sorted(w.name for w in wpisy)
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as e:
        raise _blad_dysku(e) from None


def _frontmatter_skilla(
    zakres: Zakres, plik: Path, limit: int,
) -> tuple[bool, str | None, bool]:
    """(jest_skillem, frontmatter, nieczytelny). Tresc po frontmatterze nigdy nie wychodzi z tej
    funkcji; plik bez naglowka to (True, None, False), a nieczytelny, za duzy, nie-UTF-8, z `\\0`
    albo z niezamknietym naglowkiem to (True, None, True)."""
    try:
        cel = _rozwiaz(zakres, plik)
    except PozaZakresem:
        return False, None, False   # sekret albo dowiazanie poza zakres: pomijamy bez bledu
    except BladOperacji:
        return True, None, True
    try:
        tryb = os.stat(cel).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False, None, False
    except OSError:
        return True, None, True
    if not stat.S_ISREG(tryb):   # katalog albo FIFO: open() moglby zawisnac
        return False, None, False
    try:
        with open(cel, "rb") as f:
            surowe = f.read(limit + 1)
    except OSError:
        return True, None, True
    if len(surowe) > limit:
        return True, None, True
    try:
        tekst = surowe.decode("utf-8")
    except UnicodeDecodeError:
        return True, None, True
    if "\0" in tekst:
        return True, None, True
    try:
        frontmatter, _ = _podziel(tekst, plik)
    except BlednySkill:
        # naglowek jest otwarty, ale niezamkniety: to nie to samo co plik bez naglowka
        return True, None, YAMLHandler().detect(tekst)
    return True, frontmatter, False


def _skille_ze_zrodla(zakres: Zakres, baza: Path, podkatalog: str, zrodlo: str,
                      limit: int) -> tuple[list[dict], list[str]]:
    """(skille, nazwy katalogow pominietych, bo `SKILL.md` istnieje poza zakresem)."""
    wynik: list[dict] = []
    pominiete: list[str] = []
    for nazwa in _nazwy_podkatalogow(baza / podkatalog):
        plik = baza / podkatalog / nazwa / NAZWA_PLIKU
        jest_skillem, frontmatter, nieczytelny = _frontmatter_skilla(zakres, plik, limit)
        if jest_skillem:
            wynik.append({
                "zrodlo": zrodlo, "podkatalog": podkatalog, "katalog": nazwa,
                "sciezka": f"{podkatalog}/{nazwa}/{NAZWA_PLIKU}", "frontmatter": frontmatter,
                "nieczytelny": nieczytelny})
        elif not _w_zakresie(zakres, plik) and _moze_istniec(plik):
            pominiete.append(nazwa)
    return wynik, pominiete


def _moze_istniec(plik: Path) -> bool:
    """False tylko gdy na pewno nie ma pliku; blad inny niz brak to nie dowod braku."""
    try:
        os.stat(plik)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def _workflow_projektu(zakres: Zakres, projekt: Path) -> list[dict]:
    katalog = projekt / ".cockpit" / "workflows"
    wynik: list[dict] = []
    for nazwa in _nazwy_podkatalogow(katalog):
        if not nazwa.endswith(".yaml") or nazwa == ".yaml":
            continue
        plik = katalog / nazwa
        try:
            cel = _rozwiaz(zakres, plik)
        except PozaZakresem:
            continue
        try:
            if not stat.S_ISREG(os.stat(cel).st_mode):
                continue
        except (FileNotFoundError, NotADirectoryError):
            continue   # zniknal w trakcie albo wiszace dowiazanie
        except OSError as e:
            # brak praw, blad wejscia-wyjscia: pominiety plik dalby katalog, ktory wyglada na
            # pelny, a kokpit usunalby z bazy workflow, ktorego nie umielismy sprawdzic
            raise _blad_dysku(e) from None
        wynik.append({"sciezka": f".cockpit/workflows/{nazwa}"})
    return wynik


def _katalog_definicji() -> dict:
    try:
        zakres = Zakres.z_konfiguracji(scisle=True)
    except ZlaKonfiguracjaZakresu:
        raise BladOperacji(
            "zla_konfiguracja_zakresu",
            "konfiguracja zakresu runnera jest nieczytelna albo ma złą strukturę") from None
    limit = _limit_odczytu()
    dom = Path.home()
    z_domu = [
        (zrodlo, podkatalog, _skille_ze_zrodla(zakres, dom, podkatalog, zrodlo, limit))
        for zrodlo, podkatalog, _ in ZRODLA if zrodlo == "dom"
    ]
    razem = 0
    projekty: list[dict] = []
    for projekt in zakres.projekty:
        skille: list[dict] = []
        pominiete: set[str] = set()
        for zrodlo, podkatalog, _ in ZRODLA:
            if zrodlo == "repo":
                znalezione, poza = _skille_ze_zrodla(zakres, projekt, podkatalog, zrodlo, limit)
            else:
                znalezione, poza = next(w for z, p, w in z_domu if (z, p) == (zrodlo, podkatalog))
            skille += znalezione
            pominiete.update(poza)
        workflow = _workflow_projektu(zakres, projekt)
        razem += len(skille) + len(workflow)
        if razem > LIMIT_DEFINICJI:   # nigdy obciety katalog podany jako pelny
            raise BladOperacji(
                "za_duzo", f"za duzo skilli i workflow w projektach (limit {LIMIT_DEFINICJI})")
        projekty.append({"projekt": str(projekt), "skille": skille, "workflow": workflow,
                         "pominiete_skille": sorted(pominiete)})
    # `dom` (HAR-181): kokpit nie zna katalogu domowego uzytkownika, a walidator workflow go potrzebuje
    return {"projekty": projekty, "dom": str(dom)}


async def ping(dane: dict) -> dict:
    return {"pong": True}


async def read_file(dane: dict) -> dict:
    sciezka = _tekst(dane, "sciezka")
    limit = _limit_odczytu()
    return await asyncio.to_thread(_czytaj_plik, sciezka, limit)


async def read_artifact(dane: dict) -> dict:
    run_id = _tekst(dane, "run_id")
    sciezka = _tekst(dane, "sciezka")
    return await asyncio.to_thread(_czytaj_artefakt, run_id, sciezka, LIMIT_ARTEFAKTU_B)


async def list_files(dane: dict) -> dict:
    sciezka = _tekst(dane, "sciezka")
    wzorzec = _tekst({"wzorzec": "*", **dane}, "wzorzec")
    _sprawdz_wzorzec(wzorzec)
    return await asyncio.to_thread(_listuj_pliki, sciezka, wzorzec)


def _dane_zapisu(dane: dict) -> tuple[str, bytes, bool]:
    sciezka = _tekst(dane, "sciezka")
    tresc = _tekst(dane, "tresc")
    try:
        surowe = tresc.encode()
    except UnicodeEncodeError:
        raise BladOperacji("zle_dane", "tresc nie jest poprawnym tekstem UTF-8") from None
    utworz_katalogi = dane.get("utworz_katalogi", False)
    if not isinstance(utworz_katalogi, bool):   # 1 i "tak" nie sa zgoda na tworzenie katalogow
        raise BladOperacji("zle_dane", "pole utworz_katalogi musi byc wartoscia logiczna")
    return sciezka, surowe, utworz_katalogi


async def write_file(dane: dict) -> dict:
    return await asyncio.to_thread(_zapisz_plik, *_dane_zapisu(dane))


async def create_file(dane: dict) -> dict:
    return await asyncio.to_thread(_utworz_plik, *_dane_zapisu(dane))


async def delete_file(dane: dict) -> dict:
    sciezka = _tekst(dane, "sciezka")
    return await asyncio.to_thread(_usun_plik, sciezka)


async def katalog_definicji(dane: dict) -> dict:
    return await asyncio.to_thread(_katalog_definicji)


async def detect_stack(dane: dict) -> dict:
    sciezka = _tekst(dane, "sciezka")
    return await asyncio.to_thread(_wykryj_stos, sciezka)


def _limit_sondy(dane: dict) -> float:
    """Brak pola to domyslny limit; obecne musi byc liczba skonczona > 0 (bool to nie liczba)."""
    if "limit_s" not in dane:
        return LIMIT_SONDY_S
    return _liczba_limitu(dane["limit_s"])


def _liczba_limitu(limit: Any) -> float:
    zly = BladOperacji("zle_dane", "pole limit_s musi byc liczba wieksza od zera")
    if isinstance(limit, bool) or not isinstance(limit, (int, float)):
        raise zly
    try:
        wartosc = float(limit)   # int ze 401 cyframi: OverflowError
    except OverflowError:
        raise zly from None
    if not math.isfinite(wartosc) or wartosc <= 0:
        raise zly
    return wartosc


async def probe(dane: dict) -> dict:
    """Sonda ekosystemu repozytorium w zakresie runnera (HAR-171): wynik to propozycja
    `project.yaml`, nic nie jest zapisywane. Zakres, katalog i stos jak w `detect_stack`."""
    from runner import sonda   # import w funkcji: `runner.sonda` importuje ten modul
    sciezka = _tekst(dane, "sciezka")
    limit = _limit_sondy(dane)
    wykryty = await asyncio.to_thread(_wykryj_stos, sciezka)
    return await sonda.zaproponuj(Path(wykryty["sciezka"]), limit, wykryty["stack"])


def _komenda_projektu(sciezka: str, capability: str) -> tuple[Path, str]:
    """(korzen, komenda) z `project.yaml` w zakresie runnera; komunikaty stale, bez sciezek."""
    korzen = _rozwiaz(Zakres.z_konfiguracji(), sciezka)
    zly_plik = BladOperacji(
        "zla_konfiguracja", ".cockpit/project.yaml nie istnieje albo nie daje sie odczytac")
    projekt, problemy = wczytaj_projekt(korzen)
    if projekt is None or any(p.kod == BRAK_PROJEKTU for p in problemy):
        raise zly_plik
    komenda = projekt.capabilities.get(capability)
    if komenda is None:
        # blad innego pola (np. `stack`) nie zmienia odpowiedzi o nieznanej nazwie
        if any(p.krok in (capability, "capabilities") for p in problemy):
            raise BladOperacji("zla_konfiguracja", ".cockpit/project.yaml ma bledna capability")
        raise BladOperacji("nie_znaleziono", "komendy nie ma w capabilities projektu")
    return korzen, komenda


def _oczysc_wyjscie(surowe: bytes) -> str:
    """Maskowanie PRZED przycieciem: sekret przeciety granica nie pasuje do maski. Gdy bufor
    byl pelny, z poczatku (mozliwy kawalek sekretu) odpada to, co zamaskowany margines ma wspolne
    z zamaskowana caloscia: maskowanie zmienia dlugosc, wiec ciecie o stala liczbe znakow mogloby
    skasowac cale wyjscie. Gdy po odcieciu nic nie zostaje, wynikiem jest `***`."""
    tekst = maskuj_komende(surowe.decode("utf-8", errors="replace"))
    if len(surowe) >= LIMIT_BUFORA_CHECKU_B:
        # urwany na koncu marginesu znak UTF-8 (U+FFFD) tylko skraca wspolny prefiks o ten znak
        poczatek = maskuj_komende(surowe[:MARGINES_BUFORA].decode("utf-8", errors="replace"))
        tekst = tekst[len(os.path.commonprefix([poczatek, tekst])):] or "***"
    return tekst[-LIMIT_WYJSCIA_CHECKU:]


async def run_check(dane: dict) -> dict:
    """Uruchamia komende capability z `project.yaml` w korzeniu projektu (HAR-280); tresci komendy
    od kokpitu runner nie bierze."""
    sciezka = _tekst(dane, "sciezka")
    capability = _tekst(dane, "capability")
    limit = _liczba_limitu(dane.get("limit_s"))
    if limit > MAKS_LIMIT_CHECKU_S:
        raise BladOperacji("zle_dane", f"pole limit_s nie moze przekraczac {MAKS_LIMIT_CHECKU_S}")
    korzen, komenda = await asyncio.to_thread(_komenda_projektu, sciezka, capability)

    def wynik(stan: str, kod: int | None, wyjscie: str, powod: str | None) -> dict:
        return {"stan": stan, "kod_wyjscia": kod, "wyjscie": wyjscie, "powod": powod}

    argv = rozbij_komende(komenda)
    if not argv:
        return wynik("niezaliczona", None, "", "komenda nieczytelna")
    try:
        proc = await asyncio.create_subprocess_exec(*argv, **opcje_komendy(korzen))
    except (OSError, ValueError) as e:
        return wynik("niezaliczona", None, "", f"nie uruchomiono komendy ({type(e).__name__})")
    wyjscie = _Wyjscie(limit_ogona=LIMIT_BUFORA_CHECKU_B)
    przekroczony = await _uruchom(proc, wyjscie, limit)
    tekst = await asyncio.to_thread(_oczysc_wyjscie, wyjscie.ogon)
    if przekroczony:
        return wynik("limit_czasu", None, tekst, f"przekroczony limit czasu {limit:g} s")
    if proc.returncode != 0:
        return wynik("niezaliczona", proc.returncode, tekst, f"kod wyjścia {proc.returncode}")
    if not wyjscie.ma_tresc:
        return wynik("niezaliczona", 0, tekst, "puste wyjście")
    return wynik("zaliczona", 0, tekst, None)


def _zalogowanie_z_json(surowe: bytes) -> bool | None:
    try:
        status = json.loads(surowe)
    except (ValueError, RecursionError):
        return None
    zalogowany = status.get("loggedIn") if isinstance(status, dict) else None
    return zalogowany if isinstance(zalogowany, bool) else None


async def stan_claude(dane: dict) -> dict:
    """Czy `claude` jest w PATH i zalogowany (`claude auth status --json`, bez wywolania modelu).
    Oddaje wylacznie dwie wartosci logiczne: bez e-maila, organizacji i sciezek."""
    program = shutil.which("claude")
    if program is None:
        return {"zainstalowany": False, "zalogowany": None}
    nieznany = {"zainstalowany": True, "zalogowany": None}
    try:
        proc = await asyncio.create_subprocess_exec(
            program, "auth", "status", "--json", start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)   # ostrzezenie na stderr nie psuje JSON
    except (OSError, ValueError):
        return nieznany
    wyjscie = _Wyjscie(pelne=bytearray())
    if await _uruchom(proc, wyjscie, LIMIT_STANU_CLAUDE_S) or wyjscie.przepelnione:
        return nieznany
    zalogowany = _zalogowanie_z_json(bytes(wyjscie.pelne))
    # kod 1 to rzeczywisty wynik niezalogowanego, ale `true` wymaga kodu 0
    if zalogowany and proc.returncode != 0:
        return nieznany
    return {"zainstalowany": True, "zalogowany": zalogowany}


async def wybierz_katalog(dane: dict) -> dict:
    """Natywne okno wyboru katalogu na maszynie uzytkownika (HAR-281)."""
    from runner import wybor_katalogu   # import w funkcji: ten modul importuje `operacje`
    return await wybor_katalogu.wybierz_katalog(dane)


def _worktree_runu(run_id: str, base_commit: str) -> Path:
    """Worktree runu policzony przez runnera z `run_id`; sciezek od kokpitu runner nie bierze."""
    try:
        worktree = katalog_runu(run_id) / "worktree"
    except BladWorktree:
        raise BladOperacji("zle_dane", "niedozwolony identyfikator runu") from None
    if not SHA_PELNY.fullmatch(base_commit):
        raise BladOperacji("zle_dane", "base_commit nie jest SHA")
    if not worktree.is_dir():
        raise BladOperacji("brak_worktree", "worktree runu nie istnieje")
    return worktree


def _zbierz_diff_runu(run_id: str, base_commit: str) -> dict:
    worktree = _worktree_runu(run_id, base_commit)
    try:
        return {"diff": zbierz_diff(worktree, base_commit)}
    except BladOdbioru:
        raise BladOperacji("blad_gita", "git nie zebral diffu runu") from None


def _integruj_run(run_id: str, base_commit: str) -> dict:
    worktree = _worktree_runu(run_id, base_commit)
    try:
        return {"pliki": integruj(worktree, base_commit)}
    except BladIntegracji as e:
        raise BladOperacji("konflikt", str(e)) from None
    except BrakZmianRunu:
        raise BladOperacji("brak_zmian", "run nie ma zmian do przeniesienia") from None
    except BladOdbioru:
        raise BladOperacji("blad_gita", "git nie wykonal integracji runu") from None


def _zapisz_run(run_id: str, base_commit: str, opis: str) -> dict:
    worktree = _worktree_runu(run_id, base_commit)
    try:
        pliki = pliki_runu(worktree, base_commit)
        return {"sha": commituj(worktree, pliki, opis), "pliki": pliki}
    except BrakZmianRunu:
        raise BladOperacji("brak_zmian", "run nie ma zmian do zapisania") from None
    except BladOdbioru:
        raise BladOperacji("blad_gita", "git nie wykonal commita") from None


async def collect(dane: dict) -> dict:
    """Diff runu tylko do odczytu; worktree runner liczy sam z `run_id`, sciezki od kokpitu nie bierze."""
    run_id = _tekst(dane, "run_id")
    base_commit = _tekst(dane, "base_commit")
    return await asyncio.to_thread(_zbierz_diff_runu, run_id, base_commit)


async def integrate(dane: dict) -> dict:
    """Przeniesienie zmian runu do drzewa uzytkownika (akcja czlowieka po odbiorze); worktree
    i repozytorium runner liczy sam, sciezek od kokpitu nie bierze."""
    run_id = _tekst(dane, "run_id")
    base_commit = _tekst(dane, "base_commit")
    return await asyncio.to_thread(_integruj_run, run_id, base_commit)


async def commit(dane: dict) -> dict:
    """Zapis zmian runu w historii repozytorium (osobna akcja czlowieka po `integrate`); liste
    plikow liczy runner z diffu runu, kokpit jej nie podaje. Opis buduje kokpit."""
    run_id = _tekst(dane, "run_id")
    base_commit = _tekst(dane, "base_commit")
    opis = _tekst(dane, "opis")
    if not opis.strip() or "\0" in opis:
        raise BladOperacji("zle_dane", "opis commita jest pusty albo zawiera znak NUL")
    return await asyncio.to_thread(_zapisz_run, run_id, base_commit, opis)


# Import w funkcji: `runner.tickety.operacje` importuje ten modul (BladOperacji, _tekst, _rozwiaz).
async def ticket_lista(dane: dict) -> Any:
    from runner.tickety import operacje as tickety
    return await tickety.ticket_lista(dane)


async def ticket_pobierz(dane: dict) -> Any:
    from runner.tickety import operacje as tickety
    return await tickety.ticket_pobierz(dane)


async def ticket_zapisz_wynik(dane: dict) -> Any:
    from runner.tickety import operacje as tickety
    return await tickety.ticket_zapisz_wynik(dane)


OPERACJE: dict[str, Callable[[dict], Awaitable[Any]]] = {
    "ping": ping,
    "read_file": read_file,
    "read_artifact": read_artifact,
    "list_files": list_files,
    "write_file": write_file,
    "create_file": create_file,
    "delete_file": delete_file,
    "katalog_definicji": katalog_definicji,
    "detect_stack": detect_stack,
    "probe": probe,
    "run_check": run_check,
    "stan_claude": stan_claude,
    "wybierz_katalog": wybierz_katalog,
    "collect": collect,
    "integrate": integrate,
    "commit": commit,
    "ticket_lista": ticket_lista,
    "ticket_pobierz": ticket_pobierz,
    "ticket_zapisz_wynik": ticket_zapisz_wynik,
}


async def wykonaj(polecenie: dict) -> dict:
    """Zawsze zwraca odpowiedz z `req_id`; blad operacji nie wychodzi wyjatkiem."""
    req_id = polecenie.get("req_id")
    typ = polecenie.get("type")
    operacja = OPERACJE.get(typ)
    if operacja is None:
        return {"req_id": req_id, "ok": False, "blad": f"nieznana operacja: {typ}",
                "kod": "nieznana_operacja"}
    dane = {k: v for k, v in polecenie.items() if k not in POLA_PROTOKOLU}
    try:
        wynik = await operacja(dane)
    except BladOperacji as e:
        return {"req_id": req_id, "ok": False, "blad": e.komunikat, "kod": e.kod}
    except PozaZakresem:
        # bez powodu i sciezki z wyjatku: zdradzilyby uklad dysku
        return {"req_id": req_id, "ok": False, "blad": KOMUNIKAT_POZA_ZAKRESEM,
                "kod": "poza_zakresem"}
    except Exception as e:
        # bez str(e) i sladu stosu: tresc wyjatku moze niesc sekret
        return {"req_id": req_id, "ok": False,
                "blad": f"operacja {typ} nie powiodla sie ({type(e).__name__})",
                "kod": "blad_operacji"}
    return {"req_id": req_id, "ok": True, "wynik": wynik}
