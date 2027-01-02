"""HAR-248: presety glebokosci runu - szybki, standardowy, dokladny (TDD).

Prawdziwy silnik (`runner.silnik`) na prawdziwym repo git, prawdziwa aplikacja kokpitu i prawdziwy
checkpoint na dysku; zaslepiony jest tylko agent. Skutki czytamy z bazy, z plikow runu i ze
zdarzen. Liczby presetow sa przepisane z ustalen literalami, nie ze stalych kodu.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy import select, update

from cockpit.db.models import Definicja
from cockpit.services.errors import NiespojneDane
from cockpit.services.skills import rozstrzygnij_rejestr
from cockpit.services.workflow import wczytaj_workflow_z_tekstu
from runner.graf import StanKroku, nastepne
from runner.krok import WynikKroku
from test_pokrycie_runu import _kolumny
from test_pokrycie_runu import _zdarzenie as _wyslij_zdarzenie
from test_pokrycie_runu import swiat as swiat_pokrycia
from test_mutanty_w_runie import (
    SzpiegZmieniajacyDrzewo,
    komenda_raportu_json,
    projekt_z,
    raport,
)
from test_projekty_zmiana import swiat
from test_silnik_runu import (
    LIMIT_S,
    RUN_ID,
    K,
    Szpieg,
    jedno,
    liczba_worktree,
    _git,
    rodzaje,
    sprawdz_blad_przed_startem,
    uruchom,
)
from test_silnik_runu import swiat as swiat_runu
from test_skille_api import _klient_z_katalogiem, _skill
from test_start_workflow import _runy, wyslane
from test_workflowy_api import PODKATALOG, _zapisz_wf_na_dysku

FIXTURY_Z_INNYCH_TESTOW = (swiat, swiat_pokrycia, wyslane)

PRESETY = ["szybki", "standardowy", "dokladny"]
WYLACZONY = "wylaczony_presetem"
SZKIC = """name: w
steps:
  plan: {skill: s, fanout: 3}
  dodatek: {skill: s, needs: [plan], optional: true}
  zgoda: {skill: s, needs: [dodatek], approval: true, optional: true}
  lista: {skill: s, needs: [plan], foreach: "plan.md#pozycje"}
  testy: {system: check, capability: test_full, needs: [plan]}
  kod: {skill: s, needs: [plan], on_fail: {retry: plan, max: 3}}
"""


def _szkic(tekst: str = SZKIC):
    workflow, problemy = wczytaj_workflow_z_tekstu(tekst)
    assert problemy == []
    return workflow


def _zastosuj(workflow, preset):
    from cockpit.services.workflow import zastosuj_preset   # leniwie: brak nazwy czerwieni test

    return zastosuj_preset(workflow, preset)


def _po_id(workflow) -> dict:
    return {k.id: k for k in workflow.kroki}


# --- liczby presetow (czysta regula) --------------------------------------------------


def test_sa_dokladnie_trzy_presety_szybki_standardowy_i_dokladny():
    from cockpit.services.workflow import Preset

    assert [p.value for p in Preset] == PRESETY


def test_szybki_puszcza_kazdy_krok_w_jednym_wariancie_z_jednym_ponowieniem_i_wylacza_opcjonalne():
    efektywny, wylaczone = _zastosuj(_szkic(), "szybki")

    kroki = _po_id(efektywny)
    assert [k.fanout for k in efektywny.kroki] == [1] * 6
    assert kroki["kod"].on_fail.max == 1
    assert kroki["kod"].on_fail.retry == "plan"
    assert kroki["plan"].on_fail is None
    # `test_full` nie jest wylaczana osobno, kroki zostaja w grafie, `foreach` nieprzyciete
    assert wylaczone == {"dodatek"}
    assert list(kroki) == ["plan", "dodatek", "zgoda", "lista", "testy", "kod"]
    assert kroki["lista"].foreach == "plan.md#pozycje"


def test_standardowy_bierze_liczby_z_workflow_i_niczego_nie_wylacza():
    efektywny, wylaczone = _zastosuj(_szkic(), "standardowy")

    assert efektywny.model_dump() == _szkic().model_dump()
    assert wylaczone == frozenset()


def test_dokladny_podwaja_tylko_liczbe_ponowien():
    from cockpit.services.workflow import MNOZNIK_PONOWIEN_DOKLADNY

    efektywny, wylaczone = _zastosuj(_szkic(), "dokladny")

    kroki = _po_id(efektywny)
    assert MNOZNIK_PONOWIEN_DOKLADNY == 2
    assert kroki["kod"].on_fail.max == 6
    assert kroki["plan"].fanout == 3
    assert kroki["plan"].on_fail is None
    assert wylaczone == frozenset()


@pytest.mark.parametrize("preset", PRESETY)
def test_krok_z_zatwierdzeniem_nie_wypada_w_zadnym_presecie_takze_jako_opcjonalny(preset):
    efektywny, wylaczone = _zastosuj(_szkic(), preset)

    assert "zgoda" not in wylaczone
    assert _po_id(efektywny)["zgoda"].approval is True


@pytest.mark.parametrize("preset", PRESETY)
def test_preset_nie_zmienia_wczytanego_workflow_a_jego_kopia_daje_sie_walidowac(preset):
    workflow = _szkic()
    przed = workflow.model_dump()

    efektywny, _ = _zastosuj(workflow, preset)

    assert workflow.model_dump() == przed
    assert efektywny.surowy_krok("kod")["skill"] == "s"


@pytest.mark.parametrize("preset", ["turbo", "Szybki", ""])
def test_preset_spoza_listy_jest_bledem(preset):
    with pytest.raises(NiespojneDane):
        _zastosuj(_szkic(), preset)


# --- kaskada pominiec (graf) ----------------------------------------------------------


def _graf(tmp_path, kroki: list[K], opcje: dict):
    s = swiat_runu(tmp_path, kroki, opcje_skilli=opcje)
    from cockpit.services.workflow import wczytaj_workflow

    workflow, problemy = wczytaj_workflow(s.repo / ".cockpit" / "workflows" / "w.yaml")
    assert problemy == []
    return workflow, rozstrzygnij_rejestr(s.repo, s.dom)


# a (opcjonalny) -> b (zwykly) -> c (zatwierdzenie); d niezalezny
LANCUCH = [
    K("a", extra=", optional: true"), K("b", ("a",)), K("c", ("b", "d"), extra=", approval: true"),
    K("d"),
]
ARTEFAKTY = {
    "a": {"produces": ["a.md"]},
    "b": {"consumes": ["a.md"], "produces": ["b.md"]},
    "c": {"consumes": ["b.md"]},
}


def test_wylaczenie_kroku_pomija_konsumentow_jego_wyniku_ale_nie_krok_z_zatwierdzeniem(tmp_path):
    workflow, rejestr = _graf(tmp_path, LANCUCH, ARTEFAKTY)

    plan = nastepne(workflow, rejestr, set(), {}, wylaczone=frozenset({"a"}))

    assert {k: p.value for k, p in plan.powody.items()} == {"a": WYLACZONY, "b": "brak_wejscia"}
    assert plan.do_startu == ["d"]


@pytest.mark.parametrize(("wylaczone", "startuje"), [
    (frozenset({"a"}), True), (frozenset(), False)], ids=["presetem", "nie_presetem"])
def test_zatwierdzenie_rusza_po_kaskadzie_presetu_takze_gdy_planer_liczy_ja_w_kolejnym_obiegu(
    tmp_path, wylaczone, startuje,
):
    workflow, rejestr = _graf(tmp_path, LANCUCH, ARTEFAKTY)
    stany = {"a": StanKroku.POMINIETY, "b": StanKroku.POMINIETY, "d": StanKroku.ZAKONCZONY}

    plan = nastepne(workflow, rejestr, set(), stany, wylaczone=wylaczone)

    assert (plan.do_startu == ["c"]) is startuje
    assert ("c" in plan.do_pominiecia) is not startuje


@pytest.mark.parametrize(("opcje_a", "opcje_c", "stany"), [
    ({"produces": ["a.md"], "needs": ["deploy"]}, {"consumes": ["a.md"]}, {}),
    ({"produces": ["a.md"]}, {"needs": ["deploy"]}, {}),
    ({"produces": ["a.md"]}, {"consumes": ["a.md"]}, {"a": StanKroku.NIEUDANY}),
    ({"produces": ["a.md"]}, {}, {"a": StanKroku.NIEUDANY}),
], ids=["wejscie_utracone_przez_capability", "brak_wlasnej_capability",
        "nieudany_producent", "nieudany_przodek"])
def test_zatwierdzenie_nie_obchodzi_pominiecia_z_innego_powodu_niz_preset(
    tmp_path, opcje_a, opcje_c, stany,
):
    workflow, rejestr = _graf(
        tmp_path,
        [K("a"), K("c", ("a",), extra=", approval: true"), K("x", extra=", optional: true")],
        {"a": opcje_a, "c": opcje_c},
    )

    plan = nastepne(workflow, rejestr, set(), stany, wylaczone=frozenset({"x"}))

    assert "c" in plan.do_pominiecia
    assert "c" not in plan.do_startu


def test_zatwierdzenie_wypada_gdy_wynik_mial_dac_wylaczony_autor_ktoremu_brak_tez_komendy(
    tmp_path,
):
    # wymagany wynik (nie sama lista) utracony takze bez presetu: zatwierdzenie tego nie obchodzi
    workflow, rejestr = _graf(
        tmp_path,
        [K("a", extra=", optional: true"), K("c", ("a",), extra=", approval: true")],
        {"a": {"produces": ["a.md"], "needs": ["deploy"]}, "c": {"consumes": ["a.md"]}},
    )

    plan = nastepne(workflow, rejestr, set(), {}, wylaczone=frozenset({"a"}))

    assert {k: p.value for k, p in plan.powody.items()} == {"a": WYLACZONY, "c": "brak_wejscia"}
    assert plan.do_startu == []


@pytest.mark.parametrize("o_extra", [", optional: true", ""], ids=["wylaczony", "w_kaskadzie"])
def test_krok_za_pominietym_presetem_czeka_na_jego_zaleznosci_wiec_nie_wyprzedza_zatwierdzenia(
    tmp_path, o_extra,
):
    # zgoda -> (x opcjonalny ->) o -> b; `o` wypada wprost albo kaskada po `x`
    kroki = [K("zgoda", extra=", approval: true")]
    opcje = {}
    if o_extra:
        kroki += [K("o", ("zgoda",), extra=o_extra), K("b", ("o",))]
        wylaczone = {"o"}
    else:
        kroki += [K("x", ("zgoda",), extra=", optional: true"), K("o", ("x",)), K("b", ("o",))]
        opcje = {"x": {"produces": ["x.md"]}, "o": {"consumes": ["x.md"]}}
        wylaczone = {"x"}
    workflow, rejestr = _graf(tmp_path, kroki, opcje)

    plan = nastepne(workflow, rejestr, set(), {}, wylaczone=frozenset(wylaczone))

    assert plan.do_startu == ["zgoda"]


# --- silnik: preset w poleceniu startu ------------------------------------------------


class Pisarz(Szpieg):
    """`Szpieg`, ktory zostawia zadeklarowane wyjscia i zmiane w drzewie, jak agent."""

    async def __call__(self, spec, polecenie, katalog, emit, **kw):
        for sciezka in (*spec.wyjscia, "zmiana.txt"):   # bez zmiany krok `diff` pada
            plik = Path(katalog) / sciezka
            plik.parent.mkdir(parents=True, exist_ok=True)
            plik.write_text("wynik")
        return await super().__call__(spec, polecenie, katalog, emit, **kw)


def _z_presetem(s, preset) -> dict:
    return {**s.polecenie, "preset": preset}


async def _decyzja(s, krok: str, agent) -> list[dict]:
    from runner import silnik

    zdarzenia: list[dict] = []

    async def emit(zdarzenie: dict) -> None:
        zdarzenia.append(zdarzenie)

    await asyncio.wait_for(
        silnik.wznow_run(
            RUN_ID, krok, "approve", emit, agent, profil=s.profil, dom=s.dom, root=s.root),
        LIMIT_S)
    return zdarzenia


def _suma_kontrolna(plik: Path) -> str:
    return hashlib.sha256(plik.read_bytes()).hexdigest()


@pytest.mark.parametrize("preset", PRESETY)
async def test_plik_workflow_ma_po_runie_w_kazdym_presecie_te_sama_sume_kontrolna(tmp_path, preset):
    s = swiat_runu(tmp_path, [
        K("a", extra=", fanout: 2"), K("b", ("a",), extra=", optional: true")])
    plik = s.repo / ".cockpit" / "workflows" / "w.yaml"
    przed = _suma_kontrolna(plik)

    await uruchom(s, Szpieg(), polecenie=_z_presetem(s, preset))

    assert _suma_kontrolna(plik) == przed
    # kopia w katalogu runu to plik uzytkownika, nie wersja po presecie
    assert _suma_kontrolna(s.katalog_runu / "workflow.yaml") == przed


@pytest.mark.parametrize(("preset", "procesy"), [
    ("szybki", 1), ("standardowy", 3), ("dokladny", 3), (None, 3)],
    ids=[*PRESETY, "polecenie_bez_presetu"])
async def test_liczba_procesow_kroku_zalezy_od_presetu(tmp_path, preset, procesy):
    s = swiat_runu(tmp_path, [K("a", extra=", fanout: 3")])
    agent = Szpieg()
    polecenie = s.polecenie if preset is None else _z_presetem(s, preset)

    await uruchom(s, agent, polecenie=polecenie)

    assert agent.kroki == ["a"] * procesy


@pytest.mark.parametrize(("preset", "maks", "starty"), [
    ("szybki", 3, 2), ("standardowy", 3, 4), ("dokladny", 1, 3), ("dokladny", 2, 5)])
async def test_liczba_ponowien_nieudanego_kroku_zalezy_od_presetu(tmp_path, preset, maks, starty):
    s = swiat_runu(tmp_path, [
        K("a"), K("b", ("a",), extra=f", on_fail: {{retry: a, max: {maks}}}")])
    agent = Szpieg(wyniki={"b": WynikKroku(status="nieudany", powod="pada", kod_wyjscia=1)})

    await uruchom(s, agent, polecenie=_z_presetem(s, preset))

    assert agent.kroki.count("b") == starty


async def test_krok_wylaczony_presetem_jest_pominiety_takze_przy_ponowieniu_petli(tmp_path):
    s = swiat_runu(tmp_path, [
        K("a"), K("o", ("a",), extra=", optional: true"),
        K("b", ("o",), extra=", on_fail: {retry: a, max: 1}")])
    agent = Szpieg(wyniki={"b": WynikKroku(status="nieudany", powod="pada", kod_wyjscia=1)})

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, "szybki"))

    assert agent.kroki == ["a", "b", "a", "b"]
    pominiete = [z for z in zdarzenia if z["kind"] == "step_skipped" and z["step_id"] == "o"]
    assert [z["text"].split(":")[0] for z in pominiete] == [WYLACZONY] * 2


async def test_w_szybkim_nic_za_pominietym_krokiem_nie_rusza_przed_decyzja_czlowieka(tmp_path):
    s = swiat_runu(tmp_path, [
        K("zgoda", extra=", approval: true"), K("o", ("zgoda",), extra=", optional: true"),
        K("b", ("o",))])
    agent = Szpieg()

    przed = await uruchom(s, agent, polecenie=_z_presetem(s, "szybki"))

    jedno(przed, "step_waiting", "zgoda")
    assert agent.wywolania == []

    await _decyzja(s, "zgoda", agent)

    assert agent.kroki == ["zgoda", "b"]


@pytest.mark.parametrize("preset", PRESETY)
async def test_krok_z_zatwierdzeniem_czeka_na_czlowieka_w_kazdym_presecie(tmp_path, preset):
    s = swiat_runu(tmp_path, [
        K("a"), K("zgoda", ("a",), extra=", approval: true, optional: true")])
    agent = Szpieg()

    przed = await uruchom(s, agent, polecenie=_z_presetem(s, preset))
    po = await _decyzja(s, "zgoda", agent)

    jedno(przed, "step_waiting", "zgoda")
    jedno(po, "step_finished", "zgoda")
    assert agent.kroki == ["a", "zgoda"]


async def test_zatwierdzenie_za_kaskada_presetu_czeka_i_po_decyzji_wykonuje_sie_bez_wejscia(
    tmp_path,
):
    s = swiat_runu(
        tmp_path,
        [K("a", extra=", optional: true"), K("b", ("a",)),
         K("c", ("b",), extra=", approval: true")],
        opcje_skilli=ARTEFAKTY,
    )
    agent = Pisarz()

    przed = await uruchom(s, agent, polecenie=_z_presetem(s, "szybki"))
    po = await _decyzja(s, "c", agent)

    assert jedno(przed, "step_skipped", "a")["text"].startswith(f"{WYLACZONY}: ")
    assert jedno(przed, "step_skipped", "b")["text"].startswith("brak_wejscia: ")
    jedno(przed, "step_waiting", "c")
    jedno(po, "step_finished", "c")
    assert "step_failed" not in rodzaje(po)
    assert agent.kroki == ["c"]


async def test_krok_bez_producenta_w_presecie_nie_dostaje_jego_wyniku_ale_zachowuje_inne_wejscia(
    tmp_path,
):
    s = swiat_runu(
        tmp_path,
        [K("a", extra=", optional: true"), K("z"),
         K("c", ("a", "z"), extra=", approval: true")],
        opcje_skilli={
            "a": {"produces": ["a.md"]}, "z": {"produces": ["z.md"]},
            "c": {"consumes": ["a.md", "z.md"]}},
    )
    (s.repo / "a.md").write_text("stary plik z repozytorium")
    agent = Pisarz()

    await uruchom(s, agent, polecenie=_z_presetem(s, "szybki"))
    await _decyzja(s, "c", agent)

    wejscia = agent.spec("c").wejscia
    assert "a.md" not in wejscia
    assert "z.md" in wejscia


def test_kaskada_presetu_nie_zalezy_od_kolejnosci_krokow_w_pliku(tmp_path):
    workflow, rejestr = _graf(tmp_path, list(reversed(LANCUCH)), ARTEFAKTY)

    plan = nastepne(workflow, rejestr, set(), {}, wylaczone=frozenset({"a"}))

    assert {k: p.value for k, p in plan.powody.items()} == {"a": WYLACZONY, "b": "brak_wejscia"}
    assert plan.pominiete_presetem == {"a", "b"}
    assert plan.do_startu == ["d"]


@pytest.mark.parametrize("preset", ["turbo", 3, None], ids=["nieznany", "liczba", "null"])
async def test_preset_spoza_listy_w_poleceniu_konczy_run_bledem_zanim_cokolwiek_powstanie(
    tmp_path, preset,
):
    s = swiat_runu(tmp_path, [K("a")])
    agent = Szpieg()

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, preset))

    assert "preset" in sprawdz_blad_przed_startem(zdarzenia)
    assert agent.wywolania == []
    assert liczba_worktree(s.repo) == 1
    assert not s.katalog_runu.exists()


@pytest.mark.parametrize(("preset", "procesy"), [
    ("szybki", 1), ("standardowy", 3), ("dokladny", 3)], ids=PRESETY)
async def test_krok_z_konsensusem_startuje_w_kazdym_presecie_a_plik_zostaje_bez_zmian(
    tmp_path, preset, procesy,
):
    s = swiat_runu(
        tmp_path, [K("a", extra=", fanout: 3, consensus: 2")],
        opcje_skilli={"a": {"produces": ["a.md"]}})
    plik = s.repo / ".cockpit" / "workflows" / "w.yaml"
    przed = _suma_kontrolna(plik)
    agent = Pisarz()    # zgodne werdykty wariantow

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, preset))

    assert "step_failed" not in rodzaje(zdarzenia)
    assert agent.kroki == ["a"] * procesy
    assert _suma_kontrolna(plik) == przed
    assert _suma_kontrolna(s.katalog_runu / "workflow.yaml") == przed


async def test_w_szybkim_brak_werdyktu_jedynego_wariantu_konczy_krok_porazka(tmp_path):
    s = swiat_runu(
        tmp_path, [K("a", extra=", fanout: 3, consensus: 2")],
        opcje_skilli={"a": {"produces": ["a.md"]}})
    agent = Szpieg()    # nie zapisuje `a.md`

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, "szybki"))

    assert jedno(zdarzenia, "step_failed", "a")["text"].startswith("konsensus 1 niespełniony")
    assert agent.kroki == ["a"]


@pytest.mark.parametrize(("preset", "konsensus"), [
    ("szybki", [1, None]), ("standardowy", [2, None]), ("dokladny", [2, None])], ids=PRESETY)
def test_tylko_szybki_obniza_konsensus_do_jednego_i_nie_dodaje_go_tam_gdzie_go_nie_bylo(
    preset, konsensus,
):
    workflow = _szkic(
        "name: w\nsteps:\n  a: {skill: s, fanout: 3, consensus: 2}\n  b: {skill: s}\n")

    efektywny, _ = _zastosuj(workflow, preset)

    assert [k.consensus for k in efektywny.kroki] == konsensus


async def test_pominiety_presetem_krok_weryfikujacy_jest_w_pokryciu_bramek_pominiety_nie_zielony(
    tmp_path, swiat_pokrycia,
):
    s = swiat_runu(tmp_path, [], tresc=(
        "name: w\nsteps:\n"
        "  testy: {system: check, capability: test, optional: true}\n"
        "  przeglad: {skill: rec}\n"), skille_dodatkowe={"rec": {"role": "reviewer"}})

    zdarzenia = await uruchom(s, Szpieg(), polecenie=_z_presetem(s, "szybki"))

    assert zdarzenia[-1]["kroki_weryfikujace"] == ["testy", "przeglad"]
    for z in zdarzenia:
        pola = {k: v for k, v in z.items() if k not in ("run_id", "kind")}
        odp = await _wyslij_zdarzenie(swiat_pokrycia, z["kind"], **pola)
        assert odp.status_code == 200, odp.text
    assert await _kolumny(swiat_pokrycia.run_id) == (
        2, 1, 1, "czesciowo", {"testy": WYLACZONY})


class PisarzListy(Szpieg):
    """Krok `a` zapisuje liste pozycji w worktree."""

    async def __call__(self, spec, polecenie, katalog, emit, **kw):
        if spec.step_id == "a":
            (Path(katalog) / "plan.json").write_text(json.dumps({"x": ["p1", "p2", "p3"]}))
        return await super().__call__(spec, polecenie, katalog, emit, **kw)


async def test_lista_dla_kroku_pochodzi_od_wczesniejszego_autora_gdy_preset_pominal_recenzenta(
    tmp_path,
):
    s = swiat_runu(
        tmp_path,
        [K("a"), K("b", ("a",), extra=", optional: true"),
         K("c", ("b",), extra=", foreach: 'plan.json#x'")],
        opcje_skilli={
            "a": {"produces": ["plan.json"]},
            "b": {"role": "reviewer", "produces": ["plan.json"]}},
    )
    agent = PisarzListy()

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, "szybki"))

    jedno(zdarzenia, "step_skipped", "b")
    assert "step_failed" not in rodzaje(zdarzenia)
    warianty = [w.spec for w in agent.wywolania if w.spec.step_id == "c"]
    elementy = {v.agent_id: json.loads((s.worktree / v.wejscia[-1]).read_text()) for v in warianty}
    assert elementy == {"a1": "p1", "a2": "p2", "a3": "p3"}


async def test_mutanty_czytaja_zmiany_z_wczesniejszego_diffu_gdy_preset_pominal_pozniejszy(
    tmp_path,
):
    s = swiat_runu(
        tmp_path, [K("autor")], project=projekt_z(mutate_diff=komenda_raportu_json(raport(3))),
        tresc=(
            "name: w\nsteps:\n"
            "  autor: {skill: s_autor}\n"
            "  d1: {system: diff, needs: [autor]}\n"
            "  d2: {system: diff, needs: [d1], optional: true}\n"
            "  m: {system: check, capability: mutate_diff, needs: [d2]}\n"))

    zdarzenia = await uruchom(s, SzpiegZmieniajacyDrzewo(), polecenie=_z_presetem(s, "szybki"))

    jedno(zdarzenia, "step_skipped", "d2")
    jedno(zdarzenia, "step_finished", "m")
    assert (s.katalog_runu / "m" / "dowod-mutate_diff.json").is_file()
    assert not (s.katalog_runu / "d2").exists()


def _lista_od_opcjonalnego(zatwierdzenie: str) -> str:
    return (
        "name: w\nsteps:\n"
        "  a: {skill: planista, optional: true}\n"
        f'  c: {{skill: robotnik, needs: [a], foreach: "plan.json#x"{zatwierdzenie}}}\n')


SKILLE_LISTY = {"planista": {"produces": ("plan.json",)}, "robotnik": {}}


@pytest.mark.parametrize(("zatwierdzenie", "pominiete"), [
    ("", {"a": WYLACZONY, "c": "brak_wejscia"}), (", approval: true", {"a": WYLACZONY})],
    ids=["zwykly", "z_zatwierdzeniem"])
async def test_w_szybkim_krok_z_lista_od_pominietego_autora_wypada_chyba_ze_wymaga_zatwierdzenia(
    tmp_path, zatwierdzenie, pominiete,
):
    s = swiat_runu(
        tmp_path, [], tresc=_lista_od_opcjonalnego(zatwierdzenie),
        skille_dodatkowe={"planista": {"produces": ["plan.json"]}, "robotnik": {}})
    agent = Szpieg()

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, "szybki"))

    assert {z["step_id"]: z["text"].split(":")[0]
            for z in zdarzenia if z["kind"] == "step_skipped"} == pominiete
    # bez listy krok z zatwierdzeniem nie jest pomijany, tylko pada (evidence_required)
    assert [z["step_id"] for z in zdarzenia if z["kind"] == "step_failed"] == (
        ["c"] if zatwierdzenie else [])
    assert agent.wywolania == []


async def test_podsumowanie_szybkiego_nie_liczy_kroku_z_lista_od_pominietego_autora(swiat, wyslane):
    presety = await _podsumowanie(swiat, _lista_od_opcjonalnego(""), SKILLE_LISTY)

    assert (presety["szybki"]["kroki"], presety["szybki"]["foreach"]) == (0, [])


# autor listy wymaga komendy `testy`, ktorej projekt (PROJEKT_YAML) nie ma
SKILLE_LISTY_BEZ_KOMENDY = {
    "planista": {"produces": ("plan.json",), "needs": ("testy",)}, "robotnik": {}}


def _jako_listy(skille: dict) -> dict:
    return {n: {pole: w if isinstance(w, str) else list(w) for pole, w in opcje.items()}
            for n, opcje in skille.items()}


async def test_w_szybkim_krok_z_lista_wypada_gdy_wylaczonemu_autorowi_brak_tez_komendy_projektu(
    tmp_path,
):
    s = swiat_runu(
        tmp_path, [], tresc=_lista_od_opcjonalnego(""), project=PROJEKT_YAML,
        skille_dodatkowe=_jako_listy(SKILLE_LISTY_BEZ_KOMENDY))
    agent = Szpieg()

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, "szybki"))

    assert {z["step_id"]: z["text"].split(":")[0]
            for z in zdarzenia if z["kind"] == "step_skipped"} == {
        "a": WYLACZONY, "c": "brak_wejscia"}
    assert "step_failed" not in rodzaje(zdarzenia)
    assert agent.wywolania == []
    assert not (s.katalog_runu / "c").exists()


async def test_podsumowanie_szybkiego_nie_liczy_kroku_z_lista_gdy_autorowi_brak_tez_komendy(
    swiat, wyslane,
):
    presety = await _podsumowanie(swiat, _lista_od_opcjonalnego(""), SKILLE_LISTY_BEZ_KOMENDY)

    assert (presety["szybki"]["kroki"], presety["szybki"]["foreach"]) == (0, [])


# kontrola: wczesniejszy autor `a` daje te sama liste, wiec pominiecie `b` niczego nie odbiera
LISTA_Z_DWOCH_AUTOROW = (
    "name: w\nsteps:\n"
    "  a: {skill: planista}\n"
    "  b: {skill: poprawiacz, needs: [a], optional: true}\n"
    '  c: {skill: robotnik, needs: [b], foreach: "plan.json#x"}\n')
SKILLE_DWOCH_AUTOROW = {
    "planista": {"produces": ("plan.json",)},
    "poprawiacz": {"produces": ("plan.json",), "needs": ("testy",)},
    "robotnik": {},
}


async def test_w_szybkim_krok_z_lista_rusza_gdy_daje_ja_tez_wczesniejszy_niepominiety_autor(
    tmp_path,
):
    s = swiat_runu(
        tmp_path, [], tresc=LISTA_Z_DWOCH_AUTOROW, project=PROJEKT_YAML,
        skille_dodatkowe=_jako_listy(SKILLE_DWOCH_AUTOROW))
    agent = PisarzListy()

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, "szybki"))

    assert [z["step_id"] for z in zdarzenia if z["kind"] == "step_skipped"] == ["b"]
    assert "step_failed" not in rodzaje(zdarzenia)
    warianty = [w.spec for w in agent.wywolania if w.spec.step_id == "c"]
    elementy = {v.agent_id: json.loads((s.worktree / v.wejscia[-1]).read_text()) for v in warianty}
    assert elementy == {"a1": "p1", "a2": "p2", "a3": "p3"}


async def test_podsumowanie_szybkiego_liczy_krok_z_lista_od_wczesniejszego_niepominietego_autora(
    swiat, wyslane,
):
    presety = await _podsumowanie(swiat, LISTA_Z_DWOCH_AUTOROW, SKILLE_DWOCH_AUTOROW)

    assert (presety["szybki"]["kroki"], presety["szybki"]["foreach"]) == (2, ["c"])


# --- zrodlo `foreach` od pominietego producenta (rework) ------------------------------

LISTA = ", foreach: 'plan.json#x'"


@pytest.mark.parametrize(("zatwierdzenie", "opcje_c", "powody", "startuje"), [
    ("", {}, {"a": "brak_capability"}, ["c"]),
    (", approval: true", {"consumes": ["plan.json"]},
     {"a": "brak_capability", "c": "brak_wejscia"}, [])],
    ids=["zwykly", "zatwierdzenie_ktore_tez_czyta_liste"])
def test_bez_presetu_brak_listy_pomija_krok_tylko_gdy_jest_ona_tez_jego_wymaganym_wejsciem(
    tmp_path, zatwierdzenie, opcje_c, powody, startuje,
):
    workflow, rejestr = _graf(
        tmp_path, [K("a"), K("c", ("a",), extra=LISTA + zatwierdzenie)],
        {"a": {"produces": ["plan.json"], "needs": ["deploy"]}, "c": opcje_c})

    plan = nastepne(workflow, rejestr, set(), {})

    assert {k: p.value for k, p in plan.powody.items()} == powody
    assert plan.do_startu == startuje


def test_krok_z_zatwierdzeniem_nie_wypada_gdy_autorowi_samej_listy_brak_capability(tmp_path):
    workflow, rejestr = _graf(
        tmp_path, [K("a"), K("c", ("a",), extra=LISTA + ", approval: true")],
        {"a": {"produces": ["plan.json"], "needs": ["deploy"]}})

    plan = nastepne(workflow, rejestr, set(), {})

    assert {k: p.value for k, p in plan.powody.items()} == {"a": "brak_capability"}
    assert plan.do_startu == ["c"]


def test_krok_z_lista_od_nieudanego_autora_wypada_z_powodu_nieudanej_zaleznosci(tmp_path):
    workflow, rejestr = _graf(
        tmp_path, [K("a"), K("c", ("a",), extra=LISTA)], {"a": {"produces": ["plan.json"]}})

    plan = nastepne(workflow, rejestr, set(), {"a": StanKroku.NIEUDANY})

    assert plan.powody["c"].value == "zaleznosc_nieudana"
    assert plan.do_startu == []


async def test_krok_bez_listy_pada_dopiero_po_decyzji_czlowieka_a_nic_za_nim_nie_rusza(tmp_path):
    # p (zatwierdzenie) -> a (brak capability) -> c (foreach od a) -> d
    s = swiat_runu(
        tmp_path,
        [K("p", extra=", approval: true"), K("a", ("p",)), K("c", ("a",), extra=LISTA),
         K("d", ("c",))],
        opcje_skilli={"a": {"produces": ["plan.json"], "needs": ["deploy"]}})
    agent = Szpieg()

    przed = await uruchom(s, agent)

    assert agent.wywolania == []
    jedno(przed, "step_waiting", "p")
    assert "c" not in {z["step_id"] for z in przed if z["kind"] == "step_skipped"}
    assert "step_failed" not in rodzaje(przed)

    po = await _decyzja(s, "p", agent)

    assert agent.kroki == ["p"]
    jedno(po, "step_failed", "c")
    jedno(po, "step_skipped", "d")


async def test_krok_za_pominietym_przez_brak_capability_czeka_na_zatwierdzenie(tmp_path):
    # a (zatwierdzenie) -> b (brak capability) -> c
    s = swiat_runu(
        tmp_path,
        [K("a", extra=", approval: true"), K("b", ("a",)), K("c", ("b",))],
        opcje_skilli={"b": {"needs": ["deploy"]}})
    agent = Szpieg()

    przed = await uruchom(s, agent)

    assert agent.wywolania == []
    jedno(przed, "step_waiting", "a")

    await _decyzja(s, "a", agent)

    assert agent.kroki == ["a", "c"]


# --- wznowienie runu ------------------------------------------------------------------

PO_BRAMCE = [
    K("zgoda", extra=", approval: true"), K("duzy", ("zgoda",), extra=", fanout: 3"),
    K("dodatek", ("zgoda",), extra=", optional: true"),
]


async def _run_na_bramce(tmp_path, preset: str, kroki=PO_BRAMCE):
    s = swiat_runu(tmp_path, kroki)
    zdarzenia = await uruchom(s, Szpieg(), polecenie=_z_presetem(s, preset))
    jedno(zdarzenia, "step_waiting", "zgoda")
    return s, s.katalog_runu / "checkpoint.json"


def _popraw_checkpoint(plik: Path, **pola) -> None:
    dane = json.loads(plik.read_text(encoding="utf-8"))
    dane.update(pola)
    plik.write_text(json.dumps(dane), encoding="utf-8")


async def test_wznowiony_run_zachowuje_preset(tmp_path):
    s, checkpoint = await _run_na_bramce(tmp_path, "szybki")
    assert json.loads(checkpoint.read_text())["preset"] == "szybki"
    agent = Szpieg()

    await _decyzja(s, "zgoda", agent)

    # `dodatek` jest pominiety juz przed bramka; `duzy` (fanout 3) dowodzi, ze preset przetrwal
    assert sorted(agent.kroki) == ["duzy", "zgoda"]


async def test_wznowiony_run_dokladny_ma_nadal_podwojona_liczbe_ponowien(tmp_path):
    s, _ = await _run_na_bramce(tmp_path, "dokladny", [
        K("zgoda", extra=", approval: true"), K("r", ("zgoda",)),
        K("b", ("r",), extra=", on_fail: {retry: r, max: 1}")])
    agent = Szpieg(wyniki={"b": WynikKroku(status="nieudany", powod="pada", kod_wyjscia=1)})

    await _decyzja(s, "zgoda", agent)

    assert agent.kroki.count("b") == 3


async def test_checkpoint_sprzed_presetow_wznawia_sie_jako_standardowy(tmp_path):
    s, checkpoint = await _run_na_bramce(tmp_path, "szybki")
    dane = json.loads(checkpoint.read_text())
    del dane["preset"]
    checkpoint.write_text(json.dumps(dane), encoding="utf-8")
    agent = Szpieg()

    await _decyzja(s, "zgoda", agent)

    # `dodatek` zostaje pominiety, bo tak zapisal go checkpoint sprzed bramki
    assert sorted(agent.kroki) == ["duzy", "duzy", "duzy", "zgoda"]


def _bez_startu_i_bez_zapisu(zdarzenia, agent, checkpoint: Path, przed: bytes) -> None:
    assert rodzaje(zdarzenia) == ["step_failed", "run_finished"]
    assert agent.wywolania == []
    assert checkpoint.read_bytes() == przed


@pytest.mark.parametrize("preset", ["turbo", 3, None], ids=["nieznany", "liczba", "null"])
async def test_nieznany_preset_w_checkpoincie_konczy_wznowienie_bledem_bez_zuzycia_decyzji(
    tmp_path, preset,
):
    s, checkpoint = await _run_na_bramce(tmp_path, "szybki")
    _popraw_checkpoint(checkpoint, preset=preset)
    przed = checkpoint.read_bytes()
    agent = Szpieg()

    zdarzenia = await _decyzja(s, "zgoda", agent)

    _bez_startu_i_bez_zapisu(zdarzenia, agent, checkpoint, przed)
    assert "preset" in zdarzenia[-1]["text"]


def _popraw_kopie_workflow(s, stare: str, nowe: str) -> None:
    kopia = s.katalog_runu / "workflow.yaml"
    tresc = kopia.read_text()
    assert stare in tresc
    kopia.write_text(tresc.replace(stare, nowe))


async def test_wznowienie_waliduje_workflow_po_nalozeniu_presetu_a_nie_przed(tmp_path):
    s, _ = await _run_na_bramce(tmp_path, "szybki")
    # bez presetu `consensus_ponad_fanout`; po nalozeniu szybkiego workflow jest poprawny
    _popraw_kopie_workflow(s, "fanout: 3", "fanout: 1, consensus: 2")
    agent = Szpieg()

    await _decyzja(s, "zgoda", agent)

    assert sorted(agent.kroki) == ["duzy", "zgoda"]


async def test_wznowienie_z_blednym_workflow_nie_zuzywa_decyzji(tmp_path):
    s, checkpoint = await _run_na_bramce(tmp_path, "szybki")
    _popraw_kopie_workflow(s, "fanout: 3", "fanout: 3, capability: test")
    przed = checkpoint.read_bytes()
    agent = Szpieg()

    zdarzenia = await _decyzja(s, "zgoda", agent)

    _bez_startu_i_bez_zapisu(zdarzenia, agent, checkpoint, przed)
    assert "capability_bez_check" in zdarzenia[-1]["text"]


async def test_nieudane_wznowienie_bramki_w_szybkim_zamyka_dokladnie_ten_wiersz_ktory_czekal(
    tmp_path,
):
    s = swiat_runu(tmp_path, [K("zgoda", extra=", approval: true, fanout: 3")])
    przed = await uruchom(s, Szpieg(), polecenie=_z_presetem(s, "szybki"))
    czekajacy = jedno(przed, "step_waiting", "zgoda")   # jeden wariant, nie trzy
    _popraw_kopie_workflow(s, "fanout: 3", "fanout: 3, capability: test")

    po = await _decyzja(s, "zgoda", Szpieg())

    assert jedno(po, "step_failed", "zgoda")["agent_id"] == czekajacy["agent_id"]


# --- start runu w kokpicie ------------------------------------------------------------

PROJEKT_YAML = "stack: [python]\ncapabilities:\n  test: pytest -q\n"


def _projekt_z_workflow(swiat, tresc: str, skille: dict[str, dict]) -> None:
    for nazwa, opcje in skille.items():
        _skill(swiat.korzen, PODKATALOG, nazwa, **opcje)
    _zapisz_wf_na_dysku(swiat, "w", tresc)
    (swiat.korzen / ".cockpit" / "project.yaml").write_text(PROJEKT_YAML, encoding="utf-8")


PROSTY = "name: w\nsteps:\n  a: {skill: s}\n"


async def _start_z_trasy_workflow(klient, projekt, preset):
    parametry = {"project": projekt} if preset is None else {"project": projekt, "preset": preset}
    return await klient.post("/api/workflows/w/run", params=parametry)


async def _start_z_trasy_runow(klient, projekt, preset):
    cialo = {"workflow": "w", "project_id": projekt}
    if preset is not None:
        cialo["preset"] = preset
    return await klient.post("/api/runs", json=cialo)


STARTY = pytest.mark.parametrize(
    "start", [_start_z_trasy_workflow, _start_z_trasy_runow], ids=["z_workflow", "z_runow"])


@STARTY
@pytest.mark.parametrize(("preset", "zapisany"), [
    ("szybki", "szybki"), ("dokladny", "dokladny"), (None, "standardowy")],
    ids=["szybki", "dokladny", "bez_wyboru"])
async def test_wybrany_preset_jest_zapisany_przy_runie_i_idzie_do_runnera(
    swiat, wyslane, start, preset, zapisany,
):
    _projekt_z_workflow(swiat, PROSTY, {"s": {}})
    klient = await _klient_z_katalogiem(swiat)

    odp = await start(klient, swiat.projekt_a, preset)

    assert odp.status_code == 200, odp.text
    (run,) = await _runy(swiat)
    assert run.preset == zapisany
    ((_, polecenie),) = wyslane
    assert polecenie["preset"] == zapisany


@STARTY
async def test_preset_spoza_listy_nie_tworzy_runu(swiat, wyslane, start):
    _projekt_z_workflow(swiat, PROSTY, {"s": {}})
    klient = await _klient_z_katalogiem(swiat)

    odp = await start(klient, swiat.projekt_a, "turbo")

    assert odp.status_code == 422, odp.text
    assert await _runy(swiat) == []
    assert wyslane == []


async def test_preset_bez_projektu_jest_odrzucony_zamiast_po_cichu_zgubiony(swiat, wyslane):
    klient = await _klient_z_katalogiem(swiat)

    odp = await klient.post("/api/runs", json={"preset": "szybki"})

    assert odp.status_code == 422, odp.text
    assert await _runy(swiat) == []
    assert wyslane == []


@pytest.mark.parametrize(("preset", "kod", "liczba_runow"), [
    ("szybki", 200, 1), ("standardowy", 422, 0)])
async def test_start_z_workflow_waliduje_workflow_po_nalozeniu_presetu(
    swiat, wyslane, preset, kod, liczba_runow,
):
    # bez presetu `consensus_ponad_fanout`; po nalozeniu szybkiego workflow jest poprawny
    _projekt_z_workflow(
        swiat, "name: w\nsteps:\n  a: {skill: s, consensus: 2}\n",
        {"s": {"produces": ("a.md",)}})
    klient = await _klient_z_katalogiem(swiat)

    odp = await _start_z_trasy_workflow(klient, swiat.projekt_a, preset)

    assert odp.status_code == kod, odp.text
    assert len(await _runy(swiat)) == liczba_runow
    assert len(wyslane) == liczba_runow


# --- podsumowanie przed startem -------------------------------------------------------

PELNY = """name: w
steps:
  plan: {skill: planista, fanout: 3}
  dodatek: {skill: dodatkowy, needs: [plan], optional: true}
  po_dodatku: {skill: czytelnik, needs: [dodatek]}
  zmiana: {system: diff, needs: [plan]}
  wdrozenie: {system: check, capability: deploy, needs: [plan]}
"""
PELNY_SKILLE = {
    "planista": {"produces": ("plan.md",)},
    "dodatkowy": {"consumes": ("plan.md",), "produces": ("raport.md",)},
    "czytelnik": {"consumes": ("raport.md",)},
}
# kroki, ktore rusza w pierwszym przebiegu, i procesy agentow (krok `diff` nie ma agenta)
PELNY_LICZBY = {"szybki": (2, 1), "standardowy": (4, 5), "dokladny": (4, 5)}


async def _podsumowanie(swiat, tresc: str, skille: dict) -> dict[str, dict]:
    _projekt_z_workflow(swiat, tresc, skille)
    klient = await _klient_z_katalogiem(swiat)
    odp = await klient.get("/api/workflows/w/presets", params={"project": swiat.projekt_a})
    assert odp.status_code == 200, odp.text
    assert [p["preset"] for p in odp.json()["presety"]] == PRESETY
    return {p["preset"]: p for p in odp.json()["presety"]}


async def test_podsumowanie_przed_startem_podaje_dla_kazdego_presetu_liczbe_krokow_i_procesow(
    swiat, wyslane,
):
    presety = await _podsumowanie(swiat, PELNY, PELNY_SKILLE)

    assert {n: (p["kroki"], p["procesy"]) for n, p in presety.items()} == PELNY_LICZBY
    assert [p["foreach"] for p in presety.values()] == [[], [], []]
    assert await _runy(swiat) == []
    assert wyslane == []


@pytest.mark.parametrize("preset", PRESETY)
async def test_liczby_z_podsumowania_sa_takie_jak_w_prawdziwym_przebiegu_silnika(tmp_path, preset):
    # te same liczby, ktorych oczekuje test podsumowania, sprawdzone na silniku
    katalog = tmp_path / "silnik"
    katalog.mkdir()
    s = swiat_runu(
        katalog, [], tresc=PELNY, project=PROJEKT_YAML,
        skille_dodatkowe={
            nazwa: {pole: list(w) for pole, w in opcje.items()}
            for nazwa, opcje in PELNY_SKILLE.items()})
    agent = Pisarz()

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, preset))

    kroki = {z["step_id"] for z in zdarzenia if z["kind"] == "step_started"}
    assert "step_failed" not in rodzaje(zdarzenia)
    assert (len(kroki), len(agent.wywolania)) == PELNY_LICZBY[preset]


async def test_liczba_procesow_kroku_z_lista_nie_jest_zgadywana_przed_startem(swiat, wyslane):
    presety = await _podsumowanie(swiat, (
        "name: w\nsteps:\n"
        "  plan: {skill: planista}\n"
        '  pozycje: {skill: robotnik, needs: [plan], foreach: "plan.md#pozycje"}\n'
        '  extra: {skill: robotnik, needs: [plan], foreach: "plan.md#pozycje", optional: true}\n'
    ), {"planista": {"produces": ("plan.md",)}, "robotnik": {"consumes": ("plan.md",)}})

    assert {n: (p["kroki"], p["procesy"], p["foreach"]) for n, p in presety.items()} == {
        "szybki": (2, 1, ["pozycje"]),
        "standardowy": (3, 1, ["pozycje", "extra"]),
        "dokladny": (3, 1, ["pozycje", "extra"]),
    }


@pytest.mark.parametrize("zatwierdzenie", ["", ", approval: true"], ids=["zwykly", "zatwierdzenie"])
async def test_przed_startem_szybki_ostrzega_ktorego_wejscia_zabraknie(
    swiat, wyslane, zatwierdzenie,
):
    presety = await _podsumowanie(swiat, (
        "name: w\nsteps:\n"
        "  dodatek: {skill: dodatkowy, optional: true}\n"
        f"  odbiorca: {{skill: czytelnik, needs: [dodatek]{zatwierdzenie}}}\n"
    ), {"dodatkowy": {"produces": ("raport.md",)}, "czytelnik": {"consumes": ("raport.md",)}})

    assert any("raport.md" in o for o in presety["szybki"]["ostrzezenia"])
    assert presety["standardowy"]["ostrzezenia"] == []
    assert presety["dokladny"]["ostrzezenia"] == []


@pytest.mark.parametrize("tresc", [
    "  dodatek: {skill: dodatkowy, optional: true}\n"
    "  odbiorca: {skill: czytelnik, needs: [dodatek], optional: true}\n",
    "  dodatek: {skill: dodatkowy, optional: true}\n"
    "  zwykly: {skill: dodatkowy}\n"
    "  odbiorca: {skill: czytelnik, needs: [dodatek, zwykly]}\n",
], ids=["odbiorca_tez_opcjonalny", "jest_drugi_producent"])
async def test_przed_startem_nie_ma_ostrzezenia_gdy_nikomu_nie_zabraknie_wejscia(
    swiat, wyslane, tresc,
):
    presety = await _podsumowanie(
        swiat, "name: w\nsteps:\n" + tresc,
        {"dodatkowy": {"produces": ("raport.md",)}, "czytelnik": {"consumes": ("raport.md",)}})

    assert presety["szybki"]["ostrzezenia"] == []


async def test_przed_startem_szybki_ostrzega_gdy_zabraknie_listy_dla_kroku_foreach(swiat, wyslane):
    presety = await _podsumowanie(swiat, (
        "name: w\nsteps:\n"
        "  plan: {skill: planista, optional: true}\n"
        '  pozycje: {skill: robotnik, needs: [plan], foreach: "plan.md#pozycje"}\n'
    ), {"planista": {"produces": ("plan.md",)}, "robotnik": {}})

    assert any("plan.md" in o for o in presety["szybki"]["ostrzezenia"])
    assert presety["standardowy"]["ostrzezenia"] == []


# --- podsumowanie kontra prawdziwy silnik (rework) -------------------------------------


async def _liczby_i_przebieg(
    swiat, tmp_path, tresc: str, skille: dict, preset: str, agent=None, *,
    stary_plan: str | None = None, decyzja: str | tuple[str, ...] | None = None,
    dziennik: list | None = None, projekt: str = PROJEKT_YAML,
):
    """Ten sam workflow i skille: `/presets` i prawdziwy silnik z ta sama lista capabilities.

    `stary_plan` to `plan.json` zacommitowany przed runem, `decyzja` to krok (albo kroki po kolei),
    ktory czlowiek zatwierdza, gdy run na nim stanie, `dziennik` zbiera zdarzenia silnika."""
    podsumowanie = (await _podsumowanie(swiat, tresc, skille))[preset]
    katalog = tmp_path / "silnik"
    katalog.mkdir()
    s = swiat_runu(
        katalog, [], tresc=tresc, project=projekt, skille_dodatkowe=_jako_listy(skille))
    assert not (s.repo / "plan.json").exists()    # bez starego pliku listy w repozytorium
    if stary_plan is not None:
        _zacommituj(s, "plan.json", stary_plan)
    agent = agent or Pisarz()
    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, preset))
    ostatni_przebieg = zdarzenia
    for krok in (decyzja,) if isinstance(decyzja, str) else decyzja or ():
        assert krok in _kroki_z(ostatni_przebieg, "step_waiting")    # wiersz na kazdy wariant
        ostatni_przebieg = await _decyzja(s, krok, agent)
        zdarzenia = zdarzenia + ostatni_przebieg
    if dziennik is not None:
        dziennik += zdarzenia

    def kroki(rodzaj: str) -> set[str]:
        return {z["step_id"] for z in zdarzenia if z["kind"] == rodzaj}

    return podsumowanie, agent, kroki


def _liczby(podsumowanie: dict) -> tuple:
    return podsumowanie["kroki"], podsumowanie["procesy"], podsumowanie["foreach"]


def _ostrzega_o_bledzie(podsumowanie: dict, krok: str) -> bool:
    """Ostrzezenie o bledzie kroku bez listy; starszy plik z repozytorium go juz nie ratuje."""
    return any(
        f"krok {krok}:" in o and "plan.json" in o and "błędem" in o and "starszy plik" not in o
        for o in podsumowanie["ostrzezenia"])


# a (brak capability, daje plan.json) -> c (samo foreach) -> d
LISTA_BEZ_CAPABILITY = (
    "name: w\nsteps:\n"
    "  a: {skill: planista}\n"
    '  c: {skill: robotnik, needs: [a], foreach: "plan.json#x"}\n'
    "  d: {skill: robotnik, needs: [c], fanout: 3}\n")


@pytest.mark.parametrize("preset", ["standardowy", "dokladny"])
async def test_liczby_sa_zgodne_z_silnikiem_gdy_autorowi_listy_brak_capability(
    swiat, wyslane, tmp_path, preset,
):
    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, LISTA_BEZ_CAPABILITY,
        {"planista": {"produces": ("plan.json",), "needs": ("deploy",)}, "robotnik": {}}, preset)

    assert kroki("step_skipped") == {"a", "d"}
    assert kroki("step_failed") == {"c"}
    assert agent.kroki == []
    assert _liczby(podsumowanie) == (len(kroki("step_started")), len(agent.wywolania), [])
    assert _liczby(podsumowanie) == (0, 0, [])
    assert _ostrzega_o_bledzie(podsumowanie, "c")


@pytest.mark.parametrize("preset", ["standardowy", "szybki"])
async def test_bez_decyzji_czlowieka_nie_rusza_krok_za_zatwierdzeniem_ktoremu_brak_listy(
    swiat, wyslane, tmp_path, preset,
):
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: planista}\n"
        '  c: {skill: robotnik, needs: [a], foreach: "plan.json#x", approval: true}\n'
        "  d: {skill: robotnik, needs: [c]}\n")

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc,
        {"planista": {"produces": ("plan.json",), "needs": ("deploy",)}, "robotnik": {}}, preset)

    assert agent.kroki == []
    assert kroki("step_failed") == {"c"}
    assert kroki("step_skipped") == {"a", "d"}
    assert _liczby(podsumowanie) == (len(kroki("step_started")), len(agent.wywolania), [])
    assert _liczby(podsumowanie) == (0, 0, [])
    assert _ostrzega_o_bledzie(podsumowanie, "c")


# --- zatwierdzenie pominiete albo obok kroku, ktoremu brak listy -----------------------

SKILLE_UKLADOW = {
    "planista": {"produces": ("plan.json",), "needs": ("deploy",)},
    "bez_komendy": {"needs": ("deploy",)},
    "zbieracz": {"produces": ("x.md",), "needs": ("deploy",)},
    "planista_z_x": {"consumes": ("x.md",), "produces": ("plan.json",)},
    "robotnik": {},
}
# uklad: (kroki, pominiete, krok bez listy; None = krok stoi za pominietym zatwierdzeniem)
UKLADY = {
    # a (zatwierdzenie, brak capability, daje liste) -> c (foreach) -> d
    "zatwierdzenie_bez_capability_samo_daje_liste": (
        "  a: {skill: planista, approval: true}\n"
        '  c: {skill: robotnik, needs: [a], foreach: "plan.json#x"}\n'
        "  d: {skill: robotnik, needs: [c], fanout: 3}\n",
        {"a", "c", "d"}, None),
    # g (zatwierdzenie, brak capability) -> a (brak capability) -> m (foreach) -> d
    "zatwierdzenie_bez_capability_przed_autorem_listy": (
        "  g: {skill: bez_komendy, approval: true}\n"
        "  a: {skill: planista, needs: [g]}\n"
        '  m: {skill: robotnik, needs: [a], foreach: "plan.json#x"}\n'
        "  d: {skill: robotnik, needs: [m], fanout: 3}\n",
        {"g", "a", "m", "d"}, None),
    # a -> m (foreach) -> d <- g (zatwierdzenie, brak capability)
    "zatwierdzenie_bez_capability_w_rownoleglej_galezi": (
        "  a: {skill: planista}\n"
        '  m: {skill: robotnik, needs: [a], foreach: "plan.json#x"}\n'
        "  g: {skill: bez_komendy, approval: true}\n"
        "  d: {skill: robotnik, needs: [m, g], fanout: 3}\n",
        {"a", "g", "d"}, "m"),
    # x (brak capability) -> a (zatwierdzenie, czyta x.md, daje liste) -> c (foreach) -> d
    "zatwierdzenie_bez_wejscia_samo_daje_liste": (
        "  x: {skill: zbieracz}\n"
        "  a: {skill: planista_z_x, needs: [x], approval: true}\n"
        '  c: {skill: robotnik, needs: [a], foreach: "plan.json#x"}\n'
        "  d: {skill: robotnik, needs: [c], fanout: 3}\n",
        {"x", "a", "c", "d"}, None),
}


@pytest.mark.parametrize("uklad", UKLADY)
@pytest.mark.parametrize("preset", ["standardowy", "szybki"])
async def test_nic_za_pominietym_zatwierdzeniem_nie_rusza_gdy_brak_tez_listy(
    swiat, wyslane, tmp_path, preset, uklad,
):
    kroki_ukladu, pominiete, bez_listy = UKLADY[uklad]

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, "name: w\nsteps:\n" + kroki_ukladu, SKILLE_UKLADOW, preset)

    assert agent.kroki == []
    assert kroki("step_skipped") == pominiete
    assert kroki("step_failed") == ({bez_listy} if bez_listy else set())
    assert _liczby(podsumowanie) == (len(kroki("step_started")), len(agent.wywolania), [])
    assert _liczby(podsumowanie) == (0, 0, [])
    if bez_listy:
        assert _ostrzega_o_bledzie(podsumowanie, bez_listy)
    else:
        assert not any("błędem" in o for o in podsumowanie["ostrzezenia"])


# --- zatwierdzenie dalej w grafie niz krok, ktoremu brak listy -------------------------

# a (daje plan.json) -> m (samo foreach, daje q.md) -> [p ->] c (zatwierdzenie) -> d
SKILLE_ZA_LISTA = {
    "planista": {"produces": ("plan.json",), "needs": ("deploy",)},
    "autor_q": {"produces": ("q.md",)},
    "posrednik": {"consumes": ("q.md",), "produces": ("r.md",)},
    "bramka_q": {"consumes": ("q.md",)},
    "bramka_r": {"consumes": ("r.md",)},
    "robotnik": {},
}
POCZATEK_ZA_LISTA = (
    "name: w\nsteps:\n"
    "  a: {skill: planista}\n"
    '  m: {skill: autor_q, needs: [a], foreach: "plan.json#x"}\n')
ZA_LISTA = {
    "zatwierdzenie_zaraz_za_krokiem": (
        POCZATEK_ZA_LISTA
        + "  c: {skill: bramka_q, needs: [m], approval: true}\n"
        + "  d: {skill: robotnik, needs: [c]}\n",
        {"a", "c", "d"}),
    "zatwierdzenie_za_krokiem_posrednim": (
        POCZATEK_ZA_LISTA
        + "  p: {skill: posrednik, needs: [m]}\n"
        + "  c: {skill: bramka_r, needs: [p], approval: true}\n"
        + "  d: {skill: robotnik, needs: [c]}\n",
        {"a", "p", "c", "d"}),
}


@pytest.mark.parametrize("graf", ZA_LISTA)
@pytest.mark.parametrize("preset", ["standardowy", "szybki"])
async def test_bez_decyzji_czlowieka_nic_nie_rusza_gdy_brak_listy_zatrzymuje_krok_przed_bramka(
    swiat, wyslane, tmp_path, preset, graf,
):
    tresc, pominiete = ZA_LISTA[graf]
    assert not (swiat.korzen / "plan.json").exists()

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, SKILLE_ZA_LISTA, preset)

    assert agent.kroki == []
    assert kroki("step_failed") == {"m"}
    assert kroki("step_skipped") == pominiete
    assert _liczby(podsumowanie) == (len(kroki("step_started")), len(agent.wywolania), [])
    assert _liczby(podsumowanie) == (0, 0, [])
    assert any("krok m" in o and "plan.json" in o and "błędem" in o
               for o in podsumowanie["ostrzezenia"])


async def test_lista_utracona_przez_preset_pomija_krok_takze_gdy_dalej_jest_zatwierdzenie(
    tmp_path,
):
    tresc = ZA_LISTA["zatwierdzenie_zaraz_za_krokiem"][0].replace(
        "{skill: planista}", "{skill: planista, optional: true}")
    skille = {**SKILLE_ZA_LISTA, "planista": {"produces": ("plan.json",)}}
    s = swiat_runu(tmp_path, [], tresc=tresc, skille_dodatkowe=_jako_listy(skille))
    agent = Pisarz()

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, "szybki"))

    assert [z["step_id"] for z in zdarzenia if z["kind"] == "step_skipped"] == ["a", "m"]
    jedno(zdarzenia, "step_waiting", "c")
    assert "step_failed" not in rodzaje(zdarzenia)
    assert agent.wywolania == []


async def test_krok_ktory_stracil_wejscie_przez_preset_wypada_nim_takze_gdy_zginela_tez_lista(
    tmp_path,
):
    # o (opcjonalny, x.md) i a (brak capability, plan.json) -> m -> c (zatwierdzenie) -> d
    tresc = (
        "name: w\nsteps:\n"
        "  o: {skill: autor_x, optional: true}\n"
        "  a: {skill: planista}\n"
        '  m: {skill: autor_q, needs: [o, a], foreach: "plan.json#x"}\n'
        "  c: {skill: bramka_q, needs: [m], approval: true}\n"
        "  d: {skill: robotnik, needs: [c]}\n")
    skille = {
        **SKILLE_ZA_LISTA,
        "autor_x": {"produces": ("x.md",)},
        "autor_q": {"consumes": ("x.md",), "produces": ("q.md",)},
    }
    s = swiat_runu(
        tmp_path, [], tresc=tresc, project=PROJEKT_YAML, skille_dodatkowe=_jako_listy(skille))
    assert not (s.repo / "plan.json").exists()
    agent = Pisarz()

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, "szybki"))

    assert agent.wywolania == []
    assert {z["step_id"] for z in zdarzenia if z["kind"] == "step_skipped"} == {"o", "a", "m"}
    jedno(zdarzenia, "step_waiting", "c")
    assert "step_failed" not in rodzaje(zdarzenia)


@pytest.mark.parametrize(("opcje_a", "opcje_m", "stany", "powod"), [
    ({"needs": ["deploy"]}, {"consumes": ["plan.json"]}, {}, "brak_wejscia"),
    ({}, {}, {"a": StanKroku.NIEUDANY}, "zaleznosc_nieudana"),
    ({"needs": ["deploy"]}, {"needs": ["deploy"]}, {}, "brak_capability"),
], ids=["lista_jest_tez_wymaganym_wejsciem", "nieudany_przodek", "brak_wlasnej_capability"])
def test_zatwierdzenie_dalej_w_grafie_nie_znosi_innych_powodow_pominiecia_kroku_z_lista(
    tmp_path, opcje_a, opcje_m, stany, powod,
):
    workflow, rejestr = _graf(
        tmp_path,
        [K("a"), K("m", ("a",), extra=LISTA), K("c", ("m",), extra=", approval: true")],
        {"a": {"produces": ["plan.json"], **opcje_a}, "m": opcje_m})

    plan = nastepne(workflow, rejestr, set(), stany)

    assert plan.powody["m"].value == powod


# --- artefakt recenzenta w jednym wariancie --------------------------------------------


class PisarzRecenzji(Szpieg):
    """Recenzent oddaje artefakt tam, gdzie zapisuje go runner dla roli bez zapisu: w katalogu
    runu pod id kroku, nie w worktree."""

    async def __call__(self, spec, polecenie, katalog, emit, *, katalog_runu=None, **kw):
        if spec.step_id == "r":
            plik = Path(katalog_runu) / "r" / "review.md"
            plik.parent.mkdir(parents=True, exist_ok=True)
            plik.write_text("TAK\n\nuwagi recenzenta\n", encoding="utf-8")
        return await super().__call__(
            spec, polecenie, katalog, emit, katalog_runu=katalog_runu, **kw)


@pytest.mark.parametrize("konsensus", [", consensus: 2", ""], ids=["z_consensus", "bez_consensus"])
async def test_w_szybkim_konsument_dostaje_plik_zapisany_przez_jedynego_recenzenta(
    tmp_path, konsensus,
):
    s = swiat_runu(
        tmp_path,
        [K("r", extra=f", fanout: 3{konsensus}"), K("s", ("r",))],
        opcje_skilli={
            "r": {"role": "reviewer", "produces": ["review.md"]},
            "s": {"consumes": ["review.md"]}})
    agent = PisarzRecenzji()

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, "szybki"))

    assert "step_failed" not in rodzaje(zdarzenia)
    (wejscie,) = agent.spec("s").wejscia
    plik = s.worktree / wejscie    # sciezka bezwzgledna przechodzi przez `/` bez zmian
    assert plik.is_file(), wejscie
    assert plik.read_text(encoding="utf-8") == "TAK\n\nuwagi recenzenta\n"


# --- blizszy producent pominiety z powodu innego niz preset ----------------------------


class PisarzPlanu(Szpieg):
    """Autor `a` zapisuje swoj plan w worktree."""

    async def __call__(self, spec, polecenie, katalog, emit, **kw):
        if spec.step_id == "a":
            (Path(katalog) / "plan.md").write_text("plan autora", encoding="utf-8")
        return await super().__call__(spec, polecenie, katalog, emit, **kw)


def _za_pominietym_producentem(
    tmp_path, rola: str, plan: str, s_extra: str = "", s_opcje=None, s_needs=("r",),
):
    """x (brak capability, x.md) i a (autor, `plan`) -> r (bez zapisu, czyta x.md, tez `plan`) -> s."""
    return swiat_runu(
        tmp_path,
        [K("x"), K("a"), K("r", ("a", "x")), K("s", s_needs, extra=s_extra)],
        opcje_skilli={
            "x": {"produces": ["x.md"], "needs": ["deploy"]},
            "a": {"role": "author", "produces": [plan]},
            "r": {"role": rola, "consumes": ["x.md"], "produces": [plan]},
            "s": s_opcje or {}})


@pytest.mark.parametrize("preset", ["standardowy", "szybki"])
@pytest.mark.parametrize("rola", ["reviewer", "gatherer"])
async def test_konsument_dostaje_plik_autora_gdy_blizszy_producent_bez_zapisu_wypadl(
    tmp_path, rola, preset,
):
    s = _za_pominietym_producentem(
        tmp_path, rola, "plan.md", s_opcje={"consumes": ["plan.md"]})
    agent = PisarzPlanu()

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, preset))

    jedno(zdarzenia, "step_skipped", "r")
    assert "step_failed" not in rodzaje(zdarzenia)
    (wejscie,) = agent.spec("s").wejscia
    plik = s.worktree / wejscie
    assert plik.is_file(), wejscie
    assert plik.read_text(encoding="utf-8") == "plan autora"


@pytest.mark.parametrize("preset", ["standardowy", "szybki"])
@pytest.mark.parametrize("rola", ["reviewer", "gatherer"])
async def test_krok_po_liscie_rusza_na_liscie_autora_gdy_blizszy_producent_bez_zapisu_wypadl(
    tmp_path, rola, preset,
):
    # `a` w needs, zeby `s` czekal na liste; `r` pierwszy, zeby szukanie trafialo najpierw na niego
    s = _za_pominietym_producentem(
        tmp_path, rola, "plan.json", s_extra=LISTA, s_needs=("r", "a"))
    agent = PisarzListy()

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, preset))

    jedno(zdarzenia, "step_skipped", "r")
    assert "step_failed" not in rodzaje(zdarzenia)
    warianty = [w.spec for w in agent.wywolania if w.spec.step_id == "s"]
    elementy = {v.agent_id: json.loads((s.worktree / v.wejscia[-1]).read_text()) for v in warianty}
    assert elementy == {"a1": "p1", "a2": "p2", "a3": "p3"}


async def test_krok_po_liscie_bez_zadnego_dzialajacego_autora_konczy_sie_bledem_braku_listy(
    tmp_path,
):
    s = swiat_runu(
        tmp_path, [K("a"), K("c", ("a",), extra=LISTA)],
        opcje_skilli={"a": {"produces": ["plan.json"], "needs": ["deploy"]}})
    agent = Szpieg()

    zdarzenia = await uruchom(s, agent)

    tekst = jedno(zdarzenia, "step_failed", "c")["text"]
    assert tekst.startswith("foreach plan.json#x: ") and "pominięt" in tekst, tekst
    assert agent.wywolania == []


async def test_liczby_nie_licza_kroku_z_zatwierdzeniem_ktory_padnie_bez_listy_ani_potomkow(
    swiat, wyslane, tmp_path,
):
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: planista, optional: true}\n"
        '  c: {skill: robotnik, needs: [a], foreach: "plan.json#x", approval: true}\n'
        "  d: {skill: robotnik, needs: [c], fanout: 3}\n")

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, SKILLE_LISTY, "szybki")

    # bez listy silnik konczy `c` bledem przed bramka, bez step_started i bez agenta
    assert kroki("step_failed") == {"c"}
    assert kroki("step_skipped") == {"a", "d"}
    assert _liczby(podsumowanie) == (len(kroki("step_started")), len(agent.wywolania), [])
    assert _liczby(podsumowanie) == (0, 0, [])
    assert any("plan.json" in o and "błędem" in o for o in podsumowanie["ostrzezenia"])


# a (opcjonalny, daje a.md) -> b (czyta a.md, daje plan.json) -> c (foreach) -> d
LANCUCH_DO_LISTY = (
    "name: w\nsteps:\n"
    "  a: {skill: planista, optional: true}\n"
    "  b: {skill: poprawiacz, needs: [a]}\n"
    '  c: {skill: robotnik, needs: [b], foreach: "plan.json#x"}\n'
    "  d: {skill: robotnik, needs: [c], fanout: 3}\n")


@pytest.mark.parametrize("bez_capability", ["planista", "poprawiacz"])
async def test_liczby_sa_zgodne_z_silnikiem_gdy_lista_ginie_przez_lancuch_i_brak_capability(
    swiat, wyslane, tmp_path, bez_capability,
):
    skille = {
        "planista": {"produces": ("a.md",)},
        "poprawiacz": {"consumes": ("a.md",), "produces": ("plan.json",)},
        "robotnik": {},
    }
    skille[bez_capability]["needs"] = ("deploy",)

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, LANCUCH_DO_LISTY, skille, "szybki")

    assert kroki("step_skipped") == {"a", "b", "d"}
    assert kroki("step_failed") == {"c"}
    assert agent.kroki == []
    assert _liczby(podsumowanie) == (len(kroki("step_started")), len(agent.wywolania), [])
    assert _liczby(podsumowanie) == (0, 0, [])
    assert _ostrzega_o_bledzie(podsumowanie, "c")


CEL_OPCJONALNY = (
    "  szkicownik: {skill: s, optional: true}\n"
    "  kontroler: {skill: s, needs: [szkicownik], on_fail: {retry: szkicownik, max: 1}}\n")
CEL_W_KASKADZIE = (
    "  dostawca: {skill: dodatkowy, optional: true}\n"
    "  szkicownik: {skill: czytelnik, needs: [dostawca]}\n"
    "  kontroler: {skill: s, needs: [szkicownik], on_fail: {retry: szkicownik, max: 1}}\n")
SKILLE_CELU = {
    "s": {}, "dodatkowy": {"produces": ("raport.md",)}, "czytelnik": {"consumes": ("raport.md",)}}


def _o_ponowieniu(preset: dict) -> list[str]:
    return [o for o in preset["ostrzezenia"] if "kontroler" in o and "szkicownik" in o]


@pytest.mark.parametrize("kroki", [CEL_OPCJONALNY, CEL_W_KASKADZIE], ids=["wylaczony", "kaskada"])
async def test_przed_startem_ostrzega_ze_cel_ponowienia_wypada_w_presecie(swiat, wyslane, kroki):
    presety = await _podsumowanie(swiat, "name: w\nsteps:\n" + kroki, SKILLE_CELU)

    assert _o_ponowieniu(presety["szybki"])
    assert not _o_ponowieniu(presety["standardowy"])
    assert not _o_ponowieniu(presety["dokladny"])


async def test_przed_startem_nie_ostrzega_o_ponowieniu_kroku_ktory_sam_wypada(swiat, wyslane):
    kroki = CEL_OPCJONALNY.replace("needs: [szkicownik],", "needs: [szkicownik], optional: true,")

    presety = await _podsumowanie(swiat, "name: w\nsteps:\n" + kroki, SKILLE_CELU)

    assert not _o_ponowieniu(presety["szybki"])


async def test_przed_startem_kazdy_preset_ostrzega_o_nieznanych_capability_uzytego_skilla(
    swiat, wyslane,
):
    _projekt_z_workflow(
        swiat, "name: w\nsteps:\n  a: {skill: stary_wpis}\n",
        {"stary_wpis": {}, "nieuzywany_wpis": {}})
    klient = await _klient_z_katalogiem(swiat)
    async with swiat.maker() as sesja:    # wiersze sprzed migracji 0019
        await sesja.execute(update(Definicja).where(
            Definicja.klucz.in_(["stary_wpis", "nieuzywany_wpis"])).values(needs=None))
        await sesja.commit()
        assert (await sesja.execute(select(Definicja.needs).where(
            Definicja.klucz == "stary_wpis"))).scalars().all() == [None]

    odp = await klient.get("/api/workflows/w/presets", params={"project": swiat.projekt_a})

    assert odp.status_code == 200, odp.text
    for preset in odp.json()["presety"]:
        tekst = " | ".join(preset["ostrzezenia"])
        assert "capability skilla stary_wpis nieznane, odśwież katalog" in tekst, preset
        assert "nieuzywany_wpis" not in tekst


def test_powod_pominiecia_presetem_ma_te_sama_nazwe_w_silniku_i_w_kokpicie():
    from cockpit.services.pokrycie import PowodPominiecia as WKokpicie
    from runner.graf import PowodPominiecia as WSilniku

    assert WKokpicie(WYLACZONY) == WSilniku(WYLACZONY)


def test_krok_opcjonalny_nie_dostaje_juz_ostrzezenia_ze_pole_nie_ma_skutku(tmp_path):
    from cockpit.services.workflow_walidacja import waliduj_workflow

    s = swiat_runu(tmp_path, [K("a", extra=", optional: true")])
    workflow = _szkic((s.repo / ".cockpit" / "workflows" / "w.yaml").read_text())

    assert waliduj_workflow(workflow, rozstrzygnij_rejestr(s.repo, s.dom), s.dom) == []


# --- panel uruchomienia: pominiete kroki i zatwierdzenia przed startem (HAR-323) -------

# `wdrozenie` stoi w pliku przed `dodatek`, ale kaskada liczy je pozniej (ma wiecej przodkow)
Z_POMINIETYMI_I_ZATWIERDZENIEM = (
    "name: w\nsteps:\n"
    "  plan: {skill: s, fanout: 3, approval: true}\n"
    "  posredni: {skill: s, needs: [plan]}\n"
    "  wdrozenie: {skill: wdrozeniowiec, needs: [posredni], approval: true}\n"
    "  dodatek: {skill: s, needs: [plan], optional: true}\n")
BEZ_CAPABILITY = {"krok": "wdrozenie", "powod": "brak capability deploy"}
WYLACZONY_DODATEK = {"krok": "dodatek", "powod": "krok opcjonalny wyłączony presetem"}


async def test_przed_startem_kazdy_preset_wymienia_pominiete_kroki_z_powodem_w_kolejnosci_pliku(
    swiat, wyslane,
):
    presety = await _podsumowanie(
        swiat, Z_POMINIETYMI_I_ZATWIERDZENIEM,
        {"s": {}, "wdrozeniowiec": {"needs": ("deploy",)}})

    assert {n: p["pominiete"] for n, p in presety.items()} == {
        "szybki": [BEZ_CAPABILITY, WYLACZONY_DODATEK],
        "standardowy": [BEZ_CAPABILITY],
        "dokladny": [BEZ_CAPABILITY],
    }


async def test_zatwierdzenia_to_kroki_ktore_rusza_a_nie_ich_procesy_ani_kroki_pominiete(
    swiat, wyslane,
):
    presety = await _podsumowanie(
        swiat, Z_POMINIETYMI_I_ZATWIERDZENIEM,
        {"s": {}, "wdrozeniowiec": {"needs": ("deploy",)}})

    # `plan` ma trzy procesy i jest jednym zatwierdzeniem; pominiete `wdrozenie` sie nie liczy
    assert {n: (p["kroki"], p["procesy"], p["zatwierdzenia"]) for n, p in presety.items()} == {
        "szybki": (2, 2, 1), "standardowy": (3, 5, 1), "dokladny": (3, 5, 1)}


async def test_krok_bez_listy_konczy_sie_bledem_wiec_nie_jest_pominiety_ale_jego_potomek_tak(
    swiat, wyslane,
):
    # a (brak capability, daje liste) -> c (foreach, zatwierdzenie) -> d
    presety = await _podsumowanie(swiat, (
        "name: w\nsteps:\n"
        "  a: {skill: planista}\n"
        '  c: {skill: robotnik, needs: [a], foreach: "plan.json#x", approval: true}\n'
        "  d: {skill: robotnik, needs: [c]}\n"
    ), {"planista": {"produces": ("plan.json",), "needs": ("deploy",)}, "robotnik": {}})

    standardowy = presety["standardowy"]
    assert standardowy["pominiete"] == [
        {"krok": "a", "powod": "brak capability deploy"},
        {"krok": "d", "powod": "zależność nieudana: c"}]
    assert standardowy["zatwierdzenia"] == 0
    assert _ostrzega_o_bledzie(standardowy, "c")


# --- pominiete zatwierdzenie zatrzymuje kroki za nim (HAR-319) -------------------------

ZATW = ", approval: true"


class Autor(Szpieg):
    """Agent, ktory po zwloce zapisuje zadane pliki, a przy starcie kroku `s` oglada worktree."""

    def __init__(self, pliki: dict | None = None, zwloka: float = 0.0, ogladany: str = "plan.json",
                 **opcje) -> None:
        super().__init__(**opcje)
        self.pliki, self.zwloka, self.ogladany = pliki or {}, zwloka, ogladany
        self.widziane: list[str | None] = []    # tresc `ogladany` w chwili startu `s`
        self.elementy: list[str] = []           # tresc ostatniego wejscia `s` (pozycja listy)

    async def __call__(self, spec, polecenie, katalog, emit, **kw):
        if spec.step_id == "s":     # przed pierwszym `await`: stan z chwili startu
            plik = Path(katalog) / self.ogladany
            self.widziane.append(plik.read_text(encoding="utf-8") if plik.is_file() else None)
            if spec.wejscia and (wejscie := Path(katalog) / spec.wejscia[-1]).is_file():
                self.elementy.append(wejscie.read_text(encoding="utf-8"))
        if spec.step_id in self.pliki:
            await asyncio.sleep(self.zwloka)
            for nazwa, tresc in self.pliki[spec.step_id].items():
                (Path(katalog) / nazwa).write_text(tresc, encoding="utf-8")
        return await super().__call__(spec, polecenie, katalog, emit, **kw)


def _lista(*pozycje: str) -> str:
    return json.dumps({"x": list(pozycje)})


def _zacommituj(s, nazwa: str, tresc: str) -> None:
    """Plik z poprzedniego runu: worktree powstaje z commita, wiec musi byc w historii."""
    (s.repo / nazwa).write_text(tresc, encoding="utf-8")
    _git(s.repo, "add", "-A")
    _git(s.repo, "commit", "-q", "-m", "stary plik")


def _kroki_z(zdarzenia: list[dict], rodzaj: str) -> set[str]:
    return {z["step_id"] for z in zdarzenia if z["kind"] == rodzaj}


# uklad: (kroki, opcje skilli, pominiete, agenci, ktorzy ruszaja)
POMINIETE_ZATWIERDZENIA = {
    "zatwierdzeniu_brak_capability": (
        [K("c", extra=ZATW), K("d", ("c",)), K("e", ("d",)), K("obok")],
        {"c": {"needs": ["deploy"]}},
        {"c", "d", "e"}, ["obok"]),
    "zatwierdzenie_traci_wejscie": (
        [K("a"), K("c", ("a",), extra=ZATW), K("d", ("c",))],
        {"a": {"produces": ["plan.json"], "needs": ["deploy"]}, "c": {"consumes": ["plan.json"]}},
        {"a", "c", "d"}, []),
    "pusta_lista_przed_zatwierdzeniem": (
        [K("a"), K("m", ("a",), extra=LISTA), K("c", ("m",), extra=ZATW), K("d", ("c",))],
        {"a": {"produces": ["plan.json"]}, "m": {"produces": ["q.md"]},
         "c": {"consumes": ["q.md"]}},
        {"m", "c", "d"}, ["a"]),
    "pusta_lista_samego_zatwierdzenia": (
        [K("a"), K("c", ("a",), extra=LISTA + ZATW), K("d", ("c",))],
        {"a": {"produces": ["plan.json"]}},
        {"c", "d"}, ["a"]),
}


@pytest.mark.parametrize("uklad", POMINIETE_ZATWIERDZENIA)
@pytest.mark.parametrize("preset", PRESETY)
async def test_za_pominietym_zatwierdzeniem_nic_nie_rusza_bez_decyzji_czlowieka(
    tmp_path, preset, uklad,
):
    kroki, opcje, pominiete, ruszaja = POMINIETE_ZATWIERDZENIA[uklad]
    s = swiat_runu(tmp_path, kroki, opcje_skilli=opcje)
    agent = Autor({"a": {"plan.json": _lista()}})

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, preset))

    assert agent.kroki == ruszaja
    assert _kroki_z(zdarzenia, "step_skipped") == pominiete
    assert "step_failed" not in rodzaje(zdarzenia)
    assert rodzaje(zdarzenia).count("run_finished") == 1
    powod = jedno(zdarzenia, "step_skipped", "d")["text"]
    assert powod.startswith("brak_wejscia: ") and "zatwierdzenia z kroku c" in powod, powod


async def test_bramka_pominieta_razem_z_zatwierdzeniem_nie_daje_zielonego_pokrycia(
    tmp_path, swiat_pokrycia,
):
    s = swiat_runu(tmp_path, [], tresc=(
        "name: w\nsteps:\n"
        "  c: {skill: autor, approval: true}\n"
        "  przeglad: {skill: rec, needs: [c]}\n"),
        skille_dodatkowe={"autor": {"needs": ["deploy"]}, "rec": {"role": "reviewer"}})

    zdarzenia = await uruchom(s, Szpieg())

    for z in zdarzenia:
        pola = {k: v for k, v in z.items() if k not in ("run_id", "kind")}
        odp = await _wyslij_zdarzenie(swiat_pokrycia, z["kind"], **pola)
        assert odp.status_code == 200, odp.text
    assert await _kolumny(swiat_pokrycia.run_id) == (
        1, 0, 1, "niesprawdzony", {"przeglad": "brak_wejscia"})


async def test_w_szybkim_krok_za_lista_i_pominietym_zatwierdzeniem_nie_rusza(tmp_path):
    # p (opcjonalny, brak capability, lista) -> m; c (zatwierdzenie, brak capability); d <- [m, c]
    s = swiat_runu(
        tmp_path,
        [K("p", extra=", optional: true"), K("m", ("p",), extra=LISTA), K("c", extra=ZATW),
         K("d", ("m", "c"))],
        opcje_skilli={"p": {"produces": ["plan.json"], "needs": ["deploy"]},
                      "c": {"needs": ["deploy"]}})
    agent = Szpieg()

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, "szybki"))

    assert agent.wywolania == []
    assert _kroki_z(zdarzenia, "step_skipped") == {"p", "m", "c", "d"}


async def test_po_decyzji_innej_bramki_krok_za_pominietym_zatwierdzeniem_nadal_nie_rusza(tmp_path):
    s = swiat_runu(
        tmp_path, [K("z", extra=ZATW), K("c", extra=ZATW), K("d", ("z", "c"))],
        opcje_skilli={"c": {"needs": ["deploy"]}})
    agent = Szpieg()

    przed = await uruchom(s, agent)
    jedno(przed, "step_waiting", "z")
    po = await _decyzja(s, "z", agent)

    assert agent.kroki == ["z"]
    assert "step_started" not in {x["kind"] for x in przed + po if x["step_id"] == "d"}


# --- konsument czeka na niezakonczonego autora (HAR-328) -------------------------------


@pytest.mark.parametrize("stary", [False, True], ids=["bez_starego_pliku", "ze_starym_plikiem"])
@pytest.mark.parametrize("wariant", ["foreach", "consumes"])
@pytest.mark.parametrize("preset", PRESETY)
async def test_konsument_startuje_po_autorze_i_widzi_jego_swiezy_plik_takze_za_pominietym_krokiem(
    tmp_path, preset, wariant, stary,
):
    if wariant == "foreach":
        nazwa, swiezy, dawny = "plan.json", _lista("n1", "n2"), _lista("stara")
        s = _za_pominietym_producentem(tmp_path, "reviewer", nazwa, s_extra=LISTA)
    else:
        nazwa, swiezy, dawny = "plan.md", "swiezy plan", "stary plan"
        s = _za_pominietym_producentem(
            tmp_path, "reviewer", nazwa, s_opcje={"consumes": [nazwa]})
    if stary:
        _zacommituj(s, nazwa, dawny)
    agent = Autor({"a": {nazwa: swiezy}}, zwloka=0.3, ogladany=nazwa)

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, preset))

    assert agent.widziane == [swiezy] * (2 if wariant == "foreach" else 1)
    if wariant == "foreach":
        assert sorted(map(json.loads, agent.elementy)) == ["n1", "n2"]
    kolej = [(z["kind"], z["step_id"]) for z in zdarzenia]
    assert kolej.index(("step_finished", "a")) < kolej.index(("step_started", "s"))


async def test_czeka_tylko_konsument_a_krok_ktory_nic_od_autora_nie_bierze_rusza_od_razu(tmp_path):
    # x, a -> r (pominiety) -> t -> s (lista od `a`)
    s = swiat_runu(
        tmp_path,
        [K("x"), K("a"), K("r", ("a", "x")), K("t", ("r",)), K("s", ("t",), extra=LISTA)],
        opcje_skilli={
            "x": {"produces": ["x.md"], "needs": ["deploy"]},
            "a": {"produces": ["plan.json"]},
            "r": {"role": "reviewer", "consumes": ["x.md"], "produces": ["plan.json"]}})
    agent = Autor({"a": {"plan.json": _lista("n1")}}, zwloka=0.3)

    zdarzenia = await uruchom(s, agent)

    assert agent.widziane == [_lista("n1")]
    kolej = [(z["kind"], z["step_id"]) for z in zdarzenia]
    assert (kolej.index(("step_started", "t")) < kolej.index(("step_finished", "a"))
            < kolej.index(("step_started", "s")))


async def test_porazka_autora_za_pominietym_krokiem_pomija_konsumenta_i_konczy_run(tmp_path):
    s = _za_pominietym_producentem(tmp_path, "reviewer", "plan.json", s_extra=LISTA)
    _zacommituj(s, "plan.json", _lista("stara"))
    agent = Szpieg(
        wyniki={"a": WynikKroku(status="nieudany", powod="pada", kod_wyjscia=1)},
        opoznienia={"a": 0.3})

    zdarzenia = await uruchom(s, agent)

    assert agent.kroki == ["a"]
    assert "s" in _kroki_z(zdarzenia, "step_skipped")
    assert rodzaje(zdarzenia).count("run_finished") == 1


async def test_liczby_przed_startem_zgadzaja_sie_z_przebiegiem_gdy_recenzent_listy_wypada(
    swiat, wyslane, tmp_path,
):
    tresc = (
        "name: w\nsteps:\n"
        "  x: {skill: zbieracz}\n"
        "  a: {skill: planista}\n"
        "  r: {skill: recenzent, needs: [a, x]}\n"
        '  s: {skill: robotnik, needs: [r], foreach: "plan.json#x"}\n')
    skille = {
        "zbieracz": {"produces": ("x.md",), "needs": ("deploy",)},
        "planista": {"produces": ("plan.json",)},
        "recenzent": {"role": "reviewer", "consumes": ("x.md",), "produces": ("plan.json",)},
        "robotnik": {},
    }

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, skille, "standardowy",
        agent=Autor({"a": {"plan.json": _lista("n1", "n2")}}, zwloka=0.3))

    assert kroki("step_failed") == set()
    assert kroki("step_started") == {"a", "s"}
    assert agent.kroki == ["a", "s", "s"]
    assert _liczby(podsumowanie) == (2, 1, ["s"])


# --- stary plik z repozytorium nie zastepuje autora, ktory wypadl (HAR-319, HAR-312) ---


def _lista_padla(zdarzenia: list[dict], krok: str, zrodlo: str = "plan.json#x") -> None:
    tekst = jedno(zdarzenia, "step_failed", krok)["text"]
    assert tekst.startswith(f"foreach {zrodlo}: ") and "pominięt" in tekst, tekst


@pytest.mark.parametrize("pozycje", [("stara",), ()], ids=["stara_lista", "stara_pusta_lista"])
@pytest.mark.parametrize("preset", PRESETY)
async def test_stara_lista_z_repozytorium_nie_uruchamia_agentow_ani_krokow_za_zatwierdzeniem(
    tmp_path, preset, pozycje,
):
    s = swiat_runu(
        tmp_path,
        [K("a"), K("m", ("a",), extra=LISTA), K("c", ("m",), extra=ZATW), K("d", ("c",))],
        opcje_skilli={"a": {"produces": ["plan.json"], "needs": ["deploy"]},
                      "m": {"produces": ["q.md"]}, "c": {"consumes": ["q.md"]}})
    _zacommituj(s, "plan.json", _lista(*pozycje))
    agent = Szpieg()

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, preset))

    assert agent.wywolania == []
    _lista_padla(zdarzenia, "m")
    assert _kroki_z(zdarzenia, "step_skipped") == {"a", "c", "d"}
    assert "step_waiting" not in rodzaje(zdarzenia)


@pytest.mark.parametrize("bez_capability", ["planista", "poprawiacz"])
@pytest.mark.parametrize("preset", PRESETY)
async def test_stara_lista_nie_uruchamia_agentow_gdy_jej_autor_wypadl_lancuchem(
    tmp_path, preset, bez_capability,
):
    skille = {
        "planista": {"produces": ["a.md"]},
        "poprawiacz": {"consumes": ["a.md"], "produces": ["plan.json"]},
        "robotnik": {},
    }
    skille[bez_capability]["needs"] = ["deploy"]
    s = swiat_runu(tmp_path, [], tresc=LANCUCH_DO_LISTY, skille_dodatkowe=skille)
    _zacommituj(s, "plan.json", _lista("stara"))
    agent = Pisarz()

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, preset))

    assert "c" not in agent.kroki
    _lista_padla(zdarzenia, "c")
    assert "d" in _kroki_z(zdarzenia, "step_skipped")


async def test_krok_po_liscie_pada_z_czytelnym_powodem_gdy_autor_listy_wypadl_przez_pusta_liste(
    tmp_path,
):
    s = swiat_runu(
        tmp_path,
        [K("a"), K("m", ("a",), extra=LISTA),
         K("n", ("m",), extra=", foreach: 'druga.json#x'")],
        opcje_skilli={"a": {"produces": ["plan.json"]}, "m": {"produces": ["druga.json"]}})
    agent = Autor({"a": {"plan.json": _lista()}})

    zdarzenia = await uruchom(s, agent)

    assert agent.kroki == ["a"]
    _lista_padla(zdarzenia, "n", "druga.json#x")


async def test_po_decyzji_czlowieka_stara_lista_nadal_nie_uruchamia_agentow(tmp_path):
    s = swiat_runu(
        tmp_path,
        [K("p", extra=ZATW), K("a", ("p",)), K("c", ("a",), extra=LISTA), K("d", ("c",))],
        opcje_skilli={"a": {"produces": ["plan.json"], "needs": ["deploy"]}})
    _zacommituj(s, "plan.json", _lista("stara"))
    agent = Szpieg()

    przed = await uruchom(s, agent)
    jedno(przed, "step_waiting", "p")
    po = await _decyzja(s, "p", agent)

    assert agent.kroki == ["p"]
    _lista_padla(po, "c")


async def test_zatwierdzenie_nie_dostaje_starego_pliku_gdy_obaj_jego_autorzy_wypadli(tmp_path):
    # a wylaczony presetem, b bez capability: zatwierdzenie zostaje (utrata z presetu)
    s = swiat_runu(
        tmp_path,
        [K("a", extra=", optional: true"), K("b"), K("c", ("a", "b"), extra=ZATW)],
        opcje_skilli={"a": {"produces": ["a.md"]},
                      "b": {"produces": ["a.md"], "needs": ["deploy"]},
                      "c": {"consumes": ["a.md"]}})
    _zacommituj(s, "a.md", "stary plik")
    agent = Szpieg()

    przed = await uruchom(s, agent, polecenie=_z_presetem(s, "szybki"))
    jedno(przed, "step_waiting", "c")
    await _decyzja(s, "c", agent)

    assert "a.md" not in agent.spec("c").wejscia


# --- liczby przed startem dla krokow, ktore padna przed agentem (HAR-315) --------------


class PisarzPozycji(Szpieg):
    """Kazdy autor (takze kazdy wariant) zapisuje te sama poprawna liste trzech pozycji."""

    async def __call__(self, spec, polecenie, katalog, emit, **kw):
        for sciezka in spec.wyjscia:
            plik = Path(katalog) / sciezka
            plik.parent.mkdir(parents=True, exist_ok=True)
            plik.write_text(_lista("p1", "p2", "p3"), encoding="utf-8")
        return await super().__call__(spec, polecenie, katalog, emit, **kw)


def _ostrzega(podsumowanie: dict, krok: str, *fragmenty: str) -> bool:
    return any(
        f"krok {krok}:" in o and all(f in o for f in fragmenty)
        for o in podsumowanie["ostrzezenia"])


def _pominiete_w_podsumowaniu(podsumowanie: dict) -> set[str]:
    return {p["krok"] for p in podsumowanie["pominiete"]}


# A z HAR-315 (fanout 2) i pierwszy graf z HAR-326 (fanout 3)
@pytest.mark.parametrize("fanout", [2, 3])
@pytest.mark.parametrize("preset", ["standardowy", "dokladny"])
async def test_krok_z_lista_od_autora_w_kilku_wariantach_bez_konsensusu_nie_jest_liczony(
    swiat, wyslane, tmp_path, preset, fanout,
):
    tresc = (
        "name: w\nsteps:\n"
        f"  a: {{skill: planista, fanout: {fanout}}}\n"
        '  c: {skill: robotnik, needs: [a], foreach: "plan.json#x"}\n'
        "  d: {skill: robotnik, needs: [c], fanout: 3}\n")
    dziennik: list = []

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, {"planista": {"produces": ("plan.json",)}, "robotnik": {}},
        preset, dziennik=dziennik)

    assert kroki("step_started") == {"a"}
    assert kroki("step_failed") == {"c"}
    assert kroki("step_skipped") == {"d"}
    assert "niejednoznaczne źródło" in jedno(dziennik, "step_failed", "c")["text"]
    assert agent.kroki == ["a"] * fanout
    assert _liczby(podsumowanie) == (1, fanout, [])
    assert _pominiete_w_podsumowaniu(podsumowanie) == {"d"}
    assert _ostrzega(podsumowanie, "c", "niejednoznaczn", "błędem")


SKILLE_NOTATKI = {
    "planista": {"produces": ("plan.json",)},
    "kronikarz": {"produces": ("notatka-zmiany.md",)},
    "robotnik": {},
}
ZATWIERDZENIA = pytest.mark.parametrize("zatwierdzenie", [False, True],
                                        ids=["zwykly", "z_zatwierdzeniem"])


# B z HAR-315; szybki ma fanout 1, wiec notatka tam nie przeszkadza
@ZATWIERDZENIA
@pytest.mark.parametrize("preset", ["standardowy", "dokladny"])
async def test_krok_w_wariantach_z_notatka_zmiany_jest_liczony_ale_bez_agentow_i_potomkow(
    swiat, wyslane, tmp_path, preset, zatwierdzenie,
):
    tresc = (
        "name: w\nsteps:\n"
        "  p: {skill: robotnik}\n"
        f"  b: {{skill: kronikarz, needs: [p], fanout: 3{ZATW if zatwierdzenie else ''}}}\n"
        "  d: {skill: robotnik, needs: [b], fanout: 3}\n")

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, SKILLE_NOTATKI, preset,
        decyzja="b" if zatwierdzenie else None)

    assert kroki("step_started") == {"p", "b"}
    assert kroki("step_failed") == {"b"}
    assert kroki("step_skipped") == {"d"}
    assert agent.kroki == ["p"]
    assert _liczby(podsumowanie) == (2, 1, [])
    assert podsumowanie["zatwierdzenia"] == int(zatwierdzenie)
    assert _pominiete_w_podsumowaniu(podsumowanie) == {"d"}
    assert _ostrzega(podsumowanie, "b", "błędem")


# C z HAR-315
@ZATWIERDZENIA
@pytest.mark.parametrize("preset", PRESETY)
async def test_krok_po_liscie_z_notatka_zmiany_jest_liczony_ale_bez_agentow_i_potomkow(
    swiat, wyslane, tmp_path, preset, zatwierdzenie,
):
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: planista}\n"
        '  c: {skill: kronikarz, needs: [a], foreach: "plan.json#x"'
        f"{ZATW if zatwierdzenie else ''}}}\n"
        "  d: {skill: robotnik, needs: [c], fanout: 3}\n")

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, SKILLE_NOTATKI, preset, agent=PisarzPozycji(),
        decyzja="c" if zatwierdzenie else None)

    assert kroki("step_started") == {"a", "c"}
    assert kroki("step_failed") == {"c"}
    assert kroki("step_skipped") == {"d"}
    assert agent.kroki == ["a"]
    assert _liczby(podsumowanie) == (2, 1, [])
    assert podsumowanie["zatwierdzenia"] == int(zatwierdzenie)
    assert _pominiete_w_podsumowaniu(podsumowanie) == {"d"}
    assert _ostrzega(podsumowanie, "c", "błędem")


# drugi graf z HAR-326: blizszy autor `b` wypada z braku capability, liste daje dalszy `a`
@pytest.mark.parametrize("konsensus", [", consensus: 2", ""], ids=["z_consensus", "bez_consensus"])
@pytest.mark.parametrize("preset", ["standardowy", "dokladny"])
async def test_pominiety_blizszy_autor_w_wariantach_nie_czyni_listy_niejednoznaczna(
    swiat, wyslane, tmp_path, preset, konsensus,
):
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: planista}\n"
        f"  b: {{skill: poprawiacz, needs: [a], fanout: 3{konsensus}}}\n"
        '  c: {skill: robotnik, needs: [b], foreach: "plan.json#x"}\n')
    skille = {
        "planista": {"produces": ("plan.json",)},
        "poprawiacz": {"produces": ("plan.json",), "needs": ("deploy",)},
        "robotnik": {},
    }

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, skille, preset, agent=PisarzPozycji())

    assert kroki("step_failed") == set()
    assert kroki("step_skipped") == {"b"}
    assert kroki("step_started") == {"a", "c"}
    assert agent.kroki == ["a", "c", "c", "c"]
    assert _liczby(podsumowanie) == (2, len(agent.wywolania) - agent.kroki.count("c"), ["c"])
    assert not _ostrzega(podsumowanie, "c")


# uklady, w ktorych lista ma jedno zrodlo: (preset, kroki przed `c`, procesy poza krokiem `c`)
JEDNO_ZRODLO = {
    "szybki_ma_jeden_wariant": ("szybki", "  a: {skill: planista, fanout: 3}\n", 1),
    "konsensus_wybiera_jedna_wersje": (
        "standardowy", "  a: {skill: planista, fanout: 3, consensus: 2}\n", 3),
    "blizszy_autor_w_jednym_wariancie": (
        "standardowy",
        "  z: {skill: planista, fanout: 3}\n  a: {skill: planista, needs: [z]}\n", 4),
}


@pytest.mark.parametrize("uklad", JEDNO_ZRODLO)
async def test_krok_z_lista_o_jednym_zrodle_jest_liczony_bez_ostrzezenia(
    swiat, wyslane, tmp_path, uklad,
):
    preset, przed, procesy = JEDNO_ZRODLO[uklad]
    tresc = (
        "name: w\nsteps:\n" + przed
        + '  c: {skill: robotnik, needs: [a], foreach: "plan.json#x"}\n')

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, {"planista": {"produces": ("plan.json",)}, "robotnik": {}},
        preset, agent=PisarzPozycji())

    assert kroki("step_failed") == set()
    assert agent.kroki.count("c") == 3
    assert len(agent.wywolania) - 3 == procesy
    assert _liczby(podsumowanie) == (len(kroki("step_started")), procesy, ["c"])
    assert not _ostrzega(podsumowanie, "c")


# HAR-314: obaj autorzy listy wypadli z roznych powodow, a w repozytorium lezy stary plik
async def test_zatwierdzenie_z_lista_od_autorow_pominietych_z_roznych_powodow_nie_bierze_starej(
    swiat, wyslane, tmp_path,
):
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: planista, optional: true}\n"
        "  b: {skill: planista_wdrozenia}\n"
        '  c: {skill: robotnik, needs: [a, b], foreach: "plan.json#x", approval: true}\n'
        "  d: {skill: robotnik, needs: [c], fanout: 3}\n")
    skille = {
        "planista": {"produces": ("plan.json",)},
        "planista_wdrozenia": {"produces": ("plan.json",), "needs": ("deploy",)},
        "robotnik": {},
    }
    dziennik: list = []

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, skille, "szybki", stary_plan=_lista("stara"), dziennik=dziennik)

    assert agent.wywolania == []
    assert kroki("step_waiting") == set()
    _lista_padla(dziennik, "c")
    assert kroki("step_skipped") == {"a", "b", "d"}
    assert _liczby(podsumowanie) == (len(kroki("step_started")), 0, [])
    assert _liczby(podsumowanie) == (0, 0, [])
    assert podsumowanie["zatwierdzenia"] == 0
    assert _pominiete_w_podsumowaniu(podsumowanie) == kroki("step_skipped")
    assert _ostrzega(podsumowanie, "c", "plan.json", "błędem")


# HAR-342: a (brak capability, lista) -> m (samo foreach) -> r (brak capability) -> t
@pytest.mark.parametrize("preset", PRESETY)
async def test_krok_za_pominietym_brakiem_capability_rusza_mimo_ze_wczesniej_brakuje_listy(
    swiat, wyslane, tmp_path, preset,
):
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: planista}\n"
        '  m: {skill: robotnik, needs: [a], foreach: "plan.json#x"}\n'
        "  r: {skill: bez_komendy, needs: [m]}\n"
        "  t: {skill: robotnik, needs: [r]}\n")

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, SKILLE_UKLADOW, preset)

    assert kroki("step_started") == {"t"}
    assert kroki("step_failed") == {"m"}
    assert kroki("step_skipped") == {"a", "r"}
    assert agent.kroki == ["t"]
    assert _liczby(podsumowanie) == (1, 1, [])
    assert _pominiete_w_podsumowaniu(podsumowanie) == {"a", "r"}
    assert _ostrzega(podsumowanie, "m", "błędem")


# m (samo foreach) pada bez listy, a `t` za nim (przez pominiete `r`) czeka jeszcze na `y`
@ZATWIERDZENIA
async def test_krok_czekajacy_na_wolniejszy_wypada_gdy_w_tym_czasie_brak_listy_zatrzyma_przodka(
    swiat, wyslane, tmp_path, zatwierdzenie,
):
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: planista}\n"
        '  m: {skill: robotnik, needs: [a], foreach: "plan.json#x"}\n'
        "  r: {skill: bez_komendy, needs: [m]}\n"
        f"  y: {{skill: robotnik{ZATW if zatwierdzenie else ''}}}\n"
        "  t: {skill: robotnik, needs: [r, y], fanout: 3}\n")
    dziennik: list = []

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, SKILLE_UKLADOW, "standardowy",
        agent=Pisarz(opoznienia={"y": 0.3}),    # `m` pada, zanim `y` sie skonczy
        decyzja="y" if zatwierdzenie else None, dziennik=dziennik)

    assert kroki("step_failed") == {"m"}
    assert kroki("step_started") == {"y"}
    assert kroki("step_skipped") == {"a", "r", "t"}
    assert jedno(dziennik, "step_skipped", "t")["text"].startswith("zaleznosc_nieudana: ")
    assert agent.kroki == ["y"]
    assert _liczby(podsumowanie) == (1, 1, [])
    assert _pominiete_w_podsumowaniu(podsumowanie) == {"a", "r", "t"}
    assert podsumowanie["zatwierdzenia"] == int(zatwierdzenie)
    assert _ostrzega(podsumowanie, "m", "błędem")


# bramka `t` gotowa w tej samej fali co `m`: porazka `m` pomija ja, zanim ktos o cokolwiek zapyta
async def test_zatwierdzenie_nie_jest_zapowiadane_gdy_porazka_obok_pomija_je_przed_pytaniem(
    swiat, wyslane, tmp_path,
):
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: planista}\n"
        '  m: {skill: robotnik, needs: [a], foreach: "plan.json#x"}\n'
        "  r: {skill: bez_komendy, needs: [m]}\n"
        "  t: {skill: robotnik, needs: [r], approval: true}\n")

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, SKILLE_UKLADOW, "standardowy")

    # bez asercji o `step_waiting`: znana wada `silnik.py` emituje je dla `t` juz po `step_skipped`
    assert kroki("step_failed") == {"m"}
    assert kroki("step_skipped") == {"a", "r", "t"}
    assert agent.kroki == []
    assert _liczby(podsumowanie) == (0, 0, [])
    assert _pominiete_w_podsumowaniu(podsumowanie) == {"a", "r", "t"}
    assert podsumowanie["zatwierdzenia"] == 0


class PisarzWariantow(Szpieg):
    """Pisze pod `spec.wyjscia` (wariant kroku z `foreach` ma wlasna sciezke): `plan.json`
    z podanymi pozycjami, kazdy inny plik z jedna pozycja."""

    def __init__(self, pozycje: tuple[str, ...]) -> None:
        super().__init__()
        self.pozycje = pozycje

    async def __call__(self, spec, polecenie, katalog, emit, **kw):
        for sciezka in spec.wyjscia:
            plik = Path(katalog) / sciezka
            plik.parent.mkdir(parents=True, exist_ok=True)
            plik.write_text(
                _lista(*self.pozycje) if plik.name == "plan.json" else _lista("q1"),
                encoding="utf-8")
        return await super().__call__(spec, polecenie, katalog, emit, **kw)


@pytest.mark.parametrize("pozycje", [("p1",), ("p1", "p2", "p3")], ids=["jedna", "trzy"])
async def test_przed_startem_lista_od_kroku_z_lista_jest_tylko_mozliwym_bledem(
    swiat, wyslane, tmp_path, pozycje,
):
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: planista}\n"
        '  b: {skill: autor_drugiej, needs: [a], foreach: "plan.json#x"}\n'
        '  c: {skill: robotnik, needs: [b], foreach: "druga.json#x"}\n')
    skille = {
        "planista": {"produces": ("plan.json",)},
        "autor_drugiej": {"produces": ("druga.json",)},
        "robotnik": {},
    }

    podsumowanie, _, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, skille, "standardowy", agent=PisarzWariantow(pozycje))

    # ile wersji listy powstanie, wie dopiero przebieg: jedna przechodzi, trzy sa niejednoznaczne
    assert kroki("step_failed") == (set() if len(pozycje) == 1 else {"c"})
    assert _liczby(podsumowanie) == (3, 1, ["b", "c"])
    assert _ostrzega(podsumowanie, "c", "druga.json", "może zakończyć się błędem")


# --- kolejnosc bramek jak w silniku (rework) -------------------------------------------

# silnik trzyma pierwsza bramke, ktora zastal gotowa, takze gdy stoi ona w pliku dalej


def _bramki_wokol_listy(przed_bramkami: str, g2: str, g1: str) -> str:
    """k i a (brak capability, lista) -> [bramki] -> m (po g1, lista) -> r (brak capability)
    -> t (czeka tez na g2). `g2` i `g1` to `needs` bramek; `g2` stoi w pliku przed `g1`."""
    return (
        "name: w\nsteps:\n"
        "  k: {skill: robotnik}\n"
        "  a: {skill: planista}\n"
        + przed_bramkami
        + f"  g2: {{skill: robotnik, approval: true{g2}}}\n"
        f"  g1: {{skill: robotnik, approval: true{g1}}}\n"
        '  m: {skill: robotnik, needs: [g1, a], foreach: "plan.json#x"}\n'
        "  r: {skill: bez_komendy, needs: [m]}\n"
        "  t: {skill: robotnik, needs: [r, g2]}\n")


@pytest.mark.parametrize(("g2", "g1", "decyzje", "ruszaja"), [
    (", needs: [k]", "", ("g1", "g2"), {"k", "g1", "g2"}),
    ("", ", needs: [k]", ("g2", "g1"), {"k", "g2", "g1", "t"})],
    ids=["pozniejsza_w_pliku_gotowa_pierwsza", "wczesniejsza_w_pliku_gotowa_pierwsza"])
async def test_liczby_ida_za_bramka_ktora_silnik_zatrzymal_pierwsza_a_nie_za_kolejnoscia_w_pliku(
    swiat, wyslane, tmp_path, g2, g1, decyzje, ruszaja,
):
    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, _bramki_wokol_listy("", g2, g1), SKILLE_UKLADOW, "standardowy",
        decyzja=decyzje)

    assert kroki("step_started") == ruszaja
    assert kroki("step_failed") == {"m"}
    assert kroki("step_skipped") == {"a", "r", "t"} - ruszaja
    assert sorted(agent.kroki) == sorted(ruszaja)
    assert _liczby(podsumowanie) == (len(ruszaja), len(ruszaja), [])
    assert _pominiete_w_podsumowaniu(podsumowanie) == {"a", "r", "t"} - ruszaja
    assert podsumowanie["zatwierdzenia"] == 2
    assert _ostrzega(podsumowanie, "t", "może")    # `t` nie czeka na `m`: przyjety nadmiar


async def test_zatwierdzenie_bez_listy_pada_przed_bramka_i_nie_zajmuje_miejsca_czekajacej_bramki(
    swiat, wyslane, tmp_path,
):
    bez_listy = '  c: {skill: robotnik, needs: [a], foreach: "plan.json#x", approval: true}\n'

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, _bramki_wokol_listy(bez_listy, ", needs: [k]", ""), SKILLE_UKLADOW,
        "standardowy", decyzja=("g1", "g2"))

    assert kroki("step_failed") == {"c", "m"}
    assert kroki("step_started") == {"k", "g1", "g2"}
    assert kroki("step_skipped") == {"a", "r", "t"}
    assert sorted(agent.kroki) == ["g1", "g2", "k"]
    assert _liczby(podsumowanie) == (3, 3, [])
    assert podsumowanie["zatwierdzenia"] == 2
    assert _ostrzega(podsumowanie, "c", "błędem")


async def test_z_dwoch_gotowych_bramek_druga_czeka_wiec_porazka_po_pierwszej_pomija_krok_za_nia(
    swiat, wyslane, tmp_path,
):
    # po decyzji `g1` pada `m`, a `g2` jeszcze czeka, wiec `t` za nia wypada
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: planista}\n"
        "  g1: {skill: robotnik, approval: true}\n"
        "  g2: {skill: robotnik, approval: true}\n"
        '  m: {skill: robotnik, needs: [g1, a], foreach: "plan.json#x"}\n'
        "  r: {skill: bez_komendy, needs: [m]}\n"
        "  t: {skill: robotnik, needs: [r, g2]}\n")

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, SKILLE_UKLADOW, "standardowy", decyzja=("g1", "g2"))

    assert kroki("step_started") == {"g1", "g2"}
    assert kroki("step_failed") == {"m"}
    assert kroki("step_skipped") == {"a", "r", "t"}
    assert agent.kroki == ["g1", "g2"]
    assert _liczby(podsumowanie) == (2, 2, [])
    assert _pominiete_w_podsumowaniu(podsumowanie) == {"a", "r", "t"}
    assert podsumowanie["zatwierdzenia"] == 2


# --- to, co nie czeka na agenta, rozstrzyga sie przed koncem agentow (rework) ----------

# `p` zostawia zmiane w drzewie, zanim ruszy `diff` (pusty diff to porazka); `k` trwa dluzej niz `d`
DIFF_OBOK_AGENTA = (
    "name: w\nsteps:\n"
    "  p: {skill: robotnik}\n"
    "  d: {system: diff, needs: [p]}\n"
    "  k: {skill: robotnik, needs: [p]}\n")
PADA_BEZ_LISTY = (
    "  a: {skill: planista}\n"
    '  c: {skill: robotnik, needs: [d, a], foreach: "plan.json#x"}\n'
    "  s: {skill: bez_komendy, needs: [c]}\n"
    "  h: {skill: robotnik, needs: [k, s]}\n")
PADA_NA_NOTATCE = (
    "  n: {skill: kronikarz, needs: [d], fanout: 2}\n"
    "  s: {skill: bez_komendy, needs: [n]}\n"
    "  h: {skill: robotnik, needs: [k, s]}\n")


@pytest.mark.parametrize(("reszta", "nieudany", "ruszaja", "pominiete"), [
    (PADA_BEZ_LISTY, "c", {"p", "d", "k"}, {"a", "s", "h"}),
    (PADA_NA_NOTATCE, "n", {"p", "d", "k", "n"}, {"s", "h"})],
    ids=["brak_listy", "notatka_zmiany"])
async def test_porazka_po_kroku_systemowym_pomija_potomka_zanim_skonczy_sie_wolniejszy_agent(
    swiat, wyslane, tmp_path, reszta, nieudany, ruszaja, pominiete,
):
    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, DIFF_OBOK_AGENTA + reszta,
        {**SKILLE_UKLADOW, "kronikarz": SKILLE_NOTATKI["kronikarz"]}, "standardowy",
        agent=Pisarz(opoznienia={"k": 1.0}))

    assert kroki("step_failed") == {nieudany}    # `diff` przeszedl
    assert kroki("step_started") == ruszaja
    assert kroki("step_skipped") == pominiete
    assert agent.kroki == ["p", "k"]
    assert _liczby(podsumowanie) == (len(ruszaja), 2, [])
    assert _pominiete_w_podsumowaniu(podsumowanie) == pominiete
    assert _ostrzega(podsumowanie, nieudany, "błędem")


async def test_przed_startem_ostrzega_o_kroku_ktory_moze_nie_ruszyc_zaleznie_od_czasu_agentow(
    swiat, wyslane, tmp_path,
):
    # `a` konczy sie przed `y`: porazka `m` pomija `t`; przy odwrotnej kolejnosci `t` by ruszyl
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: planista, fanout: 2}\n"
        '  m: {skill: robotnik, needs: [a], foreach: "plan.json#x"}\n'
        "  r: {skill: bez_komendy, needs: [m]}\n"
        "  y: {skill: robotnik}\n"
        "  t: {skill: robotnik, needs: [r, y]}\n")
    skille = {
        "planista": {"produces": ("plan.json",)},
        "bez_komendy": {"needs": ("deploy",)},
        "robotnik": {},
    }

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, skille, "standardowy", agent=Pisarz(opoznienia={"y": 0.5}))

    assert kroki("step_failed") == {"m"}
    assert kroki("step_skipped") == {"r", "t"}
    assert sorted(agent.kroki) == ["a", "a", "y"]
    assert _ostrzega(podsumowanie, "t", "może")


# y -> z to druga droga do `t`: gdy skonczy sie przed `a`, `t` rusza, zanim padnie `m`
DRUGA_DROGA = (
    "name: w\nsteps:\n"
    "  a: {skill: planista, fanout: 2}\n"
    '  m: {skill: robotnik, needs: [a], foreach: "plan.json#x"}\n'
    "  r: {skill: bez_komendy, needs: [m]}\n"
    "  y: {skill: robotnik}\n"
    "  z: {skill: robotnik, needs: [y]}\n"
    "  t: {skill: robotnik, needs: [r, z]}\n")
SKILLE_DRUGIEJ_DROGI = {
    "planista": {"produces": ("plan.json",)},
    "bez_komendy": {"needs": ("deploy",)},
    "robotnik": {},
}


async def test_przed_startem_ostrzega_o_kroku_ktory_rusza_gdy_droga_obok_porazki_skonczy_pierwsza(
    swiat, wyslane, tmp_path,
):
    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, DRUGA_DROGA, SKILLE_DRUGIEJ_DROGI, "standardowy",
        agent=Pisarz(opoznienia={"a": 1.0}))

    assert kroki("step_started") == {"a", "y", "z", "t"}
    assert kroki("step_failed") == {"m"}
    assert sorted(agent.kroki) == ["a", "a", "t", "y", "z"]
    assert _ostrzega(podsumowanie, "t", "może")


async def test_o_kroku_ktorego_liczby_nie_obejmuja_ostrzezenie_mowi_ze_moze_jednak_ruszyc(
    swiat, wyslane, tmp_path,
):
    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, DRUGA_DROGA, SKILLE_DRUGIEJ_DROGI, "standardowy",
        agent=Pisarz(opoznienia={"z": 0.5}))    # `m` pada, zanim skonczy sie druga droga

    assert kroki("step_started") == {"a", "y", "z"}
    assert kroki("step_skipped") == {"r", "t"}
    assert _liczby(podsumowanie) == (len(kroki("step_started")), len(agent.wywolania), [])
    assert _ostrzega(podsumowanie, "t", "może jednak ruszyć")


# --- ktore starty moga sie scigac z porazka (rework 3) ---------------------------------

SKILLE_WYSCIGU = {
    "planista": {"produces": ("plan.json",)},
    "autor_drugiej": {"produces": ("druga.json",)},
    "bez_komendy": {"needs": ("deploy",)},
    "robotnik": {},
}


async def test_dwie_niezalezne_porazki_ostrzegaja_o_kroku_ktory_zalezy_od_tego_ktora_pierwsza(
    swiat, wyslane, tmp_path,
):
    tresc = (
        "name: w\nsteps:\n"
        "  a1: {skill: planista, fanout: 2}\n"
        '  m1: {skill: robotnik, needs: [a1], foreach: "plan.json#x"}\n'
        "  r1: {skill: bez_komendy, needs: [m1]}\n"
        "  a2: {skill: autor_drugiej, fanout: 2}\n"
        '  m2: {skill: robotnik, needs: [a2], foreach: "druga.json#x"}\n'
        "  t: {skill: robotnik, needs: [r1, a2]}\n")

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, SKILLE_WYSCIGU, "standardowy",
        agent=Pisarz(opoznienia={"a2": 0.5}))    # `a1` konczy przed `a2`

    assert kroki("step_failed") == {"m1", "m2"}
    assert kroki("step_skipped") == {"r1", "t"}
    assert sorted(agent.kroki) == ["a1", "a1", "a2", "a2"]
    assert _liczby(podsumowanie) == (3, 5, [])
    assert _ostrzega(podsumowanie, "t", "może")


async def test_ostrzega_o_kroku_ktory_rusza_gdy_tylko_jeden_z_przodkow_porazki_sie_spoznia(
    swiat, wyslane, tmp_path,
):
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: planista, fanout: 2}\n"
        "  b: {skill: robotnik}\n"
        '  m: {skill: robotnik, needs: [a, b], foreach: "plan.json#x"}\n'
        "  r: {skill: bez_komendy, needs: [m]}\n"
        "  z: {skill: robotnik, needs: [b]}\n"
        "  t: {skill: robotnik, needs: [r, z]}\n")

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, SKILLE_WYSCIGU, "standardowy",
        agent=Pisarz(opoznienia={"a": 1.0}))    # `b` i `z` koncza przed `a`

    assert kroki("step_started") == {"a", "b", "z", "t"}
    assert kroki("step_failed") == {"m"}
    assert sorted(agent.kroki) == ["a", "a", "b", "t", "z"]
    assert _liczby(podsumowanie) == (3, 4, [])
    assert _ostrzega(podsumowanie, "t", "może")


async def test_ostrzega_o_kroku_ktory_wypada_gdy_komenda_obok_trwa_dluzej_niz_droga_do_porazki(
    swiat, wyslane, tmp_path,
):
    # `p` zostawia zmiane w drzewie, bez ktorej `diff` pada
    tresc = (
        "name: w\nsteps:\n"
        "  p: {skill: robotnik}\n"
        "  d1: {system: diff, needs: [p]}\n"
        "  d2: {system: check, capability: test, needs: [p]}\n"
        "  a: {skill: planista}\n"
        '  c: {skill: robotnik, needs: [d1, a], foreach: "plan.json#x"}\n'
        "  s: {skill: bez_komendy, needs: [c]}\n"
        "  h: {skill: robotnik, needs: [d2, s]}\n")
    skille = {**SKILLE_WYSCIGU, "planista": {"produces": ("plan.json",), "needs": ("deploy",)}}

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, skille, "standardowy",
        projekt="stack: [python]\ncapabilities:\n  test: \"sh -c 'sleep 1; echo ok'\"\n")

    assert kroki("step_failed") == {"c"}    # `diff` i komenda przeszly
    assert kroki("step_skipped") == {"a", "s", "h"}
    assert agent.kroki == ["p"]
    assert _liczby(podsumowanie) == (4, 2, [])
    assert _ostrzega(podsumowanie, "h", "może")


async def test_ostrzega_gdy_agent_od_ktorego_porazka_zalezy_tylko_posrednio_skonczy_pierwszy(
    swiat, wyslane, tmp_path,
):
    # a -> b -> m: `t` wypada tylko, gdy `a` i `b` skoncza, zanim skonczy `y`
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: robotnik}\n"
        "  b: {skill: planista, needs: [a], fanout: 2}\n"
        '  m: {skill: robotnik, needs: [b], foreach: "plan.json#x"}\n'
        "  r: {skill: bez_komendy, needs: [m]}\n"
        "  y: {skill: robotnik}\n"
        "  t: {skill: robotnik, needs: [r, y]}\n")

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, SKILLE_WYSCIGU, "standardowy",
        agent=Pisarz(opoznienia={"y": 1.0}))

    assert kroki("step_failed") == {"m"}
    assert kroki("step_skipped") == {"r", "t"}
    assert sorted(agent.kroki) == ["a", "b", "b", "y"]
    assert _ostrzega(podsumowanie, "t", "może")


async def test_ostrzega_o_kroku_ktory_nie_czeka_na_mozliwa_porazke_choc_zawsze_ja_wyprzedza(
    swiat, wyslane, tmp_path,
):
    # `t` czeka tylko na `a`, a porazka `m` przychodzi dopiero po `b`: ostrzezenie to przyjety nadmiar
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: robotnik}\n"
        "  b: {skill: robotnik, needs: [a]}\n"
        "  x: {skill: bez_listy}\n"
        '  m: {skill: robotnik, needs: [b, x], foreach: "plan.json#x"}\n'
        "  r: {skill: bez_komendy, needs: [m]}\n"
        "  t: {skill: robotnik, needs: [r, a]}\n")
    skille = {**SKILLE_WYSCIGU, "bez_listy": {"produces": ("plan.json",), "needs": ("deploy",)}}

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, skille, "standardowy")

    assert kroki("step_failed") == {"m"}
    assert sorted(agent.kroki) == ["a", "b", "t"]
    assert _liczby(podsumowanie) == (3, 3, [])
    assert _ostrzega(podsumowanie, "t", "może")


# --- kryterium na grafie: krok nie czeka na mozliwa porazke (rework 4) -----------------

# `f` konczy sie bledem po starcie (notatka zmiany w dwoch wariantach)
SKILLE_KRYTERIUM = {**SKILLE_WYSCIGU, "kronikarz": SKILLE_NOTATKI["kronikarz"]}


def _ostrzega_ze_moze_ruszyc_bez_czekania(podsumowanie: dict, krok: str, na: str) -> bool:
    """Jedno ostrzezenie: dotyczy `krok` i jako przyczyne podaje krok `na`."""
    return any(
        o.startswith(f"krok {krok}: może jednak ruszyć") and f"krok {na}," in o
        for o in podsumowanie["ostrzezenia"])


async def test_ostrzega_o_kroku_i_jego_nastepcy_gdy_wspolny_przodek_porazki_konczy_ostatni(
    swiat, wyslane, tmp_path,
):
    # `b1` i `b2` koncza przed `a`: `f` i `t` staja sie gotowe razem i `t` rusza przed porazka `f`
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: robotnik}\n"
        "  b1: {skill: robotnik}\n"
        "  b2: {skill: robotnik, needs: [b1]}\n"
        "  f: {skill: kronikarz, needs: [a], fanout: 2}\n"
        "  sk: {skill: bez_komendy, needs: [f]}\n"
        "  t: {skill: robotnik, needs: [a, b2, sk]}\n"
        "  d: {skill: robotnik, needs: [t]}\n")

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, SKILLE_KRYTERIUM, "standardowy",
        agent=Pisarz(opoznienia={"a": 1.0}))

    assert kroki("step_started") == {"a", "b1", "b2", "f", "t"}
    assert kroki("step_failed") == {"f"}
    assert kroki("step_skipped") == {"sk", "d"}
    assert sorted(agent.kroki) == ["a", "b1", "b2", "t"]
    assert _ostrzega_ze_moze_ruszyc_bez_czekania(podsumowanie, "t", "f")
    assert _ostrzega_ze_moze_ruszyc_bez_czekania(podsumowanie, "d", "f")


async def test_ostrzega_o_kroku_ktorego_los_zalezy_od_tego_ktora_bramka_stanie_pierwsza(
    swiat, wyslane, tmp_path,
):
    # `b` konczy po `a`, wiec czlowiek dostaje najpierw bramke `g`, choc `h` stoi w pliku wyzej
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: robotnik}\n"
        "  b: {skill: robotnik}\n"
        "  h: {skill: robotnik, needs: [b], approval: true}\n"
        "  g: {skill: robotnik, needs: [a], approval: true}\n"
        "  k: {skill: bez_komendy, needs: [g]}\n"
        "  f: {skill: kronikarz, needs: [h], fanout: 2}\n"
        "  sk: {skill: bez_komendy, needs: [f]}\n"
        "  t: {skill: robotnik, needs: [sk, k]}\n")

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, SKILLE_KRYTERIUM, "standardowy",
        agent=Pisarz(opoznienia={"b": 1.0}), decyzja=("g", "h"))

    assert kroki("step_started") == {"a", "b", "g", "h", "f", "t"}
    assert kroki("step_failed") == {"f"}
    assert kroki("step_skipped") == {"k", "sk"}
    assert sorted(agent.kroki) == ["a", "b", "g", "h", "t"]
    assert _ostrzega_ze_moze_ruszyc_bez_czekania(podsumowanie, "t", "f")


async def test_nie_ostrzega_o_kroku_za_pominietym_ktory_czeka_tez_bezposrednio_na_porazke(
    swiat, wyslane, tmp_path,
):
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: robotnik}\n"
        "  f: {skill: kronikarz, needs: [a], fanout: 2}\n"
        "  sk: {skill: bez_komendy, needs: [f]}\n"
        "  t: {skill: robotnik, needs: [sk, f]}\n")

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, SKILLE_KRYTERIUM, "standardowy")

    assert kroki("step_started") == {"a", "f"}
    assert kroki("step_failed") == {"f"}
    assert kroki("step_skipped") == {"sk", "t"}
    assert agent.kroki == ["a"]
    assert not _ostrzega(podsumowanie, "t", "może")


async def test_ostrzega_gdy_droga_do_porazki_wiedzie_przez_wylaczonego_autora_wejscia_kroku(
    swiat, wyslane, tmp_path,
):
    # `x.md` dla `t` daje tez `q`, wiec na wylaczonego `p` ani na `f` przed nim `t` nie czeka
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: planista}\n"
        '  f: {skill: kronikarz, needs: [a], foreach: "plan.json#x"}\n'
        "  p: {skill: autor_x, needs: [f], optional: true}\n"
        "  sk: {skill: bez_komendy, needs: [p]}\n"
        "  q: {skill: autor_x}\n"
        "  t: {skill: czytelnik, needs: [sk, q]}\n")
    skille = {
        **SKILLE_KRYTERIUM,
        "autor_x": {"produces": ("x.md",)},
        "czytelnik": {"consumes": ("x.md",)},
    }

    podsumowanie, agent, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, skille, "szybki",
        agent=PisarzPozycji(opoznienia={"q": 1.0}))    # `f` pada, zanim skonczy `q`

    assert kroki("step_started") == {"a", "q", "f"}
    assert kroki("step_failed") == {"f"}
    assert kroki("step_skipped") == {"p", "sk", "t"}
    assert sorted(agent.kroki) == ["a", "q"]
    assert _ostrzega(podsumowanie, "t", "może nie ruszyć", "krok f,")


# --- ostrzezenia: polaczenie i bez powtorzen (rework) ----------------------------------


async def test_notatka_zmiany_po_liscie_od_kroku_z_lista_to_pewny_blad_a_nie_tylko_mozliwy(
    swiat, wyslane, tmp_path,
):
    tresc = (
        "name: w\nsteps:\n"
        "  a: {skill: planista}\n"
        '  b: {skill: autor_drugiej, needs: [a], foreach: "plan.json#x"}\n'
        '  c: {skill: kronikarz, needs: [b], foreach: "druga.json#x"}\n')
    skille = {
        "planista": {"produces": ("plan.json",)},
        "autor_drugiej": {"produces": ("druga.json",)},
        "kronikarz": SKILLE_NOTATKI["kronikarz"],
    }

    podsumowanie, _, kroki = await _liczby_i_przebieg(
        swiat, tmp_path, tresc, skille, "standardowy", agent=PisarzWariantow(("p1",)))

    assert kroki("step_started") == {"a", "b", "c"}
    assert kroki("step_failed") == {"c"}
    assert _liczby(podsumowanie) == (3, 1, ["b"])
    assert _ostrzega(podsumowanie, "c", "notatką zmiany", "zakończy się błędem")


async def test_o_braku_listy_dla_kroku_ostrzega_sie_tylko_raz(swiat, wyslane):
    presety = await _podsumowanie(
        swiat, LISTA_BEZ_CAPABILITY,
        {"planista": {"produces": ("plan.json",), "needs": ("deploy",)}, "robotnik": {}})

    o_kroku = [o for o in presety["standardowy"]["ostrzezenia"] if o.startswith("krok c:")]
    assert len(o_kroku) == 1, o_kroku
