"""Silnik runu u runnera: wykonanie workflow wedlug grafu `needs` (HAR-80, D11).

Petla wykonania zyje w runnerze, a kokpit wylicza stan runu ze zdarzen. Silnik waliduje
workflow, tworzy worktree, materializuje skille i uruchamia kroki rownolegle tam, gdzie
pozwala `needs`. Krok z `approval: true` zawiesza run na bramce BEZ procesu agenta
(HAR-172): silnik zapisuje checkpoint z `waiting_on` w chwili trafienia na bramke (bez
zdarzenia), kroki niezalezne od bramki dochodza do konca, potem drugi zapis, pauza testowa
i `step_waiting` jako ostatnie zdarzenie runu. Wszystkie odczyty (rejestr skilli,
workflow, project.yaml) ida z worktree (stan z commita), nie z repozytorium uzytkownika.
Silnik nie sprzata worktree: zostaje do odbioru. Fan-out i konsensus (HAR-83, HAR-95) oraz foreach (HAR-98).

Foreach (HAR-98): krok z `foreach: <artefakt>#<pole>` ma tyle wariantow `a1..aN`, ile pozycji ma lista
z artefaktu. N liczymy z dysku przy starcie kroku (albo przy bramce) i utrwalamy w katalogu runu
(`<katalog_runu>/<krok>/foreach.json`, poza repozytorium i checkpointem); wiersze otwarte przez
`step_waiting`/`step_started`, krok po decyzji i konsument uzywaja utrwalonego N, nie liczba od nowa
ze zmiennego pliku. Ponowienie kroku liczy liste od nowa i nadpisuje utrwalone N, gdy lista nie jest
pusta; pusta lista pomija krok (`pusty_foreach`) i zostawia plik z N z poprzedniej proby. `_wejscie` czyta
ten plik dla konsumenta artefaktu, gdy wybranym producentem jest krok z foreach (`_producent`:
najblizszy niepominiety, a gdy wszyscy pominieci, najblizszy). Konsumenta, ktorego wszyscy
producenci artefaktu z `consumes` wypadli, graf pomija. Gdy zginelo samo zrodlo `foreach` (bez
`consumes`), graf pomija krok tylko przy utracie z presetu i bez `approval`; inaczej krok konczy sie
bledem (HAR-248). Plik o tej nazwie z repozytorium nie zastepuje producentow, ktorzy wszyscy
wypadli (HAR-319).

Petla naprawcza (HAR-109, D28): krok z `on_fail: {retry, max}` po porazce wraca do celu `retry`
(wszystkie kroki na sciezce `needs` od celu do kroku nieudanego) z raportem porazki jako
wejsciem celu, co najwyzej `max` razy; potem `step_failed` z powodem wyczerpania i koniec runu.
Kazdy start kroku zwieksza jego licznik prob (checkpoint: `proby`), a zdarzenia kroku niosa `attempt`.

Wznowienie po decyzji (HAR-173): `wznow_run` czyta WYLACZNIE checkpoint z dysku i kopie
workflow w katalogu runu, wiec dziala w nowej instancji runnera. `approve` zapisuje decyzje
jako artefakt wejsciowy kroku za bramka, zeruje `waiting_on` w checkpoincie i dopiero potem
rusza petla planu (ta sama co w `wykonaj_run`) od stanow z checkpointu; `reject` zamyka
checkpoint i konczy run bez startu kroku. Polecenie, ktore nie pasuje do oczekiwania
(powtorzone, dla innego kroku, nieznana decyzja), jest ignorowane zdarzeniem `resume_ignored`.
Kroki zabite przy smierci runnera (stan `w_toku`) nie sa wznawiane: dostaja `step_failed`.

Kazda sciezka konczy sie zdarzeniem `run_finished`. Wyjatki: zawieszenie na bramce (ostatnie
zdarzenie to `step_waiting`; `run_finished` zmienilby w kokpicie `waiting` na "do odbioru"),
anulowanie (`CancelledError`, po anulowaniu zadan krokow; `step_aborted` zglasza klient po
`cancel_run`, a `zamknij_checkpoint` zamyka checkpoint z bramka) i bledy samego `emit`
(np. `BrakMiejsca`) - decyduje o nich wolajacy. Nieudany zapis checkpointu to `step_failed`
kroku bramki (bez `step_waiting`) i `run_finished`. Wyjatek wznowienia: polecenie ignorowane
konczy sie samym `resume_ignored`.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import time
import weakref
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cockpit.services.errors import BladDziedziny
from cockpit.services.kroki_systemowe import (
    CAPABILITY_MUTATE_DIFF,
    PLIK_LINII,
    SYSTEM_CHECK,
    opis_kroku,
)
from cockpit.services.invariants import profil_roli
from cockpit.services.projekt import Projekt, wczytaj_projekt
from cockpit.services.skills import Rejestr, materializuj, rozstrzygnij_rejestr
from cockpit.services.workflow import (
    Krok,
    Preset,
    Problem,
    Workflow,
    ma_bledy,
    wczytaj_workflow,
    zastosuj_preset,
)
from cockpit.services.workflow_walidacja import waliduj_workflow
from runner.agent import (
    ProfilBackendu,
    SpecKroku,
    etykieta_pliku,
    id_wariantu,
    podkatalog_wariantu,
    polecenie_agenta,
    sciezka_wyjscia_wariantu,
    zbuduj_prompt,
)
from runner.bufor import BladBufora
from runner.checkpoint import (
    BladCheckpointu,
    ZMIENNA_PAUZY,
    Checkpoint,
    Oczekiwanie,
    StanKrokuCheckpointu,
    wczytaj_checkpoint,
    zapisz_checkpoint,
)
from runner.dowody import wykonaj_check, wykonaj_mutate_diff
from runner.graf import PowodPominiecia, StanKroku, kroki_do_powtorzenia, nastepne
from runner.konsensus import WynikWariantu, rozstrzygnij
from runner.kotwice import PLIK_NOTATKI
from runner.krok import (
    KATALOG_RUNU,
    ZAMEK_ZAPISOW_SILNIKA,
    PomiarKroku,
    WynikKroku,
    _blad_identyfikatora,
    _zapisz_atomowo,
    wykonaj_krok,
    zglos_zapis_silnika,
)
from runner.kontekst import Manifest, zloz_manifest
from runner.krok_diff import wykonaj_diff
from runner.tickety.zamrozenie import ostrzezenie_o_opisie, ticket_ze_zlecenia, zamroz
from runner.weryfikacja import kroki_weryfikujace
from runner.worktree import WorktreeRunu, katalog_runu, utworz_worktree
from runner.zakres import Zakres, ZlaKonfiguracjaZakresu

Emit = Callable[[dict], Awaitable[None]]
UruchomAgenta = Callable[..., Awaitable[WynikKroku]]

NAZWA_WORKFLOW = re.compile(r"[A-Za-z0-9_.-]{1,64}")
# Katalog workflow w repozytorium: odczyt idzie z worktree (stan z commita). Stala, bo literal
# w funkcji przezywa mutacje wielkosci liter na systemach plikow bez jej rozrozniania (macOS).
KATALOG_WORKFLOW = Path(".cockpit") / "workflows"
KROK_WALIDACJI = "walidacja"   # krok bledu i ostrzezen walidatora przed startem krokow
KROK_TICKETU = "ticket"        # krok zdarzenia `ticket_ostrzezenie` (HAR-117)
TEKST_CZEKANIA = "czeka na decyzję człowieka (approval)"
TEKST_PRZERWANIA = "przerwany przy śmierci runnera — nie wznawiamy"
TEKST_NARUSZENIA = "krok {} naruszył niezmiennik reviewer_readonly albo nie dało się tego sprawdzić"
DECYZJE = ("approve", "reject")
LINIE_OGONA = 20   # ostatnie linie `output` kroku nieudanego w raporcie porazki (HAR-109)
KATALOG_ARTEFAKTOW = KATALOG_RUNU / "artifacts"   # decyzje czlowieka jako wejscia krokow
PLIK_LICZBY_FOREACH = "foreach.json"   # utrwalone N kroku foreach w katalogu runu (HAR-98)
PLIK_ELEMENTU = "element.json"   # pozycja listy `foreach` w katalogu wariantu (HAR-98)
# blokada per run: sprawdzenie oczekiwania i zapis checkpointu bez `waiting_on` sa atomowe
# wzgledem drugiego polecenia `resume`; slaba mapa nie trzyma blokad zakonczonych runow
_BLOKADY: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


class BladStartu(Exception):
    """Run nie moze ruszyc: tekst to lista problemow, jeden w linii (D4)."""


class BladWznowienia(BladDziedziny):
    """Run nie da sie wznowic z checkpointu (worktree, workflow, stan); tekst to powod."""


class PorazkaKroku(Exception):
    """Krok zbudowany przez silnik nie ruszyl (prompt, model); tekst to powod."""


# Bledy granic wywolan, ktore zamieniamy na `step_failed` + `run_finished` (HAR-242);
# `CancelledError` nie jest ich podklasa, wiec anulowanie leci dalej.
BLEDY_GRANICY = (BladDziedziny, OSError, KeyError, ValueError)


def _tekst_bledu(e: Exception) -> str:
    """`str(KeyError('x'))` to samo `'x'` i nic nie mowi; reszta zostaje bez zmian."""
    return f"brak klucza {e}" if isinstance(e, KeyError) else str(e)


def _powod_wyjatku(id_kroku: str, e: Exception) -> str:
    """Powod porazki kroku (albo wariantu) z wyjatku zadania; `BladBufora` obsluguje wolajacy.

    `PorazkaKroku` i bledy granic niosa swoj tekst. Kazdy inny wyjatek (kod runnera, biblioteka)
    to porazka kroku, nie petli planu: inaczej run wisi w `running` bez `run_finished`. Jego powod
    niesie sama nazwe typu, bo tresc wyjatku moze niesc sekret."""
    if isinstance(e, PorazkaKroku):
        return str(e)
    if isinstance(e, BLEDY_GRANICY):
        print(f"krok {id_kroku[:36]!r} zakonczony bledem: {type(e).__name__}", file=sys.stderr)
        return _tekst_bledu(e)
    nazwa_typu = type(e).__name__
    print(f"krok {id_kroku[:36]!r} zakonczony bledem: {nazwa_typu}", file=sys.stderr)
    return f"nieoczekiwany wyjątek kroku: {nazwa_typu}"


@dataclass(frozen=True)
class Przygotowany:
    worktree: WorktreeRunu
    workflow: Workflow
    rejestr: Rejestr
    projekt: Projekt
    repozytorium: Path
    # ostrzezenia walidatora przy starcie runu (HAR-99); wznowienie ich nie niesie
    ostrzezenia: tuple[Problem, ...] = ()
    # preset runu (HAR-248): `workflow` jest juz po nalozeniu, `wylaczone` to kroki wylaczone
    preset: str = Preset.standardowy.value
    wylaczone: frozenset[str] = frozenset()
    # z ostatniego planu: kroki pominiete presetem, ich artefaktow nie ma na dysku
    pominiete_presetem: frozenset[str] = frozenset()
    # z ostatniego planu: wszystkie kroki POMINIETY (dowolny powod), do wyboru producenta
    pominiete: frozenset[str] = frozenset()


# Wykonawca kroku systemowego: (krok, przygotowany run) -> wynik. Kazdy krok systemowy ma
# katalog `<katalog_runu>/<id kroku>`. Rejestr jest jedynym miejscem, ktore zna nazwy krokow
# systemowych po stronie runnera; opis kontraktu (produces/consumes/needs) lezy w
# `cockpit.services.kroki_systemowe`.
WykonawcaSystemowy = Callable[[Krok, Przygotowany], Awaitable[WynikKroku]]


async def _wykonaj_diff(krok: Krok, p: Przygotowany) -> WynikKroku:
    return await wykonaj_diff(
        p.worktree.sciezka, p.worktree.base_commit, p.worktree.katalog_runu / krok.id)


async def _wykonaj_check(krok: Krok, p: Przygotowany) -> WynikKroku:
    """Komenda capability kroku z project.yaml; jej brak tu (graf pomija krok wczesniej) to porazka."""
    capability = krok.capability
    if capability is None or capability not in p.projekt.capabilities:
        raise PorazkaKroku(f"brak capability {capability}")
    komenda = p.projekt.capabilities[capability]
    if capability == CAPABILITY_MUTATE_DIFF:
        # zmienione linie z kroku `diff` (walidator wymaga go wsrod przodkow przez `consumes`)
        producent = _krok_producenta(p, krok.id, PLIK_LINII)
        if producent is None:
            raise PorazkaKroku(f"brak kroku diff dla capability {capability}")
        return await wykonaj_mutate_diff(
            p.worktree.sciezka, komenda, p.worktree.katalog_runu / krok.id,
            p.worktree.katalog_runu / producent / PLIK_LINII,
            fail_on_survivors=krok.fail_on_survivors)
    return await wykonaj_check(
        p.worktree.sciezka, capability, komenda, p.worktree.katalog_runu / krok.id)


WYKONAWCY_SYSTEMOWI: Mapping[str, WykonawcaSystemowy] = {
    "diff": _wykonaj_diff,
    SYSTEM_CHECK: _wykonaj_check,
}


def _linia(problem: Problem) -> str:
    krok = problem.krok if problem.krok is not None else "-"
    return f"{krok}: {problem.kod}: {problem.komunikat}"


def _bledy(problemy: list[Problem]) -> str:
    return "\n".join(_linia(p) for p in problemy)


def _przygotuj(
    polecenie: Mapping[str, Any], dom: Path, root: Path | None, zakres: Zakres | None,
    run_id: str, backendy: Collection[str] | None = None,
) -> Przygotowany:
    """Walidacja polecenia, worktree, rejestr, workflow, project.yaml, kopia, materializacja.

    Ostrzezenia wczytania i walidatora (z `backendy` runnera) wracaja w
    `Przygotowany.ostrzezenia`. Blad wejscia (dysk, git, zakres, skill) konczy run bledem
    startu; nic nie powstaje na dysku przed sprawdzeniem nazwy workflow i zakresu."""
    nazwa = polecenie.get("workflow")
    if (
        not isinstance(nazwa, str)
        or not NAZWA_WORKFLOW.fullmatch(nazwa)
        or nazwa in (".", "..")
    ):
        raise BladStartu(f"niedozwolona nazwa workflow: {nazwa!r}")
    preset = polecenie.get("preset", Preset.standardowy.value)
    if preset not in list(Preset):
        raise BladStartu(f"nieznany preset: {preset!r}")
    wylaczone = frozenset()
    try:
        if zakres is None:
            zakres = Zakres.z_konfiguracji(scisle=True)
        repo = zakres.rozwiaz(polecenie.get("sciezka"))
        wt = utworz_worktree(repo, run_id, root)
        rejestr = rozstrzygnij_rejestr(wt.sciezka, dom)
        plik = wt.sciezka / KATALOG_WORKFLOW / f"{nazwa}.yaml"
        workflow, problemy = wczytaj_workflow(plik)
        if workflow is not None:
            workflow, wylaczone = zastosuj_preset(workflow, preset)
            problemy += waliduj_workflow(workflow, rejestr, dom, backendy=backendy)
        if workflow is None or ma_bledy(problemy):
            raise BladStartu(_bledy([p for p in problemy if ma_bledy([p])]))
        projekt, problemy_projektu = wczytaj_projekt(wt.sciezka)
        if projekt is None:
            raise BladStartu(_bledy(problemy_projektu))
        shutil.copyfile(plik, wt.katalog_runu / "workflow.yaml")
        materializuj({k.skill for k in workflow.kroki if k.skill is not None}, rejestr, wt.sciezka)
    # BladDziedziny i OSError koncza run w `wykonaj_run` (`except BLEDY_GRANICY`) z tym samym
    # tekstem - tu tylko ZlaKonfiguracjaZakresu, ktora nie jest bledem granicy
    except ZlaKonfiguracjaZakresu as e:
        raise BladStartu(str(e)) from e
    return Przygotowany(
        worktree=wt, workflow=workflow, rejestr=rejestr, projekt=projekt, repozytorium=repo,
        # po sprawdzeniu `ma_bledy` wyzej w `problemy` zostaly same ostrzezenia
        ostrzezenia=tuple(problemy), preset=preset, wylaczone=wylaczone)


def _sciezka_decyzji(step_id: str) -> Path:
    """Sciezka artefaktu decyzji wzgledem worktree."""
    return KATALOG_ARTEFAKTOW / f"decyzja_{step_id}.json"


def _zdarzenie(
    run_id: str, kind: str, step_id: str, agent_id: str, text: str, *,
    attempt: int | None = None, **reszta,
) -> dict:
    """Zdarzenie runu; `attempt` (numer proby kroku) tylko dla zdarzen kroku."""
    zdarzenie = {
        "kind": kind, "run_id": run_id, "step_id": step_id, "agent_id": agent_id,
        "text": text, **reszta,
    }
    if attempt is not None:
        zdarzenie["attempt"] = attempt
    return zdarzenie


def _sciezka_raportu(cel: str, nr: int) -> Path:
    """Sciezka raportu porazki wzgledem worktree: artefakt celu petli naprawczej (HAR-109)."""
    return KATALOG_ARTEFAKTOW / cel / "_naprawa" / f"proba_{nr}.md"


def _przodkowie(p: Przygotowany, id_kroku: str) -> Iterator[Krok]:
    """Przodkowie kroku po `needs`, wszerz: od najblizszych. Wspolne miejsce szukania producenta:
    kroku pominietego presetem nie oddaje (nic nie zapisal, HAR-248), ale idzie przez jego `needs`."""
    kroki = {k.id: k for k in p.workflow.kroki}
    stos = list(kroki[id_kroku].needs)
    odwiedzeni: set[str] = set()
    while stos:
        kandydat = stos.pop(0)
        if kandydat in odwiedzeni or kandydat not in kroki:
            continue
        odwiedzeni.add(kandydat)
        krok = kroki[kandydat]
        if kandydat not in p.pominiete_presetem:
            yield krok
        stos.extend(krok.needs)


def _producent(
    p: Przygotowany, id_kroku: str, artefakt: str, tylko_systemowy: bool = False,
) -> Krok | None:
    """Wspolny wybor producenta `artefakt` wsrod przodkow: najblizszy niepominiety, a gdy wszyscy
    sa pominieci, najblizszy (jego brak zglasza dalej czytajacy). `None`: brak producenta.
    `tylko_systemowy`: kandydatami sa wylacznie kroki systemowe."""
    kandydaci = [
        k for k in _przodkowie(p, id_kroku)
        if not (tylko_systemowy and k.skill is not None) and artefakt in (
            opis_kroku(k).produces if k.skill is None else p.rejestr.skille[k.skill].produces)]
    return next(
        (k for k in kandydaci if k.id not in p.pominiete), kandydaci[0] if kandydaci else None)


def _krok_producenta(p: Przygotowany, id_kroku: str, artefakt: str) -> str | None:
    """Id kroku systemowego, ktory produkuje `artefakt` i jest przodkiem `id_kroku` (albo None):
    najblizszy niepominiety, a gdy wszystkie pominiete, najblizszy.

    Producent skillowy sie nie liczy (takze blizszy w grafie): wolajacy szukaja tylko artefaktu
    kroku systemowego, ktory zapisuje pod `<katalog_runu>/<id kroku>/`."""
    krok = _producent(p, id_kroku, artefakt, tylko_systemowy=True)
    return None if krok is None else krok.id


def _agenci_kroku(krok: Krok, liczba: int | None = None) -> list[str]:
    """Identyfikatory agentow kroku: id kroku (fanout 1, krok systemowy) albo `a1..aN` (HAR-83).

    `liczba` to dlugosc listy kroku z `foreach` (HAR-98): wtedy zawsze `a1..aN`, takze dla N = 1."""
    if krok.skill is None:
        return [krok.id]
    if liczba is not None:
        return [id_wariantu(i) for i in range(1, liczba + 1)]
    if krok.fanout == 1:
        return [krok.id]
    return [id_wariantu(i) for i in range(1, krok.fanout + 1)]


def _producent_skilla(p: Przygotowany, id_kroku: str, artefakt: str) -> Krok:
    """Producent `artefakt` ze skillem, ten sam co w `_wejscie`. Wolac tylko, gdy `_wejscie` zwrocilo
    sama nazwe artefaktu: wtedy producent jest skillowy (krok systemowy dalby sciezke bezwzgledna,
    a brak producenta odrzuca walidator `foreach_bez_producenta`)."""
    krok = _producent(p, id_kroku, artefakt)
    assert krok is not None and krok.skill is not None
    return krok


def _plik_liczby(katalog_runu: Path, krok: Krok) -> Path:
    """Plik z utrwalonym N kroku `foreach` w katalogu runu (nie w repozytorium i nie w checkpoincie)."""
    if (blad := _blad_identyfikatora(krok.id)) is not None:
        raise PorazkaKroku(blad)
    return katalog_runu / krok.id / PLIK_LICZBY_FOREACH


def _zapisz_liczbe(katalog_runu: Path, krok: Krok, liczba: int) -> None:
    """Utrwala N w chwili rozstrzygniecia foreach (start albo bramka); nadpisuje N poprzedniej proby."""
    try:
        _zapisz_atomowo(
            _plik_liczby(katalog_runu, krok), json.dumps({"liczba": liczba}).encode("ascii"))
    except OSError as e:
        raise PorazkaKroku(
            f"foreach {krok.foreach}: nie można zapisać liczby wierszy kroku {krok.id} "
            f"({type(e).__name__})") from e


def _liczba_wierszy(katalog_runu: Path, krok: Krok) -> int:
    """Utrwalone N kroku `foreach`; brak, nieczytelny albo zly plik to `PorazkaKroku` (nigdy zgadywanie)."""
    plik = _plik_liczby(katalog_runu, krok)
    try:
        dane = json.loads(plik.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as e:
        raise PorazkaKroku(
            f"foreach {krok.foreach}: nie można odczytać liczby wierszy kroku {krok.id} "
            f"({type(e).__name__})") from e
    liczba = dane.get("liczba") if isinstance(dane, dict) else None
    if isinstance(liczba, bool) or not isinstance(liczba, int) or liczba < 1:
        raise PorazkaKroku(
            f"foreach {krok.foreach}: niepoprawna liczba wierszy kroku {krok.id} w {PLIK_LICZBY_FOREACH}")
    return liczba


def _zrodlo_foreach(p: Przygotowany, krok: Krok) -> list[Any]:
    """Lista z artefaktu `<artefakt>#<pole>` kroku z `foreach`, czytana z dysku (HAR-98).

    Sciezka jak wejscie agenta (`_wejscie`); artefakt producenta bez prawa zapisu lezy w katalogu
    runu (`<katalog_runu>/<krok>/<artefakt>`), reszta wzgledem worktree. Kazdy blad wejscia to
    `PorazkaKroku` z `foreach <zrodlo>` w tekscie; pusta lista wraca jako `[]` (decyduje wolajacy)."""
    assert krok.foreach is not None
    zrodlo = krok.foreach
    artefakt, _, pole = zrodlo.partition("#")
    sciezki = _wejscie(p, krok.id, artefakt)
    if not sciezki:
        raise PorazkaKroku(f"foreach {zrodlo}: producent {artefakt} pominięty, brak listy")
    if len(sciezki) != 1:
        raise PorazkaKroku(
            f"foreach {zrodlo}: niejednoznaczne źródło ({len(sciezki)} wersji artefaktu "
            f"{artefakt} bez consensus)")
    sciezka = p.worktree.sciezka / sciezki[0]
    if sciezki[0] == artefakt:
        producent = _producent_skilla(p, krok.id, artefakt)
        assert producent.skill is not None
        if not profil_roli(p.rejestr.skille[producent.skill].role).zapis:
            sciezka = p.worktree.katalog_runu / producent.id / artefakt
    nazwa = str(sciezka)
    try:
        surowe = sciezka.read_bytes()
    except (OSError, ValueError) as e:
        raise PorazkaKroku(
            f"foreach {zrodlo}: nie można odczytać {nazwa} ({type(e).__name__})") from e
    try:
        tekst = surowe.decode("utf-8")
    except UnicodeDecodeError as e:
        raise PorazkaKroku(f"foreach {zrodlo}: {nazwa} nie jest poprawnym UTF-8") from e
    try:
        dane = json.loads(tekst)
    except (ValueError, RecursionError) as e:
        raise PorazkaKroku(
            f"foreach {zrodlo}: niepoprawny JSON w {nazwa} ({type(e).__name__})") from e
    if not isinstance(dane, dict):
        raise PorazkaKroku(f"foreach {zrodlo}: {nazwa} nie jest obiektem JSON")
    if pole not in dane:
        raise PorazkaKroku(f"foreach {zrodlo}: brak pola {pole} w {nazwa}")
    lista = dane[pole]
    if not isinstance(lista, list):
        raise PorazkaKroku(f"foreach {zrodlo}: pole {pole} nie jest listą")
    return lista


def _wiersze_z_dysku(p: Przygotowany, krok: Krok) -> list[str]:
    """Agenci kroku przy wznowieniu: dla `foreach` z utrwalonego N (best effort), inaczej jak zawsze.

    Brak albo zepsuty plik N zostaje przy `[krok.id]`: wiersze `a1..aN` otwarte przez
    `step_waiting` zna wtedy tylko kokpit (checkpoint nie niesie N)."""
    if krok.foreach is None:
        return _agenci_kroku(krok)
    try:
        liczba = _liczba_wierszy(p.worktree.katalog_runu, krok)
    except PorazkaKroku:
        return [krok.id]
    return _agenci_kroku(krok, liczba)


def _wejscia_wariantow(
    p: Przygotowany, krok: Krok, artefakt: str, liczba: int | None = None,
) -> list[str]:
    """Sciezki `artefakt` wszystkich wariantow producenta z fanoutem albo `foreach` (`liczba`):
    rola z zapisem pisze w worktree (sciezka wzgledna), rola bez zapisu w katalogu runu
    (sciezka bezwzgledna)."""
    assert krok.skill is not None
    zapis = profil_roli(p.rejestr.skille[krok.skill].role).zapis
    sciezki = []
    for agent_id in _agenci_kroku(krok, liczba):
        if zapis:
            sciezki.append(sciezka_wyjscia_wariantu(krok.id, agent_id, artefakt))
        else:
            sciezki.append(str(
                p.worktree.katalog_runu / krok.id / podkatalog_wariantu(agent_id) / artefakt))
    return sciezki


def _wejscie(p: Przygotowany, id_kroku: str, artefakt: str) -> list[str]:
    """Wejscia agenta dla artefaktu: sciezka bezwzgledna z kroku systemowego, sciezki wszystkich
    wariantow z producenta z `fanout > 1` albo `foreach` (N utrwalone, HAR-98), kopia zwyciezcy
    przy consensus, sciezka w katalogu runu od jedynego wariantu roli bez zapisu, inaczej sama
    nazwa. Producenta wybiera `_producent`. Gdy wszyscy producenci sa pominieci, wejscia nie ma."""
    krok = _producent(p, id_kroku, artefakt)
    if krok is None:
        # wszyscy producenci wypadli presetem: brak wejscia, nie plik o tej nazwie z repozytorium
        return [] if p.pominiete_presetem else [artefakt]
    if krok.id in p.pominiete:     # `_producent` oddaje pominietego tylko, gdy pominieci wszyscy
        return []
    if krok.skill is None:
        return [str(p.worktree.katalog_runu / krok.id / artefakt)]
    if krok.foreach is not None:
        # producent z foreach (HAR-98): jeden wariant na pozycje listy; N utrwalone przy
        # starcie producenta (nie z listy, ktora agent mogl zmienic)
        return _wejscia_wariantow(
            p, krok, artefakt, _liczba_wierszy(p.worktree.katalog_runu, krok))
    if krok.fanout > 1 and krok.consensus is not None:
        return [(KATALOG_ARTEFAKTOW / artefakt).as_posix()]   # kopia zwyciezcy (HAR-95)
    if krok.fanout > 1:
        return _wejscia_wariantow(p, krok, artefakt)
    skill = p.rejestr.skille[krok.skill]
    if profil_roli(skill.role).zapis:
        return [artefakt]
    return [str(_sciezka_artefaktu_wariantu(p, krok, skill, krok.id, artefakt, jeden=True))]


async def _krok_systemowy(krok: Krok, p: Przygotowany) -> WynikKroku:
    """Krok bez agenta: wykonawca z rejestru, artefakty w katalogu runu pod id kroku."""
    wykonawca = WYKONAWCY_SYSTEMOWI.get(krok.system)
    if wykonawca is None:
        raise PorazkaKroku(f"nieznany krok systemowy: {krok.system}")
    return await wykonawca(krok, p)


async def _zloz_i_zapisz_manifest(
    p: Przygotowany, krok: Krok, sciezki_planu: Sequence[str], wariant: str | None = None,
) -> Manifest:
    """Manifest kroku ze skillem w `<katalog_runu>/manifest-<id>.json`; blad konczy krok.

    Wariant kroku z fanoutem (`wariant` = agent_id) ma wlasny plik `manifest-<id>-<agent_id>.json`."""
    assert krok.skill is not None
    if (blad := _blad_identyfikatora(krok.id)) is not None:
        raise PorazkaKroku(blad)
    try:
        etykieta = etykieta_pliku(krok.id, wariant or krok.id, wariant is not None)
    except ValueError as e:
        raise PorazkaKroku(str(e)) from e
    # BladManifestu (BladDziedziny) konczy krok w petli zadan (`except BLEDY_GRANICY`) z tym samym
    # tekstem - osobny except bylby martwy
    manifest = await asyncio.to_thread(
        zloz_manifest, p.worktree.sciezka, krok.id, sciezki_planu, skill_id=krok.skill)
    # mutant ensure_ascii=None jest rownowazny (json czyta go jako bool); wariant True chroni reczny mutant HAR-169
    tresc = json.dumps(manifest.jako_listy(), ensure_ascii=False).encode()  # pragma: no mutate
    try:
        await asyncio.to_thread(
            _zapisz_atomowo, p.worktree.katalog_runu / f"manifest-{etykieta}.json", tresc)
    except OSError as e:
        raise PorazkaKroku(f"nie można zapisać manifestu kroku {krok.id}: {e}") from e
    return manifest


async def _odrzuc_krok(powod: str) -> WynikKroku:
    """Zadanie kroku, ktory nie moze ruszyc (zle wejscie `foreach`): wyjatek zadania to porazka kroku."""
    raise PorazkaKroku(powod)


async def _krok(
    run_id: str, id_kroku: str, p: Przygotowany, profil: ProfilBackendu,
    uruchom_agenta: UruchomAgenta, emit: Emit, zatwierdzone: frozenset[str] = frozenset(),
    *, proba: int, ogon: deque[str] | None = None, elementy: Sequence[Any] | None = None,
) -> WynikKroku:
    """Jeden krok: specyfikacja agenta, prompt, polecenie; blad budowy to `PorazkaKroku`.

    Krok z `foreach` (`elementy` = lista z artefaktu, HAR-98) zawsze idzie sciezka wariantow:
    jeden wariant `aI` na pozycje, a jego element lezy w `element.json` w katalogu wariantu
    (zapisany atomowo przed startem pierwszego agenta, sciezka wsrod wejsc wariantu).

    Krok systemowy idzie do wykonawcy z rejestru, bez agenta. Krok zatwierdzony na bramce
    dostaje artefakt decyzji jako ostatnie wejscie. Cel petli naprawczej w probie > 1 dostaje
    sciezke raportu porazki poprzedniej proby, jesli plik istnieje (HAR-109). Zdarzenia `output`
    niosa numer proby, a ich tekst trafia do `ogon` (raport porazki)."""
    krok = next(k for k in p.workflow.kroki if k.id == id_kroku)
    if krok.skill is None:
        return await _krok_systemowy(krok, p)
    skill = p.rejestr.skille[krok.skill]
    if krok.fanout > 1 and PLIK_NOTATKI in skill.produces:
        # fail-closed: kotwice notatki sprawdza `wykonaj_krok` po nazwie artefaktu, a wariant ma
        # sciezke w podkatalogu; bez tego krok przeszedlby bez sprawdzenia (evidence_required)
        raise PorazkaKroku("fanout z notatką zmiany nieobsługiwany")
    if elementy is not None and PLIK_NOTATKI in skill.produces:
        raise PorazkaKroku("foreach z notatką zmiany nieobsługiwany")   # jak fanout, przed procesami
    wejscia = [w for artefakt in skill.consumes for w in _wejscie(p, id_kroku, artefakt)]
    if proba > 1:
        raport = _sciezka_raportu(id_kroku, proba - 1)
        try:
            (p.worktree.sciezka / raport).stat()
        except FileNotFoundError:
            pass
        except OSError as e:     # nie umiemy stwierdzic, czy raport jest: nie przepuszczamy
            raise PorazkaKroku(f"nie sprawdzono raportu porażki ({type(e).__name__})") from e
        else:
            wejscia.append(raport.as_posix())
    if id_kroku in zatwierdzone:
        wejscia.append(_sciezka_decyzji(id_kroku).as_posix())
    agenci = _agenci_kroku(krok, None if elementy is None else len(elementy))
    wejscia_agentow = [wejscia for _ in agenci]
    if elementy is not None:
        # rola bez zapisu nie dostaje pliku w worktree (migawka recenzenta): element lezy w katalogu
        # runu, jak artefakty wariantu (`_sciezka_artefaktu_wariantu`)
        if profil_roli(skill.role).zapis:
            sciezki_elementow = [sciezka_wyjscia_wariantu(krok.id, a, PLIK_ELEMENTU) for a in agenci]
        else:
            sciezki_elementow = [
                str(_sciezka_artefaktu_wariantu(p, krok, skill, a, PLIK_ELEMENTU)) for a in agenci]
        try:
            await asyncio.to_thread(_zapisz_elementy, p.worktree.sciezka, sciezki_elementow, elementy)
        except OSError as e:
            raise PorazkaKroku(
                f"foreach {krok.foreach}: nie można zapisać elementu ({type(e).__name__})") from e
        wejscia_agentow = [wejscia + [sciezka] for sciezka in sciezki_elementow]
    if len(agenci) == 1 and elementy is None:
        wynik = await _wariant(
            run_id, krok, skill, krok.id, False, wejscia, p, profil, uruchom_agenta, emit,
            proba, ogon)
        if krok.consensus is None or wynik.status != "zakonczony":
            return wynik
        # jeden wariant tez glosuje: pusty werdykt to brak dowodu (evidence_required)
        return await _konsensus(p, krok, skill, ((krok.id, wynik),), jeden=True)
    # fanout (HAR-83): warianty biegna rownolegle i wszystkie dobiegaja konca, takze po porazce
    # jednego; wyjatek wariantu to jego porazka, poza `BladBufora` (zepsuty zapis zdarzen)
    czasy: dict[str, int] = {}     # czas agenta kazdego wariantu (HAR-248)
    wyniki = await asyncio.gather(*(
        _wariant(run_id, krok, skill, agent_id, True, wejscia_agenta, p, profil, uruchom_agenta,
                 emit, proba, ogon, czasy)
        for agent_id, wejscia_agenta in zip(agenci, wejscia_agentow)), return_exceptions=True)
    wynik = _zbierz_warianty(krok.id, agenci, wyniki)
    wynik = replace(wynik, warianty=tuple(
        (a, replace(w, czas_ms=czasy[a] if a in czasy else None)) for a, w in wynik.warianty))
    if krok.consensus is None:
        return wynik
    return await _konsensus(p, krok, skill, wynik.warianty)


def _zapisz_elementy(
    korzen: Path, sciezki: Sequence[str], elementy: Sequence[Any],
) -> None:
    """`element.json` kazdego wariantu `foreach` w worktree, atomowo; `OSError` leci do wolajacego.

    `ensure_ascii` zostaje domyslne: samotny surrogat z JSON (`\\ud800`) nie da sie zakodowac
    do UTF-8, a po zapisie ASCII czytelnik dostaje ten sam element."""
    for sciezka, element in zip(sciezki, elementy):
        _zapisz_atomowo(korzen / sciezka, json.dumps(element).encode("ascii"))


# limity pol `context_manifest` obok manifestu (HAR-215); MUSZA byc zgodne z `EventIn` w kokpicie
LIMITY_POL_WARIANTU = {"model_profilu": 200,"backend": 64, "artefakt": 500}


def _sciezka_artefaktu_wariantu(
    p: Przygotowany, krok: Krok, skill: Any, agent_id: str, nazwa: str, jeden: bool = False,
) -> Path:
    """Gdzie lezy artefakt wariantu: rola z zapisem w worktree, bez zapisu w katalogu runu.

    `jeden` (fanout 1): artefakt pod zwykla nazwa, bez podkatalogu wariantu."""
    if jeden:
        if profil_roli(skill.role).zapis:
            return p.worktree.sciezka / nazwa
        return p.worktree.katalog_runu / krok.id / nazwa
    wzgledna = sciezka_wyjscia_wariantu(krok.id, agent_id, nazwa)   # tez waliduje `nazwa`
    if profil_roli(skill.role).zapis:
        return p.worktree.sciezka / wzgledna
    return p.worktree.katalog_runu / krok.id / podkatalog_wariantu(agent_id) / nazwa


def _kopiuj_zwyciezce(zrodla_i_cele: Sequence[tuple[Path, Path]]) -> None:
    for zrodlo, cel in zrodla_i_cele:
        cel.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(zrodlo, cel)


async def _konsensus(
    p: Przygotowany, krok: Krok, skill: Any, warianty: tuple[tuple[str, WynikKroku], ...],
    *, jeden: bool = False,
) -> WynikKroku:
    """Wynik kroku z `consensus` (HAR-95): glosuja zdane warianty; glos to werdykt z kontraktu
    skilla, a bez `verdict` pierwsza linia artefaktu (HAR-320).

    Zdany: artefakty zwyciezcy sa kopiowane do `KATALOG_ARTEFAKTOW/<nazwa>` (takze dla roli bez
    zapisu); podkatalogi wariantow zostaja. Niespelniony: krok nieudany z opisem, a zdane warianty
    dostaja `step_failed` (kazdy wiersz (krok, agent) musi sie zakonczyc). Naruszenie
    reviewer_readonly u dowolnego wariantu czyni krok niespelnionym: niezmiennik przed progiem."""
    assert krok.consensus is not None
    sciezki = {
        a: tuple(_sciezka_artefaktu_wariantu(p, krok, skill, a, n, jeden) for n in skill.produces)
        for a, _ in warianty}
    glosy = {
        a: WynikWariantu(
            status=w.status, artefakty=sciezki[a],
            werdykt=None if skill.verdict is None else (w.werdykt or ""))
        for a, w in warianty}
    r = rozstrzygnij(glosy, krok.consensus)
    if naruszyl := next(((a, w) for a, w in warianty if w.naruszenie_readonly), None):
        a, w = naruszyl
        # nazwa niezmiennika w opisie: `powod` wariantu po padzie to tylko np. kod wyjscia
        r = replace(r, zdany=False, zwyciezca=None, opis=(
            f"niezmiennik reviewer_readonly naruszony albo niesprawdzony, wariant {a}: {w.powod}"))
    if jeden:   # artefakty leza juz pod zwykla nazwa: bez kopii i bez wierszy wariantow
        if r.zwyciezca is None:
            # agent ruszyl: jego pomiar zostaje przy kroku (HAR-248)
            return WynikKroku(
                status="nieudany", powod=r.opis, kod_wyjscia=None, pomiar=warianty[0][1].pomiar)
        return dict(warianty)[r.zwyciezca]
    if r.zwyciezca is None:
        return WynikKroku(
            status="nieudany", powod=r.opis, kod_wyjscia=None, warianty=tuple(
                (a, w if w.status != "zakonczony" else replace(
                    w, status="nieudany", powod="konsensus niespełniony"))
                for a, w in warianty))
    cele = [p.worktree.sciezka / KATALOG_ARTEFAKTOW / n for n in skill.produces]
    try:
        await asyncio.to_thread(_kopiuj_zwyciezce, list(zip(sciezki[r.zwyciezca], cele)))
    except OSError as e:
        raise PorazkaKroku(f"nie można skopiować wyniku wariantu {r.zwyciezca}: {e}") from e
    return WynikKroku(
        status="zakonczony", powod=None, kod_wyjscia=dict(warianty)[r.zwyciezca].kod_wyjscia,
        warianty=warianty)


def _zbierz_warianty(
    id_kroku: str, agenci: Sequence[str], wyniki: Sequence[WynikKroku | BaseException],
) -> WynikKroku:
    """Wynik zbiorczy kroku z wynikow wariantow w kolejnosci `agenci`.

    Krok zdany tylko, gdy zdane sa wszystkie warianty; inaczej niesie powod i dowody pierwszego
    nieudanego, z jego agent_id w powodzie. Pomiar zbiorczy jest pusty: kazdy wariant ma swoj
    pomiar w `warianty` (suma z brakami byla by zmierzona tylko z pozoru, measured_or_null)."""
    zebrane: list[tuple[str, WynikKroku]] = []
    for agent_id, wynik in zip(agenci, wyniki):
        if isinstance(wynik, BladBufora) or not isinstance(wynik, Exception | WynikKroku):
            raise wynik         # zapis zdarzen albo anulowanie: decyduje wolajacy
        if isinstance(wynik, Exception):
            wynik = WynikKroku(
                status="nieudany", powod=_powod_wyjatku(id_kroku, wynik), kod_wyjscia=None)
        zebrane.append((agent_id, wynik))
    pierwszy = next(((a, w) for a, w in zebrane if w.status != "zakonczony"), None)
    if pierwszy is None:
        return WynikKroku(
            status="zakonczony", powod=None, kod_wyjscia=zebrane[0][1].kod_wyjscia,
            warianty=tuple(zebrane))
    agent_id, nieudany = pierwszy
    return WynikKroku(
        status="nieudany", powod=f"wariant {agent_id}: {nieudany.powod}",
        kod_wyjscia=nieudany.kod_wyjscia, werdykt=nieudany.werdykt, dowod=nieudany.dowod,
        warianty=tuple(zebrane))


def _wyjscia_agenta(krok: Krok, skill: Any, agent_id: str, wariant: bool) -> list[str]:
    """`produces` skilla; wariant roli z zapisem pisze w swoim podkatalogu worktree, a rola bez
    zapisu zostaje przy nazwie (runner zapisze ja w `<katalog_runu>/<krok>/agent_<id>/`)."""
    if not wariant or not profil_roli(skill.role).zapis:
        return list(skill.produces)
    return [sciezka_wyjscia_wariantu(krok.id, agent_id, n) for n in skill.produces]


async def _wariant(
    run_id: str, krok: Krok, skill: Any, agent_id: str, wariant: bool, wejscia: list[str],
    p: Przygotowany, profil: ProfilBackendu, uruchom_agenta: UruchomAgenta, emit: Emit,
    proba: int, ogon: deque[str] | None, czasy: dict[str, int] | None = None,
) -> WynikKroku:
    """Jeden agent kroku (caly krok bez fanoutu albo jeden wariant): manifest, spec, prompt,
    polecenie i uruchomienie. Wyjatek wariantu zostaje wyjatkiem, tlumaczy go `_zbierz_warianty`."""
    assert krok.skill is not None
    manifest = await _zloz_i_zapisz_manifest(
        p, krok, skill.consumes + skill.produces, agent_id if wariant else None)
    spec = SpecKroku(
        run_id=run_id, step_id=krok.id, agent_id=agent_id, skill_id=krok.skill,
        rola=skill.role, wejscia=wejscia, wyjscia=_wyjscia_agenta(krok, skill, agent_id, wariant),
        komendy={n: p.projekt.capabilities[n] for n in skill.needs if n in p.projekt.capabilities},
        budget_usd=krok.budget_usd, max_turns=krok.max_turns,
        # lekcje wchodza do manifestu raz na wpis, a do promptu raz jako plik
        kontekst=tuple(dict.fromkeys(w.sciezka for w in manifest.wpisy if w.sciezka is not None)),
        wariant=wariant,
    )
    id_kroku = krok.id
    # zly prompt (ValueError), brak modelu tieru (BrakModelu), zly budzet albo limit tur konczy
    # krok w petli zadan (`except BLEDY_GRANICY`) z tym samym tekstem - osobny except bylby martwy
    prompt = zbuduj_prompt(spec)
    argv = polecenie_agenta(spec, profil)
    dodatkowe: dict[str, object] = {}
    if PLIK_NOTATKI in skill.produces:
        producent = _krok_producenta(p, id_kroku, PLIK_LINII)
        if producent is not None:
            dodatkowe["zmienione_linie"] = p.worktree.katalog_runu / producent / PLIK_LINII
    if skill.verdict is not None:
        dodatkowe["werdykt"] = skill.verdict

    # model, backend i sciezka pierwszego artefaktu wzgledem katalogu runu (HAR-215); brak modelu
    # tieru rzucil juz `polecenie_agenta`
    pola = {"model_profilu": profil.modele[profil_roli(skill.role).tier], "backend": profil.backend}
    if skill.produces:
        sciezka_artefaktu = _sciezka_artefaktu_wariantu(
            p, krok, skill, agent_id, skill.produces[0], jeden=not wariant)
        try:
            wzgledna = sciezka_artefaktu.relative_to(p.worktree.katalog_runu)
        except ValueError:
            # poza katalogiem runu (nazwa bezwzgledna przy jednym agencie albo root zapisany
            # inaczej niz w checkpoincie): bez pola, UI pokaze „brak danych”
            pass
        else:
            pola["artefakt"] = str(wzgledna)
    # poza limitem kokpit odrzucilby pole 422, a runner ponawialby z bufora bez konca
    for nazwa in pola:
        limit = LIMITY_POL_WARIANTU[nazwa]
        if not 0 < len(pola[nazwa]) <= limit:
            raise PorazkaKroku(
                f"pole {nazwa} wariantu {agent_id} ma {len(pola[nazwa])} znaków, dozwolone 1-{limit}")

    await emit(_zdarzenie(
        run_id, "context_manifest", krok.id, agent_id, "", attempt=proba,
        manifest=manifest.jako_listy(), **pola))

    async def emit_proby(zdarzenie: dict) -> None:
        if zdarzenie.get("kind") == "output":
            zdarzenie = {**zdarzenie, "attempt": proba}
            if ogon is not None:
                ogon.append(str(zdarzenie.get("text", "")))
        await emit(zdarzenie)

    # bez `czasy` (jeden agent) nie czytamy zegara: czas kroku mierzy petla planu
    start = 0.0 if czasy is None else time.monotonic()
    try:
        return await uruchom_agenta(
            spec, argv, p.worktree.sciezka, emit_proby, katalog_runu=p.worktree.katalog_runu,
            prompt=prompt, **dodatkowe)
    finally:
        if czasy is not None:
            czasy[agent_id] = int((time.monotonic() - start) * 1000)


def _artefakty_kroku(p: Przygotowany, id_kroku: str) -> list[str]:
    """Artefakty (`produces`) kroku: z opisu kroku systemowego albo ze skilla (HAR-170)."""
    krok = next(k for k in p.workflow.kroki if k.id == id_kroku)
    if krok.skill is None:
        return list(opis_kroku(krok).produces)
    return list(p.rejestr.skille[krok.skill].produces)


def _dodatkowe_wyniku(
    p: Przygotowany, id_kroku: str, wynik: WynikKroku, udany: bool,
) -> dict[str, object]:
    """Pola zdarzenia konca kroku (albo wariantu) z jego wyniku: kotwice, dowod, werdykt, artefakty."""
    dodatkowe: dict[str, object] = {}
    if udany and _produkuje_notatke(p, id_kroku):
        dodatkowe["kotwice"] = list(wynik.kotwice)
    if wynik.dowod is not None:
        dodatkowe["dowod"] = dict(wynik.dowod)
    if wynik.werdykt is not None:
        dodatkowe["verdict"] = wynik.werdykt
    artefakty = _artefakty_kroku(p, id_kroku)
    if udany and artefakty:
        dodatkowe["artefakty"] = artefakty
    return dodatkowe


def _agent_zdarzenia(id_kroku: str, wynik: WynikKroku | None, udany: bool) -> str:
    """agent_id zdarzenia konca kroku: pierwszy nieudany wariant fanoutu, inaczej id kroku."""
    if wynik is not None and not udany:
        for agent_id, wynik_wariantu in wynik.warianty:
            if wynik_wariantu.status != "zakonczony":
                return agent_id
    return id_kroku


def _produkuje_notatke(p: Przygotowany, id_kroku: str) -> bool:
    """Czy skill kroku produkuje `notatka-zmiany.md` (krok systemowy nie ma skilla)."""
    krok = next(k for k in p.workflow.kroki if k.id == id_kroku)
    return krok.skill is not None and PLIK_NOTATKI in p.rejestr.skille[krok.skill].produces


async def _pauza_testowa() -> None:
    """Pauza miedzy zapisem checkpointu a `step_waiting` (test zabicia silnika w oknie).

    Tylko dla dodatniej liczby sekund; wartosc nieliczbowa zostawia komunikat i nie czeka."""
    surowa = os.environ.get(ZMIENNA_PAUZY)
    if surowa is None:
        return
    try:
        sekundy = float(surowa)
    except ValueError:
        print(f"{ZMIENNA_PAUZY}={surowa!r} nie jest liczba, pauza pominieta", file=sys.stderr)
        return
    if sekundy > 0:
        await asyncio.sleep(sekundy)


async def _zapis_do_konca(katalog: Path, cp: Checkpoint) -> None:
    """Zapis checkpointu w watku, ktorego NIE przerywa anulowanie zadania: watek nie daje sie
    zatrzymac, wiec po `CancelledError` czekamy na jego koniec i dopiero wtedy anulowanie
    opuszcza zadanie (re-raise). Wolac pod `_BLOKADY` runu: blokada trzyma sie do konca zapisu,
    wiec zamkniecie checkpointu po `cancel_run` nigdy nie wyprzedzi spoznionego `os.replace`."""
    zapis = asyncio.ensure_future(asyncio.to_thread(zapisz_checkpoint, katalog, cp))
    try:
        await asyncio.shield(zapis)
    except asyncio.CancelledError:
        while not zapis.done():
            try:
                await asyncio.wait([zapis])
            except asyncio.CancelledError:
                pass            # kolejne anulowanie tez czeka na watek; re-raise nizej
        if not zapis.cancelled():
            zapis.exception()   # blad zapisu przy anulowaniu: odebrany, bez ostrzezenia asyncio
        raise


async def _zapisz(p: Przygotowany, cp: Checkpoint) -> BladCheckpointu | None:
    """Zapis checkpointu pod blokada runu; blad dysku wraca jako wartosc (silnik konczy run
    bledem). Nie jest wolany pod `_BLOKADY` (`_wykonaj_plan` dziala po `_przyjmij_decyzje`)."""
    try:
        async with _BLOKADY.setdefault(cp.run_id, asyncio.Lock()):
            await _zapis_do_konca(p.worktree.katalog_runu, cp)
    except BladCheckpointu as e:
        return e
    return None


def _checkpoint(
    run_id: str, nazwa: str, p: Przygotowany, stany: Mapping[str, StanKroku],
    startowane: Mapping[str, int], czeka: Oczekiwanie | None, naruszenie_readonly: str | None,
) -> Checkpoint:
    return Checkpoint(
        run_id=run_id, repozytorium=str(p.repozytorium), workflow=nazwa,
        base_commit=p.worktree.base_commit, worktree=str(p.worktree.sciezka),
        kroki={
            i: StanKrokuCheckpointu(stan.value, startowane.get(i, 0))
            for i, stan in stany.items()
        },
        waiting_on=czeka,
        preset=p.preset,
        naruszenie_readonly=naruszenie_readonly,
    )


def _pola_pomiaru(pomiar: PomiarKroku) -> dict:
    """Pola pomiaru zdarzenia konca kroku; brak kosztu to `unavailable`, nigdy zero."""
    return {
        "cost_usd": pomiar.cost_usd,
        "cost_source": "measured" if pomiar.cost_usd is not None else "unavailable",
        "tokens_in": pomiar.tokens_in, "tokens_out": pomiar.tokens_out,
        "num_turns": pomiar.num_turns, "session_id": pomiar.session_id,
        "model": pomiar.model, "tool_calls": pomiar.tool_calls,
    }


def _ogon_dowodu(p: Przygotowany, id_kroku: str, dowod: Mapping[str, object]) -> str:
    """`stdout_tail` z pliku dowodu kroku `check`; nieczytelny plik to linia, nie wyjatek."""
    try:
        plik = p.worktree.katalog_runu / id_kroku / str(dowod["plik"])
        # mutanty UTF-8 i None sa rownowazne (nazwa kodeka bez rozroznienia wielkosci liter,
        # domyslne kodowanie procesu to UTF-8); inne kodowanie chroni reczny mutant
        dane = json.loads(plik.read_text(encoding="utf-8"))  # pragma: no mutate
        return str(dane["stdout_tail"])
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as e:
        return f"ogon niedostępny ({type(e).__name__})"


def _zapisz_raport_porazki(
    p: Przygotowany, id_kroku: str, proba: int, cel: str, proba_celu: int,
    wynik: WynikKroku | None, powod: str | None, ogon: list[str],
) -> str | None:
    """Raport porazki jako artefakt celu petli naprawczej; `None` albo opis bledu zapisu."""
    blad = _blad_identyfikatora(cel)
    if blad is not None:
        return blad
    kod = wynik.kod_wyjscia if wynik is not None else None
    werdykt = wynik.werdykt if wynik is not None else None
    linie = [
        f"# Raport porażki kroku {id_kroku}", "",
        f"- krok: {id_kroku}",
        f"- próba kroku: {proba}",
        f"- kod wyjścia: {'brak' if kod is None else kod}",
        f"- powód: {'brak' if powod is None else powod}",
        f"- werdykt: {'brak' if werdykt is None else werdykt}",
        "", "## Ogon logu", "", *ogon,
    ]
    if wynik is not None and wynik.dowod is not None and "plik" in wynik.dowod:
        linie += ["", "## Ogon wyjścia komendy", "", _ogon_dowodu(p, id_kroku, wynik.dowod)]
    # mutant UTF-8 jest rownowazny (nazwa kodeka bez rozroznienia wielkosci liter);
    # inne kodowanie chroni reczny mutant
    tresc = ("\n".join(linie) + "\n").encode("utf-8")  # pragma: no mutate
    try:
        # rownolegly recenzent ma migawke worktree: zapis i zgloszenie pod jednym zamkiem,
        # inaczej migawka widzi plik bez zgloszenia i obciaza nim recenzenta
        plik = p.worktree.sciezka / _sciezka_raportu(cel, proba_celu)
        with ZAMEK_ZAPISOW_SILNIKA:
            _zapisz_atomowo(plik, tresc)
            zglos_zapis_silnika(plik, tresc)
    except OSError as e:
        return type(e).__name__
    return None


async def _obsluz_porazke(
    p: Przygotowany, krok: Krok, startowane: Mapping[str, int], wynik: WynikKroku | None,
    powod: str | None, ogon: list[str],
) -> tuple[str | None, list[str]]:
    """(tekst `step_failed`, kroki do powtorzenia) dla kroku z `on_fail` (HAR-109).

    `max` to liczba PONOWIEN: krok w probie `p` wraca, gdy `p - 1 < max`. Raport porazki
    powstaje tez przy wyczerpaniu. Brak mozliwosci ponowienia (blad zapisu raportu, zly cel)
    to porazka bez powtorzenia, nigdy cicha."""
    on_fail = krok.on_fail
    if on_fail is None:
        return powod, []
    # cel mogl zostac pominiety (np. brak capability) i nigdy nie wystartowac, a krok nieudany
    # i tak ruszyl (pominiety przodek liczy sie jak gotowy); bez startu celu nie ma do czego
    # wracac ani numeru raportu, wiec to porazka bez ponowienia i bez raportu
    if startowane.get(on_fail.retry, 0) == 0:
        return f"nie można ponowić kroku {krok.id}: cel {on_fail.retry} nie wystartował", []
    try:
        powtarzane = kroki_do_powtorzenia(p.workflow, on_fail.retry, krok.id)
    except ValueError as e:
        return f"nie można ponowić kroku {krok.id}: {e}", []
    blad = await asyncio.to_thread(
        _zapisz_raport_porazki, p, krok.id, startowane[krok.id], on_fail.retry,
        startowane[on_fail.retry], wynik, powod, ogon)
    if blad is not None:
        return f"nie zapisano raportu porażki ({blad})", []
    if startowane[krok.id] - 1 < on_fail.max:
        return powod, powtarzane
    return f"wyczerpany limit {on_fail.max} ponowień kroku {krok.id}", []


async def _blad_przed_startem(emit: Emit, run_id: str, tekst: str) -> None:
    """Dokladnie `step_failed` i `run_finished` kroku walidacji: bez pierwszego kokpit
    wyliczylby z samego `run_finished` falszywe "do odbioru" (evidence_required)."""
    await emit(_zdarzenie(run_id, "step_failed", KROK_WALIDACJI, "", tekst, bez_agenta=True))
    await emit(_zdarzenie(
        run_id, "run_finished", KROK_WALIDACJI, "", tekst,
        cost_usd=None, cost_source="unavailable"))


async def wykonaj_run(
    polecenie: Mapping[str, Any],
    emit: Emit,
    uruchom_agenta: UruchomAgenta = wykonaj_krok,
    *,
    profil: ProfilBackendu | None = None,
    dom: Path | None = None,
    root: Path | None = None,
    zakres: Zakres | None = None,
    backendy: Collection[str] | None = None,
) -> None:
    """Wykonuje workflow z polecenia `run_workflow`; zdarzenia idzie przez `emit`.

    `backendy` to nazwy backendow tego runnera (None = nieznane). Ostrzezenia walidatora ida
    zdarzeniami `warning` przed pierwszym krokiem i nie blokuja runu (HAR-99)."""
    run_id = polecenie.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        print("polecenie run_workflow bez poprawnego run_id odrzucone", file=sys.stderr)
        return
    try:
        profil = profil if profil is not None else ProfilBackendu.z_konfiguracji()
        dom = dom if dom is not None else Path.home()
    except BLEDY_GRANICY as e:      # `BladProfiluBackendu` jest błędem dziedziny
        await _blad_przed_startem(emit, run_id, _tekst_bledu(e))
        return
    try:
        p = await asyncio.to_thread(
            _przygotuj, polecenie, dom, root, zakres, run_id, backendy)
    except BladStartu as e:
        await _blad_przed_startem(emit, run_id, str(e))
        return
    except BLEDY_GRANICY as e:      # wyjatek spoza `BladStartu` nie ucieka bez konca runu
        await _blad_przed_startem(emit, run_id, _tekst_bledu(e))
        return

    ostrzezenie: str | None = None
    zlecenie_ticketu = polecenie.get("ticket")
    if zlecenie_ticketu is not None:
        # ticket zamrozony w katalogu runu (poza repozytorium) przed pierwszym krokiem (HAR-117)
        try:
            # projekt dla dostawcy to sciezka z polecenia (ta sama co worktree), nie id projektu
            ticket = await ticket_ze_zlecenia(zlecenie_ticketu, polecenie.get("sciezka"))
            await asyncio.to_thread(zamroz, p.worktree.katalog_runu, ticket)
        except BLEDY_GRANICY as e:
            await _blad_przed_startem(emit, run_id, _tekst_bledu(e))
            return
        ostrzezenie = ostrzezenie_o_opisie(ticket)
    if ostrzezenie is not None:
        # ticket bez opisu nie blokuje runu, ale zostaje w historii
        await emit(_zdarzenie(run_id, "ticket_ostrzezenie", KROK_TICKETU, "", ostrzezenie))
    for problem in p.ostrzezenia:
        # literal rodzaju wprost w wywolaniu: czyta go skaner rodzajow zdarzen w testach
        await emit(_zdarzenie(run_id, "warning", KROK_WALIDACJI, "", _linia(problem)))

    try:
        await _wykonaj_plan(
            run_id, polecenie["workflow"],     # nazwa sprawdzona w `_przygotuj`
            p, {k.id: StanKroku.OCZEKUJE for k in p.workflow.kroki}, {}, frozenset(),
            profil, uruchom_agenta, emit)
    except BLEDY_GRANICY as e:
        await _blad_przed_startem(emit, run_id, _tekst_bledu(e))


async def _wykonaj_plan(
    run_id: str, nazwa: str, p: Przygotowany, stany: dict[str, StanKroku],
    startowane: dict[str, int], zatwierdzone: frozenset[str], profil: ProfilBackendu,
    uruchom_agenta: UruchomAgenta, emit: Emit, naruszenie_readonly: str | None = None,
) -> None:
    """Petla planu wspolna dla `wykonaj_run` i `wznow_run`: rusza od podanych stanow krokow.

    `zatwierdzone` to kroki z bramka, ktorych decyzja juz zapadla: nie zatrzymuja sie drugi
    raz, a ich agent dostaje artefakt decyzji wsrod wejsc. `startowane` to licznik startow
    per krok (numer proby). Ponowienie kroku z `on_fail` cofa kroki sciezki do `OCZEKUJE`, a te
    z bramka wracaja do bramek: nowa decyzja czlowieka (HAR-109).

    `naruszenie_readonly` to id kroku, ktory zlamal reviewer_readonly. Dotyczy calego runu i nic
    go nie zeruje: od tej chwili zadne `on_fail` nie ponawia, a run konczy sie porazka (HAR-320)."""
    capabilities = p.projekt.capabilities
    w_toku: dict[asyncio.Task, tuple[str, float | None]] = {}     # None: krok nie ruszyl
    ostatni = "run"
    bramki = {k.id for k in p.workflow.kroki if k.approval and k.id not in zatwierdzone}
    krok_po_id = {k.id: k for k in p.workflow.kroki}
    ogony: dict[str, deque[str]] = {}
    oczekiwanie: Oczekiwanie | None = None     # najwyzej jedna zawieszona bramka naraz
    blad_zapisu: BladCheckpointu | None = None
    # wiersze `a1..aN` kroku z `foreach`, policzone z dysku przy ostatnim jego starcie albo bramce
    # (HAR-98); kroki bez `foreach` nie maja wpisu i uzywaja `_agenci_kroku`
    wiersze_foreach: dict[str, list[str]] = {}

    def wiersze(id_kroku: str) -> list[str]:
        return wiersze_foreach.get(id_kroku) or _agenci_kroku(krok_po_id[id_kroku])

    try:
        while True:
            zmiana_bez_zadania = False     # krok pominiety przez foreach: plan liczymy od nowa
            plan = nastepne(p.workflow, p.rejestr, capabilities, stany, wylaczone=p.wylaczone)
            p = replace(p, pominiete_presetem=plan.pominiete_presetem)
            for id_kroku, powod in plan.do_pominiecia.items():
                stany[id_kroku] = StanKroku.POMINIETY
                await emit(_zdarzenie(
                    run_id, "step_skipped", id_kroku, id_kroku,
                    f"{plan.powody[id_kroku].value}: {powod}",
                    attempt=startowane.get(id_kroku, 0) + 1))
            # od nowa w kazdym obiegu: petla naprawcza cofa stany, wznowienie wnosi je z checkpointu
            p = replace(p, pominiete=frozenset(
                i for i, stan in stany.items() if stan is StanKroku.POMINIETY))
            for id_kroku in plan.do_startu:
                if blad_zapisu is not None:
                    break      # bez dalszych startow; kroki w toku dobiegaja konca
                krok = krok_po_id[id_kroku]
                elementy: list[Any] | None = None
                blad_foreach: str | None = None
                if krok.foreach is not None:
                    if id_kroku in bramki and oczekiwanie is not None:
                        # krok trzyma oczekiwanie (albo czeka za inna bramka): jego wiersze sa juz
                        # otwarte i N nie jest rozstrzygane od nowa w kazdym obiegu petli
                        continue
                    # liczbe procesow rozstrzyga lista z dysku przy starcie kroku albo przy bramce
                    # (takze po ponowieniu), PRZED `step_started`, i utrwala N w katalogu runu.
                    # Krok po decyzji bramki trzyma sie utrwalonego N (HAR-98)
                    po_decyzji = id_kroku in zatwierdzone and id_kroku not in bramki
                    wiersze_foreach.pop(id_kroku, None)
                    try:
                        if po_decyzji:
                            # wiersze otwarte przez `step_waiting` zamyka kazda porazka tego kroku,
                            # takze blad czytania zrodla: najpierw utrwalone N
                            liczba = await asyncio.to_thread(
                                _liczba_wierszy, p.worktree.katalog_runu, krok)
                            wiersze_foreach[id_kroku] = _agenci_kroku(krok, liczba)
                        elementy = await asyncio.to_thread(_zrodlo_foreach, p, krok)
                        if po_decyzji:
                            if len(elementy) != liczba:
                                raise PorazkaKroku(
                                    f"foreach {krok.foreach}: lista zmieniła się po bramce: "
                                    f"było {liczba} pozycji, jest {len(elementy)}")
                        elif elementy:
                            await asyncio.to_thread(
                                _zapisz_liczbe, p.worktree.katalog_runu, krok, len(elementy))
                    except (PorazkaKroku, *BLEDY_GRANICY) as e:
                        blad_foreach = _tekst_bledu(e)
                        wiersze_foreach.setdefault(id_kroku, [id_kroku])
                    else:
                        if not elementy:
                            stany[id_kroku] = StanKroku.POMINIETY
                            zmiana_bez_zadania = True
                            await emit(_zdarzenie(
                                run_id, "step_skipped", id_kroku, id_kroku,
                                f"{PowodPominiecia.PUSTY_FOREACH.value}: pusta lista {krok.foreach}",
                                attempt=startowane.get(id_kroku, 0) + 1))
                            continue
                        wiersze_foreach[id_kroku] = _agenci_kroku(krok, len(elementy))
                if id_kroku in bramki and blad_foreach is None:
                    # bramka stoi PRZED krokiem: bez step_started, zadania i procesu agenta;
                    # krok zostaje OCZEKUJE, wiec `nastepne` zwraca go w kazdej iteracji.
                    # Zapis nr 1 (bezpieczenstwo przy smierci procesu), bez zdarzenia: gdyby
                    # `step_waiting` poszlo przed krokami niezaleznymi, ich `step_started`
                    # przestawilby run z `waiting` na `running`.
                    if oczekiwanie is None:
                        oczekiwanie = Oczekiwanie(
                            id_kroku, datetime.now(timezone.utc).isoformat())
                        blad_zapisu = await _zapisz(p, _checkpoint(
                            run_id, nazwa, p, stany, startowane, oczekiwanie,
                            naruszenie_readonly=naruszenie_readonly))
                    continue
                startowane[id_kroku] = startowane.get(id_kroku, 0) + 1
                ogony[id_kroku] = deque(maxlen=LINIE_OGONA)
                # mutant None jest rownowazny dla `nastepne` (planuje tylko OCZEKUJE, a `needs`
                # spelnia tylko ZAKONCZONY/POMINIETY); chroni go reczny mutant W_TOKU -> OCZEKUJE
                stany[id_kroku] = StanKroku.W_TOKU  # pragma: no mutate
                if blad_foreach is not None:
                    # zle wejscie foreach: bez `step_started` i bez procesow; porazka idzie ta sama
                    # droga co kazdy wyjatek zadania (`step_failed`, `on_fail`, propagacja)
                    zadanie = asyncio.create_task(_odrzuc_krok(blad_foreach))
                else:
                    for agent_id in wiersze(id_kroku):
                        await emit(_zdarzenie(
                            run_id, "step_started", id_kroku, agent_id, "",
                            attempt=startowane[id_kroku]))
                    zadanie = asyncio.create_task(
                        _krok(
                            run_id, id_kroku, p, profil, uruchom_agenta, emit, zatwierdzone,
                            proba=startowane[id_kroku], ogon=ogony[id_kroku], elementy=elementy))
                w_toku[zadanie] = (id_kroku, None if blad_foreach is not None else time.monotonic())
            if not w_toku:
                if zmiana_bez_zadania:
                    continue
                break
            gotowe, _ = await asyncio.wait(w_toku, return_when=asyncio.FIRST_COMPLETED)
            for zadanie in [z for z in w_toku if z in gotowe]:
                id_kroku, start = w_toku.pop(zadanie)
                dodatkowe: dict[str, object] = {}
                wynik: WynikKroku | None = None
                try:
                    wynik = zadanie.result()
                except BladBufora:
                    # zapis zdarzenia sie nie udal: o tym decyduje wolajacy (przerwanie poza
                    # buforem); `step_failed` tez poszlo by przez zepsuty bufor.
                    # `CancelledError` jest `BaseException`, wiec ponizszy `except Exception` go nie lapie
                    raise
                except Exception as e:  # noqa: BLE001
                    # WHY szeroki: granica zadania asynchronicznego - kazdy wyjatek zadania kroku
                    # (PorazkaKroku, blad granicy, kod runnera, biblioteka) konczy krok, a nie petle
                    # planu; inaczej run wisi w `running` bez `step_failed` i `run_finished`
                    # (evidence_required). Powod sklada `_powod_wyjatku`.
                    udany, powod, pomiar = False, _powod_wyjatku(id_kroku, e), PomiarKroku()
                else:
                    udany, powod, pomiar = wynik.status == "zakonczony", wynik.powod, wynik.pomiar
                    dodatkowe = _dodatkowe_wyniku(p, id_kroku, wynik, udany)
                    # przy wariancie tez: wynik zbiorczy `_konsensus` znacznika nie niesie
                    if naruszenie_readonly is None and any(
                        w.naruszenie_readonly for w in (wynik, *(w for _, w in wynik.warianty))
                    ):
                        naruszenie_readonly = id_kroku
                czas_ms = None if start is None else int((time.monotonic() - start) * 1000)
                stany[id_kroku] = StanKroku.ZAKONCZONY if udany else StanKroku.NIEUDANY
                ostatni = id_kroku
                powtarzane: list[str] = []
                # po naruszeniu reviewer_readonly nic nie jest ponawiane, takze cudzym `on_fail`:
                # worktree nie jest czyszczony, wiec nowa migawka "przed" przyjelaby zapis
                # recenzenta za stan wyjsciowy
                if not udany and naruszenie_readonly is None:
                    # porazka kroku z `on_fail`: ponowienie albo wyczerpanie (przed propagacja
                    # porazki do potomkow w `nastepne`); bez `on_fail` powod zostaje jak byl
                    powod, powtarzane = await _obsluz_porazke(
                        p, krok_po_id[id_kroku], startowane, wynik, powod, list(ogony[id_kroku]))
                # atrapy bramki (HAR-246) przed zdarzeniem konca kroku; niczego nie blokuja
                for sygnal in wynik.sygnaly if wynik is not None else ():
                    await emit(_zdarzenie(
                        run_id, "warning", id_kroku, id_kroku,
                        f"atrapa bramki — {sygnal.nazwa}: „{sygnal.cytat}”. "
                        f"Co poprawić: {sygnal.poprawka}",
                        attempt=startowane[id_kroku]))
                # nieudany krok ma powod (krok.py); text zakonczonego to pusty napis
                if wynik is not None and wynik.warianty:
                    # fanout: zdarzenie konca osobno dla kazdego wariantu (kokpit sklada kroki po
                    # (step_id, agent_id)), z jego pomiarem; udane przed nieudanymi, a powod kroku
                    # niesie pierwszy nieudany wariant
                    pierwszy = _agent_zdarzenia(id_kroku, wynik, udany)
                    kolejnosc = sorted(wynik.warianty, key=lambda a: a[1].status != "zakonczony")
                    for agent_id, wynik_wariantu in kolejnosc:
                        zdany = wynik_wariantu.status == "zakonczony"
                        tekst = "" if zdany else (
                            powod if agent_id == pierwszy
                            else f"wariant {agent_id}: {wynik_wariantu.powod}")
                        await emit(_zdarzenie(
                            run_id, "step_finished" if zdany else "step_failed", id_kroku,
                            agent_id, tekst, attempt=startowane[id_kroku],
                            duration_ms=wynik_wariantu.czas_ms,
                            **_pola_pomiaru(wynik_wariantu.pomiar),
                            **_dodatkowe_wyniku(p, id_kroku, wynik_wariantu, zdany)))
                else:
                    # wyjatek zadania (wynik None) konczy kazdy wiersz (step_id, agent_id), ktory
                    # dostal `step_started`; wynik bez wariantow ma jednego agenta
                    agenci_konca = (
                        wiersze(id_kroku) if wynik is None
                        else [_agent_zdarzenia(id_kroku, wynik, udany)])
                    # jawny sygnal dla sumy kosztu (HAR-248): kroku systemowego nie wykonuje agent
                    sygnal_agenta = (
                        {"bez_agenta": True} if krok_po_id[id_kroku].skill is None else {})
                    for agent_id in agenci_konca:
                        await emit(_zdarzenie(
                            run_id, "step_finished" if udany else "step_failed", id_kroku,
                            agent_id, "" if udany else powod, attempt=startowane[id_kroku],
                            duration_ms=czas_ms, **_pola_pomiaru(pomiar), **dodatkowe,
                            **sygnal_agenta))
                for powtarzany in powtarzane:
                    stany[powtarzany] = StanKroku.OCZEKUJE
                    if krok_po_id[powtarzany].approval:
                        # wystarczy `bramki`: krok cofniety na bramke nie startuje w tym wywolaniu
                        # (zatrzymanie na `step_waiting`), a nowa decyzja przychodzi przez
                        # `wznow_run` z nowym `zatwierdzone`
                        bramki.add(powtarzany)
    finally:
        zadania = list(w_toku)
        for zadanie in zadania:
            zadanie.cancel()
        await asyncio.gather(*zadania, return_exceptions=True)
    if oczekiwanie is not None:
        if blad_zapisu is None:
            # zapis nr 2: stany krokow poszly dalej od pierwszego zapisu
            blad_zapisu = await _zapisz(p, _checkpoint(
                run_id, nazwa, p, stany, startowane, oczekiwanie,
                naruszenie_readonly=naruszenie_readonly))
        if blad_zapisu is None:
            # run czeka na czlowieka: `step_waiting` jest ostatnim zdarzeniem, bez `run_finished`
            await _pauza_testowa()
            for agent_id in wiersze(oczekiwanie.step_id):
                await emit(_zdarzenie(
                    run_id, "step_waiting", oczekiwanie.step_id, agent_id, TEKST_CZEKANIA,
                    attempt=startowane.get(oczekiwanie.step_id, 0) + 1))
            return
        for agent_id in wiersze(oczekiwanie.step_id):
            await emit(_zdarzenie(
                run_id, "step_failed", oczekiwanie.step_id, agent_id,
                f"zapis checkpointu nieudany: {blad_zapisu}",
                attempt=startowane.get(oczekiwanie.step_id, 0) + 1))
    if naruszenie_readonly is not None:
        # osobny pseudokrok: kolejna proba ani spelniony konsensus nie nadpisza tej porazki w kokpicie
        await emit(_zdarzenie(
            run_id, "step_failed", KROK_WALIDACJI, "",
            TEKST_NARUSZENIA.format(naruszenie_readonly), bez_agenta=True))
    # kroki ze spelnionym konsensusem (HAR-320): kokpit nie oblewa nimi runu za nieudany wariant.
    # Ze `stany`, bo przezywaja wznowienie z checkpointu i cofniecie przez `on_fail`
    z_konsensusem = [
        k.id for k in p.workflow.kroki
        if k.consensus is not None and stany[k.id] is StanKroku.ZAKONCZONY]
    await emit(_zdarzenie(
        run_id, "run_finished", ostatni, "", "", cost_usd=None, cost_source="unavailable",
        kroki_weryfikujace=kroki_weryfikujace(p.workflow, p.rejestr),
        **({"kroki_z_konsensusem": z_konsensusem} if z_konsensusem else {})))


def _zapisz_decyzje(
    p: Przygotowany, run_id: str, step_id: str, decyzja: str, powod: str | None,
) -> None:
    """Artefakt decyzji w worktree (atomowo); blad dysku to `BladWznowienia`."""
    tresc = json.dumps({
        "run_id": run_id, "step_id": step_id, "decyzja": decyzja, "powod": powod,
        "czas": datetime.now(timezone.utc).isoformat(),
    # mutant None jest rownowazny (json czyta ensure_ascii jako bool); wariant True chroni reczny mutant
    }, ensure_ascii=False)  # pragma: no mutate
    # mutant UTF-8 jest rownowazny (codecs.lookup nie rozroznia wielkosci liter w nazwie kodeka);
    # inne kodowanie chroni reczny mutant
    bajty = tresc.encode("utf-8")  # pragma: no mutate
    try:
        _zapisz_atomowo(p.worktree.sciezka / _sciezka_decyzji(step_id), bajty)
    except OSError as e:
        raise BladWznowienia(f"zapis artefaktu decyzji dla kroku {step_id}: {e}") from e


def _przygotuj_wznowienie(cp: Checkpoint, katalog: Path, dom: Path) -> Przygotowany:
    """Workflow z kopii w katalogu runu, rejestr i projekt z worktree z checkpointu."""
    worktree = Path(cp.worktree)
    if not worktree.is_dir():
        raise BladWznowienia(f"brak worktree runu: {worktree}")
    workflow, problemy = wczytaj_workflow(katalog / "workflow.yaml")
    rejestr = rozstrzygnij_rejestr(worktree, dom)
    wylaczone = frozenset()
    if workflow is not None:
        workflow, wylaczone = zastosuj_preset(workflow, cp.preset)
        # ta sama walidacja co przy starcie: skill kroku mogl zniknac miedzy bramka a decyzja
        problemy += waliduj_workflow(workflow, rejestr, dom)
    if workflow is None or ma_bledy(problemy):
        raise BladWznowienia(_bledy([p for p in problemy if ma_bledy([p])]))
    projekt, problemy_projektu = wczytaj_projekt(worktree)
    if projekt is None:
        raise BladWznowienia(_bledy(problemy_projektu))
    return Przygotowany(
        worktree=WorktreeRunu(worktree, cp.base_commit, katalog), workflow=workflow,
        rejestr=rejestr, projekt=projekt, repozytorium=Path(cp.repozytorium),
        preset=cp.preset, wylaczone=wylaczone)


def _stany_z_checkpointu(cp: Checkpoint) -> dict[str, StanKroku]:
    try:
        return {i: StanKroku(k.stan) for i, k in cp.kroki.items()}
    except ValueError as e:
        raise BladWznowienia(f"checkpoint: nieznany stan kroku: {e}") from e


def _powod_ignorowania(cp: Checkpoint, step_id: str, decyzja: str) -> str | None:
    if cp.waiting_on is None:
        return "run nie czeka na decyzję (polecenie powtórzone albo run już zakończony)"
    if cp.waiting_on.step_id != step_id:
        return f"run czeka na decyzję dla kroku {cp.waiting_on.step_id}, nie {step_id}"
    if decyzja not in DECYZJE:
        return f"nieznana decyzja: {decyzja!r}"
    return None


async def zamknij_checkpoint(run_id: str, root: Path | None = None) -> bool:
    """Zamyka checkpoint anulowanego runu: zapis bez `waiting_on` (HAR-126), pod ta sama
    blokada runu co `_przyjmij_decyzje` i `_zapisz`, w watku jak `zapisz_checkpoint`. Po tym
    `wznow_run` (takze po restarcie runnera) ignoruje `resume` z `_powod_ignorowania`.

    `True` gdy zapisano zamkniecie; `False` gdy nie bylo czego zamykac: brak checkpointu (run
    nieznany, zakonczony albo bez bramki) albo juz bez `waiting_on`. Inny blad odczytu albo
    zapisu to `BladCheckpointu`; `ValueError` odczytu (bajt NUL w `run_id`) tlumaczymy na
    `BladCheckpointu` (po nim zapis juz nie ruszy), zly identyfikator runu to `BladWorktree`."""
    katalog = katalog_runu(run_id, root)
    async with _BLOKADY.setdefault(run_id, asyncio.Lock()):
        try:
            cp = await asyncio.to_thread(wczytaj_checkpoint, katalog)
        except BladCheckpointu as e:
            if isinstance(e.__cause__, FileNotFoundError):
                return False
            raise
        except ValueError as e:     # bajt NUL w sciezce: `read_text` nie rzuca bledem dziedziny
            raise BladCheckpointu(f"odczyt checkpointu: {type(e).__name__}") from e
        if cp.waiting_on is None:
            return False
        await _zapis_do_konca(katalog, replace(cp, waiting_on=None))
    return True


def _agenci_bramki(katalog: Path, step_id: str) -> tuple[list[str], int | None]:
    """(agenci, numer proby) wierszy otwartych `step_waiting` bramki, z dysku runu.

    Agenci z kopii `workflow.yaml`, proba z checkpointu (`proby` + 1, jak w `step_waiting`).
    Czego nie da sie odczytac (brak checkpointu, kopii workflow, kroku), zostaje przy `step_id`
    i bez proby: tak jak przed fanoutem."""
    try:
        cp = wczytaj_checkpoint(katalog)
        workflow, _ = wczytaj_workflow(katalog / "workflow.yaml")
        if workflow is not None:    # fanout wierszy bramki zalezy od presetu (HAR-248)
            workflow, _ = zastosuj_preset(workflow, cp.preset)
    except BLEDY_GRANICY:      # to samo wejscie moglo juz zawiesc w `_przyjmij_decyzje`
        return [step_id], None
    krok = next((k for k in workflow.kroki if k.id == step_id), None) if workflow else None
    if krok is None or step_id not in cp.kroki:
        return [step_id], None
    try:
        # krok z foreach: wiersze `a1..aN` z N utrwalonego przy bramce (katalog runu)
        liczba = _liczba_wierszy(katalog, krok) if krok.foreach is not None else None
        return _agenci_kroku(krok, liczba), cp.kroki[step_id].proby + 1
    except (PorazkaKroku, *BLEDY_GRANICY):
        return [step_id], None


async def _agenci_bramki_z_dysku(
    run_id: str, step_id: str, root: Path | None,
) -> tuple[list[str], int | None]:
    """`_agenci_bramki` dla bledu wznowienia przed zbudowaniem `Przygotowany`."""
    try:
        katalog = katalog_runu(run_id, root)
    except BLEDY_GRANICY:       # zly identyfikator runu albo katalog: nie ma czego odczytac
        return [step_id], None
    return await asyncio.to_thread(_agenci_bramki, katalog, step_id)


async def _porazka_wznowienia(
    emit: Emit, run_id: str, step_id: str, tekst: str,
    agenci: Sequence[str] | None = None, proba: int | None = None,
) -> None:
    """`step_failed` kroku z polecenia i `run_finished`: bez pierwszego kokpit wyliczylby
    z samego `run_finished` falszywe "do odbioru" (evidence_required).

    `step_failed` idzie do kazdego wiersza otwartego przez `step_waiting` (agenci bramki z
    fanoutem) z ta sama proba; bez `agenci` jest jeden wiersz `step_id`. Krok bez fanoutu
    (agenci == [step_id]) dostaje zdarzenie jak dotad, bez `attempt`."""
    agenci = [step_id] if agenci is None else list(agenci)
    proba_zdarzenia = proba if agenci != [step_id] else None
    for agent_id in agenci:
        await emit(_zdarzenie(
            run_id, "step_failed", step_id, agent_id, tekst, attempt=proba_zdarzenia))
    await emit(_zdarzenie(
        run_id, "run_finished", step_id, "", tekst, cost_usd=None, cost_source="unavailable"))


async def _przyjmij_decyzje(
    run_id: str, step_id: str, decyzja: str, powod: str | None, dom: Path, root: Path | None,
    emit: Emit,
) -> tuple[str, Przygotowany, dict[str, StanKroku], dict[str, int], list[str], str | None] | None:
    """Pod blokadą runu: odczyt checkpointu, decyzja i zapis checkpointu bez `waiting_on`.

    `None` gdy polecenie ignorowane albo run odrzucony (zdarzenia juz poszly); inaczej
    stan do dalszego wykonania i kroki przerwane przy smierci runnera (juz `nieudany`)."""
    katalog = katalog_runu(run_id, root)
    cp = await asyncio.to_thread(wczytaj_checkpoint, katalog)
    ignorowane = _powod_ignorowania(cp, step_id, decyzja)
    if ignorowane is not None:
        await emit(_zdarzenie(run_id, "resume_ignored", step_id, step_id, ignorowane))
        return None
    if decyzja == "reject":
        await _zapis_do_konca(katalog, replace(cp, waiting_on=None))
        if cp.naruszenie_readonly is not None:
            await emit(_zdarzenie(
                run_id, "step_failed", KROK_WALIDACJI, "",
                TEKST_NARUSZENIA.format(cp.naruszenie_readonly), bez_agenta=True))
        await emit(_zdarzenie(
            run_id, "run_finished", step_id, "", powod or "",
            cost_usd=None, cost_source="unavailable"))
        return None
    p = await asyncio.to_thread(_przygotuj_wznowienie, cp, katalog, dom)
    stany = _stany_z_checkpointu(cp)
    if set(stany) != {k.id for k in p.workflow.kroki}:
        raise BladWznowienia("checkpoint nie pasuje do kopii workflow: inne kroki")
    startowane = {i: k.proby for i, k in cp.kroki.items()}
    przerwane = [i for i, stan in stany.items() if stan is StanKroku.W_TOKU]
    for id_kroku in przerwane:
        stany[id_kroku] = StanKroku.NIEUDANY
    await asyncio.to_thread(_zapisz_decyzje, p, run_id, step_id, decyzja, powod)
    await _zapis_do_konca(katalog, _checkpoint(
        run_id, cp.workflow, p, stany, startowane, None,
        naruszenie_readonly=cp.naruszenie_readonly))
    return cp.workflow, p, stany, startowane, przerwane, cp.naruszenie_readonly


async def wznow_run(
    run_id: str,
    step_id: str,
    decyzja: str,
    emit: Emit,
    uruchom_agenta: UruchomAgenta = wykonaj_krok,
    *,
    powod: str | None = None,
    profil: ProfilBackendu | None = None,
    dom: Path | None = None,
    root: Path | None = None,
) -> None:
    """Wznawia run zawieszony na bramce `step_id` decyzja czlowieka, wylacznie z checkpointu."""
    try:
        dom = dom if dom is not None else Path.home()
        # przed decyzja: zly profil nie zjada oczekiwania, wiec po poprawce pliku da sie wznowic
        profil = profil if profil is not None else ProfilBackendu.z_konfiguracji()
        async with _BLOKADY.setdefault(run_id, asyncio.Lock()):
            start = await _przyjmij_decyzje(run_id, step_id, decyzja, powod, dom, root, emit)
    except BLEDY_GRANICY as e:      # BladCheckpointu, BladWznowienia, katalog runu, struktura
        agenci, proba = await _agenci_bramki_z_dysku(run_id, step_id, root)
        await _porazka_wznowienia(emit, run_id, step_id, _tekst_bledu(e), agenci, proba)
        return
    if start is None:
        return
    nazwa, p, stany, startowane, przerwane, naruszenie_readonly = start
    krok_po_id = {k.id: k for k in p.workflow.kroki}
    # wiersze bramki otwarte przez `step_waiting` (numer proby sprzed startu kroku po decyzji)
    try:
        agenci_bramki = (
            await asyncio.to_thread(_wiersze_z_dysku, p, krok_po_id[step_id])
            if step_id in krok_po_id else [step_id])
        agenci_przerwanych = {
            i: await asyncio.to_thread(_wiersze_z_dysku, p, krok_po_id[i]) for i in przerwane}
    except BLEDY_GRANICY as e:
        # blad liczenia agentow konczy run (`step_failed` + `run_finished`), nie idzie dalej;
        # `[step_id]` to tylko zestaw wierszy dla zdarzen zamykajacych, gdy agentow nie da sie wyliczyc
        agenci, proba = await _agenci_bramki_z_dysku(run_id, step_id, root)
        await _porazka_wznowienia(emit, run_id, step_id, _tekst_bledu(e), agenci, proba)
        return
    proba_bramki = startowane.get(step_id, 0) + 1
    for id_kroku in przerwane:
        for agent_id in agenci_przerwanych[id_kroku]:
            await emit(_zdarzenie(
                run_id, "step_failed", id_kroku, agent_id, TEKST_PRZERWANIA,
                attempt=startowane[id_kroku]))
    try:
        await _wykonaj_plan(
            run_id, nazwa, p, stany, startowane, frozenset({step_id}), profil, uruchom_agenta,
            emit, naruszenie_readonly=naruszenie_readonly)
    except BLEDY_GRANICY as e:
        await _porazka_wznowienia(
            emit, run_id, step_id, _tekst_bledu(e), agenci_bramki, proba_bramki)
