#!/usr/bin/env python3
"""Testy powiazane ze zmiana zamiast pelnego zestawu; pelny zestaw idzie raz, w CI na PR.

2026-12-29: sesja robila mediane 6,5 pelnych przebiegow na ticket (ok. 62 min), a CI i tak powtarzalo komplet.
Wybor: zmienione pliki testow oraz testy, ktorych tresc wymienia nazwe zmienionego pliku. Kazda watpliwosc
(zmiana wspolnej konfiguracji testow, plik bez pasujacego testu, zero wybranych) = pelny zestaw.

Wywolanie: python testy_zmian.py [--baza origin/main] -- <komenda testow>; sciezki sa dopisywane na koncu komendy.
Kod wyjscia: kod komendy testow; 2 = brak dowodu (git zawiodl); 64 = blad uzycia.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

WSPOLNE = {"tests/conftest.py", "pyproject.toml"}
BEZ_TESTU = (".md", ".txt")   # dokument bez testu, ktory go czyta, nie wymusza pelnego zestawu


def git(*a):
    r = subprocess.run(["git", *a], capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[:200])
    return r.stdout


def zmienione(baza):
    sha = git("merge-base", "HEAD", baza).strip()
    wynik = git("diff", "--name-only", "--no-renames", "-z", sha) + git("ls-files", "-z", "--others", "--exclude-standard")
    return sorted({p for p in wynik.split("\0") if p})


def wybierz(pliki, testy):
    """pliki: zmienione sciezki, testy: {sciezka: tresc}. -> (posortowane testy albo None = pelny zestaw, powod)."""
    wybrane = set()
    for p in pliki:
        if p in WSPOLNE:
            return None, f"zmieniona wspolna konfiguracja: {p}"
        if p in testy:
            wybrane.add(p)
            continue
        sciezka = Path(p)
        if p.startswith(("web/", "tests/e2e/")):
            continue   # sprawdza je job e2e w CI, ten zestaw ich nie obejmuje
        if sciezka.suffix == ".py":
            nazwa = sciezka.parent.name if sciezka.stem == "__init__" else sciezka.stem
        else:
            nazwa = sciezka.name
        wzor = re.compile(rf"(?<!\w){re.escape(nazwa)}(?!\w)")
        pasujace = {t for t, tresc in testy.items() if wzor.search(tresc)}
        if not pasujace and sciezka.suffix not in BEZ_TESTU:
            return None, f"zaden test nie wymienia pliku {p}"
        wybrane |= pasujace
    return (sorted(wybrane), "") if wybrane else (None, "zaden test nie pasuje do zmiany")


def main(a):
    if "--" not in a:
        print(__doc__, file=sys.stderr)
        return 64
    opcje, komenda = a[:a.index("--")], a[a.index("--") + 1:]
    if not komenda or opcje and (len(opcje) != 2 or opcje[0] != "--baza"):
        return 64
    try:
        os.chdir(git("rev-parse", "--show-toplevel").strip())
        pliki = zmienione(opcje[1] if opcje else "origin/main")
        testy = {str(p): p.read_text(encoding="utf-8") for p in Path("tests").glob("**/test_*.py") if "e2e" not in p.parts}
    except (OSError, UnicodeDecodeError, RuntimeError, subprocess.TimeoutExpired) as e:
        print(f"testy_zmian: brak dowodu: {e}", file=sys.stderr)
        return 2
    wybrane, powod = wybierz(pliki, testy)
    print(f"TESTY-ZMIAN: pelny zestaw ({powod})" if wybrane is None else
          f"TESTY-ZMIAN: {len(wybrane)} z {len(testy)} plikow: {' '.join(wybrane)}", flush=True)
    return subprocess.run([*komenda, *(wybrane or [])]).returncode   # limit czasu trzyma bramka i tools/testy.py


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
