"""Model pliku projektu (.cockpit/project.yaml): stack, tickets i capabilities.

Plik opisuje repozytorium uzytkownika, wiec wczytanie nigdy nie rzuca wyjatku na
bledne dane: zwraca `Projekt` (albo `None`) i liste `Problem` z workflow.py.
Capability to mapa `nazwa: komenda` (D15); komendy nie dzielimy ani nie wykonujemy,
a ich tresci nie wpisujemy do komunikatow (moga zawierac sekret). Tylko ruamel.yaml.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.constructor import DuplicateKeyError
from ruamel.yaml.error import YAMLError

from cockpit.services.errors import BladDziedziny
from cockpit.services.skills import Rejestr
from cockpit.services.workflow import Poziom, Problem, Workflow

PLIK_PROJEKTU = Path(".cockpit") / "project.yaml"

# Kody problemow. Testy dopasowuja sie po nich, nie po tresci komunikatow.
BRAK_PROJEKTU = "brak_projektu"
BLAD_ODCZYTU = "blad_odczytu"
NIEPOPRAWNY_YAML = "niepoprawny_yaml"
ZDUPLIKOWANY_KLUCZ = "zduplikowany_klucz"
NIE_MAPA = "nie_mapa"
BLAD_POLA = "blad_pola"
BLEDNA_CAPABILITY = "bledna_capability"

_ZA_GLEBOKO = "niepoprawny YAML: zbyt gleboko zagniezdzona struktura"


class BlednyProjekt(BladDziedziny):
    """project.yaml nie da sie zmienic: zly YAML, duplikat klucza, nie mapa (HAR-180)."""


class Projekt(BaseModel):
    stack: list[str] = []
    # surowa konfiguracja zrodla ticketow; jej kszalt ustala BRO-111
    tickets: dict[str, Any] | None = None
    capabilities: dict[str, str] = {}


def _lokalizacja(exc: YAMLError) -> str:
    znacznik = getattr(exc, "problem_mark", None)
    return f" (linia {znacznik.line + 1})" if znacznik is not None else ""


def _zwykle(wartosc: Any) -> Any:
    """Zamienia mapy i listy ruamel na zwykle `dict` i `list` (klucze jako napisy)."""
    if isinstance(wartosc, dict):
        return {str(k): _zwykle(v) for k, v in wartosc.items()}
    if isinstance(wartosc, list):
        return [_zwykle(v) for v in wartosc]
    return wartosc


def _wczytaj_yaml(y: YAML, tekst: str) -> Any:
    try:
        return y.load(tekst)
    except AssertionError as exc:  # ruamel: `!!omap` z powtorzonym kluczem
        raise ValueError from exc


def _zbuduj(mapa: CommentedMap) -> tuple[Projekt, list[Problem]]:
    problemy: list[Problem] = []

    stack_surowy = mapa.get("stack", [])
    stack: list[str] = []
    if isinstance(stack_surowy, list) and all(isinstance(s, str) for s in stack_surowy):
        stack = list(stack_surowy)
    else:
        problemy.append(Problem("stack", BLAD_POLA, "stack musi byc lista napisow"))

    tickets_surowe = mapa.get("tickets")
    tickets = None
    if isinstance(tickets_surowe, CommentedMap):
        tickets = _zwykle(tickets_surowe)
    elif "tickets" in mapa:
        problemy.append(Problem("tickets", BLAD_POLA, "tickets musi byc mapa"))

    capabilities_surowe = mapa.get("capabilities")
    capabilities: dict[str, str] = {}
    if isinstance(capabilities_surowe, CommentedMap):
        for nazwa, komenda in capabilities_surowe.items():
            if not isinstance(nazwa, str):
                problemy.append(Problem(str(nazwa), BLEDNA_CAPABILITY, "nazwa capability musi byc napisem"))
            elif not isinstance(komenda, str) or not komenda.strip():
                opis = "pusta" if isinstance(komenda, str) else f"typu {type(komenda).__name__}"
                # samotny surogat w nazwie wywrocilby kodowanie odpowiedzi JSON
                nazwa = nazwa.encode("utf-8", "backslashreplace").decode("utf-8")
                problemy.append(
                    Problem(nazwa, BLEDNA_CAPABILITY, f"komenda capability {nazwa} musi byc niepustym napisem ({opis})")
                )
            else:
                capabilities[nazwa] = komenda
    elif "capabilities" in mapa:
        problemy.append(Problem("capabilities", BLAD_POLA, "capabilities musi byc mapa nazwa: komenda"))

    return Projekt(stack=stack, tickets=tickets, capabilities=capabilities), problemy


def wczytaj_projekt(repo: Path) -> tuple[Projekt | None, list[Problem]]:
    """Wczytuje projekt. Brak pliku to `Projekt()` z ostrzezeniem; `None` tylko przy bledzie calego pliku."""
    try:
        tekst = (repo / PLIK_PROJEKTU).read_bytes().decode("utf-8")
    except FileNotFoundError:
        return Projekt(), [
            Problem(None, BRAK_PROJEKTU, f"brak pliku {PLIK_PROJEKTU.as_posix()}", Poziom.ostrzezenie)
        ]
    except (OSError, UnicodeDecodeError) as exc:
        return None, [Problem(None, BLAD_ODCZYTU, f"nie mozna odczytac pliku projektu: {exc}")]

    try:
        mapa = _wczytaj_yaml(YAML(), tekst)
        if not isinstance(mapa, CommentedMap):
            return None, [Problem(None, NIE_MAPA, "project.yaml musi byc mapa")]
        return _zbuduj(mapa)
    except RecursionError:
        return None, [Problem(None, NIEPOPRAWNY_YAML, _ZA_GLEBOKO)]
    except DuplicateKeyError as exc:
        return None, [Problem(None, ZDUPLIKOWANY_KLUCZ, f"zduplikowany klucz{_lokalizacja(exc)}")]
    except YAMLError as exc:
        return None, [Problem(None, NIEPOPRAWNY_YAML, f"niepoprawny YAML{_lokalizacja(exc)}")]
    except (ValueError, TypeError, OverflowError, KeyError, IndexError, AttributeError):
        # konstrukcja wartosci (data 2024-02-30, `!!bool x`, `!!set x`, `!!int 0b`), nie skladnia
        return None, [Problem(None, NIEPOPRAWNY_YAML, "niepoprawny YAML: niepoprawna wartosc")]


def _yaml_zapisu() -> YAML:
    """Round-trip jak `skills._yaml()`, z szerokoscia, przy ktorej dluga komenda zostaje w jednej linii."""
    y = YAML()
    y.preserve_quotes = True
    y.indent(sequence=4, offset=2)
    y.width = 4096
    return y


def zmien_capabilities(tekst: str, zmiany: dict[str, str | None]) -> tuple[str, dict[str, str]]:
    """(nowy tekst project.yaml, capabilities po zmianie) - funkcja czysta, tylko ruamel round-trip.

    Niepusta komenda dodaje albo zmienia capability; pusta (`""`, `None`) usuwa ja, a brak
    capability do usuniecia to nie blad. Reszta pliku (komentarze, kolejnosc kluczy) zostaje.
    Zly plik to BlednyProjekt (teksty jak w `wczytaj_projekt`); capabilities nie sa tu walidowane
    co do dlugosci - to wejscie API."""
    y = _yaml_zapisu()
    try:
        mapa = _wczytaj_yaml(y, tekst)
    except RecursionError:
        raise BlednyProjekt(_ZA_GLEBOKO) from None
    except DuplicateKeyError as exc:
        raise BlednyProjekt(f"zduplikowany klucz{_lokalizacja(exc)}") from None
    except YAMLError as exc:
        raise BlednyProjekt(f"niepoprawny YAML{_lokalizacja(exc)}") from None
    except (ValueError, TypeError, OverflowError, KeyError, IndexError, AttributeError):
        # konstrukcja wartosci (data 2024-02-30, `!!bool x`, `!!set x`, `!!int 0b`), nie skladnia
        raise BlednyProjekt("niepoprawny YAML: niepoprawna wartosc") from None
    if not isinstance(mapa, CommentedMap):
        raise BlednyProjekt("project.yaml musi byc mapa")
    if "capabilities" not in mapa and any(zmiany.values()):
        mapa["capabilities"] = CommentedMap()
    capabilities = mapa.get("capabilities", CommentedMap())
    if not isinstance(capabilities, CommentedMap):
        raise BlednyProjekt("capabilities musi byc mapa nazwa: komenda")
    for nazwa, komenda in zmiany.items():
        if komenda:
            capabilities[nazwa] = komenda
        else:
            capabilities.pop(nazwa, None)
    wyjscie = io.StringIO()
    try:
        y.dump(mapa, wyjscie)
        po_zmianie = _zbuduj(mapa)[0].capabilities
    except RecursionError:   # alias do samego siebie parsuje sie, pada dopiero przy przejsciu
        raise BlednyProjekt(_ZA_GLEBOKO) from None
    # samotny surogat (pydantic) albo klucz 0x... nie do zapisania; `from None`, bo blad niesie tresc
    except ValueError:
        raise BlednyProjekt("niepoprawny YAML: niepoprawna wartosc") from None
    return wyjscie.getvalue(), po_zmianie


@dataclass(frozen=True)
class Pominiecie:
    """Krok pominiety z braku capability projektu (to nie blad).

    Nie mylic z `skills.Pominiety` (pominiety plik skilla przy rozstrzyganiu
    rejestru) - to inny byt. `powod` to tekst dla czlowieka; kod stanu
    `brak_capability` przypisze silnik (BRO-104).
    """

    krok: str
    powod: str
    brakujace: tuple[str, ...]


def pominiete_kroki(workflow: Workflow, rejestr: Rejestr, projekt: Projekt) -> list[Pominiecie]:
    """Kroki, ktorych skill wymaga capability nieobecnej w projekcie, w kolejnosci krokow.

    Funkcja czysta: bez I/O i bez wyjatkow dla brakujacej capability. Kroki z nieznanym
    skillem oraz kroki z `workflow.niepoprawne` pomija, bo zglasza je `waliduj_workflow`.
    Nie przenosi pominiecia na kroki zalezne: o losie kroku, ktorego wejscie pochodzi
    z kroku pominietego, decyduje silnik (BRO-104).
    """
    wynik: list[Pominiecie] = []
    for krok in workflow.kroki:
        skill = rejestr.skille.get(krok.skill)
        if skill is None:
            continue
        brakujace = tuple(c for c in skill.needs if c not in projekt.capabilities)
        if brakujace:
            wynik.append(Pominiecie(krok.id, f"brak capability {', '.join(brakujace)}", brakujace))
    return wynik
