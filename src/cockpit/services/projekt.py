"""Model pliku projektu (.cockpit/project.yaml): stack, tickets i capabilities.

Plik opisuje repozytorium uzytkownika, wiec wczytanie nigdy nie rzuca wyjatku na
bledne dane: zwraca `Projekt` (albo `None`) i liste `Problem` z workflow.py.
Capability to mapa `nazwa: komenda` (D15); komendy nie dzielimy ani nie wykonujemy,
a ich tresci nie wpisujemy do komunikatow (moga zawierac sekret). Tylko ruamel.yaml.
"""

from __future__ import annotations

import io
from collections.abc import Iterator, Mapping, Set
from dataclasses import dataclass
from functools import partial
from itertools import count
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.constructor import DuplicateKeyError, RoundTripConstructor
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
_NIE_DA_SIE_ZAPISAC = "nie da sie zapisac pliku projektu: zmien go recznie"
# odwolania `*kotwica` rozwijaja sie wykladniczo; limit jest daleko ponad limitem rekursji,
# wiec plik odwolujacy sie do siebie nadal jest "za gleboki"
_LIMIT_ELEMENTOW = 100_000
# klucz bedacy lista albo mapa: `str()` rozwinalby w nim wszystkie odwolania
_KLUCZE_ZLOZONE = (tuple, Mapping)
# co ruamel rzuca poza YAMLError przy wartosciach, ktorych nie umie zbudowac albo zapisac
_BLEDY_WARTOSCI = (ValueError, TypeError, OverflowError, KeyError, AttributeError, IndexError, AssertionError)


class BlednyProjekt(BladDziedziny):
    """project.yaml nie da sie zmienic: zly YAML, duplikat klucza, nie mapa (HAR-180)."""


class Projekt(BaseModel):
    stack: list[str] = []
    # surowa konfiguracja zrodla ticketow; jej kszalt ustala BRO-111
    tickets: dict[str, Any] | None = None
    capabilities: dict[str, str] = {}


def _dodaj_referenta(referenci: list[Any], cm: Any) -> None:
    # powtorka (`<<: [*a, *a]`) przychodzi w jednym scaleniu, wiec wystarczy ostatni; skan calosci jest O(n^2)
    if not referenci or referenci[-1] is not cm:
        referenci.append(cm)


class _Konstruktor(RoundTripConstructor):
    """ruamel sklada komunikat o powtorzonym kluczu przez `str()` klucza i obu wartosci,
    co rozwija wszystkie odwolania (HAR-286); tu zglaszamy tylko miejsce w pliku."""

    def flatten_mapping(self, node: Any) -> Any:
        # `add_referent` z ruamel szuka mapy po tresci, co przy `<<` rosnie wykladniczo (HAR-286)
        scalane = super().flatten_mapping(node)
        for mapa in scalane:
            if isinstance(mapa, CommentedMap):
                mapa.add_referent = partial(_dodaj_referenta, mapa._ref)
        return scalane

    def check_mapping_key(self, node: Any, key_node: Any, mapping: Any, key: Any, value: Any) -> bool:
        # haszowanie klucza zlozonego z zagniezdzona kolekcja rosnie wykladniczo (HAR-286)
        if isinstance(key, _KLUCZE_ZLOZONE):
            elementy = (e for para in key.items() for e in para) if isinstance(key, Mapping) else key
            if any(isinstance(e, (tuple, list, Mapping, Set)) for e in elementy):
                raise ValueError("klucz zlozony z kolekcja")
        if key in mapping:
            raise DuplicateKeyError(problem_mark=key_node.start_mark)
        return True

    def check_set_key(self, node: Any, key_node: Any, setting: Any, key: Any) -> None:
        if key in setting:
            raise DuplicateKeyError(problem_mark=key_node.start_mark)


def _yaml() -> YAML:
    """Jedyny parser project.yaml."""
    y = YAML()
    y.Constructor = _Konstruktor
    return y


def _lokalizacja(exc: YAMLError) -> str:
    znacznik = getattr(exc, "problem_mark", None)
    return f" (linia {znacznik.line + 1})" if znacznik is not None else ""


def _nazwa(klucz: Any) -> str:
    if isinstance(klucz, _KLUCZE_ZLOZONE):
        raise ValueError("klucz zlozony")
    return str(klucz)


def _zwykle(wartosc: Any, licznik: Iterator[int] | None = None) -> Any:
    """Zamienia mapy i listy ruamel na zwykle `dict` i `list` (klucze jako napisy).

    Licznik jest jeden na cale rozwiniecie; po przekroczeniu limitu to ValueError."""
    licznik = licznik or count(1)
    if next(licznik) > _LIMIT_ELEMENTOW:
        raise ValueError("za duzo elementow po rozwinieciu odwolan")
    if isinstance(wartosc, dict):
        return {_nazwa(k): _zwykle(v, licznik) for k, v in wartosc.items()}
    if isinstance(wartosc, list):
        return [_zwykle(v, licznik) for v in wartosc]
    return wartosc


def _wczytaj_yaml(y: YAML, tekst: str) -> Any:
    try:
        return y.load(tekst)
    except AssertionError as exc:  # ruamel: `!!omap` z powtorzonym kluczem
        raise ValueError from exc


def _zbuduj(mapa: CommentedMap, *, z_tickets: bool = True) -> tuple[Projekt, list[Problem]]:
    """`z_tickets=False` nie rozwija sekcji `tickets`: komendy od niej nie zaleza."""
    problemy: list[Problem] = []

    stack_surowy = mapa.get("stack", [])
    stack: list[str] = []
    if isinstance(stack_surowy, list) and all(isinstance(s, str) for s in stack_surowy):
        stack = list(stack_surowy)
    else:
        problemy.append(Problem("stack", BLAD_POLA, "stack musi byc lista napisow"))

    tickets = None
    if z_tickets:
        tickets_surowe = mapa.get("tickets")
        if isinstance(tickets_surowe, CommentedMap):
            tickets = _zwykle(tickets_surowe)
        elif "tickets" in mapa:
            problemy.append(Problem("tickets", BLAD_POLA, "tickets musi byc mapa"))

    capabilities_surowe = mapa.get("capabilities")
    capabilities: dict[str, str] = {}
    if isinstance(capabilities_surowe, CommentedMap):
        for nazwa, komenda in capabilities_surowe.items():
            if not isinstance(nazwa, str):
                opis = "capabilities" if isinstance(nazwa, _KLUCZE_ZLOZONE) else str(nazwa)
                problemy.append(Problem(opis, BLEDNA_CAPABILITY, "nazwa capability musi byc napisem"))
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
        mapa = _wczytaj_yaml(_yaml(), tekst)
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
    y = _yaml()
    y.preserve_quotes = True
    y.indent(sequence=4, offset=2)
    y.width = 4096
    return y


def _wczytaj_mape(y: YAML, tekst: str) -> CommentedMap:
    """Mapa z tekstu project.yaml; zly plik to BlednyProjekt (teksty jak w `wczytaj_projekt`)."""
    try:
        mapa = _wczytaj_yaml(y, tekst)
    except RecursionError:
        raise BlednyProjekt(_ZA_GLEBOKO) from None
    except DuplicateKeyError as exc:
        raise BlednyProjekt(f"zduplikowany klucz{_lokalizacja(exc)}") from None
    except YAMLError as exc:
        raise BlednyProjekt(f"niepoprawny YAML{_lokalizacja(exc)}") from None
    except _BLEDY_WARTOSCI:
        # konstrukcja wartosci (np. data 2024-02-30, `!!bool x`), nie skladnia
        raise BlednyProjekt("niepoprawny YAML: niepoprawna wartosc") from None
    if not isinstance(mapa, CommentedMap):
        raise BlednyProjekt("project.yaml musi byc mapa")
    return mapa


def _sekcja_capabilities(mapa: CommentedMap) -> CommentedMap:
    """Sekcja `capabilities`; brak sekcji to pusta mapa, inny ksztalt (takze null) to blad."""
    capabilities = mapa.get("capabilities", CommentedMap())
    if not isinstance(capabilities, CommentedMap):
        raise BlednyProjekt("capabilities musi byc mapa nazwa: komenda")
    return capabilities


def _poprawne_capabilities(mapa: CommentedMap) -> dict[str, str]:
    try:
        return _zbuduj(mapa, z_tickets=False)[0].capabilities
    except ValueError:
        # samotny surogat (pydantic ValidationError) i limit cyfr przy str() ogromnego klucza
        raise BlednyProjekt("niepoprawny YAML: niepoprawna wartosc") from None


def odczytaj_capabilities(tekst: str) -> dict[str, str]:
    """Capabilities z tekstu project.yaml, bez serializacji - funkcja czysta (HAR-278)."""
    mapa = _wczytaj_mape(_yaml_zapisu(), tekst)
    _sekcja_capabilities(mapa)
    return _poprawne_capabilities(mapa)


def zmien_capabilities(tekst: str, zmiany: dict[str, str | None]) -> tuple[str, dict[str, str]]:
    """(nowy tekst project.yaml, capabilities po zmianie) - funkcja czysta, tylko ruamel round-trip.

    Niepusta komenda dodaje albo zmienia capability; pusta (`""`, `None`) usuwa ja, a brak
    capability do usuniecia to nie blad. Reszta pliku (komentarze, kolejnosc kluczy) zostaje.
    Zly plik to BlednyProjekt (teksty jak w `wczytaj_projekt`); capabilities nie sa tu walidowane
    co do dlugosci - to wejscie API."""
    y = _yaml_zapisu()
    mapa = _wczytaj_mape(y, tekst)
    if "capabilities" not in mapa and any(zmiany.values()):
        mapa["capabilities"] = CommentedMap()
    capabilities = _sekcja_capabilities(mapa)
    wyjscie = io.StringIO()
    try:
        for nazwa, komenda in zmiany.items():
            if komenda:
                capabilities[nazwa] = komenda
            else:
                capabilities.pop(nazwa, None)
        po_zmianie = _poprawne_capabilities(mapa)
        y.dump(mapa, wyjscie)
    except RecursionError:
        raise BlednyProjekt(_ZA_GLEBOKO) from None
    except (YAMLError, *_BLEDY_WARTOSCI):
        # ruamel wczytuje, ale nie umie zapisac (np. `+0.e1`, `-0e3`) albo usunac klucza
        # wspoldzielonego przez `<<: *kotwica` (KeyError)
        raise BlednyProjekt(_NIE_DA_SIE_ZAPISAC) from None
    nowy = wyjscie.getvalue()
    usuwane = [nazwa for nazwa, komenda in zmiany.items() if not komenda]
    if usuwane:
        # komenda ze scalenia `<<` wraca po zapisie; surowa sekcja, bo bledny wpis tez sie liczy
        po_zapisie = _sekcja_capabilities(_wczytaj_mape(_yaml_zapisu(), nowy))
        if any(nazwa in po_zapisie for nazwa in usuwane):
            raise BlednyProjekt(_NIE_DA_SIE_ZAPISAC)
    return nowy, po_zmianie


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
