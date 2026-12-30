"""HAR-276: tresc subagenta uruchomionego wewnatrz kroku trafia do jego strumienia (TDD).

`fixtures/stream/subagenty.ndjson` to prawdziwe nagranie stream-json: agent kroku i dwa subagenty
rownolegle. `subagenty-hooki.ndjson` to hooki z tego samego przebiegu. Nagranie wypisuje atrapa
`claude` uruchomiona przez prawdziwy `wykonaj_krok` z prawdziwym straznikiem.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from cockpit.services.invariants import Rola
from runner.agent import SpecKroku
from runner.hooks import do_wysylki
from runner.krok import WynikKroku, wykonaj_krok

LIMIT_S = 60
FIXTURY = Path(__file__).resolve().parent / "fixtures" / "stream"
NAGRANIE = FIXTURY / "subagenty.ndjson"
NAGRANIE_HOOKOW = FIXTURY / "subagenty-hooki.ndjson"
AGENT_KROKU = "agent-31"
ALFA = "a427b1d9f2bd0d363"      # Explore, czyta a.txt
BETA = "add7cc9a0517e751d"      # general-purpose, czyta b.txt
ZMIENNA_PROZY = "CLAUDE_CODE_FORWARD_SUBAGENT_TEXT"

PROZA_Z_NAGRANIA = [
    (AGENT_KROKU, "Main step starts."),
    (ALFA, "I'll read the file at that absolute path."),
    (BETA, "I'll read b.txt from the proj directory using its absolute path."),
    (ALFA, 'The file /work/projekt/a.txt exists and contains the single word "alfa" on its '
           "first line, with an empty second line."),
    (BETA, 'The file exists, and its contents are the single word "beta" on line 1 '
           "(line 2 is empty)."),
    (AGENT_KROKU, "Main step done."),
    (AGENT_KROKU, ""),
    (AGENT_KROKU, "Results from the two subagents:"),
    (AGENT_KROKU, '- **Explore (a.txt):** the file exists and contains "alfa" on line 1.'),
    (AGENT_KROKU,
     '- **general-purpose (b.txt):** the file exists and contains "beta" on line 1.'),
]

# Wypisuje plik z argv[1] bajt w bajt (nagranie nie miesci sie w argumencie procesu).
KOD_NAGRANIA = "import sys; sys.stdout.buffer.write(open(sys.argv[1], 'rb').read())"
# Zapisuje swoje srodowisko do pliku z argv[1] i konczy sie poprawnym wynikiem agenta.
KOD_SRODOWISKA = (
    "import json, os, sys; json.dump(dict(os.environ), open(sys.argv[1], 'w')); "
    "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False}))"
)


def hooki_subagentow() -> list[dict]:
    """Surowe hooki SubagentStart i SubagentStop z nagrania."""
    hooki = [json.loads(w) for w in NAGRANIE_HOOKOW.read_text(encoding="utf-8").splitlines()]
    return [h for h in hooki if h["hook_event_name"].startswith("Subagent")]


async def _krok(
    katalog_tmp: Path, polecenie: list[str], *, run_id: str, step_id: str, agent_id: str
) -> tuple[WynikKroku, list[dict]]:
    repo, katalog_runu = katalog_tmp / "repo", katalog_tmp / "run"
    repo.mkdir()
    katalog_runu.mkdir()
    spec = SpecKroku(
        run_id=run_id, step_id=step_id, agent_id=agent_id, skill_id="pisanie", rola=Rola.author,
        wejscia=[], wyjscia=[], komendy={})
    zdarzenia: list[dict] = []

    async def emit(zdarzenie: dict) -> None:
        zdarzenia.append(zdarzenie)

    wynik = await asyncio.wait_for(
        wykonaj_krok(spec, polecenie, repo, emit, katalog_runu=katalog_runu, prompt="prompt"),
        LIMIT_S)
    return wynik, zdarzenia


async def przepusc_nagranie(
    katalog_tmp: Path, nagranie: Path = NAGRANIE, *, run_id: str = "run-17",
    step_id: str = "krok-23", agent_id: str = AGENT_KROKU,
) -> list[dict]:
    """Zdarzenia `output`, ktore runner wysyla dla nagrania agenta (uzywa tez e2e)."""
    wynik, zdarzenia = await _krok(
        katalog_tmp, [sys.executable, "-I", "-c", KOD_NAGRANIA, str(nagranie)],
        run_id=run_id, step_id=step_id, agent_id=agent_id)
    assert wynik.status == "zakonczony", wynik
    return [z for z in zdarzenia if z["kind"] == "output"]


def nagranie_bez_powiazania(katalog_tmp: Path) -> Path:
    """Nagranie, w ktorym proza subagentow nie mowi, od ktorego agenta pochodzi (bez `agent_id`)."""
    linie = []
    for wiersz in NAGRANIE.read_text(encoding="utf-8").splitlines():
        zdarzenie = json.loads(wiersz)
        if zdarzenie["type"] == "assistant":
            zdarzenie.pop("agent_id", None)
        linie.append(json.dumps(zdarzenie))
    plik = katalog_tmp / "bez-powiazania.ndjson"
    plik.write_text("\n".join(linie) + "\n", encoding="utf-8")
    return plik


def _pary(zdarzenia: list[dict]) -> list[tuple[str, str]]:
    return [(z["agent_id"], z["text"]) for z in zdarzenia]


async def test_proza_subagenta_trafia_do_jego_strumienia_a_proza_kroku_zostaje_przy_kroku(
    tmp_path,
):
    zdarzenia = await przepusc_nagranie(tmp_path)

    assert _pary(zdarzenia) == PROZA_Z_NAGRANIA
    assert {(z["run_id"], z["step_id"]) for z in zdarzenia} == {("run-17", "krok-23")}


async def test_proza_subagenta_niesie_ten_sam_identyfikator_co_jego_hook_rozpoczecia(tmp_path):
    z_hookow = {
        do_wysylki({"event": h["hook_event_name"], "agent_id": h["agent_id"]},
                   "run-17", "krok-23")["agent_id"]
        for h in hooki_subagentow() if h["hook_event_name"] == "SubagentStart"}
    assert len(z_hookow) == 2

    zdarzenia = await przepusc_nagranie(tmp_path)

    assert {z["agent_id"] for z in zdarzenia} - {AGENT_KROKU} == z_hookow


async def test_bez_powiazania_cala_proza_zostaje_przy_kroku(tmp_path):
    zdarzenia = await przepusc_nagranie(tmp_path, nagranie_bez_powiazania(tmp_path))

    assert _pary(zdarzenia) == [(AGENT_KROKU, tekst) for _, tekst in PROZA_Z_NAGRANIA]


def _nagranie_jednej_wypowiedzi(katalog_tmp: Path, **pola) -> Path:
    plik = katalog_tmp / "wypowiedz.ndjson"
    plik.write_text("".join(json.dumps(z) + "\n" for z in (
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "proza"}]}, **pola},
        {"type": "result", "subtype": "success", "is_error": False},
    )), encoding="utf-8")
    return plik


@pytest.mark.parametrize("wartosc", [None, "", 123, True, ["x"], {"id": "x"}], ids=repr)
async def test_niepoprawny_identyfikator_subagenta_zostawia_proze_przy_kroku(tmp_path, wartosc):
    zdarzenia = await przepusc_nagranie(
        tmp_path, _nagranie_jednej_wypowiedzi(tmp_path, agent_id=wartosc))

    assert _pary(zdarzenia) == [(AGENT_KROKU, "proza")]


@pytest.mark.parametrize(("z_nagrania", "oczekiwany"), [
    pytest.param("a" * 99 + "b", "a" * 99 + "b", id="100-znakow-bez-zmian"),
    pytest.param("a" * 100 + "b", "a" * 100, id="101-znakow-przyciete"),
])
async def test_dlugi_identyfikator_subagenta_jest_przyciety_tak_samo_jak_w_hookach(
    tmp_path, z_nagrania, oczekiwany
):
    zdarzenia = await przepusc_nagranie(
        tmp_path, _nagranie_jednej_wypowiedzi(tmp_path, agent_id=z_nagrania))

    assert _pary(zdarzenia) == [(oczekiwany, "proza")]
    assert do_wysylki(
        {"event": "SubagentStart", "agent_id": z_nagrania}, "r", "k")["agent_id"] == oczekiwany


async def test_agent_kroku_jest_uruchamiany_z_przekazywaniem_prozy_subagentow(
    tmp_path, monkeypatch
):
    # sesja, w ktorej biegna testy, moze juz miec te zmienna
    monkeypatch.delenv(ZMIENNA_PROZY, raising=False)
    zapis = tmp_path / "srodowisko.json"

    wynik, _ = await _krok(
        tmp_path, [sys.executable, "-I", "-c", KOD_SRODOWISKA, str(zapis)],
        run_id="run-17", step_id="krok-23", agent_id=AGENT_KROKU)

    assert wynik.status == "zakonczony", wynik
    assert json.loads(zapis.read_text(encoding="utf-8")).get(ZMIENNA_PROZY) == "1"
