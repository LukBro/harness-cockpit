"""Model pliku workflow (.cockpit/workflows/<nazwa>.yaml) i zapis round-trip.

Plik jest zapisywany z kanwy, wiec komentarze, kolejnosc kluczy i cudzyslowy
musza przetrwac zapis. Dlatego sama `CommentedMap` z ruamel.yaml zostaje przy
modelu, a zmiany modelu nanosimy na nia w miejscu. Tylko ruamel.yaml, nigdy pyyaml.

Wczytanie nigdy nie rzuca wyjatku na bledne dane: zwraca liste `Problem`.
`Problem` jest wspolnym typem wyniku dla kanwy, ktora pokazuje wszystkie bledy naraz.
"""

from __future__ import annotations

import hashlib
import io
import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, PrivateAttr, ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq, TaggedScalar
from ruamel.yaml.constructor import DuplicateKeyError
from ruamel.yaml.error import YAMLError
from ruamel.yaml.tokens import ScalarToken

from .errors import NiespojneDane

# Kody problemow. Kanwa i testy dopasowuja sie po nich, nie po tresci komunikatow.
NIEPOPRAWNY_YAML = "niepoprawny_yaml"
ZDUPLIKOWANY_KLUCZ = "zduplikowany_klucz"
BRAK_KROKOW = "brak_krokow"
BLAD_POLA = "blad_pola"
BRAK_SKILLA = "brak_skilla"
BLAD_ODCZYTU = "blad_odczytu"
BLAD_POZYCJI = "blad_pozycji"

# najwiecej krokow i zaleznosci kroku w strukturze z kanwy (HAR-279)
LIMIT_LISTY_STRUKTURY = 1000

_BRAK = object()


class Poziom(StrEnum):
    blad = "blad"
    ostrzezenie = "ostrzezenie"


@dataclass(frozen=True)
class Problem:
    """Jeden problem znaleziony w pliku. `krok=None` oznacza problem calego pliku."""

    krok: str | None
    kod: str
    komunikat: str
    poziom: Poziom = Poziom.blad


def ma_bledy(problemy: list[Problem]) -> bool:
    """Prawda, gdy na liscie jest choc jeden problem poziomu `blad`."""
    return any(p.poziom == Poziom.blad for p in problemy)


class OnFail(BaseModel):
    retry: str
    max: int = Field(ge=1, strict=True)


class Krok(BaseModel):
    """Krok workflow. Nieznane klucze ignorujemy tutaj; odrzuca je walidator (HAR-9).

    Typy `int` i `bool` sa scisle: `fanout: true` ani `fanout: "3"` nie sa liczba,
    a w YAML-u latwo je wpisac przez przypadek ("yes", "1" przeszloby jako bool).

    Krok ma `skill` (agent) albo `system` (krok silnika bez agenta, HAR-176). Brak obu
    zglasza `wczytaj_workflow` (BRAK_SKILLA), oba naraz walidator (`skill_i_system`).
    """

    id: str
    skill: str | None = None
    system: str | None = None
    # nazwa capability z project.yaml dla kroku `system: check` (HAR-177)
    capability: str | None = None
    needs: list[str] = []
    fanout: int = Field(default=1, ge=1, strict=True)
    consensus: int | None = Field(default=None, ge=1, strict=True)
    foreach: str | None = None
    approval: bool = Field(default=False, strict=True)
    optional: bool = Field(default=False, strict=True)
    require_distinct_vendors: bool = Field(default=False, strict=True)
    on_fail: OnFail | None = None
    # budzet kroku w USD i limit tur agenta (HAR-174); strict odrzuca bool i napis,
    # allow_inf_nan=False nieskonczonosc i NaN; int z YAML-u (`budget_usd: 5`) przechodzi
    budget_usd: float | None = Field(default=None, gt=0, strict=True, allow_inf_nan=False)
    max_turns: int | None = Field(default=None, ge=1, strict=True)
    # przezyly mutant oblewa krok `check` z capability mutate_diff (HAR-168); domyslnie tylko raport
    fail_on_survivors: bool = Field(default=False, strict=True)


_POLA_KROKU = [nazwa for nazwa in Krok.model_fields if nazwa != "id"]


class Workflow(BaseModel):
    nazwa: str
    kroki: list[Krok]
    # id krokow, ktorych pola nie przeszly walidacji typow (HAR-8 traktuje je jako istniejace)
    niepoprawne: list[str] = []

    _mapa: CommentedMap = PrivateAttr()
    _bajty: bytes = PrivateAttr()
    _migawka: dict[str, Any] = PrivateAttr()
    _plik: Path = PrivateAttr()

    def surowy_krok(self, id_kroku: str) -> CommentedMap:
        """Surowa mapa kroku z pliku (z nieznanymi kluczami) dla walidatora."""
        for klucz, wartosc in self._mapa["steps"].items():
            if str(klucz) == id_kroku:
                return wartosc
        raise KeyError(id_kroku)

    def _zmieniony(self) -> bool:
        return self.model_dump() != self._migawka


def _nowy_yaml() -> YAML:
    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.width = 4096
    return yaml


def _lokalizacja(exc: YAMLError) -> str:
    znacznik = getattr(exc, "problem_mark", None)
    return f" (linia {znacznik.line + 1})" if znacznik is not None else ""


def _problemy_kroku(id_kroku: str, exc: ValidationError) -> list[Problem]:
    problemy = []
    for blad in exc.errors():
        sciezka = ".".join(str(c) for c in blad["loc"])
        problemy.append(Problem(id_kroku, BLAD_POLA, f"{sciezka}: {blad['msg']}"))
    return problemy


def _zbuduj_kroki(
    kroki_surowe: CommentedMap,
) -> tuple[list[Krok], list[str], list[Problem]] | Problem:
    """Zwraca kroki i problemy pol albo `Problem` calego pliku (kolizja id po rzutowaniu na str)."""
    problemy: list[Problem] = []
    kroki: list[Krok] = []
    niepoprawne: list[str] = []
    widziane: set[str] = set()
    for klucz, surowy in kroki_surowe.items():
        id_kroku = str(klucz)
        if id_kroku in widziane:
            return Problem(None, ZDUPLIKOWANY_KLUCZ, f"zduplikowany klucz kroku: {id_kroku}")
        widziane.add(id_kroku)
        if not isinstance(surowy, CommentedMap):
            problemy.append(Problem(id_kroku, BLAD_POLA, "krok musi byc mapa pol"))
            niepoprawne.append(id_kroku)
            continue
        # klucze nie-napisy zostaja tylko w surowej mapie (HAR-9); nie sa kwargs ani problemem
        pola = {k: v for k, v in surowy.items() if isinstance(k, str)}
        brak_skilla = pola.get("skill") is None and pola.get("system") is None
        if brak_skilla:
            problemy.append(Problem(id_kroku, BRAK_SKILLA, "krok nie ma pola skill ani system"))
        try:
            krok = Krok.model_validate({**pola, "id": id_kroku})
        except ValidationError as exc:
            problemy.extend(_problemy_kroku(id_kroku, exc))
            niepoprawne.append(id_kroku)
            continue
        if brak_skilla:
            niepoprawne.append(id_kroku)
            continue
        kroki.append(krok)
    return kroki, niepoprawne, problemy


def wczytaj_workflow(plik: Path) -> tuple[Workflow | None, list[Problem]]:
    """Wczytuje workflow. `None` tylko gdy plik jest nieczytelny albo nie ma mapy `steps`."""
    try:
        bajty = plik.read_bytes()
        tekst = bajty.decode()
    except (OSError, UnicodeDecodeError) as exc:
        return None, [Problem(None, BLAD_ODCZYTU, f"nie mozna odczytac pliku: {exc}")]
    return _zbuduj_workflow(tekst, bajty, plik)


def wczytaj_workflow_z_tekstu(tekst: str) -> tuple[Workflow | None, list[Problem]]:
    """Wczytuje workflow z tekstu, bez dysku (HAR-181): kokpit czyta i zapisuje plik przez runnera.

    Te same reguly co `wczytaj_workflow`. Nazwy pliku nie ma: plik bez pola `name` ma nazwe
    workflow `""` (`Path("").stem`), a nie ".yaml"."""
    try:
        bajty = tekst.encode()
    except UnicodeEncodeError:
        return None, [Problem(None, BLAD_ODCZYTU, "tekst nie jest poprawnym UTF-8")]
    return _zbuduj_workflow(tekst, bajty, Path(""))


def _zbuduj_workflow(
    tekst: str, bajty: bytes, plik: Path,
) -> tuple[Workflow | None, list[Problem]]:
    try:
        mapa = _nowy_yaml().load(tekst)
    except RecursionError:
        return None, [Problem(None, NIEPOPRAWNY_YAML, "niepoprawny YAML: zbyt gleboko zagniezdzona struktura")]
    except DuplicateKeyError as exc:
        return None, [Problem(None, ZDUPLIKOWANY_KLUCZ, f"zduplikowany klucz{_lokalizacja(exc)}")]
    except YAMLError as exc:
        return None, [Problem(None, NIEPOPRAWNY_YAML, f"niepoprawny YAML{_lokalizacja(exc)}")]
    except (ValueError, IndexError, KeyError, AttributeError, TypeError):
        # konstrukcja wartosci, nie skladnia; z ruamel naprawde leca: ValueError (data 2024-02-30),
        # IndexError (`!!int 0b`), KeyError (`!!bool x`), AttributeError (`!!set x`),
        # TypeError (lista list jako klucz)
        return None, [Problem(None, NIEPOPRAWNY_YAML, "niepoprawny YAML: nieprawidlowa wartosc")]

    kroki_surowe = mapa.get("steps") if isinstance(mapa, CommentedMap) else None
    if not isinstance(kroki_surowe, CommentedMap):
        return None, [Problem(None, BRAK_KROKOW, "brak mapy steps")]

    try:
        wynik = _zbuduj_kroki(kroki_surowe)
        nazwa = mapa.get("name")
        # kontener (takze z aliasow) nie jest nazwa: `str()` rozwijalby go bez konca
        nazwa = plik.stem if nazwa is None or isinstance(nazwa, (dict, list)) else str(nazwa)
    except ValueError:
        return None, [Problem(None, NIEPOPRAWNY_YAML, "niepoprawny YAML: liczba jest zbyt dluga")]
    except RecursionError:
        return None, [Problem(None, NIEPOPRAWNY_YAML, "niepoprawny YAML: zbyt gleboko zagniezdzona struktura")]
    if isinstance(wynik, Problem):
        return None, [wynik]
    kroki, niepoprawne, problemy = wynik

    workflow = Workflow(
        nazwa=nazwa,
        kroki=kroki,
        niepoprawne=niepoprawne,
    )
    workflow._mapa = mapa
    workflow._bajty = bajty
    workflow._migawka = workflow.model_dump()
    workflow._plik = plik
    return workflow, problemy


def _wartosc_pola(krok: Krok, pole: str) -> Any:
    wartosc = getattr(krok, pole)
    if pole == "on_fail":
        return None if wartosc is None else {"retry": wartosc.retry, "max": wartosc.max}
    return wartosc


def _domyslna(pole: str) -> Any:
    return Krok.model_fields[pole].get_default(call_default_factory=True)


def _ustaw_w_miejscu(mapa: CommentedMap, pole: str, wartosc: Any) -> None:
    """Zmienia wartosc zachowujac istniejacy kontener (styl flow, komentarze)."""
    obecna = mapa.get(pole, _BRAK)
    if isinstance(wartosc, list) and isinstance(obecna, list):
        # komentarz z linii elementu idzie za elementem, nie za jego numerem
        ca = obecna.ca.items if isinstance(obecna, CommentedSeq) else {}
        za_elementem = {obecna[i]: ca[i] for i in list(ca) if isinstance(obecna[i], str)}
        obecna[:] = wartosc
        ca.clear()
        for i, element in enumerate(wartosc):
            if element in za_elementem:
                ca[i] = za_elementem.pop(element)
    elif isinstance(wartosc, dict) and isinstance(obecna, CommentedMap):
        # nieznane klucze `on_fail` zostaja w pliku
        for k, v in wartosc.items():
            obecna[k] = v
    elif isinstance(wartosc, dict):
        nowa = CommentedMap(wartosc)
        nowa.fa.set_flow_style()
        mapa[pole] = nowa
    else:
        mapa[pole] = wartosc


def _zgodne(obecna: Any, wartosc: Any) -> bool:
    if isinstance(wartosc, dict) and isinstance(obecna, dict):
        # nieznane klucze `on_fail` w pliku nie sa zmiana
        return all(_zgodne(obecna.get(k), v) for k, v in wartosc.items())
    return obecna == wartosc and isinstance(obecna, bool) == isinstance(wartosc, bool)


def _ma_komentarz_za(wezel: Any) -> bool:
    """Czy za ostatnia wartoscia wezla stoi komentarz w osobnej linii (nalezy do tego, co dalej)."""
    if not isinstance(wezel, (CommentedMap, CommentedSeq)) or not wezel:
        return False
    ostatni = list(wezel)[-1] if isinstance(wezel, CommentedMap) else len(wezel) - 1
    tokeny = [t for t in wezel.ca.items.get(ostatni) or [] if hasattr(t, "value")]
    if any(linia.lstrip().startswith("#") for t in tokeny for linia in t.value.split("\n")[1:]):
        return True
    return _ma_komentarz_za(wezel[ostatni])


def _nanies_krok(mapa: CommentedMap, pola: dict[str, Any]) -> None:
    for pole in _POLA_KROKU:
        wartosc = pola[pole]
        obecna = mapa.get(pole, _BRAK)
        if obecna is _BRAK:
            # pol domyslnych nieobecnych w pliku nie dopisujemy
            if wartosc == _domyslna(pole):
                continue
            if _ma_komentarz_za(mapa):
                # przed ostatnim kluczem, zeby komentarz po kroku nie wpadl do srodka
                mapa.insert(len(mapa) - 1, pole, None)
        elif _zgodne(obecna, wartosc):
            continue
        if wartosc is None:
            if obecna is not _BRAK:
                del mapa[pole]
            continue
        _ustaw_w_miejscu(mapa, pole, wartosc)


def _przestaw_kroki(kroki_mapa: CommentedMap, kolejnosc: list[str]) -> None:
    """Ustawia kolejnosc kluczy `steps` w miejscu, przenoszac te same wezly.

    Kroki poprawne zajmuja pozycje, ktore juz zajmowaly poprawne klucze, w kolejnosci
    `workflow.kroki`; kroki niepoprawne (poza `kroki`) zostaja na swoich pozycjach.
    Komentarze doczepione do kluczy (`ca.items`) przenosza sie razem z kluczem.
    """
    klucze = {str(k): k for k in kroki_mapa}
    poprzednia = list(klucze)
    docelowa = list(poprzednia)
    pozycje = [i for i, id_kroku in enumerate(poprzednia) if id_kroku in kolejnosc]
    for i, id_kroku in zip(pozycje, kolejnosc, strict=True):
        docelowa[i] = id_kroku
    if docelowa == poprzednia:
        return
    wezly = {k: kroki_mapa[k] for k in klucze.values()}
    komentarze = {k: kroki_mapa.ca.items[k] for k in klucze.values() if k in kroki_mapa.ca.items}
    for k in klucze.values():
        del kroki_mapa[k]
        kroki_mapa.ca.items.pop(k, None)
    for id_kroku in docelowa:
        klucz = klucze[id_kroku]
        kroki_mapa[klucz] = wezly[klucz]
        if klucz in komentarze:
            kroki_mapa.ca.items[klucz] = komentarze[klucz]


def _nanies_zmiany(workflow: Workflow) -> None:
    mapa = workflow._mapa
    kroki_mapa: CommentedMap = mapa["steps"]

    nazwa_w_pliku = mapa.get("name", workflow._plik.stem)
    if workflow.nazwa != str(nazwa_w_pliku):
        if "name" in mapa:
            mapa["name"] = workflow.nazwa
        else:
            mapa.insert(0, "name", workflow.nazwa)

    istniejace = {str(k): k for k in kroki_mapa}
    aktualne = {k.id for k in workflow.kroki}
    # kroki niepoprawne zostaja w surowej mapie nietkniete
    for id_kroku, klucz in istniejace.items():
        if id_kroku not in aktualne and id_kroku not in workflow.niepoprawne:
            del kroki_mapa[klucz]

    for krok in workflow.kroki:
        pola = {pole: _wartosc_pola(krok, pole) for pole in _POLA_KROKU}
        if krok.id in istniejace:
            _nanies_krok(kroki_mapa[istniejace[krok.id]], pola)
        else:
            nowy = CommentedMap()
            kroki_mapa[krok.id] = nowy
            _nanies_krok(nowy, pola)

    _przestaw_kroki(kroki_mapa, [k.id for k in workflow.kroki])


def _zrzut(mapa: CommentedMap) -> str:
    wyjscie = io.StringIO()
    _nowy_yaml().dump(mapa, wyjscie)
    return wyjscie.getvalue()


def _wspolrzedna(wartosc: Any) -> float:
    if isinstance(wartosc, bool) or not isinstance(wartosc, (int, float)) or not math.isfinite(wartosc):
        raise ValueError(wartosc)
    return float(wartosc)


def _pozycje_z_mapy(mapa: CommentedMap, kroki: set[str]) -> tuple[dict[str, dict], list[Problem]]:
    sekcja = mapa.get("positions")
    if sekcja is None:
        return {}, []
    if not isinstance(sekcja, CommentedMap):
        return {}, [Problem(None, BLAD_POZYCJI, "sekcja positions musi byc mapa", Poziom.ostrzezenie)]
    pozycje: dict[str, dict] = {}
    problemy: list[Problem] = []
    for klucz, wpis in sekcja.items():
        try:
            id_kroku = str(klucz)
        except ValueError:   # liczba dluzsza niz limit konwersji: to nie jest id zadnego kroku
            continue
        if id_kroku not in kroki:   # wpis po kroku, ktorego nie ma: nie nasz, zostaje w pliku
            continue
        try:
            pozycje[id_kroku] = {os_: _wspolrzedna(wpis[os_]) for os_ in ("x", "y")}
        except (KeyError, TypeError, ValueError, OverflowError):
            problemy.append(Problem(
                id_kroku, BLAD_POZYCJI, "pozycja kroku musi miec skonczone liczby x i y",
                Poziom.ostrzezenie))
    return pozycje, problemy


def pozycje_workflow(workflow: Workflow) -> tuple[dict[str, dict], list[Problem]]:
    """Pozycje krokow z sekcji `positions` pliku; wpisy nie do odczytania to problemy."""
    kroki = {k.id for k in workflow.kroki} | set(workflow.niepoprawne)
    return _pozycje_z_mapy(workflow._mapa, kroki)


def _nanies_pozycje(mapa: CommentedMap, pozycje: dict[str, dict], zbedne: set[str]) -> None:
    """`zbedne` to kroki, ktorych pozycja znika, gdy nie ma jej w `pozycje`."""
    sekcja = mapa.get("positions")
    if sekcja is None:
        if not pozycje:
            return
        sekcja = mapa["positions"] = CommentedMap()
    if not isinstance(sekcja, CommentedMap):
        if pozycje:   # nie nadpisujemy po cichu czegos, czego nie rozumiemy
            raise NiespojneDane("sekcja positions w pliku nie jest mapa: popraw plik recznie")
        return
    klucze = {str(k): k for k in sekcja}
    usuniete = [k for i, k in klucze.items() if i in zbedne and i not in pozycje]
    for klucz in usuniete:
        del sekcja[klucz]
    for id_kroku, pozycja in pozycje.items():
        klucz = klucze.get(id_kroku, id_kroku)
        wpis = sekcja.get(klucz)
        if not isinstance(wpis, CommentedMap):
            wpis = sekcja[klucz] = CommentedMap()
            wpis.fa.set_flow_style()
        for os_ in ("x", "y"):
            obecna = wpis.get(os_)
            if isinstance(obecna, bool) or obecna != pozycja[os_]:
                wpis[os_] = pozycja[os_]
    if usuniete and not sekcja:
        del mapa["positions"]


def _nanies_strukture(
    mapa: CommentedMap, kroki: dict[str, dict], pozycje: dict[str, dict], niepoprawne: set[str],
) -> None:
    kroki_mapa: CommentedMap = mapa["steps"]
    istniejace = {str(k): k for k in kroki_mapa}
    zachowane = niepoprawne - set(kroki)
    for id_kroku, klucz in istniejace.items():
        if id_kroku not in kroki and id_kroku not in zachowane:
            del kroki_mapa[klucz]
    for id_kroku, pola in kroki.items():
        if id_kroku not in istniejace:
            kroki_mapa[id_kroku] = CommentedMap()
        wezel = kroki_mapa[istniejace.get(id_kroku, id_kroku)]
        if not isinstance(wezel, CommentedMap):
            raise NiespojneDane(f"krok {id_kroku} w pliku nie jest mapa pol: popraw plik recznie")
        _nanies_krok(wezel, pola)
    _przestaw_kroki(kroki_mapa, list(kroki))
    # wpisu, ktorego nie da sie odczytac, klient nie mogl odeslac: zostaje do recznej poprawki
    nieczytelne = {p.krok for p in _pozycje_z_mapy(mapa, set(kroki))[1]}
    _nanies_pozycje(mapa, pozycje, (set(istniejace) | set(kroki)) - zachowane - nieczytelne)


def _linie_kluczy(
    wezel: Any, sciezka: tuple = (), widziane: set | None = None, pamiec: dict | None = None,
):
    """(sciezka, linia) kazdego klucza i elementu listy zapisanego w tekscie (bez kluczy z `<<`),
    zewnetrzne przed wewnetrznymi. Element listy wskazuje jego wartosc, nie numer."""
    widziane = set() if widziane is None else widziane
    pamiec = {} if pamiec is None else pamiec
    widziane.add(id(wezel))
    mapa = isinstance(wezel, CommentedMap)
    for klucz, wartosc in wezel.items() if mapa else enumerate(wezel):
        pozycja = (wezel.lc.data or {}).get(klucz)
        if pozycja is None:
            continue
        pod = (*sciezka, str(klucz) if mapa else ("element", _odcisk(wartosc, pamiec)))
        yield pod, pozycja[0]
        if isinstance(wartosc, (CommentedMap, CommentedSeq)) and id(wartosc) not in widziane:
            yield from _linie_kluczy(wartosc, pod, widziane, pamiec)


def _linie_tresci(tekst: str, linie: list[str]) -> set[int]:
    """Numery linii nalezacych do wartosci wieloliniowych: `#` i pusta linia sa tam trescia."""
    zajete: set[int] = set()
    for token in _nowy_yaml().scan(tekst):
        if not isinstance(token, ScalarToken):
            continue
        start, koniec = token.start_mark.line + 1, token.end_mark.line
        # puste linie na koncu naleza do wartosci tylko przy `|+` i `>+`
        while not token.value.endswith("\n\n") and koniec > start and not linie[koniec - 1].strip():
            koniec -= 1
        zajete.update(range(start, koniec))
    return zajete


def _odcisk(wezel: Any, pamiec: dict) -> bytes:
    """Skrot wartosci z YAML-a: typ ma znaczenie, NaN rowna sie NaN.

    Kazdy wezel liczony raz (`pamiec` po `id`): aliasy rozwijane bez niej rosna wykladniczo."""
    znany = pamiec.get(id(wezel))
    if znany is not None:
        if znany[1] is None:
            raise NiespojneDane("alias w pliku wskazuje na samego siebie: popraw plik recznie")
        return znany[1]
    pamiec[id(wezel)] = (wezel, None)   # referencja trzyma `id` przy tym obiekcie
    if isinstance(wezel, Mapping):
        czesci = [b"m", *sorted(
            _odcisk(k, pamiec) + _odcisk(v, pamiec) for k, v in wezel.items())]
    elif isinstance(wezel, (list, tuple)):
        czesci = [b"l", *(_odcisk(v, pamiec) for v in wezel)]
    else:
        try:
            tekst = (repr((str(wezel.tag), wezel.value)) if isinstance(wezel, TaggedScalar)
                     else repr(wezel))
        except ValueError:   # liczba dluzsza niz limit konwersji na napis
            raise NiespojneDane("plik ma liczbe zbyt dluga, zeby go bezpiecznie zapisac") from None
        czesci = [b"s", tekst.encode("utf-8", "surrogatepass")]
    skrot = hashlib.sha256(b"".join(czesci)).digest()
    pamiec[id(wezel)] = (wezel, skrot)
    return skrot


def _reszta_bez_zmian(
    przed: CommentedMap, po: CommentedMap, przyslane: set[str], pozycje: set[str],
) -> bool:
    """Czy caly dokument poza polami przyslanych krokow i przyslanymi x, y ma te same wartosci."""
    pamiec: dict = {}

    def bez(wpis: Any, pola: tuple | list) -> bytes:
        if isinstance(wpis, dict):
            wpis = {k: v for k, v in wpis.items() if k not in pola}
        return _odcisk(wpis, pamiec)

    def po_id(mapa: Any) -> dict:
        return {str(k): v for k, v in mapa.items()}

    inne = ("steps", "positions")
    if bez(przed, inne) != bez(po, inne):
        return False
    stare, nowe = po_id(przed["steps"]), po_id(po["steps"])
    if any(bez(stare[i], _POLA_KROKU if i in przyslane else ())
           != bez(nowe[i], _POLA_KROKU if i in przyslane else ())
           for i in stare.keys() & nowe.keys()):
        return False
    uklad, nowy_uklad = przed.get("positions"), po.get("positions")
    if not isinstance(uklad, dict):
        return uklad is None or _odcisk(uklad, pamiec) == _odcisk(nowy_uklad, pamiec)
    uklad, nowy_uklad = po_id(uklad), po_id(nowy_uklad or {})
    # wpisy po krokach, ktorych nie ma, nie sa nasze: musza zostac
    if not uklad.keys() - stare.keys() - przyslane <= nowy_uklad.keys():
        return False
    return all(
        bez(uklad[i], ("x", "y") if i in pozycje else ())
        == bez(nowy_uklad[i], ("x", "y") if i in pozycje else ())
        for i in uklad.keys() & nowy_uklad.keys())


def _odetnij_naglowek(tekst: str) -> tuple[str, str]:
    """(to, co stoi przed dokumentem: komentarze, `%YAML`, `---`; reszta). ruamel to gubi."""
    linie = tekst.split("\n")
    n = 0
    while n < len(linie) - 1 and (
            not linie[n].strip() or linie[n].lstrip().startswith("#") or linie[n].startswith("%")
            or linie[n].rstrip() == "---" or linie[n].startswith("--- #")):
        n += 1
    return "".join(f"{x}\n" for x in linie[:n]), "\n".join(linie[n:])


def _komentarze(tekst: str):
    """(linia, komentarz, czy za trescia linii) dla kazdego komentarza; `#` w wartosci to nie on."""
    w_wartosci = bytearray(len(tekst))
    for token in _nowy_yaml().scan(tekst):
        if not isinstance(token, ScalarToken):
            continue
        start, koniec = token.start_mark.index, min(token.end_mark.index, len(tekst))
        if token.style in ("|", ">"):   # komentarz w naglowku `| # tak` nie jest trescia
            start = tekst.find("\n", start, koniec) + 1 or koniec
        w_wartosci[start:koniec] = b"\1" * max(0, koniec - start)
    poczatek = 0
    for numer, linia in enumerate(tekst.split("\n")):
        for i, znak in enumerate(linia):
            if znak == "#" and not w_wartosci[poczatek + i] and (i == 0 or linia[i - 1] in " \t"):
                yield numer, linia[i:].rstrip(), bool(linia[:i].strip())
                break
        poczatek += len(linia) + 1


def _gubi_komentarze(przed: str, po: str) -> bool:
    """Czy zniknal komentarz inny niz z linii usunietej tresci (krok, pole, zaleznosc)."""
    stare = list(_komentarze(przed))
    zgubione = Counter(k for _, k, _ in stare) - Counter(k for _, k, _ in _komentarze(po))
    if not zgubione:
        return False
    zostaja = {s for s, _ in _linie_kluczy(_nowy_yaml().load(po))}
    na_linii: dict[int, tuple] = {}
    for sciezka, linia in _linie_kluczy(_nowy_yaml().load(przed)):
        na_linii.setdefault(linia, sciezka)
    usuniete = Counter(
        k for linia, k, za_trescia in stare
        if za_trescia and linia in na_linii and na_linii[linia] not in zostaja)
    return bool(zgubione - usuniete)


def _wytnij_komentarze(tekst: str) -> tuple[str, dict[tuple, list[str]]]:
    """Wycina linie komentarzy i puste stojace nad kluczami (i na koncu pliku).

    ruamel wiaze je z ostatnia wartoscia POPRZEDNIEGO kroku, wiec jej zmiana je kasuje;
    tutaj naleza do klucza, nad ktorym stoja. Zwraca (tekst bez nich, {sciezka klucza: linie});
    sciezka `()` to koniec pliku. Klucz bez komentarza ma pusta liste.
    shortcut: komentarz wciety pod krok (np. zakomentowane pole) tez idzie z nastepnym kluczem,
    takze przy przestawieniu; rozdzielic po wcieciu, gdy komus to przeszkodzi."""
    linie = tekst.removesuffix("\n").split("\n")
    mapa = _nowy_yaml().load(tekst)
    klucze = sorted(_linie_kluczy(mapa), key=lambda k: k[1])
    zajete = _linie_tresci(tekst, linie)
    bloki: dict[tuple, list[str]] = {}
    kotwice = [*klucze, ((), len(linie))]
    for sciezka, koniec in kotwice:
        if sciezka in bloki:   # powtorzony element listy: jego komentarze zostaja u ruamela
            continue
        start = koniec
        while start > 0 and start - 1 not in zajete:
            tresc = linie[start - 1].lstrip()
            if tresc and not tresc.startswith("#"):
                break
            start -= 1
        bloki[sciezka] = linie[start:koniec]
        zajete.update(range(start, koniec))
    miejsca = dict(reversed(kotwice))
    wyciete = {i for s, blok in bloki.items() for i in range(miejsca[s] - len(blok), miejsca[s])}
    bez = "".join(f"{x}\n" for i, x in enumerate(linie) if i not in wyciete)
    # wyciecia zmieniajacego dane nie oddajemy nigdy: wtedy komentarze zostaja u ruamela
    if _odcisk(_nowy_yaml().load(bez), {}) != _odcisk(mapa, {}):
        return tekst, {}
    return bez, bloki


def _wklej_komentarze(tekst: str, bloki: dict[tuple, list[str]]) -> str:
    """Wstawia bloki nad ich klucze; blok po usunietym kluczu przechodzi do nastepnego."""
    linie = tekst.removesuffix("\n").split("\n")
    miejsca = dict(_linie_kluczy(_nowy_yaml().load(tekst)))
    wstawki: dict[int, list[str]] = {}
    czekajace: list[str] = []
    for sciezka, blok in bloki.items():
        czekajace += blok
        if sciezka in miejsca:
            wstawki.setdefault(miejsca[sciezka], []).extend(czekajace)
            czekajace = []
    wynik = [x for i, linia in enumerate(linie) for x in (*wstawki.get(i, []), linia)]
    return "".join(f"{x}\n" for x in wynik + czekajace)


def _sprawdz_wynik(
    tekst: str, kroki: dict[str, dict], pozycje: dict[str, dict], zachowane: set[str],
    oryginal: str | None,
) -> None:
    """Wyrenderowany tekst musi mowic to, o co proszono. Kotwice, aliasy i `<<` wiaza wezly,
    wiec zmiana jednego kroku potrafi po cichu zmienic inny."""
    workflow, problemy = wczytaj_workflow_z_tekstu(tekst)
    if workflow is None:
        raise NiespojneDane(problemy[0].komunikat)
    wezly = {str(k): v for k, v in workflow._mapa["steps"].items()}
    odczytane, _ = _pozycje_z_mapy(workflow._mapa, set(pozycje))
    if (
        set(wezly) != set(kroki) | zachowane
        or odczytane != pozycje
        or not all(
            _zgodne(wezly[i].get(pole, _domyslna(pole)), pola[pole])
            for i, pola in kroki.items() for pole in _POLA_KROKU)
        or (oryginal is not None and not _reszta_bez_zmian(
            _nowy_yaml().load(oryginal), workflow._mapa, set(kroki), set(pozycje)))
    ):
        raise NiespojneDane("struktury nie da sie naniesc na ten plik bez zmiany innych jego czesci")


def tekst_ze_struktury(tekst: str | None, kroki: list[dict], pozycje: dict[str, dict]) -> str:
    """Tekst workflow po naniesieniu struktury z kanwy (HAR-279); `tekst=None` to nowy plik.

    Bez walidacji dziedzinowej: robi ja walidator na wyniku. Kroki, ktorych nie da sie odczytac
    (`niepoprawne`), zostaja w pliku, jesli ich nie przyslano. Struktura bez zmian zwraca
    tekst bajt w bajt. Zmiana, ktora zgubilaby komentarz albo konce linii, to NiespojneDane."""
    nowe = {
        k["id"]: {pole: k.get(pole, _domyslna(pole)) for pole in _POLA_KROKU} for k in kroki}
    if len(nowe) != len(kroki):
        raise NiespojneDane("zdublowany identyfikator kroku")
    if tekst is None:
        mapa, niepoprawne = CommentedMap({"steps": CommentedMap()}), set()
    else:
        workflow, problemy = wczytaj_workflow_z_tekstu(tekst)
        if workflow is None:
            raise NiespojneDane(problemy[0].komunikat)
        mapa, niepoprawne = workflow._mapa, set(workflow.niepoprawne)
    nieznane = set(pozycje) - set(nowe) - niepoprawne
    if nieznane:
        raise NiespojneDane(f"pozycja dla nieznanego kroku: {sorted(nieznane)[0]}")
    try:
        przed, glowa, bloki = None, "", {}
        if tekst is not None:
            lf = tekst.replace("\r\n", "\n")
            crlf = lf != tekst
            # ruamel lamie linie takze na tych znakach, a mieszanych koncow nie da sie odtworzyc
            obce = bool(set("\r\x85\u2028\u2029") & set(lf)) or (
                crlf and tekst.count("\r\n") != tekst.count("\n"))
            bez = tekst
            if not obce:
                glowa, cialo = _odetnij_naglowek(lf)
                bez, bloki = _wytnij_komentarze(cialo)
            # osobne wczytanie: zrzut `mapa` przed zmiana nie moze wplynac na drugi zrzut
            przed = _zrzut(_nowy_yaml().load(bez))
            mapa = _nowy_yaml().load(bez)
        _nanies_strukture(mapa, nowe, pozycje, niepoprawne)
        po = _zrzut(mapa)
        if tekst is not None:
            if po == przed:
                po = tekst
            else:
                if obce:
                    raise NiespojneDane("konce linii w pliku sa niejednolite: popraw plik recznie")
                po = glowa + _wklej_komentarze(po, bloki)
                if _gubi_komentarze(lf, po):
                    raise NiespojneDane(
                        "zapis zgubilby komentarz z pliku: wprowadz te zmiane recznie")
                po = po.replace("\n", "\r\n") if crlf else po
    except (KeyError, RecursionError, YAMLError):
        raise NiespojneDane("struktury nie da sie zapisac w tym pliku") from None
    # takze bez zmiany tekstu: `del` klucza ze scalenia `<<` nic nie robi i nie zglasza bledu
    try:
        _sprawdz_wynik(po, nowe, pozycje, niepoprawne - set(nowe), tekst)
    except RecursionError:
        raise NiespojneDane("struktury nie da sie zapisac w tym pliku") from None
    return po


def _wyrenderuj(workflow: Workflow) -> bytes:
    """Bajty workflow po naniesieniu zmian modelu na oryginalna mape (komentarze, kolejnosc)."""
    _nanies_zmiany(workflow)
    return _zrzut(workflow._mapa).encode()


def _zapamietaj(workflow: Workflow, bajty: bytes) -> None:
    workflow._bajty = bajty
    workflow._migawka = workflow.model_dump()


def zapisz_workflow(workflow: Workflow, plik: Path) -> None:
    """Zapisuje workflow. Bez zmian modelu plik jest identyczny bajt w bajt z oryginalem."""
    if not workflow._zmieniony():
        plik.write_bytes(workflow._bajty)
        return

    bajty = _wyrenderuj(workflow)
    plik.write_bytes(bajty)
    _zapamietaj(workflow, bajty)
