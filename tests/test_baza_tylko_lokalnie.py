"""Baza testowa slucha tylko lokalnie: port Dockera omija ufw, a login i haslo sa w publicznym repo."""
from __future__ import annotations

import re
from pathlib import Path

from procesy import uruchom_i_zbierz


def test_port_bazy_z_compose_jest_wystawiony_tylko_na_petli_zwrotnej():
    # pod mutmutem test lezy w mutants/, a compose.yaml nie jest kopiowany: korzen podaje git
    korzen = uruchom_i_zbierz(["git", "rev-parse", "--show-toplevel"], cwd=Path(__file__).parent,
                              capture_output=True, text=True, check=True, timeout=60).stdout.strip()
    tresc = (Path(korzen) / "compose.yaml").read_text(encoding="utf-8")
    porty = re.findall(r"^\s+- \"?(.*?:5432)\"?\s*$", tresc, re.M)
    assert porty == ["127.0.0.1:${COCKPIT_PG_PORT:-5432}:5432"]
