"""HAR-215: zdarzenie `context_manifest` wariantu niesie model, backend i sciezke artefaktu (TDD).

Nowe pola ida obok `manifest`: `model`, `backend`, `artefakt` (pierwszy `produces` wariantu,
wzgledem katalogu runu). Limity runnera: model 200, backend 64, artefakt 500.
Prawdziwy silnik; obieg sciezki idzie przez prawdziwa trase artefaktow i operacje runnera.
"""
# ruff: noqa: F811  (fixtures `swiat` i `katalog_runow` uzywane jako argumenty testow)
from __future__ import annotations

import asyncio

import pytest

from cockpit.services.invariants import Tier
from runner import silnik
from runner.agent import ProfilBackendu
from test_artefakty_api import _utworz_run, katalog_runow
from test_fanout import AtrapaWariantow
from test_projekty_zmiana import swiat
from test_silnik_runu import RUN_ID, K, Szpieg, jedno, rodzaje, uruchom
from test_silnik_runu import swiat as swiat_silnika

FIXTURY_Z_INNYCH_TESTOW = (swiat, katalog_runow)
NOWE_POLA = ("model_profilu", "backend", "artefakt")


def _swiat(tmp_path, *, rola="reviewer", fanout=3, produces=("verdict.md",), model=None,
           backend=None):
    extra = f", fanout: {fanout}" if fanout != 1 else ""
    opcje = {"role": rola, **({"produces": list(produces)} if produces else {})}
    s = swiat_silnika(tmp_path, [K("recenzja", extra=extra)], opcje_skilli={"recenzja": opcje})
    if model is not None or backend is not None:
        modele = dict(s.profil.modele)
        if model is not None:
            modele = {tier: model for tier in Tier}
        dodatkowe = {} if backend is None else {"backend": backend}
        s.profil = ProfilBackendu(modele=modele, **dodatkowe)
    return s


def _manifesty(zdarzenia) -> dict[str, dict]:
    return {z["agent_id"]: z for z in zdarzenia if z["kind"] == "context_manifest"}


def _sciezka_na(dlugosc: int) -> str:
    """Nazwa artefaktu z segmentami ponizej 255 znakow, tak by `recenzja/<nazwa>` mialo `dlugosc`."""
    reszta = dlugosc - len("recenzja/")
    nazwa = "a" * 200 + "/" + "b" * 200 + "/"
    return nazwa + "c" * (reszta - len(nazwa))


@pytest.mark.parametrize(("rola", "model"), [
    ("reviewer", "m-judgment"), ("executor", "m-execution"), ("gatherer", "m-retrieval")])
async def test_manifest_kazdego_wariantu_niesie_model_swojej_roli_i_domyslny_backend(
    tmp_path, rola, model,
):
    s = _swiat(tmp_path, rola=rola)

    manifesty = _manifesty(await uruchom(s, Szpieg()))

    assert sorted(manifesty) == ["a1", "a2", "a3"]
    assert {(m["model_profilu"], m["backend"]) for m in manifesty.values()} == {(model, "claude")}


async def test_manifest_wariantu_niesie_backend_podany_w_profilu_a_nie_domyslny(tmp_path):
    s = _swiat(tmp_path, backend="inny-dostawca")

    manifesty = _manifesty(await uruchom(s, Szpieg()))

    assert {m["backend"] for m in manifesty.values()} == {"inny-dostawca"}


async def test_nowe_pola_leza_obok_manifestu_a_nie_w_jego_wpisach(tmp_path):
    s = _swiat(tmp_path)

    zdarzenie = _manifesty(await uruchom(s, Szpieg()))["a1"]

    assert set(NOWE_POLA) <= set(zdarzenie)
    assert zdarzenie["manifest"]
    assert not any(set(NOWE_POLA) & set(wpis) for wpis in zdarzenie["manifest"])


@pytest.mark.parametrize(("rola", "fanout", "oczekiwane"), [
    ("reviewer", 3, "recenzja/agent_a2/verdict.md"),
    ("author", 3, "worktree/.cockpit/_run/artifacts/recenzja/agent_a2/verdict.md"),
    ("reviewer", 1, "recenzja/verdict.md"),
    ("author", 1, "worktree/verdict.md"),
])
async def test_sciezka_artefaktu_wariantu_jest_wzgledna_wobec_katalogu_runu(
    tmp_path, rola, fanout, oczekiwane,
):
    s = _swiat(tmp_path, rola=rola, fanout=fanout)

    manifesty = _manifesty(await uruchom(s, Szpieg()))

    assert manifesty["a2" if fanout > 1 else "recenzja"]["artefakt"] == oczekiwane


@pytest.mark.parametrize("przez_dowiazanie", [
    pytest.param(False, id="ten-sam-katalog-runow"),
    pytest.param(True, id="katalog-runow-przez-dowiazanie"),
])
async def test_po_wznowieniu_sciezka_artefaktu_jest_zgloszona_tylko_gdy_lezy_w_katalogu_runu(
    tmp_path, przez_dowiazanie,
):
    # rola z zapisem: artefakt lezy w worktree ze sciezki zapisanej przy starcie runu
    s = swiat_silnika(
        tmp_path, [K("recenzja", extra=", approval: true")],
        opcje_skilli={"recenzja": {"role": "author", "produces": ["verdict.md"]}})
    assert (await uruchom(s, Szpieg()))[-1]["kind"] == "step_waiting"
    root = s.root
    if przez_dowiazanie:
        root = tmp_path / "runy_przez_dowiazanie"
        root.symlink_to(s.root, target_is_directory=True)
    zdarzenia: list[dict] = []

    async def zapisz(zdarzenie: dict) -> None:
        zdarzenia.append(zdarzenie)

    await asyncio.wait_for(
        silnik.wznow_run(
            RUN_ID, "recenzja", "approve", zapisz, Szpieg(),
            profil=s.profil, dom=s.dom, root=root),
        60)

    zdarzenie = jedno(zdarzenia, "context_manifest", "recenzja")
    assert zdarzenie.get("artefakt") == (None if przez_dowiazanie else "worktree/verdict.md")
    assert ("artefakt" in zdarzenie) is not przez_dowiazanie
    assert zdarzenie["model_profilu"] == "m-judgment"
    jedno(zdarzenia, "step_finished", "recenzja")
    assert "step_failed" not in rodzaje(zdarzenia)
    assert zdarzenia[-1]["kind"] == "run_finished"


async def test_przy_kilku_artefaktach_sciezka_wskazuje_pierwszy(tmp_path):
    # rola z zapisem: rola bez zapisu oddaje tylko jeden artefakt (rejestr odrzuca dwa)
    s = _swiat(tmp_path, rola="author", produces=("werdykt.md", "notatki.md"))

    manifesty = _manifesty(await uruchom(s, Szpieg()))

    assert manifesty["a1"]["artefakt"] == (
        "worktree/.cockpit/_run/artifacts/recenzja/agent_a1/werdykt.md")


async def test_krok_bez_artefaktow_nie_zglasza_zadnej_sciezki(tmp_path):
    s = _swiat(tmp_path, produces=())

    manifesty = _manifesty(await uruchom(s, Szpieg()))

    assert "artefakt" not in manifesty["a1"]
    assert manifesty["a1"]["model_profilu"] == "m-judgment"


@pytest.mark.parametrize("opcje", [
    pytest.param({"model": "m" * 200}, id="model-200"),
    pytest.param({"backend": "b" * 64}, id="backend-64"),
    pytest.param({"produces": (_sciezka_na(500),)}, id="artefakt-500"),
])
async def test_pole_manifestu_rowne_limitowi_jest_wyslane_w_calosci(tmp_path, opcje):
    s = _swiat(tmp_path, fanout=1, **opcje)

    zdarzenia = await uruchom(s, Szpieg())

    zdarzenie = jedno(zdarzenia, "context_manifest", "recenzja")
    if "produces" in opcje:
        assert len(zdarzenie["artefakt"]) == 500
    else:
        ((pole, wartosc),) = opcje.items()
        # `model` to opcja `_swiat` (model profilu), na drucie idzie jako `model_profilu`
        assert zdarzenie["model_profilu" if pole == "model" else pole] == wartosc


@pytest.mark.parametrize("opcje", [
    pytest.param({"model": "m" * 201}, id="model-201"),
    pytest.param({"backend": "b" * 65}, id="backend-65"),
    pytest.param({"produces": (_sciezka_na(501),)}, id="artefakt-501"),
])
async def test_pole_manifestu_ponad_limit_konczy_krok_porazka_przed_wyslaniem_i_bez_agenta(
    tmp_path, opcje,
):
    s = _swiat(tmp_path, fanout=1, **opcje)
    agent = Szpieg()

    zdarzenia = await uruchom(s, agent)

    assert "context_manifest" not in rodzaje(zdarzenia)
    assert agent.wywolania == []
    assert jedno(zdarzenia, "step_failed", "recenzja")["text"]
    assert zdarzenia[-1]["kind"] == "run_finished"


@pytest.mark.parametrize("rola", ["reviewer", "author"])
async def test_sciezke_z_manifestu_da_sie_podac_wprost_trasie_artefaktow_i_dostac_tresc_wariantu(
    swiat, tmp_path, monkeypatch, rola,
):
    katalog = tmp_path / "silnik"
    katalog.mkdir()
    s = _swiat(katalog, rola=rola)
    monkeypatch.setenv("COCKPIT_RUNS_DIR", str(s.root))
    run_id = await _utworz_run(swiat, swiat.tenant_a, swiat.runner_a)
    s.polecenie = {**s.polecenie, "run_id": run_id}

    manifesty = _manifesty(await uruchom(s, AtrapaWariantow(s.znaczniki)))

    klient = await swiat.zalogowany(swiat.wlasciciel_a)
    assert sorted(manifesty) == ["a1", "a2", "a3"]
    for agent_id, zdarzenie in manifesty.items():
        odp = await klient.get(f"/api/runs/{run_id}/artifacts/{zdarzenie['artefakt']}")
        assert odp.status_code == 200, odp.text
        # rola bez zapisu: artefaktem jest wynik agenta; rola z zapisem: plik z worktree
        assert odp.json()["text"] == (f"wariant {agent_id}" if rola == "reviewer" else agent_id)
