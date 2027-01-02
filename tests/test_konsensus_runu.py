"""HAR-215: odczyt konsensusu kroku `GET /api/runs/{run_id}/konsensus/{step_id}` (TDD).

Zdarzenia wysyla test jak runner (`POST /api/events`), K i N czyta prawdziwa operacja runnera
z `workflow.yaml` w katalogu runu. Werdykty biora sie ze zdarzen konca wariantow, status kroku
z zapisanych wierszy krokow. Brak danych to null, nigdy zgadywanie i nigdy 500.
"""
# ruff: noqa: F811  (fixtures `swiat` i `katalog_runow` uzywane jako argumenty testow)
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select, update

from cockpit.api import bus
from cockpit.db.models import Event, Run, RunStatus, StepRun, StepStatus
from test_artefakty_api import _artefakt_na_dysku, _utworz_run, katalog_runow
from test_ingest_context_manifest import wpis
from test_projekty_zmiana import swiat

FIXTURY_Z_INNYCH_TESTOW = (swiat, katalog_runow)

KROK = "recenzja"
WORKFLOW = """name: w
steps:
  recenzja: {skill: recenzent, fanout: 3, consensus: 2}
  scal: {skill: programista, needs: [recenzja]}
"""
TOKEN_A = {"Authorization": "Bearer token-a"}
BEZ_POL_MANIFESTU = {"model": None, "backend": None, "sciezka": None}


async def _run(swiat, katalog_runow, workflow: str | None = WORKFLOW) -> str:
    run_id = await _utworz_run(swiat, swiat.tenant_a, swiat.runner_a)
    if workflow is not None:
        _artefakt_na_dysku(katalog_runow, run_id, "workflow.yaml", workflow.encode())
    return run_id


async def _wyslij(swiat, run_id, kind, agent_id, *, step_id=KROK, **pola):
    return await swiat.nowy_klient().post(
        "/api/events", headers=TOKEN_A,
        json={"run_id": run_id, "event_id": str(uuid.uuid4()), "kind": kind, "step_id": step_id,
              "agent_id": agent_id, **pola})


async def _ok(swiat, run_id, kind, agent_id, **pola) -> None:
    odp = await _wyslij(swiat, run_id, kind, agent_id, **pola)
    assert odp.status_code == 200, odp.text


def _pola_manifestu(agent_id: str) -> dict:
    return {"model_profilu": f"model-{agent_id}", "backend": "claude",
            "artefakt": f"{KROK}/agent_{agent_id}/verdict.md"}


async def _wariant(
    swiat, run_id, agent_id, werdykt=None, koniec="step_finished", *, attempt=1, pola=True,
    tekst="",
) -> None:
    await _ok(swiat, run_id, "step_started", agent_id, attempt=attempt)
    await _ok(swiat, run_id, "context_manifest", agent_id, attempt=attempt, manifest=[wpis()],
              **(_pola_manifestu(agent_id) if pola else {}))
    if koniec is not None:
        dodatkowe = {} if werdykt is None else {"verdict": werdykt}
        await _ok(swiat, run_id, koniec, agent_id, attempt=attempt, text=tekst, **dodatkowe)


async def _pobierz(swiat, run_id, step_id=KROK, user=None):
    klient = await swiat.zalogowany(user or swiat.wlasciciel_a)
    return await klient.get(f"/api/runs/{run_id}/konsensus/{step_id}")


async def _konsensus(swiat, run_id) -> dict:
    odp = await _pobierz(swiat, run_id)
    assert odp.status_code == 200, odp.text
    return odp.json()


def _po_agencie(dane: dict, pole: str) -> dict:
    assert len({w["agent_id"] for w in dane["warianty"]}) == len(dane["warianty"])
    return {w["agent_id"]: w[pole] for w in dane["warianty"]}


async def _trzy(swiat, katalog_runow, werdykty, koniec="step_finished") -> str:
    run_id = await _run(swiat, katalog_runow)
    for agent_id, werdykt in zip(("a1", "a2", "a3"), werdykty):
        await _wariant(swiat, run_id, agent_id, werdykt, koniec)
    return run_id


def _odmowa_nieznany(odp) -> None:
    assert odp.status_code == 404, odp.text
    assert odp.json()["detail"] != "Not Found"   # odmowa trasy, a nie brak trasy


# --- zdarzenie od runnera -------------------------------------------------------------------------

GRANICE = {"model_profilu": 200, "backend": 64, "artefakt": 500}


async def _dane_zdarzen(swiat) -> list:
    async with swiat.maker() as s:
        return list((await s.execute(select(Event.dane).order_by(Event.seq))).scalars())


async def test_kokpit_zapisuje_model_backend_i_sciezke_artefaktu_w_danych_manifestu(
    swiat, katalog_runow,
):
    run_id = await _run(swiat, katalog_runow)

    await _ok(swiat, run_id, "context_manifest", "a1", manifest=[wpis()], **_pola_manifestu("a1"))

    assert await _dane_zdarzen(swiat) == [{"manifest": [wpis()], **_pola_manifestu("a1")}]


@pytest.mark.parametrize("pole", list(GRANICE))
async def test_pole_manifestu_rowne_limitowi_jest_przyjete_a_o_jeden_dluzsze_odrzucone_bez_zapisu(
    swiat, katalog_runow, pole,
):
    run_id = await _run(swiat, katalog_runow)
    na_granicy = "x" * GRANICE[pole]

    odp = await _wyslij(swiat, run_id, "context_manifest", "a1", **{pole: na_granicy + "x"})

    assert odp.status_code == 422, odp.text
    assert await _dane_zdarzen(swiat) == []

    await _ok(swiat, run_id, "context_manifest", "a1", **{pole: na_granicy})

    assert await _dane_zdarzen(swiat) == [{pole: na_granicy}]


@pytest.mark.parametrize("pole", list(GRANICE))
@pytest.mark.parametrize("rodzaj", ["step_finished", "step_failed", "step_started", "output"])
async def test_pole_manifestu_w_innym_rodzaju_zdarzenia_jest_odrzucone_bez_zapisu(
    swiat, katalog_runow, rodzaj, pole,
):
    run_id = await _run(swiat, katalog_runow)

    odp = await _wyslij(swiat, run_id, rodzaj, "a1", **{pole: "x"})

    assert odp.status_code == 422, odp.text
    assert await _dane_zdarzen(swiat) == []


# --- odczyt konsensusu ----------------------------------------------------------------------------

async def test_dwa_z_trzech_zgodnych_daje_krok_zdany_i_trzy_warianty_z_pelnymi_danymi(
    swiat, katalog_runow,
):
    run_id = await _trzy(swiat, katalog_runow, ["APPROVE", "APPROVE", "REJECT"])

    dane = await _konsensus(swiat, run_id)

    assert {k: dane[k] for k in ("step_id", "k", "n", "status", "zgodne")} == {
        "step_id": KROK, "k": 2, "n": 3, "status": "zdany", "zgodne": 2}
    assert sorted(dane["warianty"], key=lambda w: w["agent_id"]) == [
        {"agent_id": a, "model": f"model-{a}", "backend": "claude", "werdykt": werdykt,
         "powod": None, "sciezka": f"{KROK}/agent_{a}/verdict.md", "odstaje": odstaje}
        for a, werdykt, odstaje in (
            ("a1", "APPROVE", False), ("a2", "APPROVE", False), ("a3", "REJECT", True))]


@pytest.mark.parametrize(("werdykty", "zgodne", "odstaje"), [
    pytest.param(["APPROVE", "APPROVE", "APPROVE"], 3, [False, False, False], id="wszyscy-zgodni"),
    pytest.param(["APPROVE", "REJECT", "ESCALATE"], 1, [None, None, None], id="remis-trzech"),
    pytest.param(["APPROVE", "REJECT", None], 1, [None, None, None], id="remis-i-brak"),
    pytest.param(["APPROVE", "approve", "REJECT"], 2, [False, False, True], id="wielkosc-liter"),
    pytest.param(["STRASSE", "straße", "REJECT"], 2, [False, False, True], id="eszet"),
    pytest.param(["APPROVE", "APPROVE", None], 2, [False, False, None], id="jeden-brak"),
    pytest.param(["REJECT", None, None], 1, [False, None, None], id="jeden-glos"),
    pytest.param([None, None, None], None, [None, None, None], id="brak-werdyktow"),
])
async def test_zgodnosc_i_odstawanie_licza_sie_tylko_ze_znanych_werdyktow(
    swiat, katalog_runow, werdykty, zgodne, odstaje,
):
    run_id = await _trzy(swiat, katalog_runow, werdykty)

    dane = await _konsensus(swiat, run_id)

    assert dane["zgodne"] == zgodne
    assert _po_agencie(dane, "odstaje") == dict(zip(("a1", "a2", "a3"), odstaje))
    assert _po_agencie(dane, "werdykt") == dict(zip(("a1", "a2", "a3"), werdykty))


@pytest.mark.parametrize(("werdykty", "koniec", "status"), [
    # status z zapisanych wierszy kroku: werdykty mowia co innego niz stan i wygrywa stan
    (["APPROVE", "REJECT", "ESCALATE"], "step_finished", "zdany"),
    (["APPROVE", "APPROVE", "APPROVE"], "step_failed", "nieudany"),
    ([None, None, None], None, "w_toku"),
])
async def test_status_kroku_pochodzi_z_zapisanego_stanu_a_nie_z_liczenia_werdyktow(
    swiat, katalog_runow, werdykty, koniec, status,
):
    run_id = await _trzy(swiat, katalog_runow, werdykty, koniec)

    assert (await _konsensus(swiat, run_id))["status"] == status


async def test_wariant_nieudany_niesie_werdykt_i_powod_porazki(swiat, katalog_runow):
    run_id = await _run(swiat, katalog_runow)
    for agent_id in ("a1", "a2", "a3"):
        await _wariant(swiat, run_id, agent_id, "REJECT", "step_failed",
                       tekst=f"powod {agent_id}")

    dane = await _konsensus(swiat, run_id)

    assert _po_agencie(dane, "werdykt") == {a: "REJECT" for a in ("a1", "a2", "a3")}
    assert _po_agencie(dane, "powod") == {a: f"powod {a}" for a in ("a1", "a2", "a3")}


async def test_wariant_bez_manifestu_jest_na_liscie_z_brakami_zamiast_zgadywanych_wartosci(
    swiat, katalog_runow,
):
    run_id = await _run(swiat, katalog_runow)
    await _wariant(swiat, run_id, "a1", "APPROVE")
    await _ok(swiat, run_id, "step_started", "a2", attempt=1)
    await _ok(swiat, run_id, "step_failed", "a2", attempt=1, text="wyjątek")

    dane = await _konsensus(swiat, run_id)

    (a2,) = [w for w in dane["warianty"] if w["agent_id"] == "a2"]
    assert a2 == {"agent_id": "a2", **BEZ_POL_MANIFESTU, "werdykt": None, "powod": "wyjątek",
                  "odstaje": None}


async def test_stary_run_bez_nowych_pol_w_manifescie_pokazuje_braki_bez_bledu(swiat, katalog_runow):
    run_id = await _run(swiat, katalog_runow)
    for agent_id in ("a1", "a2", "a3"):
        await _wariant(swiat, run_id, agent_id, "APPROVE", pola=False)

    dane = await _konsensus(swiat, run_id)

    assert [{k: w[k] for k in BEZ_POL_MANIFESTU} for w in dane["warianty"]] == [
        BEZ_POL_MANIFESTU] * 3


async def test_pokazana_jest_tylko_ostatnia_proba_kroku_bez_danych_z_poprzedniej(
    swiat, katalog_runow,
):
    run_id = await _run(swiat, katalog_runow)
    for agent_id in ("a1", "a2", "a3"):
        await _wariant(swiat, run_id, agent_id, "REJECT", "step_failed", tekst="stary powod")
    await _wariant(swiat, run_id, "a1", "APPROVE", attempt=2)
    await _wariant(swiat, run_id, "a2", None, attempt=2, pola=False)

    dane = await _konsensus(swiat, run_id)

    assert _po_agencie(dane, "werdykt") == {"a1": "APPROVE", "a2": None}
    assert _po_agencie(dane, "model") == {"a1": "model-a1", "a2": None}
    assert _po_agencie(dane, "sciezka") == {"a1": f"{KROK}/agent_a1/verdict.md", "a2": None}
    assert _po_agencie(dane, "powod") == {"a1": None, "a2": None}
    assert (dane["status"], dane["zgodne"]) == ("zdany", 1)


async def _warianty_o_stanach(swiat, run_id, stany) -> None:
    """`stany` to (werdykt, zdarzenie konca) kolejnych wariantow a1, a2, ..."""
    for nr, (werdykt, koniec) in enumerate(stany, 1):
        await _wariant(swiat, run_id, f"a{nr}", werdykt, koniec)


ZDANY_A = ("APPROVE", "step_finished")
NIEUDANY_A = ("APPROVE", "step_failed")
ZDANY_R = ("REJECT", "step_finished")
NIEUDANY_R = ("REJECT", "step_failed")


@pytest.mark.parametrize(("stany", "status", "zgodne", "odstaje"), [
    pytest.param([ZDANY_A, ZDANY_A, NIEUDANY_R], "zdany", 2, [False, False, True],
                 id="nieudany-z-innym-werdyktem-odstaje"),
    pytest.param([ZDANY_A, ZDANY_A, NIEUDANY_R, NIEUDANY_R, NIEUDANY_R], "zdany", 2,
                 [False, False, True, True, True], id="liczniejsi-nieudani-nie-przeglosuja-zdanych"),
    pytest.param([ZDANY_A, ZDANY_A, NIEUDANY_A], "zdany", 2, [False, False, False],
                 id="nieudany-z-tym-samym-werdyktem-nie-liczy-sie-do-zgodnych"),
    pytest.param([ZDANY_A, ZDANY_R, NIEUDANY_R], "zdany", 1, [None, None, None],
                 id="remis-zdanych-nieudany-go-nie-rozstrzyga"),
    pytest.param([NIEUDANY_A, NIEUDANY_R, NIEUDANY_R], "nieudany", None, [None, None, None],
                 id="bez-zdanego-wariantu-nie-ma-zgodnosci"),
])
async def test_zgodnosc_liczy_sie_z_werdyktow_zdanych_wariantow_a_odstaje_kazdy_wobec_niej(
    swiat, katalog_runow, stany, status, zgodne, odstaje,
):
    run_id = await _run(swiat, katalog_runow, WORKFLOW.replace("fanout: 3", f"fanout: {len(stany)}"))
    await _warianty_o_stanach(swiat, run_id, stany)

    dane = await _konsensus(swiat, run_id)

    assert (dane["status"], dane["zgodne"]) == (status, zgodne)
    assert _po_agencie(dane, "odstaje") == {f"a{nr}": o for nr, o in enumerate(odstaje, 1)}


@pytest.mark.parametrize(("workflow", "status"), [
    pytest.param(WORKFLOW, "zdany", id="z-consensus"),
    pytest.param(WORKFLOW.replace(", consensus: 2", ""), "nieudany", id="sam-fanout"),
])
async def test_krok_z_czescia_wariantow_nieudanych_zdaje_tylko_gdy_ma_consensus(
    swiat, katalog_runow, workflow, status,
):
    run_id = await _run(swiat, katalog_runow, workflow)
    await _warianty_o_stanach(swiat, run_id, [ZDANY_A, ZDANY_A, NIEUDANY_R])

    assert (await _konsensus(swiat, run_id))["status"] == status


async def test_zwykly_krok_z_jednym_agentem_ktory_biegl_nie_ma_konsensusu(swiat, katalog_runow):
    run_id = await _run(swiat, katalog_runow)
    await _ok(swiat, run_id, "step_started", "scal", step_id="scal", attempt=1)
    await _ok(swiat, run_id, "step_finished", "scal", step_id="scal", attempt=1)
    async with swiat.maker() as s:
        agenci = (await s.execute(select(StepRun.agent_id).where(
            StepRun.run_id == run_id, StepRun.step_id == "scal"))).scalars().all()
    assert agenci == ["scal"]

    _odmowa_nieznany(await _pobierz(swiat, run_id, "scal"))


async def test_warianty_sa_ulozone_po_numerze_wiec_drugi_stoi_przed_dziesiatym(
    swiat, katalog_runow,
):
    run_id = await _run(swiat, katalog_runow, WORKFLOW.replace("fanout: 3", "fanout: 10"))
    for nr in range(10, 0, -1):
        await _wariant(swiat, run_id, f"a{nr}", "APPROVE")

    dane = await _konsensus(swiat, run_id)

    assert [w["agent_id"] for w in dane["warianty"]] == [f"a{nr}" for nr in range(1, 11)]


async def test_krok_foreach_ma_tyle_wariantow_ile_pozycji_listy_a_nie_domyslny_fanout(
    swiat, katalog_runow,
):
    workflow = 'name: w\nsteps:\n  recenzja: {skill: recenzent, foreach: "plan.json#zadania"}\n'
    run_id = await _run(swiat, katalog_runow, workflow)
    await _warianty_o_stanach(swiat, run_id, [ZDANY_A, ZDANY_A])

    dane = await _konsensus(swiat, run_id)

    assert (dane["k"], dane["n"]) == (None, 2)


async def test_run_z_presetem_szybkim_pokazuje_k_i_n_po_nalozeniu_presetu_a_nie_z_pliku(
    swiat, katalog_runow,
):
    run_id = await _run(swiat, katalog_runow)
    async with swiat.maker() as s:
        await s.execute(update(Run).where(Run.id == run_id).values(preset="szybki"))
        await s.commit()
    await _wariant(swiat, run_id, KROK, "APPROVE")     # fanout 1: agent to sam krok

    dane = await _konsensus(swiat, run_id)

    assert (dane["k"], dane["n"]) == (1, 1)


@pytest.mark.parametrize("workflow", [None, "steps: [\n"], ids=["brak-pliku", "zepsuty-yaml"])
async def test_nieodczytana_definicja_runu_daje_puste_k_i_n_ale_warianty_zostaja(
    swiat, katalog_runow, workflow,
):
    run_id = await _run(swiat, katalog_runow, workflow)
    await _wariant(swiat, run_id, "a1", "APPROVE")

    dane = await _konsensus(swiat, run_id)

    assert (dane["k"], dane["n"]) == (None, None)
    assert _po_agencie(dane, "werdykt") == {"a1": "APPROVE"}


async def test_przy_runnerze_offline_warianty_sa_widoczne_a_k_i_n_to_brak(swiat, katalog_runow):
    run_id = await _trzy(swiat, katalog_runow, ["APPROVE", "APPROVE", "REJECT"])
    bus.mark_runner_disconnected(swiat.runner_a)

    dane = await _konsensus(swiat, run_id)

    assert (dane["k"], dane["n"], dane["zgodne"]) == (None, None, 2)
    assert len(dane["warianty"]) == 3


# --- dostep i zespoly -----------------------------------------------------------------------------

async def test_obserwator_zespolu_widzi_konsensus(swiat, katalog_runow):
    run_id = await _trzy(swiat, katalog_runow, ["APPROVE"] * 3)

    odp = await _pobierz(swiat, run_id, user=swiat.obserwator_a)

    assert odp.status_code == 200, odp.text


async def test_niezalogowany_nie_widzi_konsensusu(swiat, katalog_runow):
    run_id = await _trzy(swiat, katalog_runow, ["APPROVE"] * 3)

    odp = await swiat.nowy_klient().get(f"/api/runs/{run_id}/konsensus/{KROK}")

    assert odp.status_code == 401


async def test_czlonek_innego_zespolu_nie_widzi_konsensusu_runu_a_jego_runner_nie_jest_pytany(
    swiat, katalog_runow,
):
    run_id = await _trzy(swiat, katalog_runow, ["APPROVE"] * 3)
    swiat.runner.wywolania.clear()

    odp = await _pobierz(swiat, run_id, user=swiat.wlasciciel_b)

    _odmowa_nieznany(odp)
    assert "APPROVE" not in odp.text
    assert swiat.runner.wywolania == []


async def test_nieistniejacy_run_i_krok_bez_wariantow_to_404(swiat, katalog_runow):
    run_id = await _trzy(swiat, katalog_runow, ["APPROVE"] * 3)

    _odmowa_nieznany(await _pobierz(swiat, "nie-ma-takiego-runu"))
    _odmowa_nieznany(await _pobierz(swiat, run_id, "scal"))


async def test_wiersze_i_zdarzenia_obcego_zespolu_nie_wchodza_do_konsensusu(swiat, katalog_runow):
    run_id = await _trzy(swiat, katalog_runow, ["APPROVE", "APPROVE", "REJECT"])
    async with swiat.maker() as s:
        s.add(StepRun(tenant_id=swiat.tenant_b, run_id=run_id, step_id=KROK, agent_id="a9",
                      attempt=1, status=StepStatus.failed))
        for seq, agent_id in ((100, "a9"), (101, "a3")):
            s.add(Event(tenant_id=swiat.tenant_b, run_id=run_id, seq=seq, step_id=KROK,
                        agent_id=agent_id, kind="step_finished", attempt=1,
                        dane={"verdict": "OBCY"}))
        await s.commit()

    dane = await _konsensus(swiat, run_id)

    assert _po_agencie(dane, "werdykt") == {"a1": "APPROVE", "a2": "APPROVE", "a3": "REJECT"}
    assert dane["status"] == "zdany"


# --- graf runu ------------------------------------------------------------------------------------

async def test_graf_runu_mowi_ktory_krok_ma_konsensus(swiat, katalog_runow):
    run_id = await _run(swiat, katalog_runow)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await klient.get(f"/api/runs/{run_id}/graf")

    assert odp.status_code == 200, odp.text
    assert {k["id"]: k["consensus"] for k in odp.json()} == {KROK: 2, "scal": None}


# --- HAR-320: wynik runu z krokiem o spelnionym konsensusie ---------------------------------------

MIESZANE = [ZDANY_A, ZDANY_A, NIEUDANY_R]


async def _zakoncz(swiat, run_id, **pola) -> Run:
    await _ok(swiat, run_id, "run_finished", "run", step_id="run", **pola)
    async with swiat.maker() as s:
        return (await s.execute(select(Run).where(Run.id == run_id))).scalar_one()


async def test_krok_ze_spelnionym_konsensusem_nie_oblewa_runu_mimo_nieudanego_wariantu(
    swiat, katalog_runow,
):
    run_id = await _run(swiat, katalog_runow)
    await _warianty_o_stanach(swiat, run_id, MIESZANE)

    run = await _zakoncz(swiat, run_id, kroki_z_konsensusem=[KROK])

    assert run.status == RunStatus.to_accept


@pytest.mark.parametrize("pola", [
    pytest.param({}, id="starszy-runner-bez-listy"),
    pytest.param({"kroki_z_konsensusem": ["scal"]}, id="lista-z-innym-krokiem"),
])
async def test_nieudany_wariant_oblewa_run_gdy_runner_nie_zglosil_konsensusu_kroku(
    swiat, katalog_runow, pola,
):
    run_id = await _run(swiat, katalog_runow)
    await _warianty_o_stanach(swiat, run_id, MIESZANE)

    assert (await _zakoncz(swiat, run_id, **pola)).status == RunStatus.failed


async def test_zgloszony_konsensus_bez_zadnego_zdanego_wariantu_w_tym_kroku_nie_zdaje_runu(
    swiat, katalog_runow,
):
    run_id = await _run(swiat, katalog_runow)
    await _warianty_o_stanach(swiat, run_id, [NIEUDANY_R] * 3)
    await _ok(swiat, run_id, "step_finished", "scal", step_id="scal", attempt=1)   # inny krok

    assert (await _zakoncz(swiat, run_id, kroki_z_konsensusem=[KROK])).status == RunStatus.failed


async def test_zdany_wariant_z_wczesniejszej_proby_nie_jest_dowodem_spelnionego_konsensusu(
    swiat, katalog_runow,
):
    run_id = await _run(swiat, katalog_runow)
    await _warianty_o_stanach(swiat, run_id, MIESZANE)
    for agent_id in ("a1", "a2", "a3"):
        await _wariant(swiat, run_id, agent_id, "REJECT", "step_failed", attempt=2)

    assert (await _zakoncz(swiat, run_id, kroki_z_konsensusem=[KROK])).status == RunStatus.failed


async def test_inny_nieudany_krok_oblewa_run_a_powod_nie_wymienia_kroku_ze_zdanym_konsensusem(
    swiat, katalog_runow,
):
    run_id = await _run(swiat, katalog_runow)
    await _warianty_o_stanach(swiat, run_id, MIESZANE)
    await _ok(swiat, run_id, "step_failed", "scal", step_id="scal", attempt=1, text="padl")

    run = await _zakoncz(swiat, run_id, kroki_z_konsensusem=[KROK])

    assert run.status == RunStatus.failed
    assert "scal" in run.reason
    assert KROK not in run.reason


async def test_porazka_zgloszona_przez_silnik_oblewa_run_mimo_konsensusu_kroku_o_nazwie_walidacja(
    swiat, katalog_runow,
):
    run_id = await _run(swiat, katalog_runow)
    await _ok(swiat, run_id, "step_finished", "a1", step_id="walidacja", attempt=1)
    # pseudokrok silnika: ten sam step_id, bez agenta
    await _ok(swiat, run_id, "step_failed", "", step_id="walidacja", bez_agenta=True,
              text="reviewer_readonly")

    run = await _zakoncz(swiat, run_id, kroki_z_konsensusem=["walidacja"])

    assert run.status == RunStatus.failed


@pytest.mark.parametrize("rodzaj", ["step_finished", "step_failed", "output"])
async def test_lista_krokow_z_konsensusem_poza_koncem_runu_jest_odrzucona_bez_zapisu(
    swiat, katalog_runow, rodzaj,
):
    run_id = await _run(swiat, katalog_runow)

    odp = await _wyslij(swiat, run_id, rodzaj, "a1", kroki_z_konsensusem=[KROK])

    assert odp.status_code == 422, odp.text
    assert "run_finished" in odp.text
    assert await _dane_zdarzen(swiat) == []
