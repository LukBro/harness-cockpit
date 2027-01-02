"""Kontrakt API (HAR-69): każda odpowiedź ma model, schemat OpenAPI leży w repo i CI pilnuje zgodności.

Trzy warstwy:
  * schemat prawdziwej aplikacji `cockpit.api.app.app` (modele odpowiedzi, opisy błędów),
  * parytet kształtu JSON: `response_model` nie zmienia tego, co dostaje front i runner,
  * `tools/eksport_openapi.py` (importem, bez podprocesów): zapis, `--sprawdz`, krok w CI.

Pliki wspólne tylko z istniejących helperów (`sesja_testowa`); fixture bazy jak w
`test_status_runu.py`. Kryteria odhacza Team Manager.
"""
from __future__ import annotations

import copy
import hashlib
import importlib.metadata
import importlib.util
import json
import sys
import tomllib
import typing
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version
from pydantic import BaseModel, Field, create_model
from ruamel.yaml import YAML
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sse_starlette.sse import EventSourceResponse
from starlette.routing import Mount, Route

from cockpit.api import bus
from cockpit.api.app import app
from cockpit.api.schematy import Blad, odpowiedzi_bledow
from cockpit.db import session as db_session
from cockpit.db.models import Base, Event, Run, Runner, RunnerKind, RunStatus
from cockpit.services.workflow import Krok
from cockpit.settings import settings
from sesja_testowa import HASLO_TESTOWE, zaloguj_klienta, zaloz_wlasciciela

KORZEN = Path(__file__).resolve().parent.parent
NAGLOWEK_RUNNERA = {"Authorization": "Bearer tajne"}
SCHEMAT_BLEDU = {"$ref": "#/components/schemas/Blad"}

# Trasy wyłączone z kryterium „2xx z polami”: jawna lista, porównywana z rzeczywistością.
BEZ_TRESCI_204 = {
    ("POST", "/api/runners/odpowiedzi"),
    ("POST", "/api/konto/wyloguj"),
    ("POST", "/api/konto/wyloguj-wszedzie"),
    ("POST", "/api/konto/haslo"),
    ("POST", "/api/konto/haslo/dodaj"),       # HAR-216: pierwsze haslo konta z Google
    ("POST", "/api/konto/reset/potwierdz"),   # HAR-105: zmiana hasla tokenem z listu
    ("DELETE", "/api/skills/{skill_id}"),   # HAR-181: usuniecie skilla
    ("POST", "/api/zespoly/aktywny"),                    # HAR-217
    ("DELETE", "/api/zespol/czlonkowie/{user_id}"),
    ("POST", "/api/zespol/opusc"),
    ("POST", "/api/zespol/wlasnosc"),
    ("DELETE", "/api/zespol/zaproszenia/{id}"),
    ("DELETE", "/api/workflows/{name}"),    # HAR-282: usuniecie workflow
    ("POST", "/api/powiadomienia/{id}/przeczytane"),    # HAR-218
}
# HAR-216: przegladarka przychodzi tu nawigacja, odpowiedzia jest przekierowanie bez tresci
PRZEKIEROWANIA_302 = {
    ("GET", "/api/auth/google/start"),
    ("GET", "/api/auth/google/callback"),
}
STRUMIENIE_SSE = {
    ("GET", "/api/runners/stream"),
    ("GET", "/api/runs/{run_id}/events"),
}
TRASY_PUBLICZNE = {
    ("GET", "/api/health"),
    ("POST", "/api/konto/rejestracja"),
    ("POST", "/api/konto/logowanie"),
    ("POST", "/api/konto/reset"),             # HAR-105
    ("POST", "/api/konto/reset/potwierdz"),   # HAR-105
    ("GET", "/api/konto/konfiguracja"),       # HAR-105
    ("GET", "/api/auth/google/start"),        # HAR-216
    ("GET", "/api/auth/google/callback"),     # HAR-216
}
KODY_BLEDOW = {"401", "403", "404", "409", "422", "429", "500", "502"}   # 502: poczta (HAR-91)


# --- wyliczenie tras (jak w test_dostep_http.py, z trasami routera `konta`) ---------------------

def _trasy_aplikacji(trasy) -> list[APIRoute]:
    wynik: list[APIRoute] = []
    for route in trasy:
        if isinstance(route, APIRoute):
            wynik.append(route)
        elif hasattr(route, "original_router"):
            wynik.extend(_trasy_aplikacji(route.original_router.routes))
        elif isinstance(route, (Route, Mount)):
            continue  # docs/openapi i front statyczny, poza /api/
        else:
            pytest.fail(f"Wyliczenie tras nie rozpoznaje elementu {type(route).__name__} "
                        f"({getattr(route, 'path', '?')}); nie wolno go pominąć po cichu")
    return wynik


def _trasy_api() -> dict[tuple[str, str], APIRoute]:
    wynik = {}
    for route in _trasy_aplikacji(app.routes):
        if route.path.startswith("/api/"):
            for metoda in route.methods:
                wynik[(metoda, route.path)] = route
    return wynik


TRASY = _trasy_api()
TRASY_ID = [f"{m} {p}" for m, p in TRASY]


def _jest_strumieniem_sse(route: APIRoute) -> bool:
    if isinstance(route.response_class, type) and issubclass(route.response_class, EventSourceResponse):
        return True
    zwracany = typing.get_type_hints(route.endpoint).get("return")
    return isinstance(zwracany, type) and issubclass(zwracany, EventSourceResponse)


# --- schemat prawdziwej aplikacji -------------------------------------------------------------

@pytest.fixture(scope="module")
def schemat() -> dict:
    """Świeży schemat aplikacji (bez cache), niezależny od `tools/eksport_openapi.py`."""
    poprzedni = app.openapi_schema
    app.openapi_schema = None
    try:
        return copy.deepcopy(app.openapi())
    finally:
        app.openapi_schema = poprzedni


def _operacja(schemat: dict, klucz: tuple[str, str]) -> dict:
    metoda, _ = klucz
    # OpenAPI zapisuje ścieżkę bez konwertera (`{id:path}` → `{id}`), jak `path_format` trasy.
    return schemat["paths"][TRASY[klucz].path_format][metoda.lower()]


def _rozwin(schemat: dict, wezel: dict) -> dict:
    """Idzie za `$ref` (także w pojedynczym `allOf`) do definicji w components."""
    if "allOf" in wezel and len(wezel["allOf"]) == 1:
        wezel = wezel["allOf"][0]
    if "$ref" in wezel:
        nazwa = wezel["$ref"].rsplit("/", 1)[-1]
        return schemat["components"]["schemas"][nazwa]
    return wezel


def _nazwa_ref(wezel: dict) -> str | None:
    if "allOf" in wezel and len(wezel["allOf"]) == 1:
        wezel = wezel["allOf"][0]
    return wezel["$ref"].rsplit("/", 1)[-1] if "$ref" in wezel else None


def _typy(schemat: dict, pole: dict) -> set[str]:
    """Zbiór typów pola, np. {"string", "null"}; wariant `$ref` do enuma liczy się jako jego typ."""
    warianty = pole["anyOf"] if "anyOf" in pole else [pole]
    typy: set[str] = set()
    for w in warianty:
        typy.add(_rozwin(schemat, w).get("type", "?"))
    return typy


def _tresc_json(odpowiedz: dict) -> dict:
    return odpowiedz["content"]["application/json"]["schema"]


def _model_odpowiedzi(schemat: dict, klucz: tuple[str, str]) -> tuple[str, bool]:
    """Nazwa modelu 2xx trasy i informacja, czy odpowiedź jest tablicą takich modeli."""
    op = _operacja(schemat, klucz)
    kody = [k for k in op["responses"] if k.startswith("2")]
    assert len(kody) == 1, f"{klucz}: oczekiwano jednej odpowiedzi 2xx, jest {kody}"
    tresc = _tresc_json(op["responses"][kody[0]])
    if tresc.get("type") == "array":
        return _nazwa_ref(tresc["items"]), True
    return _nazwa_ref(tresc), False


# =================================================================================================
# 1. Każda trasa /api/* ma model odpowiedzi 2xx z polami
# =================================================================================================

def test_wyliczenie_tras_obejmuje_trasy_aplikacji_i_routera_kont():
    znane = (BEZ_TRESCI_204 | STRUMIENIE_SSE | TRASY_PUBLICZNE | {
        ("POST", "/api/runners/register"), ("POST", "/api/runners/heartbeat"),
        ("POST", "/api/runs"), ("POST", "/api/events"), ("GET", "/api/runs/{run_id}"),
        ("GET", "/api/pliki"), ("GET", "/api/pliki/lista"), ("PUT", "/api/pliki"),
        ("GET", "/api/runners"), ("GET", "/api/katalog"), ("POST", "/api/katalog/odswiez"),
        ("GET", "/api/projects"), ("POST", "/api/projects"),
        ("PATCH", "/api/projects/{project_id}"),
        ("GET", "/api/projects/{project_id}"),                  # HAR-278
        ("GET", "/api/skills"), ("GET", "/api/skills/{skill_id}"),
        ("PUT", "/api/skills/{skill_id}"), ("POST", "/api/skills"),
        ("GET", "/api/workflows"), ("PUT", "/api/workflows/{name}"),
        ("GET", "/api/workflows/{name}/validate"),
        ("POST", "/api/workflows/{name}/run"),                  # HAR-182
        ("GET", "/api/workflows/{name}/presets"),               # HAR-248
        ("GET", "/api/workflows/{name}"),("POST", "/api/workflows/{name}/validate"),   # HAR-279
        ("PUT", "/api/workflows/{name}/structure"),
        ("GET", "/api/runs/{run_id}/artifacts/{p:path}"),       # HAR-182
        ("GET", "/api/runs/{run_id}/graf"),                     # HAR-213
        ("GET", "/api/runs/{run_id}/konsensus/{step_id}"),      # HAR-215
        ("GET", "/api/konto/ja"),("GET", "/api/runs/{run_id}/diff"),
        ("GET", "/api/runs/{run_id}/dowody"), ("POST", "/api/runs/{run_id}/decyzja-odbioru"),
        ("POST", "/api/runs/{run_id}/cancel"),
        ("POST", "/api/runs/{run_id}/pominiecie-ostrzezenia"),         # HAR-246
        ("GET", "/api/ustawienia/poczta"), ("POST", "/api/ustawienia/poczta/test"),   # HAR-91
        ("POST", "/api/runnery"), ("GET", "/api/runnery"),                            # HAR-119
        ("DELETE", "/api/runnery/{runner_id}"),                                       # HAR-119
        ("GET", "/api/zespoly"), ("POST", "/api/zaproszenia/przyjmij"),               # HAR-217
        ("GET", "/api/zespoly/token"),
        ("GET", "/api/zespol/czlonkowie"), ("PATCH", "/api/zespol/czlonkowie/{user_id}"),
        ("GET", "/api/zespol/zaproszenia"), ("POST", "/api/zespol/zaproszenia"),
        ("POST", "/api/zespol/zaproszenia/{id}/ponow"),
        ("POST", "/api/projects/{project_id}/capabilities/{nazwa:path}/sprawdzenie"),      # HAR-280
        ("POST", "/api/projects/{project_id}/gotowosc"),                              # HAR-280
        ("POST", "/api/projects/wybor-katalogu"),                                     # HAR-281
        ("GET", "/api/role"),                                                       # HAR-195
        ("POST", "/api/workflows/{name}/duplicate"), ("GET", "/api/workflows/{name}/export"),  # HAR-282
        ("POST", "/api/workflow-import/check"), ("POST", "/api/workflow-import"),
        ("GET", "/api/powiadomienia"),                                              # HAR-218
        ("GET", "/api/powiadomienia/ustawienia"), ("PUT", "/api/powiadomienia/ustawienia"),
        ("GET", "/api/ustawienia/google"),                                          # HAR-216
    })
    assert znane <= set(TRASY), f"brakuje tras: {sorted(znane - set(TRASY))}"


def test_lista_wylaczen_204_zgadza_sie_z_rzeczywistoscia():
    for klucz in BEZ_TRESCI_204:
        assert klucz in TRASY, f"nieaktualny wpis na liście wyłączeń: {klucz}"
        assert TRASY[klucz].status_code == 204, f"{klucz} nie jest trasą 204"
    # odwrotnie: żadna trasa 204 spoza listy nie schowa się przed kryterium „2xx z polami”
    ukryte = sorted(k for k, r in TRASY.items() if r.status_code == 204 and k not in BEZ_TRESCI_204)
    assert ukryte == []


def test_lista_wylaczen_strumieni_sse_zgadza_sie_z_rzeczywistoscia():
    for klucz in STRUMIENIE_SSE:
        assert klucz in TRASY, f"nieaktualny wpis na liście wyłączeń: {klucz}"
        assert _jest_strumieniem_sse(TRASY[klucz]), f"{klucz} nie jest strumieniem SSE"
    ukryte = sorted(k for k, r in TRASY.items()
                    if _jest_strumieniem_sse(r) and k not in STRUMIENIE_SSE)
    assert ukryte == []


def test_lista_przekierowan_zgadza_sie_z_rzeczywistoscia():
    for klucz in PRZEKIEROWANIA_302:
        assert klucz in TRASY, f"nieaktualny wpis na liście wyłączeń: {klucz}"
        assert TRASY[klucz].status_code == 302, f"{klucz} nie jest przekierowaniem"
    ukryte = sorted(k for k, r in TRASY.items()
                    if r.status_code == 302 and k not in PRZEKIEROWANIA_302)
    assert ukryte == []


BEZ_MODELU = BEZ_TRESCI_204 | STRUMIENIE_SSE | PRZEKIEROWANIA_302


@pytest.mark.parametrize("klucz", [k for k in TRASY if k not in BEZ_MODELU],
                         ids=lambda k: f"{k[0]} {k[1]}")
def test_odpowiedz_sukcesu_trasy_to_model_z_polami_a_nie_pusty_slownik(schemat, klucz):
    op = _operacja(schemat, klucz)
    kody = [k for k in op["responses"] if k.startswith("2")]
    # trasa bez jawnego `status_code` ma w FastAPI domyślne 200
    assert kody == [str(TRASY[klucz].status_code or 200)]
    tresc = _tresc_json(op["responses"][kody[0]])
    element = tresc["items"] if tresc.get("type") == "array" else tresc
    nazwa = _nazwa_ref(element)
    assert nazwa is not None, f"{klucz}: odpowiedź bez modelu: {tresc}"
    assert _rozwin(schemat, element).get("properties"), f"{klucz}: model {nazwa} bez pól"


@pytest.mark.parametrize("klucz", [k for k in TRASY if k not in BEZ_MODELU],
                         ids=lambda k: f"{k[0]} {k[1]}")
def test_trasa_api_ma_response_model_z_klasy_pydantic(klucz):
    model = TRASY[klucz].response_model
    if typing.get_origin(model) is list:
        (model,) = typing.get_args(model)
    assert isinstance(model, type) and issubclass(model, BaseModel), f"{klucz}: {model!r}"


def test_modele_odpowiedzi_tras_maja_uzgodnione_nazwy(schemat):
    oczekiwane = {
        ("GET", "/api/health"): ("Zdrowie", False),
        ("POST", "/api/runners/heartbeat"): ("Zdrowie", False),
        ("POST", "/api/runners/register"): ("RunnerZameldowany", False),
        ("POST", "/api/runs"): ("RunUtworzony", False),
        ("POST", "/api/events"): ("ZdarzeniePrzyjete", False),
        ("GET", "/api/runs/{run_id}"): ("RunSzczegoly", False),
        ("GET", "/api/runs/{run_id}/diff"): ("DiffRunu", False),
        ("POST", "/api/runs/{run_id}/integrate"): ("Zintegrowano", False),
        ("POST", "/api/runs/{run_id}/commit"): ("Zacommitowano", False),
        ("GET", "/api/runs/{run_id}/dowody"): ("DowodyRunu", False),
        ("POST", "/api/runs/{run_id}/decyzja-odbioru"): ("DecyzjaOdbioru", False),
        ("POST", "/api/runs/{run_id}/cancel"): ("RunAnulowany", False),
        ("POST", "/api/runs/{run_id}/pominiecie-ostrzezenia"): ("OstrzezeniePominiete", False),
        ("GET", "/api/pliki"): ("PlikOdczytany", False),
        ("GET", "/api/pliki/lista"): ("ListaPlikow", False),
        ("PUT", "/api/pliki"): ("PlikZapisany", False),
        ("GET", "/api/runners"): ("RunnerZespolu", True),
        ("GET", "/api/runs"): ("RunNaLiscie", True),
        ("GET", "/api/katalog"): ("Katalog", False),
        ("POST", "/api/katalog/odswiez"): ("KatalogOdswiezony", False),
        ("GET", "/api/projects"): ("Projekt", True),
        ("POST", "/api/projects"): ("Projekt", False),
        ("POST", "/api/projects/wybor-katalogu"): ("WyborKatalogu", False),         # HAR-281
        ("PATCH", "/api/projects/{project_id}"): ("CapabilitiesProjektu", False),
        ("GET", "/api/projects/{project_id}"): ("CapabilitiesProjektu", False),     # HAR-278
        ("GET", "/api/role"): ("ListaRol", False),                                  # HAR-195
        ("GET", "/api/skills"): ("ListaSkilli", False),
        ("GET", "/api/skills/{skill_id}"): ("SkillSzczegoly", False),
        ("PUT", "/api/skills/{skill_id}"): ("SkillSzczegoly", False),
        ("POST", "/api/skills"): ("SkillSzczegoly", False),
        ("GET", "/api/workflows"): ("WorkflowNaLiscie", True),
        ("PUT", "/api/workflows/{name}"): ("OdpowiedzWalidacji", False),
        ("GET", "/api/workflows/{name}/validate"): ("OdpowiedzWalidacji", False),
        ("POST", "/api/workflows/{name}/run"): ("RunUtworzony", False),
        ("GET", "/api/workflows/{name}/presets"): ("PodsumowaniePresetow", False),   # HAR-248
        ("GET", "/api/workflows/{name}"): ("StrukturaWorkflowu", False),   # HAR-279
        ("POST", "/api/workflows/{name}/validate"): ("OdpowiedzWalidacji", False),
        ("PUT", "/api/workflows/{name}/structure"): ("OdpowiedzZapisuStruktury", False),
        ("GET", "/api/runs/{run_id}/artifacts/{p:path}"): ("Artefakt", False),
        ("GET", "/api/runs/{run_id}/graf"): ("KrokGrafu", True),
        ("GET", "/api/runs/{run_id}/konsensus/{step_id}"): ("KonsensusKroku", False),   # HAR-215
        ("POST", "/api/konto/rejestracja"): ("TokenCsrf", False),
        ("POST", "/api/konto/logowanie"): ("TokenCsrf", False),
        ("GET", "/api/konto/ja"): ("Profil", False),
        ("POST", "/api/konto/reset"): ("ResetPrzyjety", False),                     # HAR-105
        ("GET", "/api/konto/konfiguracja"): ("KonfiguracjaKonta", False),           # HAR-105
        ("GET", "/api/ustawienia/poczta"): ("UstawieniaPoczty", False),             # HAR-91
        ("GET", "/api/ustawienia/google"): ("UstawieniaGoogle", False),             # HAR-216
        ("POST", "/api/ustawienia/poczta/test"): ("PocztaTestowaWyslana", False),   # HAR-91
        ("GET", "/api/zespoly"): ("ZespolUzytkownika", True),                        # HAR-217
        ("GET", "/api/zespoly/token"): ("TokenCsrf", False),
        ("POST", "/api/zaproszenia/przyjmij"): ("PrzyjeteZaproszenie", False),
        ("GET", "/api/zespol/czlonkowie"): ("CzlonekZespolu", True),
        ("PATCH", "/api/zespol/czlonkowie/{user_id}"): ("CzlonekZespolu", False),
        ("GET", "/api/zespol/zaproszenia"): ("ZaproszenieOczekujace", True),
        ("POST", "/api/zespol/zaproszenia"): ("ZaproszenieWystawione", False),
        ("POST", "/api/zespol/zaproszenia/{id}/ponow"): ("ZaproszenieWystawione", False),
        ("POST", "/api/projects/{project_id}/capabilities/{nazwa:path}/sprawdzenie"):
            ("WynikSprawdzenia", False),                                            # HAR-280
        ("POST", "/api/projects/{project_id}/gotowosc"): ("Gotowosc", False),       # HAR-280
        ("GET", "/api/runs/{run_id}/zuzycie"): ("SumaZuzycia", False),              # HAR-248
        ("GET", "/api/zuzycie"): ("ZuzycieZespolu", False),
    }
    rzeczywiste = {k: _model_odpowiedzi(schemat, k) for k in oczekiwane}
    assert rzeczywiste == oczekiwane


# =================================================================================================
# 2. Błędy opisane modelem Blad
# =================================================================================================

def _kody_bledow(schemat: dict, klucz: tuple[str, str]) -> set[str]:
    return {k for k in _operacja(schemat, klucz)["responses"] if int(k) >= 400}


@pytest.mark.parametrize("klucz", list(TRASY), ids=lambda k: f"{k[0]} {k[1]}")
def test_kazdy_kod_bledu_trasy_jest_opisany_modelem_blad(schemat, klucz):
    odpowiedzi = _operacja(schemat, klucz)["responses"]
    bledy = {k: o for k, o in odpowiedzi.items() if int(k) >= 400}
    assert bledy, f"{klucz}: brak opisanych błędów"
    for kod, odpowiedz in bledy.items():
        assert _tresc_json(odpowiedz) == SCHEMAT_BLEDU, f"{klucz} {kod}"


def test_schemat_nie_zawiera_domyslnego_bledu_walidacji_fastapi(schemat):
    nazwy = set(schemat["components"]["schemas"])
    assert not nazwy & {"HTTPValidationError", "ValidationError"}
    assert "HTTPValidationError" not in json.dumps(schemat)


@pytest.mark.parametrize("klucz", list(TRASY), ids=lambda k: f"{k[0]} {k[1]}")
def test_kazda_trasa_opisuje_blad_wewnetrzny_500(schemat, klucz):
    assert "500" in _kody_bledow(schemat, klucz)


@pytest.mark.parametrize("klucz", sorted(set(TRASY) - TRASY_PUBLICZNE),
                         ids=lambda k: f"{k[0]} {k[1]}")
def test_trasa_chroniona_opisuje_brak_uwierzytelnienia_401(schemat, klucz):
    assert "401" in _kody_bledow(schemat, klucz)


def test_zdrowie_jako_trasa_publiczna_nie_obiecuje_bledow_dostepu(schemat):
    kody = _kody_bledow(schemat, ("GET", "/api/health"))
    assert not kody & {"401", "403", "404", "409", "429"}


def test_zbior_kodow_bledow_w_calym_schemacie_jest_zamkniety(schemat):
    uzyte = {k for klucz in TRASY for k in _kody_bledow(schemat, klucz)}
    assert uzyte == KODY_BLEDOW


@pytest.mark.parametrize(("klucz", "oczekiwane"), [
    (("POST", "/api/runs"), {"401", "403", "409", "422", "500"}),
    (("PUT", "/api/pliki"), {"401", "403", "409", "422", "500"}),
    (("GET", "/api/pliki"), {"401", "409", "422", "500"}),
    (("GET", "/api/pliki/lista"), {"401", "409", "422", "500"}),
    (("POST", "/api/katalog/odswiez"), {"401", "409", "500"}),
    (("POST", "/api/projects"), {"401", "403", "404", "409", "422", "500"}),
    (("GET", "/api/projects"), {"401", "500"}),
    (("POST", "/api/projects/wybor-katalogu"), {"401", "403", "404", "409", "422", "500"}),   # HAR-281
    (("PATCH", "/api/projects/{project_id}"), {"401", "403", "404", "409", "422", "500"}),
    (("GET", "/api/projects/{project_id}"), {"401", "403", "404", "409", "422", "500"}),   # HAR-278
    (("GET", "/api/role"), {"401", "500"}),                                    # HAR-195
    (("GET", "/api/skills"), {"401", "404", "422", "500"}),
    (("GET", "/api/skills/{skill_id}"), {"401", "403", "404", "409", "422", "500"}),
    (("PUT", "/api/skills/{skill_id}"), {"401", "403", "404", "409", "422", "500"}),
    (("POST", "/api/skills"), {"401", "403", "404", "409", "422", "500"}),
    (("DELETE", "/api/skills/{skill_id}"), {"401", "403", "404", "409", "422", "500"}),
    (("GET", "/api/workflows"), {"401", "403", "404", "409", "422", "500"}),
    (("PUT", "/api/workflows/{name}"), {"401", "403", "404", "409", "422", "500"}),
    (("GET", "/api/workflows/{name}/validate"), {"401", "403", "404", "409", "422", "500"}),
    (("POST", "/api/workflows/{name}/run"), {"401", "403", "404", "409", "422", "500"}),
    (("GET", "/api/workflows/{name}/presets"), {"401", "403", "404", "409", "422", "500"}),  # HAR-248
    (("GET", "/api/workflows/{name}"), {"401", "403", "404", "409", "422", "500"}),   # HAR-279
    (("POST", "/api/workflows/{name}/validate"), {"401", "403", "404", "409", "422", "500"}),
    (("PUT", "/api/workflows/{name}/structure"), {"401", "403", "404", "409", "422", "500"}),
    (("GET", "/api/runs/{run_id}/artifacts/{p:path}"), {"401", "403", "404", "409", "422", "500"}),
    (("DELETE", "/api/workflows/{name}"), {"401", "403", "404", "409", "422", "500"}),   # HAR-282
    (("POST", "/api/workflows/{name}/duplicate"), {"401", "403", "404", "409", "422", "500"}),
    (("GET", "/api/workflows/{name}/export"), {"401", "403", "404", "409", "422", "500"}),
    (("POST", "/api/workflow-import/check"), {"401", "403", "404", "409", "422", "500"}),
    (("POST", "/api/workflow-import"), {"401", "403", "404", "409", "422", "500"}),
    (("GET", "/api/runs"), {"401", "422", "500"}),
    (("GET", "/api/runs/{run_id}/graf"), {"401", "403", "404", "409", "422", "500"}),   # HAR-213
    (("GET", "/api/runs/{run_id}/konsensus/{step_id}"), {"401", "404", "422", "500"}),   # HAR-215
    (("GET", "/api/runs/{run_id}"), {"401", "404", "422", "500"}),   # HAR-202: po_seq
    (("GET", "/api/runs/{run_id}/diff"), {"401", "404", "409", "422", "500"}),
    (("POST", "/api/runs/{run_id}/integrate"), {"401", "403", "404", "409", "422", "500"}),
    (("POST", "/api/runs/{run_id}/commit"), {"401", "403", "404", "409", "422", "500"}),
    (("GET", "/api/runs/{run_id}/dowody"), {"401", "404", "422", "500"}),
    (("POST", "/api/runs/{run_id}/decyzja-odbioru"), {"401", "403", "404", "409", "422", "500"}),
    (("POST", "/api/runs/{run_id}/cancel"), {"401", "403", "404", "409", "422", "500"}),
    (("POST", "/api/runs/{run_id}/pominiecie-ostrzezenia"),
     {"401", "403", "404", "409", "422", "500"}),                              # HAR-246
    (("POST", "/api/events"), {"401", "404", "422", "500"}),
    (("POST", "/api/runners/odpowiedzi"), {"401", "404", "422"}),
    (("POST", "/api/konto/logowanie"), {"401", "422", "429", "500"}),
    (("POST", "/api/konto/rejestracja"), {"409", "422", "500"}),
    (("POST", "/api/konto/reset"), {"409", "422", "500"}),                        # HAR-105
    (("POST", "/api/konto/reset/potwierdz"), {"401", "409", "422", "500"}),       # HAR-105
    (("GET", "/api/konto/konfiguracja"), {"500"}),                                # HAR-105
    (("GET", "/api/ustawienia/poczta"), {"401", "500"}),                        # HAR-91
    (("GET", "/api/ustawienia/google"), {"401", "500"}),                        # HAR-216
    (("POST", "/api/konto/haslo/dodaj"), {"401", "403", "409", "422", "500"}),  # HAR-216
    (("POST", "/api/ustawienia/poczta/test"), {"401", "403", "409", "500", "502"}),   # HAR-91
    (("POST", "/api/runnery"), {"401", "403", "409", "422", "500"}),              # HAR-119
    (("GET", "/api/runnery"), {"401", "500"}),                                    # HAR-119
    (("DELETE", "/api/runnery/{runner_id}"), {"401", "403", "404", "409", "422", "500"}),   # HAR-119
    # HAR-217
    (("GET", "/api/zespoly"), {"401", "500"}),
    (("GET", "/api/zespoly/token"), {"401", "500"}),
    (("POST", "/api/zespoly/aktywny"), {"401", "403", "404", "422", "500"}),
    (("POST", "/api/zaproszenia/przyjmij"), {"401", "403", "404", "422", "500"}),
    (("GET", "/api/zespol/czlonkowie"), {"401", "403", "500"}),
    (("PATCH", "/api/zespol/czlonkowie/{user_id}"), {"401", "403", "404", "409", "422", "500"}),
    (("DELETE", "/api/zespol/czlonkowie/{user_id}"), {"401", "403", "404", "409", "422", "500"}),
    (("POST", "/api/zespol/opusc"), {"401", "403", "409", "500"}),
    (("POST", "/api/zespol/wlasnosc"), {"401", "403", "404", "409", "422", "500"}),
    (("GET", "/api/zespol/zaproszenia"), {"401", "403", "500"}),
    (("POST", "/api/zespol/zaproszenia"), {"401", "403", "409", "422", "500"}),
    (("POST", "/api/zespol/zaproszenia/{id}/ponow"), {"401", "403", "404", "409", "422", "500"}),
    (("DELETE", "/api/zespol/zaproszenia/{id}"), {"401", "403", "404", "409", "422", "500"}),
    (("POST", "/api/projects/{project_id}/capabilities/{nazwa:path}/sprawdzenie"),
     {"401", "403", "404", "409", "422", "500"}),                              # HAR-280
    # HAR-280: runner offline i blad jednego warunku daja 200 ze stanem warunku;
    # 409 tylko z HAR-217 (naglowek innego zespolu)
    (("POST", "/api/projects/{project_id}/gotowosc"),
     {"401", "403", "404", "409", "422", "500"}),
    # HAR-218
    (("GET", "/api/powiadomienia"), {"401", "500"}),
    (("POST", "/api/powiadomienia/{id}/przeczytane"), {"401", "403", "404", "500"}),
    (("GET", "/api/powiadomienia/ustawienia"), {"401", "500"}),
    (("PUT", "/api/powiadomienia/ustawienia"), {"401", "403", "404", "422", "500"}),
    # HAR-248: brak uprawnienia do sumy runu to 200 ze stanem, do agregatow 403
    (("GET", "/api/runs/{run_id}/zuzycie"), {"401", "404", "500"}),
    (("GET", "/api/zuzycie"), {"401", "403", "422", "500"}),
],ids=lambda v: f"{v[0]} {v[1]}" if isinstance(v, tuple) else "kody")
def test_trasa_opisuje_kody_bledow_ktore_faktycznie_moze_zwrocic(schemat, klucz, oczekiwane):
    assert oczekiwane <= _kody_bledow(schemat, klucz)


def test_rejestracja_nie_obiecuje_limitu_prob_bo_ten_ma_tylko_logowanie(schemat):
    # `zarejestruj` rzuca tylko StanNiemozliwy (409); 429 pochodzi z limitu prób logowania
    assert "429" not in _kody_bledow(schemat, ("POST", "/api/konto/rejestracja"))


def test_lista_projektow_bez_parametrow_nie_obiecuje_bledu_walidacji_422(schemat):
    # trasa bez wejścia nie ma czego walidować: dokładny zbiór, nie podzbiór
    # 403: sesja usuniętego z aktywnego zespołu (HAR-217)
    assert _kody_bledow(schemat, ("GET", "/api/projects")) == {"401", "403", "500"}


def test_lista_rol_bez_parametrow_nie_obiecuje_bledu_walidacji_ani_konfliktu(schemat):
    assert _kody_bledow(schemat, ("GET", "/api/role")) == {"401", "500"}


def test_podglad_wersji_skilla_ma_opcjonalny_zakres_tylko_globalny(schemat):
    parametry = {p["name"]: p for p in _operacja(
        schemat, ("GET", "/api/skills/{skill_id}"))["parameters"]}
    assert parametry["scope"]["in"] == "query"
    assert parametry["scope"].get("required", False) is False
    pole = parametry["scope"]["schema"]
    wartosci = set()
    for wariant in pole.get("anyOf", [pole]):
        wariant = _rozwin(schemat, wariant)
        if wariant.get("type") != "null":
            wartosci |= set(wariant.get("enum", [wariant.get("const")]))
    assert wartosci == {"global"}


def test_lista_skilli_czyta_tylko_cache_wiec_nie_obiecuje_konfliktu_409(schemat):
    # lista nie pyta runnera: dokładny zbiór, nie podzbiór; 403 to brak członkostwa (HAR-217)
    assert _kody_bledow(schemat, ("GET", "/api/skills")) == {"401", "403", "404", "422", "500"}


def test_lista_runow_opisuje_blad_walidacji_422_wlasnym_opisem_i_modelem_blad(schemat):
    # bez jawnego 422 FastAPI dokłada własną odpowiedź ("Validation Error",
    # HTTPValidationError) trasie z parametrem zapytania
    odpowiedz = _operacja(schemat, ("GET", "/api/runs"))["responses"]["422"]
    assert odpowiedz["description"] == "Niepoprawne dane wejściowe"
    assert _tresc_json(odpowiedz) == SCHEMAT_BLEDU


# =================================================================================================
# 3. Model Blad
# =================================================================================================

def test_blad_wymaga_pola_detail_a_aktywny_run_id_i_problemy_sa_opcjonalne(schemat):
    # HAR-182: start runu z bledami walidacji (422) niesie liste problemow obok `detail`
    blad = schemat["components"]["schemas"]["Blad"]
    assert set(blad["required"]) == {"detail"}
    assert set(blad["properties"]) == {"detail", "aktywny_run_id", "problemy"}


def test_problemy_bledu_to_lista_problemow_kroku_albo_brak(schemat):
    pole = schemat["components"]["schemas"]["Blad"]["properties"]["problemy"]
    assert _typy(schemat, pole) == {"array", N}
    lista = next(w for w in pole["anyOf"] if w.get("type") == "array")
    element = _rozwin(schemat, lista["items"])
    assert set(element["properties"]) == {"poziom", "krok", "komunikat", "kod"}
    assert set(element["required"]) == {"poziom", "krok", "komunikat", "kod"}


def test_start_runu_workflow_i_podglad_artefaktu_odpowiadaja_kodem_200():
    assert (TRASY[("POST", "/api/workflows/{name}/run")].status_code or 200) == 200
    assert (TRASY[("GET", "/api/runs/{run_id}/artifacts/{p:path}")].status_code or 200) == 200


def test_sciezka_artefaktu_w_schemacie_to_parametr_p_bez_konwertera_a_projekt_startu_jest_w_zapytaniu(
    schemat,
):
    sciezki = schemat["paths"]
    artefakt = sciezki["/api/runs/{run_id}/artifacts/{p}"]["get"]
    start = sciezki["/api/workflows/{name}/run"]["post"]
    assert {(p["name"], p["in"]) for p in artefakt["parameters"]} == {
        ("run_id", "path"), ("p", "path")}
    assert {(p["name"], p["in"]) for p in start["parameters"]} == {
        ("name", "path"), ("project", "query"), ("preset", "query")}   # preset: HAR-248


def test_detail_bledu_dopuszcza_napis_i_liste_bledow_walidacji(schemat):
    detail = schemat["components"]["schemas"]["Blad"]["properties"]["detail"]
    assert {w["type"] for w in detail["anyOf"]} == {"string", "array"}


def test_aktywny_run_id_bledu_to_napis_albo_brak(schemat):
    pole = schemat["components"]["schemas"]["Blad"]["properties"]["aktywny_run_id"]
    assert _typy(schemat, pole) == {"string", "null"}


# =================================================================================================
# 4. Pola modeli 1:1 z kodem
# =================================================================================================

S, INT, B, N = "string", "integer", "boolean", "null"

# model -> {pole: zbiór typów}; każde pole jest wymagane (klucz zawsze obecny w odpowiedzi,
# także gdy wartość to null: brak pomiaru zapisujemy jako brak, nie jako pominięty klucz).
POLA_MODELI = {
    "Zdrowie": {"status": {S}},
    "RunnerZameldowany": {"runner_id": {S}, "tenant_id": {S}, "heartbeat_co_s": {INT}},
    "RunUtworzony": {"run_id": {S}},
    # HAR-126: po anulowaniu powod jest zawsze ustawiony, wiec nie null (brak powodu to blad)
    "RunAnulowany": {"run_id": {S}, "status": {S}, "reason": {S}},
    "OstrzezeniePominiete": {"run_id": {S}, "step_id": {S}},   # HAR-246
    "ZdarzeniePrzyjete": {"seq": {INT}},
    "ZdarzenieRunu": {"seq": {INT}, "kind": {S}, "text": {S}, "step_id": {S}, "agent_type": {S},
                      "agent_id": {S}, "text_truncated": {B}, "text_full_len": {INT, N}, "at": {S}},
    "RunSzczegoly": {"id": {S}, "workflow": {S}, "status": {S}, "runner_kind": {S},
                     "reason": {S, N}, "events": {"array"}, "steps": {"array"},
                     "pokrycie": {"object", N}},
    "PokrycieRunu": {"zaplanowane": {INT}, "wykonane": {INT}, "pominiete": {INT},
                     "powody": {"object"}, "stan": {S}},
    "KrokRunu": {"step_id": {S}, "agent_id": {S}, "attempt": {INT}, "status": {S},
                 "reason": {S, N}, "cost_usd": {"number", N}, "tokens_in": {INT, N},
                 "tokens_out": {INT, N}, "num_turns": {INT, N}, "session_id": {S, N}},
    "RunNaLiscie": {"id": {S}, "workflow": {S}, "status": {S}, "created_at": {S},
                    "project_id": {S, N}, "ticket_id": {S, N}},
    # HAR-213: zaleznosci kroku z definicji runu
    "KrokGrafu": {"id": {S}, "needs": {"array"}, "consensus": {INT, N}},
    # HAR-215: konsensus kroku; brak danych to null, klucz zawsze obecny
    "KonsensusKroku": {"step_id": {S}, "k": {INT, N}, "n": {INT, N}, "status": {S, N},
                       "zgodne": {INT, N}, "warianty": {"array"}},
    "WariantKonsensusu": {"agent_id": {S}, "model": {S, N}, "backend": {S, N},
                          "werdykt": {S, N}, "powod": {S, N}, "sciezka": {S, N},
                          "odstaje": {B, N}},
    "Projekt": {"id": {S}, "runner_id": {S}, "path": {S}, "name": {S}, "stack": {"array"},
                "created_at": {S}},
    "NowyProjekt": {"runner_id": {S}, "path": {S}},
    # HAR-281: brak sciezki to null, gdy nic nie wybrano
    "WyborKatalogu": {"wynik": {S}, "sciezka": {S, N}},
    # HAR-180: capabilities projektu w project.yaml i skille projektu ze znacznikiem zakresu
    "ZmianaProjektu": {"capabilities": {"object"}},
    "CapabilitiesProjektu": {"project_id": {S}, "capabilities": {"object"}},
    "SkillNaLiscie": {"id": {S}, "name": {S}, "role": {S, N}, "consumes": {"array", N},
                      "produces": {"array", N}, "needs": {"array", N}, "zakres": {S},
                      "problem": {S, N}},
    "ListaSkilli": {"odswiezono_at": {S, N}, "skille": {"array"}},
    # HAR-195: rola, tier i prawo zapisu zawsze razem (role_binding)
    "RolaZProfilem": {"rola": {S}, "tier": {S}, "zapis": {B}},
    "ListaRol": {"role": {"array"}},
    "SkillSzczegoly": {"id": {S}, "name": {S}, "role": {S}, "consumes": {"array"},
                       "produces": {"array"}, "needs": {"array"}, "zakres": {S}, "sciezka": {S},
                       "frontmatter": {S},
                       "brief": {S}},
    # HAR-181: zapis skilli i workflow z UI; lista i walidacja workflow z kanwy
    "ZapisSkilla": {"scope": {S}, "frontmatter": {S}, "brief": {S}},
    "NowySkill": {"id": {S}, "scope": {S}, "frontmatter": {S}, "brief": {S}},
    "ZapisWorkflowu": {"tresc": {S}},
    "WorkflowNaLiscie": {"name": {S}, "liczba_krokow": {INT}, "liczba_bledow": {INT}},
    "ProblemKroku": {"poziom": {S}, "krok": {S, N}, "komunikat": {S}, "kod": {S}},
    "OdpowiedzWalidacji": {"problemy": {"array"}, "run_startuje_ze": {S}, "stan": {S}},
    # HAR-279: struktura workflow dla kanwy
    "Pozycja": {"x": {"number"}, "y": {"number"}},
    "StrukturaWorkflowu": {"kroki": {"array"}, "pozycje": {"object"}, "niepoprawne": {"array"},
                           "problemy": {"array"}, "wersja": {S}, "run_startuje_ze": {S},
                           "stan": {S}},
    "OdpowiedzZapisuStruktury": {"problemy": {"array"}, "run_startuje_ze": {S}, "stan": {S},
                                 "wersja": {S}},
    # HAR-266: obok diffu slad zapisow narzedzi; puste listy, nigdy brak pola
    "DiffRunu": {"diff": {S}, "slad": {"object"}},
    "SladZmian": {"zapisy": {"array"}, "poza_sladem": {"array"}, "kolizje": {"array"}},
    "ZapisNarzedzia": {"sciezka": {S}, "step_id": {S}, "agent_id": {S}},
    "KolizjaZapisu": {"sciezka": {S}, "kroki": {"array"}},
    "PlikOdczytany": {"sciezka": {S}, "tresc": {S}, "rozmiar": {INT}},
    "WpisPliku": {"sciezka": {S}, "katalog": {B}},
    "ListaPlikow": {"pliki": {"array"}, "obcieto": {B}},
    "PlikZapisany": {"sciezka": {S}, "rozmiar": {INT}},
    "BackendRunnera": {"nazwa": {S}, "auth": {S}},
    "RunnerZespolu": {"id": {S}, "name": {S}, "version": {S}, "backends": {"array"},
                      "online": {B}, "last_seen_at": {S, N}},
    "DefinicjaKatalogu": {"runner_id": {S}, "projekt": {S}, "rodzaj": {S}, "klucz": {S},
                          "nazwa": {S}, "rola": {S, N}, "sciezka": {S}, "odswiezono_at": {S}},
    "Katalog": {"odswiezono_at": {S, N}, "definicje": {"array"}},
    "KatalogOdswiezony": {"odswiezono_at": {S, N}, "definicje": {"array"}, "pominiete": {INT}},
    "TokenCsrf": {"csrf": {S}},
    "Profil": {"email": {S}, "zespol": {S}, "zespol_id": {S}, "rola": {S}, "csrf": {S},
               "ma_haslo": {B}},  # HAR-216
    # HAR-170: ekran dowodow odbioru; brak danych to null, nigdy zero ani pusty napis
    "TwierdzenieRunu": {"step_id": {S}, "artefakt": {S}},
    "DowodKroku": {"step_id": {S}, "capability": {S}, "source": {S}, "exit_code": {INT, N},
                   "sha256": {S}, "plik": {S}},
    "WerdyktKroku": {"step_id": {S}, "verdict": {S}, "zaliczony": {B}},
    "BrakOdbioru": {"rodzaj": {S}, "step_id": {S, N}, "powod": {S}},
    "RyzykaRunu": {"kotwice": {"array", N}, "mutanty": {"array", N}},
    "PomiarKrokuOdbioru": {"step_id": {S}, "cost_usd": {"number", N}, "tokens_in": {INT, N},
                           "tokens_out": {INT, N}},
    "DecyzjaOdbioru": {"decyzja": {S}, "user_id": {S}, "email": {S}, "uzasadnienie": {S, N},
                       "at": {S}},
    "DowodyRunu": {"run_id": {S}, "twierdzenia": {"array"}, "dowody": {"array"},
                   "werdykty": {"array"}, "braki": {"array"}, "ryzyka": {"object"},
                   "pomiary": {"array"}, "decyzja": {"object", N}},
    # HAR-182: podglad artefaktu; full_len to rozmiar calego pliku, wymagany takze bez obciecia
    "Artefakt": {"path": {S}, "text": {S}, "truncated": {B}, "full_len": {INT}},
    # HAR-91: poczta; brak powodu to null (poczta skonfigurowana), nigdy pusty napis
    "UstawieniaPoczty": {"skonfigurowana": {B}, "powod": {S, N}},
    "PocztaTestowaWyslana": {"do": {S}},
    # HAR-217: zespół, członkowie, zaproszenia
    "ZespolUzytkownika": {"id": {S}, "nazwa": {S}, "rola": {S}, "aktywny": {B}},
    "PrzyjeteZaproszenie": {"zespol_id": {S}},
    "CzlonekZespolu": {"user_id": {S}, "email": {S}, "rola": {S}, "dolaczyl_at": {S}},
    "ZaproszenieOczekujace": {"id": {S}, "email": {S}, "rola": {S}, "wygasa_at": {S}},
    "ZaproszenieWystawione": {"id": {S}, "link": {S}, "wyslano": {B}},
    # HAR-280: brak kodu wyjscia (limit, brak startu) i brak powodu (zaliczona, tak) to null
    "WynikSprawdzenia": {"stan": {S}, "kod_wyjscia": {INT, N}, "wyjscie": {S}, "powod": {S, N}},
    "Gotowosc": {"warunki": {"array"}},
    "WarunekGotowosci": {"warunek": {S}, "stan": {S}, "powod": {S, N}},
    # HAR-248: brak pomiaru to null, nigdy zero; `stan` mowi, czy suma jest pelna
    "SumaZuzycia": {"stan": {S}, "tokens_in": {INT, N}, "tokens_out": {INT, N},
                    "cost_usd": {"number", N}, "cost_estimate_usd": {"number", N}},
    "ZuzycieModelu": {"model": {S, N}, "stan": {S}, "tokens_in": {INT, N}, "tokens_out": {INT, N},
                      "cost_usd": {"number", N}, "cost_estimate_usd": {"number", N}},
    "ZuzycieRunu": {"run_id": {S}, "stan": {S}, "tokens_in": {INT, N}, "tokens_out": {INT, N},
                    "cost_usd": {"number", N}, "cost_estimate_usd": {"number", N}},
    "ZuzycieZespolu": {"suma": {"object"}, "modele": {"array"}, "najdrozsze": {"array"}},
    # HAR-248: `procesy` nie obejmuje krokow z listy `foreach`, te sa wymienione osobno
    "PodsumowaniePresetow": {"presety": {"array"}},
    # HAR-323: pominiete kroki z powodem i liczba zatwierdzen dla panelu uruchomienia
    "PodsumowaniePresetu": {"preset": {S}, "kroki": {INT}, "procesy": {INT},
                            "foreach": {"array"}, "ostrzezenia": {"array"},
                            "pominiete": {"array"}, "zatwierdzenia": {INT}},
}


@pytest.mark.parametrize("model", list(POLA_MODELI))
def test_model_odpowiedzi_ma_dokladnie_pola_z_kodu_i_wszystkie_sa_wymagane(schemat, model):
    definicja = schemat["components"]["schemas"][model]
    oczekiwane = POLA_MODELI[model]
    assert set(definicja["properties"]) == set(oczekiwane)
    assert set(definicja.get("required", [])) == set(oczekiwane)
    for pole, typy in oczekiwane.items():
        assert _typy(schemat, definicja["properties"][pole]) == typy, f"{model}.{pole}"


@pytest.mark.parametrize("klucz", [
    ("POST", "/api/zespol/zaproszenia"), ("PATCH", "/api/zespol/czlonkowie/{user_id}"),
], ids=lambda k: f"{k[0]} {k[1]}")
def test_rola_na_wejsciu_zespolu_to_zamknieta_lista_czterech_rol(schemat, klucz):
    wejscie = _rozwin(schemat, _tresc_json(_operacja(schemat, klucz)["requestBody"]))
    assert set(_rozwin(schemat, wejscie["properties"]["rola"])["enum"]) == {
        "owner", "admin", "member", "viewer"}


def test_adres_zapraszanej_osoby_ma_limit_kolumny_w_bazie(schemat):
    op = _operacja(schemat, ("POST", "/api/zespol/zaproszenia"))
    wejscie = _rozwin(schemat, _tresc_json(op["requestBody"]))
    assert wejscie["properties"]["email"]["maxLength"] == 320


def test_status_runu_w_schemacie_to_zamknieta_lista_stanow_runu(schemat):
    pole = schemat["components"]["schemas"]["RunSzczegoly"]["properties"]["status"]
    assert set(_rozwin(schemat, pole)["enum"]) == {s.value for s in RunStatus}


def test_status_anulowanego_runu_w_schemacie_to_zamknieta_lista_stanow_runu(schemat):
    pole = schemat["components"]["schemas"]["RunAnulowany"]["properties"]["status"]
    assert set(_rozwin(schemat, pole)["enum"]) == {s.value for s in RunStatus}


def test_rodzaj_runnera_w_schemacie_to_zamknieta_lista_rodzajow(schemat):
    pole = schemat["components"]["schemas"]["RunSzczegoly"]["properties"]["runner_kind"]
    assert set(_rozwin(schemat, pole)["enum"]) == {k.value for k in RunnerKind}


@pytest.mark.parametrize(("model", "pole", "element"), [
    ("RunSzczegoly", "events", "ZdarzenieRunu"),
    ("SladZmian", "zapisy", "ZapisNarzedzia"),                    # HAR-266
    ("SladZmian", "kolizje", "KolizjaZapisu"),
    ("RunSzczegoly", "steps", "KrokRunu"),
    ("ListaPlikow", "pliki", "WpisPliku"),
    ("RunnerZespolu", "backends", "BackendRunnera"),
    ("Katalog", "definicje", "DefinicjaKatalogu"),
    ("KatalogOdswiezony", "definicje", "DefinicjaKatalogu"),
    ("ListaSkilli", "skille", "SkillNaLiscie"),
    ("ListaRol", "role", "RolaZProfilem"),                       # HAR-195
    ("OdpowiedzWalidacji", "problemy", "ProblemKroku"),
    ("StrukturaWorkflowu", "problemy", "ProblemKroku"),           # HAR-279
    ("OdpowiedzZapisuStruktury", "problemy", "ProblemKroku"),
    ("DowodyRunu", "twierdzenia", "TwierdzenieRunu"),
    ("DowodyRunu", "dowody", "DowodKroku"),
    ("DowodyRunu", "werdykty", "WerdyktKroku"),
    ("DowodyRunu", "braki", "BrakOdbioru"),
    ("DowodyRunu", "pomiary", "PomiarKrokuOdbioru"),
    ("Gotowosc", "warunki", "WarunekGotowosci"),   # HAR-280
    ("PodsumowaniePresetow", "presety", "PodsumowaniePresetu"),   # HAR-248
])
def test_pole_listowe_modelu_wskazuje_model_elementu(schemat, model, pole, element):
    wlasciwosc = schemat["components"]["schemas"][model]["properties"][pole]
    assert wlasciwosc["type"] == "array"
    assert _nazwa_ref(wlasciwosc["items"]) == element


def test_pominiety_krok_w_podsumowaniu_presetu_to_zawsze_krok_i_powod(schemat):
    pole = schemat["components"]["schemas"]["PodsumowaniePresetu"]["properties"]["pominiete"]
    element = _rozwin(schemat, pole["items"])
    assert set(element["properties"]) == set(element["required"]) == {"krok", "powod"}
    assert {n: _typy(schemat, w) for n, w in element["properties"].items()} == {
        "krok": {S}, "powod": {S}}


@pytest.mark.parametrize(("model", "pole", "wartosci"), [
    ("DowodKroku", "source", {"engine", "agent"}),
    ("BrakOdbioru", "rodzaj",
     {"pominieta_bramka", "niesprawdzony", "werdykt_fail", "brak_dowodu", "niezmierzone"}),
    ("DecyzjaOdbioru", "decyzja", {"accept", "send_back"}),
    ("DecyzjaOdbioruIn", "decyzja", {"accept", "send_back"}),
    ("DowodIn", "source", {"engine", "agent"}),
    ("SkillNaLiscie", "zakres", {"globalny", "lokalny", "nadpisany"}),
    ("SkillSzczegoly", "zakres", {"globalny", "lokalny", "nadpisany"}),
    ("RolaZProfilem", "rola", {"author", "reviewer", "executor", "gatherer"}),
    ("RolaZProfilem", "tier", {"judgment", "execution", "retrieval"}),
    ("ZapisSkilla", "scope", {"project", "global"}),
    ("NowySkill", "scope", {"project", "global"}),
    ("ProblemKroku", "poziom", {"blad", "ostrzezenie"}),
    ("WynikSprawdzenia", "stan", {"zaliczona", "niezaliczona", "limit_czasu"}),   # HAR-280
    ("WarunekGotowosci", "stan", {"tak", "nie", "nie_sprawdzono"}),               # HAR-280
    ("WyborKatalogu", "wynik", {"wybrano", "anulowano", "brak_sesji", "przekroczony_czas"}),
    ("PodsumowaniePresetu", "preset", {"szybki", "standardowy", "dokladny"}),      # HAR-248
])
def test_pole_odbioru_w_schemacie_to_zamknieta_lista_wartosci(schemat, model, pole, wartosci):
    wlasciwosc = schemat["components"]["schemas"][model]["properties"][pole]
    assert set(_rozwin(schemat, wlasciwosc)["enum"]) == wartosci


def test_cialo_decyzji_odbioru_wymaga_tylko_decyzji_zabrania_obcych_pol_i_ogranicza_uzasadnienie(schemat):
    wejscie = schemat["components"]["schemas"]["DecyzjaOdbioruIn"]
    assert set(wejscie["properties"]) == {"decyzja", "uzasadnienie"}
    assert set(wejscie["required"]) == {"decyzja"}
    assert wejscie["additionalProperties"] is False
    uzasadnienie = wejscie["properties"]["uzasadnienie"]
    assert {w.get("maxLength") for w in uzasadnienie["anyOf"]} == {2000, None}
    assert _typy(schemat, uzasadnienie) == {S, N}


def test_dowod_na_wejsciu_runnera_ma_zamkniety_ksztalt_siedmiu_wymaganych_pol(schemat):
    dowod = schemat["components"]["schemas"]["DowodIn"]
    oczekiwane = {"capability", "exit_code", "sha256", "started_at", "finished_at", "source", "plik"}
    assert set(dowod["properties"]) == oczekiwane
    assert set(dowod["required"]) == oczekiwane
    assert dowod["additionalProperties"] is False
    assert _typy(schemat, dowod["properties"]["exit_code"]) == {INT, N}
    assert dowod["properties"]["sha256"]["pattern"] == "^[0-9a-f]{64}$"
    graniczne = {pole: (dowod["properties"][pole]["minLength"], dowod["properties"][pole]["maxLength"])
                 for pole in ("capability", "started_at", "finished_at", "plik")}
    assert graniczne == {"capability": (1, 200), "started_at": (1, 64), "finished_at": (1, 64),
                         "plik": (1, 255)}


def test_zdarzenie_od_runnera_ma_opcjonalne_pola_dowodowe_z_limitami(schemat):
    zdarzenie = schemat["components"]["schemas"]["EventIn"]
    for pole in ("dowod", "verdict", "kotwice", "artefakty"):
        assert pole in zdarzenie["properties"], pole
        assert pole not in zdarzenie.get("required", []), pole
    assert _typy(schemat, zdarzenie["properties"]["dowod"]) == {"object", N}
    wersja_napisu = next(w for w in zdarzenie["properties"]["verdict"]["anyOf"] if w.get("type") == S)
    assert (wersja_napisu["minLength"], wersja_napisu["maxLength"]) == (1, 200)
    kotwice = next(w for w in zdarzenie["properties"]["kotwice"]["anyOf"] if w.get("type") == "array")
    assert (kotwice["maxItems"], kotwice["items"]["minLength"], kotwice["items"]["maxLength"]) == (
        1000, 1, 1000)
    artefakty = next(w for w in zdarzenie["properties"]["artefakty"]["anyOf"] if w.get("type") == "array")
    assert (artefakty["maxItems"], artefakty["items"]["minLength"], artefakty["items"]["maxLength"]) == (
        100, 1, 255)


def test_lista_krokow_z_konsensusem_w_zdarzeniu_runnera_jest_opcjonalna_i_ma_limity(schemat):
    zdarzenie = schemat["components"]["schemas"]["EventIn"]
    assert "kroki_z_konsensusem" in zdarzenie["properties"]
    assert "kroki_z_konsensusem" not in zdarzenie.get("required", [])
    kroki = next(w for w in zdarzenie["properties"]["kroki_z_konsensusem"]["anyOf"]
                 if w.get("type") == "array")
    assert (kroki["maxItems"], kroki["items"]["minLength"], kroki["items"]["maxLength"]) == (
        1000, 1, 200)


def test_sciezka_zapisu_na_wejsciu_runnera_jest_opcjonalna_i_ma_od_1_do_500_znakow(schemat):
    zdarzenie = schemat["components"]["schemas"]["EventIn"]
    assert "sciezka" in zdarzenie["properties"]
    assert "sciezka" not in zdarzenie.get("required", [])
    pole = zdarzenie["properties"]["sciezka"]
    assert _typy(schemat, pole) == {S, N}
    napis = next(w for w in pole["anyOf"] if w.get("type") == S)
    assert (napis["minLength"], napis["maxLength"]) == (1, 500)


def test_cialo_pominiecia_ostrzezenia_wymaga_kroku_o_dlugosci_nie_wiekszej_niz_kolumna(schemat):
    op = _operacja(schemat, ("POST", "/api/runs/{run_id}/pominiecie-ostrzezenia"))
    wejscie = _rozwin(schemat, _tresc_json(op["requestBody"]))
    assert set(wejscie["properties"]) == {"step_id"}
    assert set(wejscie["required"]) == {"step_id"}
    assert wejscie["properties"]["step_id"]["maxLength"] == Event.step_id.type.length == 100


def test_rodzaje_zdarzen_na_wejsciu_znaja_pominiecie_ostrzezenia_zarezerwowane_dla_czlowieka(
    schemat,
):
    rodzaj = schemat["components"]["schemas"]["EventIn"]["properties"]["kind"]
    wartosci = {w for wariant in rodzaj["anyOf"] for w in wariant.get("enum", [])}
    assert "atrapa_pominieta" in wartosci


def test_stos_projektu_w_schemacie_to_lista_napisow(schemat):
    stos = schemat["components"]["schemas"]["Projekt"]["properties"]["stack"]
    assert stos["type"] == "array"
    assert stos["items"]["type"] == "string"


def test_podlaczenie_projektu_odpowiada_kodem_201_a_lista_projektow_200():
    assert TRASY[("POST", "/api/projects")].status_code == 201
    assert (TRASY[("POST", "/api/projects/wybor-katalogu")].status_code or 200) == 200
    assert (TRASY[("GET", "/api/projects")].status_code or 200) == 200


def test_ograniczenia_dlugosci_pol_nowego_projektu_sa_w_schemacie(schemat):
    pola = schemat["components"]["schemas"]["NowyProjekt"]["properties"]
    assert (pola["runner_id"]["minLength"], pola["runner_id"]["maxLength"]) == (1, 36)
    assert (pola["path"]["minLength"], pola["path"]["maxLength"]) == (1, 4096)


def test_prosba_o_okno_wyboru_katalogu_niesie_tylko_runnera_z_limitem_jak_przy_podlaczeniu(schemat):
    op = _operacja(schemat, ("POST", "/api/projects/wybor-katalogu"))
    wejscie = _rozwin(schemat, _tresc_json(op["requestBody"]))
    assert set(wejscie["properties"]) == set(wejscie["required"]) == {"runner_id"}
    pole = wejscie["properties"]["runner_id"]
    assert (pole["minLength"], pole["maxLength"]) == (1, 36)


def test_filtr_projektu_na_liscie_runow_ma_limit_36_znakow_i_jest_opcjonalny(schemat):
    parametry = {p["name"]: p for p in _operacja(schemat, ("GET", "/api/runs"))["parameters"]}
    assert parametry["project"]["required"] is False
    schemat_pola = parametry["project"]["schema"]
    assert {w.get("maxLength") for w in schemat_pola.get("anyOf", [schemat_pola])} >= {36}


def test_zmiana_projektu_odpowiada_kodem_200_a_nie_201(schemat):
    assert (TRASY[("PATCH", "/api/projects/{project_id}")].status_code or 200) == 200
    assert "200" in _operacja(schemat, ("PATCH", "/api/projects/{project_id}"))["responses"]


def test_cialo_zmiany_projektu_zabrania_obcych_pol_a_capabilities_to_mapa_nazwa_komenda(schemat):
    wejscie = schemat["components"]["schemas"]["ZmianaProjektu"]
    assert wejscie["additionalProperties"] is False
    assert set(wejscie["required"]) == {"capabilities"}
    pole = wejscie["properties"]["capabilities"]
    assert pole["type"] == "object"
    wartosci = pole["additionalProperties"]
    typy = {w.get("type") for w in wartosci.get("anyOf", [wartosci])}
    assert typy == {"string", "null"}   # null albo pusty napis usuwa capability


@pytest.mark.parametrize("klucz", [("GET", "/api/skills"), ("GET", "/api/skills/{skill_id}")],
                         ids=lambda k: f"{k[0]} {k[1]}")
def test_filtr_projektu_skilli_jest_wymagany_i_ma_limit_36_znakow(schemat, klucz):
    parametry = {p["name"]: p for p in _operacja(schemat, klucz)["parameters"]}
    assert parametry["project"]["required"] is True
    assert parametry["project"]["in"] == "query"
    assert parametry["project"]["schema"]["maxLength"] == 36


@pytest.mark.parametrize(("klucz", "parametr"), [
    (("PATCH", "/api/projects/{project_id}"), "project_id"),
    (("GET", "/api/projects/{project_id}"), "project_id"),
    (("GET", "/api/skills/{skill_id}"), "skill_id"),
], ids=lambda v: f"{v[0]} {v[1]}" if isinstance(v, tuple) else v)
def test_trasy_z_identyfikatorem_w_sciezce_opisuja_go_jako_wymagany_parametr_sciezki(
    schemat, klucz, parametr,
):
    parametry = {p["name"]: p for p in _operacja(schemat, klucz)["parameters"]}
    assert parametry[parametr]["in"] == "path"
    assert parametry[parametr]["required"] is True


@pytest.mark.parametrize("metoda", ["PATCH", "GET"])
def test_identyfikator_projektu_w_sciezce_zmiany_i_odczytu_ma_limit_36_znakow(schemat, metoda):
    parametry = {p["name"]: p for p in _operacja(
        schemat, (metoda, "/api/projects/{project_id}"))["parameters"]}
    assert parametry["project_id"]["schema"]["maxLength"] == 36


# --- HAR-181: zapis skilli i workflow, lista i walidacja workflow --------------------------------

TRASY_DEFINICJI_Z_PROJEKTEM = [
    ("PUT", "/api/skills/{skill_id}"), ("POST", "/api/skills"),
    ("DELETE", "/api/skills/{skill_id}"), ("GET", "/api/workflows"),
    ("PUT", "/api/workflows/{name}"), ("GET", "/api/workflows/{name}/validate"),
    ("GET", "/api/workflows/{name}"), ("POST", "/api/workflows/{name}/validate"),   # HAR-279
    ("PUT", "/api/workflows/{name}/structure"),
    ("DELETE", "/api/workflows/{name}"), ("POST", "/api/workflows/{name}/duplicate"),   # HAR-282
    ("GET", "/api/workflows/{name}/export"), ("POST", "/api/workflow-import/check"),
    ("POST", "/api/workflow-import"),
]


@pytest.mark.parametrize("klucz", TRASY_DEFINICJI_Z_PROJEKTEM, ids=lambda k: f"{k[0]} {k[1]}")
def test_nowe_trasy_definicji_maja_wymagany_parametr_projektu_z_limitem_36_znakow(schemat, klucz):
    parametry = {p["name"]: p for p in _operacja(schemat, klucz)["parameters"]}
    assert parametry["project"]["required"] is True
    assert parametry["project"]["in"] == "query"
    assert parametry["project"]["schema"]["maxLength"] == 36


@pytest.mark.parametrize(("klucz", "parametr"), [
    (("PUT", "/api/skills/{skill_id}"), "skill_id"),
    (("DELETE", "/api/skills/{skill_id}"), "skill_id"),
    (("PUT", "/api/workflows/{name}"), "name"),
    (("GET", "/api/workflows/{name}/validate"), "name"),
    (("GET", "/api/workflows/{name}"), "name"),   # HAR-279
    (("POST", "/api/workflows/{name}/validate"), "name"),
    (("PUT", "/api/workflows/{name}/structure"), "name"),
    (("DELETE", "/api/workflows/{name}"), "name"),   # HAR-282
    (("POST", "/api/workflows/{name}/duplicate"), "name"),
    (("GET", "/api/workflows/{name}/export"), "name"),
], ids=lambda v: f"{v[0]} {v[1]}" if isinstance(v, tuple) else v)
def test_nowe_trasy_z_identyfikatorem_w_sciezce_opisuja_go_jako_wymagany_parametr_sciezki(
    schemat, klucz, parametr,
):
    parametry = {p["name"]: p for p in _operacja(schemat, klucz)["parameters"]}
    assert parametry[parametr]["in"] == "path"
    assert parametry[parametr]["required"] is True


def test_usuniecie_skilla_wymaga_zakresu_project_albo_global_w_zapytaniu(schemat):
    parametry = {p["name"]: p for p in _operacja(
        schemat, ("DELETE", "/api/skills/{skill_id}"))["parameters"]}
    assert parametry["scope"]["required"] is True
    assert parametry["scope"]["in"] == "query"
    assert set(_rozwin(schemat, parametry["scope"]["schema"])["enum"]) == {"project", "global"}


@pytest.mark.parametrize(("model", "wymagane"), [
    ("ZapisSkilla", {"scope", "frontmatter", "brief"}),
    ("NowySkill", {"id", "scope", "frontmatter", "brief"}),
    ("ZapisWorkflowu", {"tresc"}),
    ("WalidacjaStruktury", {"kroki"}),             # HAR-279
    ("ZapisStruktury", {"kroki", "wersja"}),
])
def test_cialo_zapisu_definicji_wymaga_wszystkich_pol_i_zabrania_obcych(schemat, model, wymagane):
    wejscie = schemat["components"]["schemas"][model]
    assert set(wejscie["required"]) == wymagane
    assert wejscie["additionalProperties"] is False


def test_trasy_zapisu_definicji_biora_cialo_z_wlasciwego_modelu(schemat):
    oczekiwane = {
        ("PUT", "/api/skills/{skill_id}"): "ZapisSkilla",
        ("POST", "/api/skills"): "NowySkill",
        ("PUT", "/api/workflows/{name}"): "ZapisWorkflowu",
        ("POST", "/api/workflows/{name}/validate"): "WalidacjaStruktury",   # HAR-279
        ("PUT", "/api/workflows/{name}/structure"): "ZapisStruktury",
    }
    rzeczywiste = {
        klucz: _nazwa_ref(_operacja(schemat, klucz)["requestBody"]["content"]["application/json"]["schema"])
        for klucz in oczekiwane}
    assert rzeczywiste == oczekiwane


def test_odpowiedz_walidacji_workflow_ma_zamkniete_wartosci_stanu_startu_runu(schemat):
    pola = schemat["components"]["schemas"]["OdpowiedzWalidacji"]["properties"]
    wartosci = {
        nazwa: set(_rozwin(schemat, pola[nazwa]).get("enum", [_rozwin(schemat, pola[nazwa]).get("const")]))
        for nazwa in ("run_startuje_ze", "stan")}
    assert wartosci == {"run_startuje_ze": {"HEAD"}, "stan": {"kopia robocza"}}


def test_dodanie_skilla_odpowiada_kodem_201_a_zapis_skilla_i_workflow_200():
    assert TRASY[("POST", "/api/skills")].status_code == 201
    assert (TRASY[("PUT", "/api/skills/{skill_id}")].status_code or 200) == 200
    assert (TRASY[("PUT", "/api/workflows/{name}")].status_code or 200) == 200
    assert TRASY[("DELETE", "/api/skills/{skill_id}")].status_code == 204


@pytest.mark.parametrize(("model", "pole"), [
    ("ZapisSkilla", "frontmatter"), ("ZapisSkilla", "brief"),
    ("NowySkill", "frontmatter"), ("NowySkill", "brief"),
])
def test_pole_zapisywanego_skilla_ma_limit_zmieszczony_w_limicie_odczytu_runnera(
    schemat, model, pole,
):
    wlasciwosc = schemat["components"]["schemas"][model]["properties"][pole]
    # (512 KB - 8 bajtow linii granicznych) / (2 pola * 4 bajty na znak)
    assert wlasciwosc["maxLength"] == 65535


def test_tresc_zapisywanego_workflow_ma_limit_zmieszczony_w_limicie_odczytu_runnera(schemat):
    # runner czyta plik do 512 KB BAJTOW, a znak ma do 4 bajtow: 512 * 1024 / 4 znakow
    wlasciwosc = schemat["components"]["schemas"]["ZapisWorkflowu"]["properties"]["tresc"]
    assert wlasciwosc["maxLength"] == 131072


@pytest.mark.parametrize("model", ["WalidacjaStruktury", "ZapisStruktury"])
def test_krok_przesylanej_struktury_ma_wszystkie_pola_kroku_wymaga_tylko_id_i_zabrania_obcych(
    schemat, model,
):
    kroki = schemat["components"]["schemas"][model]["properties"]["kroki"]
    krok = _rozwin(schemat, kroki["items"])
    assert set(krok["properties"]) == set(Krok.model_fields)
    assert set(krok["required"]) == {"id"}
    assert krok["additionalProperties"] is False


# --- HAR-282: usuniecie, duplikat, eksport i import workflow -------------------------------------

def _model_ciala(schemat, klucz) -> dict:
    return _rozwin(schemat, _tresc_json(_operacja(schemat, klucz)["requestBody"]))


@pytest.mark.parametrize(("klucz", "kod"), [
    (("DELETE", "/api/workflows/{name}"), 204), (("POST", "/api/workflows/{name}/duplicate"), 201),
    (("GET", "/api/workflows/{name}/export"), 200), (("POST", "/api/workflow-import/check"), 200),
    (("POST", "/api/workflow-import"), 201),
], ids=lambda v: f"{v[0]} {v[1]}" if isinstance(v, tuple) else str(v))
def test_akcje_na_workflow_odpowiadaja_uzgodnionym_kodem(klucz, kod):
    assert (TRASY[klucz].status_code or 200) == kod


@pytest.mark.parametrize(("klucz", "pola"), [
    (("POST", "/api/workflows/{name}/duplicate"), {"name": {S}}),
    (("GET", "/api/workflows/{name}/export"), {"name": {S}, "tresc": {S}, "skille": {"array"}}),
    (("POST", "/api/workflow-import/check"), {"braki": {"array"}}),
    (("POST", "/api/workflow-import"), {"name": {S}}),
], ids=lambda v: f"{v[0]} {v[1]}" if isinstance(v, tuple) else "pola")
def test_odpowiedzi_akcji_na_workflow_maja_dokladnie_uzgodnione_pola(schemat, klucz, pola):
    odpowiedz = _operacja(schemat, klucz)["responses"][str(TRASY[klucz].status_code or 200)]
    model = _rozwin(schemat, _tresc_json(odpowiedz))
    assert set(model["properties"]) == set(model["required"]) == set(pola)
    assert {p: _typy(schemat, model["properties"][p]) for p in pola} == pola


@pytest.mark.parametrize(("klucz", "lista", "pola"), [
    (("GET", "/api/workflows/{name}/export"), "skille", {"id": {S}, "nazwa": {S}}),
    (("POST", "/api/workflow-import/check"), "braki", {"id": {S}, "nazwa": {S}, "globalny": {B}}),
], ids=["skille_eksportu", "braki_importu"])
def test_wpisy_list_eksportu_i_brakow_maja_dokladnie_uzgodnione_pola(schemat, klucz, lista, pola):
    model = _rozwin(schemat, _tresc_json(_operacja(schemat, klucz)["responses"]["200"]))
    wpis = _rozwin(schemat, model["properties"][lista]["items"])
    assert set(wpis["properties"]) == set(wpis["required"]) == set(pola)
    assert {p: _typy(schemat, wpis["properties"][p]) for p in pola} == pola


def test_cialo_duplikatu_to_tylko_wymagana_nowa_nazwa(schemat):
    model = _model_ciala(schemat, ("POST", "/api/workflows/{name}/duplicate"))
    assert set(model["properties"]) == set(model["required"]) == {"new_name"}
    assert model["additionalProperties"] is False


@pytest.mark.parametrize("klucz", [
    ("POST", "/api/workflow-import/check"), ("POST", "/api/workflow-import"),
], ids=["sprawdzenie", "zapis"])
def test_cialo_importu_zabrania_obcych_pol_i_ma_limity_tresci_listy_i_napisow(schemat, klucz):
    model = _model_ciala(schemat, klucz)
    assert set(model["properties"]) == {"name", "tresc", "skille"}
    assert {"name", "tresc"} <= set(model["required"])
    assert model["additionalProperties"] is False
    assert model["properties"]["tresc"]["maxLength"] == 131072
    skille = model["properties"]["skille"]
    assert skille["maxItems"] > 0
    wpis = _rozwin(schemat, skille["items"])
    assert wpis["additionalProperties"] is False
    assert all(wpis["properties"][p]["maxLength"] > 0 for p in ("id", "nazwa"))


def test_model_katalogu_po_odswiezeniu_ma_pole_pominiete_a_sam_katalog_nie(schemat):
    schematy = schemat["components"]["schemas"]
    assert "pominiete" in schematy["KatalogOdswiezony"]["properties"]
    assert "pominiete" not in schematy["Katalog"]["properties"]


# =================================================================================================
# 5. Parytet kształtu JSON przez prawdziwą aplikację
# =================================================================================================

@pytest.fixture
async def swiat(tmp_path, monkeypatch):
    """Zespół „Browarek”: zalogowany właściciel i runner (token `tajne`) z otwartym strumieniem."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'kontrakt.db'}")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_session, "engine", engine)
    monkeypatch.setattr(db_session, "SessionLocal", maker)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    wlasciciel, tenant_id = await zaloz_wlasciciela(maker, nazwa_zespolu="Browarek")
    async with maker() as s:
        s.add(Runner(tenant_id=tenant_id, name="macbook",
                     token_hash=hashlib.sha256(b"tajne").hexdigest(),
                     last_seen_at=datetime.now(timezone.utc)))
        await s.commit()
    async with maker() as s:
        runner_id = (await s.execute(select(Runner.id))).scalars().one()
    bus.mark_runner_connected(runner_id)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            await zaloguj_klienta(c, maker, wlasciciel)
            yield SimpleNamespace(klient=c, maker=maker, tenant_id=tenant_id,
                                  runner_id=runner_id, email=wlasciciel.email)
    finally:
        while runner_id in bus.connected_runner_ids():
            bus.mark_runner_disconnected(runner_id)
        getattr(bus, "_rozlaczone", {}).pop(runner_id, None)
        await engine.dispose()


async def _zdarzenie(klient, run_id: str, **pola):
    return await klient.post(
        "/api/events",
        json={"run_id": run_id, "kind": "output", "step_id": "s0",
              "event_id": str(uuid.uuid4()), **pola},
        headers=NAGLOWEK_RUNNERA)


async def test_zdrowie_i_heartbeat_zwracaja_dokladnie_status_ok(swiat):
    zdrowie = await swiat.klient.get("/api/health")
    heartbeat = await swiat.klient.post("/api/runners/heartbeat", headers=NAGLOWEK_RUNNERA)
    assert zdrowie.json() == {"status": "ok"}
    assert heartbeat.json() == {"status": "ok"}


async def test_zameldowanie_runnera_zwraca_trzy_pola_w_tym_interwal_heartbeatu(swiat):
    odp = await swiat.klient.post("/api/runners/register", json={"name": "macbook"},
                                  headers=NAGLOWEK_RUNNERA)
    assert odp.status_code == 200
    assert odp.json() == {"runner_id": swiat.runner_id, "tenant_id": swiat.tenant_id,
                          "heartbeat_co_s": settings.heartbeat_co_s}


async def test_uruchomienie_runu_zwraca_wylacznie_run_id(swiat):
    odp = await swiat.klient.post("/api/runs", json={})
    assert odp.status_code == 200
    assert set(odp.json()) == {"run_id"}


async def test_anulowanie_runu_zwraca_dokladnie_run_id_status_i_powod_zgodnie_z_baza(swiat):
    run_id = (await swiat.klient.post("/api/runs", json={})).json()["run_id"]

    odp = await swiat.klient.post(f"/api/runs/{run_id}/cancel")

    assert odp.status_code == 200
    assert odp.json() == {
        "run_id": run_id, "status": "aborted", "reason": "anulowany przez człowieka"}
    async with swiat.maker() as s:
        run = (await s.execute(select(Run).where(Run.id == run_id))).scalar_one()
    assert (run.status, run.reason) == (RunStatus.aborted, "anulowany przez człowieka")


async def test_szczegoly_runu_niosa_klucze_reason_i_text_full_len_takze_gdy_sa_puste(swiat):
    run_id = (await swiat.klient.post("/api/runs", json={})).json()["run_id"]
    przyjete = await _zdarzenie(swiat.klient, run_id, text="abc", agent_type="szkielet")
    assert set(przyjete.json()) == {"seq"}
    drugie = await _zdarzenie(swiat.klient, run_id, text="bez-pomiaru")
    # brak pomiaru pełnej długości to null w bazie (measured_or_null); API oddaje go jako null
    async with swiat.maker() as s:
        zdarzenie = (await s.execute(
            select(Event).where(Event.run_id == run_id, Event.seq == drugie.json()["seq"])
        )).scalar_one()
        zdarzenie.text_full_len = None
        await s.commit()

    odp = await swiat.klient.get(f"/api/runs/{run_id}")

    assert odp.status_code == 200
    tresc = odp.json()
    assert set(tresc) == {"id", "workflow", "status", "runner_kind", "reason", "events", "steps",
                          "pokrycie"}
    assert tresc["id"] == run_id
    assert tresc["status"] == RunStatus.running.value
    assert tresc["runner_kind"] in {k.value for k in RunnerKind}
    assert "reason" in tresc and tresc["reason"] is None
    assert "pokrycie" in tresc and tresc["pokrycie"] is None      # brak pomiaru, nie zera
    pola_zdarzenia = {"seq", "kind", "text", "step_id", "agent_type", "agent_id",
                      "text_truncated", "text_full_len", "at"}
    zdarzenia = sorted(tresc["events"], key=lambda e: e["seq"])
    assert [set(e) for e in zdarzenia] == [pola_zdarzenia, pola_zdarzenia]
    assert (zdarzenia[0]["text"], zdarzenia[0]["agent_type"]) == ("abc", "szkielet")
    assert zdarzenia[0]["text_full_len"] == 3
    assert zdarzenia[0]["text_truncated"] is False
    assert "text_full_len" in zdarzenia[1] and zdarzenia[1]["text_full_len"] is None


async def test_zdarzenie_subagenta_ma_w_historii_i_w_strumieniu_ten_sam_identyfikator_i_typ(swiat):
    run_id = (await swiat.klient.post("/api/runs", json={})).json()["run_id"]
    kolejka = bus.subscribe_run(run_id)
    try:
        await _zdarzenie(swiat.klient, run_id, agent_id="sub-a", agent_type="Explore")
        ze_strumienia = kolejka.get_nowait()
    finally:
        bus.unsubscribe_run(run_id, kolejka)

    z_historii = (await swiat.klient.get(f"/api/runs/{run_id}")).json()["events"][-1]

    for zdarzenie in (ze_strumienia, z_historii):
        assert (zdarzenie["agent_id"], zdarzenie["agent_type"]) == ("sub-a", "Explore")
    assert set(ze_strumienia) == set(z_historii)


async def test_lista_runow_podaje_ticket_runu_a_dla_runu_bez_ticketu_brak(swiat):
    z_ticketem = (await swiat.klient.post("/api/runs", json={"ticket_id": "HAR-7"})).json()["run_id"]
    bez = (await swiat.klient.post("/api/runs", json={})).json()["run_id"]

    lista = (await swiat.klient.get("/api/runs")).json()

    assert {r["id"]: r["ticket_id"] for r in lista} == {z_ticketem: "HAR-7", bez: None}


async def test_konflikt_rownoleglego_runu_niesie_id_aktywnego_runu(swiat):
    pierwszy = (await swiat.klient.post("/api/runs", json={"ticket_id": "HAR-1"})).json()["run_id"]
    odp = await swiat.klient.post("/api/runs", json={"ticket_id": "HAR-1"})
    assert odp.status_code == 409
    assert set(odp.json()) == {"detail", "aktywny_run_id"}
    assert odp.json()["aktywny_run_id"] == pierwszy


async def test_inny_blad_nie_dostaje_pustego_pola_aktywny_run_id(swiat):
    odp = await swiat.klient.get("/api/runs/nieistniejacy")
    assert odp.status_code == 404
    assert set(odp.json()) == {"detail"}


async def test_ostrzezenie_o_tickecie_bez_opisu_od_runnera_trafia_do_historii_runu(swiat):
    run_id = (await swiat.klient.post("/api/runs", json={})).json()["run_id"]

    odp = await _zdarzenie(
        swiat.klient, run_id, kind="ticket_ostrzezenie", step_id="ticket",
        text="ticket HAR-1 nie ma opisu")

    assert odp.status_code == 200
    async with swiat.maker() as s:
        zapisane = (await s.execute(
            select(Event).where(Event.run_id == run_id, Event.kind == "ticket_ostrzezenie")
        )).scalars().all()
    assert [(e.step_id, e.text) for e in zapisane] == [("ticket", "ticket HAR-1 nie ma opisu")]


async def test_ostrzezenie_walidacji_od_runnera_trafia_do_historii_i_nie_zmienia_stanu_runu(swiat):
    run_id = (await swiat.klient.post("/api/runs", json={})).json()["run_id"]
    tekst = "a: konsensus_pozorny: jeden backend"

    odp = await _zdarzenie(
        swiat.klient, run_id, kind="warning", step_id="walidacja", text=tekst)

    assert odp.status_code == 200
    async with swiat.maker() as s:
        zapisane = (await s.execute(
            select(Event).where(Event.run_id == run_id, Event.kind == "warning")
        )).scalars().all()
        run = (await s.execute(select(Run).where(Run.id == run_id))).scalar_one()
    assert [(e.step_id, e.text) for e in zapisane] == [("walidacja", tekst)]
    assert (run.status, run.reason) == (RunStatus.running, None)


async def test_profil_i_logowanie_zwracaja_ksztalt_z_tokenem_csrf(swiat):
    profil = await swiat.klient.get("/api/konto/ja")
    assert profil.status_code == 200
    assert set(profil.json()) == {"email", "zespol", "zespol_id", "rola", "csrf", "ma_haslo"}
    assert profil.json()["email"] == swiat.email
    assert profil.json()["zespol"] == "Browarek"
    assert profil.json()["rola"] == "owner"

    logowanie = await swiat.klient.post(
        "/api/konto/logowanie", json={"email": swiat.email, "haslo": HASLO_TESTOWE})
    assert logowanie.status_code == 200
    assert set(logowanie.json()) == {"csrf"}


async def test_lista_runnerow_i_pusty_katalog_zachowuja_klucze_z_wartoscia_null(swiat):
    runnery = (await swiat.klient.get("/api/runners")).json()
    assert [set(r) for r in runnery] == [
        {"id", "name", "version", "backends", "online", "last_seen_at"}]
    assert runnery[0]["online"] is True
    assert runnery[0]["last_seen_at"] is not None

    katalog = await swiat.klient.get("/api/katalog")
    assert katalog.json() == {"odswiezono_at": None, "definicje": []}


# =================================================================================================
# 6. tools/eksport_openapi.py
# =================================================================================================

SKRYPT = KORZEN / "tools" / "eksport_openapi.py"
POLECENIE_NAPRAWY = "python tools/eksport_openapi.py"


@pytest.fixture(scope="module")
def eksport():
    sys.path.insert(0, str(KORZEN / "tools"))
    try:
        import eksport_openapi  # noqa: E402
    finally:
        sys.path.remove(str(KORZEN / "tools"))
    return eksport_openapi


class _Maly(BaseModel):
    # kolejność pól celowo nie alfabetyczna: tylko `sort_keys` ustawia je w innym porządku
    zeta: str
    alfa: str = Field(description="Zażółć gęślą jaźń")


def _mala_aplikacja(dodatkowe_pole: str | None = None) -> FastAPI:
    """Mała aplikacja z modelem `_Maly`; `dodatkowe_pole` dodaje pole do modelu o TEJ SAMEJ nazwie.

    Dwie osobne aplikacje, a nie dwa modele w jednej: w jednej aplikacji `create_model` o tej
    samej nazwie dostaje inną nazwę komponentu (`..__1`), więc nie odtworzy rozjazdu samej treści.
    """
    mala = FastAPI(title="Mała aplikacja kontraktu")
    model = _Maly
    if dodatkowe_pole is not None:
        model = create_model("_Maly", __base__=_Maly, **{dodatkowe_pole: (int, 0)})

    @mala.get("/api/maly", response_model=model)
    async def maly():
        return {"zeta": "z", "alfa": "a"}

    return mala


@pytest.fixture
def aplikacja_kokpitu(monkeypatch):
    """Prawdziwa aplikacja; cache schematu przywracany po teście (monkeypatch)."""
    monkeypatch.setattr(app, "openapi_schema", app.openapi_schema)
    return app


def test_generowanie_schematu_dwa_razy_daje_identyczny_napis_json_z_nowa_linia(eksport):
    pierwszy = eksport.generuj(_mala_aplikacja())
    drugi = eksport.generuj(_mala_aplikacja())
    assert pierwszy == drugi
    assert pierwszy.endswith("}\n")
    assert not pierwszy.endswith("\n\n")
    assert json.loads(pierwszy)["info"]["title"] == "Mała aplikacja kontraktu"


def test_schemat_prawdziwej_aplikacji_generuje_sie_bez_bazy_i_serwera_i_jest_deterministyczny(
        eksport, aplikacja_kokpitu):
    pierwszy = eksport.generuj()
    drugi = eksport.generuj(aplikacja_kokpitu)
    assert pierwszy == drugi
    sciezki = json.loads(pierwszy)["paths"]
    assert "/api/health" in sciezki
    assert "/api/konto/ja" in sciezki


def test_klucze_schematu_sa_posortowane_a_wciecie_to_dwie_spacje(eksport):
    napis = eksport.generuj(_mala_aplikacja())
    surowy = _mala_aplikacja().openapi()
    # wejście rozróżnia sort_keys: surowy schemat FastAPI ma pola modelu w kolejności z kodu
    assert list(surowy["components"]["schemas"]["_Maly"]["properties"]) == ["zeta", "alfa"]
    odczytany = json.loads(napis)
    assert list(odczytany["components"]["schemas"]["_Maly"]["properties"]) == ["alfa", "zeta"]
    assert list(odczytany) == sorted(odczytany)
    druga_linia = napis.splitlines()[1]
    assert druga_linia.startswith('  "') and not druga_linia.startswith('   ')


def test_polskie_znaki_w_schemacie_sa_zapisane_doslownie_a_nie_jako_sekwencje_unicode(eksport):
    napis = eksport.generuj(_mala_aplikacja())
    assert "Zażółć gęślą jaźń" in napis
    assert "\\u" not in napis


def test_generowanie_ignoruje_przestarzaly_schemat_zapamietany_w_aplikacji(eksport):
    mala = _mala_aplikacja()
    mala.openapi_schema = {"openapi": "3.1.0", "stary": True, "paths": {}}
    napis = eksport.generuj(mala)
    odczytany = json.loads(napis)
    assert "stary" not in odczytany
    assert "/api/maly" in odczytany["paths"]
    assert napis == eksport.generuj(_mala_aplikacja())


def test_zapis_bez_flag_tworzy_plik_rowny_wygenerowanemu_i_jest_powtarzalny(eksport, tmp_path):
    mala = _mala_aplikacja()
    plik = tmp_path / "openapi.json"
    assert eksport.main([], plik=plik, app=mala) == 0
    assert plik.read_bytes() == eksport.generuj(mala).encode("utf-8")
    assert "ż".encode("utf-8") in plik.read_bytes()
    pierwsze_bajty = plik.read_bytes()
    assert eksport.main([], plik=plik, app=mala) == 0
    assert plik.read_bytes() == pierwsze_bajty


def test_zapis_nadpisuje_stary_plik_schematu(eksport, tmp_path):
    plik = tmp_path / "openapi.json"
    plik.write_text("stara zawartość", encoding="utf-8")
    assert eksport.main([], plik=plik, app=_mala_aplikacja()) == 0
    assert plik.read_text(encoding="utf-8") == eksport.generuj(_mala_aplikacja())


def test_sprawdzenie_zgodnego_pliku_konczy_sie_kodem_zero_i_nie_zmienia_pliku(eksport, tmp_path):
    mala = _mala_aplikacja()
    plik = tmp_path / "openapi.json"
    eksport.main([], plik=plik, app=mala)
    przed = plik.read_bytes()
    assert eksport.main(["--sprawdz"], plik=plik, app=mala) == 0
    assert plik.read_bytes() == przed


def test_sprawdzenie_rozjechanego_pliku_daje_kod_jeden_z_komunikatem_i_nie_naprawia_pliku(
        eksport, tmp_path, capsys):
    plik = tmp_path / "openapi.json"
    plik.write_text('{"stary": true}\n', encoding="utf-8")
    kod = eksport.main(["--sprawdz"], plik=plik, app=_mala_aplikacja())
    komunikat = capsys.readouterr().err
    assert kod == 1
    assert "openapi.json" in komunikat
    assert POLECENIE_NAPRAWY in komunikat
    assert plik.read_text(encoding="utf-8") == '{"stary": true}\n'


def test_sprawdzenie_bez_pliku_schematu_to_blad_a_nie_zielone_przejscie(eksport, tmp_path, capsys):
    plik = tmp_path / "openapi.json"
    kod = eksport.main(["--sprawdz"], plik=plik, app=_mala_aplikacja())
    komunikat = capsys.readouterr().err
    assert kod == 1
    assert "openapi.json" in komunikat
    assert not plik.exists()


def test_sprawdzenie_pliku_w_innym_kodowaniu_niz_utf8_to_blad_z_komunikatem(
        eksport, tmp_path, capsys):
    plik = tmp_path / "openapi.json"
    plik.write_bytes(b'{"opis": "\xff\xfe\x80"}\n')
    kod = eksport.main(["--sprawdz"], plik=plik, app=_mala_aplikacja())
    komunikat = capsys.readouterr().err
    assert kod == 1
    assert "openapi.json" in komunikat


def test_sprawdzenie_gdy_pod_sciezka_jest_katalog_to_blad_z_komunikatem(
        eksport, tmp_path, capsys):
    plik = tmp_path / "openapi.json"
    plik.mkdir()
    kod = eksport.main(["--sprawdz"], plik=plik, app=_mala_aplikacja())
    assert kod == 1
    assert "openapi.json" in capsys.readouterr().err


def test_dodanie_pola_do_modelu_odpowiedzi_bez_regeneracji_pliku_jest_wykryte(
        eksport, aplikacja_kokpitu, tmp_path, monkeypatch, capsys):
    plik = tmp_path / "openapi.json"
    monkeypatch.setattr(aplikacja_kokpitu, "openapi_schema", None)
    assert eksport.main([], plik=plik, app=aplikacja_kokpitu) == 0
    # stan wyjściowy: plik zgodny z kodem
    assert eksport.main(["--sprawdz"], plik=plik, app=aplikacja_kokpitu) == 0

    stara = next(r for r in aplikacja_kokpitu.router.routes
                 if isinstance(r, APIRoute) and r.path == "/api/health")
    assert stara.response_model is not None
    rozszerzony = create_model(stara.response_model.__name__ + "Rozszerzone", __base__=stara.response_model,
                               nowe_pole=(int, 0))
    nowa = APIRoute(
        stara.path, stara.endpoint, response_model=rozszerzony, methods=stara.methods,
        name=stara.name, dependencies=stara.dependencies, responses=stara.responses,
        status_code=stara.status_code, tags=stara.tags,
    )
    trasy = [nowa if r is stara else r for r in aplikacja_kokpitu.router.routes]
    monkeypatch.setattr(aplikacja_kokpitu.router, "routes", trasy)

    kod = eksport.main(["--sprawdz"], plik=plik, app=aplikacja_kokpitu)
    komunikat = capsys.readouterr().err
    assert kod == 1
    assert POLECENIE_NAPRAWY in komunikat
    # po regeneracji rozjazd znika: wykrycie dotyczy pola, nie czegokolwiek innego
    assert eksport.main([], plik=plik, app=aplikacja_kokpitu) == 0
    assert "nowe_pole" in plik.read_text(encoding="utf-8")
    assert eksport.main(["--sprawdz"], plik=plik, app=aplikacja_kokpitu) == 0


def test_dodanie_pola_do_modelu_o_tej_samej_nazwie_komponentu_bez_regeneracji_pliku_jest_wykryte(
        eksport, tmp_path, capsys):
    plik = tmp_path / "openapi.json"
    przed = _mala_aplikacja()
    po = _mala_aplikacja(dodatkowe_pole="nowe_pole")
    assert eksport.main([], plik=plik, app=przed) == 0
    zapisany = plik.read_text(encoding="utf-8")
    schematy_przed = json.loads(zapisany)["components"]["schemas"]
    schematy_po = json.loads(eksport.generuj(po))["components"]["schemas"]
    # ten sam komponent `_Maly` w obu schematach: rozjazd jest w treści, nie w nazwach komponentów
    assert set(schematy_przed) == set(schematy_po) == {"_Maly"}
    assert "nowe_pole" not in schematy_przed["_Maly"]["properties"]
    assert "nowe_pole" in schematy_po["_Maly"]["properties"]

    kod = eksport.main(["--sprawdz"], plik=plik, app=po)
    komunikat = capsys.readouterr().err
    assert kod == 1
    assert POLECENIE_NAPRAWY in komunikat
    assert plik.read_text(encoding="utf-8") == zapisany   # --sprawdz nie naprawia pliku


def test_sciezka_pliku_schematu_wskazuje_web_openapi_json_niezaleznie_od_katalogu_roboczego(
        tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    spec = importlib.util.spec_from_file_location("eksport_openapi_z_innego_cwd", SKRYPT)
    modul = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modul)
    assert modul.PLIK_SCHEMATU == KORZEN / "web" / "openapi.json"
    assert modul.PLIK_SCHEMATU.is_absolute()


def test_plik_schematu_w_repozytorium_jest_zgodny_z_aplikacja(
        eksport, aplikacja_kokpitu, capsys, tmp_path, monkeypatch):
    assert eksport.PLIK_SCHEMATU == KORZEN / "web" / "openapi.json"
    monkeypatch.chdir(tmp_path)   # plik z repo, nie z katalogu roboczego
    kod = eksport.main(["--sprawdz"])
    assert kod == 0, capsys.readouterr().err


def test_krok_kontraktu_w_jobie_python_ci_wywoluje_sprawdzenie_schematu():
    ci = YAML(typ="safe").load((KORZEN / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    kroki = ci["jobs"]["python"]["steps"]
    kroki_kontraktu = [k for k in kroki if "eksport_openapi" in str(k.get("run", ""))]
    assert len(kroki_kontraktu) == 1
    krok = kroki_kontraktu[0]
    assert krok["run"].strip() == "python tools/eksport_openapi.py --sprawdz"
    # krok nie może być przepuszczany po cichu (falszywie-zielone)
    assert not krok.get("continue-on-error")


def test_kontrakt_sprawdzany_jest_w_jobie_python_a_nie_tylko_w_innym_jobie_ci():
    ci = YAML(typ="safe").load((KORZEN / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    inne = [nazwa for nazwa, job in ci["jobs"].items() if nazwa != "python"
            and any("eksport_openapi" in str(k.get("run", "")) for k in job.get("steps", []))]
    assert inne == []


def _specyfikator_zaleznosci(nazwa: str) -> SpecifierSet:
    zaleznosci = tomllib.loads((KORZEN / "pyproject.toml").read_text("utf-8"))["project"]["dependencies"]
    wpisy = [Requirement(w) for w in zaleznosci]
    wpisy = [w for w in wpisy if canonicalize_name(w.name) == nazwa]
    assert len(wpisy) == 1, f"oczekiwano jednego wpisu {nazwa} w dependencies, jest: {wpisy}"
    return wpisy[0].specifier


@pytest.mark.parametrize(("nazwa", "nastepna_glowna", "kolejna"), [
    # fastapi jest w serii 0.x: następna wersja główna to 1.0
    ("fastapi", "1.0", "1.9"),
    ("pydantic", "3.0", "3.9"),
])
def test_zaleznosc_od_biblioteki_kontraktu_wyklucza_nastepna_wersje_glowna(
        nazwa, nastepna_glowna, kolejna):
    specyfikator = _specyfikator_zaleznosci(nazwa)
    # sama dolna granica wpuszcza wersję z innym schematem OpenAPI i zepsuty `web/openapi.json`
    assert Version(nastepna_glowna) not in specyfikator, f"{nazwa}{specyfikator}"
    assert Version(kolejna) not in specyfikator, f"{nazwa}{specyfikator}"
    # górna granica nie może wykluczać wersji zainstalowanej, na której działa kokpit
    assert Version(importlib.metadata.version(nazwa)) in specyfikator, f"{nazwa}{specyfikator}"


@pytest.mark.parametrize(("specyfikator", "wyklucza_1_0"), [
    (">=0.142", False),
    (">=0.142,<2", False),   # wpuszcza 1.0: granica na następną-następną główną nie chroni
    (">=0.142,<1", True),
    (">=0.142,<1.0", True),
    (">=0.142,<0.164", True),
])
def test_ocena_gornej_granicy_odroznia_wykluczenie_wersji_1_0_od_jej_braku(specyfikator, wyklucza_1_0):
    assert (Version("1.0") not in SpecifierSet(specyfikator)) is wyklucza_1_0


def test_mutmut_kopiuje_web_bo_test_pliku_schematu_czyta_go_z_repozytorium():
    konfiguracja = tomllib.loads((KORZEN / "pyproject.toml").read_text("utf-8"))
    assert "web/" in konfiguracja["tool"]["mutmut"]["also_copy"]


# =================================================================================================
# 7. odpowiedzi_bledow wołane bezpośrednio w ciele testu
# =================================================================================================
# Pomocnik działa przy imporcie modułu (dekoratory tras), a mutmut aktywuje mutanta dopiero
# w czasie testu — testy czytające schemat aplikacji go nie widzą.

def test_opis_odpowiedzi_bledow_zawiera_podane_kody_i_zawsze_blad_wewnetrzny():
    assert set(odpowiedzi_bledow(401, 409)) == {401, 409, 500}


def test_kazdy_kod_bledu_w_opisie_odpowiedzi_ma_model_blad_i_niepusty_napis():
    for kod, wpis in odpowiedzi_bledow(401, 409).items():
        assert set(wpis) == {"model", "description"}, kod
        assert wpis["model"] is Blad, kod
        assert isinstance(wpis["description"], str) and wpis["description"].strip(), kod


def test_kody_bledu_maja_rozne_opisy_a_nie_jeden_wspolny_napis():
    odpowiedzi = odpowiedzi_bledow(401, 409)
    assert odpowiedzi[401]["description"].startswith("Brak uwierzytelnienia")
    assert odpowiedzi[409]["description"].startswith("Konflikt")
    assert odpowiedzi[500]["description"] == "Błąd wewnętrzny kokpitu"


def test_kod_bledu_bez_opisu_jest_odrzucany_z_numerem_kodu_w_komunikacie():
    with pytest.raises(ValueError, match="418"):
        odpowiedzi_bledow(418)


def test_kod_bez_opisu_obok_znanego_kodu_nie_jest_po_cichu_pominiety():
    with pytest.raises(ValueError, match=r"kod bez opisu błędu: \[418\]"):
        odpowiedzi_bledow(401, 418)


def test_wszystkie_znane_kody_bledow_sa_przyjmowane_bez_wyjatku():
    assert set(odpowiedzi_bledow(401, 403, 404, 409, 422, 429, 500)) == {
        401, 403, 404, 409, 422, 429, 500}
