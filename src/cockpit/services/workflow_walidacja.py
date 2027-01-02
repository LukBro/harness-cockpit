"""Walidator grafu krokow, artefaktow i petli naprawczej workflow (HAR-8).

Zbiera wszystkie problemy naraz i nie przerywa na pierwszym; pusta lista oznacza
poprawny workflow. Graf powstaje wylacznie z `Krok.needs` (`Skill.needs` nie jest
zaleznoscia krokow), a `on_fail.retry` nie bierze udzialu w wykrywaniu cyklu.
Modul nie dotyka bazy.
"""
from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from cockpit.services.invariants import profil_roli
from cockpit.services.kroki_systemowe import (
    CAPABILITY_MUTATE_DIFF,
    KROKI_SYSTEMOWE,
    SYSTEM_CHECK,
    opis_kroku,
)
from cockpit.services.pokrycie import PowodPominiecia
from cockpit.services.skills import Rejestr, Skill
from cockpit.services.walidacja import KLUCZ_ROLI, KLUCZE_DEFINICJI, waliduj_definicje
from cockpit.services.workflow import Krok, Poziom, Problem, Workflow

# Kody problemow. Kanwa i testy dopasowuja sie po nich, nie po tresci komunikatow.
NIEZNANA_ZALEZNOSC = "nieznana_zaleznosc"
CYKL = "cykl"
NIEZNANY_SKILL = "nieznany_skill"
BRAK_ARTEFAKTU = "brak_artefaktu"
CONSENSUS_PONAD_FANOUT = "consensus_ponad_fanout"
FOREACH_BEZ_PRODUCENTA = "foreach_bez_producenta"
FOREACH_ZLY_FORMAT = "foreach_zly_format"
FOREACH_Z_FANOUT = "foreach_z_fanout"
FOREACH_NA_KROKU_SYSTEMOWYM = "foreach_na_kroku_systemowym"
RETRY_NIE_WSTECZ = "retry_nie_wstecz"
NIEPRZENOSNY_SKILL = "nieprzenosny_skill"
NIEZNANY_KLUCZ = "nieznany_klucz"
ROLA_W_KROKU_IGNOROWANA = "rola_w_kroku_ignorowana"
SKILL_I_SYSTEM = "skill_i_system"
NIEZNANY_KROK_SYSTEMOWY = "nieznany_krok_systemowy"
CHECK_BEZ_CAPABILITY = "check_bez_capability"
ZLA_NAZWA_CAPABILITY = "zla_nazwa_capability"
CAPABILITY_BEZ_CHECK = "capability_bez_check"
CAPABILITY_BEZ_UPRAWNIEN_ROLI = "capability_bez_uprawnien_roli"
LIMIT_NA_KROKU_SYSTEMOWYM = "limit_na_kroku_systemowym"
FAIL_ON_SURVIVORS_BEZ_MUTATE_DIFF = "fail_on_survivors_bez_mutate_diff"
KONSENSUS_POZORNY = "konsensus_pozorny"
KONSENSUS_NIEOCENIONY = "konsensus_nieoceniony"
TICKET_NIEPRZENOSNY = "ticket_nieprzenosny"

# Pola ticketu zalezne od trackera, w kolejnosci ostrzezen (HAR-100).
_NIEPRZENOSNE_POLA_TICKETU = ("raw", "status", "priority")
_ALTERNATYWA_POL = "|".join(_NIEPRZENOSNE_POLA_TICKETU)
_POLE_PO_KROPCE = re.compile(rf"\bticket\.({_ALTERNATYWA_POL})\b")
# `["pole"]` albo `['pole']`: liczy sie tylko w linii mowiacej o tickecie.
_POLE_W_NAWIASIE = re.compile(rf"""\[(["'])({_ALTERNATYWA_POL})\1\]""")
_LINIA_O_TICKECIE = re.compile(r"ticket\.json|ticket\[")

# Nazwa capability trafia do nazwy pliku dowodu (`dowod-<capability>.json`).
WZORZEC_CAPABILITY = r"[A-Za-z0-9_-]{1,64}"

_POLA_KROKU = frozenset(Krok.model_fields) - {"id"}


def kaskada_pominiec(
    workflow: Workflow,
    rejestr: Rejestr,
    capabilities: Collection[str],
    stany: Mapping[str, str],
    wylaczone: Collection[str] = frozenset(),
) -> tuple[dict[str, tuple[PowodPominiecia, str]], frozenset[str]]:
    """Pominiecia krokow `oczekuje` do punktu stalego: wspolna regula silnika (`runner.graf`)
    i podsumowania przed startem. `stany` to wartosci `StanKroku`; brak wpisu = `oczekuje`.

    Zwraca (nowe pominiecia, kroki pominiete przez preset takze kaskadowo). Utrata samego zrodla
    `foreach` (spoza `consumes`) pomija krok tylko, gdy pochodzi z presetu; inaczej silnik konczy
    go bledem, a potomkowie nie ruszaja.
    Krok z `approval` nie wypada przez utrate wejscia, ktorej
    zrodlem jest preset. Inne powody dzialaja jak dla kazdego kroku. Za pominietym krokiem
    z `approval` nie rusza nic: decyzja czlowieka nie zapadla (approval_required)."""
    ids = [k.id for k in workflow.kroki]
    needs = {k.id: list(k.needs) for k in workflow.kroki}
    krok_po_id = {k.id: k for k in workflow.kroki}
    kontrakty = {k.id: _kontrakt(k, rejestr) for k in workflow.kroki}
    producenci_krokow = producenci_wejsc(workflow, rejestr)
    przodkowie = {i: _przodkowie(i, needs) for i in ids}
    lokalne = {i: stany.get(i, "oczekuje") for i in ids}
    pominiecia: dict[str, tuple[PowodPominiecia, str]] = {}
    z_presetu: set[str] = set()     # zrodla kaskady presetu

    def utracone(producent: str) -> bool:
        """Pominiety nic nie zapisal; nieudany tez nie, poza krokiem `check` (dowod porazki)."""
        stan = lokalne[producent]
        return stan == "pominiety" or (
            stan == "nieudany" and krok_po_id[producent].system != SYSTEM_CHECK)

    def brak_wejscia(i: str) -> tuple[tuple[PowodPominiecia, str] | None, bool]:
        """(powod, czy zrodlem jest preset); utrata spoza presetu wygrywa."""
        presetowy = None
        consumes = kontrakty[i].consumes
        for artefakt, producenci in producenci_krokow[i].items():
            if not producenci or not all(utracone(p) for p in producenci):
                continue
            wpis = (PowodPominiecia.brak_wejscia,
                    f"brak wejścia: {artefakt} z kroku {producenci[0]}")
            # samo zrodlo `foreach`: wylaczony presetem to utrata takze bez capability
            zrodla = z_presetu if artefakt in consumes else z_presetu.union(wylaczone)
            if not zrodla.intersection(producenci):
                # samo zrodlo `foreach` poza presetem: krok ma pasc, nie wypasc
                if artefakt not in consumes:
                    continue
                return wpis, False
            presetowy = presetowy or wpis
        return presetowy, presetowy is not None

    def ma_capabilities(i: str) -> bool:
        return all(c in capabilities for c in kontrakty[i].needs)

    def powod(i: str) -> tuple[PowodPominiecia, str] | None:
        # utracone wejscie jest dokladniejsza przyczyna niz nieudany przodek w ogole, wiec idzie
        # przed `zaleznosc_nieudana`
        wejscie, presetem = brak_wejscia(i)
        if wejscie is not None and not (presetem and krok_po_id[i].approval):
            if presetem and ma_capabilities(i):
                z_presetu.add(i)
            return wejscie
        for przodek in ids:
            if przodek in przodkowie[i] and lokalne[przodek] == "nieudany":
                return PowodPominiecia.zaleznosc_nieudana, f"zależność nieudana: {przodek}"
        for capability in kontrakty[i].needs:
            if capability not in capabilities:
                return PowodPominiecia.brak_capability, f"brak capability {capability}"
        # na koncu: wczesniejsze powody zostaja bez zmian
        for przodek in ids:
            if (przodek in przodkowie[i] and krok_po_id[przodek].approval
                    and lokalne[przodek] == "pominiety"):
                return (PowodPominiecia.brak_wejscia,
                        f"brak wejścia: decyzja zatwierdzenia z kroku {przodek}")
        return None

    # pominiete wczesniej: powodu w stanach nie ma, wiec zrodla presetu liczymy od nowa,
    # od przodkow do potomkow
    for i in sorted(ids, key=lambda i: len(przodkowie[i])):
        if lokalne[i] != "pominiety" or not ma_capabilities(i):
            continue
        if i in wylaczone or (brak_wejscia(i)[1] and not krok_po_id[i].approval):
            z_presetu.add(i)

    # z presetem od przodkow do potomkow: zrodla kaskady musza byc znane przed konsumentem,
    # inaczej wynik zalezalby od kolejnosci krokow w pliku i roznil sie po wznowieniu
    kolejnosc = sorted(ids, key=lambda i: len(przodkowie[i])) if wylaczone else ids
    while True:
        liczba = len(pominiecia)
        for i in kolejnosc:
            if lokalne[i] != "oczekuje":
                continue
            if i in wylaczone:
                znaleziony = (PowodPominiecia.wylaczony_presetem,
                              "krok opcjonalny wyłączony presetem")
                if ma_capabilities(i):
                    z_presetu.add(i)
            else:
                znaleziony = powod(i)
            if znaleziony is not None:
                lokalne[i] = "pominiety"
                pominiecia[i] = znaleziony
        if len(pominiecia) == liczba:
            break
    uporzadkowane = {i: pominiecia[i] for i in ids if i in pominiecia}
    return uporzadkowane, frozenset(z_presetu | {i for i in wylaczone if lokalne[i] == "pominiety"})


def producenci_wejsc(workflow: Workflow, rejestr: Rejestr) -> dict[str, dict[str, list[str]]]:
    """Krok -> wejscie (`consumes` i zrodlo `foreach`) -> przodkowie, ktorzy je produkuja
    (w kolejnosci z pliku)."""
    needs = {k.id: list(k.needs) for k in workflow.kroki}
    kontrakty = {k.id: _kontrakt(k, rejestr) for k in workflow.kroki}
    wynik: dict[str, dict[str, list[str]]] = {}
    for krok in workflow.kroki:
        przodkowie = _przodkowie(krok.id, needs)
        zrodlo = (krok.foreach or "").partition("#")[0]    # tez wejscie kroku (HAR-248)
        wynik[krok.id] = {
            artefakt: [
                p for p in needs if p in przodkowie and artefakt in kontrakty[p].produces]
            for artefakt in dict.fromkeys([*kontrakty[krok.id].consumes, zrodlo])}
    return wynik


@dataclass(frozen=True)
class _Kontrakt:
    """Artefakty i capabilities kroku: ze skilla albo z opisu kroku systemowego."""

    consumes: tuple[str, ...]
    produces: tuple[str, ...]
    needs: tuple[str, ...]


def _kontrakt(krok: Krok, rejestr: Rejestr) -> _Kontrakt:
    if krok.skill is None:
        opis = opis_kroku(krok)
        return _Kontrakt(opis.consumes, opis.produces, opis.needs)
    skill = rejestr.skille[krok.skill]
    return _Kontrakt(tuple(skill.consumes), tuple(skill.produces), tuple(skill.needs))


def _przodkowie(start: str, needs: dict[str, list[str]]) -> set[str]:
    """Domkniecie przechodnie `needs` od `start` (bez `start`, chyba ze jest w cyklu).

    Zbior odwiedzonych gwarantuje zakonczenie takze na grafie z cyklem.
    """
    odwiedzeni: set[str] = set()
    stos = [n for n in needs.get(start, []) if n in needs]
    while stos:
        id_kroku = stos.pop()
        if id_kroku in odwiedzeni:
            continue
        odwiedzeni.add(id_kroku)
        stos.extend(n for n in needs[id_kroku] if n in needs)
    return odwiedzeni


def _cykl_przez(start: str, needs: dict[str, list[str]], przodkowie: set[str]) -> list[str] | None:
    """Sciezka `start -> ... -> start` po krawedziach needs albo None, gdy krok nie jest w cyklu.

    DFS ograniczony do przodkow `start` (cykl przez `start` lezy w calosci wsrod nich);
    kolejnosc deterministyczna (kolejnosc `needs` w pliku).
    """
    if start not in przodkowie:
        return None
    odwiedzeni: set[str] = set()
    sciezka = [start]

    def szukaj(id_kroku: str) -> bool:
        for sasiad in needs[id_kroku]:
            if sasiad == start:
                sciezka.append(start)
                return True
            if sasiad in odwiedzeni or sasiad not in przodkowie:
                continue
            odwiedzeni.add(sasiad)
            sciezka.append(sasiad)
            if szukaj(sasiad):
                return True
            sciezka.pop()
        return False

    return sciezka if szukaj(start) else None


def _produkowane(przodkowie: set[str], skille_kroku: dict[str, list[str]]) -> set[str]:
    """Artefakty produkowane przez skille przodkow (nieznany skill nic nie produkuje)."""
    wynik: set[str] = set()
    for id_kroku in przodkowie:
        wynik.update(skille_kroku.get(id_kroku, []))
    return wynik


def _nieznany_skill(krok: Krok, rejestr: Rejestr) -> Problem:
    for pominiety in rejestr.pominiete:
        if pominiety.plik.parent.name == krok.skill:
            return Problem(
                krok.id,
                NIEZNANY_SKILL,
                f"skill pominiety przy wczytaniu: {krok.skill} ({pominiety.powod})",
            )
    return Problem(krok.id, NIEZNANY_SKILL, f"nieznany skill: {krok.skill}")


def _niezmienniki_kroku(krok: Krok, skill: Skill | None, workflow: Workflow) -> list[Problem]:
    """Naruszenia niezmiennikow (HAR-6) i nieznane klucze surowej mapy kroku.

    Rola pochodzi z rejestru i nadpisuje `role` wpisane w kroku. Krok z nieznanym
    skillem wolamy BEZ `role` (takze tej z pliku): bez roli `reviewer_readonly` i zgodnosc
    tieru nie odpalaja, wiec nie ma falszywego naruszenia, a klucze zabronione dla kazdej
    roli (`write`, `model`) nadal sa zglaszane. Do walidatora trafiaja tylko klucze-napisy.
    """
    surowy = workflow.surowy_krok(krok.id)
    definicja = {k: v for k, v in surowy.items() if isinstance(k, str)}
    definicja.pop(KLUCZ_ROLI, None)
    if skill is not None:
        definicja[KLUCZ_ROLI] = skill.role.value
    problemy = [
        Problem(krok.id, n.niezmiennik.value, str(n)) for n in waliduj_definicje(definicja)
    ]
    for klucz in surowy:
        if klucz not in _POLA_KROKU and klucz not in KLUCZE_DEFINICJI:
            problemy.append(Problem(krok.id, NIEZNANY_KLUCZ, f"nieznany klucz kroku: {klucz!r}"))
    return problemy


def _ostrzezenia_kroku(krok: Krok, skill: Skill | None, workflow: Workflow) -> list[Problem]:
    """Ostrzezenia o polach kroku bez skutku (HAR-16); nie zmieniaja `ma_bledy()`.

    `role` w surowym kroku jest zawsze ignorowana - rola pochodzi z rejestru - wiec ostrzegamy
    za kazdym razem, gdy klucz jest w pliku.
    """
    problemy = []
    if KLUCZ_ROLI in workflow.surowy_krok(krok.id):
        komunikat = (
            f"role w kroku jest ignorowane: krok pojdzie z rola {skill.role.value}"
            if skill is not None
            else "role w kroku jest ignorowane: rola zostanie ustalona z rejestru"
        )
        problemy.append(Problem(krok.id, ROLA_W_KROKU_IGNOROWANA, komunikat, Poziom.ostrzezenie))
    return problemy


def _ostrzezenie_o_konsensusie(krok: Krok, backendy: Collection[str] | None) -> list[Problem]:
    """`require_distinct_vendors` przy mniej niz dwoch roznych backendach runnera (HAR-99):
    konsensus bylby pozorny. `backendy=None` to nieznana lista - osobne ostrzezenie, ze
    konsensus nie zostal oceniony; pusta lista to znany brak backendow. Ostrzezenie, nie blad."""
    if not krok.require_distinct_vendors:
        return []
    if backendy is None:
        return [Problem(
            krok.id,
            KONSENSUS_NIEOCENIONY,
            "require_distinct_vendors: lista backendow runnera jest nieznana, "
            "konsensus nie zostal oceniony",
            Poziom.ostrzezenie,
        )]
    if len(set(backendy)) >= 2:
        return []
    if backendy:
        komunikat = (
            f"require_distinct_vendors: runner ma tylko jeden backend ({next(iter(backendy))}), "
            "konsensus bedzie pozorny"
        )
    else:
        komunikat = (
            "require_distinct_vendors: runner nie ma zadnego backendu, "
            "roznych dostawcow nie da sie zapewnic"
        )
    return [Problem(krok.id, KONSENSUS_POZORNY, komunikat, Poziom.ostrzezenie)]


def _ostrzezenia_o_polach_ticketu(krok: Krok, skill: Skill | None) -> list[Problem]:
    """Brief skilla siega do `raw`, `status` albo `priority` ticketu (HAR-100): te pola zaleza
    od trackera. Jedno ostrzezenie na pole; bez skilla (`None`) nie ma czego sprawdzic."""
    if skill is None:
        return []
    znalezione = set(_POLE_PO_KROPCE.findall(skill.brief))
    for linia in skill.brief.splitlines():
        if _LINIA_O_TICKECIE.search(linia):
            znalezione.update(pole for _, pole in _POLE_W_NAWIASIE.findall(linia))
    return [
        Problem(
            krok.id,
            TICKET_NIEPRZENOSNY,
            f"nieprzenośny ticket: skill {skill.id} sięga do pola {pole}, "
            "które zależy od trackera",
            Poziom.ostrzezenie,
        )
        for pole in _NIEPRZENOSNE_POLA_TICKETU
        if pole in znalezione
    ]


def _problemy_capability(krok: Krok) -> list[Problem]:
    """Pole `capability` kroku: wymagane przy `system: check`, zabronione przy kazdym innym."""
    if krok.system == SYSTEM_CHECK and krok.skill is None:
        if not krok.capability:
            return [Problem(
                krok.id, CHECK_BEZ_CAPABILITY, "krok system: check wymaga pola capability")]
        if not re.fullmatch(WZORZEC_CAPABILITY, krok.capability):
            return [Problem(
                krok.id, ZLA_NAZWA_CAPABILITY,
                f"nazwa capability {krok.capability!r} spoza wzorca {WZORZEC_CAPABILITY}")]
        return []
    if krok.capability is not None:
        return [Problem(
            krok.id, CAPABILITY_BEZ_CHECK, "pole capability dotyczy tylko kroku system: check")]
    return []


def _problemy_roli_capability(krok: Krok, skill: Skill | None) -> list[Problem]:
    """Skill z `needs` (capabilities) wymaga Basha, a rola bez prawa zapisu go nie ma
    (FLAGI_BEZ_ZAPISU w runnerze go wylacza): to blad kroku, nie cicha ignorancja (HAR-220).
    Krok systemowy i nieznany skill (`skill is None`) pomijamy."""
    if skill is None or not skill.needs or profil_roli(skill.role).zapis:
        return []
    return [Problem(
        krok.id,
        CAPABILITY_BEZ_UPRAWNIEN_ROLI,
        f"skill {skill.id} wymaga capabilities {', '.join(skill.needs)}, a rola "
        f"{skill.role.value} nie ma prawa zapisu: rola bez zapisu nie ma Basha "
        "(FLAGI_BEZ_ZAPISU wylacza go)",
    )]


def _problemy_limitow_kroku_systemowego(krok: Krok) -> list[Problem]:
    """Krok systemowy nie uruchamia agenta, wiec `budget_usd` i `max_turns` nie maja skutku
    (silnik wraca przez `_krok_systemowy` przed `SpecKroku`): ustawione pole to blad, nie
    cicha ignorancja (HAR-229)."""
    if krok.skill is not None or krok.system is None:
        return []
    return [
        Problem(
            krok.id,
            LIMIT_NA_KROKU_SYSTEMOWYM,
            f"pole {pole} nie ma skutku na kroku systemowym {krok.id}: limit dotyczy tylko kroku agentowego",
        )
        for pole in ("budget_usd", "max_turns")
        if getattr(krok, pole) is not None
    ]


def _problemy_fail_on_survivors(krok: Krok) -> list[Problem]:
    """`fail_on_survivors` ma skutek tylko na kroku `check` z capability mutate_diff (HAR-168):
    gdzie indziej silnik go nie czyta, wiec ustawione pole to blad, nie cicha ignorancja."""
    if not krok.fail_on_survivors:
        return []
    if (
        krok.skill is None
        and krok.system == SYSTEM_CHECK
        and krok.capability == CAPABILITY_MUTATE_DIFF
    ):
        return []
    return [Problem(
        krok.id, FAIL_ON_SURVIVORS_BEZ_MUTATE_DIFF,
        "pole fail_on_survivors dotyczy tylko kroku system: check z capability mutate_diff")]


def _w_katalogu(sciezka: Path, katalog: Path) -> bool:
    try:
        sciezka.resolve().relative_to(katalog.resolve())
    except ValueError:
        return False
    return True


def waliduj_workflow(
    workflow: Workflow, rejestr: Rejestr, dom: Path, *, backendy: Collection[str] | None = None,
) -> list[Problem]:
    """Zwraca wszystkie problemy workflow; kolejnosc: kroki z pliku, potem kolejnosc sprawdzen.

    `backendy` to nazwy backendow runnera, na ktorym ruszy run; przy `None` (nieznane) krok
    z `require_distinct_vendors` dostaje ostrzezenie `konsensus_nieoceniony`.

    Po sprawdzeniu skilla krok przechodzi przez niezmienniki i nieznane klucze
    (`_niezmienniki_kroku`).

    Kroki z `workflow.niepoprawne` traktujemy jako istniejace (mozna na nie wskazac
    w `needs`), ale ich pol nie sprawdzamy i nic nie produkuja.

    Ograniczenie: czesci `<pole>` z `foreach: <artefakt>#<pole>` nie da sie sprawdzic
    statycznie, bo artefakty nie maja schematu. Sprawdzamy tylko, ze `<artefakt>`
    produkuje ktorys przodek kroku.

    Luka w API: `ticket_nieprzenosny` (HAR-100) czyta `Skill.brief`, a przez API brief jest
    pusty, bo tresc briefu nie opuszcza maszyny uzytkownika (BRO-86). Ostrzezenie pojawia sie
    wiec tylko przy starcie runu u runnera, a jego brak w odpowiedzi API NIE oznacza, ze
    workflow jest przenosny.
    """
    problemy: list[Problem] = []
    istniejace = {k.id for k in workflow.kroki} | set(workflow.niepoprawne)
    needs: dict[str, list[str]] = {id_kroku: [] for id_kroku in istniejace}
    for krok in workflow.kroki:
        needs[krok.id] = [n for n in krok.needs if n in istniejace]
    kroki_po_id = {k.id: k for k in workflow.kroki}
    produkcja = {
        id_kroku: list(rejestr.skille[krok.skill].produces)
        for id_kroku, krok in kroki_po_id.items()
        if krok.skill in rejestr.skille
    }
    # krok systemowy jest producentem artefaktow ze swojego opisu; nieznany nic nie produkuje
    produkcja.update({
        id_kroku: list(opis_kroku(krok).produces)
        for id_kroku, krok in kroki_po_id.items()
        if krok.skill is None and krok.system is not None
    })
    skille_repo = dom / ".cockpit" / "skills"

    for krok in workflow.kroki:
        for cel in dict.fromkeys(krok.needs):
            if cel not in istniejace:
                problemy.append(
                    Problem(krok.id, NIEZNANA_ZALEZNOSC, f"krok zalezy od nieznanego kroku: {cel}")
                )

        przodkowie = _przodkowie(krok.id, needs)
        cykl = _cykl_przez(krok.id, needs, przodkowie)
        if cykl is not None:
            problemy.append(
                Problem(krok.id, CYKL, "cykl w needs: " + " → ".join(cykl))
            )

        if krok.skill is not None and krok.system is not None:
            problemy.append(
                Problem(krok.id, SKILL_I_SYSTEM, "krok ma naraz pole skill i system")
            )
        skill = rejestr.skille.get(krok.skill)
        if krok.skill is None and krok.system is not None:
            # krok systemowy: bez skilla, wiec bez `nieznany_skill` i bez roli
            if krok.system not in KROKI_SYSTEMOWE:
                problemy.append(
                    Problem(
                        krok.id,
                        NIEZNANY_KROK_SYSTEMOWY,
                        f"nieznany krok systemowy: {krok.system}",
                    )
                )
            konsumowane = opis_kroku(krok).consumes
        elif skill is None:
            problemy.append(_nieznany_skill(krok, rejestr))
            konsumowane = ()
        else:
            konsumowane = tuple(skill.consumes)
        problemy.extend(_problemy_capability(krok))
        problemy.extend(_problemy_roli_capability(krok, skill))
        problemy.extend(_problemy_limitow_kroku_systemowego(krok))
        problemy.extend(_problemy_fail_on_survivors(krok))
        problemy.extend(_niezmienniki_kroku(krok, skill, workflow))
        dostepne = _produkowane(przodkowie, produkcja)
        for artefakt in konsumowane:
            if artefakt not in dostepne:
                problemy.append(
                    Problem(
                        krok.id,
                        BRAK_ARTEFAKTU,
                        f"artefakt {artefakt} nie jest produkowany przez zadnego przodka kroku",
                    )
                )

        if krok.consensus is not None and krok.consensus > krok.fanout:
            problemy.append(
                Problem(
                    krok.id,
                    CONSENSUS_PONAD_FANOUT,
                    f"consensus {krok.consensus} jest wiekszy niz fanout {krok.fanout}",
                )
            )

        if krok.foreach is not None and krok.skill is None:
            # krok systemowy nie uruchamia agenta, wiec foreach nie ma skutku (jak limity, HAR-229)
            problemy.append(
                Problem(
                    krok.id,
                    FOREACH_NA_KROKU_SYSTEMOWYM,
                    f"pole foreach nie ma skutku na kroku bez skilla {krok.id}: "
                    "foreach dotyczy tylko kroku agentowego",
                )
            )

        if krok.foreach is not None and krok.fanout > 1:
            # liczbe procesow kroku z foreach daje dlugosc listy z artefaktu (HAR-98), nie fanout
            problemy.append(
                Problem(
                    krok.id,
                    FOREACH_Z_FANOUT,
                    f"foreach i fanout {krok.fanout} wykluczaja sie: liczbe procesow daje "
                    "lista z artefaktu, nie fanout",
                )
            )

        if krok.foreach is not None:
            artefakt, separator, pole = krok.foreach.partition("#")
            if not separator or not artefakt or not pole:
                problemy.append(
                    Problem(
                        krok.id,
                        FOREACH_ZLY_FORMAT,
                        f"foreach musi miec postac <artefakt>#<pole>, jest: {krok.foreach}",
                    )
                )
            elif artefakt not in _produkowane(przodkowie, produkcja):
                problemy.append(
                    Problem(
                        krok.id,
                        FOREACH_BEZ_PRODUCENTA,
                        f"foreach: artefakt {artefakt} nie jest produkowany przez zadnego przodka kroku",
                    )
                )

        if krok.on_fail is not None:
            cel = krok.on_fail.retry
            if cel == krok.id or cel not in przodkowie:
                problemy.append(
                    Problem(
                        krok.id,
                        RETRY_NIE_WSTECZ,
                        f"retry z kroku {krok.id} do {cel}: cel musi byc przodkiem w needs",
                    )
                )

        if skill is not None and _w_katalogu(skill.katalog, skille_repo):
            problemy.append(
                Problem(
                    krok.id,
                    NIEPRZENOSNY_SKILL,
                    f"nieprzenośny — skill spoza repozytorium: {skill.id}",
                    Poziom.ostrzezenie,
                )
            )

        problemy.extend(_ostrzezenia_o_polach_ticketu(krok, skill))
        problemy.extend(_ostrzezenia_kroku(krok, skill, workflow))
        problemy.extend(_ostrzezenie_o_konsensusie(krok, backendy))

    return problemy
