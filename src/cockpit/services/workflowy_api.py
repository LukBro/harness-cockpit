"""Workflow projektu dla API (HAR-181): lista, walidacja i zapis plikow `.cockpit/workflows/*.yaml`.

Pliki czyta i zapisuje wylacznie runner PROJEKTU. Walidacje robi `waliduj_workflow` (bez osobnej
logiki w API): rejestr skilli pochodzi z tabeli `definicja` projektu, a katalog domowy
uzytkownika (`dom`, do ostrzezenia o skillu spoza repozytorium) z odpowiedzi runnera - serwer
nie zna dysku uzytkownika, wiec `Path.home()` serwera tu nie wchodzi.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable, Collection
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from ruamel.yaml import YAML
from ruamel.yaml.events import (
    AliasEvent,
    CollectionEndEvent,
    CollectionStartEvent,
    Event,
    NodeEvent,
    ScalarEvent,
)
from sqlalchemy.ext.asyncio import AsyncSession

from cockpit.db.models import Definicja, Project
from runner.graf import StanKroku, nastepne
from runner.kotwice import PLIK_NOTATKI

from . import katalog, projekty, runs, skille_api, zapytania_runnera
from .errors import (
    BledyWalidacjiWorkflow,
    NiespojneDane,
    PlikPozaZakresem,
    RunnerOffline,
    StanNiemozliwy,
)
from .invariants import Rola
from .skills import NAZWA_PLIKU, Pominiety, Rejestr, Skill
from .workflow import (
    BLAD_POLA,
    LIMIT_LISTY_STRUKTURY,
    Krok,
    Poziom,
    Preset,
    Problem,
    Workflow,
    kroki_struktury,
    pozycje_workflow,
    tekst_ze_struktury,
    wczytaj_workflow_z_tekstu,
    zastosuj_preset,
)
from .workflow_walidacja import producenci_wejsc, waliduj_workflow
from .zapytania_runnera import Wyslij

WyslijPolecenie = Callable[[str, dict[str, Any]], Awaitable[None]]   # `bus.send_to_runner`
KATALOG_WORKFLOW = ".cockpit/workflows"
ROZSZERZENIE = ".yaml"
RUN_STARTUJE_ZE = "HEAD"   # run startuje z HEAD, nie z kopii roboczej
STAN_PLIKU = "kopia robocza"   # a walidowany jest plik z kopii roboczej
LIMIT_PLIKU_WORKFLOW_B = 512 * 1024   # limit odczytu runnera: wiekszego pliku nie odczytamy
LIMIT_SUMY_ZALEZNOSCI = 10_000   # shortcut: stala z zapasem; podniesc, gdy prawdziwy workflow jej dotknie
ZBYT_DLUGI_LANCUCH = "zbyt_dlugi_lancuch"


def _zly_ksztalt(powod: str) -> StanNiemozliwy:
    return StanNiemozliwy(f"odpowiedz runnera ma zly ksztalt ({powod})")


def _sprawdz_nazwe(nazwa: str) -> None:
    """Nazwa pliku workflow trafia do sciezki na dysku uzytkownika: wzorzec, nie czarna lista."""
    if not skille_api.WZORZEC_BEZPIECZNEJ_NAZWY.fullmatch(nazwa):
        raise NiespojneDane(
            "nazwa workflow musi byc nazwa pliku: litery, cyfry, _ - . (do 64 znakow, "
            "pierwszy znak litera lub cyfra)")


def _sciezka_workflow(nazwa: str) -> str:
    return f"{KATALOG_WORKFLOW}/{nazwa}{ROZSZERZENIE}"


async def _katalog_runnera(
    s: AsyncSession, tenant_id: str, projekt: Project, polaczone: frozenset[str], wyslij: Wyslij,
) -> tuple[str, dict[str, Any] | None]:
    """(dom, wpis projektu) z odpowiedzi `katalog_definicji` runnera PROJEKTU. Wpis jest None,
    gdy runner nie ma tego projektu w swoim zakresie. Zly ksztalt to StanNiemozliwy."""
    _, wynik = await zapytania_runnera.zapytaj_runnera_online(
        s, tenant_id, "katalog_definicji", {}, polaczone, wyslij, runner_id=projekt.runner_id)
    if not isinstance(wynik, dict):
        raise _zly_ksztalt("wynik nie jest slownikiem")
    dom = wynik.get("dom")
    if not isinstance(dom, str) or not dom:
        raise _zly_ksztalt("pole dom nie jest niepustym napisem")
    wpisy = wynik.get("projekty")
    if not isinstance(wpisy, list) or not all(isinstance(w, dict) for w in wpisy):
        raise _zly_ksztalt("pole projekty nie jest lista slownikow")
    wpis = next((w for w in wpisy if w.get("projekt") == projekt.path), None)
    return dom, wpis


def _katalog_skilla(wiersz: Definicja, projekt: Project, dom: str) -> Path:
    """Katalog skilla z jego sciezki w cache (`~/...` to dom runnera, reszta repo projektu);
    po nim walidator odroznia skill spoza repozytorium."""
    sciezka = wiersz.sciezka
    if sciezka.startswith("~/"):
        return (Path(dom) / sciezka.removeprefix("~/")).parent
    return (Path(projekt.path) / sciezka).parent


def _rejestr(wiersze: list[Definicja], projekt: Project, dom: str) -> Rejestr:
    """Rejestr skilli z cache katalogu projektu. Skill z problemem albo bez roli jest
    `pominiety` (walidator zglasza go jako skill pominiety przy wczytaniu), nie poprawny."""
    rejestr = Rejestr()
    for w in wiersze:
        katalog = _katalog_skilla(w, projekt, dom)
        rola = _rola(w.rola)
        if w.problem is not None or rola is None:
            powod = w.problem if w.problem is not None else "brak poprawnej roli w katalogu"
            rejestr.pominiete.append(Pominiety(plik=katalog / NAZWA_PLIKU, powod=powod))
            continue
        rejestr.skille[w.klucz] = Skill(
            id=w.klucz, name=w.nazwa, role=rola, consumes=list(w.consumes or []),
            # `needs` NULL (wiersz sprzed 0019) to "nieznane": do odswiezenia katalogu
            produces=list(w.produces or []), needs=list(w.needs or []), brief="", katalog=katalog)
    return rejestr


def _rola(wartosc: str | None) -> Rola | None:
    try:
        return Rola(wartosc)
    except ValueError:   # brak (None) albo wartosc spoza listy: wiersz nie jest poprawnym skillem
        return None


def _problemy_pliku(
    tekst: str, rejestr: Rejestr, dom: str, preset: str = Preset.standardowy,
) -> tuple[Workflow | None, list[Problem]]:
    """Problemy z wczytania, potem wynik `waliduj_workflow` na workflow po nalozeniu presetu;
    plik nie do wczytania ma tylko te pierwsze (jeden problem calego pliku)."""
    workflow, problemy = wczytaj_workflow_z_tekstu(tekst)
    if workflow is None:
        return None, problemy
    efektywny, _ = zastosuj_preset(workflow, preset)
    return workflow, problemy + _problemy_walidatora(efektywny, rejestr, dom)


def _problemy_walidatora(workflow: Workflow, rejestr: Rejestr, dom: str) -> list[Problem]:
    """Walidator szuka cykli rekurencyjnie: zbyt dlugi lancuch `needs` to problem pliku, nie 500."""
    try:
        return waliduj_workflow(workflow, rejestr, Path(dom))
    except RecursionError:
        return [Problem(None, ZBYT_DLUGI_LANCUCH, "zbyt dlugi lancuch zaleznosci krokow")]
    except ValueError:   # komunikat z liczba dluzsza niz limit konwersji na napis
        return [Problem(None, BLAD_POLA, "plik ma zbyt dluga liczbe")]


def _sprawdz_odsylalnosc(odpowiedz: dict) -> None:
    """YAML przyjmuje samotny surogat (`"\\ud800"`) i liczbe dluzsza niz limit konwersji,
    a odpowiedzi HTTP nie da sie z nimi zapisac."""
    try:
        json.dumps(odpowiedz, ensure_ascii=False).encode()
    except ValueError:
        raise StanNiemozliwy(
            "plik workflow ma wartosc, ktorego nie da sie odeslac: popraw plik recznie") from None


def _odpowiedz(problemy: list[Problem]) -> dict:
    return {
        "problemy": [
            {"poziom": p.poziom.value, "krok": p.krok, "komunikat": p.komunikat, "kod": p.kod}
            for p in problemy],
        "run_startuje_ze": RUN_STARTUJE_ZE,
        "stan": STAN_PLIKU,
    }


def _liczba_bledow(problemy: list[Problem]) -> int:
    return sum(1 for p in problemy if p.poziom == Poziom.blad)


async def lista_workflow(
    s: AsyncSession, tenant_id: str, project_id: str, polaczone: frozenset[str], wyslij: Wyslij,
) -> list[dict]:
    """Workflow projektu posortowane po nazwie; kazdy plik czytany biezaco przez runnera
    i walidowany tym samym kodem co `/validate`. Projekt poza zakresem runnera to
    PlikPozaZakresem (brak dowodu, ze lista jest pelna, nie jest pusta lista)."""
    projekt = await projekty.projekt_zespolu(s, tenant_id, project_id)
    dom, wpis = await _katalog_runnera(s, tenant_id, projekt, polaczone, wyslij)
    if wpis is None:
        raise PlikPozaZakresem("sciezka poza zakresem runnera")
    sciezki = wpis.get("workflow")
    if not isinstance(sciezki, list) or not all(
            isinstance(w, dict) and isinstance(w.get("sciezka"), str) for w in sciezki):
        raise _zly_ksztalt("pole workflow nie jest lista sciezek")
    nazwy = sorted({PurePosixPath(w["sciezka"]).name.removesuffix(ROZSZERZENIE) for w in sciezki})
    rejestr = _rejestr(await skille_api.wiersze_skilli(s, projekt), projekt, dom)
    lista = []
    for nazwa in nazwy:
        tekst = await projekty.czytaj_plik_projektu(
            s, tenant_id, projekt, _sciezka_workflow(nazwa), polaczone, wyslij)
        workflow, problemy = _problemy_pliku(tekst, rejestr, dom)
        liczba_krokow = 0 if workflow is None else len(workflow.kroki) + len(workflow.niepoprawne)
        lista.append({
            "name": nazwa, "liczba_krokow": liczba_krokow,
            "liczba_bledow": _liczba_bledow(problemy)})
    return lista


async def waliduj(
    s: AsyncSession, tenant_id: str, project_id: str, nazwa: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> dict:
    """Walidacja biezacego pliku workflow z dysku (kopia robocza); nic nie zapisuje."""
    _sprawdz_nazwe(nazwa)
    projekt = await projekty.projekt_zespolu(s, tenant_id, project_id)
    tekst = await projekty.czytaj_plik_projektu(
        s, tenant_id, projekt, _sciezka_workflow(nazwa), polaczone, wyslij)
    dom, _ = await _katalog_runnera(s, tenant_id, projekt, polaczone, wyslij)
    rejestr = _rejestr(await skille_api.wiersze_skilli(s, projekt), projekt, dom)
    _, problemy = _problemy_pliku(tekst, rejestr, dom)
    return _odpowiedz(problemy)


async def uruchom_workflow(
    s: AsyncSession, tenant_id: str, project_id: str, nazwa: str,
    polaczone: frozenset[str], wyslij: Wyslij, wyslij_polecenie: WyslijPolecenie,
    user_id: str | None = None, preset: str = Preset.standardowy.value,
) -> str:
    """Start runu workflow projektu po walidacji (HAR-182); zwraca id runu.

    Waliduje BIEZACY plik z kopii roboczej (ten sam kod co `waliduj`, wiec ta sama lista
    problemow); jeden problem poziomu `blad` to BledyWalidacjiWorkflow z cala lista i run nie
    powstaje. Same ostrzezenia nie blokuja. Runner projektu offline to RunnerOffline z podpowiedzia
    startu runnera. Silnik startuje run z HEAD, wiec walidacja kopii roboczej nie dowodzi, ze
    HEAD jest poprawny (`run_startuje_ze` w odpowiedzi walidacji mowi to samo)."""
    _sprawdz_nazwe(nazwa)
    projekt = await projekty.projekt_zespolu(s, tenant_id, project_id)
    try:
        tekst = await projekty.czytaj_plik_projektu(
            s, tenant_id, projekt, _sciezka_workflow(nazwa), polaczone, wyslij)
        dom, _ = await _katalog_runnera(s, tenant_id, projekt, polaczone, wyslij)
    except RunnerOffline:
        raise RunnerOffline(projekty.KOMUNIKAT_OFFLINE) from None
    rejestr = _rejestr(await skille_api.wiersze_skilli(s, projekt), projekt, dom)
    _, problemy = _problemy_pliku(tekst, rejestr, dom, preset)
    if _liczba_bledow(problemy) > 0:
        raise BledyWalidacjiWorkflow(_odpowiedz(problemy)["problemy"])
    run = await runs.utworz_run(
        s, tenant_id, nazwa, polaczone, project_id=project_id, user_id=user_id, preset=preset)
    await wyslij_polecenie(run.runner_id, {
        "type": "run_workflow", "run_id": run.id, "workflow": nazwa, "sciezka": projekt.path,
        "preset": preset})
    return run.id


def _producent_listy(
    krok: Krok, po_id: dict[str, Krok], producenci: list[str], pominiete: dict[str, Any],
) -> Krok | None:
    """Najblizszy (wszerz po `needs`) niepominiety producent: ten sam wybor co `silnik._producent`."""
    kolejka, widziane = list(krok.needs), set()
    for n in kolejka:      # lista rosnie w trakcie petli
        if n in widziane:
            continue
        widziane.add(n)
        if n in producenci and n not in pominiete:
            return po_id[n]
        kolejka.extend(po_id[n].needs)
    return None


def _pada_na_notatce(krok: Krok, rejestr: Rejestr) -> bool:
    """Silnik dopuszcza krok (`step_started`), ale nie uruchamia agenta (`silnik._krok`)."""
    return (
        krok.skill is not None and PLIK_NOTATKI in rejestr.skille[krok.skill].produces
        and (krok.fanout > 1 or krok.foreach is not None))


def _porazka_przed_agentem(
    krok: Krok, po_id: dict[str, Krok], wejscia: dict[str, list[str]],
    pominiete: dict[str, Any], rejestr: Rejestr,
) -> tuple[bool, str | None]:
    """(czy silnik skonczy krok bledem jeszcze przed `step_started`, ostrzezenie albo None).

    Blad po `step_started` (notatka zmiany) i niepewny (lista z `foreach`) daja False
    z ostrzezeniem."""
    ostrzezenie = (
        f"krok {krok.id}: fanout albo foreach z notatką zmiany nieobsługiwany; "
        "krok zakończy się błędem") if _pada_na_notatce(krok, rejestr) else None
    if krok.foreach is None:
        return False, ostrzezenie
    artefakt = krok.foreach.partition("#")[0]
    producent = _producent_listy(krok, po_id, wejscia[artefakt], pominiete)
    if producent is None:
        return True, f"krok {krok.id}: zabraknie wejścia {artefakt}; krok zakończy się błędem"
    if producent.skill is not None and producent.foreach is not None:
        # dlugosc listy producenta znana dopiero w przebiegu: przy N > 1 zrodlo jest niejednoznaczne
        return False, ostrzezenie or (
            f"krok {krok.id}: listę {artefakt} daje krok {producent.id} z foreach; "
            "krok może zakończyć się błędem")
    if producent.skill is not None and producent.fanout > 1 and producent.consensus is None:
        return True, (
            f"krok {krok.id}: niejednoznaczne źródło listy {artefakt} (krok {producent.id} ma "
            f"{producent.fanout} wariantów bez consensus); krok zakończy się błędem")
    return False, ostrzezenie


class _Przebieg(NamedTuple):
    ruszyly: set[str]
    udane: set[str]
    bez_listy: set[str]
    porazki: dict[str, str]
    powody: dict[str, str]          # wszystkie pominiecia
    poczatkowe: dict[str, str]      # pominiecia znane przed pierwszym krokiem
    presetem: frozenset[str]


def _symuluj(
    efektywny: Workflow, rejestr: Rejestr, capabilities: dict, wylaczone: frozenset[str],
    wejscia: dict[str, dict[str, list[str]]], moga_pasc: frozenset[str],
) -> _Przebieg:
    """Petla `silnik._wykonaj_plan` bez procesow, razem z kolejnymi decyzjami czlowieka.

    Jeden przebieg: krok systemowy konczy sie od razu, a agenci razem."""
    po_id = {k.id: k for k in efektywny.kroki}
    stany: dict[str, StanKroku] = {}
    powody: dict[str, str] = {}
    poczatkowe: dict[str, str] | None = None
    presetem: frozenset[str] = frozenset()
    ruszyly: set[str] = set()
    udane: set[str] = set()
    bez_listy: set[str] = set()
    porazki: dict[str, str] = {}
    w_toku: list[str] = []              # kroki, na ktorych koniec trzeba czekac
    zatwierdzone: set[str] = set()
    trzymana: str | None = None         # jak `oczekiwanie` silnika: najwyzej jedna bramka naraz
    while True:
        plan = nastepne(efektywny, rejestr, capabilities, stany, wylaczone=wylaczone)
        powody.update(plan.do_pominiecia)
        stany.update(dict.fromkeys(plan.do_pominiecia, StanKroku.POMINIETY))
        if poczatkowe is None:
            poczatkowe, presetem = plan.do_pominiecia, plan.pominiete_presetem
        if all(i in stany for i in moga_pasc):
            # nic juz nie padnie: reszta niepominietych ruszy, dalszy plan niczego nie zmieni
            reszta = po_id.keys() - stany.keys()
            ruszyly |= reszta
            udane |= reszta
            break
        # shortcut: plan w kazdym obiegu to O(n^3) dla dlugiego lancucha przed albo za krokiem z
        # `foreach` lub notatka zmiany; przy setkach krokow przyrostowy planer w `runner.graf`
        od_razu = False
        for i in plan.do_startu:
            bramka = po_id[i].approval and i not in zatwierdzone
            # jak silnik: gdy inna bramka czeka, nawet zrodla `foreach` tej nie czyta
            if bramka and trzymana is not None:
                continue
            przed_startem, ostrzezenie = _porazka_przed_agentem(
                po_id[i], po_id, wejscia[i], powody, rejestr)
            if bramka and not przed_startem:
                trzymana = i
                continue
            if ostrzezenie is not None:
                porazki[i] = ostrzezenie
            if przed_startem:
                bez_listy.add(i)
                stany[i] = StanKroku.NIEUDANY
                od_razu = True
                continue
            ruszyly.add(i)
            if _pada_na_notatce(po_id[i], rejestr):
                stany[i] = StanKroku.NIEUDANY
                od_razu = True
                continue
            udane.add(i)
            if po_id[i].skill is None:
                stany[i] = StanKroku.ZAKONCZONY
                od_razu = True
            else:
                stany[i] = StanKroku.W_TOKU
                w_toku.append(i)
        # najpierw do punktu stalego to, na co nie trzeba czekac, potem `w_toku`, na koncu czlowiek
        if od_razu:
            continue
        if w_toku:
            stany.update(dict.fromkeys(w_toku, StanKroku.ZAKONCZONY))
            w_toku = []
        elif trzymana is not None:
            if trzymana not in stany:     # porazka obok mogla pominac bramke, ktora czekala
                zatwierdzone.add(trzymana)
            trzymana = None
        else:
            break
    return _Przebieg(ruszyly, udane, bez_listy, porazki, powody, poczatkowe, presetem)


def _przodkowie(
    id_kroku: str, po_id: dict[str, Krok], wejscia: dict[str, dict[str, list[str]]],
    pominiete: Collection[str] | None = None, presetem: Collection[str] = (),
) -> set[str]:
    """Przechodnie `needs`. Z `pominiete` zostaja tylko ci, na ktorych silnik czeka
    (`graf.gotowy`): przez pominiety presetem patrzy dalej tylko po `needs`, innych pominietych
    nie czeka, a poza `needs` czeka na niepominietych producentow wejsc. Silnik czeka tez na
    niezamkniete zatwierdzenia za innym pominietym krokiem; tu ich nie ma, wiec czekania jest
    mniej i moze dojsc ostrzezenie."""
    znalezione: set[str] = set()
    stos = [id_kroku]
    while stos:
        n = stos.pop()
        dalej = list(po_id[n].needs)
        if pominiete is not None and n not in pominiete:
            # pominiety producent niczego nie wstrzymuje, takze pominiety presetem
            dalej += [
                p for producenci in wejscia[n].values() for p in producenci if p not in pominiete]
        for p in dalej:
            if p not in znalezione and (pominiete is None or p not in pominiete or p in presetem):
                znalezione.add(p)
                stos.append(p)
    return znalezione


def _niepewne_kroki(
    bazowy: _Przebieg, po_id: dict[str, Krok], wejscia: dict[str, dict[str, list[str]]],
    moga_pasc: frozenset[str],
) -> dict[str, str]:
    """Krok -> pierwszy w pliku mozliwie padajacy przodek, na ktorego krok nie czeka.

    Kryterium na grafie, bez symulacji przeplotow: ostrzezen moze byc wiecej niz trzeba."""
    moga = moga_pasc - bazowy.poczatkowe.keys()
    niepewne: dict[str, str] = {}
    for t in po_id.keys() - bazowy.poczatkowe.keys():
        potomek_po = moga & _przodkowie(t, po_id, wejscia)
        scigaja = potomek_po - _przodkowie(t, po_id, wejscia, bazowy.poczatkowe, bazowy.presetem)
        if scigaja:
            niepewne[t] = next(i for i in po_id if i in scigaja)
    return niepewne


def _podsumowanie_presetu(
    preset: Preset, workflow: Workflow, rejestr: Rejestr, dom: str, capabilities: dict,
) -> dict:
    """Pierwszy przebieg (bez ponowien) symulowany na planie silnika (`runner.graf.nastepne`):
    kroki, ktore rusza, i procesy agentow. Kroku `foreach` nie liczymy w `procesy`: dlugosc listy
    zna dopiero krok, ktory ja dostarcza."""
    efektywny, wylaczone = zastosuj_preset(workflow, preset)
    # blad dopiero po nalozeniu presetu: start go odrzuci
    ostrzezenia = [
        f"{p.krok}: {p.komunikat}" for p in _problemy_walidatora(efektywny, rejestr, dom)
        if p.poziom == Poziom.blad]
    po_id = {k.id: k for k in efektywny.kroki}
    wejscia = producenci_wejsc(efektywny, rejestr)
    # jedyne kroki, ktore moga pasc bez udzialu agenta
    moga_pasc = frozenset(
        k.id for k in efektywny.kroki if k.foreach is not None or _pada_na_notatce(k, rejestr))
    bazowy = _symuluj(efektywny, rejestr, capabilities, wylaczone, wejscia, moga_pasc)
    ruszyly, udane, bez_listy, porazki, powody, poczatkowe, presetem = bazowy

    for krok in efektywny.kroki:
        if krok.id in wylaczone:
            continue
        zrodlo = (krok.foreach or "").partition("#")[0]
        for artefakt, producenci in wejscia[krok.id].items():
            if not producenci or not all(i in poczatkowe for i in producenci):
                continue
            pada = artefakt == zrodlo and krok.id in bez_listy
            if presetem.intersection(producenci):
                przyczyna = f"(krok {producenci[0]} wypada w tym presecie)"
            elif pada:
                przyczyna = f"(krok {producenci[0]} nie ruszy)"
            else:
                continue
            ostrzezenia.append(
                f"krok {krok.id}: zabraknie wejścia {artefakt} {przyczyna}"
                + ("; krok zakończy się błędem" if pada else ""))
            if pada:
                porazki.pop(krok.id, None)     # to samo, dokladniej
    ostrzezenia += [porazki[k.id] for k in efektywny.kroki if k.id in porazki]
    niepewne = _niepewne_kroki(bazowy, po_id, wejscia, moga_pasc)
    for k in efektywny.kroki:
        f = niepewne.get(k.id)
        if f is None:
            continue
        ostrzezenia.append(
            f"krok {k.id}: może nie ruszyć, bo nie czeka na krok {f}, który może wcześniej "
            "zakończyć się błędem" if k.id in ruszyly else
            f"krok {k.id}: może jednak ruszyć, bo nie czeka na krok {f}, który może zakończyć "
            "się błędem później")
    for krok in efektywny.kroki:      # takze `bez_listy`: niepominiety, a z ponowieniem
        if (krok.id not in powody and krok.on_fail is not None
                and krok.on_fail.retry in poczatkowe):
            ostrzezenia.append(
                f"krok {krok.id}: cel ponowienia {krok.on_fail.retry} wypada w tym presecie")
    kroki = [k for k in efektywny.kroki if k.id in ruszyly]
    return {
        "preset": preset.value,
        "kroki": len(kroki),
        "procesy": sum(
            k.fanout for k in kroki if k.id in udane and k.skill is not None and k.foreach is None),
        "foreach": [k.id for k in kroki if k.id in udane and k.foreach is not None],
        "ostrzezenia": ostrzezenia,
        # kolejnosc z pliku, nie z kaskady (ta dopisuje w kolejnosci liczenia)
        "pominiete": [
            {"krok": k.id, "powod": powody[k.id]} for k in efektywny.kroki if k.id in powody],
        "zatwierdzenia": sum(k.approval for k in kroki),
    }


async def podsumowanie_presetow(
    s: AsyncSession, tenant_id: str, project_id: str, nazwa: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> dict:
    """Liczby i ostrzezenia kazdego presetu przed startem (HAR-248); nic nie zapisuje.
    Workflow z bledami to BledyWalidacjiWorkflow: nie ma czego liczyc."""
    _sprawdz_nazwe(nazwa)
    projekt = await projekty.projekt_zespolu(s, tenant_id, project_id)
    tekst = await projekty.czytaj_plik_projektu(
        s, tenant_id, projekt, _sciezka_workflow(nazwa), polaczone, wyslij)
    dom, _ = await _katalog_runnera(s, tenant_id, projekt, polaczone, wyslij)
    wiersze = await skille_api.wiersze_skilli(s, projekt)
    rejestr = _rejestr(wiersze, projekt, dom)
    workflow, problemy = _problemy_pliku(tekst, rejestr, dom)
    if workflow is None or _liczba_bledow(problemy) > 0:
        raise BledyWalidacjiWorkflow(_odpowiedz(problemy)["problemy"])
    capabilities = (await projekty.capabilities_projektu(
        s, tenant_id, project_id, polaczone, wyslij))["capabilities"]
    # w watku, zeby duzy graf nie blokowal petli zdarzen. Pomiary ze starej petli (nie powtorzone):
    # ok. 1,3 s na preset przy 100 krokach, 10 s przy 200, 79 s przy 400.
    # Na preset przypada jeden przebieg.
    odpowiedz = {"presety": await asyncio.to_thread(lambda: [
        _podsumowanie_presetu(preset, workflow, rejestr, dom, capabilities) for preset in Preset])}
    # `_rejestr` czyta NULL jako "brak wymagan", wiec liczby moga byc zawyzone: mowimy o tym
    uzyte = {k.skill for k in workflow.kroki}
    nieznane = [
        f"capability skilla {w.klucz} nieznane, odśwież katalog"
        for w in wiersze if w.needs is None and w.klucz in uzyte]
    for preset in odpowiedz["presety"]:
        preset["ostrzezenia"] += nieznane
    _sprawdz_odsylalnosc(odpowiedz)
    return odpowiedz


async def zapisz(
    s: AsyncSession, tenant_id: str, project_id: str, nazwa: str, tresc: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> dict:
    """Zapisuje tresc workflow bajt w bajt (komentarze, kolejnosc kluczy i cudzyslowy zostaja)
    i odpowiada walidacja zapisanego pliku. Plik, ktorego nie da sie wczytac, to NiespojneDane
    z komunikatem pierwszego problemu i brak zapisu; bledy walidatora nie blokuja zapisu."""
    _sprawdz_nazwe(nazwa)
    workflow, wczytanie = wczytaj_workflow_z_tekstu(tresc)
    if workflow is None:
        raise NiespojneDane(wczytanie[0].komunikat)
    # blokada wiersza szereguje ten zapis z zapisem struktury (HAR-279)
    projekt = await projekty.projekt_zespolu(s, tenant_id, project_id, blokuj=True)
    # dom i rejestr przed zapisem: blad runnera po zapisie udawalby, ze zapis sie nie udal
    dom, _ = await _katalog_runnera(s, tenant_id, projekt, polaczone, wyslij)
    rejestr = _rejestr(await skille_api.wiersze_skilli(s, projekt), projekt, dom)
    await projekty.zapisz_plik_projektu(
        s, tenant_id, projekt, _sciezka_workflow(nazwa), tresc, polaczone, wyslij)
    return _odpowiedz(wczytanie + _problemy_walidatora(workflow, rejestr, dom))


def _wersja(tekst: str) -> str:
    return hashlib.sha256(tekst.encode("utf-8", "surrogatepass")).hexdigest()


async def _czytaj_jesli_jest(
    s: AsyncSession, tenant_id: str, projekt: Project, nazwa: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> str | None:
    """None tylko po jawnym `nie_istnieje` z runnera; kazdy inny nieudany odczyt leci dalej."""
    try:
        return await projekty.czytaj_plik_projektu(
            s, tenant_id, projekt, _sciezka_workflow(nazwa), polaczone, wyslij)
    except StanNiemozliwy as exc:
        if getattr(exc, "brak_pliku", False):
            return None
        raise


async def _nanies_i_waliduj(
    s: AsyncSession, tenant_id: str, projekt: Project, tekst: str | None, kroki: list[dict],
    pozycje: dict[str, dict], polaczone: frozenset[str], wyslij: Wyslij,
) -> tuple[str, list[Problem]]:
    """Wspolna sciezka walidacji i zapisu struktury: (nowy tekst pliku, jego problemy)."""
    # przed renderem: render 100 tys. zaleznosci blokuje petle zdarzen na sekundy
    if sum(len(k.get("needs") or []) for k in kroki) > LIMIT_SUMY_ZALEZNOSCI:
        raise NiespojneDane(f"za duzo zaleznosci w workflow (limit {LIMIT_SUMY_ZALEZNOSCI})")
    # w watku: duzy plik renderuje sie sekundami
    nowy = await asyncio.to_thread(tekst_ze_struktury, tekst, kroki, pozycje)
    if len(nowy.encode("utf-8", "surrogatepass")) > LIMIT_PLIKU_WORKFLOW_B:
        raise NiespojneDane(
            f"plik workflow bylby wiekszy niz {LIMIT_PLIKU_WORKFLOW_B // 1024} KB")
    dom, _ = await _katalog_runnera(s, tenant_id, projekt, polaczone, wyslij)
    rejestr = _rejestr(await skille_api.wiersze_skilli(s, projekt), projekt, dom)
    workflow, problemy = _problemy_pliku(nowy, rejestr, dom)
    zbyt_dlugi = next((p for p in problemy if p.kod == ZBYT_DLUGI_LANCUCH), None)
    if zbyt_dlugi is not None:
        raise NiespojneDane(zbyt_dlugi.komunikat)
    problemy = problemy + pozycje_workflow(workflow)[1]
    _sprawdz_odsylalnosc(_odpowiedz(problemy))   # przed zapisem pliku
    return nowy, problemy


async def struktura(
    s: AsyncSession, tenant_id: str, project_id: str, nazwa: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> dict:
    """Workflow jako kroki, pozycje i problemy (HAR-279). `wersja` wraca przy zapisie."""
    _sprawdz_nazwe(nazwa)
    projekt = await projekty.projekt_zespolu(s, tenant_id, project_id)
    tekst = await projekty.czytaj_plik_projektu(
        s, tenant_id, projekt, _sciezka_workflow(nazwa), polaczone, wyslij)
    if len(tekst.encode("utf-8", "surrogatepass")) > LIMIT_PLIKU_WORKFLOW_B:
        raise StanNiemozliwy(
            f"plik workflow jest wiekszy niz {LIMIT_PLIKU_WORKFLOW_B // 1024} KB")
    dom, _ = await _katalog_runnera(s, tenant_id, projekt, polaczone, wyslij)
    rejestr = _rejestr(await skille_api.wiersze_skilli(s, projekt), projekt, dom)
    workflow, problemy = _problemy_pliku(tekst, rejestr, dom)
    kroki, pozycje, niepoprawne = [], {}, []
    if workflow is not None:
        # limity na surowej mapie: `KrokStruktury` uznalby zbyt dlugie `needs` za niepoprawne
        surowe = workflow._mapa["steps"].values()
        zaleznosci = [k.get("needs") for k in surowe if isinstance(k, dict)]
        if len(surowe) > LIMIT_LISTY_STRUKTURY or any(
                isinstance(n, list) and len(n) > LIMIT_LISTY_STRUKTURY for n in zaleznosci):
            raise StanNiemozliwy(
                f"workflow ma za duzo krokow albo zaleznosci (limit {LIMIT_LISTY_STRUKTURY})")
        kroki, niepoprawne = kroki_struktury(workflow)
        pozycje, problemy_pozycji = pozycje_workflow(workflow)
        problemy = problemy + problemy_pozycji
    odpowiedz = {
        **_odpowiedz(problemy), "kroki": kroki, "pozycje": pozycje,
        "niepoprawne": niepoprawne, "wersja": _wersja(tekst)}
    _sprawdz_odsylalnosc(odpowiedz)
    return odpowiedz


async def waliduj_strukture(
    s: AsyncSession, tenant_id: str, project_id: str, nazwa: str, kroki: list[dict],
    pozycje: dict[str, dict], polaczone: frozenset[str], wyslij: Wyslij,
) -> dict:
    """Problemy struktury naniesionej na biezacy plik; nic nie zapisuje."""
    _sprawdz_nazwe(nazwa)
    projekt = await projekty.projekt_zespolu(s, tenant_id, project_id)
    tekst = await _czytaj_jesli_jest(s, tenant_id, projekt, nazwa, polaczone, wyslij)
    _, problemy = await _nanies_i_waliduj(
        s, tenant_id, projekt, tekst, kroki, pozycje, polaczone, wyslij)
    return _odpowiedz(problemy)


async def zapisz_strukture(
    s: AsyncSession, tenant_id: str, project_id: str, nazwa: str, kroki: list[dict],
    pozycje: dict[str, dict], wersja: str | None, polaczone: frozenset[str], wyslij: Wyslij,
) -> dict:
    """Nanosi strukture na plik, o ile nie zmienil sie od odczytu (`wersja`; None = nowy plik).

    Odczyt, porownanie i zapis pod blokada wiersza projektu. Edytor poza kokpitem nadal moze
    zapisac miedzy odczytem a zapisem - kokpit tego nie widzi."""
    _sprawdz_nazwe(nazwa)
    projekt = await projekty.projekt_zespolu(s, tenant_id, project_id, blokuj=True)
    tekst = await _czytaj_jesli_jest(s, tenant_id, projekt, nazwa, polaczone, wyslij)
    if wersja != (None if tekst is None else _wersja(tekst)):
        raise StanNiemozliwy("plik workflow zmienil sie od wczytania: wczytaj go ponownie")
    nowy, problemy = await _nanies_i_waliduj(
        s, tenant_id, projekt, tekst, kroki, pozycje, polaczone, wyslij)
    if nowy != tekst:
        await projekty.zapisz_plik_projektu(
            s, tenant_id, projekt, _sciezka_workflow(nazwa), nowy, polaczone, wyslij)
    return {**_odpowiedz(problemy), "wersja": _wersja(nowy)}


# ---- usuniecie, duplikat, eksport i import (HAR-282) -----------------------------------------

def _wczytany(tekst: str) -> Workflow:
    workflow, problemy = wczytaj_workflow_z_tekstu(tekst)
    if workflow is None:
        raise NiespojneDane(problemy[0].komunikat)
    return workflow


def _name(tekst: str) -> tuple[Event, Event] | None:
    """Zdarzenia parsera (klucz, wartosc) dla `name` najwyzszego poziomu; None, gdy go nie ma."""
    glebokosc, dzieci, klucz = 0, 0, None
    for z in YAML(typ="rt", pure=True).parse(tekst):
        if isinstance(z, CollectionEndEvent):
            glebokosc -= 1
            continue
        if glebokosc == 1 and isinstance(z, NodeEvent):
            if klucz is not None:
                return klucz, z
            if dzieci % 2 == 0 and isinstance(z, ScalarEvent) and z.value == "name":
                klucz = z
            dzieci += 1
        if isinstance(z, CollectionStartEvent):
            glebokosc += 1
    return None


def _z_nazwa(tekst: str, nazwa: str) -> str:
    """Tekst z podmienionym wylacznie skalarem `name` (nie zrzut ruamel): reszta bajt w bajt.
    `nazwa` przeszla `_sprawdz_nazwe`, wiec w cudzyslowie nie wymaga ucieczek."""
    obecna = _wczytany(tekst)._mapa.get("name")
    para = _name(tekst)
    # wartosc wczytana, nie tekst skalara: `name: true` to nie napis "true"
    if para is None or obecna == nazwa:
        return tekst
    klucz, wartosc = para
    zla = NiespojneDane("nazwy w pliku nie da sie podmienic: popraw pole name recznie")
    if not isinstance(wartosc, (ScalarEvent, AliasEvent)):
        raise zla
    start = wartosc.start_mark.index
    koniec = start + len(tekst[start:wartosc.end_mark.index].rstrip())   # skalar blokowy
    cytat = f'"{nazwa}"'
    # pusty skalar: parser stawia go przy nastepnym tokenie, wiec wstawiamy za dwukropkiem klucza
    if wartosc.start_mark.index == wartosc.end_mark.index:
        dwukropek = tekst.find(":", klucz.end_mark.index)
        if dwukropek < 0:   # `? name` bez wartosci
            raise zla
        start = koniec = dwukropek + 1
        cytat = f" {cytat}"
    wynik = f"{tekst[:start]}{cytat}{tekst[koniec:]}"
    po, _ = wczytaj_workflow_z_tekstu(wynik)   # np. zgubiona kotwica, do ktorej jest alias
    if po is None or po._mapa.get("name") != nazwa:
        raise zla
    return wynik


def _odwolania_do_skilli(workflow: Workflow) -> list[str]:
    """Id skilli z surowej mapy `steps` (takze z krokow niepoprawnych), bez powtorzen.

    `skill` inny niz napis to NiespojneDane: pominiety dalby niepelna liste udajaca komplet."""
    odwolania: dict[str, None] = {}
    for id_kroku, krok in workflow._mapa["steps"].items():
        if not isinstance(krok, dict) or krok.get("skill") is None:
            continue
        if not isinstance(krok["skill"], str):
            # repr: samotny surogat w nazwie kroku nie zakodowalby sie w odpowiedzi
            raise NiespojneDane(f"krok {str(id_kroku)!r}: pole skill musi byc napisem")
        odwolania[str(krok["skill"])] = None
    return list(odwolania)


async def _skille_na_zywo(
    s: AsyncSession, tenant_id: str, projekt: Project, polaczone: frozenset[str], wyslij: Wyslij,
) -> dict[str, dict]:
    """Skille projektu (id -> pola) z zywej odpowiedzi runnera, nie z cache."""
    _, wpis = await _katalog_runnera(s, tenant_id, projekt, polaczone, wyslij)
    if wpis is None:   # brak dowodu, nie "brakuje wszystkiego"
        raise PlikPozaZakresem("sciezka poza zakresem runnera")
    katalog._sprawdz_ksztalt({"projekty": [wpis]})
    wiersze, _ = katalog._skille_projektu(wpis["skille"])
    return {w["klucz"]: w for w in wiersze}


async def usun(
    s: AsyncSession, tenant_id: str, project_id: str, nazwa: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> None:
    """Usuwa plik workflow; dozwolone w trakcie runu (run ma kopie w katalogu runu)."""
    _sprawdz_nazwe(nazwa)
    # blokada: rownolegly zapis (odczyt, potem zapis) nie odtworzy usunietego pliku
    projekt = await projekty.projekt_zespolu(s, tenant_id, project_id, blokuj=True)
    await projekty.usun_plik_projektu(
        s, tenant_id, projekt, _sciezka_workflow(nazwa), polaczone, wyslij)


async def duplikuj(
    s: AsyncSession, tenant_id: str, project_id: str, nazwa: str, nowa: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> str:
    _sprawdz_nazwe(nazwa)
    _sprawdz_nazwe(nowa)
    # blokada: zapis struktury nowego pliku (odczyt, potem zapis) nie nadpisze kopii
    projekt = await projekty.projekt_zespolu(s, tenant_id, project_id, blokuj=True)
    tekst = await projekty.czytaj_plik_projektu(
        s, tenant_id, projekt, _sciezka_workflow(nazwa), polaczone, wyslij)
    await projekty.utworz_plik_projektu(
        s, tenant_id, projekt, _sciezka_workflow(nowa), _z_nazwa(tekst, nowa),
        polaczone, wyslij)
    return nowa


async def eksportuj(
    s: AsyncSession, tenant_id: str, project_id: str, nazwa: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> dict:
    """Tresc pliku i nazwy skilli, do ktorych sie odwoluje; nigdy tresc skilli ani sciezki."""
    _sprawdz_nazwe(nazwa)
    projekt = await projekty.projekt_zespolu(s, tenant_id, project_id)
    tekst = await projekty.czytaj_plik_projektu(
        s, tenant_id, projekt, _sciezka_workflow(nazwa), polaczone, wyslij)
    odwolania = _odwolania_do_skilli(_wczytany(tekst))
    znane = await _skille_na_zywo(s, tenant_id, projekt, polaczone, wyslij)
    odpowiedz = {
        "name": nazwa, "tresc": tekst,
        "skille": [{"id": i, "nazwa": znane[i]["nazwa"] if i in znane else i}
                   for i in odwolania]}
    _sprawdz_odsylalnosc(odpowiedz)
    return odpowiedz


async def braki_importu(
    s: AsyncSession, tenant_id: str, project_id: str, nazwa: str, tresc: str,
    skille: list[dict], polaczone: frozenset[str], wyslij: Wyslij,
) -> dict:
    """Skille z `tresc`, ktorych nie ma w repo projektu docelowego; liczone z zywej odpowiedzi
    runnera, nie z cache. Nic nie zapisuje."""
    _sprawdz_nazwe(nazwa)
    odwolania = _odwolania_do_skilli(_wczytany(tresc))
    projekt = await projekty.projekt_zespolu(s, tenant_id, project_id)
    znane = await _skille_na_zywo(s, tenant_id, projekt, polaczone, wyslij)
    nazwy = {x["id"]: x["nazwa"] for x in skille}
    braki = []
    for i in odwolania:
        w = znane.get(i)
        if w is not None and w["zakres"] != "globalny":
            continue
        globalny = w is not None and w["problem"] is None
        braki.append({"id": i, "nazwa": w["nazwa"] if globalny else nazwy.get(i, i),
                      "globalny": globalny})
    odpowiedz = {"braki": braki}
    _sprawdz_odsylalnosc(odpowiedz)
    return odpowiedz


async def importuj(
    s: AsyncSession, tenant_id: str, project_id: str, nazwa: str, tresc: str,
    polaczone: frozenset[str], wyslij: Wyslij,
) -> str:
    """Tworzy plik workflow z importu; braki skilli nie blokuja (pokaze je walidacja)."""
    _sprawdz_nazwe(nazwa)
    tekst = _z_nazwa(tresc, nazwa)
    # blokada: zapis struktury nowego pliku (odczyt, potem zapis) nie nadpisze importu
    projekt = await projekty.projekt_zespolu(s, tenant_id, project_id, blokuj=True)
    await projekty.utworz_plik_projektu(
        s, tenant_id, projekt, _sciezka_workflow(nazwa), tekst, polaczone, wyslij)
    return nazwa
