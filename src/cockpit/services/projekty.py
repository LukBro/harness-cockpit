"""Projekty zespolu (HAR-79): katalog repozytorium na maszynie z runnera.

Kokpit nie widzi dysku uzytkownika: sciezke i stos podaje runner (`detect_stack`), a w bazie
leza wylacznie metadane projektu. Zapisujemy sciezke ROZWIAZANA przez runnera (dowiazania,
kropki), wiec ten sam katalog pod dwiema nazwami to jeden projekt.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from cockpit.db.models import Project, Runner
from cockpit.settings import settings

from . import zapytania_runnera
from .errors import NieZnaleziono, RunnerOffline, StanNiemozliwy
from .projekt import PLIK_PROJEKTU, odczytaj_capabilities, zmien_capabilities
from .runs import runner_online
from .sesje import na_utc
from .zapytania_runnera import Wyslij

_MAX_SCIEZKA = 4096   # dlugosci kolumn `project`
_MAX_NAZWA = 200
KOMUNIKAT_OFFLINE = "runner offline - uruchom runnera na swojej maszynie (cockpit-runner)"
KOMUNIKAT_BRAK_PLIKU = "sciezka nie istnieje"   # stala tresc odmowy runnera (nie_istnieje)
_ZAPAS_OKNA_S = 10
_BEZ_SCIEZKI = ("anulowano", "brak_sesji", "przekroczony_czas")


def _zly_ksztalt(powod: str) -> StanNiemozliwy:
    return StanNiemozliwy(f"odpowiedz runnera ma zly ksztalt ({powod})")


def _niepusty_napis(wynik: dict, pole: str, maksimum: int) -> str:
    wartosc = wynik.get(pole)
    if not isinstance(wartosc, str) or not wartosc or len(wartosc) > maksimum:
        raise _zly_ksztalt(f"pole {pole} nie jest niepustym napisem do {maksimum} znakow")
    return wartosc


def _sprawdz_ksztalt(wynik: Any) -> tuple[str, str, list[str]]:
    """(sciezka, nazwa, stos); walidacja PRZED zapisem: zly ksztalt to nigdy projekt."""
    if not isinstance(wynik, dict):
        raise _zly_ksztalt("wynik nie jest slownikiem")
    sciezka = _niepusty_napis(wynik, "sciezka", _MAX_SCIEZKA)
    nazwa = _niepusty_napis(wynik, "nazwa", _MAX_NAZWA)
    stos = wynik.get("stack")
    if not isinstance(stos, list) or not all(isinstance(e, str) for e in stos):
        raise _zly_ksztalt("pole stack nie jest lista napisow")
    return sciezka, nazwa, list(stos)


def _iso(moment: datetime) -> str:
    """ISO 8601 z +00:00; SQLite oddaje daty bez strefy - to zawsze UTC."""
    return na_utc(moment).astimezone(timezone.utc).isoformat()


def _pozycja(p: Project) -> dict:
    return {
        "id": p.id, "runner_id": p.runner_id, "path": p.path, "name": p.name,
        "stack": list(p.stack), "created_at": _iso(p.created_at),
    }


async def _istnieje(s: AsyncSession, tenant_id: str, runner_id: str, path: str) -> bool:
    return (await s.scalar(
        select(Project.id).where(
            Project.tenant_id == tenant_id, Project.runner_id == runner_id,
            Project.path == path)
    )) is not None


def _duplikat() -> StanNiemozliwy:
    return StanNiemozliwy("ten katalog jest juz projektem zespolu na tym runnerze")


async def _sprawdz_runnera(
    s: AsyncSession, tenant_id: str, runner_id: str, polaczone: frozenset[str],
) -> None:
    """Runner zespolu i online; obcy albo nieznany to NieZnaleziono."""
    runner = (await s.execute(
        select(Runner).where(Runner.id == runner_id, Runner.tenant_id == tenant_id)
    )).scalar_one_or_none()
    if runner is None:
        raise NieZnaleziono("runner nie istnieje")
    if not runner_online(runner, polaczone):
        raise RunnerOffline(KOMUNIKAT_OFFLINE)


async def wybierz_katalog(
    s: AsyncSession, tenant_id: str, runner_id: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> dict:
    """Prosi runnera o natywne okno wyboru katalogu (HAR-281); niczego nie zapisuje."""
    await _sprawdz_runnera(s, tenant_id, runner_id, polaczone)
    await s.commit()   # okno wisi minutami: polaczenie z baza wraca do puli przed czekaniem
    limit_s = settings.runner_wybor_katalogu_timeout_s
    # zwykly limit na doreczenie, limit okna i zapas na odeslanie odpowiedzi
    czekanie = settings.runner_zapytanie_timeout_s + limit_s + _ZAPAS_OKNA_S
    wynik = await zapytania_runnera._wyslij_i_sprawdz(
        runner_id, "wybierz_katalog", {"limit_s": limit_s}, wyslij, czekanie)
    return _sprawdz_wybor(wynik)


def _sprawdz_wybor(wynik: Any) -> dict:
    """{wynik, sciezka}: lista wynikow zamknieta, sciezka tylko przy `wybrano`."""
    if not isinstance(wynik, dict) or "sciezka" not in wynik:
        raise _zly_ksztalt("wynik wyboru katalogu nie ma pola sciezka")
    rodzaj = wynik.get("wynik")
    if rodzaj == "wybrano":
        return {"wynik": rodzaj, "sciezka": _niepusty_napis(wynik, "sciezka", _MAX_SCIEZKA)}
    if rodzaj not in _BEZ_SCIEZKI or wynik["sciezka"] is not None:
        raise _zly_ksztalt("nieznany wynik wyboru katalogu albo sciezka bez wyboru")
    return {"wynik": rodzaj, "sciezka": None}


async def podlacz_projekt(
    s: AsyncSession, tenant_id: str, runner_id: str, path: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> dict:
    """Prosi wskazanego runnera o `detect_stack` i zapisuje projekt zespolu."""
    await _sprawdz_runnera(s, tenant_id, runner_id, polaczone)
    _, wynik = await zapytania_runnera.zapytaj_runnera_online(
        s, tenant_id, "detect_stack", {"sciezka": path}, polaczone, wyslij, runner_id=runner_id)
    sciezka, nazwa, stos = _sprawdz_ksztalt(wynik)
    projekt = Project(
        tenant_id=tenant_id, runner_id=runner_id, path=sciezka, name=nazwa, stack=stos)
    s.add(projekt)
    try:
        await s.flush()
        pozycja = _pozycja(projekt)   # przed commitem: po nim obiekt bywa wygasniety
        await s.commit()
    except IntegrityError:
        # rownolegle podlaczenie tego samego katalogu: przegralismy z ograniczeniem unikalnosci
        await s.rollback()
        if await _istnieje(s, tenant_id, runner_id, sciezka):
            raise _duplikat() from None
        raise
    return pozycja


async def sciezka_projektu(s: AsyncSession, tenant_id: str, project_id: str) -> str:
    """Sciezka katalogu projektu zespolu na maszynie runnera (HAR-80); obcy projekt to NieZnaleziono."""
    sciezka = (await s.execute(
        select(Project.path).where(Project.id == project_id, Project.tenant_id == tenant_id)
    )).scalar_one_or_none()
    if sciezka is None:
        raise NieZnaleziono("projekt nieznany")
    return sciezka


async def projekt_zespolu(
    s: AsyncSession, tenant_id: str, project_id: str, *, blokuj: bool = False,
) -> Project:
    """Projekt zespolu (HAR-180); obcy albo nieznany to NieZnaleziono. Wynik zostaje w serwisach.
    `blokuj=True` blokuje wiersz (`FOR NO KEY UPDATE`) do konca transakcji. Blokada nie wstrzymuje
    startu runu: FK run.project_id bierze FOR KEY SHARE, ktore z FOR NO KEY UPDATE sie nie wyklucza."""
    zapytanie = select(Project).where(Project.id == project_id, Project.tenant_id == tenant_id)
    if blokuj:
        # blokade widzi tylko PostgreSQL, a mutmut biegnie bez bazy: warianty zabija tabela HAR-180.toml (z baza)
        zapytanie = zapytanie.with_for_update(key_share=True)  # pragma: no mutate
    projekt = (await s.execute(zapytanie)).scalar_one_or_none()
    if projekt is None:
        raise NieZnaleziono("projekt nieznany")
    return projekt


def sciezka_pliku_projektu(projekt: Project, wzgledna: str) -> str:
    """Sciezka pliku w repozytorium projektu na maszynie runnera; `~/...` zostaje bez zmian
    (plik z katalogu domowego uzytkownika, rozwijany przez runnera)."""
    return wzgledna if wzgledna.startswith("~/") else f"{projekt.path}/{wzgledna}"


async def czytaj_plik_projektu(
    s: AsyncSession, tenant_id: str, projekt: Project, wzgledna: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> str:
    """Tresc pliku odczytana WYLACZNIE przez runnera tego projektu (HAR-180): offline to
    RunnerOffline, odmowa runnera to PlikPozaZakresem albo StanNiemozliwy, zly ksztalt odpowiedzi
    to StanNiemozliwy - nigdy zastepstwo innym runnerem."""
    _, wynik = await zapytania_runnera.zapytaj_runnera_online(
        s, tenant_id, "read_file", {"sciezka": sciezka_pliku_projektu(projekt, wzgledna)},
        polaczone, wyslij, runner_id=projekt.runner_id)
    if not isinstance(wynik, dict) or not isinstance(wynik.get("tresc"), str):
        raise _zly_ksztalt("pole tresc nie jest napisem")
    return wynik["tresc"]


async def zapisz_plik_projektu(
    s: AsyncSession, tenant_id: str, projekt: Project, wzgledna: str, tresc: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> None:
    """Zapis pliku WYLACZNIE przez runnera tego projektu (HAR-181), z utworzeniem brakujacych
    katalogow. Odmowa runnera to PlikPozaZakresem albo StanNiemozliwy z jego komunikatem."""
    await zapytania_runnera.zapytaj_runnera_online(
        s, tenant_id, "write_file",
        {"sciezka": sciezka_pliku_projektu(projekt, wzgledna), "tresc": tresc,
         "utworz_katalogi": True},
        polaczone, wyslij, runner_id=projekt.runner_id)


async def utworz_plik_projektu(
    s: AsyncSession, tenant_id: str, projekt: Project, wzgledna: str, tresc: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> None:
    """Nowy plik przez runnera projektu (HAR-282); zajeta nazwa to StanNiemozliwy, a stary runner
    bez `create_file` odmawia - nigdy zastepstwo nadpisujacym `write_file`."""
    await zapytania_runnera.zapytaj_runnera_online(
        s, tenant_id, "create_file",
        {"sciezka": sciezka_pliku_projektu(projekt, wzgledna), "tresc": tresc,
         "utworz_katalogi": True},
        polaczone, wyslij, runner_id=projekt.runner_id)


async def usun_plik_projektu(
    s: AsyncSession, tenant_id: str, projekt: Project, wzgledna: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> None:
    """Usuniecie pliku (nie katalogu) WYLACZNIE przez runnera tego projektu (HAR-181)."""
    await zapytania_runnera.zapytaj_runnera_online(
        s, tenant_id, "delete_file", {"sciezka": sciezka_pliku_projektu(projekt, wzgledna)},
        polaczone, wyslij, runner_id=projekt.runner_id)


async def capabilities_projektu(
    s: AsyncSession, tenant_id: str, project_id: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> dict:
    """Capabilities z `.cockpit/project.yaml` (HAR-278), czytane przez runnera projektu, bez blokady
    i bez zapisu. Brak pliku to pusta mapa; kazda inna odmowa albo zly plik to blad.
    Pozycja z bledna komenda jest pomijana tak jak w silniku."""
    projekt = await projekt_zespolu(s, tenant_id, project_id)
    try:
        tekst = await czytaj_plik_projektu(
            s, tenant_id, projekt, PLIK_PROJEKTU.as_posix(), polaczone, wyslij)
    except StanNiemozliwy as e:
        if str(e) != KOMUNIKAT_BRAK_PLIKU:
            raise
        return {"project_id": projekt.id, "capabilities": {}}
    return {"project_id": projekt.id, "capabilities": odczytaj_capabilities(tekst)}


async def zmien_projekt(
    s: AsyncSession, tenant_id: str, project_id: str, capabilities: dict[str, str | None],
    polaczone: frozenset[str], wyslij: Wyslij,
) -> dict:
    """Zapisuje capabilities w `.cockpit/project.yaml` projektu przez jego runnera (HAR-180).

    Odczyt, zmiana w miejscu (ruamel round-trip) i zapis; zapis tylko po udanym odczycie
    i walidacji pliku. PATCH tego samego projektu sa szeregowane blokada wiersza Project
    (`FOR NO KEY UPDATE` trzymany w tej samej transakcji przez odczyt i zapis), wiec nie gubia
    zmian. Blokada nie wstrzymuje startu runu: FK run.project_id bierze FOR KEY SHARE, ktore
    z FOR NO KEY UPDATE sie nie wyklucza.
    Edycja pliku w edytorze poza kokpitem nadal moze sie nadpisac - kokpit jej nie widzi."""
    # blokade widzi tylko PostgreSQL, a mutmut biegnie bez bazy: warianty zabija tabela HAR-180.toml (z baza)
    projekt = await projekt_zespolu(s, tenant_id, project_id, blokuj=True)  # pragma: no mutate
    wzgledna = PLIK_PROJEKTU.as_posix()
    tekst = await czytaj_plik_projektu(s, tenant_id, projekt, wzgledna, polaczone, wyslij)
    nowy, po_zmianie = zmien_capabilities(tekst, capabilities)
    await zapytania_runnera.zapytaj_runnera_online(
        s, tenant_id, "write_file",
        {"sciezka": sciezka_pliku_projektu(projekt, wzgledna), "tresc": nowy},
        polaczone, wyslij, runner_id=projekt.runner_id)
    return {"project_id": projekt.id, "capabilities": po_zmianie}


async def projekty_zespolu(s: AsyncSession, tenant_id: str) -> list[dict]:
    """Projekty zespolu od najnowszego."""
    projekty = (await s.execute(
        select(Project).where(Project.tenant_id == tenant_id)
        .order_by(Project.created_at.desc(), Project.id.desc())
    )).scalars().all()
    return [_pozycja(p) for p in projekty]
