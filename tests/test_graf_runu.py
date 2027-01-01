"""HAR-213: zależności kroków runu - `GET /api/runs/{run_id}/graf` -> `[{"id", "needs"}]`.

Definicja pochodzi z `workflow.yaml` w katalogu runu (ta wersja, na której run wystartował),
czytanego przez runnera. Brak danych to błąd z kodem HTTP, nigdy pusta lista ani `needs: []`.
Prawdziwa aplikacja i prawdziwa operacja runnera na plikach w katalogu testu.
"""
from __future__ import annotations

import pytest

from cockpit.api import bus
from runner import operacje
from test_artefakty_api import TRESC_SEKRETNA, _artefakt_na_dysku, _utworz_run, katalog_runow
from test_projekty_zmiana import swiat

FIXTURY_Z_INNYCH_TESTOW = (swiat, katalog_runow)

WORKFLOW = """name: w
steps:
  plan:
    skill: planista
  testy:
    skill: tester
  scal:
    skill: programista
    needs: [plan, testy]
"""
GRAF = [{"id": "plan", "needs": [], "consensus": None},
        {"id": "testy", "needs": [], "consensus": None},
        {"id": "scal", "needs": ["plan", "testy"], "consensus": None}]


async def _run_z_definicja(swiat, katalog_runow, tresc: str | None = WORKFLOW) -> str:
    run_id = await _utworz_run(swiat, swiat.tenant_a, swiat.runner_a)
    if tresc is not None:
        _artefakt_na_dysku(katalog_runow, run_id, "workflow.yaml", tresc.encode())
    return run_id


def _bez_danych(odp, kod: int) -> None:
    """Odmowa trasy z opisem, a nie lista (pusta ani z pustymi `needs`)."""
    assert odp.status_code == kod, odp.text
    tresc = odp.json()
    assert isinstance(tresc, dict) and tresc["detail"], tresc
    assert tresc["detail"] != "Not Found"   # odmowa trasy, a nie brak trasy


async def test_zaleznosci_krokow_pochodza_z_definicji_zapisanej_w_katalogu_runu(
    swiat, katalog_runow,
):
    run_id = await _run_z_definicja(swiat, katalog_runow)
    # kopia robocza ma juz inna wersje tego workflow: nie wolno jej czytac
    (swiat.korzen / ".cockpit" / "workflows").mkdir()
    (swiat.korzen / ".cockpit" / "workflows" / "w.yaml").write_text(
        "name: w\nsteps:\n  inny:\n    skill: x\n", encoding="utf-8")
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await klient.get(f"/api/runs/{run_id}/graf")

    assert odp.status_code == 200, odp.text
    assert odp.json() == GRAF
    assert swiat.runner.wywolania == [
        (swiat.runner_a, "read_artifact", {"run_id": run_id, "sciezka": "workflow.yaml"})]


async def test_obserwator_zespolu_widzi_zaleznosci_krokow(swiat, katalog_runow):
    run_id = await _run_z_definicja(swiat, katalog_runow)
    klient = await swiat.zalogowany(swiat.obserwator_a)

    odp = await klient.get(f"/api/runs/{run_id}/graf")

    assert odp.status_code == 200, odp.text
    assert odp.json() == GRAF


async def test_niezalogowany_nie_widzi_zaleznosci_krokow_a_runner_nie_jest_pytany(
    swiat, katalog_runow,
):
    run_id = await _run_z_definicja(swiat, katalog_runow)

    odp = await swiat.nowy_klient().get(f"/api/runs/{run_id}/graf")

    assert odp.status_code == 401
    assert swiat.runner.wywolania == []


async def test_czlonek_zespolu_nie_widzi_zaleznosci_runu_innego_zespolu(swiat, katalog_runow):
    cudzy = await _utworz_run(swiat, swiat.tenant_b, swiat.runner_b)
    _artefakt_na_dysku(katalog_runow, cudzy, "workflow.yaml",
                       f"name: w\nsteps:\n  {TRESC_SEKRETNA}:\n    skill: x\n".encode())
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await klient.get(f"/api/runs/{cudzy}/graf")

    assert odp.status_code == 404
    assert odp.json() == {"detail": "run nieznany"}
    assert swiat.runner.wywolania == []


async def test_zaleznosci_nieistniejacego_runu_to_brak_runu(swiat, katalog_runow):
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    odp = await klient.get("/api/runs/nie-ma-takiego-runu/graf")

    assert odp.status_code == 404
    assert odp.json() == {"detail": "run nieznany"}
    assert swiat.runner.wywolania == []


async def test_przy_runnerze_offline_brak_zaleznosci_to_odmowa_a_nie_pusta_lista(
    swiat, katalog_runow,
):
    run_id = await _run_z_definicja(swiat, katalog_runow)
    bus.mark_runner_disconnected(swiat.runner_a)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    _bez_danych(await klient.get(f"/api/runs/{run_id}/graf"), 409)
    assert swiat.runner.wywolania == []


async def test_brak_pliku_definicji_runu_to_odmowa_a_nie_pusta_lista(swiat, katalog_runow):
    run_id = await _run_z_definicja(swiat, katalog_runow, None)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    _bez_danych(await klient.get(f"/api/runs/{run_id}/graf"), 409)


async def test_definicja_obcieta_przez_runnera_to_odmowa_a_nie_czesc_krokow(
    swiat, katalog_runow, monkeypatch,
):
    # limit konczy sie po drugim kroku: sam poczatek pliku jest poprawnym workflow
    poczatek = WORKFLOW[:WORKFLOW.index("  scal:")]
    monkeypatch.setattr(operacje, "LIMIT_ARTEFAKTU_B", len(poczatek.encode()))
    run_id = await _run_z_definicja(swiat, katalog_runow)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    _bez_danych(await klient.get(f"/api/runs/{run_id}/graf"), 409)


@pytest.mark.parametrize("tresc", [
    "steps: [\n",
    "name: w\n",
    "name: w\nsteps: {}\n",
    "name: w\nsteps:\n  plan:\n    skill: planista\n  scal:\n    needs: [plan]\n",
    'name: w\nsteps:\n  plan:\n    skill: planista\n  scal:\n    skill: x\n    fanout: "3"\n',
], ids=["niepoprawny_yaml", "brak_krokow", "zero_krokow", "krok_bez_skilla", "zly_typ_pola"])
async def test_definicja_z_bledami_to_odmowa_a_nie_czesc_krokow_ani_pusta_lista(
    swiat, katalog_runow, tresc,
):
    run_id = await _run_z_definicja(swiat, katalog_runow, tresc)
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    _bez_danych(await klient.get(f"/api/runs/{run_id}/graf"), 409)


async def test_definicja_wychodzaca_dowiazaniem_poza_katalog_runu_nie_jest_czytana(
    swiat, katalog_runow,
):
    run_id = await _run_z_definicja(swiat, katalog_runow, None)
    (katalog_runow / "obcy.yaml").write_text(WORKFLOW, encoding="utf-8")
    (katalog_runow / run_id).mkdir()
    (katalog_runow / run_id / "workflow.yaml").symlink_to(katalog_runow / "obcy.yaml")
    klient = await swiat.zalogowany(swiat.wlasciciel_a)

    _bez_danych(await klient.get(f"/api/runs/{run_id}/graf"), 403)
