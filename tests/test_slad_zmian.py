"""HAR-266: slad zapisow narzedzi obok `git diff` przy odbiorze runu.

Lancuch produkcyjny: zdarzenie hooka -> `normalize` -> `do_wysylki` -> `POST /api/events` ->
baza -> `GET /api/runs/{id}/diff` (pole `slad`). Serwis `slad_zmian` sprawdzamy przez trase,
bo kontrakt zamraza ksztalt odpowiedzi, a nie nazwy funkcji. Nowe nazwy importujemy w testach,
zeby brak implementacji oblewal pojedynczy test, a nie zbieranie pliku.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from cockpit.api import bus
from cockpit.api.app import app
from cockpit.db import session as db_session
from cockpit.db.models import Base, Event, Run, RunStatus
from cockpit.kernel.events import normalize
from cockpit.services.invariants import Rola
from procesy import uruchom_i_zbierz
from runner import client as modul_klienta
from runner import hooks, straz_roli
from runner.client import Runner as RunnerKlienta
from runner.odbior import zbierz_diff
from runner.worktree import utworz_worktree
from sesja_testowa import zaloguj_klienta, zaloz_runnera, zaloz_wlasciciela
from test_hooki_w_gore import NagrywajacyKokpit, _przeslij, _runner

TOKEN = "token-sladu-zmian-6612"
NARZEDZIA = ("Write", "Edit", "MultiEdit", "NotebookEdit")
WT_FIXTURY = Path("/tmp/har40")          # `cwd` nagranych zdarzen w fixtures/hooks
PLIK_SUBAGENTA = "out/z-subagenta.txt"
FIXTURY = Path(__file__).resolve().parent / "fixtures" / "hooks"


def _payload(narzedzie: str = "Write", zdarzenie: str = "PostToolUse", **tool_input) -> dict:
    return {"session_id": "s", "hook_event_name": zdarzenie, "tool_name": narzedzie,
            "tool_input": tool_input}


def _diff_plikow(*nazwy: str) -> str:
    return "".join(f"diff --git a/{n} b/{n}\n--- a/{n}\n+++ b/{n}\n@@ -1 +1 @@\n-x\n+y\n"
                   for n in nazwy)


# =================================================================================
# 1. Kernel: sciezka tylko z udanego zapisu narzedziem
# =================================================================================

def test_narzedzia_dajace_slad_zapisu_to_dokladnie_narzedzia_zapisu_znane_strazy_roli():
    from cockpit.kernel.events import KLUCZE_SCIEZKI

    assert dict(KLUCZE_SCIEZKI) == dict(straz_roli._NARZEDZIA_ZAPISU)


@pytest.mark.parametrize(("narzedzie", "klucz"), [
    ("Write", "file_path"), ("Edit", "file_path"), ("MultiEdit", "file_path"),
    ("NotebookEdit", "notebook_path"),
])
def test_udany_zapis_narzedziem_niesie_sciezke_zapisanego_pliku(narzedzie, klucz):
    ev = normalize(_payload(narzedzie, **{klucz: "/tmp/har40/a.txt"}))

    assert ev.extra.get("sciezka") == "/tmp/har40/a.txt"


@pytest.mark.parametrize("payload", [
    pytest.param(_payload(zdarzenie="PreToolUse", file_path="/w/a"), id="przed-wykonaniem"),
    pytest.param(_payload(zdarzenie="PostToolUseFailure", file_path="/w/a"), id="zapis-nieudany"),
    pytest.param(_payload("Read", file_path="/w/a"), id="odczyt"),
    pytest.param(_payload("Bash", file_path="/w/a"), id="powloka"),
    pytest.param(_payload(), id="bez-sciezki"),
    pytest.param(_payload(file_path=""), id="pusta"),
    pytest.param(_payload(file_path=7), id="liczba"),
    pytest.param(_payload("NotebookEdit", file_path="/w/a"), id="zly-klucz-notatnika"),
])
def test_nic_poza_udanym_zapisem_narzedziem_nie_niesie_sciezki(payload):
    assert "sciezka" not in normalize(payload).extra


# =================================================================================
# 2. Runner: ustawienia hookow i to, co wychodzi z maszyny uzytkownika
# =================================================================================

def _grupy_po_narzedziu(ustawienia: dict) -> list[dict]:
    return ustawienia["hooks"]["PostToolUse"]


@pytest.mark.parametrize("z_rola", [False, True], ids=["bez-roli", "z-rola"])
def test_agent_kroku_zglasza_kazdy_udany_zapis_narzedziem_bez_warunku(tmp_path, z_rola):
    from cockpit.services.invariants import Rola

    opcje = {"rola": Rola.executor, "worktree": tmp_path} if z_rola else {}
    ustawienia = hooks.ustawienia_hookow(tmp_path / "x.ndjson", **opcje)

    pierwsza, druga = _grupy_po_narzedziu(ustawienia)
    assert (pierwsza["matcher"], pierwsza["hooks"][0]["if"]) == ("Bash", "Bash(*phase_timer*)")
    assert set(druga["matcher"].split("|")) == set(NARZEDZIA)
    assert [set(h) for h in druga["hooks"]] == [{"type", "command"}]
    assert druga["hooks"][0]["command"] == pierwsza["hooks"][0]["command"]
    assert len(ustawienia["hooks"]["PreToolUse"]) == (2 if z_rola else 1)
    assert ustawienia["hooks"]["PreToolUse"][0]["matcher"] == "Bash"


def _wysylka(payload: dict, worktree: Path | None) -> dict:
    return hooks.do_wysylki(normalize(payload).to_dict(), "run-1", "krok-a", worktree=worktree)


def _zapis(sciezka: Path | str) -> dict:
    return _payload(file_path=str(sciezka))


def test_zapis_wewnatrz_worktree_wychodzi_jako_sciezka_wzgledna(tmp_path):
    wynik = _wysylka(_zapis(tmp_path / "kat alog" / "ż.txt"), tmp_path)

    assert wynik["sciezka"] == "kat alog/ż.txt"
    assert wynik["kind"] == "hook:PostToolUse"


@pytest.mark.parametrize("sciezka", [
    pytest.param("/etc/passwd", id="poza-worktree"),
    pytest.param("a.txt", id="wzgledna"),
    pytest.param("{wt}/../sasiad.txt", id="wyjscie-przez-kropki"),
    pytest.param("{wt}-obok/a.txt", id="katalog-o-wspolnym-przedrostku"),
    pytest.param("{wt}/.cockpit/_run/artefakt.md", id="artefakt-runu"),
    pytest.param("{wt}/zly\x00bajt", id="bajt-zerowy"),
])
def test_sciezka_spoza_plikow_uzytkownika_nie_wychodzi_ale_zdarzenie_idzie_dalej(
    tmp_path, sciezka,
):
    wt = tmp_path / "wt"
    wt.mkdir()

    wynik = _wysylka(_zapis(sciezka.format(wt=wt)), wt)

    assert "sciezka" not in wynik
    assert wynik["kind"] == "hook:PostToolUse"


def test_katalog_o_nazwie_podobnej_do_artefaktow_runu_jest_zwyklym_plikiem(tmp_path):
    wynik = _wysylka(_zapis(tmp_path / ".cockpit" / "_runner" / "x"), tmp_path)

    assert wynik["sciezka"] == ".cockpit/_runner/x"


def test_dowiazanie_wskazujace_poza_worktree_nie_ujawnia_sciezki(tmp_path):
    wt, obce = tmp_path / "wt", tmp_path / "obce"
    wt.mkdir()
    obce.mkdir()
    (wt / "skrot").symlink_to(obce)

    assert "sciezka" not in _wysylka(_zapis(wt / "skrot" / "sekret.txt"), wt)


def test_worktree_podany_przez_dowiazanie_nie_gubi_zapisu(tmp_path):
    prawdziwy, skrot = tmp_path / "prawdziwy", tmp_path / "skrot"
    prawdziwy.mkdir()
    skrot.symlink_to(prawdziwy)

    assert _wysylka(_zapis(prawdziwy / "a.txt"), skrot)["sciezka"] == "a.txt"
    assert _wysylka(_zapis(skrot / "a.txt"), skrot)["sciezka"] == "a.txt"


@pytest.mark.parametrize(("ostatni", "wychodzi"), [(100, True), (101, False)], ids=["500", "501"])
def test_sciezka_dluzsza_niz_500_znakow_nie_wychodzi(tmp_path, ostatni, wychodzi):
    wzgledna = "/".join(["a" * 99] * 4 + ["b" * ostatni])
    assert len(wzgledna) == 400 + ostatni

    wynik = _wysylka(_zapis(f"{tmp_path}/{wzgledna}"), tmp_path)

    assert wynik.get("sciezka") == (wzgledna if wychodzi else None)
    assert wynik["kind"] == "hook:PostToolUse"


def test_bez_znanego_worktree_zadna_sciezka_nie_wychodzi(tmp_path):
    assert "sciezka" not in _wysylka(_zapis(tmp_path / "a.txt"), None)


def test_zdarzenie_przed_zapisem_nie_wysyla_sciezki_nawet_gdy_ja_ma(tmp_path):
    ev = {"event": "PreToolUse", "tool": "Write", "extra": {"sciezka": str(tmp_path / "a")}}

    assert "sciezka" not in hooks.do_wysylki(ev, "r", "k", worktree=tmp_path)


@pytest.mark.parametrize("blad", [OSError, ValueError, RuntimeError])
def test_sciezka_ktorej_nie_da_sie_rozwinac_nie_wywraca_kroku(tmp_path, monkeypatch, blad):
    ev = normalize(_zapis(tmp_path / "a.txt")).to_dict()

    def pada(self, *a, **kw):
        raise blad("zaslepka")

    monkeypatch.setattr(Path, "resolve", pada)

    wynik = hooks.do_wysylki(ev, "r", "k", worktree=tmp_path)

    assert "sciezka" not in wynik
    assert wynik["kind"] == "hook:PostToolUse"


# =================================================================================
# Swiat: prawdziwa aplikacja, run, wlasciciel i runner
# =================================================================================

@pytest.fixture(autouse=True)
def _czysta_szyna():
    slowniki = ("_oczekujace", "_runner_queues", "_polaczone", "_rozlaczone")
    zapisane = {n: dict(getattr(bus, n)) for n in slowniki if hasattr(bus, n)}
    yield
    for nazwa, przed in zapisane.items():
        biezacy = getattr(bus, nazwa)
        biezacy.clear()
        biezacy.update(przed)


@pytest.fixture
async def swiat(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 't.db'}")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_session, "engine", engine)
    monkeypatch.setattr(db_session, "SessionLocal", maker)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    user, tenant = await zaloz_wlasciciela(maker, "slad@example.com", nazwa_zespolu="Browarek")
    runner_id = await zaloz_runnera(maker, tenant, "laptop", TOKEN)
    async with maker() as s:
        run = Run(tenant_id=tenant, runner_id=runner_id, status=RunStatus.running,
                  base_commit="a" * 40)
        s.add(run)
        await s.commit()
        run_id = run.id
    odpowiedz = {"diff": "", "pliki": ["a.txt"]}

    async def zapytaj(rid, typ, dane, timeout_s):
        return {"ok": True, "wynik": dict(odpowiedz)}

    monkeypatch.setattr(bus, "zapytaj", zapytaj)
    bus.mark_runner_connected(runner_id)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            await zaloguj_klienta(c, maker, user)
            yield SimpleNamespace(klient=c, maker=maker, run_id=run_id, tenant=tenant,
                                  odpowiedz=odpowiedz)
    finally:
        await engine.dispose()


async def _wyslij(swiat, kind: str, krok: str = "A", agent: str = "", **pola):
    return await swiat.klient.post(
        "/api/events", headers={"Authorization": f"Bearer {TOKEN}"},
        json={"run_id": swiat.run_id, "event_id": uuid.uuid4().hex, "step_id": krok,
              "agent_id": agent, "kind": kind, **pola})


async def _przebieg(swiat, *zdarzenia: tuple) -> None:
    """Krotki `(rodzaj, krok)` albo `("zapis", krok, plik[, agent])`, w kolejnosci przyjscia."""
    for z in zdarzenia:
        if z[0] == "zapis":
            r = await _wyslij(swiat, "hook:PostToolUse", z[1], *z[3:], sciezka=z[2])
        else:
            r = await _wyslij(swiat, z[0], z[1], *z[2:])
        assert r.status_code < 300, f"{z}: {r.text}"


async def _zdarzenia(swiat) -> list[Event]:
    async with swiat.maker() as s:
        return list((await s.execute(select(Event).order_by(Event.seq))).scalars().all())


async def _odbierz(swiat, diff: str | None = None) -> dict:
    if diff is not None:
        swiat.odpowiedz["diff"] = diff
    async with swiat.maker() as s:
        run = await s.get(Run, swiat.run_id)
        run.status = RunStatus.to_accept
        await s.commit()
    r = await asyncio.wait_for(swiat.klient.get(f"/api/runs/{swiat.run_id}/diff"), 30)
    assert r.status_code == 200, r.text
    assert "slad" in r.json(), "odpowiedz bez sladu zapisow"
    assert r.json()["diff"] == swiat.odpowiedz["diff"]          # diff bez zmian
    return r.json()["slad"]


def _wpis(sciezka: str, krok: str = "A", agent: str = "") -> dict:
    return {"sciezka": sciezka, "step_id": krok, "agent_id": agent}


# =================================================================================
# 3. Lancuch od hooka agenta do odbioru (kryterium: zapis subagenta z agent_id)
# =================================================================================

async def _krok_z_nagranymi_hookami(swiat, monkeypatch, fixtura: str) -> None:
    """Produkcyjne opakowanie agenta runnera; atrapa zamiast procesu `claude` dopisuje do
    pliku hookow kroku nagrane zdarzenia prawdziwego agenta, ktory pracowal w /tmp/har40."""
    async def agent(spec, argv, katalog, emit, **opcje):
        plik = Path(argv[1].split("=", 1)[1])
        with plik.open("ab") as f:
            f.write((FIXTURY / fixtura).read_bytes())

    monkeypatch.setattr(modul_klienta, "wykonaj_krok", agent)
    runner = RunnerKlienta("http://test", TOKEN, transport=ASGITransport(app=app))
    async with runner._klient_http() as client:
        uruchom = runner._agent_z_hookami(client)
        spec = SimpleNamespace(run_id=swiat.run_id, step_id="A", rola=Rola.executor)
        await asyncio.wait_for(uruchom(spec, ["true"], WT_FIXTURY, None), 60)


async def test_zapis_subagenta_jest_w_sladzie_z_jego_identyfikatorem_i_krokiem(
    swiat, monkeypatch,
):
    await _krok_z_nagranymi_hookami(swiat, monkeypatch, "subagenty.ndjson")

    slad = await _odbierz(swiat, _diff_plikow(PLIK_SUBAGENTA))

    # Write i Edit tego samego pliku przez tego samego agenta to jeden wpis; Read to nie zapis
    assert slad["zapisy"] == [_wpis(PLIK_SUBAGENTA, "A", "agent-1")]
    assert slad["poza_sladem"] == []


async def test_proba_zapisu_bez_potwierdzenia_wykonania_nie_jest_zapisem(swiat, monkeypatch):
    await _krok_z_nagranymi_hookami(swiat, monkeypatch, "subagenty-odmowa.ndjson")

    slad = await _odbierz(swiat, _diff_plikow(PLIK_SUBAGENTA))

    assert "hook:PreToolUse" in [e.kind for e in await _zdarzenia(swiat)]       # proba dotarla
    assert slad["zapisy"] == []
    assert slad["poza_sladem"] == [PLIK_SUBAGENTA]


async def test_zdarzenie_przed_zapisem_ze_sciezka_w_bazie_nie_liczy_sie_jako_zapis(swiat):
    async with swiat.maker() as s:
        for seq, kind in enumerate(("hook:PreToolUse", "hook:PostToolUseFailure"), start=1):
            s.add(Event(tenant_id=swiat.tenant, run_id=swiat.run_id, seq=seq, step_id="A",
                        kind=kind, dane={"sciezka": "a.txt"}))
        await s.commit()

    slad = await _odbierz(swiat, _diff_plikow("a.txt"))

    assert slad["zapisy"] == []
    assert slad["poza_sladem"] == ["a.txt"]


async def test_zapis_zdarzenia_innego_zespolu_nie_trafia_do_sladu(swiat):
    async with swiat.maker() as s:
        s.add(Event(tenant_id="obcy-zespol", run_id=swiat.run_id, seq=1, step_id="A",
                    kind="hook:PostToolUse", dane={"sciezka": "obcy.txt"}))
        s.add(Event(tenant_id=swiat.tenant, run_id=swiat.run_id, seq=2, step_id="A",
                    kind="hook:PostToolUse", dane={"sciezka": "nasz.txt"}))
        await s.commit()

    assert (await _odbierz(swiat, ""))["zapisy"] == [_wpis("nasz.txt")]


async def test_z_maszyny_uzytkownika_wychodzi_tylko_sciezka_wzgledna_bez_tresci(swiat, tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    czytnik = hooks.CzytnikHookow(
        tmp_path / "k.ndjson", swiat.run_id, "A", worktree=wt, interwal=0.01)
    linie = [
        _payload(file_path=str(wt / "w-srodku.txt"), content="TRESC-PLIKU-91"),
        _payload(file_path=str(tmp_path / "POZA-WORKTREE.txt"), content="TRESC-PLIKU-91"),
    ]
    czytnik.plik.write_text("".join(json.dumps(p) + "\n" for p in linie))
    czytnik.odczytaj_nowe()
    transport = NagrywajacyKokpit()
    runner = _runner(transport)
    runner._headers = {"Authorization": f"Bearer {TOKEN}"}

    await _przeslij(czytnik, runner)

    wyslane = "".join(transport.ciala)
    assert len(transport.ciala) == 2
    assert "w-srodku.txt" in wyslane
    assert str(wt) not in wyslane
    assert "POZA-WORKTREE" not in wyslane
    assert "TRESC-PLIKU-91" not in wyslane
    assert [e.dane for e in await _zdarzenia(swiat)] == [{"sciezka": "w-srodku.txt"}, None]


async def test_wpisy_sladu_ida_w_kolejnosci_pierwszego_zapisu_i_rozrozniaja_krok_i_agenta(swiat):
    await _przebieg(
        swiat,
        ("zapis", "B", "z.txt"), ("zapis", "A", "a.txt", "sub-1"), ("zapis", "B", "z.txt"),
        ("zapis", "A", "a.txt", "sub-2"), ("zapis", "A", "z.txt"),
    )

    slad = await _odbierz(swiat, "")

    # pliki spoza diffu zostaja w sladzie
    assert slad["zapisy"] == [_wpis("z.txt", "B"), _wpis("a.txt", "A", "sub-1"),
                              _wpis("a.txt", "A", "sub-2"), _wpis("z.txt", "A")]
    assert slad["poza_sladem"] == []


# =================================================================================
# 4. API: co wolno zapisac w zdarzeniu
# =================================================================================

@pytest.mark.parametrize("sciezka", ["a.txt", "a..b/c", "..ukryty", "x" * 500],
                         ids=["zwykla", "kropki-w-nazwie", "kropki-na-poczatku", "500"])
async def test_poprawna_sciezka_zapisu_trafia_do_bazy(swiat, sciezka):
    r = await _wyslij(swiat, "hook:PostToolUse", sciezka=sciezka)

    assert r.status_code < 300, r.text
    assert [e.dane for e in await _zdarzenia(swiat)] == [{"sciezka": sciezka}]


@pytest.mark.parametrize("sciezka", ["", "x" * 501, "/etc/passwd", "..", "../a", "a/../b", "a/.."],
                         ids=["pusta", "501", "bezwzgledna", "kropki", "w-gore", "srodek", "koniec"])
async def test_sciezka_spoza_zasad_jest_odrzucona_i_nic_nie_zostaje_w_bazie(swiat, sciezka):
    r = await _wyslij(swiat, "hook:PostToolUse", sciezka=sciezka)

    assert r.status_code == 422, r.text
    assert await _zdarzenia(swiat) == []


@pytest.mark.parametrize("kind", ["hook:PreToolUse", "output", "step_finished",
                                  "context_manifest"])
async def test_sciezka_w_zdarzeniu_innym_niz_udany_zapis_jest_odrzucona(swiat, kind):
    r = await _wyslij(swiat, kind, sciezka="a.txt")

    assert r.status_code == 422, r.text
    assert await _zdarzenia(swiat) == []


async def test_udany_zapis_nie_moze_przemycic_werdyktu_obok_sciezki(swiat):
    r = await _wyslij(swiat, "hook:PostToolUse", sciezka="a.txt", verdict="PASS")

    assert r.status_code == 422, r.text
    assert await _zdarzenia(swiat) == []


# =================================================================================
# 5. Pliki z diffu kontra slad (kryterium: plik bez Write/Edit poza sladem)
# =================================================================================

async def test_plik_zmieniony_bez_zapisu_narzedziem_jest_oznaczony_poza_sladem(swiat):
    await _przebieg(swiat, ("zapis", "A", "a.txt"))

    slad = await _odbierz(swiat, _diff_plikow("z.txt", "a.txt", "b.txt"))

    assert slad["poza_sladem"] == ["b.txt", "z.txt"]


def _git(repo: Path, *argumenty: str) -> None:
    uruchom_i_zbierz(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", "-C", str(repo), *argumenty],
        check=True, capture_output=True, text=True, timeout=60)


def _diff_z_prawdziwego_gita(tmp_path: Path, zmienione: list[str], usuniety: str) -> str:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / usuniety).write_text("stary\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    wt = utworz_worktree(repo, "run-slad", tmp_path / "runy")
    for nazwa in zmienione:
        (wt.sciezka / nazwa).parent.mkdir(parents=True, exist_ok=True)
        (wt.sciezka / nazwa).write_text("nowy\n")
    (wt.sciezka / usuniety).unlink()
    return zbierz_diff(wt.sciezka, wt.base_commit)


NAZWY_KLOPOTLIWE = [
    "ze spacja.txt", "kat b/plik.txt", 'cudzy"slow.txt', "tab\tulator.txt",
    "zażółć.txt", "ukośnik\\wsteczny.txt", "zaż\tółć.txt",
]


async def test_nazwy_plikow_z_diffu_gita_sa_rozpoznane_doslownie(swiat, tmp_path):
    diff = _diff_z_prawdziwego_gita(tmp_path, NAZWY_KLOPOTLIWE, "usuniety plik.txt")

    slad = await _odbierz(swiat, diff)

    assert slad["poza_sladem"] == sorted([*NAZWY_KLOPOTLIWE, "usuniety plik.txt"])


async def test_tresc_pliku_udajaca_naglowek_diffu_nie_dodaje_pliku(swiat):
    diff = _diff_plikow("a.txt") + "+x\u2028diff --git a/falszywy b/falszywy\n"

    assert (await _odbierz(swiat, diff))["poza_sladem"] == ["a.txt"]


@pytest.mark.parametrize("diff", [
    "diff --git \n", "diff --git x\n", 'diff --git "a/x\n', 'diff --git "a/\\9" "b/\\9"\n',
    'diff --git "a/\\377" "b/\\377"\n', 'diff --git "a/x\\" \n', "diff --git a/x\n",
])
async def test_dziwny_naglowek_diffu_nie_wywraca_odbioru(swiat, diff):
    assert isinstance((await _odbierz(swiat, diff))["poza_sladem"], list)


# =================================================================================
# 6. Kolizje rownoleglych krokow (kryterium: ostrzezenie bez blokady)
# =================================================================================

START, KONIEC, PORAZKA = "step_started", "step_finished", "step_failed"


def _zapisy_obu(a: str = "A", b: str = "B") -> list[dict]:
    return [_wpis("f.txt", a), _wpis("f.txt", b)]


async def test_dwa_rownolegle_kroki_piszace_ten_sam_plik_daja_kolizje(swiat):
    await _przebieg(
        swiat, (START, "B"), (START, "A"), ("zapis", "B", "f.txt"), ("zapis", "A", "f.txt"),
        (KONIEC, "A"), (KONIEC, "B"))

    assert (await _odbierz(swiat, ""))["kolizje"] == [{"sciezka": "f.txt", "kroki": ["A", "B"]}]


async def test_zapisy_subagentow_rownoleglych_krokow_tez_daja_kolizje(swiat):
    await _przebieg(
        swiat, (START, "A"), (START, "B"), ("zapis", "A", "f.txt", "sub-1"),
        ("zapis", "B", "f.txt", "sub-2"), (KONIEC, "A"), (KONIEC, "B"))

    assert (await _odbierz(swiat, ""))["kolizje"] == [{"sciezka": "f.txt", "kroki": ["A", "B"]}]


async def test_trzy_rownolegle_kroki_sa_wymienione_w_jednej_kolizji(swiat):
    await _przebieg(
        swiat, (START, "C"), (START, "A"), (START, "B"), ("zapis", "C", "f.txt"),
        ("zapis", "B", "f.txt"), ("zapis", "A", "f.txt"))

    assert (await _odbierz(swiat, ""))["kolizje"] == [
        {"sciezka": "f.txt", "kroki": ["A", "B", "C"]}]


async def test_krok_bez_zakonczenia_liczy_sie_jako_nadal_pracujacy(swiat):
    await _przebieg(
        swiat, (START, "A"), ("zapis", "A", "f.txt"), (START, "B"), ("zapis", "B", "f.txt"),
        (KONIEC, "B"))

    assert (await _odbierz(swiat, ""))["kolizje"] == [{"sciezka": "f.txt", "kroki": ["A", "B"]}]


@pytest.mark.parametrize("zamkniecie", [KONIEC, PORAZKA])
async def test_kroki_wykonane_po_kolei_nie_daja_kolizji(swiat, zamkniecie):
    await _przebieg(
        swiat, (START, "A"), ("zapis", "A", "f.txt"), (zamkniecie, "A"),
        (START, "B"), ("zapis", "B", "f.txt"), (KONIEC, "B"))

    slad = await _odbierz(swiat, "")

    assert slad["zapisy"] == _zapisy_obu()
    assert slad["kolizje"] == []


async def test_ponowienie_tego_samego_kroku_nie_jest_kolizja(swiat):
    await _przebieg(
        swiat, (START, "A"), ("zapis", "A", "f.txt"), (PORAZKA, "A"),
        (START, "A"), ("zapis", "A", "f.txt"), (KONIEC, "A"))

    slad = await _odbierz(swiat, "")

    assert slad["zapisy"] == [_wpis("f.txt")]
    assert slad["kolizje"] == []


async def test_rownolegle_kroki_piszace_rozne_pliki_nie_daja_kolizji(swiat):
    await _przebieg(
        swiat, (START, "A"), (START, "B"), ("zapis", "A", "a.txt"), ("zapis", "B", "b.txt"))

    slad = await _odbierz(swiat, "")

    assert len(slad["zapisy"]) == 2
    assert slad["kolizje"] == []


async def test_warianty_jednego_kroku_piszace_ten_sam_plik_nie_sa_kolizja(swiat):
    await _przebieg(
        swiat, (START, "A", "w1"), (START, "A", "w2"), ("zapis", "A", "f.txt", "s1"),
        ("zapis", "A", "f.txt", "s2"))

    slad = await _odbierz(swiat, "")

    assert len(slad["zapisy"]) == 2
    assert slad["kolizje"] == []


async def test_krok_trwa_dopoki_pracuje_ktorykolwiek_jego_wariant(swiat):
    await _przebieg(
        swiat, (START, "A", "w1"), (START, "A", "w2"), (KONIEC, "A", "w1"), (START, "B"),
        ("zapis", "A", "f.txt"), ("zapis", "B", "f.txt"), (KONIEC, "A", "w2"), (KONIEC, "B"))

    assert (await _odbierz(swiat, ""))["kolizje"] == [{"sciezka": "f.txt", "kroki": ["A", "B"]}]


async def test_kolizja_rownoleglych_krokow_ostrzega_ale_nie_blokuje_integracji(swiat):
    await _przebieg(
        swiat, (START, "A"), (START, "B"), ("zapis", "A", "a.txt"), ("zapis", "B", "a.txt"),
        (KONIEC, "A"), (KONIEC, "B"))
    assert (await _odbierz(swiat, _diff_plikow("a.txt")))["kolizje"]

    r = await swiat.klient.post(f"/api/runs/{swiat.run_id}/integrate")

    assert r.status_code == 200, r.text
    assert "integrated" in [e.kind for e in await _zdarzenia(swiat)]
