"""Walidator niezmiennikow na czystych funkcjach (HAR-6).

Bez bazy i bez I/O poza migawka katalogu. Funkcje zwracaja Naruszenie albo liste
Naruszen; rzucanie wyjatku (NaruszonyNiezmiennik) to decyzja wywolujacego.
Model workflow powstaje w BRO-102 - stale kluczy ponizej moga sie zmienic.

Egzekwowane na sciezce wykonania sa wylacznie sprawdzenia wskazane w EGZEKWOWANE.
Pozostale istnieja, ale nie sa podlaczone do punktow wejscia (cockpit.__main__,
runner.__main__): waliduj_workflow (walidator workflow poza zakresem M1.0, BRO-99)
oraz runner/krok.py i runner/worktree.py, ktore wolaja sprawdzenia, ale nie sa
osiagalne z runner.__main__.

HAR-175: no_git_write egzekwuje straz roli (runner/straz_roli.py, hook PreToolUse
uruchamiany przez Claude Code jako osobny proces, wiec bez wejscia z runner.__main__);
reviewer_readonly egzekwuje runner/krok.py (migawka katalogu po kroku). Frontmatter
SKILL.md przechodzi przez waliduj_definicje w cockpit/services/skills.py.
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .invariants import Niezmiennik, Rola, Tier, profil_roli

KLUCZ_ROLI = "role"
KLUCZ_TIERU = "tier"
KLUCZ_MODELU = "model"
KLUCZE_ZAPISU = ("write", "zapis", "can_write")
KLUCZE_KOMENDY = ("command", "run")  # klucz komendy nie jest jeszcze ustalony
KLUCZE_DEFINICJI = frozenset({KLUCZ_ROLI, KLUCZ_TIERU, KLUCZ_MODELU, *KLUCZE_ZAPISU, *KLUCZE_KOMENDY})

# Domyslny prefiks linii werdyktu w artefakcie skilla (HAR-177).
PREFIKS_WERDYKTU = "WERDYKT:"
# Jedyny wyjatek migawki recenzenta (WYJATKI_MIGAWKI w runner/krok.py): skille skopiowane przez
# runner (HAR-5). Raporty naprawy silnika nie sa wyjatkiem: silnik zglasza wlasne zapisy (HAR-272).
# Uzywaja tego katalogu skills.py (materializacja), agent.py (sciezka w prompcie) i krok.py (migawka).
KATALOG_SKILLI_RUNU = Path(".cockpit") / "_run" / "skills"

_PRAWDA = frozenset({"true", "yes", "tak", "on", "1"})
# opcje globalne gita, ktore biora argument w osobnym tokenie
_OPCJE_Z_ARGUMENTEM = frozenset({"-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"})
_ZAPIS_GITA = frozenset({"commit", "push"})
_ZNAKI_POWLOKI = str.maketrans({c: " " for c in ";&|()`'\"\n\r"})


@dataclass(frozen=True)
class Naruszenie:
    niezmiennik: Niezmiennik
    szczegol: str

    def __str__(self) -> str:
        nazwa = f"niezmiennik {self.niezmiennik.value}"
        return f"{nazwa}: {self.szczegol}" if self.szczegol else nazwa


@dataclass(frozen=True)
class KontraktWerdyktu:
    """Kontrakt werdyktu skilla (`verdict` we frontmatterze): linia, prefiks, wartosci."""

    pass_: tuple[str, ...]
    fail: tuple[str, ...] = ()
    line: int = 1
    prefix: str = PREFIKS_WERDYKTU


@dataclass(frozen=True)
class Werdykt:
    wartosc: str     # wartosc w brzmieniu z kontraktu (z listy), nie z pliku
    zdany: bool      # True = z listy pass, False = z listy fail


def _daje_zapis(wartosc: Any) -> bool:
    if wartosc is True:
        return True
    if isinstance(wartosc, str):
        return wartosc.strip().lower() in _PRAWDA
    if isinstance(wartosc, (int, float)) and not isinstance(wartosc, bool):
        return wartosc != 0
    return False


def _tekst_komendy(wartosc: Any) -> str | None:
    if isinstance(wartosc, str):
        return wartosc
    if isinstance(wartosc, (list, tuple)) and all(isinstance(e, str) for e in wartosc):
        return " ".join(wartosc)
    return None


def _to_git(token: str) -> bool:
    return token.rsplit("/", 1)[-1] == "git"


def _zapis_do_gita(komenda: str) -> bool:
    # WHY: komenda to wejscie uzytkownika; `bash -c "git push"` czy `cd r&&git push`
    # kleja git z cudzyslowem lub separatorem, wiec znaki powloki traktujemy jak spacje.
    tokeny = komenda.lower().translate(_ZNAKI_POWLOKI).split()
    for i, token in enumerate(tokeny):
        if not _to_git(token):
            continue
        j = i + 1
        while j < len(tokeny) and tokeny[j].startswith("-"):
            j += 2 if tokeny[j] in _OPCJE_Z_ARGUMENTEM else 1
        if j < len(tokeny) and tokeny[j] in _ZAPIS_GITA:
            return True
    return False


def _opis_wartosci(wartosc: Any) -> str:
    # nie-napis tylko z typu: `repr` rekurencji albo liczby 0x... potrafi rzucic
    return repr(wartosc) if isinstance(wartosc, str) else f"typu {type(wartosc).__name__}"


def waliduj_definicje(definicja: Mapping[str, Any]) -> list[Naruszenie]:
    """Sprawdza definicje kroku: role_binding, reviewer_readonly, no_git_write. Nie rzuca."""
    wynik: list[Naruszenie] = []

    rola: Rola | None = None
    if KLUCZ_ROLI in definicja:
        surowa = definicja[KLUCZ_ROLI]
        try:
            if not isinstance(surowa, str):
                raise ValueError
            rola = Rola(surowa)
        except ValueError:
            wynik.append(Naruszenie(
                Niezmiennik.role_binding,
                f"nieznana rola {_opis_wartosci(surowa)} - dozwolone: {', '.join(r.value for r in Rola)}",
            ))

    obecne = [k for k in KLUCZE_ZAPISU if k in definicja]
    for klucz in obecne:
        wynik.append(Naruszenie(
            Niezmiennik.role_binding,
            f"klucz '{klucz}' jest niedozwolony - prawo zapisu wynika z roli, nie z osobnego klucza",
        ))
    if (
        rola is not None
        and rola == Rola.reviewer
        and not profil_roli(rola).zapis
        and any(_daje_zapis(definicja[k]) for k in obecne)
    ):
        wynik.append(Naruszenie(
            Niezmiennik.reviewer_readonly,
            "recenzent nie dostaje prawa zapisu w zadnym backendzie",
        ))

    wskazowka = "model ustawia sie w profilu backendu u runnera (BRO-98), nie w workflow"
    if KLUCZ_MODELU in definicja:
        wynik.append(Naruszenie(
            Niezmiennik.role_binding, f"klucz '{KLUCZ_MODELU}' jest niedozwolony - {wskazowka}"
        ))
    if KLUCZ_TIERU in definicja:
        surowy = definicja[KLUCZ_TIERU]
        try:
            if not isinstance(surowy, str):
                raise ValueError
            tier = Tier(surowy)
        except ValueError:
            wynik.append(Naruszenie(
                Niezmiennik.role_binding,
                f"tier {_opis_wartosci(surowy)} nie jest tierem ({', '.join(t.value for t in Tier)}) - {wskazowka}",
            ))
        else:
            if rola is not None and tier != profil_roli(rola).tier:
                wynik.append(Naruszenie(
                    Niezmiennik.role_binding,
                    f"tier {tier.value} nie pasuje do roli {rola.value} "
                    f"(rola ustawia tier {profil_roli(rola).tier.value})",
                ))

    for klucz in KLUCZE_KOMENDY:
        if klucz not in definicja:
            continue
        komenda = _tekst_komendy(definicja[klucz])
        if komenda is not None and _zapis_do_gita(komenda):
            wynik.append(Naruszenie(
                Niezmiennik.no_git_write,
                f"silnik nie commituje ani nie pushuje: git w komendzie '{komenda}'",
            ))
    return wynik


# --- reviewer_readonly: migawka katalogu ------------------------------------

Migawka = Mapping[str, str]


def _wyjatek(rel: Path, wyjatki: Sequence[Path]) -> bool:
    """Sciezka lezy pod wyjatkiem bez wzorca (przedrostek segmentow) albo pasuje do wyjatku
    z wzorcem fnmatch (`*`, `?`, `[` w segmencie) co do liczby segmentow: wyjatek z wzorcem
    opisuje plik, wiec nie obejmuje tego, co lezy pod sciezka o takiej nazwie."""
    for w in wyjatki:
        if not w.parts:
            continue
        wzorzec = any(set("*?[") & set(s) for s in w.parts)
        if len(rel.parts) < len(w.parts) or (wzorzec and len(rel.parts) != len(w.parts)):
            continue
        if all(fnmatch.fnmatchcase(r, s) for r, s in zip(rel.parts, w.parts)):
            return True
    return False


def migawka(katalog: Path, wyjatki: Sequence[Path] = ()) -> Migawka:
    """Sciezka wzgledna (POSIX) -> sha256 tresci. `.git` pomijany zawsze.

    git status przepisuje .git/index, wiec .git/ nie jest zmiana pracy recenzenta.
    Dowiazania symboliczne: hash tekstu celu, nie sledzimy ich.
    Katalog nieczytelny albo nieistniejacy to `OSError`, nie pusta migawka: pusty wynik
    wygladalby jak "nic sie nie zmienilo" (evidence_required).
    """
    wynik: dict[str, str] = {}

    def przy_bledzie(blad: OSError) -> None:
        raise blad

    for korzen, katalogi, pliki in os.walk(katalog, onerror=przy_bledzie, followlinks=False):
        katalogi[:] = [d for d in katalogi if d != ".git"]
        dowiazane = [d for d in katalogi if os.path.islink(os.path.join(korzen, d))]
        katalogi[:] = [d for d in katalogi if d not in dowiazane]
        for nazwa in [*pliki, *dowiazane]:
            if nazwa == ".git":
                continue
            pelna = Path(korzen, nazwa)
            rel = pelna.relative_to(katalog)
            if _wyjatek(rel, wyjatki):
                continue
            if pelna.is_symlink():
                dane = os.readlink(pelna).encode()
            elif pelna.is_file():
                dane = pelna.read_bytes()
            else:
                continue
            wynik[rel.as_posix()] = hashlib.sha256(dane).hexdigest()
    return wynik


def sprawdz_tylko_odczyt(
    przed: Migawka, katalog: Path, wyjatki: Sequence[Path] = (),
    zgloszone: AbstractContextManager[Migawka] = nullcontext({}),
) -> Naruszenie | None:
    """Katalog po kroku recenzenta ma byc taki jak przed. Podpiecie: BRO-104/BRO-108.

    `zgloszone` oddaje cudze zapisy od migawki `przed` (nakladane na nia) i trzyma ich pisarza
    przez czas migawki `po`, zeby obraz dysku i zgloszenia byly z tej samej chwili.
    """
    with zgloszone as zapisy:
        po = migawka(katalog, wyjatki)
    przed = {**przed, **zapisy}
    grupy = (
        ("nowe", sorted(set(po) - set(przed))),
        ("usuniete", sorted(set(przed) - set(po))),
        ("zmienione", sorted(k for k in set(przed) & set(po) if przed[k] != po[k])),
    )
    opisy = [f"{etykieta}: {', '.join(sciezki)}" for etykieta, sciezki in grupy if sciezki]
    if not opisy:
        return None
    return Naruszenie(Niezmiennik.reviewer_readonly, "; ".join(opisy))


# --- pozostale niezmienniki -------------------------------------------------

def sprawdz_decyzje(krok_ma_approval: bool, decyzja: str | None) -> Naruszenie | None:
    if krok_ma_approval and (decyzja is None or not decyzja.strip()):
        return Naruszenie(
            Niezmiennik.approval_required, "krok z approval czeka na decyzje czlowieka"
        )
    return None


def sprawdz_katalog_runu(run_dir: Path, repo: Path) -> Naruszenie | None:
    """run_dir (logi, wyniki, werdykty runu) nie lezy w repozytorium uzytkownika.

    To nie dotyczy `KATALOG_SKILLI_RUNU` - materializacja skilli z HAR-5 jest
    swiadomym wyjatkiem i nie jest run_dir.
    """
    r, k = run_dir.resolve(), repo.resolve()
    if r == k or k in r.parents:
        return Naruszenie(
            Niezmiennik.run_dir_outside_repo,
            f"katalog runu {run_dir} lezy w repozytorium {repo}",
        )
    return None


def sprawdz_pomiar(cost_usd: float | None, cost_source: str) -> Naruszenie | None:
    """`unavailable` wtedy i tylko wtedy, gdy kosztu brak; zrodlo spoza listy to naruszenie."""
    if cost_source not in ("measured", "unavailable"):
        return Naruszenie(
            Niezmiennik.measured_or_null,
            f"zrodlo kosztu {cost_source!r} spoza listy: measured, unavailable",
        )
    if cost_usd == 0.0 and cost_source == "unavailable":
        # BRO-87: zero znaczy ZMIERZONE zero. Brak pomiaru to None.
        return Naruszenie(
            Niezmiennik.measured_or_null,
            "koszt 0 przy zrodle 'unavailable' - brak pomiaru zapisz jako None",
        )
    if cost_usd is not None and cost_source == "unavailable":
        return Naruszenie(
            Niezmiennik.measured_or_null,
            f"koszt {cost_usd} przy zrodle 'unavailable' - zrodlo 'unavailable' oznacza brak kosztu",
        )
    if cost_usd is None and cost_source == "measured":
        return Naruszenie(
            Niezmiennik.measured_or_null,
            "zrodlo 'measured' bez kosztu - brak pomiaru to zrodlo 'unavailable'",
        )
    return None


def dowod_z_komendy(stdout: str) -> Naruszenie | None:
    if not stdout.strip():
        return Naruszenie(Niezmiennik.evidence_required, "komenda nie zwrocila zadnego wyniku")
    return None


def dowod_z_pliku(plik: Path) -> Naruszenie | None:
    if not plik.is_file():
        return Naruszenie(Niezmiennik.evidence_required, f"brak pliku dowodu: {plik}")
    if not plik.read_text(errors="replace").strip():
        return Naruszenie(Niezmiennik.evidence_required, f"plik dowodu jest pusty: {plik}")
    return None


def _naruszenie_werdyktu(szczegol: str) -> Naruszenie:
    return Naruszenie(Niezmiennik.evidence_required, szczegol)


def sprawdz_werdykt(plik: Path, kontrakt: KontraktWerdyktu) -> Werdykt | Naruszenie:
    """Linia werdyktu artefaktu wedlug kontraktu skilla.

    Linia nr `kontrakt.line` (od 1) musi zaczynac sie od prefiksu, a reszta rownac sie
    (casefold) elementowi `pass_` albo `fail`; wartosc w wyniku jest z kontraktu. Brak
    czytelnego pliku, brak linii, zly prefiks i wartosc spoza list to `evidence_required`
    (komunikat bez echa wartosci z pliku)."""
    try:
        # mutant UTF-8 jest rownowazny (nazwa kodeka bez rozroznienia wielkosci liter);
        # brak encoding chroni reczny mutant
        linie = plik.read_text(encoding="utf-8").splitlines()  # pragma: no mutate
    except (OSError, UnicodeDecodeError):
        return _naruszenie_werdyktu(f"nie da się odczytać werdyktu z {plik.name}")
    if len(linie) < kontrakt.line:
        return _naruszenie_werdyktu(f"brak linii werdyktu {kontrakt.line} w {plik.name}")
    linia = linie[kontrakt.line - 1].strip().casefold()
    prefiks = kontrakt.prefix.casefold()
    if not linia.startswith(prefiks):
        return _naruszenie_werdyktu(
            f"linia {kontrakt.line} w {plik.name} nie zaczyna się od {kontrakt.prefix}")
    wartosc = linia[len(prefiks):].strip()
    for dozwolone, zdany in ((kontrakt.pass_, True), (kontrakt.fail, False)):
        for kandydat in dozwolone:
            if kandydat.casefold() == wartosc:
                return Werdykt(kandydat, zdany)
    return _naruszenie_werdyktu(f"werdykt spoza kontraktu w {plik.name}")


SPRAWDZENIA: Mapping[Niezmiennik, tuple[Callable[..., Any], ...]] = MappingProxyType({
    Niezmiennik.role_binding: (waliduj_definicje,),
    Niezmiennik.reviewer_readonly: (waliduj_definicje, sprawdz_tylko_odczyt),
    Niezmiennik.approval_required: (sprawdz_decyzje,),
    Niezmiennik.no_git_write: (waliduj_definicje,),
    Niezmiennik.run_dir_outside_repo: (sprawdz_katalog_runu,),
    Niezmiennik.measured_or_null: (sprawdz_pomiar,),
    Niezmiennik.evidence_required: (dowod_z_komendy, dowod_z_pliku, sprawdz_werdykt),
})

# Punkty wywolania "modul:funkcja" osiagalne z cockpit.__main__ i runner.__main__.
# Test w tests/test_warstwy.py pilnuje, ze punkt faktycznie wola sprawdzenie.
EGZEKWOWANE: Mapping[Niezmiennik, tuple[str, ...]] = MappingProxyType({
    Niezmiennik.measured_or_null: ("cockpit.services.runs:zapisz_zdarzenie",),
    Niezmiennik.no_git_write: ("runner.straz_roli:decyzja",),
    Niezmiennik.reviewer_readonly: ("runner.krok:wykonaj_krok",),
    Niezmiennik.evidence_required: ("runner.krok:wykonaj_krok", "runner.dowody:_wykonaj_komende"),
})
