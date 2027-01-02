"""HAR-95: konsensus K z N wariantow kroku z `fanout` i zachowanie rozbieznych wariantow (TDD).

Czesc 1: czyste funkcje `runner.konsensus.werdykt` i `rozstrzygnij` na prawdziwych plikach w tmp_path.
Czesc 2: prawdziwy `runner.silnik.wykonaj_run` z krokiem `fanout: 3, consensus: 2`; zaslepiony jest
tylko agent (`claude`): atrapa wariantu zapisuje artefakt, ktorego pierwsza linia to werdykt zadany
per agent_id (trzecia linia to jego agent_id, zeby po tresci poznac, czyj to plik).
Asercje czytaja dane: pliki w worktree i zdarzenia runu.

Przyjety interfejs (zalozenie testow, do potwierdzenia w implementacji):
  WynikWariantu(status: str, artefakty: tuple[Path, ...])      # status "zakonczony" = zdany
  Rozstrzygniecie(zdany: bool, zwyciezca: str | None, opis: str)
  rozstrzygnij(warianty: Mapping[str, WynikWariantu], k: int) -> Rozstrzygniecie
  opis przy braku progu: "<agent_id>: <werdykt>" dla kazdego wariantu, wariant bez werdyktu
  to "<agent_id>: brak werdyktu"; remis grup opisuje slowo "remis".
Nazwy testow w jezyku dziedziny, nie technologii (CLAUDE.md).
"""
# ruff: noqa: F811  (fixture `baza` uzywana jako argument testow)
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
from sqlalchemy import select

from cockpit.db import session as db_session
from cockpit.db.models import Run, RunStatus
from cockpit.services import walidacja
from cockpit.services.invariants import Rola, profil_roli
from runner.bufor import BladBufora
from runner.krok import wykonaj_krok
from test_fanout import baza, wyslij_do_kokpitu, wznow
from test_silnik_runu import K, _git, rodzaje, swiat, uruchom
from test_wykonanie_kroku import spec as spec_kroku

LIMIT_S = 60

OKRESLONY = "zakonczony"
FIXTURY_Z_INNYCH_TESTOW = (baza,)


def plik(tmp_path: Path, nazwa: str, tresc: str | bytes) -> Path:
    sciezka = tmp_path / nazwa
    if isinstance(tresc, bytes):
        sciezka.write_bytes(tresc)
    else:
        sciezka.write_text(tresc, encoding="utf-8")
    return sciezka


def wariant(tmp_path: Path, agent: str, tresc: str | bytes, status: str = OKRESLONY):
    from runner.konsensus import WynikWariantu

    return WynikWariantu(status=status, artefakty=(plik(tmp_path, f"{agent}.md", tresc),))


# --- werdykt: pierwsza niepusta linia pierwszego artefaktu -----------------------------------


def test_werdykt_to_pierwsza_niepusta_linia_artefaktu(tmp_path):
    from runner.konsensus import werdykt

    assert werdykt([plik(tmp_path, "a.md", "\n  \n\nTAK\ndruga linia\n")]) == "tak"


def test_werdykt_ignoruje_wielkosc_liter_i_biale_znaki_na_brzegach(tmp_path):
    from runner.konsensus import werdykt

    assert werdykt([plik(tmp_path, "a.md", "  ZaTwIeRdZoNo \t\n")]) == "zatwierdzono"


def test_werdykt_porownuje_litery_bez_wzgledu_na_wielkosc_takze_ss_i_eszet(tmp_path):
    from runner.konsensus import werdykt

    assert werdykt([plik(tmp_path, "a.md", "STRASSE\n")]) == werdykt(
        [plik(tmp_path, "b.md", "straße\n")])


def test_werdykt_bierze_tylko_pierwszy_artefakt_kroku(tmp_path):
    from runner.konsensus import werdykt

    pliki = [plik(tmp_path, "a.md", "tak\n"), plik(tmp_path, "b.md", "nie\n")]
    assert werdykt(pliki) == "tak"


def test_werdykt_pustego_artefaktu_to_brak_werdyktu(tmp_path):
    from runner.konsensus import werdykt

    assert werdykt([plik(tmp_path, "a.md", "")]) == ""


def test_werdykt_artefaktu_z_samymi_bialymi_znakami_to_brak_werdyktu(tmp_path):
    from runner.konsensus import werdykt

    assert werdykt([plik(tmp_path, "a.md", " \n\t\n  \n")]) == ""


def test_werdykt_bez_artefaktow_to_brak_werdyktu():
    from runner.konsensus import werdykt

    assert werdykt([]) == ""


def test_werdykt_brakujacego_pliku_to_brak_werdyktu_nie_wyjatek(tmp_path):
    from runner.konsensus import werdykt

    assert werdykt([tmp_path / "nie_ma.md"]) == ""


def test_werdykt_katalogu_zamiast_pliku_to_brak_werdyktu_nie_wyjatek(tmp_path):
    from runner.konsensus import werdykt

    katalog = tmp_path / "plan.md"
    katalog.mkdir()
    assert werdykt([katalog]) == ""


def test_werdykt_pliku_w_zlym_kodowaniu_to_brak_werdyktu_nie_wyjatek(tmp_path):
    from runner.konsensus import werdykt

    assert werdykt([plik(tmp_path, "a.md", b"\xff\xfe\xff\n")]) == ""


# --- rozstrzygnij: glosy, prog K, remis ---------------------------------------------------


def test_dwa_z_trzech_zgodne_przy_progu_dwa_zdaja_krok_a_zwyciezca_jest_pierwszy_z_wiekszosci(
    tmp_path,
):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", "NIE\n"),
        "a2": wariant(tmp_path, "a2", "TAK\n"),
        "a3": wariant(tmp_path, "a3", "TAK\n"),
    }

    wynik = rozstrzygnij(warianty, 2)

    assert wynik.zdany is True
    assert wynik.zwyciezca == "a2"                 # a1 nie jest w wiekszosci, mimo ze pierwszy


def test_przy_progu_jeden_wygrywa_pierwszy_z_najwiekszej_grupy_a_nie_pierwszy_glosujacy(tmp_path):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", "nie"),
        "a2": wariant(tmp_path, "a2", "tak"),
        "a3": wariant(tmp_path, "a3", "tak"),
    }

    r = rozstrzygnij(warianty, 1)

    assert r.zdany is True
    assert r.zwyciezca == "a2"      # a1 ma werdykt z grupy po jednym glosie, a2 i a3 maja grupe dwoch


def test_dokladnie_k_zgodnych_wystarcza_prog_jest_wlacznie(tmp_path):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", "tak\n"),
        "a2": wariant(tmp_path, "a2", "tak\n"),
        "a3": wariant(tmp_path, "a3", "nie\n"),
    }

    assert rozstrzygnij(warianty, 2).zdany is True      # K=2, grupa ma dokladnie 2


def test_wszystkie_trzy_zgodne_przy_progu_trzy_zdaja_krok(tmp_path):
    from runner.konsensus import rozstrzygnij

    warianty = {a: wariant(tmp_path, a, "tak\n") for a in ("a1", "a2", "a3")}

    wynik = rozstrzygnij(warianty, 3)

    assert wynik.zdany is True
    assert wynik.zwyciezca == "a1"


def test_o_jeden_za_malo_zgodnych_nie_zdaje_kroku(tmp_path):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", "tak\n"),
        "a2": wariant(tmp_path, "a2", "tak\n"),
        "a3": wariant(tmp_path, "a3", "nie\n"),
    }

    wynik = rozstrzygnij(warianty, 3)

    assert wynik.zdany is False
    assert wynik.zwyciezca is None


def test_trzy_rozne_werdykty_przy_progu_dwa_nie_zdaja_a_opis_wymienia_kazdy_z_agent_id(tmp_path):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", "tak\n"),
        "a2": wariant(tmp_path, "a2", "nie\n"),
        "a3": wariant(tmp_path, "a3", "moze\n"),
    }

    wynik = rozstrzygnij(warianty, 2)

    assert wynik.zdany is False
    for fragment in ("a1: tak", "a2: nie", "a3: moze"):
        assert fragment in wynik.opis


def test_opis_porazki_oznacza_wariant_bez_werdyktu_jako_brak_werdyktu(tmp_path):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", "tak\n"),
        "a2": wariant(tmp_path, "a2", ""),
        "a3": wariant(tmp_path, "a3", "nie\n"),
    }

    opis = rozstrzygnij(warianty, 2).opis

    assert "a2: brak werdyktu" in opis
    assert "a1: tak" in opis


def test_wariant_nieudany_nie_glosuje_mimo_zgodnego_artefaktu(tmp_path):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", "tak\n", status="nieudany"),
        "a2": wariant(tmp_path, "a2", "tak\n"),
        "a3": wariant(tmp_path, "a3", "nie\n"),
    }

    wynik = rozstrzygnij(warianty, 2)

    assert wynik.zdany is False                    # zgodne sa 2 pliki, ale glosuje tylko jeden


def test_wariant_nieudany_nie_moze_byc_zwyciezca_nawet_gdy_jest_pierwszy(tmp_path):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", "tak\n", status="nieudany"),
        "a2": wariant(tmp_path, "a2", "tak\n"),
        "a3": wariant(tmp_path, "a3", "tak\n"),
    }

    wynik = rozstrzygnij(warianty, 2)

    assert wynik.zdany is True
    assert wynik.zwyciezca == "a2"


def test_wariant_z_pustym_artefaktem_nie_glosuje(tmp_path):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", ""),
        "a2": wariant(tmp_path, "a2", "\n"),
        "a3": wariant(tmp_path, "a3", "tak\n"),
    }

    assert rozstrzygnij(warianty, 2).zdany is False    # puste werdykty nie tworza grupy "brak"


def test_wariant_bez_pliku_artefaktu_nie_glosuje(tmp_path):
    from runner.konsensus import WynikWariantu, rozstrzygnij

    warianty = {
        "a1": WynikWariantu(status=OKRESLONY, artefakty=(tmp_path / "nie_ma_1.md",)),
        "a2": WynikWariantu(status=OKRESLONY, artefakty=(tmp_path / "nie_ma_2.md",)),
        "a3": wariant(tmp_path, "a3", "tak\n"),
    }

    assert rozstrzygnij(warianty, 2).zdany is False


def test_wariant_bez_zadnych_artefaktow_nie_glosuje(tmp_path):
    from runner.konsensus import WynikWariantu, rozstrzygnij

    warianty = {
        "a1": WynikWariantu(status=OKRESLONY, artefakty=()),
        "a2": WynikWariantu(status=OKRESLONY, artefakty=()),
        "a3": wariant(tmp_path, "a3", "tak\n"),
    }

    assert rozstrzygnij(warianty, 2).zdany is False


def test_wariant_z_artefaktem_w_zlym_kodowaniu_nie_glosuje_a_rozstrzygniecie_nie_rzuca(tmp_path):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", "tak\n"),
        "a2": wariant(tmp_path, "a2", b"\xff\xfe\xff\n"),
        "a3": wariant(tmp_path, "a3", "tak\n"),
    }

    assert rozstrzygnij(warianty, 3).zdany is False
    assert rozstrzygnij(warianty, 2).zwyciezca == "a1"


def test_wariant_z_katalogiem_zamiast_artefaktu_nie_glosuje_a_rozstrzygniecie_nie_rzuca(tmp_path):
    from runner.konsensus import WynikWariantu, rozstrzygnij

    katalog = tmp_path / "a2_plan.md"
    katalog.mkdir()
    warianty = {
        "a1": wariant(tmp_path, "a1", "tak\n"),
        "a2": WynikWariantu(status=OKRESLONY, artefakty=(katalog,)),
        "a3": wariant(tmp_path, "a3", "tak\n"),
    }

    assert rozstrzygnij(warianty, 3).zdany is False


def test_remis_dwoch_najwiekszych_grup_wygrywa_grupa_pierwszego_agenta_w_kolejnosci(tmp_path):
    from runner.konsensus import rozstrzygnij

    # N=4, K=2: dwie grupy po dwa. Alfabetycznie "nie" < "tak", wiec wybor po tresci werdyktu
    # dalby a2; kolejnosc agentow daje a1.
    warianty = {
        "a1": wariant(tmp_path, "a1", "tak\n"),
        "a2": wariant(tmp_path, "a2", "nie\n"),
        "a3": wariant(tmp_path, "a3", "tak\n"),
        "a4": wariant(tmp_path, "a4", "nie\n"),
    }

    wynik = rozstrzygnij(warianty, 2)

    assert wynik.zdany is True
    assert wynik.zwyciezca == "a1"
    assert "remis" in wynik.opis


def test_remis_rozstrzyga_pierwszy_agent_takze_gdy_jego_grupa_ma_pozniejszy_werdykt_alfabetycznie(
    tmp_path,
):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", "nie\n"),
        "a2": wariant(tmp_path, "a2", "tak\n"),
        "a3": wariant(tmp_path, "a3", "tak\n"),
        "a4": wariant(tmp_path, "a4", "nie\n"),
    }

    assert rozstrzygnij(warianty, 2).zwyciezca == "a1"


def test_bez_remisu_opis_zdanego_rozstrzygniecia_nie_mowi_o_remisie(tmp_path):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", "tak\n"),
        "a2": wariant(tmp_path, "a2", "tak\n"),
        "a3": wariant(tmp_path, "a3", "nie\n"),
    }

    assert "remis" not in rozstrzygnij(warianty, 2).opis


def test_remis_ponizej_progu_nie_zdaje_kroku(tmp_path):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", "tak\n"),
        "a2": wariant(tmp_path, "a2", "nie\n"),
        "a3": wariant(tmp_path, "a3", "tak\n"),
        "a4": wariant(tmp_path, "a4", "nie\n"),
    }

    assert rozstrzygnij(warianty, 3).zdany is False


def test_werdykty_roznia_sie_tylko_wielkoscia_liter_i_bialymi_znakami_licza_sie_jako_zgodne(
    tmp_path,
):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", "  TAK  \n"),
        "a2": wariant(tmp_path, "a2", "tak\n"),
        "a3": wariant(tmp_path, "a3", "nie\n"),
    }

    assert rozstrzygnij(warianty, 2).zdany is True


def test_prog_podany_jako_bool_jest_odrzucony(tmp_path):
    from runner.konsensus import rozstrzygnij

    warianty = {"a1": wariant(tmp_path, "a1", "tak\n")}

    with pytest.raises(ValueError):
        rozstrzygnij(warianty, True)


@pytest.mark.parametrize("prog", ["2", 2.0])
def test_prog_niebedacy_liczba_calkowita_jest_odrzucony_bledem_wartosci(tmp_path, prog):
    from runner.konsensus import rozstrzygnij

    warianty = {"a1": wariant(tmp_path, "a1", "tak\n")}

    with pytest.raises(ValueError):          # nie TypeError: wolajacy tlumaczy ValueError
        rozstrzygnij(warianty, prog)


@pytest.mark.parametrize("prog", [0, -1])
def test_prog_mniejszy_niz_jeden_jest_odrzucony(tmp_path, prog):
    from runner.konsensus import rozstrzygnij

    warianty = {"a1": wariant(tmp_path, "a1", "tak\n")}

    with pytest.raises(ValueError):
        rozstrzygnij(warianty, prog)


@pytest.mark.parametrize("prog", [0, "2", True])
def test_odrzucenie_progu_podaje_w_komunikacie_otrzymana_wartosc(tmp_path, prog):
    import re

    from runner.konsensus import rozstrzygnij

    warianty = {"a1": wariant(tmp_path, "a1", "tak\n")}
    komunikat = f"prog konsensusu musi być liczbą całkowitą >= 1, jest {prog!r}"

    with pytest.raises(ValueError, match=f"^{re.escape(komunikat)}$"):
        rozstrzygnij(warianty, prog)


def test_gdy_nikt_nie_glosuje_nawet_przy_progu_jeden_krok_nie_przechodzi_a_opis_nazywa_kazdy_wariant(
    tmp_path,
):
    from runner.konsensus import WynikWariantu, rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", "tak\n", status="nieudany"),
        "a2": WynikWariantu(status=OKRESLONY, artefakty=()),
        "a3": wariant(tmp_path, "a3", "nie\n", status="nieudany"),
    }

    wynik = rozstrzygnij(warianty, 1)

    assert wynik.zdany is False
    assert wynik.zwyciezca is None
    assert wynik.opis == "konsensus 1 niespełniony: a1: nieudany; a2: brak werdyktu; a3: nieudany"


def test_opis_porazki_ma_prefiks_progu_i_warianty_rozdzielone_srednikiem(tmp_path):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", "tak\n"),
        "a2": wariant(tmp_path, "a2", "tak\n"),
        "a3": wariant(tmp_path, "a3", "nie\n"),
    }

    assert rozstrzygnij(warianty, 3).opis == "konsensus 3 niespełniony: a1: tak; a2: tak; a3: nie"


def test_opis_porazki_z_remisem_grup_konczy_sie_slowami_remis_grup(tmp_path):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant(tmp_path, "a1", "tak\n"),
        "a2": wariant(tmp_path, "a2", "nie\n"),
    }

    assert rozstrzygnij(warianty, 3).opis == "konsensus 3 niespełniony: a1: tak; a2: nie; remis grup"


def test_opis_zdanego_rozstrzygniecia_to_same_wiersze_wariantow_z_remisem_na_koncu(tmp_path):
    from runner.konsensus import rozstrzygnij

    remis = {
        "a1": wariant(tmp_path, "a1", "tak\n"),
        "a2": wariant(tmp_path, "a2", "tak\n"),
        "a3": wariant(tmp_path, "a3", "nie\n"),
        "a4": wariant(tmp_path, "a4", "nie\n"),
    }
    bez_remisu = {
        "a1": wariant(tmp_path, "a1", "tak\n"),
        "a2": wariant(tmp_path, "a2", "tak\n"),
        "a3": wariant(tmp_path, "a3", "nie\n"),
    }

    assert rozstrzygnij(remis, 2).opis == "a1: tak; a2: tak; a3: nie; a4: nie; remis grup"
    assert rozstrzygnij(bez_remisu, 2).opis == "a1: tak; a2: tak; a3: nie"


# --- silnik: krok z `fanout: 3, consensus: 2` --------------------------------------------------

# Atrapa wariantu: artefakt ma w pierwszej linii werdykt zadany per agent_id, w trzeciej agent_id
# (po tresci widac, czyj plik trafil do wyniku kroku). Tresc `bajty` zapisuje surowe bajty.
KOD_WARIANTU = r"""
import json, os, sys
from pathlib import Path

p = json.loads(sys.argv[1])
agent = p["agent_id"]
for sciezka in p["zapisz"]:
    Path(sciezka).parent.mkdir(parents=True, exist_ok=True)
    if p["bajty"]:
        Path(sciezka).write_bytes(bytes(p["bajty"]))
    else:
        nazwa = Path(sciezka).name + "\n" if p["z_nazwa"] else ""
        Path(sciezka).write_text(p["werdykt"] + "\n\n" + agent + "\n" + nazwa)
if p["pisze"]:
    Path(p["pisze"]).write_text("zapis " + agent + "\n")
if p["dowiazuje"]:
    os.symlink(b"\xff", p["dowiazuje"])
tekst = p["tekst"] or "wariant " + agent
print(json.dumps({"type": "assistant", "message": {
    "content": [{"type": "text", "text": tekst}]}}), flush=True)
if not p["bez_result"]:
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                      "result": tekst}), flush=True)
sys.exit(p["kod"])
"""


@dataclass
class AtrapaZWerdyktami:
    werdykty: dict[str, str]                                  # per agent_id: pierwsza linia artefaktu
    kody: dict[str, int] = field(default_factory=dict)        # per agent_id
    bajty: dict[str, list[int]] = field(default_factory=dict)  # per agent_id: surowa tresc artefaktu
    wywolania: list = field(default_factory=list)             # (step_id, agent_id, wejscia)
    z_nazwa: bool = False                                     # tresc kazdego pliku konczy sie jego nazwa
    teksty: dict[str, str] = field(default_factory=dict)      # per agent_id: `result` agenta
    pisze: dict[str, str] = field(default_factory=dict)       # per agent_id: plik zapisany w worktree
    bez_result: set[str] = field(default_factory=set)         # agent_id bez zdarzenia `result`
    dowiazuje: dict[str, str] = field(default_factory=dict)   # per agent_id: dowiazanie spoza UTF-8

    async def __call__(
        self, spec, polecenie, katalog, emit, *, katalog_runu=None, prompt=None, **dodatkowe
    ):
        self.wywolania.append((spec.step_id, spec.agent_id, list(spec.wejscia)))
        opis = {
            "agent_id": spec.agent_id,
            "werdykt": self.werdykty.get(spec.agent_id, ""),
            "kod": self.kody.get(spec.agent_id, 0),
            "bajty": self.bajty.get(spec.agent_id, []),
            "z_nazwa": self.z_nazwa,
            "tekst": self.teksty.get(spec.agent_id, ""),
            "pisze": self.pisze.get(spec.agent_id, ""),
            "bez_result": spec.agent_id in self.bez_result,
            "dowiazuje": self.dowiazuje.get(spec.agent_id, ""),
            "zapisz": list(spec.wyjscia) if profil_roli(spec.rola).zapis else [],
        }
        argv = [sys.executable, "-I", "-c", KOD_WARIANTU, json.dumps(opis)]
        return await wykonaj_krok(
            spec, argv, katalog, emit, katalog_runu=katalog_runu, prompt=prompt, **dodatkowe)


def swiat_konsensusu(tmp_path, *, consensus: int = 2, rola: str = "author"):
    kroki = [K("analiza", extra=f", fanout: 3, consensus: {consensus}")]
    return swiat(tmp_path, kroki, opcje_skilli={"analiza": {"role": rola, "produces": ["plan.md"]}})


def artefakty(korzen: Path) -> Path:
    return korzen / ".cockpit" / "_run" / "artifacts"


def wynik_kroku(korzen: Path) -> Path:
    return artefakty(korzen) / "plan.md"


def podkatalogi(korzen: Path) -> list[str]:
    katalog = artefakty(korzen) / "analiza"
    return sorted(p.name for p in katalog.iterdir()) if katalog.is_dir() else []


def zdarzenia_kroku(zdarzenia: list[dict], rodzaj: str) -> list[dict]:
    return [z for z in zdarzenia if z["kind"] == rodzaj and z["step_id"] == "analiza"]


async def test_dwa_z_trzech_wariantow_zgodne_przy_consensus_2_zdaja_krok_i_wynik_jest_z_wiekszosci(
    tmp_path,
):
    s = swiat_konsensusu(tmp_path)
    agent = AtrapaZWerdyktami({"a1": "NIE", "a2": "TAK", "a3": "tak"})

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert wynik_kroku(s.worktree).read_text() == "TAK\n\na2\n"     # a2, nie a1 (a1 w mniejszosci)
    assert zdarzenia_kroku(zdarzenia, "step_failed") == []
    assert zdarzenia[-1]["kind"] == "run_finished"


async def test_po_rozstrzygnieciu_zdanym_wszystkie_podkatalogi_wariantow_zostaja_z_trescia(tmp_path):
    s = swiat_konsensusu(tmp_path)
    agent = AtrapaZWerdyktami({"a1": "NIE", "a2": "TAK", "a3": "TAK"})

    await uruchom(s, agent, limit=LIMIT_S)

    assert podkatalogi(s.worktree) == ["agent_a1", "agent_a2", "agent_a3"]
    for agent_id, werdykt in (("a1", "NIE"), ("a2", "TAK"), ("a3", "TAK")):
        tresc = (artefakty(s.worktree) / "analiza" / f"agent_{agent_id}" / "plan.md").read_text()
        assert tresc == f"{werdykt}\n\n{agent_id}\n"


async def test_trzy_rozne_werdykty_przy_consensus_2_koncza_krok_porazka_z_opisem_wariantow(tmp_path):
    s = swiat_konsensusu(tmp_path)
    agent = AtrapaZWerdyktami({"a1": "tak", "a2": "nie", "a3": "moze"})

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    nieudane = zdarzenia_kroku(zdarzenia, "step_failed")
    assert nieudane, rodzaje(zdarzenia)
    opisy = "\n".join(z["text"] for z in nieudane)
    for fragment in ("a1: tak", "a2: nie", "a3: moze"):
        assert fragment in opisy
    assert zdarzenia[-1]["kind"] == "run_finished"
    assert not wynik_kroku(s.worktree).exists()          # nie ma zwyciezcy, nie ma wyniku kroku


async def test_po_rozstrzygnieciu_nieudanym_wszystkie_podkatalogi_wariantow_zostaja(tmp_path):
    s = swiat_konsensusu(tmp_path)
    agent = AtrapaZWerdyktami({"a1": "tak", "a2": "nie", "a3": "moze"})

    await uruchom(s, agent, limit=LIMIT_S)

    assert podkatalogi(s.worktree) == ["agent_a1", "agent_a2", "agent_a3"]
    for agent_id, werdykt in (("a1", "tak"), ("a2", "nie"), ("a3", "moze")):
        tresc = (artefakty(s.worktree) / "analiza" / f"agent_{agent_id}" / "plan.md").read_text()
        assert tresc == f"{werdykt}\n\n{agent_id}\n"


async def test_nieudany_wariant_nie_glosuje_ale_krok_przechodzi_gdy_zgodnych_zdanych_jest_dwa(
    tmp_path,
):
    s = swiat_konsensusu(tmp_path)
    # a1 zgodny z pozostalymi, ale proces konczy sie bledem: nie liczy sie, wygrywa a2
    agent = AtrapaZWerdyktami(
        {"a1": "tak", "a2": "tak", "a3": "tak"}, kody={"a1": 1})

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert wynik_kroku(s.worktree).read_text() == "tak\n\na2\n"
    assert {z["agent_id"] for z in zdarzenia_kroku(zdarzenia, "step_failed")} == {"a1"}
    assert {z["agent_id"] for z in zdarzenia_kroku(zdarzenia, "step_finished")} == {"a2", "a3"}
    assert zdarzenia[-1]["kind"] == "run_finished"
    assert podkatalogi(s.worktree) == ["agent_a1", "agent_a2", "agent_a3"]


async def test_nieudany_wariant_odbiera_wiekszosc_gdy_zgodnych_zdanych_jest_za_malo(tmp_path):
    s = swiat_konsensusu(tmp_path, consensus=3)
    # trzy pliki zgodne, ale a1 padl: glosuja dwa, a prog to trzy (przy progu 2 krok by przeszedl)
    agent = AtrapaZWerdyktami(
        {"a1": "tak", "a2": "tak", "a3": "tak"}, kody={"a1": 1})

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert "a1" in {z["agent_id"] for z in zdarzenia_kroku(zdarzenia, "step_failed")}
    assert not wynik_kroku(s.worktree).exists()


async def test_wariant_z_nieczytelnym_artefaktem_nie_jest_zgodny_i_krok_przy_progu_trzy_pada(
    tmp_path,
):
    s = swiat_konsensusu(tmp_path, consensus=3)
    agent = AtrapaZWerdyktami(
        {"a1": "tak", "a2": "tak", "a3": "tak"}, bajty={"a2": [0xFF, 0xFE, 0xFF, 0x0A]})

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert zdarzenia_kroku(zdarzenia, "step_failed") != []
    assert "a2: brak werdyktu" in "\n".join(z["text"] for z in zdarzenia_kroku(zdarzenia, "step_failed"))
    assert zdarzenia[-1]["kind"] == "run_finished"
    assert not wynik_kroku(s.worktree).exists()


async def test_wariant_z_nieczytelnym_artefaktem_nie_psuje_kroku_gdy_dwa_pozostale_sa_zgodne(
    tmp_path,
):
    s = swiat_konsensusu(tmp_path)
    agent = AtrapaZWerdyktami(
        {"a1": "tak", "a2": "tak", "a3": "tak"}, bajty={"a1": [0xFF, 0xFE, 0xFF, 0x0A]})

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert wynik_kroku(s.worktree).read_text() == "tak\n\na2\n"
    assert zdarzenia[-1]["kind"] == "run_finished"


async def test_wariant_z_pustym_artefaktem_nie_jest_zgodny_i_krok_przy_progu_trzy_pada(tmp_path):
    s = swiat_konsensusu(tmp_path, consensus=3)
    agent = AtrapaZWerdyktami({"a1": "tak", "a2": "", "a3": "tak"})

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert zdarzenia_kroku(zdarzenia, "step_failed") != []
    assert not wynik_kroku(s.worktree).exists()


async def test_rola_bez_zapisu_z_konsensusem_tez_rozstrzyga_wedlug_artefaktow_w_katalogu_runu(
    tmp_path,
):
    s = swiat_konsensusu(tmp_path, rola="reviewer")
    # rola bez zapisu: runner zapisuje stdout agenta jako artefakt, wiec werdykt to "wariant <id>"
    # i trzy warianty sa rozne; krok pada, a podkatalogi w katalogu runu zostaja
    agent = AtrapaZWerdyktami({"a1": "tak", "a2": "tak", "a3": "tak"})

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert zdarzenia_kroku(zdarzenia, "step_failed") != []
    for agent_id in ("a1", "a2", "a3"):
        assert (s.katalog_runu / "analiza" / f"agent_{agent_id}" / "plan.md").is_file()


async def test_rola_bez_zapisu_z_konsensusem_kopiuje_artefakt_zwyciezcy_do_artefaktow_runu_w_worktree(
    tmp_path,
):
    s = swiat_konsensusu(tmp_path, consensus=1, rola="reviewer")
    # rola bez zapisu: artefakty wariantow leza w katalogu runu poza repozytorium; przy progu 1
    # kazdy wariant ma grupe po jednym glosie, wiec remis rozstrzyga kolejnosc agentow (a1)
    agent = AtrapaZWerdyktami({})

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    zrodlo = s.katalog_runu / "analiza" / "agent_a1" / "plan.md"
    assert zdarzenia_kroku(zdarzenia, "step_failed") == []
    assert "wariant a1" in zrodlo.read_text()
    assert wynik_kroku(s.worktree).read_text() == zrodlo.read_text()


async def test_blad_kopii_wyniku_zwyciezcy_konczy_krok_porazka_i_run_zdarzeniem_koncowym(
    tmp_path, monkeypatch,
):
    s = swiat_konsensusu(tmp_path)
    agent = AtrapaZWerdyktami({"a1": "NIE", "a2": "TAK", "a3": "TAK"})
    prawdziwa = shutil.copyfile

    def copyfile(zrodlo, cel, *argumenty, **opcje):
        if Path(cel) == wynik_kroku(s.worktree):        # tylko kopia wyniku kroku, nie materializacja
            raise OSError("pelny dysk")
        return prawdziwa(zrodlo, cel, *argumenty, **opcje)

    monkeypatch.setattr(shutil, "copyfile", copyfile)

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    opisy = "\n".join(z["text"] for z in zdarzenia_kroku(zdarzenia, "step_failed"))
    assert "nie można skopiować wyniku wariantu a2" in opisy
    assert "pelny dysk" in opisy
    assert zdarzenia[-1]["kind"] == "run_finished"
    assert not wynik_kroku(s.worktree).exists()


async def test_krok_zalezny_od_producenta_z_konsensusem_dostaje_jedna_sciezke_kopii_zwyciezcy(
    tmp_path,
):
    s = swiat(
        tmp_path,
        [K("analiza", extra=", fanout: 3, consensus: 2"), K("synteza", ("analiza",))],
        opcje_skilli={
            "analiza": {"role": "author", "produces": ["plan.md"]},
            "synteza": {"consumes": ["plan.md"]},
        })
    agent = AtrapaZWerdyktami({"a1": "NIE", "a2": "TAK", "a3": "TAK"})

    await uruchom(s, agent, limit=LIMIT_S)

    (wejscia,) = [w for krok, _, w in agent.wywolania if krok == "synteza"]
    assert wejscia == [".cockpit/_run/artifacts/plan.md"]      # nie trzy sciezki wariantow


def teksty_porazek(zdarzenia: list[dict]) -> dict[str, str]:
    return {z["agent_id"]: z["text"] for z in zdarzenia_kroku(zdarzenia, "step_failed")}


async def test_niespelniony_konsensus_daje_pierwszemu_wariantowi_opis_a_pozostalym_powod_konsensusu(
    tmp_path,
):
    s = swiat_konsensusu(tmp_path)
    agent = AtrapaZWerdyktami({"a1": "tak", "a2": "nie", "a3": "moze"})

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert teksty_porazek(zdarzenia) == {
        "a1": "konsensus 2 niespełniony: a1: tak; a2: nie; a3: moze; remis grup",
        "a2": "wariant a2: konsensus niespełniony",
        "a3": "wariant a3: konsensus niespełniony",
    }


async def test_wariant_nieudany_z_wlasnej_przyczyny_zachowuje_ja_po_porazce_konsensusu(tmp_path):
    s = swiat_konsensusu(tmp_path, consensus=3)
    # a2 pada z kodem 1 (nie glosuje); a1 i a3 sa zgodne, ale prog 3 nie jest spelniony
    agent = AtrapaZWerdyktami({"a1": "tak", "a2": "tak", "a3": "tak"}, kody={"a2": 1})

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert teksty_porazek(zdarzenia) == {
        "a1": "konsensus 3 niespełniony: a1: tak; a2: nieudany; a3: tak",
        "a2": "wariant a2: kod wyjścia 1",
        "a3": "wariant a3: konsensus niespełniony",
    }


async def test_blad_kopii_wyniku_zwyciezcy_ma_ten_sam_pelny_komunikat_w_zdarzeniu_kazdego_wariantu(
    tmp_path, monkeypatch,
):
    s = swiat_konsensusu(tmp_path)
    agent = AtrapaZWerdyktami({"a1": "NIE", "a2": "TAK", "a3": "TAK"})
    prawdziwa = shutil.copyfile

    def copyfile(zrodlo, cel, *argumenty, **opcje):
        if Path(cel) == wynik_kroku(s.worktree):
            raise OSError("pelny dysk")
        return prawdziwa(zrodlo, cel, *argumenty, **opcje)

    monkeypatch.setattr(shutil, "copyfile", copyfile)

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    komunikat = "nie można skopiować wyniku wariantu a2: pelny dysk"
    assert teksty_porazek(zdarzenia) == {"a1": komunikat, "a2": komunikat, "a3": komunikat}


async def test_konsument_producenta_z_jednym_wariantem_i_consensus_1_dostaje_zwykla_nazwe_artefaktu(
    tmp_path,
):
    s = swiat(
        tmp_path,
        [K("analiza", extra=", fanout: 1, consensus: 1"), K("synteza", ("analiza",))],
        opcje_skilli={
            "analiza": {"role": "author", "produces": ["plan.md"]},
            "synteza": {"consumes": ["plan.md"]},
        })
    agent = AtrapaZWerdyktami({"analiza": "TAK"})

    await uruchom(s, agent, limit=LIMIT_S)

    (wejscia,) = [w for krok, _, w in agent.wywolania if krok == "synteza"]
    assert wejscia == ["plan.md"]      # jeden wariant: bez kopii zwyciezcy w artifacts/


async def test_przy_consensus_1_z_trzech_wariantow_wynik_kroku_jest_z_pierwszego_z_wiekszej_grupy(
    tmp_path,
):
    s = swiat_konsensusu(tmp_path, consensus=1)
    agent = AtrapaZWerdyktami({"a1": "NIE", "a2": "TAK", "a3": "TAK"})

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert zdarzenia_kroku(zdarzenia, "step_failed") == []
    assert wynik_kroku(s.worktree).read_text() == "TAK\n\na2\n"     # a2, nie pierwszy glosujacy a1
    assert zdarzenia[-1]["kind"] == "run_finished"


async def test_wynik_kroku_z_dwoma_artefaktami_kopiuje_oba_pliki_zwyciezcy_kazdy_z_wlasna_trescia(
    tmp_path,
):
    s = swiat(
        tmp_path,
        [K("analiza", extra=", fanout: 3, consensus: 2")],
        opcje_skilli={"analiza": {"role": "author", "produces": ["plan.md", "uwagi.md"]}})
    agent = AtrapaZWerdyktami({"a1": "NIE", "a2": "TAK", "a3": "TAK"}, z_nazwa=True)

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert zdarzenia_kroku(zdarzenia, "step_failed") == []
    assert (artefakty(s.worktree) / "plan.md").read_text() == "TAK\n\na2\nplan.md\n"
    assert (artefakty(s.worktree) / "uwagi.md").read_text() == "TAK\n\na2\nuwagi.md\n"


def swiat_jednego_wariantu(tmp_path, rola: str):
    kroki = [K("analiza", extra=", fanout: 1, consensus: 1")]
    return swiat(tmp_path, kroki, opcje_skilli={"analiza": {"role": rola, "produces": ["plan.md"]}})


async def test_jeden_wariant_roli_z_zapisem_z_werdyktem_zdaje_krok_bez_kopii_i_bez_podkatalogu(
    tmp_path,
):
    s = swiat_jednego_wariantu(tmp_path, "author")
    agent = AtrapaZWerdyktami({"analiza": "TAK"})

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert zdarzenia_kroku(zdarzenia, "step_failed") == []
    assert [z["agent_id"] for z in zdarzenia_kroku(zdarzenia, "step_finished")] == ["analiza"]
    assert (s.worktree / "plan.md").read_text() == "TAK\n\nanaliza\n"
    assert not wynik_kroku(s.worktree).exists()
    assert podkatalogi(s.worktree) == []
    assert zdarzenia[-1]["kind"] == "run_finished"


async def test_jeden_wariant_roli_bez_zapisu_z_werdyktem_zdaje_krok_wedlug_artefaktu_z_katalogu_runu(
    tmp_path,
):
    s = swiat_jednego_wariantu(tmp_path, "reviewer")
    agent = AtrapaZWerdyktami({})     # rola bez zapisu: artefakt to stdout agenta ("wariant analiza")

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert zdarzenia_kroku(zdarzenia, "step_failed") == []
    assert [z["agent_id"] for z in zdarzenia_kroku(zdarzenia, "step_finished")] == ["analiza"]
    assert "wariant analiza" in (s.katalog_runu / "analiza" / "plan.md").read_text()
    assert not wynik_kroku(s.worktree).exists()
    assert zdarzenia[-1]["kind"] == "run_finished"


async def test_jeden_wariant_roli_z_zapisem_z_artefaktem_spoza_utf8_konczy_krok_porazka_brak_werdyktu(
    tmp_path,
):
    s = swiat_jednego_wariantu(tmp_path, "author")
    # dowod z pliku czyta z zamiana znakow (niepusty), werdykt czyta scisle: wariant nie glosuje
    agent = AtrapaZWerdyktami({}, bajty={"analiza": [0xFF, 0xFE, 0x0A]})

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert [z["text"] for z in zdarzenia_kroku(zdarzenia, "step_failed")] == [
        "konsensus 1 niespełniony: analiza: brak werdyktu"]
    assert zdarzenia_kroku(zdarzenia, "step_finished") == []
    assert zdarzenia[-1]["kind"] == "run_finished"


async def test_jeden_wariant_roli_z_zapisem_z_pustym_artefaktem_konczy_krok_porazka_brak_dowodu(
    tmp_path,
):
    s = swiat_jednego_wariantu(tmp_path, "author")
    agent = AtrapaZWerdyktami({}, bajty={"analiza": [0x0A]})     # plik z samym znakiem nowej linii

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert [z["text"] for z in zdarzenia_kroku(zdarzenia, "step_failed")] == [
        f"niezmiennik evidence_required: plik dowodu jest pusty: {s.worktree / 'plan.md'}"]
    assert zdarzenia_kroku(zdarzenia, "step_finished") == []
    assert zdarzenia[-1]["kind"] == "run_finished"


# --- HAR-320: glos wedlug kontraktu werdyktu, wynik runu przy spelnionym konsensusie -------------

APPROVE = "WERDYKT: APPROVE"
REJECT = "WERDYKT: REJECT"
Z_ODMOWA = "{pass: [APPROVE], fail: [REJECT]}"
DWA_GLOSY_W_DRUGIEJ_LINII = "{line: 2, pass: [APPROVE, REJECT]}"


def dodaj_werdykt(s, krok: str, kontrakt: str) -> None:
    plik_skilla = s.repo / ".cockpit" / "skills" / K(krok).nazwa_skilla / "SKILL.md"
    plik_skilla.write_text(
        plik_skilla.read_text().replace("\n---\n", f"\nverdict: {kontrakt}\n---\n"))
    _git(s.repo, "commit", "-q", "-a", "-m", "werdykt")


def swiat_z_werdyktem(tmp_path, kontrakt: str, *, consensus: int = 2):
    s = swiat_konsensusu(tmp_path, consensus=consensus)
    dodaj_werdykt(s, "analiza", kontrakt)
    return s


async def status_runu(run_id: str):
    async with db_session.SessionLocal() as sesja:
        return await sesja.scalar(select(Run.status).where(Run.id == run_id))


async def uruchom_w_kokpicie(s, agent, baza) -> list[dict]:
    zdarzenia = await uruchom(
        s, agent, polecenie={**s.polecenie, "run_id": baza.run_id}, limit=LIMIT_S)
    await wyslij_do_kokpitu(baza, zdarzenia)
    return zdarzenia


async def test_spelniony_konsensus_z_jedna_odmowa_konczy_run_do_odbioru(tmp_path, baza):
    s = swiat_z_werdyktem(tmp_path, Z_ODMOWA)
    agent = AtrapaZWerdyktami({"a1": APPROVE, "a2": APPROVE, "a3": REJECT})

    zdarzenia = await uruchom_w_kokpicie(s, agent, baza)

    assert {z["agent_id"] for z in zdarzenia_kroku(zdarzenia, "step_failed")} == {"a3"}
    assert await status_runu(baza.run_id) == RunStatus.to_accept
    assert zdarzenia[-1]["kroki_z_konsensusem"] == ["analiza"]


async def test_niespelniony_konsensus_konczy_run_porazka(tmp_path, baza):
    s = swiat_z_werdyktem(tmp_path, Z_ODMOWA)
    agent = AtrapaZWerdyktami({"a1": APPROVE, "a2": REJECT, "a3": REJECT})

    zdarzenia = await uruchom_w_kokpicie(s, agent, baza)

    assert await status_runu(baza.run_id) == RunStatus.failed
    assert zdarzenia[-1]["kind"] == "run_finished"
    assert "kroki_z_konsensusem" not in zdarzenia[-1]


async def test_zwykly_krok_z_wariantami_i_jedna_odmowa_nadal_konczy_run_porazka(tmp_path, baza):
    s = swiat(tmp_path, [K("analiza", extra=", fanout: 3")],
              opcje_skilli={"analiza": {"produces": ["plan.md"]}})
    dodaj_werdykt(s, "analiza", Z_ODMOWA)
    agent = AtrapaZWerdyktami({"a1": APPROVE, "a2": APPROVE, "a3": REJECT})

    zdarzenia = await uruchom_w_kokpicie(s, agent, baza)

    assert await status_runu(baza.run_id) == RunStatus.failed
    assert "kroki_z_konsensusem" not in zdarzenia[-1]


async def test_konsensus_zdany_przed_bramka_zostaje_zdany_po_wznowieniu_runu(tmp_path, baza):
    s = swiat(
        tmp_path,
        [K("analiza", extra=", fanout: 3, consensus: 2"),
         K("scal", ("analiza",), extra=", approval: true")],
        opcje_skilli={"analiza": {"produces": ["plan.md"]}, "scal": {"produces": ["scal.md"]}})
    dodaj_werdykt(s, "analiza", Z_ODMOWA)
    agent = AtrapaZWerdyktami({"a1": APPROVE, "a2": APPROVE, "a3": REJECT, "scal": "gotowe"})
    przed = await uruchom_w_kokpicie(s, agent, baza)
    assert przed[-1]["kind"] == "step_waiting"

    po = await wznow(s, agent, baza.run_id, "scal")
    await wyslij_do_kokpitu(baza, po)

    assert po[-1]["kroki_z_konsensusem"] == ["analiza"]      # bez kroku "scal" bez consensus
    assert await status_runu(baza.run_id) == RunStatus.to_accept


async def test_glos_wariantu_to_linia_wskazana_w_kontrakcie_a_nie_wspolny_naglowek(tmp_path):
    s = swiat_z_werdyktem(tmp_path, DWA_GLOSY_W_DRUGIEJ_LINII, consensus=3)
    naglowek = "# Recenzja\n"
    agent = AtrapaZWerdyktami(
        {"a1": naglowek + APPROVE, "a2": naglowek + REJECT, "a3": naglowek + REJECT})

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert zdarzenia_kroku(zdarzenia, "step_finished") == []
    assert "a2: reject" in teksty_porazek(zdarzenia)["a1"].casefold()
    assert not wynik_kroku(s.worktree).exists()


@dataclass
class AtrapaBezOdczytanegoWerdyktu(AtrapaZWerdyktami):
    async def __call__(self, *argumenty, **opcje):
        wynik = await super().__call__(*argumenty, **opcje)
        return replace(wynik, werdykt=None)


async def test_wariant_skilla_z_kontraktem_bez_odczytanego_werdyktu_nie_glosuje_pierwsza_linia(
    tmp_path,
):
    s = swiat_z_werdyktem(tmp_path, Z_ODMOWA)
    agent = AtrapaBezOdczytanegoWerdyktu({"a1": APPROVE, "a2": APPROVE, "a3": APPROVE})

    zdarzenia = await uruchom(s, agent, limit=LIMIT_S)

    assert zdarzenia_kroku(zdarzenia, "step_finished") == []
    assert "a1: brak werdyktu" in teksty_porazek(zdarzenia)["a1"]


def wariant_z_werdyktem(tmp_path, agent: str, pierwsza_linia: str, werdykt_kontraktu: str):
    from runner.konsensus import WynikWariantu

    return WynikWariantu(
        status=OKRESLONY, artefakty=(plik(tmp_path, f"{agent}.md", pierwsza_linia),),
        werdykt=werdykt_kontraktu)


def test_werdykt_z_kontraktu_rozstrzyga_zamiast_pierwszej_linii_bez_wzgledu_na_wielkosc_liter(
    tmp_path,
):
    from runner.konsensus import rozstrzygnij

    warianty = {
        "a1": wariant_z_werdyktem(tmp_path, "a1", "x", "APPROVE"),
        "a2": wariant_z_werdyktem(tmp_path, "a2", "y", "approve"),
        "a3": wariant_z_werdyktem(tmp_path, "a3", "x", "REJECT"),
    }

    wynik = rozstrzygnij(warianty, 2)

    assert (wynik.zdany, wynik.zwyciezca) == (True, "a1")
    assert rozstrzygnij(warianty, 3).zdany is False


def test_pusty_werdykt_z_kontraktu_to_brak_glosu_mimo_zgodnych_pierwszych_linii(tmp_path):
    from runner.konsensus import rozstrzygnij

    warianty = {a: wariant_z_werdyktem(tmp_path, a, "tak\n", "") for a in ("a1", "a2", "a3")}

    wynik = rozstrzygnij(warianty, 1)

    assert wynik.zdany is False
    assert "a1: brak werdyktu" in wynik.opis


# --- HAR-320 rework: reviewer_readonly oblewa run takze przy spelnionym konsensusie ---------------


@dataclass
class AtrapaRecenzentow(AtrapaZWerdyktami):
    """a3 rusza dopiero, gdy `wykonaj_krok` a1 i a2 wrocil, czyli po sprawdzeniu ich migawek."""

    wyniki: dict = field(default_factory=dict)                 # agent_id -> WynikKroku
    a1_i_a2_skonczone: asyncio.Event = field(default_factory=asyncio.Event)

    async def __call__(self, spec, *argumenty, **opcje):
        if spec.agent_id == "a3":
            await asyncio.wait_for(self.a1_i_a2_skonczone.wait(), LIMIT_S / 2)
        wynik = await super().__call__(spec, *argumenty, **opcje)
        self.wyniki[spec.agent_id] = wynik
        if {"a1", "a2"} <= self.wyniki.keys():
            self.a1_i_a2_skonczone.set()
        return wynik


ZAPIS_A3 = "zapis_recenzenta.txt"


def swiat_recenzentow(tmp_path, **opcje):
    s = swiat_konsensusu(tmp_path, rola="reviewer")
    dodaj_werdykt(s, "analiza", Z_ODMOWA)
    agent = AtrapaRecenzentow({}, teksty={a: APPROVE for a in ("a1", "a2", "a3")}, **opcje)
    return s, agent


def statusy_wariantow(agent) -> dict[str, str]:
    return {a: w.status for a, w in agent.wyniki.items()}


A1_A2_ZDANE_A3_NIE = {"a1": "zakonczony", "a2": "zakonczony", "a3": "nieudany"}


async def test_recenzent_ktory_zapisal_plik_oblewa_run_mimo_spelnionego_konsensusu(tmp_path, baza):
    s, agent = swiat_recenzentow(tmp_path, pisze={"a3": ZAPIS_A3})

    zdarzenia = await uruchom_w_kokpicie(s, agent, baza)

    assert statusy_wariantow(agent) == A1_A2_ZDANE_A3_NIE
    assert "reviewer_readonly" in agent.wyniki["a3"].powod
    assert (s.root / baza.run_id / "worktree" / ZAPIS_A3).is_file()
    assert await status_runu(baza.run_id) == RunStatus.failed
    assert "kroki_z_konsensusem" not in zdarzenia[-1]


async def test_recenzent_ktory_zapisal_plik_i_zakonczyl_sie_bledem_oblewa_run(tmp_path, baza):
    s, agent = swiat_recenzentow(tmp_path, pisze={"a3": ZAPIS_A3}, kody={"a3": 1})

    zdarzenia = await uruchom_w_kokpicie(s, agent, baza)

    assert statusy_wariantow(agent) == A1_A2_ZDANE_A3_NIE
    assert (s.root / baza.run_id / "worktree" / ZAPIS_A3).is_file()
    assert await status_runu(baza.run_id) == RunStatus.failed
    assert "kroki_z_konsensusem" not in zdarzenia[-1]


async def test_recenzent_ktorego_zapisow_nie_da_sie_sprawdzic_oblewa_run(
    tmp_path, baza, monkeypatch,
):
    s, agent = swiat_recenzentow(tmp_path)
    prawdziwa = walidacja.migawka

    def migawka_po(*argumenty, **opcje):
        # `runner.krok` ma wlasna referencje do migawki "przed"; ta sluzy tylko sprawdzeniu "po"
        if agent.a1_i_a2_skonczone.is_set():
            raise OSError("dysk niedostepny")
        return prawdziwa(*argumenty, **opcje)

    monkeypatch.setattr(walidacja, "migawka", migawka_po)

    zdarzenia = await uruchom_w_kokpicie(s, agent, baza)

    assert statusy_wariantow(agent) == A1_A2_ZDANE_A3_NIE
    assert "nie można sprawdzić niezmiennika reviewer_readonly" in agent.wyniki["a3"].powod
    assert await status_runu(baza.run_id) == RunStatus.failed
    assert "kroki_z_konsensusem" not in zdarzenia[-1]


async def test_recenzent_ktorego_sprawdzenie_zapisow_urwal_brak_pamieci_oblewa_run(
    tmp_path, baza, monkeypatch,
):
    s, agent = swiat_recenzentow(tmp_path)
    prawdziwa = walidacja.migawka

    def migawka_po(*argumenty, **opcje):
        # jak wyzej: tylko sprawdzenie "po" wariantu a3
        if agent.a1_i_a2_skonczone.is_set():
            raise MemoryError
        return prawdziwa(*argumenty, **opcje)

    monkeypatch.setattr(walidacja, "migawka", migawka_po)

    zdarzenia = await uruchom_w_kokpicie(s, agent, baza)

    # najpierw skutek w danych: wyjatek uciekajacy z kroku nie zostawia `agent.wyniki["a3"]`
    assert await status_runu(baza.run_id) == RunStatus.failed
    assert "kroki_z_konsensusem" not in zdarzenia[-1]
    assert statusy_wariantow(agent) == A1_A2_ZDANE_A3_NIE
    assert "nie można sprawdzić niezmiennika reviewer_readonly" in agent.wyniki["a3"].powod


@dataclass
class AtrapaZapisujacaTylkoWPierwszejProbie(AtrapaRecenzentow):
    async def __call__(self, spec, *argumenty, **opcje):
        if spec.agent_id in self.pisze and any(a == spec.agent_id for _, a, _ in self.wywolania):
            self.pisze = {}
        return await super().__call__(spec, *argumenty, **opcje)


async def test_zapis_recenzenta_nie_jest_zmywany_ponowieniem_kroku_autora(tmp_path, baza):
    s = swiat(
        tmp_path,
        [K("pisanie"),
         K("analiza", ("pisanie",),
           extra=", fanout: 3, consensus: 2, on_fail: {retry: pisanie, max: 1}")],
        opcje_skilli={"pisanie": {"produces": ["plan.md"]},
                      "analiza": {"role": "reviewer", "produces": ["recenzja.md"]}})
    dodaj_werdykt(s, "analiza", Z_ODMOWA)
    agent = AtrapaZapisujacaTylkoWPierwszejProbie(
        {}, teksty={a: APPROVE for a in ("a1", "a2", "a3")}, pisze={"a3": ZAPIS_A3})

    zdarzenia = await uruchom_w_kokpicie(s, agent, baza)

    assert (s.root / baza.run_id / "worktree" / ZAPIS_A3).is_file()
    assert await status_runu(baza.run_id) == RunStatus.failed
    assert {z["attempt"] for z in zdarzenia_kroku(zdarzenia, "step_started")} == {1}
    assert zdarzenia[-1]["kind"] == "run_finished"
    assert "kroki_z_konsensusem" not in zdarzenia[-1]


async def test_zapis_jedynego_recenzenta_nie_jest_zmywany_ponowieniem_kroku_autora(tmp_path, baza):
    s = swiat(
        tmp_path,
        [K("pisanie"),
         K("analiza", ("pisanie",), extra=", on_fail: {retry: pisanie, max: 1}")],
        opcje_skilli={"pisanie": {"produces": ["plan.md"]},
                      "analiza": {"role": "reviewer", "produces": ["recenzja.md"]}})
    # bez fanoutu agent_id to id kroku
    agent = AtrapaZapisujacaTylkoWPierwszejProbie({}, pisze={"analiza": ZAPIS_A3})

    zdarzenia = await uruchom_w_kokpicie(s, agent, baza)

    assert (s.root / baza.run_id / "worktree" / ZAPIS_A3).is_file()
    assert "reviewer_readonly" in teksty_porazek(zdarzenia)["analiza"]
    assert await status_runu(baza.run_id) == RunStatus.failed
    assert {z["attempt"] for z in zdarzenia if z["kind"] == "step_started"} == {1}
    assert zdarzenia[-1]["kind"] == "run_finished"


@dataclass
class AtrapaNiezgodnaWDrugiejProbie(AtrapaZWerdyktami):
    async def __call__(self, spec, *argumenty, **opcje):
        if any((k, a) == (spec.step_id, spec.agent_id) for k, a, _ in self.wywolania):
            self.werdykty = {"a1": APPROVE, "a2": REJECT, "a3": REJECT}
        return await super().__call__(spec, *argumenty, **opcje)


async def test_konsensus_cofniety_przez_ponowienie_i_niespelniony_w_drugiej_probie_oblewa_run(
    tmp_path, baza,
):
    s = swiat(
        tmp_path,
        [K("analiza", extra=", fanout: 3, consensus: 2"),
         K("scal", ("analiza",), extra=", on_fail: {retry: analiza, max: 1}")],
        opcje_skilli={"analiza": {"produces": ["plan.md"]}, "scal": {"produces": ["scal.md"]}})
    dodaj_werdykt(s, "analiza", Z_ODMOWA)
    agent = AtrapaNiezgodnaWDrugiejProbie(
        {"a1": APPROVE, "a2": APPROVE, "a3": APPROVE}, kody={"scal": 1})

    zdarzenia = await uruchom_w_kokpicie(s, agent, baza)

    assert {(z["kind"], z["attempt"]) for z in zdarzenia
            if z["step_id"] == "analiza" and z["kind"] in ("step_finished", "step_failed")
            } >= {("step_finished", 1), ("step_failed", 2)}
    assert zdarzenia[-1]["kind"] == "run_finished"
    assert "kroki_z_konsensusem" not in zdarzenia[-1]
    assert await status_runu(baza.run_id) == RunStatus.failed


async def test_recenzent_ktory_zapisal_plik_i_nie_oddal_wyniku_oblewa_run(tmp_path, baza):
    s, agent = swiat_recenzentow(tmp_path, pisze={"a3": ZAPIS_A3}, bez_result={"a3"})

    zdarzenia = await uruchom_w_kokpicie(s, agent, baza)

    assert statusy_wariantow(agent) == A1_A2_ZDANE_A3_NIE
    assert "brak zdarzenia result" in agent.wyniki["a3"].powod
    assert (s.root / baza.run_id / "worktree" / ZAPIS_A3).is_file()
    assert await status_runu(baza.run_id) == RunStatus.failed
    assert "kroki_z_konsensusem" not in zdarzenia[-1]


@dataclass
class AtrapaZZerwanymOdczytemA3(AtrapaRecenzentow):
    """Odbior pierwszej linii wyjscia a3 rzuca; agent zapisal plik przed jej wypisaniem."""

    zerwane: list[str] = field(default_factory=list)

    async def __call__(self, spec, polecenie, katalog, emit, **opcje):
        async def emit_a3(zdarzenie: dict) -> None:
            if zdarzenie["kind"] == "output":
                self.zerwane.append(zdarzenie["text"])
                raise RuntimeError("odbiorca zdarzen padl")
            await emit(zdarzenie)

        return await super().__call__(
            spec, polecenie, katalog, emit_a3 if spec.agent_id == "a3" else emit, **opcje)


async def test_recenzent_ktory_zapisal_plik_a_odczyt_jego_wyjscia_padl_oblewa_run(tmp_path, baza):
    s = swiat_konsensusu(tmp_path, rola="reviewer")
    dodaj_werdykt(s, "analiza", Z_ODMOWA)
    agent = AtrapaZZerwanymOdczytemA3(
        {}, teksty={a: APPROVE for a in ("a1", "a2", "a3")}, pisze={"a3": ZAPIS_A3})

    zdarzenia = await uruchom_w_kokpicie(s, agent, baza)

    assert agent.zerwane == [APPROVE]
    assert (s.root / baza.run_id / "worktree" / ZAPIS_A3).is_file()
    assert await status_runu(baza.run_id) == RunStatus.failed
    assert "kroki_z_konsensusem" not in zdarzenia[-1]


async def test_recenzent_ktory_dodal_dowiazanie_o_nieczytelnej_nazwie_celu_oblewa_run(
    tmp_path, baza,
):
    s, agent = swiat_recenzentow(tmp_path, dowiazuje={"a3": "dowiazanie"})

    zdarzenia = await uruchom_w_kokpicie(s, agent, baza)

    assert statusy_wariantow(agent) == A1_A2_ZDANE_A3_NIE
    assert "nie można sprawdzić niezmiennika reviewer_readonly" in agent.wyniki["a3"].powod
    assert (s.root / baza.run_id / "worktree" / "dowiazanie").is_symlink()
    assert await status_runu(baza.run_id) == RunStatus.failed
    assert "kroki_z_konsensusem" not in zdarzenia[-1]


async def uruchom_recenzenta(tmp_path, polecenie: list[str], *, wyjscia=(), emit=None):
    """`wykonaj_krok` roli bez zapisu w `tmp_path/repo`, z katalogiem runu poza nim."""
    (tmp_path / "repo").mkdir(exist_ok=True)

    async def pomin(zdarzenie: dict) -> None:
        pass

    return await asyncio.wait_for(wykonaj_krok(
        spec_kroku(Rola.reviewer, list(wyjscia)), polecenie, tmp_path / "repo", emit or pomin,
        katalog_runu=tmp_path / "run"), LIMIT_S)


def skrypt(kod: str) -> list[str]:
    return [sys.executable, "-I", "-c", kod]


ZAPISUJE_PLIK = "open('zapis.txt', 'w').write('x')"


async def test_dowiazanie_o_nieczytelnej_nazwie_celu_przed_startem_konczy_krok_porazka_migawki(
    tmp_path,
):
    (tmp_path / "repo").mkdir()
    os.symlink(b"\xff", os.fsencode(tmp_path / "repo" / "dowiazanie"))

    wynik = await uruchom_recenzenta(tmp_path, skrypt(ZAPISUJE_PLIK))

    assert wynik.status == "nieudany"
    assert wynik.powod.startswith("nie można wykonać migawki katalogu: ")
    assert "Traceback" not in wynik.powod
    assert not (tmp_path / "repo" / "zapis.txt").exists()


async def test_krok_ktorego_agent_nie_wystartowal_a_zapisow_nie_da_sie_sprawdzic_jest_oznaczony(
    tmp_path, monkeypatch,
):
    def migawka_po(*argumenty, **opcje):
        # tylko sprawdzenie "po": migawke "przed" `runner.krok` trzyma we wlasnej referencji
        raise OSError("dysk niedostepny")

    monkeypatch.setattr(walidacja, "migawka", migawka_po)

    wynik = await uruchom_recenzenta(tmp_path, ["/nie/ma/takiego/polecenia"])

    assert wynik.powod.startswith("nie można uruchomić polecenia: ")
    assert wynik.naruszenie_readonly is True


async def test_recenzent_ktory_zapisal_plik_i_nie_oddal_artefaktu_jest_oznaczony(tmp_path):
    wynik = await uruchom_recenzenta(tmp_path, skrypt(ZAPISUJE_PLIK), wyjscia=["plan.md"])

    assert (tmp_path / "repo" / "zapis.txt").is_file()
    assert "pusty wynik agenta, brak artefaktu plan.md" in wynik.powod
    assert wynik.naruszenie_readonly is True


async def test_awaria_zapisu_zdarzen_przerywa_krok_takze_gdy_recenzent_zapisal_plik(tmp_path):
    async def emit(zdarzenie: dict) -> None:
        raise BladBufora("zapis bufora: brak uprawnien")

    # zapis przed pierwsza linia wyjscia: w chwili awarii naruszenie juz jest
    with pytest.raises(BladBufora):
        await uruchom_recenzenta(
            tmp_path, skrypt(ZAPISUJE_PLIK + "; print('linia', flush=True)"), emit=emit)

    assert (tmp_path / "repo" / "zapis.txt").is_file()


# --- HAR-320 rework 3: ponowienie innego kroku nie zmywa zapisu recenzenta ------------------------


@dataclass
class AtrapaPetli(AtrapaZWerdyktami):
    """Recenzent "R" zapisuje plik tylko w drugiej probie, s1 i s2 koncza sie bledem tylko
    w pierwszej. `bramy[(krok, proba)]` wstrzymuje agenta PRZED jego migawka i procesem, az `emit`
    zobaczy zdarzenie wskazane w `zwalnia`."""

    zwalnia: dict = field(default_factory=dict)          # (kind, step_id) -> klucze bram
    bramy: dict = field(default_factory=dict)            # (step_id, proba) -> asyncio.Event
    zdarzenia: list = field(default_factory=list)

    def proba(self, krok: str) -> int:
        return sum(1 for k, _, _ in self.wywolania if k == krok)

    async def emit(self, zdarzenie: dict) -> None:
        self.zdarzenia.append(zdarzenie)
        for klucz in self.zwalnia.get((zdarzenie["kind"], zdarzenie["step_id"]), ()):
            self.bramy[klucz].set()

    async def __call__(self, spec, *argumenty, **opcje):
        proba = self.proba(spec.step_id) + 1
        brama = self.bramy.get((spec.step_id, proba))
        if brama is not None:
            await asyncio.wait_for(brama.wait(), LIMIT_S / 2)
        self.kody = {spec.agent_id: int(spec.step_id in ("s1", "s2") and proba == 1)}
        self.pisze = {"R": ZAPIS_A3} if (spec.step_id, proba) == ("R", 2) else {}
        return await super().__call__(spec, *argumenty, **opcje)


def petla(atrapa=AtrapaPetli, *, bramy=(), zwalnia=None, **opcje):
    return atrapa(
        {}, bramy={klucz: asyncio.Event() for klucz in bramy}, zwalnia=zwalnia or {}, **opcje)


PONOW_PISANIE = ", on_fail: {retry: pisanie, max: 1}"


def swiat_petli(tmp_path, *, bramka: bool = False, krok_o_nazwie_walidacja: bool = False):
    """pisanie -> R (reviewer) -> s1 i s2; z `bramka` dochodzi pisanie -> g, ktory czeka na
    czlowieka i nie zalezy od R (potomka nieudanego R silnik pomija, wiec po wznowieniu
    nie ruszylby)."""
    kroki = [K("pisanie"), K("R", ("pisanie",)), K("s1", ("R",), extra=PONOW_PISANIE),
             K("s2", ("R",), extra=PONOW_PISANIE)]
    if bramka:
        kroki.append(K("g", ("pisanie",), extra=", approval: true"))
    if krok_o_nazwie_walidacja:
        # przed "pisanie": konczy sie raz, zanim ruszy recenzent, i ponowienie go nie cofa
        kroki[0] = K("pisanie", ("walidacja",))
        kroki.insert(0, K("walidacja", extra=", fanout: 3, consensus: 2"))
    opcje = {k.id: {"produces": [f"{k.id}.md"]} for k in kroki}
    opcje["R"] = {"role": "reviewer", "produces": ["recenzja.md"]}
    return swiat(tmp_path, kroki, opcje_skilli=opcje)


async def uruchom_petle(s, agent, baza) -> list[dict]:
    await uruchom(
        s, agent, polecenie={**s.polecenie, "run_id": baza.run_id}, emit=agent.emit, limit=LIMIT_S)
    return list(agent.zdarzenia)


def porazki(zdarzenia: list[dict], krok: str) -> list[str]:
    return [z["text"] for z in zdarzenia if z["kind"] == "step_failed" and z["step_id"] == krok]


def naruszenie_widoczne(s, baza, zdarzenia: list[dict]) -> None:
    """Warunek wstepny: recenzent naprawde zapisal plik i zostal za to oblany."""
    assert (s.root / baza.run_id / "worktree" / ZAPIS_A3).is_file()
    assert "reviewer_readonly" in porazki(zdarzenia, "R")[0]


async def test_ponowienie_wywolane_innym_krokiem_nie_zmywa_zapisu_recenzenta(tmp_path, baza):
    s = swiat_petli(tmp_path)
    # s2 z pierwszej proby biegnie przez caly czas i pada dopiero po porazce recenzenta
    agent = petla(bramy=[("s2", 1)], zwalnia={("step_failed", "R"): [("s2", 1)]})

    zdarzenia = await uruchom_petle(s, agent, baza)
    await wyslij_do_kokpitu(baza, zdarzenia)

    naruszenie_widoczne(s, baza, zdarzenia)
    assert porazki(zdarzenia, "s2")
    assert await status_runu(baza.run_id) == RunStatus.failed
    assert [z["attempt"] for z in zdarzenia
            if z["kind"] == "step_started" and z["step_id"] == "R"] == [1, 2]
    assert zdarzenia[-1]["kind"] == "run_finished"


# recenzent: zapisuje plik, daje o tym znac linia wyjscia i czeka (z limitem) na zwolnienie
KOD_RECENZENTA_W_TOKU = r"""
import json, sys, time
from pathlib import Path

Path(sys.argv[1]).write_text("zapis R\n")

def linia(zdarzenie):
    print(json.dumps(zdarzenie), flush=True)

linia({"type": "assistant", "message": {"content": [{"type": "text", "text": "zapisane"}]}})
koniec = time.monotonic() + float(sys.argv[3])
while not Path(sys.argv[2]).exists() and time.monotonic() < koniec:
    time.sleep(0.02)
linia({"type": "result", "subtype": "success", "is_error": False, "result": "recenzja"})
"""


@dataclass
class AtrapaNakladajacychSieProb(AtrapaPetli):
    """Druga proba recenzenta zapisuje plik i trwa, az ruszy trzecia; trzecia czeka na jej
    porazke. Gdy silnik trzeciej nie uruchomi, druga konczy sie po limicie."""

    sygnal: Path | None = None

    async def emit(self, zdarzenie: dict) -> None:
        await super().emit(zdarzenie)
        if (zdarzenie["kind"], zdarzenie["step_id"]) == ("output", "R") and self.proba("R") == 2:
            self.bramy[("s2", 1)].set()

    async def __call__(self, spec, polecenie, katalog, emit, *, katalog_runu=None, **opcje):
        proba = self.proba(spec.step_id) + 1
        if (spec.step_id, proba) == ("R", 2):
            self.wywolania.append((spec.step_id, spec.agent_id, list(spec.wejscia)))
            argv = [sys.executable, "-I", "-c", KOD_RECENZENTA_W_TOKU, ZAPIS_A3,
                    str(self.sygnal), "10"]
            return await wykonaj_krok(
                spec, argv, katalog, emit, katalog_runu=katalog_runu, **opcje)
        if (spec.step_id, proba) == ("R", 3):
            self.sygnal.touch()
        return await super().__call__(
            spec, polecenie, katalog, emit, katalog_runu=katalog_runu, **opcje)


def petla_nakladajacych_sie_prob(tmp_path):
    """s1 cofa recenzenta do drugiej proby; s2 pada, gdy ta juz zapisala plik i jeszcze biegnie.
    Zdarzenie porazki drugiej proby niesie numer ostatniego startu (3), wiec brama nie patrzy
    na `attempt`."""
    return petla(
        AtrapaNakladajacychSieProb, bramy=[("s2", 1), ("R", 3)],
        zwalnia={("step_failed", "R"): [("R", 3)]}, sygnal=tmp_path / "ruszyla_trzecia_proba")


async def test_zapis_recenzenta_cofnietego_w_trakcie_pracy_nie_jest_zmywany_kolejna_proba(
    tmp_path, baza,
):
    s = swiat_petli(tmp_path)
    agent = petla_nakladajacych_sie_prob(tmp_path)

    zdarzenia = await uruchom_petle(s, agent, baza)
    await wyslij_do_kokpitu(baza, zdarzenia)

    naruszenie_widoczne(s, baza, zdarzenia)
    assert porazki(zdarzenia, "s2")
    assert await status_runu(baza.run_id) == RunStatus.failed
    assert zdarzenia[-1]["kind"] == "run_finished"


async def test_zapis_recenzenta_oblewa_run_mimo_zdanego_konsensusu_kroku_o_nazwie_walidacja(
    tmp_path, baza,
):
    s = swiat_petli(tmp_path, krok_o_nazwie_walidacja=True)
    agent = petla_nakladajacych_sie_prob(tmp_path)
    agent.werdykty = {a: "TAK" for a in ("a1", "a2", "a3")}      # warianty kroku "walidacja"

    zdarzenia = await uruchom_petle(s, agent, baza)
    await wyslij_do_kokpitu(baza, zdarzenia)

    naruszenie_widoczne(s, baza, zdarzenia)
    (porazka_silnika,) = porazki(zdarzenia, "walidacja")         # zaden wariant nie padl
    assert "reviewer_readonly" in porazka_silnika
    assert zdarzenia[-1]["kroki_z_konsensusem"] == ["walidacja"]
    assert await status_runu(baza.run_id) == RunStatus.failed


async def test_zapis_recenzenta_sprzed_bramki_oblewa_run_takze_po_wznowieniu_z_checkpointu(
    tmp_path, baza,
):
    s = swiat_petli(tmp_path, bramka=True)
    agent = petla_nakladajacych_sie_prob(tmp_path)
    przed = await uruchom_petle(s, agent, baza)
    naruszenie_widoczne(s, baza, przed)
    assert (przed[-1]["kind"], przed[-1]["step_id"]) == ("step_waiting", "g")
    checkpoint = json.loads((s.root / baza.run_id / "checkpoint.json").read_text())

    po = await wznow(s, agent, baza.run_id, "g")
    await wyslij_do_kokpitu(baza, przed + po)

    assert await status_runu(baza.run_id) == RunStatus.failed
    assert po[-1]["kind"] == "run_finished"
    # znacznik przezywa zatrzymanie na bramce na dysku, nie tylko w pamieci silnika
    assert checkpoint.get("naruszenie_readonly") == "R"


async def test_odrzucenie_bramki_po_zapisie_recenzenta_mowi_o_naruszeniu_przed_koncem_runu(
    tmp_path, baza,
):
    s = swiat_petli(tmp_path, bramka=True)
    agent = petla_nakladajacych_sie_prob(tmp_path)
    przed = await uruchom_petle(s, agent, baza)
    naruszenie_widoczne(s, baza, przed)
    assert (przed[-1]["kind"], przed[-1]["step_id"]) == ("step_waiting", "g")

    po = await wznow(s, agent, baza.run_id, "g", "reject")
    await wyslij_do_kokpitu(baza, przed + po)

    assert rodzaje(po) == ["step_failed", "run_finished"]
    assert "reviewer_readonly" in po[0]["text"]
    assert await status_runu(baza.run_id) == RunStatus.failed


def checkpoint_na_dysku(tmp_path: Path, **pola) -> Path:
    (tmp_path / "checkpoint.json").write_text(json.dumps({
        "run_id": "r", "repozytorium": "repo", "workflow": "w", "base_commit": "abc",
        "worktree": "wt", "kroki": {}, "waiting_on": None, **pola}))
    return tmp_path


def test_checkpoint_sprzed_znacznika_naruszenia_wczytuje_sie_bez_naruszenia(tmp_path):
    from runner.checkpoint import wczytaj_checkpoint

    assert wczytaj_checkpoint(checkpoint_na_dysku(tmp_path)).naruszenie_readonly is None


@pytest.mark.parametrize("wartosc", [1, True, ["R"], {"R": 1}])
def test_checkpoint_ze_znacznikiem_naruszenia_innym_niz_id_kroku_jest_odrzucony(tmp_path, wartosc):
    from runner.checkpoint import BladCheckpointu, wczytaj_checkpoint

    with pytest.raises(BladCheckpointu, match="naruszenie_readonly"):
        wczytaj_checkpoint(checkpoint_na_dysku(tmp_path, naruszenie_readonly=wartosc))
