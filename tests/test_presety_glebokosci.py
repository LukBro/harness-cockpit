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


async def test_szybki_z_konsensusem_wiekszym_niz_jeden_nie_startuje(tmp_path):
    s = swiat_runu(
        tmp_path, [K("a", extra=", fanout: 3, consensus: 2")],
        opcje_skilli={"a": {"produces": ["a.md"]}})
    agent = Szpieg()

    zdarzenia = await uruchom(s, agent, polecenie=_z_presetem(s, "szybki"))

    assert "consensus_ponad_fanout" in sprawdz_blad_przed_startem(zdarzenia)
    assert agent.wywolania == []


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
    return {n: {pole: list(w) for pole, w in opcje.items()} for n, opcje in skille.items()}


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


async def test_wznowienie_waliduje_workflow_po_nalozeniu_presetu_zanim_zuzyje_decyzje(tmp_path):
    s, checkpoint = await _run_na_bramce(tmp_path, "szybki")
    kopia = s.katalog_runu / "workflow.yaml"
    kopia.write_text(kopia.read_text().replace("fanout: 3", "fanout: 3, consensus: 2"))
    przed = checkpoint.read_bytes()
    agent = Szpieg()

    zdarzenia = await _decyzja(s, "zgoda", agent)

    _bez_startu_i_bez_zapisu(zdarzenia, agent, checkpoint, przed)
    assert "consensus_ponad_fanout" in zdarzenia[-1]["text"]


async def test_nieudane_wznowienie_bramki_w_szybkim_zamyka_dokladnie_ten_wiersz_ktory_czekal(
    tmp_path,
):
    s = swiat_runu(tmp_path, [K("zgoda", extra=", approval: true, fanout: 3")])
    przed = await uruchom(s, Szpieg(), polecenie=_z_presetem(s, "szybki"))
    czekajacy = jedno(przed, "step_waiting", "zgoda")   # jeden wariant, nie trzy
    kopia = s.katalog_runu / "workflow.yaml"
    kopia.write_text(kopia.read_text().replace("fanout: 3", "fanout: 3, consensus: 2"))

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
    ("szybki", 422, 0), ("standardowy", 200, 1)])
async def test_start_z_workflow_waliduje_workflow_po_nalozeniu_presetu(
    swiat, wyslane, preset, kod, liczba_runow,
):
    _projekt_z_workflow(
        swiat, "name: w\nsteps:\n  a: {skill: s, fanout: 3, consensus: 2}\n",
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


def test_powod_pominiecia_presetem_ma_te_sama_nazwe_w_silniku_i_w_kokpicie():
    from cockpit.services.pokrycie import PowodPominiecia as WKokpicie
    from runner.graf import PowodPominiecia as WSilniku

    assert WKokpicie(WYLACZONY) == WSilniku(WYLACZONY)


def test_krok_opcjonalny_nie_dostaje_juz_ostrzezenia_ze_pole_nie_ma_skutku(tmp_path):
    from cockpit.services.workflow_walidacja import waliduj_workflow

    s = swiat_runu(tmp_path, [K("a", extra=", optional: true")])
    workflow = _szkic((s.repo / ".cockpit" / "workflows" / "w.yaml").read_text())

    assert waliduj_workflow(workflow, rozstrzygnij_rejestr(s.repo, s.dom), s.dom) == []
