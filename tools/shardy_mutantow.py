"""Pelny przebieg mutmuta (mutation-main) w rownoleglych shardach po mutantach.
Podkomendy:
- `wyniki --przydzial PLIK --raport PLIK`: linie `mutmut results --all true` z mutantami shardu;
- `scal --liczba N --katalog K`: skleja `K/shard-<i>.txt` w jeden raport na stdout.
Kody wyjscia: 0 - sukces, 2 - blad narzedzia albo brak dowodu (komunikat `blad: ...` na stderr).
Brak dowodu: shard bez mutantow, mutant shardu niesprawdzony albo nieobecny w raporcie, brak pliku
shardu, mutant w dwoch shardach. Wtedy kod 2, nigdy zielony wynik.
Mutanty dzieli `statystyki_mutmuta.py mutmut-run --przydzial` (co N-ty mutant kazdej funkcji). Podzial po
plikach dawal shardy 23-115 min, bo jeden plik (`runner/silnik.py`) nie dal sie podzielic (run 53026875495).
Cache mutmuta nie ma tu sensu: `mutmut run <wzorce>` sprawdza nazwane mutanty od nowa
(mutmut 3.8.0 `__main__.py`: `if not mutant_names and result is not None: continue`).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from statystyki_mutmuta import BladDowodu, BladNarzedzia, _lista_napisow, podziel_testy

NIESPRAWDZONY = "not checked"


def wyniki_shardu(raport: str, mutanty: list[str]) -> list[str]:
    """Linie raportu z mutantami shardu; kazdy musi byc w raporcie i byc sprawdzony."""
    if not mutanty:
        raise BladDowodu("shard nie dostal zadnego mutanta")
    statusy = {}
    for linia in raport.splitlines():
        klucz, _, status = linia.strip().rpartition(": ")
        statusy[klucz] = status
    for mutant in mutanty:
        if statusy.get(mutant, NIESPRAWDZONY) == NIESPRAWDZONY:
            raise BladDowodu(f"mutant shardu {mutant} nie zostal sprawdzony")
    return [f"{mutant}: {statusy[mutant]}" for mutant in mutanty]


def scal(katalog: Path, liczba: int) -> list[str]:
    """Linie wszystkich shardow; brak shardu albo mutant w dwoch shardach to brak dowodu."""
    podziel_testy([], 0, liczba)
    widziane: dict[str, int] = {}
    wynik = []
    for indeks in range(liczba):
        plik = katalog / f"shard-{indeks}.txt"
        try:
            tresc = plik.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as blad:
            raise BladDowodu(f"{plik}: brak wynikow shardu {indeks}: {blad}") from blad
        linie = [linia for linia in tresc.splitlines() if linia.strip()]
        if not linie:
            raise BladDowodu(f"{plik}: pusty wynik shardu {indeks}")
        for linia in linie:
            klucz = linia.rpartition(": ")[0]
            if klucz in widziane:
                raise BladDowodu(f"mutant {klucz} w shardach {widziane[klucz]} i {indeks}")
            widziane[klucz] = indeks
            wynik.append(linia)
    return wynik


def _wczytaj(plik: Path) -> str:
    try:
        return plik.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as blad:
        raise BladNarzedzia(f"{plik}: nie da sie odczytac pliku: {blad}") from blad


def _mutanty_shardu(plik: Path) -> list[str]:
    try:
        shard = json.loads(_wczytaj(plik))["shard"]
    except (ValueError, KeyError, TypeError, RecursionError) as blad:
        raise BladNarzedzia(f"{plik}: zly przydzial mutantow: {blad}") from blad
    if not _lista_napisow(shard):
        raise BladNarzedzia(f"{plik}: zly przydzial mutantow: `shard` to nie lista nazw")
    return shard


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    podkomendy = parser.add_subparsers(dest="podkomenda", required=True)
    wyniki = podkomendy.add_parser("wyniki")
    wyniki.add_argument("--przydzial", type=Path, required=True, help="plik JSON z `mutmut-run --przydzial`")
    wyniki.add_argument("--raport", type=Path, required=True, help="wyjscie `mutmut results --all true`")
    sklejenie = podkomendy.add_parser("scal")
    sklejenie.add_argument("--liczba", type=int, required=True, help="liczba shardow")
    sklejenie.add_argument("--katalog", type=Path, required=True, help="katalog plikow shard-N.txt")
    args = parser.parse_args(argv)
    try:
        if args.podkomenda == "scal":
            linie = scal(args.katalog, args.liczba)
        else:
            linie = wyniki_shardu(_wczytaj(args.raport), _mutanty_shardu(args.przydzial))
    except BladNarzedzia as blad:
        print(f"blad: {blad}", file=sys.stderr)
        return 2
    print("\n".join(linie))
    return 0


if __name__ == "__main__":
    sys.exit(main())
