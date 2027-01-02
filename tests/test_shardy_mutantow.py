"""Pelny przebieg mutmuta w shardach po mutantach (`tools/shardy_mutantow.py`).

Jeden job `mutation-main` przekroczyl 240 min przy 14799/15011 mutantow (run 45061686542). Shard dostaje
co N-ty mutant (podzial: test_statystyki_mutmuta.py), a job zapadki skleja wyniki. Sprawdzamy: wyniki shardu
to tylko jego mutanty i tylko sprawdzone; sklejenie odrzuca brak i powtorzenie.
"""
import sys
from pathlib import Path

import pytest

from procesy import uruchom_i_zbierz

KORZEN = Path(__file__).resolve().parents[1]
SKRYPT = KORZEN / "tools" / "shardy_mutantow.py"
sys.path.insert(0, str(KORZEN / "tools"))


@pytest.fixture
def sh():
    import shardy_mutantow

    return shardy_mutantow


def _uruchom(*argumenty: str):
    return uruchom_i_zbierz([sys.executable, str(SKRYPT), *argumenty], cwd=KORZEN, timeout=120, capture_output=True, text=True)


# --- wyniki shardu -------------------------------------------------------------------------------

RAPORT = """    cockpit.services.runs.x_a__mutmut_1: killed
    cockpit.services.runs.x_a__mutmut_2: survived
    cockpit.services.runs.xǁKlasaǁm__mutmut_2: survived
    cockpit.services.inne.x_b__mutmut_1: not checked
"""


def test_wyniki_shardu_to_tylko_jego_mutanty_takze_z_tej_samej_funkcji(sh):
    assert sh.wyniki_shardu(RAPORT, ["cockpit.services.runs.x_a__mutmut_2", "cockpit.services.runs.xǁKlasaǁm__mutmut_2"]) == [
        "cockpit.services.runs.x_a__mutmut_2: survived",
        "cockpit.services.runs.xǁKlasaǁm__mutmut_2: survived",
    ]


@pytest.mark.parametrize("mutant", ["cockpit.services.inne.x_b__mutmut_1", "cockpit.services.inne.x_nieobecny__mutmut_1"])
def test_mutant_shardu_niesprawdzony_albo_nieobecny_w_raporcie_to_brak_dowodu(sh, mutant):
    with pytest.raises(sh.BladDowodu, match=f"mutant shardu {mutant} nie zostal sprawdzony"):
        sh.wyniki_shardu(RAPORT, ["cockpit.services.runs.x_a__mutmut_1", mutant])


def test_shard_bez_mutantow_to_brak_dowodu(sh):
    with pytest.raises(sh.BladDowodu, match="shard nie dostal zadnego mutanta"):
        sh.wyniki_shardu(RAPORT, [])


# --- sklejenie -----------------------------------------------------------------------------------


def _zapisz(katalog: Path, tresci: dict[int, str]) -> Path:
    katalog.mkdir()
    for indeks, tresc in tresci.items():
        (katalog / f"shard-{indeks}.txt").write_text(tresc, encoding="utf-8")
    return katalog


def test_sklejenie_daje_mutanty_wszystkich_shardow_po_kolei(sh, tmp_path):
    katalog = _zapisz(tmp_path / "w", {0: "a.x_f__mutmut_1: killed\n", 1: "b.x_g__mutmut_1: survived\n"})

    assert sh.scal(katalog, 2) == ["a.x_f__mutmut_1: killed", "b.x_g__mutmut_1: survived"]


def test_brak_pliku_shardu_to_brak_dowodu(sh, tmp_path):
    katalog = _zapisz(tmp_path / "w", {0: "a.x_f__mutmut_1: killed\n"})

    with pytest.raises(sh.BladDowodu, match="brak wynikow shardu 1"):
        sh.scal(katalog, 2)


def test_pusty_plik_shardu_to_brak_dowodu(sh, tmp_path):
    katalog = _zapisz(tmp_path / "w", {0: "a.x_f__mutmut_1: killed\n", 1: "\n"})

    with pytest.raises(sh.BladDowodu, match="pusty wynik shardu 1"):
        sh.scal(katalog, 2)


def test_mutant_w_dwoch_shardach_to_brak_dowodu(sh, tmp_path):
    katalog = _zapisz(tmp_path / "w", {0: "a.x_f__mutmut_1: killed\n", 1: "a.x_f__mutmut_1: survived\n"})

    with pytest.raises(sh.BladDowodu, match="mutant a.x_f__mutmut_1 w shardach 0 i 1"):
        sh.scal(katalog, 2)


# --- CLI -----------------------------------------------------------------------------------------


def test_cli_wyniki_czyta_przydzial_zapisany_przez_mutmut_run(tmp_path):
    (tmp_path / "p.json").write_text('{"wszystkie": [], "shard": ["cockpit.services.runs.x_a__mutmut_1"]}', encoding="utf-8")
    (tmp_path / "r.txt").write_text(RAPORT, encoding="utf-8")

    wynik = _uruchom("wyniki", "--przydzial", str(tmp_path / "p.json"), "--raport", str(tmp_path / "r.txt"))

    assert wynik.returncode == 0, wynik.stderr
    assert wynik.stdout == "cockpit.services.runs.x_a__mutmut_1: killed\n"


@pytest.mark.parametrize(
    ("przydzial", "raport", "komunikat"),
    [
        ('{"shard": ["a"]}', None, "nie da sie odczytac pliku"),
        (None, RAPORT, "nie da sie odczytac pliku"),
        ("nie json", RAPORT, "zly przydzial mutantow"),
        ("{}", RAPORT, "zly przydzial mutantow"),
    ],
)
def test_cli_wyniki_bez_czytelnego_przydzialu_albo_raportu_to_kod_2(tmp_path, przydzial, raport, komunikat):
    for nazwa, tresc in (("p.json", przydzial), ("r.txt", raport)):
        if tresc is not None:
            (tmp_path / nazwa).write_text(tresc, encoding="utf-8")

    wynik = _uruchom("wyniki", "--przydzial", str(tmp_path / "p.json"), "--raport", str(tmp_path / "r.txt"))

    assert wynik.returncode == 2
    assert komunikat in wynik.stderr


def test_cli_scal_wypisuje_sklejone_wyniki_a_brak_shardu_to_kod_2(tmp_path):
    katalog = _zapisz(tmp_path / "w", {0: "a.x_f__mutmut_1: killed\n", 1: "b.x_g__mutmut_1: killed\n"})

    dobry = _uruchom("scal", "--liczba", "2", "--katalog", str(katalog))
    zly = _uruchom("scal", "--liczba", "3", "--katalog", str(katalog))

    assert dobry.returncode == 0, dobry.stderr
    assert dobry.stdout == "a.x_f__mutmut_1: killed\nb.x_g__mutmut_1: killed\n"
    assert zly.returncode == 2
    assert "brak wynikow shardu 2" in zly.stderr


def test_sklejenie_z_zerowa_liczba_shardow_to_blad(sh, tmp_path):
    with pytest.raises(sh.BladNarzedzia, match="liczba shardow musi byc co najmniej 1"):
        sh.scal(_zapisz(tmp_path / "w", {}), 0)


MUTANT = "cockpit.services.runs.x_a__mutmut_1"


def _wyniki_z_przydzialem(tmp_path: Path, przydzial: bytes):
    (tmp_path / "p.json").write_bytes(przydzial)
    (tmp_path / "r.txt").write_text(RAPORT, encoding="utf-8")
    return _uruchom("wyniki", "--przydzial", str(tmp_path / "p.json"), "--raport", str(tmp_path / "r.txt"))


@pytest.mark.parametrize(
    "przydzial",
    [
        b'{"shard": 5}',
        b'{"shard": [["a"]]}',
        # klucz to prawdziwy mutant z raportu: bez kontroli typu slownik udaje liste i jest zielono
        f'{{"shard": {{"{MUTANT}": 0}}}}'.encode(),
        b"[]",
        b"[" * 100_000 + b"]" * 100_000,
    ],
    ids=["liczba", "lista_w_liscie", "slownik", "nie_obiekt", "zbyt_glebokie_zagniezdzenie"],
)
def test_przydzial_o_zlym_ksztalcie_to_czytelny_blad_i_kod_2(tmp_path, przydzial):
    wynik = _wyniki_z_przydzialem(tmp_path, przydzial)

    assert wynik.returncode == 2, wynik.stderr[-2000:]
    assert wynik.stderr.startswith("blad: "), wynik.stderr[-2000:]
    assert "zly przydzial mutantow" in wynik.stderr


def test_przydzial_spoza_utf8_to_czytelny_blad_i_kod_2(tmp_path):
    wynik = _wyniki_z_przydzialem(tmp_path, b"\xff\xfe")

    assert wynik.returncode == 2, wynik.stderr[-2000:]
    assert wynik.stderr.startswith("blad: "), wynik.stderr[-2000:]
    assert "nie da sie odczytac pliku" in wynik.stderr


def test_wynik_shardu_spoza_utf8_przy_sklejaniu_to_czytelny_blad_i_kod_2(tmp_path):
    katalog = _zapisz(tmp_path / "w", {})
    (katalog / "shard-0.txt").write_bytes(b"\xff\xfe")

    wynik = _uruchom("scal", "--liczba", "1", "--katalog", str(katalog))

    assert wynik.returncode == 2, wynik.stderr[-2000:]
    assert wynik.stderr.startswith("blad: "), wynik.stderr[-2000:]
    assert "shard-0.txt" in wynik.stderr
