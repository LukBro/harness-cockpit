"""Wybor testow powiazanych ze zmiana: w razie watpliwosci pelny zestaw, nigdy pusty przebieg."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from procesy import uruchom_i_zbierz

SKRYPT = Path(__file__).resolve().parents[1] / ".claude/skills/praca-ticketu/scripts/testy_zmian.py"
_spec = importlib.util.spec_from_file_location("testy_zmian", SKRYPT)
testy_zmian = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(testy_zmian)

TESTY = {
    "tests/test_runs.py": "from cockpit.services import runs",
    "tests/test_inne.py": "from cockpit.services import przebiegi_runs_x",
    "tests/test_kernel.py": "import cockpit.kernel",
    "tests/test_reguly.py": "KATALOG / 'granica-bledow.md'",
}


@pytest.mark.parametrize(("zmiana", "oczekiwane"), [
    (["src/cockpit/services/runs.py"], ["tests/test_runs.py"]),
    (["src/cockpit/kernel/__init__.py"], ["tests/test_kernel.py"]),
    ([".claude/rules/granica-bledow.md"], ["tests/test_reguly.py"]),
    (["tests/test_inne.py", "src/cockpit/services/runs.py"], ["tests/test_inne.py", "tests/test_runs.py"]),
    (["README.md", "web/src/App.tsx", "tests/test_inne.py"], ["tests/test_inne.py"]),
])
def test_zmiana_wybiera_testy_ktore_ja_wymieniaja(zmiana, oczekiwane):
    assert testy_zmian.wybierz(zmiana, TESTY) == (oczekiwane, "")


@pytest.mark.parametrize("zmiana", [
    ["tests/test_runs.py", "tests/conftest.py"],
    ["tests/test_runs.py", "pyproject.toml"],
    ["tests/test_runs.py", "src/cockpit/services/bez_testu.py"],
    ["web/src/App.tsx"],
    ["README.md"],
    [],
])
def test_watpliwosc_daje_pelny_zestaw_a_nie_pusty_przebieg(zmiana):
    wybrane, powod = testy_zmian.wybierz(zmiana, TESTY)

    assert wybrane is None
    assert powod


def _repo(tmp_path):
    def git(*a):
        wynik = uruchom_i_zbierz(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *a], cwd=tmp_path,
                                 capture_output=True, text=True, timeout=30)
        assert wynik.returncode == 0, wynik.stderr
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("import modul_a\n", encoding="utf-8")
    (tmp_path / "tests" / "test_b.py").write_text("import modul_b\n", encoding="utf-8")
    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-q", "-m", "start")
    (tmp_path / "modul_a.py").write_text("x = 1\n", encoding="utf-8")   # nowy, niesledzony plik tez jest zmiana


def _uruchom(tmp_path, *argumenty):
    return uruchom_i_zbierz([sys.executable, str(SKRYPT), *argumenty], cwd=tmp_path, capture_output=True, text=True,
                            timeout=30)


def test_komenda_dostaje_wybrane_testy_a_jej_kod_wyjscia_wraca_do_bramki(tmp_path):
    _repo(tmp_path)

    wynik = _uruchom(tmp_path, "--baza", "main", "--", sys.executable, "-c",
                     "import sys; print('ARG', sys.argv[1:]); sys.exit(7)")

    assert wynik.returncode == 7
    assert "ARG ['tests/test_a.py']" in wynik.stdout


def test_brak_bazy_porownania_to_brak_dowodu_a_nie_zielony_wynik(tmp_path):
    _repo(tmp_path)

    wynik = _uruchom(tmp_path, "--baza", "nie-ma-takiej", "--", sys.executable, "-c", "print('URUCHOMIONO')")

    assert wynik.returncode == 2
    assert "URUCHOMIONO" not in wynik.stdout


def test_wywolanie_bez_komendy_testow_to_blad_uzycia(tmp_path):
    assert _uruchom(tmp_path, "--baza", "main").returncode == 64
    assert _uruchom(tmp_path, "--").returncode == 64
