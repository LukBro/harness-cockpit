"""Baza miedzy testami e2e jest czyszczona bez ponownych migracji."""
from __future__ import annotations

import pytest

from conftest import _skalar_z_bazy, _wyczysc_tabele

pytestmark = [pytest.mark.e2e, pytest.mark.baza]


def test_dane_poprzedniego_testu_znikaja_a_wersja_migracji_zostaje(token_runnera):
    wersja = _skalar_z_bazy("SELECT version_num FROM alembic_version")
    assert _skalar_z_bazy("SELECT count(*) FROM tenant") == 1

    _wyczysc_tabele()

    assert _skalar_z_bazy("SELECT count(*) FROM tenant") == 0
    assert _skalar_z_bazy("SELECT version_num FROM alembic_version") == wersja
