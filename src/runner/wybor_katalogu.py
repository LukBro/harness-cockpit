"""Natywne okno wyboru katalogu na maszynie uzytkownika (HAR-281).

Linux: `zenity`, potem `kdialog`; macOS: `osascript`. Wynik to jedna z czterech wartosci:
`wybrano` (ze sciezka), `anulowano`, `brak_sesji`, `przekroczony_czas`. Kazdy inny przebieg to
`BladOperacji`, nigdy udawane anulowanie. Jedno okno naraz.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
from typing import BinaryIO

from runner.dowody import _zabij_grupe
from runner.operacje import BladOperacji, _limit_sondy, _wykryj_stos

DOMYSLNY_LIMIT_OKNA_S = 120   # kokpit zawsze wysyla `limit_s`
ZAJETE = "okno wyboru jest już otwarte"
_LIMIT_SPRZATANIA_S = 5.0
_LIMIT_WYJSCIA_B = 64 * 1024
_BRAK_EKRANU = ("cannot open display", "failed to open display")   # komunikaty GTK

_otwarte = False


def _polecenie() -> list[str] | None:
    """argv programu okna; None = Linux bez sesji graficznej (nic nie startujemy)."""
    if sys.platform == "darwin":
        warianty = [("osascript", ["-e", "POSIX path of (choose folder)"])]
    elif sys.platform == "linux":
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return None
        warianty = [("zenity", ["--file-selection", "--directory"]),
                    ("kdialog", ["--getexistingdirectory"])]
    else:
        raise BladOperacji(
            "nieobslugiwana_platforma", "okno wyboru katalogu dziala tylko na Linuksie i macOS")
    for nazwa, argumenty in warianty:
        if program := shutil.which(nazwa):
            return [program, *argumenty]
    nazwy = " albo ".join(n for n, _ in warianty)
    raise BladOperacji("brak_programu", f"brak programu okna wyboru: zainstaluj {nazwy}")


def _przeczytaj(plik: BinaryIO) -> bytes:
    plik.seek(0)
    return plik.read(_LIMIT_WYJSCIA_B)


async def _uruchom(argv: list[str], limit_s: float) -> tuple[int, bytes, str] | None:
    """(kod, stdout, stderr); None = limit czasu. Wyjscie idzie do plikow, nie potokow: potomek,
    ktory uciekl z grupy procesow i trzyma deskryptor, nie zawiesi czekania."""
    env = {k: v for k, v in os.environ.items() if k != "COCKPIT_RUNNER_TOKEN"}
    with tempfile.TemporaryFile() as wyjscie, tempfile.TemporaryFile() as bledy:
        proces = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=wyjscie, stderr=bledy,
            env=env, start_new_session=True)
        czekanie = asyncio.ensure_future(proces.wait())
        try:
            gotowe, _ = await asyncio.wait({czekanie}, timeout=limit_s)
        finally:   # po limicie i przy anulowaniu zapytania
            if proces.returncode is None:
                _zabij_grupe(proces)
                # `wait`, nie `wait_for`: nie rzuca, wiec nie przykrywa anulowania ani limitu
                await asyncio.wait({czekanie}, timeout=_LIMIT_SPRZATANIA_S)
        if not gotowe:
            return None
        return (proces.returncode, _przeczytaj(wyjscie),
                _przeczytaj(bledy).decode(errors="replace"))


def _bez_sciezki(wynik: str) -> dict:
    return {"wynik": wynik, "sciezka": None}


async def _wybierz(argv: list[str], limit_s: float) -> dict:
    try:
        zakonczone = await _uruchom(argv, limit_s)
    except OSError:
        raise BladOperacji("blad_okna", "nie udalo sie uruchomic programu okna wyboru") from None
    if zakonczone is None:
        return _bez_sciezki("przekroczony_czas")
    kod, surowe, stderr = zakonczone
    if kod != 0:
        macos = sys.platform == "darwin"
        if not macos and kod == 1 and any(t in stderr.lower() for t in _BRAK_EKRANU):
            return _bez_sciezki("brak_sesji")
        # zenity/kdialog: kod 1 to zamkniete okno (GTK drukuje przy tym ostrzezenia);
        # osascript: kod 1 ma kazdy blad skryptu, anulowanie rozroznia numer -128
        if kod == 1 and (not macos or "(-128)" in stderr):
            return _bez_sciezki("anulowano")
        raise BladOperacji("blad_okna", f"program okna wyboru zakonczyl sie kodem {kod}")
    try:
        sciezka = surowe.decode("utf-8").removesuffix("\n")   # nie strip: spacje naleza do nazwy
    except UnicodeDecodeError:
        raise BladOperacji("blad_okna", "wybrana sciezka nie jest tekstem UTF-8") from None
    if not sciezka:
        raise BladOperacji("blad_okna", "program okna wyboru nie podal sciezki")
    wykryty = await asyncio.to_thread(_wykryj_stos, sciezka)   # zakres i katalog
    return {"wynik": "wybrano", "sciezka": wykryty["sciezka"]}


async def wybierz_katalog(dane: dict) -> dict:
    global _otwarte
    limit_s = _limit_sondy({"limit_s": DOMYSLNY_LIMIT_OKNA_S, **dane})
    argv = _polecenie()
    if argv is None:
        return _bez_sciezki("brak_sesji")
    if _otwarte:   # miedzy sprawdzeniem a zajeciem nie ma `await`
        raise BladOperacji("zajete", ZAJETE)
    try:
        _otwarte = True
        return await _wybierz(argv, limit_s)
    finally:
        _otwarte = False
