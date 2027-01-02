"""HAR-248, czesc 1: zuzycie (tokeny, koszt) na krok, run, projekt i zespol z proweniencja.

Skutek zapisu czytamy z bazy, sumy i agregaty z prawdziwych tras aplikacji. Runner to prawdziwy
silnik ze szpiegiem w miejscu agenta albo prawdziwe `wykonaj_krok` z atrapa `claude`.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from cockpit.api.app import app
from cockpit.db import session as db_session
from cockpit.db.models import Base, Project, RolaWZespole, Run, RunStatus, StepRun, StepStatus
from cockpit.settings import Settings, settings
from runner import silnik
from runner.checkpoint import wczytaj_checkpoint, zapisz_checkpoint
from runner.client import NiewaznePoleZdarzenia, Runner
from runner.graf import StanKroku
from runner.krok import PomiarKroku, WynikKroku
from runner.silnik import wznow_run
from sesja_testowa import zaloguj_klienta, zaloz_czlonka, zaloz_runnera, zaloz_wlasciciela
from test_pomiar_kroku import (
    _sql_migracji,
    _wyslij_do_kokpitu,
    asystent,
    atrapa,
    linia,
    result,
    tekst,
    uruchom as uruchom_krok,
    spec,
    katalog,            # noqa: F401
    katalog_runu,       # noqa: F401
)
from test_silnik_runu import K, RUN_ID, Szpieg, jedno, swiat as swiat_silnika, uruchom as uruchom_run
from test_stan_krokow import _ok, _zdarzenie, swiat  # noqa: F401

LIMIT_S = 60
NOWE_KOLUMNY_KROKU = ("cost_source", "model", "duration_ms", "tool_calls", "cost_estimate_usd")

MODEL = "model-z-cennikiem"
CENNIK = {MODEL: {"wejscie_usd_za_mln": 3.0, "wyjscie_usd_za_mln": 15.0}}

ZMIERZONY = {"cost_usd": 0.5, "cost_source": "measured", "tokens_in": 100, "tokens_out": 50,
             "model": MODEL}


def _ustaw_cennik(monkeypatch, cennik: dict) -> None:
    monkeypatch.setattr(settings, "cennik", Settings(cennik=cennik).cennik)


async def _wiersze(run_id: str) -> dict[tuple[str, str, int], StepRun]:
    async with db_session.SessionLocal() as s:
        wiersze = (await s.execute(select(StepRun).where(StepRun.run_id == run_id))).scalars().all()
    return {(w.step_id, w.agent_id, w.attempt): w for w in wiersze}


async def _wiersz(run_id: str, step_id: str = "s0") -> StepRun:
    (wiersz,) = [w for (krok, _, _), w in (await _wiersze(run_id)).items() if krok == step_id]
    return wiersz


async def _suma(sw, run_id: str | None = None) -> dict:
    odp = await sw.klient.get(f"/api/runs/{run_id or sw.run_id}/zuzycie")
    assert odp.status_code == 200, odp.text
    return odp.json()


async def _koniec_runu(sw, **kw) -> None:
    await _ok(sw, "run_finished", step_id="run", **kw)


# =================================================================================================
# 1. Schemat: szesc nowych kolumn, wszystkie dopuszczaja brak
# =================================================================================================


@pytest.mark.parametrize(
    ("model", "pole"),
    [(StepRun, p) for p in NOWE_KOLUMNY_KROKU] + [(Run, "preset")],
    ids=[*NOWE_KOLUMNY_KROKU, "preset"])
def test_nowa_kolumna_dopuszcza_brak_wartosci_i_nie_ma_domyslnej(model, pole):
    kolumna = model.__table__.c[pole]

    assert kolumna.nullable is True
    assert kolumna.default is None
    assert kolumna.server_default is None


def test_migracja_zuzycia_dodaje_dokladnie_szesc_kolumn_bez_przepisywania_danych():
    polecenia = _sql_migracji("0021:0022", w_dol=False)

    dodane = {tuple(p.split()[2:6:3]) for p in polecenia if p.startswith("ALTER")}
    assert dodane == {("step_run", p) for p in NOWE_KOLUMNY_KROKU} | {("run", "preset")}
    assert not any("NOT NULL" in p or "DEFAULT" in p for p in polecenia)
    assert [p.split()[1] for p in polecenia if p.startswith("UPDATE")] == ["alembic_version"]


# =================================================================================================
# 2. Ustawienie cennika
# =================================================================================================


def test_bez_konfiguracji_cennik_jest_pusty_a_nie_z_wymyslonymi_cenami(monkeypatch):
    monkeypatch.delenv("COCKPIT_CENNIK", raising=False)

    assert Settings(_env_file=None).cennik == {}


def test_cennik_ze_zmiennej_srodowiskowej_to_json_model_ceny(monkeypatch):
    monkeypatch.setenv("COCKPIT_CENNIK", json.dumps(CENNIK))

    cennik = Settings(_env_file=None).cennik

    assert list(cennik) == [MODEL]


@pytest.mark.parametrize("zly", [
    pytest.param({"m": {"wejscie_usd_za_mln": -1, "wyjscie_usd_za_mln": 1}}, id="ujemne-wejscie"),
    pytest.param({"m": {"wejscie_usd_za_mln": 1, "wyjscie_usd_za_mln": -1}}, id="ujemne-wyjscie"),
    pytest.param({"m": {"wejscie_usd_za_mln": 1}}, id="brak-ceny-wyjscia"),
    pytest.param({"m": {"wejscie_usd_za_mln": "inf", "wyjscie_usd_za_mln": 1}}, id="nieskonczona"),
])
def test_bledny_cennik_nie_pozwala_uruchomic_kokpitu(zly):
    # pole musi istniec: inaczej odrzuceniem byloby samo "nieznane ustawienie"
    assert "cennik" in Settings.model_fields
    with pytest.raises(ValidationError):
        Settings(_env_file=None, cennik=zly)


# =================================================================================================
# 3. Zapis kroku: zrodlo kosztu, tokeny, model, czas, narzedzia
# =================================================================================================


async def test_zmierzony_koszt_zapisuje_sie_w_kroku_ze_zrodlem_native(swiat):  # noqa: F811
    await _ok(swiat, "step_finished", **ZMIERZONY, duration_ms=1500, tool_calls=4)

    w = await _wiersz(swiat.run_id)
    assert (w.cost_source, w.cost_usd) == ("native", 0.5)
    assert (w.model, w.duration_ms, w.tool_calls) == (MODEL, 1500, 4)


async def test_tokeny_sa_zapisane_takze_gdy_koszt_jest_niedostepny(swiat):  # noqa: F811
    await _ok(swiat, "step_finished", cost_source="unavailable", tokens_in=100, tokens_out=50)

    w = await _wiersz(swiat.run_id)
    assert (w.cost_source, w.cost_usd, w.tokens_in, w.tokens_out) == ("unavailable", None, 100, 50)


async def test_krok_bez_zadnych_danych_ma_wszedzie_brak_a_nie_zero(swiat):  # noqa: F811
    await _ok(swiat, "step_failed", text="boom")

    w = await _wiersz(swiat.run_id)
    assert w.cost_source == "unavailable"
    assert (w.cost_usd, w.cost_estimate_usd, w.tokens_in, w.tokens_out, w.model, w.duration_ms,
            w.tool_calls) == (None,) * 7


@pytest.mark.parametrize("pole", ["duration_ms", "tool_calls"])
async def test_zmierzone_zero_czasu_i_narzedzi_jest_zerem_a_nie_brakiem(swiat, pole):  # noqa: F811
    await _ok(swiat, "step_finished", **{pole: 0})

    assert getattr(await _wiersz(swiat.run_id), pole) == 0


async def test_krok_bez_agenta_ma_w_bazie_osobne_zrodlo(swiat):  # noqa: F811
    await _ok(swiat, "step_finished", bez_agenta=True)

    assert (await _wiersz(swiat.run_id)).cost_source == "bez_agenta"


@pytest.mark.parametrize("kind", ["step_started", "step_waiting", "step_skipped", "step_aborted"])
async def test_krok_bez_zdarzenia_konca_nie_ma_zrodla_kosztu(swiat, kind):  # noqa: F811
    await _ok(swiat, kind, text="powod")

    assert (await _wiersz(swiat.run_id)).cost_source is None


async def test_kolejny_koniec_kroku_bez_pomiaru_zastepuje_zrodlo_native_brakiem(swiat):  # noqa: F811
    await _ok(swiat, "step_failed", text="boom", **ZMIERZONY)

    await _ok(swiat, "step_finished")

    w = await _wiersz(swiat.run_id)
    assert (w.cost_source, w.model) == ("unavailable", None)


async def test_kazdy_zakonczony_krok_runu_ma_zrodlo_kosztu(swiat):  # noqa: F811
    await _ok(swiat, "step_finished", step_id="a", **ZMIERZONY)
    await _ok(swiat, "step_failed", step_id="b", text="boom")
    await _ok(swiat, "step_finished", step_id="c", bez_agenta=True)

    zrodla = {krok: w.cost_source for (krok, _, _), w in (await _wiersze(swiat.run_id)).items()}
    assert zrodla == {"a": "native", "b": "unavailable", "c": "bez_agenta"}


@pytest.mark.parametrize("dodatek", [
    pytest.param({"cost_usd": 0.5, "cost_source": "measured"}, id="z-kosztem"),
    pytest.param({"tokens_in": 1}, id="z-tokenami-wejscia"),
    pytest.param({"tokens_out": 1}, id="z-tokenami-wyjscia"),
    pytest.param({"model": MODEL}, id="z-modelem"),
])
async def test_krok_bez_agenta_ktory_niesie_zuzycie_jest_odrzucony_i_nic_nie_zapisuje(
    swiat, dodatek  # noqa: F811
):
    odp = await _zdarzenie(swiat, "step_finished", bez_agenta=True, **dodatek)

    assert odp.status_code in (409, 422), odp.text
    assert await _wiersze(swiat.run_id) == {}


@pytest.mark.parametrize("zrodlo", ["admin-api", "native", "bez_agenta", "cennik"])
async def test_runner_nie_moze_podac_zrodla_kosztu_spoza_measured_i_unavailable(
    swiat, zrodlo  # noqa: F811
):
    odp = await _zdarzenie(swiat, "step_finished", cost_usd=0.5, cost_source=zrodlo)

    assert odp.status_code == 422
    assert await _wiersze(swiat.run_id) == {}


@pytest.mark.parametrize("pole", [
    pytest.param({"model": "m" * 101}, id="model-101-znakow"),
    pytest.param({"model": ""}, id="model-pusty"),
    pytest.param({"model": "mo\x00del"}, id="model-ze-znakiem-nul"),
    pytest.param({"tool_calls": -1}, id="narzedzia-ujemne"),
    pytest.param({"tool_calls": 2_147_483_648}, id="narzedzia-ponad-int4"),
])
async def test_zly_model_albo_liczba_narzedzi_jest_odrzucona_i_nic_nie_zapisuje(
    swiat, pole  # noqa: F811
):
    odp = await _zdarzenie(swiat, "step_finished", **pole)

    assert odp.status_code == 422
    assert await _wiersze(swiat.run_id) == {}


async def test_model_o_stu_znakach_jest_zapisany_w_calosci(swiat):  # noqa: F811
    await _ok(swiat, "step_finished", model="m" * 100)

    assert (await _wiersz(swiat.run_id)).model == "m" * 100


# =================================================================================================
# 4. Koszt szacunkowy z cennika
# =================================================================================================


async def test_koszt_szacunkowy_to_tokeny_razy_ceny_i_nie_udaje_kosztu_zmierzonego(
    swiat, monkeypatch  # noqa: F811
):
    _ustaw_cennik(monkeypatch, CENNIK)

    await _ok(swiat, "step_finished", tokens_in=1_000_000, tokens_out=200_000, model=MODEL)

    w = await _wiersz(swiat.run_id)
    assert w.cost_estimate_usd == pytest.approx(3.0 + 3.0)
    assert (w.cost_usd, w.cost_source) == (None, "unavailable")


@pytest.mark.parametrize("pola", [
    pytest.param({"tokens_in": 10, "tokens_out": 10}, id="brak-modelu"),
    pytest.param({"tokens_in": 10, "tokens_out": 10, "model": "spoza-cennika"}, id="brak-ceny"),
    pytest.param({"tokens_out": 10, "model": MODEL}, id="brak-tokenow-wejscia"),
    pytest.param({"tokens_in": 10, "model": MODEL}, id="brak-tokenow-wyjscia"),
])
async def test_bez_modelu_ceny_albo_tokenow_koszt_szacunkowy_to_brak_a_nie_zero(
    swiat, monkeypatch, pola  # noqa: F811
):
    _ustaw_cennik(monkeypatch, CENNIK)

    await _ok(swiat, "step_finished", **pola)

    assert (await _wiersz(swiat.run_id)).cost_estimate_usd is None


async def test_zmiana_cennika_nie_zmienia_kosztu_historycznego(swiat, monkeypatch):  # noqa: F811
    _ustaw_cennik(monkeypatch, CENNIK)
    await _ok(swiat, "step_finished", step_id="stary", tokens_in=1_000_000, tokens_out=0,
              model=MODEL)

    _ustaw_cennik(monkeypatch, {MODEL: {"wejscie_usd_za_mln": 30.0, "wyjscie_usd_za_mln": 150.0}})
    await _ok(swiat, "step_finished", step_id="nowy", tokens_in=1_000_000, tokens_out=0,
              model=MODEL)
    await _koniec_runu(swiat)

    assert (await _wiersz(swiat.run_id, "stary")).cost_estimate_usd == pytest.approx(3.0)
    assert (await _wiersz(swiat.run_id, "nowy")).cost_estimate_usd == pytest.approx(30.0)
    assert (await _suma(swiat))["cost_estimate_usd"] == pytest.approx(33.0)


# =================================================================================================
# 5. Suma runu
# =================================================================================================


async def test_suma_runu_liczy_wszystkie_proby_i_warianty_takze_nieudane(swiat):  # noqa: F811
    await _ok(swiat, "step_failed", step_id="a", attempt=1, text="boom", **ZMIERZONY)
    await _ok(swiat, "step_finished", step_id="a", attempt=2, **ZMIERZONY)
    await _ok(swiat, "step_finished", step_id="b", agent_id="a1", **ZMIERZONY)
    await _ok(swiat, "step_failed", step_id="b", agent_id="a2", text="boom", **ZMIERZONY)
    await _koniec_runu(swiat)

    assert await _suma(swiat) == {
        "stan": "pelna", "tokens_in": 400, "tokens_out": 200, "cost_usd": pytest.approx(2.0),
        "cost_estimate_usd": None}


async def test_krok_bez_kosztu_daje_sume_niepelna_z_tym_co_zmierzone(swiat):  # noqa: F811
    await _ok(swiat, "step_finished", step_id="a", **ZMIERZONY)
    await _ok(swiat, "step_finished", step_id="b", tokens_in=7, tokens_out=3)
    await _koniec_runu(swiat)

    assert await _suma(swiat) == {
        "stan": "niepelna", "tokens_in": 107, "tokens_out": 53, "cost_usd": 0.5,
        "cost_estimate_usd": None}


async def test_run_z_samymi_niezmierzonymi_krokami_ma_koszt_brak_a_nie_zero(swiat):  # noqa: F811
    await _ok(swiat, "step_failed", text="boom")
    await _koniec_runu(swiat)

    assert await _suma(swiat) == {
        "stan": "niepelna", "tokens_in": None, "tokens_out": None, "cost_usd": None,
        "cost_estimate_usd": None}


@pytest.mark.parametrize("brakujace", ["tokens_in", "tokens_out"])
async def test_krok_z_kosztem_bez_tokenow_daje_sume_niepelna(swiat, brakujace):  # noqa: F811
    await _ok(swiat, "step_finished", step_id="a", **ZMIERZONY)
    await _ok(swiat, "step_finished", step_id="b",
              **{k: v for k, v in ZMIERZONY.items() if k != brakujace})
    await _koniec_runu(swiat)

    assert (await _suma(swiat))["stan"] == "niepelna"


async def test_run_z_krokiem_systemowym_i_zmierzonymi_agentami_ma_sume_pelna(swiat):  # noqa: F811
    await _ok(swiat, "step_finished", step_id="a", **ZMIERZONY)
    await _ok(swiat, "step_finished", step_id="diff", bez_agenta=True)
    await _koniec_runu(swiat)

    assert (await _suma(swiat))["stan"] == "pelna"


async def test_krok_pominiety_nie_psuje_pelnej_sumy(swiat):  # noqa: F811
    await _ok(swiat, "step_finished", step_id="a", **ZMIERZONY)
    await _ok(swiat, "step_skipped", step_id="b", text="powod")
    await _koniec_runu(swiat)

    assert (await _suma(swiat))["stan"] == "pelna"


NIC = {"stan": "nieraportowane", "tokens_in": None, "tokens_out": None, "cost_usd": None,
       "cost_estimate_usd": None}


@pytest.mark.parametrize("zdarzenie", [
    pytest.param(None, id="bez-krokow"),
    pytest.param(("step_skipped", {}), id="same-pominiete"),
    pytest.param(("step_failed", {"bez_agenta": True}), id="sama-walidacja"),
])
async def test_run_bez_zadnej_skladowej_jest_nieraportowany_a_nie_zerowy(
    swiat, zdarzenie  # noqa: F811
):
    if zdarzenie is not None:
        await _ok(swiat, zdarzenie[0], text="powod", **zdarzenie[1])
    await _koniec_runu(swiat)

    assert await _suma(swiat) == NIC


async def test_zmierzony_koszt_zero_daje_pelna_sume_zero(swiat):  # noqa: F811
    await _ok(swiat, "step_finished", cost_usd=0.0, cost_source="measured",
              tokens_in=0, tokens_out=0)
    await _koniec_runu(swiat)

    suma = await _suma(swiat)
    assert (suma["stan"], suma["cost_usd"]) == ("pelna", 0.0)


@pytest.mark.parametrize("status", [RunStatus.pending, RunStatus.running, RunStatus.waiting])
async def test_run_w_toku_nie_ma_sumy_pelnej(swiat, status):  # noqa: F811
    await _ok(swiat, "step_finished", **ZMIERZONY)
    async with db_session.SessionLocal() as s:
        await s.execute(update(Run).where(Run.id == swiat.run_id).values(status=status))
        await s.commit()

    suma = await _suma(swiat)
    assert (suma["stan"], suma["cost_usd"]) == ("niepelna", 0.5)


async def test_stary_wiersz_bez_zrodla_kosztu_daje_sume_niepelna(swiat):  # noqa: F811
    async with db_session.SessionLocal() as s:
        s.add(StepRun(tenant_id=swiat.tenant_id, run_id=swiat.run_id, step_id="stary",
                      status=StepStatus.finished, cost_usd=0.25, cost_source=None))
        await s.commit()
    await _koniec_runu(swiat)

    suma = await _suma(swiat)
    assert (suma["stan"], suma["cost_usd"]) == ("niepelna", 0.25)


async def test_koszt_szacunkowy_nie_czyni_sumy_pelna(swiat, monkeypatch):  # noqa: F811
    _ustaw_cennik(monkeypatch, CENNIK)
    await _ok(swiat, "step_finished", tokens_in=1_000_000, tokens_out=0, model=MODEL)
    await _koniec_runu(swiat)

    suma = await _suma(swiat)
    assert (suma["stan"], suma["cost_usd"]) == ("niepelna", None)
    assert suma["cost_estimate_usd"] == pytest.approx(3.0)


async def test_suma_cudzego_runu_to_brak_runu(swiat):  # noqa: F811
    assert (await _suma(swiat))["stan"]                       # kontrast: wlasny run odpowiada

    odp = await swiat.klient.get(f"/api/runs/{swiat.run_obcego_id}/zuzycie")

    assert odp.status_code == 404


# =================================================================================================
# 6. Uprawnienia i agregaty: dwa zespoly, owner, dwoch czlonkow, admin
# =================================================================================================

TOKEN_A, TOKEN_B = "token-zuzycia-a", "token-zuzycia-b"


def _dzien(d: int) -> datetime:
    return datetime(2026, 12, d, tzinfo=timezone.utc)


def _krok(run: str, step: str, koszt: float, tokens_in: int, model: str | None, **kw) -> dict:
    return {"run_id": run, "kind": "step_finished", "step_id": step, "cost_usd": koszt,
            "cost_source": "measured", "tokens_in": tokens_in, "tokens_out": tokens_in // 10,
            **({"model": model} if model else {}), **kw}


@pytest.fixture
async def zespoly(tmp_path, monkeypatch):
    """Zespol A: run1 (uruchomil czlonek, projekt), run2 (projekt), run3 (bez projektu).
    Zespol B: jeden drozszy run na tym samym modelu."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'zuzycie.db'}")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_session, "engine", engine)
    monkeypatch.setattr(db_session, "SessionLocal", maker)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    _ustaw_cennik(monkeypatch, CENNIK)

    owner, tenant_a = await zaloz_wlasciciela(maker, "a@example.com", nazwa_zespolu="Browarek")
    owner_b, tenant_b = await zaloz_wlasciciela(maker, "b@example.com", nazwa_zespolu="Piekarnia")
    czlonek = await zaloz_czlonka(maker, tenant_a, RolaWZespole.member, "czlonek@example.com")
    inny = await zaloz_czlonka(maker, tenant_a, RolaWZespole.member, "inny@example.com")
    admin = await zaloz_czlonka(maker, tenant_a, RolaWZespole.admin, "admin@example.com")
    obserwator = await zaloz_czlonka(maker, tenant_a, RolaWZespole.viewer, "widz@example.com")
    runner_a = await zaloz_runnera(maker, tenant_a, "runner-a", TOKEN_A)
    runner_b = await zaloz_runnera(maker, tenant_b, "runner-b", TOKEN_B)

    async with maker() as s:
        projekt = Project(tenant_id=tenant_a, runner_id=runner_a, path="/repo", name="repo")
        s.add(projekt)
        await s.flush()
        runy = [
            Run(tenant_id=tenant_a, runner_id=runner_a, status=RunStatus.running,
                project_id=projekt.id, user_id=czlonek.id, created_at=_dzien(10)),
            Run(tenant_id=tenant_a, runner_id=runner_a, status=RunStatus.running,
                project_id=projekt.id, created_at=_dzien(20)),
            Run(tenant_id=tenant_a, runner_id=runner_a, status=RunStatus.running,
                created_at=_dzien(25)),
            Run(tenant_id=tenant_b, runner_id=runner_b, status=RunStatus.running,
                created_at=_dzien(20)),
        ]
        s.add_all(runy)
        await s.commit()
        run1, run2, run3, obcy = (r.id for r in runy)
        projekt_id = projekt.id

    klienci: list[AsyncClient] = []

    async def klient(user) -> AsyncClient:
        k = AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1")
        klienci.append(k)
        await zaloguj_klienta(k, maker, user)
        return k

    wlasciciel = await klient(owner)
    zdarzenia = [
        (TOKEN_A, _krok(run1, "a", 1.0, 100, MODEL)),
        (TOKEN_A, _krok(run1, "a", 0.5, 50, "drugi-model", attempt=2, kind="step_failed")),
        (TOKEN_A, _krok(run2, "b", 2.0, 200, MODEL)),
        (TOKEN_A, _krok(run3, "c", 4.0, 400, None)),
        (TOKEN_B, _krok(obcy, "z", 100.0, 10_000, MODEL)),
    ]
    zdarzenia += [(t, {"run_id": r, "kind": "run_finished", "step_id": "run"})
                  for t, r in [(TOKEN_A, run1), (TOKEN_A, run2), (TOKEN_A, run3), (TOKEN_B, obcy)]]
    for nr, (token, cialo) in enumerate(zdarzenia):
        odp = await wlasciciel.post("/api/events", json={"event_id": f"ev-{nr}", **cialo},
                                    headers={"Authorization": f"Bearer {token}"})
        assert odp.status_code == 200, odp.text

    yield SimpleNamespace(
        klient=klient, owner=owner, owner_b=owner_b, czlonek=czlonek, inny=inny, admin=admin,
        obserwator=obserwator, run1=run1, run2=run2, run3=run3, projekt=projekt_id)
    for k in klienci:
        await k.aclose()
    await engine.dispose()


SUMA_RUN1 = {"stan": "pelna", "tokens_in": 150, "tokens_out": 15, "cost_usd": pytest.approx(1.5)}
BRAK_UPRAWNIEN = {"stan": "brak_uprawnien", "tokens_in": None, "tokens_out": None,
                  "cost_usd": None, "cost_estimate_usd": None}


async def _suma_jako(z, kto: str, run: str) -> dict:
    klient = await z.klient(getattr(z, kto))
    odp = await klient.get(f"/api/runs/{getattr(z, run)}/zuzycie")
    assert odp.status_code == 200, odp.text
    return odp.json()


@pytest.mark.parametrize("kto", ["czlonek", "owner"])
async def test_sume_runu_widzi_uruchamiajacy_i_wlasciciel_zespolu(zespoly, kto):
    suma = await _suma_jako(zespoly, kto, "run1")

    assert {k: suma[k] for k in SUMA_RUN1} == SUMA_RUN1


@pytest.mark.parametrize("kto", ["inny", "admin", "obserwator"])
async def test_sumy_cudzego_runu_nie_widzi_nikt_poza_wlascicielem_zespolu(zespoly, kto):
    assert await _suma_jako(zespoly, kto, "run1") == BRAK_UPRAWNIEN


@pytest.mark.parametrize("kto", ["czlonek", "inny", "admin"])
async def test_sume_runu_bez_uruchamiajacego_widzi_tylko_wlasciciel(zespoly, kto):
    assert await _suma_jako(zespoly, kto, "run2") == BRAK_UPRAWNIEN
    assert (await _suma_jako(zespoly, "owner", "run2"))["cost_usd"] == pytest.approx(2.0)


async def test_koszt_kroku_w_szczegolach_runu_widzi_nadal_kazdy_czlonek_zespolu(zespoly):
    assert (await _suma_jako(zespoly, "inny", "run1"))["stan"] == "brak_uprawnien"
    klient = await zespoly.klient(zespoly.inny)

    odp = await klient.get(f"/api/runs/{zespoly.run1}")

    assert [k["cost_usd"] for k in odp.json()["steps"]] == [1.0, 0.5]


async def _agregaty(z, kto: str = "owner", **parametry) -> dict:
    klient = await z.klient(getattr(z, kto))
    odp = await klient.get("/api/zuzycie", params=parametry)
    assert odp.status_code == 200, odp.text
    return odp.json()


@pytest.mark.parametrize("kto", ["czlonek", "inny", "admin", "obserwator"])
async def test_agregaty_zespolu_widzi_tylko_wlasciciel(zespoly, kto):
    klient = await zespoly.klient(getattr(zespoly, kto))

    odp = await klient.get("/api/zuzycie")

    assert odp.status_code == 403
    assert "cost_usd" not in odp.text


@pytest.mark.parametrize("project_id", ["pro\x00jekt", "p" * 37], ids=["znak_nul", "37_znakow"])
async def test_agregaty_dla_niemozliwego_identyfikatora_projektu_sa_odrzucone_jako_zle_dane(
    zespoly, project_id
):
    klient = await zespoly.klient(zespoly.owner)

    odp = await klient.get("/api/zuzycie", params={"project_id": project_id})

    assert odp.status_code == 422, odp.text
    assert "project_id" in odp.text


async def test_identyfikator_projektu_o_36_znakach_jest_przyjety(zespoly):
    odp = await _agregaty(zespoly, project_id="p" * 36)

    assert odp == {"suma": NIC, "modele": [], "najdrozsze": []}


def _bez_szacunku(suma: dict) -> tuple:
    return suma["stan"], suma["tokens_in"], suma["tokens_out"], suma["cost_usd"]


async def test_suma_zespolu_to_suma_krokow_wlasnych_runow_bez_cudzego_zespolu(zespoly):
    suma = (await _agregaty(zespoly))["suma"]

    assert _bez_szacunku(suma) == ("pelna", 750, 75, pytest.approx(7.5))
    assert suma["cost_estimate_usd"] == pytest.approx((300 * 3 + 30 * 15) / 1_000_000)
    assert _bez_szacunku((await _agregaty(zespoly, "owner_b"))["suma"]) == (
        "pelna", 10_000, 1000, pytest.approx(100.0))


async def test_podzial_na_modele_zgadza_sie_z_suma_krokow_kazdego_modelu(zespoly):
    modele = {m["model"]: m for m in (await _agregaty(zespoly))["modele"]}

    assert {n: (m["tokens_in"], m["tokens_out"], m["cost_usd"]) for n, m in modele.items()} == {
        MODEL: (300, 30, pytest.approx(3.0)),
        "drugi-model": (50, 5, pytest.approx(0.5)),
        None: (400, 40, pytest.approx(4.0)),
    }
    assert modele["drugi-model"]["cost_estimate_usd"] is None


async def test_suma_projektu_pomija_runy_spoza_projektu(zespoly):
    odp = await _agregaty(zespoly, project_id=zespoly.projekt)

    assert _bez_szacunku(odp["suma"]) == ("pelna", 350, 35, pytest.approx(3.5))
    assert [r["run_id"] for r in odp["najdrozsze"]] == [zespoly.run2, zespoly.run1]


async def test_okres_obejmuje_poczatek_i_nie_obejmuje_konca(zespoly):
    odp = await _agregaty(zespoly, od=_dzien(20).isoformat(), do=_dzien(25).isoformat())

    assert _bez_szacunku(odp["suma"]) == ("pelna", 200, 20, pytest.approx(2.0))
    assert [r["run_id"] for r in odp["najdrozsze"]] == [zespoly.run2]
    assert [m["model"] for m in odp["modele"]] == [MODEL]


async def test_najdrozsze_runy_sa_posortowane_od_najdrozszego(zespoly):
    najdrozsze = (await _agregaty(zespoly))["najdrozsze"]

    assert [(r["run_id"], r["cost_usd"]) for r in najdrozsze] == [
        (zespoly.run3, pytest.approx(4.0)), (zespoly.run2, pytest.approx(2.0)),
        (zespoly.run1, pytest.approx(1.5))]


async def test_okres_bez_runow_jest_nieraportowany_a_nie_zerowy(zespoly):
    odp = await _agregaty(zespoly, od=_dzien(1).isoformat(), do=_dzien(2).isoformat())

    assert odp == {"suma": NIC, "modele": [], "najdrozsze": []}


async def test_jeden_niezmierzony_krok_czyni_sume_zespolu_niepelna(zespoly):
    async with db_session.SessionLocal() as s:
        await s.execute(update(StepRun).where(StepRun.step_id == "c")
                        .values(cost_source="unavailable", cost_usd=None))
        await s.commit()

    suma = (await _agregaty(zespoly))["suma"]

    assert (suma["stan"], suma["cost_usd"]) == ("niepelna", pytest.approx(3.5))


async def _stany_modeli(z) -> dict:
    return {m["model"]: m["stan"] for m in (await _agregaty(z))["modele"]}


async def test_run_w_toku_bez_krokow_modelu_czyni_jego_sume_niepelna_az_sie_skonczy(zespoly):
    async def ustaw(status: RunStatus) -> None:
        async with db_session.SessionLocal() as s:
            await s.execute(update(Run).where(Run.id == zespoly.run3).values(status=status))
            await s.commit()

    await ustaw(RunStatus.running)      # run3 ma tylko krok bez modelu
    assert (await _stany_modeli(zespoly))[MODEL] == "niepelna"

    await ustaw(RunStatus.to_accept)
    assert (await _stany_modeli(zespoly))[MODEL] == "pelna"


async def test_krok_bez_kosztu_czyni_niepelna_sume_tylko_swojego_modelu(zespoly):
    async with db_session.SessionLocal() as s:
        await s.execute(update(StepRun).where(StepRun.step_id == "b")
                        .values(cost_source="unavailable", cost_usd=None))
        await s.commit()

    stany = await _stany_modeli(zespoly)

    assert (stany[MODEL], stany["drugi-model"]) == ("niepelna", "pelna")


@pytest.mark.parametrize(
    ("status", "stan"), [(RunStatus.aborted, "niepelna"), (RunStatus.to_accept, "pelna")],
    ids=["przerwany", "do_odbioru"])
async def test_run_przerwany_ze_zmierzonym_krokiem_nie_dowodzi_pelnej_sumy(zespoly, status, stan):
    # z przerwanego runu mogla dotrzec tylko czesc zdarzen
    async with db_session.SessionLocal() as s:
        await s.execute(update(Run).where(Run.id == zespoly.run2).values(status=status))
        await s.commit()

    agregaty = await _agregaty(zespoly)
    (na_liscie,) = [r for r in agregaty["najdrozsze"] if r["run_id"] == zespoly.run2]

    assert {
        "run": (await _suma_jako(zespoly, "owner", "run2"))["stan"],
        "zespol": agregaty["suma"]["stan"],
        "modele": {m["stan"] for m in agregaty["modele"]},
        "najdrozsze": na_liscie["stan"],
    } == {"run": stan, "zespol": stan, "modele": {stan}, "najdrozsze": stan}


async def _dolacz_run(z, wzor: str = "run1", status: RunStatus = RunStatus.aborted) -> str:
    """Run tego samego zespolu, projektu i okresu co `wzor`, bez zadnego wiersza kroku."""
    async with db_session.SessionLocal() as s:
        stary = await s.get(Run, getattr(z, wzor))
        run = Run(
            tenant_id=stary.tenant_id, runner_id=stary.runner_id, project_id=stary.project_id,
            created_at=stary.created_at, status=status)
        s.add(run)
        await s.commit()
        return run.id


async def _stany_agregatow(z, **parametry) -> tuple[str, set[str]]:
    odp = await _agregaty(z, **parametry)
    return odp["suma"]["stan"], {m["stan"] for m in odp["modele"]}


@pytest.mark.parametrize("status", [RunStatus.aborted, RunStatus.failed, RunStatus.to_accept])
async def test_zakonczony_run_bez_zadnego_kroku_czyni_sumy_zespolu_i_modeli_niepelnymi(
    zespoly, status
):
    await _dolacz_run(zespoly, status=status)

    assert await _stany_agregatow(zespoly) == ("niepelna", {"niepelna"})
    assert await _stany_agregatow(zespoly, project_id=zespoly.projekt) == ("niepelna", {"niepelna"})
    assert (await _agregaty(zespoly))["suma"]["cost_usd"] == pytest.approx(7.5)


async def test_run_z_krokami_bez_agenta_i_pominietymi_nie_psuje_pelnej_sumy_zespolu(zespoly):
    run_id = await _dolacz_run(zespoly, status=RunStatus.to_accept)
    async with db_session.SessionLocal() as s:
        tenant_id = (await s.get(Run, run_id)).tenant_id
        s.add_all([
            StepRun(tenant_id=tenant_id, run_id=run_id, step_id="diff",
                    status=StepStatus.finished, cost_source="bez_agenta"),
            StepRun(tenant_id=tenant_id, run_id=run_id, step_id="x", status=StepStatus.skipped)])
        await s.commit()

    assert await _stany_agregatow(zespoly) == ("pelna", {"pelna"})


async def test_run_bez_krokow_spoza_filtra_nie_psuje_sumy_projektu_ani_cudzego_zespolu(zespoly):
    await _dolacz_run(zespoly, "run3")          # bez projektu

    assert await _stany_agregatow(zespoly, project_id=zespoly.projekt) == ("pelna", {"pelna"})
    assert (await _agregaty(zespoly, "owner_b"))["suma"]["stan"] == "pelna"


async def test_krok_cudzego_zespolu_nie_jest_dowodem_pomiaru_runu(zespoly):
    # nie `aborted`: ten sam z siebie daje sume niepelna i zaslonilby brak filtra najemcy
    run_id = await _dolacz_run(zespoly, status=RunStatus.to_accept)
    async with db_session.SessionLocal() as s:
        obcy = (await s.execute(
            select(StepRun.tenant_id).where(StepRun.step_id == "z"))).scalar_one()
        s.add(StepRun(tenant_id=obcy, run_id=run_id, step_id="obcy",
                      status=StepStatus.finished, cost_source="bez_agenta"))
        await s.commit()

    assert (await _agregaty(zespoly))["suma"]["stan"] == "niepelna"


async def test_niezmierzona_proba_bez_modelu_czyni_niepelna_sume_kazdego_modelu(zespoly):
    # agent zabity przed `result`: nie wiadomo, na ktorym modelu pracowal
    assert await _stany_agregatow(zespoly) == ("pelna", {"pelna"})   # w tym zmierzony bez modelu
    run_id = await _dolacz_run(zespoly, status=RunStatus.running)
    klient = await zespoly.klient(zespoly.owner)
    for nr, cialo in enumerate([
        {"kind": "step_failed", "step_id": "b", "text": "zabity"},
        {"kind": "run_finished", "step_id": "run"},
    ]):
        odp = await klient.post(
            "/api/events", json={"event_id": f"zabity-{nr}", "run_id": run_id, **cialo},
            headers={"Authorization": f"Bearer {TOKEN_A}"})
        assert odp.status_code == 200, odp.text

    assert await _stany_modeli(zespoly) == {
        MODEL: "niepelna", "drugi-model": "niepelna", None: "niepelna"}


# =================================================================================================
# 7. Runner: model i liczba narzedzi z wyjscia agenta
# =================================================================================================


def _init(model: str = MODEL) -> tuple:
    return linia(json.dumps({"type": "system", "subtype": "init", "model": model}))


def _uzycie_narzedzi(ile: int) -> tuple:
    narzedzia = [{"type": "tool_use", "name": "Bash", "input": {}} for _ in range(ile)]
    return linia(json.dumps({"type": "assistant", "message": {
        # inny niz w `init` (tak pisze subagent): model kroku to model sesji
        "role": "assistant", "model": "model-subagenta", "content": [tekst("robie"), *narzedzia]}}))


async def test_model_i_liczba_uzytych_narzedzi_pochodza_z_wyjscia_agenta(
    katalog, katalog_runu  # noqa: F811
):
    wynik, _ = await uruchom_krok(
        spec(), atrapa(_init(), _uzycie_narzedzi(2), _uzycie_narzedzi(1), result()),
        katalog, katalog_runu)

    assert (wynik.pomiar.model, wynik.pomiar.tool_calls) == (MODEL, 3)


async def test_agent_bez_narzedzi_ma_zmierzone_zero_a_bez_modelu_brak_modelu(
    katalog, katalog_runu  # noqa: F811
):
    wynik, _ = await uruchom_krok(spec(), atrapa(result()), katalog, katalog_runu)

    assert (wynik.pomiar.model, wynik.pomiar.tool_calls) == (None, 0)


async def test_agent_bez_wyniku_koncowego_nie_ma_zmierzonego_modelu_ani_narzedzi(
    katalog, katalog_runu  # noqa: F811
):
    wynik, _ = await uruchom_krok(spec(), atrapa(asystent(tekst("a")), kod=2), katalog, katalog_runu)

    assert wynik.pomiar == PomiarKroku()
    assert (wynik.pomiar.model, wynik.pomiar.tool_calls) == (None, None)


async def test_agent_podajacy_nazwe_modelu_ze_znakiem_nul_konczy_krok_sukcesem_bez_modelu(
    katalog, katalog_runu  # noqa: F811
):
    wynik, _ = await uruchom_krok(
        spec(), atrapa(_init("mo\x00del"), result()), katalog, katalog_runu)

    assert wynik.status == "zakonczony", wynik.powod
    assert (wynik.pomiar.model, wynik.pomiar.tool_calls) == (None, 0)


@pytest.mark.parametrize("model", ["m" * 101, "mo\x00del"], ids=["101_znakow", "znak_nul"])
async def test_nazwa_modelu_nie_do_zapisania_jest_odrzucona_przez_runnera_przed_wyslaniem(model):
    wyslane: list = []

    def kokpit(request: httpx.Request) -> httpx.Response:
        wyslane.append(request)
        return httpx.Response(200, json={"seq": 1})

    transport = httpx.MockTransport(kokpit)
    runner = Runner("http://kokpit", "token", transport=transport)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(NiewaznePoleZdarzenia, match="model"):
            await asyncio.wait_for(runner.send_event(
                client, run_id="r", step_id="s", kind="step_finished", model=model), LIMIT_S)

    assert wyslane == []
    assert list(runner._bufor.niepotwierdzone()) == []


# =================================================================================================
# 8. Silnik: sygnal "bez agenta", czas kroku i wariantu, pomiar przy konsensusie
# =================================================================================================


def _wynik(**pomiar) -> WynikKroku:
    return WynikKroku(status="zakonczony", powod=None, kod_wyjscia=0, pomiar=PomiarKroku(**pomiar))


def _agent_zmierzony(*kroki: str) -> Szpieg:
    return Szpieg(wyniki={
        k: _wynik(cost_usd=0.5, tokens_in=10, tokens_out=5, model=MODEL, tool_calls=2)
        for k in kroki})


Z_KROKIEM_SYSTEMOWYM = "name: w\nsteps:\n  a: {skill: s_a}\n  d: {system: diff, needs: [a]}\n"


async def test_silnik_oznacza_krok_systemowy_jako_bez_agenta_a_kroku_agenta_nie(tmp_path):
    s = swiat_silnika(tmp_path, [K("a")], tresc=Z_KROKIEM_SYSTEMOWYM)

    zdarzenia = await uruchom_run(s, _agent_zmierzony("a"))

    konce = {z["step_id"]: z for z in zdarzenia if z["kind"] in ("step_finished", "step_failed")}
    assert konce["d"].get("bez_agenta") is True
    assert not konce["a"].get("bez_agenta", False)
    assert (konce["a"]["model"], konce["a"]["tool_calls"]) == (MODEL, 2)


async def test_run_silnika_z_krokiem_systemowym_ma_w_kokpicie_sume_pelna(
    swiat, tmp_path  # noqa: F811
):
    s = swiat_silnika(tmp_path, [K("a")], tresc=Z_KROKIEM_SYSTEMOWYM)

    await _wyslij_do_kokpitu(swiat, await uruchom_run(s, _agent_zmierzony("a")))

    suma = await _suma(swiat)
    assert (suma["stan"], suma["cost_usd"]) == ("pelna", 0.5)


async def test_run_zatrzymany_przez_walidacje_oznacza_ja_jako_krok_bez_agenta(tmp_path):
    s = swiat_silnika(tmp_path, [K("a")], workflow=None)

    zdarzenia = await uruchom_run(s, Szpieg())

    assert jedno(zdarzenia, "step_failed", "walidacja").get("bez_agenta") is True


async def test_krok_systemowy_ktory_padl_z_wyjatkiem_tez_jest_krokiem_bez_agenta(
    tmp_path, monkeypatch
):
    async def pada(*a):
        raise RuntimeError("boom")

    monkeypatch.setitem(silnik.WYKONAWCY_SYSTEMOWI, "diff", pada)
    s = swiat_silnika(tmp_path, [K("a")], tresc=Z_KROKIEM_SYSTEMOWYM)

    zdarzenie = jedno(await uruchom_run(s, Szpieg()), "step_failed", "d")

    assert zdarzenie.get("bez_agenta") is True


async def test_agent_ktory_padl_z_wyjatkiem_nie_jest_krokiem_bez_agenta(tmp_path):
    async def agent(*a, **kw):
        raise RuntimeError("boom")

    s = swiat_silnika(tmp_path, [K("a")])

    zdarzenie = jedno(await uruchom_run(s, agent), "step_failed", "a")

    assert not zdarzenie.get("bez_agenta", False)


Z_BRAMKA = [K("a"), K("b", needs=("a",), extra=", approval: true")]


async def _do_bramki(s, agent) -> list[dict]:
    zdarzenia = await uruchom_run(s, agent)
    assert zdarzenia[-1]["kind"] == "step_waiting"
    return zdarzenia


async def _wznow(s, decyzja: str, agent) -> list[dict]:
    zdarzenia: list[dict] = []

    async def emit(zdarzenie: dict) -> None:
        zdarzenia.append(zdarzenie)

    await asyncio.wait_for(wznow_run(
        RUN_ID, "b", decyzja, emit, agent, profil=s.profil, dom=s.dom, root=s.root), LIMIT_S)
    return zdarzenia


async def test_odrzucenie_na_bramce_nie_psuje_pelnej_sumy_zmierzonych_krokow(
    swiat, tmp_path  # noqa: F811
):
    s = swiat_silnika(tmp_path, Z_BRAMKA)
    agent = _agent_zmierzony("a")
    await _wyslij_do_kokpitu(swiat, await _do_bramki(s, agent))
    odp = await swiat.klient.post(
        f"/api/runs/{swiat.run_id}/decision", json={"decyzja": "reject", "powod": "nie ten plan"})
    assert odp.status_code == 200, odp.text
    await _wyslij_do_kokpitu(swiat, await _wznow(s, "reject", agent))

    assert agent.kroki == ["a"]
    async with db_session.SessionLocal() as sesja:
        assert (await sesja.get(Run, swiat.run_id)).status == RunStatus.rejected
    suma = await _suma(swiat)
    assert (suma["stan"], suma["cost_usd"]) == ("pelna", 0.5)


async def test_krok_przerwany_smiercia_runnera_nie_jest_krokiem_bez_agenta(tmp_path):
    s = swiat_silnika(tmp_path, Z_BRAMKA)
    await _do_bramki(s, Szpieg())
    cp = wczytaj_checkpoint(s.katalog_runu)
    kroki = {**cp.kroki, "a": dataclasses.replace(cp.kroki["a"], stan=StanKroku.W_TOKU.value)}
    zapisz_checkpoint(s.katalog_runu, dataclasses.replace(cp, kroki=kroki))

    zdarzenie = jedno(await _wznow(s, "approve", Szpieg()), "step_failed", "a")

    assert not zdarzenie.get("bez_agenta", False)


async def test_krok_ze_zlym_wejsciem_foreach_nie_ma_zmierzonego_czasu(
    swiat, tmp_path  # noqa: F811
):
    s = swiat_silnika(
        tmp_path, [K("a"), K("b", needs=("a",), extra=", foreach: 'lista.json#pozycje'")],
        opcje_skilli={"a": {"produces": ["lista.json"]}})
    agent = Szpieg()

    zdarzenia = await uruchom_run(s, agent)      # agent nie zapisuje listy
    await _wyslij_do_kokpitu(swiat, zdarzenia)

    assert agent.kroki == ["a"]
    assert jedno(zdarzenia, "step_failed", "b").get("duration_ms") is None
    assert (await _wiersz(swiat.run_id, "b")).duration_ms is None
    assert (await _wiersz(swiat.run_id, "a")).duration_ms is not None


async def test_czas_kazdego_wariantu_jest_mierzony_osobno(tmp_path):
    async def agent(specyfikacja, *a, **kw) -> WynikKroku:
        await asyncio.sleep(1.0 if specyfikacja.agent_id == "a1" else 0.0)
        return _wynik()

    s = swiat_silnika(tmp_path, [K("a", extra=", fanout: 2")])

    zdarzenia = await uruchom_run(s, agent)

    czasy = {z["agent_id"]: z["duration_ms"] for z in zdarzenia if z["kind"] == "step_finished"}
    assert czasy["a1"] >= 900
    assert czasy["a2"] < czasy["a1"] - 500


async def test_wariant_ktory_padl_przed_uruchomieniem_agenta_nie_ma_zmierzonego_czasu(
    swiat, tmp_path, monkeypatch  # noqa: F811
):
    prawdziwy_zapis = silnik._zapisz_atomowo

    def zapis(sciezka, tresc):
        if sciezka.name == "manifest-a-a1.json":
            raise OSError("pełny dysk")
        prawdziwy_zapis(sciezka, tresc)

    monkeypatch.setattr(silnik, "_zapisz_atomowo", zapis)
    s = swiat_silnika(tmp_path, [K("a", extra=", fanout: 2")])
    agent = Szpieg()

    zdarzenia = await uruchom_run(s, agent)
    await _wyslij_do_kokpitu(swiat, zdarzenia)

    assert [w.spec.agent_id for w in agent.wywolania] == ["a2"]
    czasy = {z["agent_id"]: z["duration_ms"] for z in zdarzenia
             if z["kind"] in ("step_finished", "step_failed") and z["step_id"] == "a"}
    assert czasy["a1"] is None
    assert czasy["a2"] is not None
    wiersze = await _wiersze(swiat.run_id)
    assert wiersze[("a", "a1", 1)].duration_ms is None
    assert wiersze[("a", "a2", 1)].duration_ms is not None


async def test_niespelniony_konsensus_jednego_wariantu_nie_gubi_pomiaru_agenta(tmp_path):
    s = swiat_silnika(
        tmp_path, [K("a", extra=", consensus: 1")], opcje_skilli={"a": {"produces": ["plan.md"]}})

    zdarzenia = await uruchom_run(s, _agent_zmierzony("a"))   # brak pliku: brak werdyktu

    zdarzenie = jedno(zdarzenia, "step_failed", "a")
    assert zdarzenie["text"].startswith("konsensus 1 niespełniony")
    assert (zdarzenie["cost_usd"], zdarzenie["tokens_in"], zdarzenie["model"]) == (0.5, 10, MODEL)
