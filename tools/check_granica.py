"""Pilnuje granicy wejścia: limity pól modeli wejścia = długości kolumn (HAR-242, HAR-264).

Pole modelu pydantic zapisywane do kolumny `String(n)` ma `max_length <= n`; inaczej PostgreSQL
rzuca `DataError`, a klient dostaje 500 zamiast 422. Każdy model body z tras aplikacji ma tabelę
(`domyslne_pary`) albo wyjątek z powodem (`domyslne_wyjatki`). Runner waliduje zdarzenia tym samym
`EventIn` przed buforem i POST (`src/runner/client.py`) — to sprawdzamy statycznie.
Brak dowodu (puste pary, model bez pokrytego pola, brak funkcji wysyłki) to błąd narzędzia,
nie zielony wynik. Uruchamiane w CI i w testach.
"""
from __future__ import annotations

import ast
import sys
import types
import typing
from collections.abc import Sequence
from pathlib import Path

KORZEN = Path(__file__).resolve().parent.parent
KLIENT = KORZEN / "src" / "runner" / "client.py"
NAZWA_MODELU_ZDARZENIA = "EventIn"
# funkcja wysyłki -> (wywołanie, którym zdarzenie opuszcza runnera; argument ze zdarzeniem:
# numer pozycyjny albo nazwa)
UJSCIA = {
    "send_event": ("self._bufor.dopisz", 0),
    "_wyslij_bezposrednio": ("client.post", "json"),
}


class BladNarzedzia(Exception):
    """Narzędzie nie ma czego sprawdzić albo nie umie odczytać wejścia (kod wyjścia 2)."""


def _limity_z_metadanych(metadane) -> list[int]:
    """`max_length` z elementów metadanych; `Field(...)` w `Annotated` niesie je w `.metadata`."""
    limity: list[int] = []
    for m in metadane:
        if getattr(m, "max_length", None) is not None:
            limity.append(m.max_length)
        limity.extend(_limity_z_metadanych(getattr(m, "metadata", None) or ()))
    return limity


def _limit_typu(typ) -> int | None:
    """Największa długość napisu, jaką przepuszcza typ; None = bez limitu.

    `Literal` to najdłuższa wartość, unia to maksimum po gałęziach (gałąź bez limitu daje None),
    napis ma limit z `Annotated`. Typ, którego narzędzie nie umie ocenić, to `BladNarzedzia`."""
    ogon = typing.get_origin(typ)
    if ogon is typing.Annotated:
        baza, *metadane = typing.get_args(typ)
        limity = _limity_z_metadanych(metadane)
        z_bazy = _limit_typu(baza)
        if z_bazy is not None:
            limity.append(z_bazy)
        return min(limity) if limity else None
    if ogon is typing.Literal:
        return max(len(str(w)) for w in typing.get_args(typ))
    if ogon is typing.Union or ogon is types.UnionType:
        galezie = [g for g in typing.get_args(typ) if g is not type(None)]
        limity = [_limit_typu(g) for g in galezie]
        if any(limit is None for limit in limity):
            return None
        return max(limity)
    if typ is str:
        return None
    raise BladNarzedzia(f"nie umiem ocenić limitu typu {typ!r}")


def _max_length(pole) -> int | None:
    """Limit długości pola pydantic: `max_length` z metadanych pola i z typu; None, gdy go nie ma."""
    z_pola = _limity_z_metadanych(pole.metadata)
    z_typu = _limit_typu(pole.annotation)    # typ nieoceniany to BladNarzedzia, bez zastepstwa
    limity = [*z_pola, *([z_typu] if z_typu is not None else [])]
    return min(limity) if limity else None


def _jest_zmienna(wezel, zmienna: str) -> bool:
    return isinstance(wezel, ast.Name) and wezel.id == zmienna


def _parametr_dla(wywolanie: ast.Call, funkcja: ast.FunctionDef, zmienna: str) -> str | None:
    """Nazwa parametru funkcji, który dostaje `zmienna`; None, gdy nie dostaje jej żaden."""
    parametry = [a.arg for a in (*funkcja.args.posonlyargs, *funkcja.args.args)]
    for parametr, argument in zip(parametry, wywolanie.args):
        if _jest_zmienna(argument, zmienna):
            return parametr
    return next(
        (k.arg for k in wywolanie.keywords if k.arg and _jest_zmienna(k.value, zmienna)), None)


def _instrukcja_waliduje(
    instrukcja, zmienna: str, pomocnicze: dict, odwiedzone: frozenset,
) -> bool:
    """Czy instrukcja bezwarunkowo waliduje `zmienna` przez `EventIn`: wprost albo funkcją modułu."""
    if isinstance(instrukcja, ast.Try):
        # błąd walidacji musi wyjść: handler kończy się `raise`, a ani on, ani `finally` nie
        # przerywa go przez return/break/continue
        ratunkowe = [*instrukcja.finalbody, *(w for h in instrukcja.handlers for w in h.body)]
        polyka = any(
            isinstance(w, (ast.Return, ast.Break, ast.Continue))
            for galaz in ratunkowe for w in ast.walk(galaz))
        return (not polyka
                and all(isinstance(h.body[-1], ast.Raise) for h in instrukcja.handlers)
                and _cialo_waliduje(instrukcja.body, zmienna, pomocnicze, odwiedzone))
    if not isinstance(instrukcja, (ast.Expr, ast.Assign, ast.AnnAssign, ast.Return)):
        return False
    wywolanie = instrukcja.value
    if not isinstance(wywolanie, ast.Call):
        return False
    nazwa = ast.unparse(wywolanie.func)
    if nazwa == f"{NAZWA_MODELU_ZDARZENIA}.model_validate":
        return bool(wywolanie.args) and _jest_zmienna(wywolanie.args[0], zmienna)
    if nazwa == NAZWA_MODELU_ZDARZENIA:     # tylko `EventIn(**zmienna)`, bez nadpisywania pól
        return (not wywolanie.args and len(wywolanie.keywords) == 1
                and wywolanie.keywords[0].arg is None
                and _jest_zmienna(wywolanie.keywords[0].value, zmienna))
    if nazwa not in pomocnicze or nazwa in odwiedzone:
        return False
    parametr = _parametr_dla(wywolanie, pomocnicze[nazwa], zmienna)
    return parametr is not None and _cialo_waliduje(
        pomocnicze[nazwa].body, parametr, pomocnicze, odwiedzone | {nazwa})


def _cialo_waliduje(
    cialo, zmienna: str, pomocnicze: dict, odwiedzone: frozenset = frozenset(),
) -> bool:
    # shortcut: ponowne przypisanie i mutacja zmiennej nie są śledzone; śledzić przepływ danych,
    # gdy klient zacznie zmieniać zdarzenie między walidacją a ujściem
    for instrukcja in cialo:
        if _instrukcja_waliduje(instrukcja, zmienna, pomocnicze, odwiedzone):
            return True
        if any(isinstance(w, ast.Return) for w in ast.walk(instrukcja)):
            return False
    return False


def _wysylana_zmienna(wywolanie: ast.Call, argument: int | str) -> str | None:
    if isinstance(argument, int):
        wezel = wywolanie.args[argument] if len(wywolanie.args) > argument else None
    else:
        wezel = next((k.value for k in wywolanie.keywords if k.arg == argument), None)
    return wezel.id if isinstance(wezel, ast.Name) else None


def _wysylki_bez_walidacji(plik: Path) -> list[str]:
    """Funkcje wysyłki klienta, które nie walidują `EventIn` przed ujściem (statycznie, AST)."""
    try:
        drzewo = ast.parse(plik.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError) as e:      # ValueError: bajt NUL w Pythonie 3.11; obejmuje też UnicodeDecodeError
        raise BladNarzedzia(f"nie można odczytać {plik}: {e}") from e
    # tylko synchroniczne: `async def` wywołane bez `await` nic nie waliduje
    pomocnicze = {w.name: w for w in drzewo.body if isinstance(w, ast.FunctionDef)}
    bez_walidacji: list[str] = []
    for nazwa, (ujscie, argument) in UJSCIA.items():
        funkcje = [w for w in ast.walk(drzewo)
                   if isinstance(w, (ast.FunctionDef, ast.AsyncFunctionDef)) and w.name == nazwa]
        if not funkcje:
            raise BladNarzedzia(f"{plik}: brak funkcji {nazwa}")
        for funkcja in funkcje:
            wyjscia = [
                (i, w) for i, instrukcja in enumerate(funkcja.body)
                for w in ast.walk(instrukcja)
                if isinstance(w, ast.Call) and ast.unparse(w.func) == ujscie]
            if not wyjscia:
                raise BladNarzedzia(f"{plik}: {nazwa}: brak ujścia {ujscie}")
            pierwsze = wyjscia[0][0]
            zmienne = {_wysylana_zmienna(w, argument) for _, w in wyjscia}
            if None in zmienne:
                raise BladNarzedzia(f"{plik}: {nazwa}: nie umiem wskazać wysyłanej zmiennej")
            if not all(_cialo_waliduje(funkcja.body[:pierwsze], z, pomocnicze) for z in zmienne):
                bez_walidacji.append(nazwa)
    return bez_walidacji


def sprawdz(pary: Sequence[tuple], klient: Path = KLIENT) -> list[str]:
    """Naruszenia dla par (model pydantic, model SQLAlchemy[, {pole: kolumna}]).

    Pole bez wpisu w trzecim elemencie jest mapowane po nazwie."""
    from sqlalchemy import String

    if not pary:
        raise BladNarzedzia("brak par modeli do sprawdzenia")
    naruszenia: list[str] = []
    for model, tabela, *reszta in pary:
        aliasy = reszta[0] if reszta else {}
        kolumny = tabela.__table__.columns
        dlugosci = {k.name: k.type.length for k in kolumny
                    if isinstance(k.type, String) and k.type.length is not None}
        for nazwa, kolumna in aliasy.items():
            if nazwa not in model.model_fields or kolumna not in dlugosci:
                raise BladNarzedzia(
                    f"{model.__name__}: błędne przypisanie {nazwa} -> {tabela.__name__}.{kolumna}")
        pokryte = False
        for nazwa, pole in model.model_fields.items():
            dlugosc = dlugosci.get(aliasy.get(nazwa, nazwa))
            if dlugosc is None:
                continue
            pokryte = True
            limit = _max_length(pole)
            if limit is None:
                naruszenia.append(f"{model.__name__}.{nazwa}: String({dlugosc}) bez max_length")
            elif limit > dlugosc:
                naruszenia.append(
                    f"{model.__name__}.{nazwa}: String({dlugosc}) max_length={limit} > {dlugosc}")
        if not pokryte:
            raise BladNarzedzia(
                f"{model.__name__}: żadne pole nie odpowiada kolumnie String(n) w {tabela.__name__}")
    naruszenia.extend(
        f"src/runner/client.py: {nazwa}: wysyłka bez walidacji EventIn"
        for nazwa in _wysylki_bez_walidacji(klient))
    return naruszenia


def modele_wejscia(trasy) -> set[type]:
    """Modele body wszystkich tras, także z dołączonych routerów i z zależności.

    FastAPI nie spłaszcza `include_router`; nierozpoznany element to błąd, nie pominięcie."""
    from fastapi.routing import APIRoute
    from pydantic import BaseModel
    from starlette.routing import Mount, Route
    from starlette.staticfiles import StaticFiles

    def body(zaleznosc):
        yield from zaleznosc.body_params
        for podrzedna in zaleznosc.dependencies:
            yield from body(podrzedna)

    def zbierz(lista):
        for trasa in lista:
            if isinstance(trasa, APIRoute):
                for parametr in body(trasa.dependant):
                    typ = parametr.field_info.annotation
                    if not (isinstance(typ, type) and issubclass(typ, BaseModel)):
                        raise BladNarzedzia(f"nie umiem sprawdzić body {trasa.path}: {typ!r}")
                    modele.add(typ)
            elif hasattr(trasa, "original_router"):
                if trasa.include_context.dependencies:      # nie ma ich w `route.dependant`
                    raise BladNarzedzia("include_router z dependencies: body zależności nieznane")
                zbierz(trasa.original_router.routes)
            elif not (isinstance(trasa, Route)              # docs/openapi
                      or isinstance(trasa, Mount) and isinstance(trasa.app, StaticFiles)):
                raise BladNarzedzia(f"nierozpoznany element tras: {type(trasa).__name__}")

    modele: set[type] = set()
    zbierz(trasy)
    if not modele:
        raise BladNarzedzia("żadna trasa nie ma modelu body")
    return modele


def domyslne_wyjatki() -> dict[type, str]:
    """Modele body bez tabeli, każdy z powodem. Klucz to klasa: podklasa nie dziedziczy wyjątku."""
    sys.path.insert(0, str(KORZEN / "src"))
    from cockpit.api import app, konta, schematy

    return {
        app.OdpowiedzRunneraIn: (
            "`wynik` to dane z odpowiedzi runnera (Any), których model nie ogranicza; długości "
            "kolumn sprawdzają services/katalog.py i services/projekty.py przed zapisem"),
        app.PlikIn: "plik zapisywany u runnera, nie w bazie",
        app.ProsbaOWyborKatalogu: "runner_id służy tylko do wyszukania runnera, nie jest zapisywany",
        schematy.DecyzjaIn: "powód trafia do kolumny Text",
        schematy.UstawieniaPowiadomien: (
            "trafia do kolumny JSON Membership.powiadomienia; godziny i strefę sprawdza model"),
        schematy.DecyzjaOdbioruIn: "uzasadnienie trafia do Event.text (Text)",
        schematy.ZmianaProjektu: "project.yaml u runnera",
        schematy.ZapisSkilla: "plik SKILL.md u runnera",
        schematy.NowySkill: "plik u runnera; `id` to nazwa katalogu sprawdzana wzorcem w serwisie",
        schematy.ZapisWorkflowu: "plik workflow u runnera",
        schematy.ZapisStruktury: "plik workflow u runnera",
        schematy.WalidacjaStruktury: "sama walidacja, nic nie jest zapisywane",
        schematy.DuplikatIn: "nazwa pliku workflow u runnera, sprawdzana wzorcem w serwisie",
        schematy.ImportWorkflowuIn: "plik workflow u runnera",
        konta.DaneLogowania: "dane służą do sprawdzenia konta, nie są zapisywane wprost",
        konta.ProsbaOReset: "email służy tylko do wyszukania konta",
        konta.PotwierdzenieResetu: "token i hasło nie są zapisywane jawnie",
        konta.ZmianaHasla: "hasła nie są zapisywane jawnie",
        konta.DodanieHasla: "hasło nie jest zapisywane jawnie",
        schematy.PrzyjmijZaproszenieIn: "token trafia tylko do sha256",
        schematy.AktywnyZespolIn: (
            "zespol_id trafia do Sesja.tenant_id dopiero po sprawdzeniu członkostwa; "
            "kolumna FK bez String(n) w modelu"),
        schematy.PrzeniesienieWlasnosciIn: "user_id służy tylko do wyszukania członkostwa",
    }


def domyslne_pary() -> list[tuple]:
    """Modele wejścia i ich tabele; import z tego checkoutu (`src/` na początku).

    Model body z tras bez pary i bez wyjątku z powodem to `BladNarzedzia`."""
    sys.path.insert(0, str(KORZEN / "src"))
    from cockpit.api import app, konta, schematy
    from cockpit.db import models

    pary = [
        (schematy.EventIn, models.Event),
        (schematy.EventIn, models.StepRun),
        (app.RunnerRegister, models.Runner),
        (app.RunCreate, models.Run),
        (app.NowyProjekt, models.Project),
        (konta.DaneRejestracji, models.User),
        (konta.DaneRejestracji, models.Tenant, {"nazwa_zespolu": "name"}),
        (schematy.NowyTokenRunnera, models.Runner, {"nazwa": "name"}),
        (schematy.PominiecieIn, models.Event),
        (schematy.ZaproszenieIn, models.Zaproszenie),
        (schematy.ZmianaRoliIn, models.Membership),
    ]
    wyjatki = domyslne_wyjatki()
    przypisane = {para[0] for para in pary}
    brak = sorted(
        m.__name__ for m in modele_wejscia(app.app.routes) - przypisane if not wyjatki.get(m))
    if brak:
        raise BladNarzedzia(
            f"model wejścia bez tabeli i bez wyjątku z powodem: {', '.join(brak)}")
    return pary


def main(argv: list[str] | None = None) -> int:
    try:
        naruszenia = sprawdz(domyslne_pary())
    except (ImportError, BladNarzedzia) as e:
        print(e, file=sys.stderr)
        return 2
    if naruszenia:
        print("Granica wejścia bez limitów:")
        for x in naruszenia:
            print(x)
        return 1
    print("limity pól wejścia zgodne z kolumnami - w porządku")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
