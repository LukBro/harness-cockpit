"""Sprawdzenie komendy projektu i lista gotowosci projektu (HAR-280).

Wszystko od strony uzytkownika idzie przez runnera PROJEKTU. Odczyty z bazy sa na poczatku,
a przed pierwszym pytaniem runnera transakcja jest zamknieta: komenda trwa minuty.
Warunek gotowosci, ktorego nie umiemy sprawdzic, to `nie_sprawdzono`, nigdy `tak`.
"""
from __future__ import annotations

import time
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from cockpit.db.models import Event, Run

from . import projekty
from .errors import BladDziedziny, RunnerOffline, StanNiemozliwy
from .katalog import _PRIORYTET, _SCISLE, _sprawdz_ksztalt
from .projekt import BLEDNA_CAPABILITY, PLIK_PROJEKTU, _yaml, _zbuduj, zmien_capabilities
from .runs import pierwszy_runner_online
from .skills import _mapa_frontmattera, skill_z_tekstu
from .tickety import _skrot_poprawny
from .workflow import Problem
from .zapytania_runnera import Wyslij, _wyslij_i_sprawdz

LIMIT_SPRAWDZENIA_S = 600
LIMIT_KOMENDY_GOTOWOSCI_S = 120
BUDZET_KOMEND_S = 300
ZAPAS_S = 15                  # drenaz 5 s po stronie runnera i przesyl odpowiedzi
LIMIT_CZEKANIA_CLAUDE_S = 25  # runner daje `claude auth status` 10 s
_STANY_KOMENDY = ("zaliczona", "niezaliczona", "limit_czasu")
# kody, po ktorych wiemy, ze integracja nie dziala; reszta to "nie sprawdzilem"
_KODY_ODMOWY_TICKETOW = ("brak_tokenu", "token_odrzucony", "nie_znaleziono", "blad_dostawcy")


async def _projekt_i_runner(
    s: AsyncSession, tenant_id: str, project_id: str, polaczone: frozenset[str],
) -> tuple[str, str, bool]:
    """(sciezka, runner_id, online) projektu zespolu; obcy projekt to NieZnaleziono."""
    projekt = await projekty.projekt_zespolu(s, tenant_id, project_id)
    sciezka, runner_id = projekt.path, projekt.runner_id
    online = await pierwszy_runner_online(s, tenant_id, polaczone, runner_id) is not None
    return sciezka, runner_id, online


async def _sprawdz_komende(
    runner_id: str, sciezka: str, nazwa: str, limit_s: float, wyslij: Wyslij,
) -> dict:
    wynik = await _wyslij_i_sprawdz(
        runner_id, "run_check", {"sciezka": sciezka, "capability": nazwa, "limit_s": limit_s},
        wyslij, limit_s + ZAPAS_S)
    if not isinstance(wynik, dict):
        raise StanNiemozliwy("runner zwrocil nieczytelny wynik komendy")
    stan, kod = wynik.get("stan"), wynik.get("kod_wyjscia")
    wyjscie, powod = wynik.get("wyjscie"), wynik.get("powod")
    if not (stan in _STANY_KOMENDY
            and (kod is None or type(kod) is int)
            and isinstance(wyjscie, str)
            and (powod is None and kod == 0 and wyjscie if stan == "zaliczona"
                 else isinstance(powod, str) and powod)):
        raise StanNiemozliwy("runner zwrocil nieczytelny wynik komendy")
    return {"stan": stan, "kod_wyjscia": kod, "wyjscie": wyjscie, "powod": powod}


async def sprawdz_komende(
    s: AsyncSession, tenant_id: str, project_id: str, nazwa: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> dict:
    """Uruchamia capability projektu u jego runnera; offline to RunnerOffline, bez zastepstwa."""
    sciezka, runner_id, online = await _projekt_i_runner(s, tenant_id, project_id, polaczone)
    if not online:
        raise RunnerOffline(projekty.KOMUNIKAT_OFFLINE)
    await s.commit()
    return await _sprawdz_komende(runner_id, sciezka, nazwa, LIMIT_SPRAWDZENIA_S, wyslij)


# --- warunki gotowosci ---------------------------------------------------------------------------

def _warunek(warunek: str, stan: str, powod: str | None = None) -> dict:
    # nazwy i powody pochodza z plikow uzytkownika; samotny surogat wywrocilby kodowanie JSON
    def bezpieczny(t: str) -> str:
        return t.encode("utf-8", "backslashreplace").decode("utf-8")

    return {"warunek": bezpieczny(warunek), "stan": stan,
            "powod": None if powod is None else bezpieczny(powod)}


async def _claude(runner_id: str, wyslij: Wyslij) -> dict:
    try:
        wynik = await _wyslij_i_sprawdz(
            runner_id, "stan_claude", {}, wyslij, LIMIT_CZEKANIA_CLAUDE_S)
    except BladDziedziny as e:
        return _warunek("claude", "nie_sprawdzono", str(e))
    wynik = wynik if isinstance(wynik, dict) else {}
    if wynik.get("zainstalowany") is False:
        return _warunek("claude", "nie", "brak programu claude w PATH runnera")
    if wynik.get("zainstalowany") is True:
        if wynik.get("zalogowany") is True:
            return _warunek("claude", "tak")
        if wynik.get("zalogowany") is False:
            return _warunek("claude", "nie", "claude nie jest zalogowany")
    return _warunek("claude", "nie_sprawdzono", "nie udalo sie odczytac stanu logowania claude")


async def _capabilities(
    runner_id: str, sciezka: str, wyslij: Wyslij,
) -> tuple[dict[str, str], list[Problem]] | None:
    """(capabilities z `project.yaml`, bledne wpisy); None, gdy pliku nie udalo sie odczytac."""
    try:
        wynik = await _wyslij_i_sprawdz(
            runner_id, "read_file", {"sciezka": f"{sciezka}/{PLIK_PROJEKTU.as_posix()}"}, wyslij)
        tresc = wynik.get("tresc") if isinstance(wynik, dict) else None
        if not isinstance(tresc, str):
            return None
        capabilities = zmien_capabilities(tresc, {})[1]   # waliduje plik (bez rozwijania `tickets`)
    except BladDziedziny:
        return None
    # bledny wpis (np. pusta komenda) nie moze po cichu zniknac z listy
    try:
        problemy = _zbuduj(_yaml().load(tresc), z_tickets=False)[1]
    except RecursionError:
        return None
    return capabilities, [p for p in problemy if p.kod == BLEDNA_CAPABILITY]


async def _komendy(
    runner_id: str, sciezka: str, odczytane: tuple[dict[str, str], list[Problem]] | None,
    wyslij: Wyslij,
) -> list[dict]:
    """Po jednej naraz; komendy, na ktore nie starcza budzetu, nie startuja."""
    if odczytane is None:
        return [_warunek(
            "capabilities", "nie_sprawdzono", "nie odczytano .cockpit/project.yaml")]
    capabilities, bledne = odczytane
    warunki = [_warunek(f"capability:{p.krok}", "nie_sprawdzono", p.komunikat) for p in bledne]
    if not capabilities and not warunki:
        return [_warunek("capabilities", "nie_sprawdzono", "projekt nie ma zadnych capabilities")]
    start = time.monotonic()
    for nazwa in capabilities:
        klucz = f"capability:{nazwa}"
        zostalo = BUDZET_KOMEND_S - (time.monotonic() - start)
        if zostalo <= 0:
            warunki.append(_warunek(
                klucz, "nie_sprawdzono", f"wyczerpany budzet {BUDZET_KOMEND_S} s na komendy"))
            continue
        try:
            wynik = await _sprawdz_komende(
                runner_id, sciezka, nazwa, min(LIMIT_KOMENDY_GOTOWOSCI_S, zostalo), wyslij)
        except BladDziedziny as e:
            warunki.append(_warunek(klucz, "nie_sprawdzono", str(e)))
            continue
        stan = {"zaliczona": "tak", "niezaliczona": "nie"}.get(wynik["stan"], "nie_sprawdzono")
        warunki.append(_warunek(klucz, stan, wynik["powod"]))
    return warunki


async def _integracja(runner_id: str, sciezka: str, wyslij: Wyslij) -> dict:
    nazwa = "integracja_ticketowa"
    try:
        wynik = await _wyslij_i_sprawdz(
            runner_id, "ticket_lista", {"projekt": sciezka, "filtr": None}, wyslij)
    except BladDziedziny as e:
        odmowa = getattr(e, "kod", None) in _KODY_ODMOWY_TICKETOW
        return _warunek(nazwa, "nie" if odmowa else "nie_sprawdzono", str(e))
    if not isinstance(wynik, list) or not all(_skrot_poprawny(w) for w in wynik):
        return _warunek(nazwa, "nie_sprawdzono", "runner zwrocil nieczytelna liste ticketow")
    return _warunek(nazwa, "tak")


def _odpadajace(projekty_runnera: list[dict], sciezka: str, capabilities: dict[str, str]) -> dict:
    """Warunek `skille`: reguly jak `pominiete_kroki`, priorytet zrodel jak w katalogu.
    Skill, ktorego nie da sie odczytac (takze przesloniety), to BladDziedziny."""
    projekt = next((p for p in projekty_runnera if p["projekt"] == sciezka), None)
    if projekt is None:
        return _warunek("skille", "nie_sprawdzono", "runner nie podal skilli tego projektu")
    pominiete = projekt.get("pominiete_skille")
    # brak pola (starszy runner) to brak dowodu, ze runner widzial wszystkie skille
    if not isinstance(pominiete, list) or not all(isinstance(n, str) for n in pominiete):
        return _warunek("skille", "nie_sprawdzono", "runner nie podal listy pominietych skilli")
    if pominiete:
        return _warunek(
            "skille", "nie_sprawdzono",
            f"skille poza zakresem runnera: {', '.join(pominiete)}")
    potrzeby: dict[str, list[str]] = {}
    for skill in sorted(projekt["skille"], key=lambda w: _PRIORYTET[(w["zrodlo"], w["podkatalog"])]):
        scisle = _SCISLE[(skill["zrodlo"], skill["podkatalog"])]
        if skill["frontmatter"] is None:
            # brak pola `nieczytelny` (starszy runner) to brak dowodu, ze plik przeczytano
            if scisle or skill.get("nieczytelny") is not False:
                return _warunek(
                    "skille", "nie_sprawdzono", f"nie odczytano skilla {skill['katalog']}")
            continue
        # `skill_z_tekstu` pomija po cichu zepsuty naglowek zrodla niescislego; tu to BlednySkill
        _mapa_frontmattera(skill["frontmatter"], f"'{skill['katalog']}'")
        sparsowany = skill_z_tekstu(
            f"---\n{skill['frontmatter']}\n---\n", skill["katalog"], scisle=scisle)
        if sparsowany is not None:
            potrzeby.setdefault(skill["katalog"], sparsowany.needs)
    if not potrzeby:
        return _warunek("skille", "nie_sprawdzono", "brak skilli do sprawdzenia")
    odpadaja = sorted(n for n, needs in potrzeby.items() if any(c not in capabilities for c in needs))
    if odpadaja:
        return _warunek("skille", "nie", f"brak capability dla skilli: {', '.join(odpadaja)}")
    return _warunek("skille", "tak")


async def _skille(
    runner_id: str, sciezka: str, capabilities: dict[str, str] | None, wyslij: Wyslij,
) -> dict:
    if capabilities is None:
        return _warunek("skille", "nie_sprawdzono", "nie odczytano capabilities projektu")
    try:
        wynik = await _wyslij_i_sprawdz(runner_id, "katalog_definicji", {}, wyslij)
        return _odpadajace(_sprawdz_ksztalt(wynik), sciezka, capabilities)
    except BladDziedziny as e:
        return _warunek("skille", "nie_sprawdzono", str(e))


async def _hooki(s: AsyncSession, tenant_id: str, project_id: str) -> dict:
    """Jedyny dowod dzialania hookow to zdarzenia `hook:*` dawnych runow tego projektu."""
    ostatnie = await s.scalar(
        select(func.max(Event.at)).join(Run, Run.id == Event.run_id).where(
            Event.tenant_id == tenant_id, Run.tenant_id == tenant_id,
            Run.project_id == project_id, Event.kind.like("hook:%")))
    if ostatnie is None:
        return _warunek("hooki", "nie_sprawdzono", "zaden run projektu nie przyslal zdarzenia hooka")
    return _warunek("hooki", "tak", f"ostatnie zdarzenie hooka: {ostatnie:%Y-%m-%d}")


async def gotowosc(
    s: AsyncSession, tenant_id: str, project_id: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> dict[str, Any]:
    sciezka, runner_id, online = await _projekt_i_runner(s, tenant_id, project_id, polaczone)
    hooki = await _hooki(s, tenant_id, project_id)
    await s.commit()
    if not online:
        niesprawdzone = [
            _warunek(n, "nie_sprawdzono", "runner projektu jest offline")
            for n in ("claude", "capabilities", "integracja_ticketowa", "skille")]
        return {"warunki": [
            _warunek("runner_online", "nie", projekty.KOMUNIKAT_OFFLINE), *niesprawdzone, hooki]}
    claude = await _claude(runner_id, wyslij)
    odczytane = await _capabilities(runner_id, sciezka, wyslij)
    komendy = await _komendy(runner_id, sciezka, odczytane, wyslij)
    integracja = await _integracja(runner_id, sciezka, wyslij)
    skille = await _skille(
        runner_id, sciezka, None if odczytane is None else odczytane[0], wyslij)
    return {"warunki": [
        _warunek("runner_online", "tak"), claude, *komendy, integracja, skille, hooki]}
