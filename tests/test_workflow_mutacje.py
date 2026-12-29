"""Mutacje w CI (.github/workflows/mutation.yml): co swieci na czerwono, a co jest tylko trendem (HAR-132, HAR-149).

Mutacje uruchamia czlowiek raz na sprint (decyzja z 2026-12-29); na pull_request i po scaleniu nie biegna.
Shardy licza statystyki i mutanty, a `mutation-main` skleja raport i liczy zapadke.

Czytamy prawdziwy workflow, wyciagamy skrypt kroku decydujacego i uruchamiamy go powloka tak jak GitHub
Actions, na kopii baseline w tmp_path. Prawdziwe `mutmut` i `git` zastepuja atrapy na PATH; skutek czytamy
z kodu wyjscia kroku, podsumowania zadania, pliku baseline i dziennika wywolan atrapy mutmut.
Zmienne kroku (BASE_REF, GH_TOKEN, RUN_ID, REPO) test czyta z jego `env` w YAML i podstawia za wyrazenia GitHub Actions.
"""
import json
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from procesy import uruchom_proces_sync, zakoncz_proces_sync

KORZEN = Path(__file__).resolve().parents[1]
WORKFLOW = KORZEN / ".github" / "workflows" / "mutation.yml"

ZADANIE_MAIN = "mutation-main"
ZADANIE_MAIN_SHARD = "mutation-main-shard"
KROK_MAIN = "pelny przebieg mutacyjny i zapadka"
KROK_POPRZEDNI = "poprzedni zielony wynik mutation-main"

# Prawdziwy baseline repozytorium: testy wyprowadzaja z niego "lepszy" i "gorszy" wynik, wiec nowy pomiar
# nie lamie testow. Lepszy = 100% zabitych (dziala dla kazdego baseline < 100), gorszy = 1 zabity na 10.
BASELINE_SCORE = json.loads((KORZEN / "cicd" / "mutation-baseline.json").read_text(encoding="utf-8"))["score"]
WYNIK_LEPSZY = 100.0
GALAZ_DOCELOWA = "main"
SHA_SCALENIA = "merge9999"
TOKEN_GITHUB = "token-testowy"
ID_BIEZACEGO_RUNU = "5000"
REPOZYTORIUM = "wlasciciel/repozytorium-testowe"
# Poprzedni zielony wynik mutation-main w testach kroku zapadki: mniejszy od kazdego "lepszego" wyniku.
POPRZEDNI_SCORE = 50.0
# Wartosci, ktore GitHub Actions wstawia za wyrazenia w `env` kroku.
WYRAZENIA = {
    "${{ github.base_ref }}": GALAZ_DOCELOWA,
    "${{ github.sha }}": SHA_SCALENIA,
    # HAR-233: krok `poprzedni zielony wynik mutation-main` pobiera artefakt przez `gh`.
    "${{ github.token }}": TOKEN_GITHUB,
    "${{ github.run_id }}": ID_BIEZACEGO_RUNU,
    "${{ github.repository }}": REPOZYTORIUM,
    # Wyjscie `adres` kroku `id: postgres` (HAR-156): tak GitHub podstawia je w kroku `mutanty ręczne`.
    "${{ steps.postgres.outputs.adres }}": "postgresql+asyncpg://cockpit:cockpit@localhost:5432/cockpit_test",
    # HAR-255: shard statystyk (indeks z macierzy i liczba shardow) oraz wyniki jobow, od ktorych zalezy `mutation`.
    "${{ matrix.shard }}": "2",
    "${{ strategy.job-total }}": "4",
    "${{ join(needs.*.result, ' ') }}": "success",
}
# Wyjatek od zakazu ukrywania bledu: skladany, zeby ten plik nie zawieral literalnego wzorca.
UKRYCIE_BLEDU = re.compile(r"\|\|\s*" + "tr" + "ue")

# Atrapa zapisuje kazde wywolanie (argumenty) do dziennika; kod wyjscia i raport bierze ze srodowiska.
ATRAPA_MUTMUT = """#!/bin/sh
echo "$*" >> "$ATRAPA_LOG_MUTMUT"
case "$1" in
  run)
    mkdir -p mutants
    echo "$ATRAPA_WYJSCIE_RUN"
    exit "$ATRAPA_KOD_RUN"
    ;;
  results)
    cat "$ATRAPA_RAPORT"
    ;;
esac
"""
ATRAPA_GIT = "#!/bin/sh\nexit 0\n"
# Atrapa tools/mutanty_zmian.py (HAR-139): zapisuje argv, wypisuje to, co kaze srodowisko, i konczy zadanym kodem.
ATRAPA_MUTANTY_ZMIAN = """import os
import sys

with open(os.environ["ATRAPA_ARGV_ZMIAN"], "w", encoding="utf-8") as plik:
    plik.write(" ".join(sys.argv[1:]))
sys.stdout.write(os.environ["ATRAPA_STDOUT_ZMIAN"])
sys.stderr.write(os.environ["ATRAPA_STDERR_ZMIAN"])
sys.exit(int(os.environ["ATRAPA_KOD_ZMIAN"]))
"""
# --- workflow -------------------------------------------------------------------


def _workflow() -> dict:
    return YAML(typ="safe").load(WORKFLOW.read_text(encoding="utf-8"))


def _wyzwalacze() -> dict:
    # YAML 1.1 czyta `on` jako True; ruamel (1.2) jako napis. Obslugujemy oba.
    workflow = _workflow()
    return workflow["on"] if "on" in workflow else workflow[True]


def _zadanie(nazwa: str) -> dict:
    return _workflow()["jobs"][nazwa]


def _krok(zadanie: str, nazwa: str) -> dict:
    return next(k for k in _zadanie(zadanie)["steps"] if k.get("name") == nazwa)


def _skrypty(zadanie: str) -> list[str]:
    return [k["run"] for k in _zadanie(zadanie)["steps"] if "run" in k]


def _linie_skryptow(zadanie: str) -> list[str]:
    return [linia for skrypt in _skrypty(zadanie) for linia in skrypt.splitlines()]


def _kroki_uses(zadanie: str, prefiks: str) -> list[dict]:
    return [k for k in _zadanie(zadanie)["steps"] if str(k.get("uses", "")).startswith(prefiks)]


def _artefakt(zadanie: str, nazwa: str) -> dict:
    return next(k for k in _kroki_uses(zadanie, "actions/upload-artifact") if k["with"]["name"] == nazwa)


# --- uruchamianie kroku ---------------------------------------------------------


def _polecenie_powloki(krok: dict, skrypt: Path) -> list[str]:
    # GitHub Actions: bez `shell` jest `bash -e`, z `shell: bash` dochodzi pipefail.
    powloka = krok.get("shell")
    if powloka is None:
        return ["bash", "-e", str(skrypt)]
    assert powloka == "bash", f"test nie zna powloki {powloka!r}"
    return ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(skrypt)]


def _atrapa(katalog: Path, nazwa: str, tresc: str) -> None:
    plik = katalog / nazwa
    plik.write_text(tresc, encoding="utf-8")
    plik.chmod(plik.stat().st_mode | stat.S_IXUSR)


def _linia_mutanta(numer: int, status: str) -> str:
    return f"    cockpit.services.runs.x_hash_token__mutmut_{numer}: {status}"


def _srodowisko_kroku(krok: dict) -> dict[str, str]:
    """`env` kroku z YAML z podstawionymi wyrazeniami GitHub Actions; nieznane wyrazenie to blad testu."""
    wynik = {}
    for nazwa, wartosc in (krok.get("env") or {}).items():
        if "${{" not in wartosc:  # stala w YAML (np. LICZBA_SHARDOW_MAIN) idzie bez zmian
            wynik[nazwa] = wartosc
            continue
        assert wartosc in WYRAZENIA, f"env {nazwa}: test nie podstawia {wartosc!r}"
        wynik[nazwa] = WYRAZENIA[wartosc]
    return wynik


class Przebieg:
    def __init__(self, kod: int, wyjscie: str, baseline: Path, oryginal: bytes, praca: Path, tmp_path: Path):
        self.kod = kod
        self.wyjscie = wyjscie
        self.baseline = baseline
        self.oryginal = oryginal
        self.praca = praca
        self.argv_zmian = tmp_path / "argv-zmian.txt"
        self.log_mutmut = tmp_path / "log-mutmut.txt"
        self.podsumowanie_plik = tmp_path / "podsumowanie.md"

    @property
    def linie(self) -> list[str]:
        return self.wyjscie.splitlines()

    @property
    def podsumowanie(self) -> str:
        if not self.podsumowanie_plik.exists():
            return ""
        return self.podsumowanie_plik.read_text(encoding="utf-8")

    @property
    def wywolania_mutmut(self) -> list[str]:
        if not self.log_mutmut.exists():
            return []
        return self.log_mutmut.read_text(encoding="utf-8").splitlines()

    @property
    def baseline_niezmieniony(self) -> bool:
        return self.baseline.read_bytes() == self.oryginal

    @property
    def jest_blad_ci(self) -> bool:
        return any(linia.startswith("::error::") for linia in self.linie)

    @property
    def score_w_baseline(self) -> float:
        return self._baseline_json()["score"]

    @property
    def commit_w_baseline(self) -> str:
        return self._baseline_json()["commit"]

    def _baseline_json(self) -> dict:
        return json.loads(self.baseline.read_text(encoding="utf-8"))


def _uruchom_powloke(polecenie: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str]:
    proces = uruchom_proces_sync(
        polecenie, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    try:
        wyjscie, _ = proces.communicate(timeout=60)
    finally:
        zakoncz_proces_sync(proces, nazwa="krok workflow mutacji")
    return proces.returncode, wyjscie


def uruchom_krok(
    tmp_path: Path,
    zadanie: str,
    nazwa_kroku: str,
    *,
    statusy: list[str] | None = None,
    kod_run: int = 0,
    wyjscie_run: str = "",
    mutmut_na_path: bool = True,
    kod_zmian: int = 0,
    stdout_zmian: str = "",
    stderr_zmian: str = "",
    tresc_baseline: str | None = None,
    poprzedni_score: float | None = None,
    tresc_poprzedniego: str | None = None,
    brakujacy_shard: int | None = None,
) -> Przebieg:
    praca = tmp_path / "praca"
    (praca / "cicd").mkdir(parents=True)
    (praca / "tools").mkdir()
    _atrapa(praca / "tools", "mutanty_zmian.py", ATRAPA_MUTANTY_ZMIAN)
    for nazwa in ("mutation_report.py", "mutation_baseline.py", "mutation-baseline.json"):
        shutil.copy(KORZEN / "cicd" / nazwa, praca / "cicd" / nazwa)
    baseline = praca / "cicd" / "mutation-baseline.json"
    if tresc_baseline is not None:
        # Uszkadzamy wylacznie kopie w tmp; prawdziwy baseline repozytorium zostaje nietkniety.
        baseline.write_text(tresc_baseline, encoding="utf-8")

    # HAR-233: summary poprzedniego zielonego przebiegu (artefakt pobrany przez poprzedni krok).
    if tresc_poprzedniego is None and poprzedni_score is not None:
        tresc_poprzedniego = json.dumps(
            {"score": poprzedni_score, "total": 100, "killed": round(poprzedni_score), "survived": 100 - round(poprzedni_score)}
        )
    if tresc_poprzedniego is not None:
        (praca / "poprzedni").mkdir()
        (praca / "poprzedni" / "mutation-summary.json").write_text(tresc_poprzedniego, encoding="utf-8")

    narzedzia = tmp_path / "narzedzia"
    narzedzia.mkdir()
    # Bez katalogu venv na PATH: tam siedzi prawdziwy mutmut.
    (narzedzia / "python3").symlink_to(sys.executable)
    atrapy = tmp_path / "atrapy"
    atrapy.mkdir()
    _atrapa(atrapy, "git", ATRAPA_GIT)
    if mutmut_na_path:
        _atrapa(atrapy, "mutmut", ATRAPA_MUTMUT)

    przebieg = Przebieg(0, "", baseline, baseline.read_bytes(), praca, tmp_path)
    raport = tmp_path / "raport-atrapy.txt"
    raport.write_text(
        "\n".join(_linia_mutanta(i, s) for i, s in enumerate(statusy or [], 1)) + "\n", encoding="utf-8"
    )

    krok = _krok(zadanie, nazwa_kroku)
    if nazwa_kroku == KROK_MAIN:
        # Krok zapadki skleja wyniki shardow prawdziwym narzedziem; statusy ida po kolei do shardow.
        for nazwa in ("shardy_mutantow.py", "mutanty_zmian.py", "statystyki_mutmuta.py"):
            shutil.copy(KORZEN / "tools" / nazwa, praca / "tools" / nazwa)
        liczba = int(krok["env"]["LICZBA_SHARDOW_MAIN"])
        linie = [_linia_mutanta(i, s) for i, s in enumerate(statusy or [], 1)]
        (praca / "wyniki").mkdir()
        for indeks in range(liczba):
            if indeks != brakujacy_shard:
                (praca / "wyniki" / f"shard-{indeks}.txt").write_text(
                    "\n".join(linie[indeks::liczba]) + "\n", encoding="utf-8"
                )
    skrypt_krok = krok["run"]
    assert "${{" not in skrypt_krok, "skrypt kroku uzywa wyrazenia GitHub Actions zamiast zmiennej srodowiska"
    skrypt = tmp_path / "krok.sh"
    skrypt.write_text(skrypt_krok, encoding="utf-8")

    srodowisko = {
        "PATH": f"{atrapy}:{narzedzia}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "ATRAPA_KOD_RUN": str(kod_run),
        "ATRAPA_WYJSCIE_RUN": wyjscie_run,
        "ATRAPA_RAPORT": str(raport),
        "ATRAPA_LOG_MUTMUT": str(przebieg.log_mutmut),
        "ATRAPA_KOD_ZMIAN": str(kod_zmian),
        "ATRAPA_STDOUT_ZMIAN": stdout_zmian,
        "ATRAPA_STDERR_ZMIAN": stderr_zmian,
        "ATRAPA_ARGV_ZMIAN": str(przebieg.argv_zmian),
        "GITHUB_STEP_SUMMARY": str(przebieg.podsumowanie_plik),
        **_srodowisko_kroku(krok),
    }
    przebieg.kod, przebieg.wyjscie = _uruchom_powloke(_polecenie_powloki(krok, skrypt), praca, srodowisko)
    return przebieg


def _krok_main(tmp_path: Path, **kw) -> Przebieg:
    # Domyslnie poprzedni zielony przebieg istnieje; `poprzedni_score=None` oznacza brak artefaktu (K2).
    kw.setdefault("poprzedni_score", POPRZEDNI_SCORE)
    return uruchom_krok(tmp_path, ZADANIE_MAIN, KROK_MAIN, **kw)


def _lepszy_od_baseline() -> list[str]:
    # 100% > baseline: bez wczesnego wyjscia zapadka podniosalaby baseline.
    assert BASELINE_SCORE < WYNIK_LEPSZY, "baseline 100: lepszy wynik niemozliwy, test wymaga innego kryterium"
    return ["killed"] * 8


# =============================================================================
# Zadanie `mutation-main` po scaleniu na main: pelny przebieg i zapadka
# =============================================================================


def test_mutacje_uruchamia_tylko_czlowiek_a_nie_pull_request_ani_scalenie():
    assert set(_wyzwalacze()) == {"workflow_dispatch"}
    assert set(_workflow()["jobs"]) == {ZADANIE_SHARD, ZADANIE_MAIN_SHARD, ZADANIE_MAIN}
    assert [n for n, z in _workflow()["jobs"].items() if "if" in z] == []


def _kod_kroku_bez_komentarzy(zadanie: str, nazwa: str) -> str:
    krok = _krok(zadanie, nazwa)
    assert "${{" not in krok["run"], "skrypt kroku uzywa wyrazenia GitHub Actions zamiast zmiennej srodowiska"
    return "\n".join(linia for linia in krok["run"].splitlines() if not linia.lstrip().startswith("#"))


def test_krok_zapadki_porownuje_z_artefaktem_poprzedniego_przebiegu_a_nie_z_plikiem_baseline_w_repozytorium():
    kod = _kod_kroku_bez_komentarzy(ZADANIE_MAIN, KROK_MAIN)

    assert "--previous-summary poprzedni/mutation-summary.json" in kod
    assert "--summary mutation-summary.json" in kod
    assert "--scope full" in kod
    assert "--baseline" not in kod
    assert "mutation-baseline.json" not in kod


def test_krok_zapadki_niczego_nie_zapisuje_w_repozytorium_wiec_nie_dostaje_commitu_scalenia():
    krok = _krok(ZADANIE_MAIN, KROK_MAIN)

    assert "COMMIT_SHA" not in (krok.get("env") or {})
    assert "--commit" not in _kod_kroku_bez_komentarzy(ZADANIE_MAIN, KROK_MAIN)


def test_pelny_przebieg_skleja_wyniki_wszystkich_shardow_w_jeden_raport_bez_uruchamiania_mutmuta(tmp_path):
    przebieg = _krok_main(tmp_path, statusy=_lepszy_od_baseline())

    assert przebieg.kod == 0, przebieg.wyjscie
    assert przebieg.wywolania_mutmut == []
    assert (przebieg.praca / "mutants" / "mutmut-results.txt").read_text(encoding="utf-8").count("killed") == 8


def test_brak_wynikow_jednego_shardu_oblewa_zadanie_zanim_zapadka_porowna_niepelny_wynik(tmp_path):
    # Raport bez jednego shardu mialby mniej mutantow i inny score: brak dowodu, nie zielone.
    przebieg = _krok_main(tmp_path, statusy=_lepszy_od_baseline(), brakujacy_shard=3)

    assert przebieg.kod != 0
    assert (
        "::error::wyniki shardow pelnego przebiegu sa niepelne albo sprzeczne - nic nie zmierzono." in przebieg.linie
    ), przebieg.wyjscie
    # Krok konczy sie na sklejeniu: raport z pustego wyniku nawet nie powstaje.
    assert not (przebieg.praca / "mutation-summary.json").exists()
    assert not any(linia.startswith("MUTATION-BASELINE:") for linia in przebieg.linie)
    assert przebieg.baseline_niezmieniony


def test_pelny_przebieg_bez_zabitego_mutanta_oblewa_zadanie_i_nie_zapisuje_baseline(tmp_path):
    przebieg = _krok_main(tmp_path, statusy=["survived"] * 6 + ["no tests"] * 2)

    assert przebieg.kod != 0
    assert przebieg.jest_blad_ci, przebieg.wyjscie
    assert przebieg.baseline_niezmieniony


def _linia_zapadki(przebieg: Przebieg) -> str:
    return next(linia for linia in przebieg.linie if linia.startswith("MUTATION-BASELINE:"))


def test_pelny_przebieg_z_wynikiem_lepszym_od_poprzedniego_loguje_wzrost_i_nie_zapisuje_baseline_w_repozytorium(
    tmp_path,
):
    przebieg = _krok_main(tmp_path, statusy=_lepszy_od_baseline(), poprzedni_score=POPRZEDNI_SCORE)

    assert przebieg.kod == 0, przebieg.wyjscie
    assert not przebieg.jest_blad_ci
    assert _linia_zapadki(przebieg).startswith("MUTATION-BASELINE: status=up score=100.0 baseline=50.0 delta=50.0 ")
    assert przebieg.baseline_niezmieniony


def test_pelny_przebieg_z_wynikiem_nizszym_od_ostatniego_zielonego_loguje_spadek_mimo_ze_przewyzsza_stary_baseline(
    tmp_path,
):
    # K1 (HAR-233): 95.0 > 94.29 (stary plik baseline), ale < 97.0 (ostatni zielony wynik main).
    wynik, poprzedni = 95.0, 97.0
    assert BASELINE_SCORE < wynik < poprzedni

    przebieg = _krok_main(tmp_path, statusy=["killed"] * 19 + ["survived"], poprzedni_score=poprzedni)

    assert przebieg.kod == 0, przebieg.wyjscie
    assert not przebieg.jest_blad_ci
    assert _linia_zapadki(przebieg) == (
        "MUTATION-BASELINE: status=down score=95.0 baseline=97.0 delta=-2.0 survived=1 total=20 scope=full"
    )
    assert przebieg.baseline_niezmieniony


def test_pelny_przebieg_z_wynikiem_rownym_ostatniemu_zielonemu_loguje_brak_zmiany(tmp_path):
    przebieg = _krok_main(tmp_path, statusy=["killed"] * 19 + ["survived"], poprzedni_score=95.0)

    assert przebieg.kod == 0, przebieg.wyjscie
    assert _linia_zapadki(przebieg).startswith("MUTATION-BASELINE: status=same score=95.0 baseline=95.0 ")


def test_brak_artefaktu_poprzedniego_przebiegu_oblewa_krok_z_komunikatem_zamiast_cichej_zapadki_na_pliku(tmp_path):
    # K2 (HAR-233): wynik lepszy od starego pliku baseline, a mimo to brak poprzedniego wyniku to czerwony krok.
    przebieg = _krok_main(tmp_path, statusy=_lepszy_od_baseline(), poprzedni_score=None)

    assert przebieg.kod != 0, przebieg.wyjscie
    assert "mutation_baseline: poprzedni wynik: nie znaleziono pliku 'poprzedni/mutation-summary.json'" in przebieg.linie
    assert "::error::zapadka zakonczyla sie bledem wejscia (zly poprzedni wynik albo summary) - zapadka nie dziala" in przebieg.linie
    assert not any(linia.startswith("MUTATION-BASELINE:") for linia in przebieg.linie)
    assert przebieg.baseline_niezmieniony


def test_poprzedni_zielony_wynik_bez_pomiaru_oblewa_krok_z_komunikatem(tmp_path):
    przebieg = _krok_main(
        tmp_path,
        statusy=_lepszy_od_baseline(),
        tresc_poprzedniego='{"score": null, "total": 0, "killed": 0, "survived": 0}',
    )

    assert przebieg.kod != 0, przebieg.wyjscie
    assert (
        "mutation_baseline: poprzedni wynik: brak wyniku (score=null) - poprzedni przebieg nie zmierzyl mutantow"
        in przebieg.linie
    )
    assert "::error::zapadka zakonczyla sie bledem wejscia (zly poprzedni wynik albo summary) - zapadka nie dziala" in przebieg.linie
    assert not any(linia.startswith("MUTATION-BASELINE:") for linia in przebieg.linie)


def test_uszkodzony_poprzedni_wynik_oblewa_krok_z_linia_bledu_ci_zamiast_zielonego(tmp_path):
    # Zapadka nie moze ukryc bledu wejscia (zly JSON poprzedniego wyniku): brak dowodu to nie zielone.
    przebieg = _krok_main(tmp_path, statusy=_lepszy_od_baseline(), tresc_poprzedniego="{to nie jest json")

    assert przebieg.kod != 0, przebieg.wyjscie
    assert "::error::zapadka zakonczyla sie bledem wejscia (zly poprzedni wynik albo summary) - zapadka nie dziala" in przebieg.linie
    assert any(linia.startswith("mutation_baseline: poprzedni wynik: niepoprawny JSON") for linia in przebieg.linie)
    assert not any(linia.startswith("MUTATION-BASELINE:") for linia in przebieg.linie)


def test_stary_plik_baseline_w_repozytorium_nie_wplywa_na_wynik_zapadki(tmp_path):
    # Plik zostaje w repo jako historia; porownanie idzie z artefaktem, wiec jego uszkodzenie niczego nie zmienia.
    przebieg = _krok_main(
        tmp_path, statusy=_lepszy_od_baseline(), tresc_baseline="{to nie jest json", poprzedni_score=POPRZEDNI_SCORE
    )

    assert przebieg.kod == 0, przebieg.wyjscie
    assert _linia_zapadki(przebieg).startswith("MUTATION-BASELINE: status=up ")
    assert przebieg.baseline.read_text(encoding="utf-8") == "{to nie jest json"


def test_pelny_przebieg_nie_uzywa_cache_mutmuta_bo_nazwane_mutanty_mutmut_sprawdza_od_nowa():
    # mutmut 3.8.0 __main__.py: `if not mutant_names and result is not None: continue`.
    assert _kroki_uses(ZADANIE_MAIN, "actions/cache") == []
    assert _kroki_uses(ZADANIE_MAIN_SHARD, "actions/cache") == []


def test_zadanie_po_scaleniu_publikuje_raport_mutacji_nawet_po_czerwonym_kroku():
    artefakt = _artefakt(ZADANIE_MAIN, "mutation-report")

    assert artefakt["if"] == "always()"


# =============================================================================
# HAR-233: zapadka porownuje z wynikiem ostatniego zielonego przebiegu mutation-main
# =============================================================================

BLAD_LISTY = "::error::nie udalo sie pobrac listy przebiegow mutation-main (gh run list) - zapadka bez dowodu"
BLAD_BRAKU_POPRZEDNIEGO = (
    "::error::brak poprzedniego zielonego przebiegu mutation-main na main - zapadka nie ma z czym porownac"
)
ID_POPRZEDNIEGO_RUNU = "4999"
# Atrapa `gh`: zapisuje argv kazdego wywolania; `run list` wypisuje liste ze srodowiska i konczy zadanym kodem;
# `run download` w zaleznosci od ATRAPA_POBRANIE kladzie w --dir plik summary, nic albo katalog o nazwie pliku.
ATRAPA_GH = """#!/bin/sh
echo "$*" >> "$ATRAPA_LOG_GH"
case "$1 $2" in
  "run list")
    [ -n "$ATRAPA_LISTA" ] && printf '%s\\n' "$ATRAPA_LISTA"
    exit "$ATRAPA_KOD_LISTY"
    ;;
  "run download")
    katalog=""
    while [ "$#" -gt 0 ]; do
      if [ "$1" = "--dir" ]; then katalog="$2"; fi
      shift
    done
    mkdir -p "$katalog"
    case "$ATRAPA_POBRANIE" in
      plik) cp "$ATRAPA_SUMMARY" "$katalog/mutation-summary.json" ;;
      katalog) mkdir -p "$katalog/mutation-summary.json" ;;
    esac
    exit "$ATRAPA_KOD_POBRANIA"
    ;;
esac
exit 99
"""
SUMMARY_POPRZEDNIEGO = '{"score": 97.0, "total": 100, "killed": 97, "survived": 3}'


class PrzebiegPoprzedniego:
    def __init__(self, praca: Path, log_gh: Path):
        self.praca = praca
        self.log_gh = log_gh
        self.kod = -1
        self.wyjscie = ""

    @property
    def linie(self) -> list[str]:
        return self.wyjscie.splitlines()

    @property
    def wywolania_gh(self) -> list[list[str]]:
        if not self.log_gh.exists():
            return []
        return [linia.split() for linia in self.log_gh.read_text(encoding="utf-8").splitlines()]

    @property
    def pobrania(self) -> list[list[str]]:
        return [argv for argv in self.wywolania_gh if argv[:2] == ["run", "download"]]

    @property
    def summary(self) -> Path:
        return self.praca / "poprzedni" / "mutation-summary.json"


def _wartosc_flagi(argv: list[str], flaga: str) -> str:
    assert argv.count(flaga) == 1, (flaga, argv)
    return argv[argv.index(flaga) + 1]


def uruchom_krok_poprzedniego(
    tmp_path: Path,
    *,
    lista: str = "",
    kod_listy: int = 0,
    kod_pobrania: int = 0,
    pobranie: str = "plik",
    run_id: str | None = None,
) -> PrzebiegPoprzedniego:
    """Uruchamia `run` kroku `poprzedni zielony wynik mutation-main` z atrapa `gh` na PATH."""
    praca = tmp_path / "praca"
    praca.mkdir()
    atrapy = tmp_path / "atrapy"
    atrapy.mkdir()
    _atrapa(atrapy, "gh", ATRAPA_GH)
    summary_atrapy = tmp_path / "summary-atrapy.json"
    summary_atrapy.write_text(SUMMARY_POPRZEDNIEGO, encoding="utf-8")

    przebieg = PrzebiegPoprzedniego(praca, tmp_path / "log-gh.txt")
    krok = _krok(ZADANIE_MAIN, KROK_POPRZEDNI)
    skrypt_krok = krok["run"]
    assert "${{" not in skrypt_krok, "skrypt kroku uzywa wyrazenia GitHub Actions zamiast zmiennej srodowiska"
    skrypt = tmp_path / "krok.sh"
    skrypt.write_text(skrypt_krok, encoding="utf-8")

    srodowisko = {
        "PATH": f"{atrapy}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "ATRAPA_LOG_GH": str(przebieg.log_gh),
        "ATRAPA_LISTA": lista,
        "ATRAPA_KOD_LISTY": str(kod_listy),
        "ATRAPA_KOD_POBRANIA": str(kod_pobrania),
        "ATRAPA_POBRANIE": pobranie,
        "ATRAPA_SUMMARY": str(summary_atrapy),
        **_srodowisko_kroku(krok),
    }
    if run_id is not None:
        srodowisko["RUN_ID"] = run_id
    przebieg.kod, przebieg.wyjscie = _uruchom_powloke(_polecenie_powloki(krok, skrypt), praca, srodowisko)
    return przebieg


# --- struktura ------------------------------------------------------------------------


def test_zadanie_po_scaleniu_ma_uprawnienia_tylko_do_odczytu_kodu_i_przebiegow():
    assert _zadanie(ZADANIE_MAIN)["permissions"] == {"contents": "read", "actions": "read"}


def test_caly_workflow_nie_dostaje_zmienionych_uprawnien():
    assert "permissions" not in _workflow()


def test_krok_poprzedniego_wyniku_stoi_w_zadaniu_po_scaleniu_przed_pelnym_przebiegiem_i_zapadka():
    nazwy = [k.get("name") for k in _zadanie(ZADANIE_MAIN)["steps"]]

    assert nazwy.count(KROK_POPRZEDNI) == 1
    assert nazwy.index(KROK_POPRZEDNI) < nazwy.index(KROK_MAIN)


def test_krok_poprzedniego_wyniku_dostaje_token_przebieg_i_repozytorium_ze_zmiennych_srodowiska():
    krok = _krok(ZADANIE_MAIN, KROK_POPRZEDNI)

    assert krok["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "RUN_ID": "${{ github.run_id }}",
        "REPO": "${{ github.repository }}",
    }
    assert "${{" not in krok["run"]


def test_artefakt_zadania_po_scaleniu_niesie_summary_i_raport_ale_nie_stary_plik_baseline_i_zyje_90_dni():
    artefakt = _artefakt(ZADANIE_MAIN, "mutation-report")

    assert set(artefakt["with"]["path"].splitlines()) == {"mutants/mutmut-results.txt", "mutation-summary.json"}
    assert artefakt["with"]["retention-days"] == 90


# --- wykonanie kroku z atrapa gh --------------------------------------------------------


def test_brak_przebiegow_na_liscie_oblewa_krok_z_komunikatem_i_nie_pobiera_artefaktu(tmp_path):
    przebieg = uruchom_krok_poprzedniego(tmp_path, lista="")

    assert przebieg.kod != 0, przebieg.wyjscie
    assert BLAD_BRAKU_POPRZEDNIEGO in przebieg.linie
    assert przebieg.pobrania == []
    assert not przebieg.summary.exists()


def test_lista_z_samym_biezacym_przebiegiem_oblewa_krok_bo_nie_ma_z_czym_porownac(tmp_path):
    # Bieżący run bywa na liście udanych przebiegów; tylko filtr jego identyfikatora odróżnia go od poprzedniego.
    przebieg = uruchom_krok_poprzedniego(tmp_path, lista=ID_BIEZACEGO_RUNU)

    assert przebieg.kod != 0, przebieg.wyjscie
    assert BLAD_BRAKU_POPRZEDNIEGO in przebieg.linie
    assert przebieg.pobrania == []


def test_blad_pobrania_listy_przebiegow_oblewa_krok_mimo_niepustego_wyjscia_gh(tmp_path):
    przebieg = uruchom_krok_poprzedniego(tmp_path, lista=ID_POPRZEDNIEGO_RUNU, kod_listy=1)

    assert przebieg.kod != 0, przebieg.wyjscie
    assert BLAD_LISTY in przebieg.linie
    assert BLAD_BRAKU_POPRZEDNIEGO not in przebieg.linie
    assert przebieg.pobrania == []


def test_blad_pobrania_artefaktu_oblewa_krok_z_komunikatem_nawet_gdy_plik_summary_powstal(tmp_path):
    # K2 (HAR-233): wygasly artefakt to czerwony krok, nie ciche przejscie na plik w repozytorium.
    przebieg = uruchom_krok_poprzedniego(
        tmp_path, lista=f"{ID_BIEZACEGO_RUNU}\n{ID_POPRZEDNIEGO_RUNU}", kod_pobrania=1, pobranie="plik"
    )

    assert przebieg.kod != 0, przebieg.wyjscie
    assert (
        f"::error::nie udalo sie pobrac artefaktu mutation-report z przebiegu {ID_POPRZEDNIEGO_RUNU} "
        "(wygasl albo go brak) - zapadka bez dowodu"
    ) in przebieg.linie


@pytest.mark.parametrize(
    "pobranie",
    [pytest.param("nic", id="artefakt_bez_pliku_summary"), pytest.param("katalog", id="summary_jest_katalogiem")],
)
def test_artefakt_bez_pliku_summary_oblewa_krok_z_komunikatem(tmp_path, pobranie):
    przebieg = uruchom_krok_poprzedniego(
        tmp_path, lista=f"{ID_BIEZACEGO_RUNU}\n{ID_POPRZEDNIEGO_RUNU}", pobranie=pobranie
    )

    assert przebieg.kod != 0, przebieg.wyjscie
    assert (
        f"::error::artefakt mutation-report przebiegu {ID_POPRZEDNIEGO_RUNU} "
        "nie zawiera mutation-summary.json - zapadka bez dowodu"
    ) in przebieg.linie


@pytest.mark.parametrize(
    ("lista", "oczekiwany"),
    [
        pytest.param(f"{ID_BIEZACEGO_RUNU}\n4999\n4998", "4999", id="biezacy_pierwszy_wybrany_kolejny"),
        pytest.param(f"4997\n{ID_BIEZACEGO_RUNU}\n4996", "4997", id="biezacy_w_srodku_wybrany_pierwszy"),
        pytest.param(f"15000\n{ID_BIEZACEGO_RUNU}\n4999", "15000", id="identyfikator_z_biezacym_jako_podciagiem"),
        pytest.param(f"{ID_BIEZACEGO_RUNU}\n50001", "50001", id="identyfikator_zaczynajacy_sie_od_biezacego"),
    ],
)
def test_krok_pobiera_artefakt_pierwszego_udanego_przebiegu_innego_niz_biezacy(tmp_path, lista, oczekiwany):
    przebieg = uruchom_krok_poprzedniego(tmp_path, lista=lista)

    assert przebieg.kod == 0, przebieg.wyjscie
    assert len(przebieg.pobrania) == 1, przebieg.wywolania_gh
    pobranie = przebieg.pobrania[0]
    assert pobranie[2] == oczekiwany
    assert _wartosc_flagi(pobranie, "--name") == "mutation-report"
    assert _wartosc_flagi(pobranie, "--repo") == REPOZYTORIUM
    assert _wartosc_flagi(pobranie, "--dir") == "poprzedni"
    assert przebieg.summary.read_text(encoding="utf-8") == SUMMARY_POPRZEDNIEGO
    assert f"poprzedni zielony przebieg: {oczekiwany}" in przebieg.linie


def test_lista_przebiegow_pyta_o_udane_przebiegi_na_main_bez_wzgledu_na_wyzwalacz_workflowu_mutacji_z_repozytorium_zadania(tmp_path):
    przebieg = uruchom_krok_poprzedniego(tmp_path, lista=f"{ID_BIEZACEGO_RUNU}\n{ID_POPRZEDNIEGO_RUNU}")

    assert przebieg.kod == 0, przebieg.wyjscie
    zapytanie = przebieg.wywolania_gh[0]
    assert zapytanie[:2] == ["run", "list"]
    assert _wartosc_flagi(zapytanie, "--repo") == REPOZYTORIUM
    assert _wartosc_flagi(zapytanie, "--workflow") == "mutation.yml"
    assert _wartosc_flagi(zapytanie, "--branch") == "main"
    assert "--event" not in zapytanie   # pierwszy reczny przebieg porownuje sie z ostatnim z push
    assert _wartosc_flagi(zapytanie, "--status") == "success"
    assert len(przebieg.wywolania_gh) == 2


def test_zapytanie_o_przebiegi_prosi_o_identyfikatory_i_o_wiecej_niz_jeden_wynik(tmp_path):
    # Limit 1 zwrocilby samego siebie (biezacy run), wiec poprzedni przebieg nigdy nie trafilby na liste.
    przebieg = uruchom_krok_poprzedniego(tmp_path, lista=f"{ID_BIEZACEGO_RUNU}\n{ID_POPRZEDNIEGO_RUNU}")

    zapytanie = przebieg.wywolania_gh[0]
    assert _wartosc_flagi(zapytanie, "--json") == "databaseId"
    assert _wartosc_flagi(zapytanie, "--jq") == ".[].databaseId"
    assert int(_wartosc_flagi(zapytanie, "--limit")) >= 2


def test_blad_grepa_przy_wyborze_poprzedniego_przebiegu_oblewa_krok_z_komunikatem_a_nie_brakiem_przebiegu(tmp_path):
    # Niedomkniety nawias w wzorcu: grep konczy sie kodem 2 (blad), nie 1 (brak linii po filtrze).
    przebieg = uruchom_krok_poprzedniego(tmp_path, lista=ID_POPRZEDNIEGO_RUNU, run_id="[")

    assert przebieg.kod != 0, przebieg.wyjscie
    assert (
        "::error::grep zakonczyl sie kodem 2 przy wyborze poprzedniego przebiegu mutation-main - zapadka bez dowodu"
        in przebieg.linie
    )
    assert BLAD_BRAKU_POPRZEDNIEGO not in przebieg.linie
    assert przebieg.pobrania == []


def test_zero_zabitych_mutantow_oblewa_krok_zapadki_pelnym_komunikatem(tmp_path):
    przebieg = _krok_main(tmp_path, statusy=["survived"] * 8)

    assert (
        "::error::mutmut nie zabil zadnego mutanta - testy najpewniej nie wystartowaly w mutants/ "
        "(sprawdz log mutmut run)."
    ) in przebieg.linie


# =============================================================================
# Wspolne: klucz cache, brak ukrywania bledow
# =============================================================================


def test_zadania_mutacyjne_nie_swieca_na_zielono_mimo_czerwonego_kroku():
    for nazwa in (ZADANIE_MAIN, ZADANIE_MAIN_SHARD):
        zadanie = _zadanie(nazwa)
        assert zadanie.get("continue-on-error") not in (True, "true")
        for krok in zadanie["steps"]:
            assert krok.get("continue-on-error") not in (True, "true"), krok


def test_zadanie_po_scaleniu_nigdzie_nie_ukrywa_bledu_komendy_takze_w_zapadce():
    for linia in _linie_skryptow(ZADANIE_MAIN) + _linie_skryptow(ZADANIE_MAIN_SHARD):
        assert not UKRYCIE_BLEDU.search(linia), linia


def _czy_nazwa(nazwa: str):
    return lambda krok: krok.get("name") == nazwa


def _czy_uses(prefiks: str):
    return lambda krok: str(krok.get("uses", "")).startswith(prefiks)


def test_adres_bazy_testowej_nie_trafia_do_srodowiska_joba_ani_calego_workflow():
    # Srodowisko joba trafiloby tez do mutmuta: testy z baza biegly pod nim rownolegle.
    assert "COCKPIT_TEST_DATABASE_URL" not in (_zadanie(ZADANIE_MAIN_SHARD).get("env") or {})
    assert "COCKPIT_TEST_DATABASE_URL" not in (_workflow().get("env") or {})


# =============================================================================
# HAR-255: statystyki mutmuta w shardach
# =============================================================================

ZADANIE_SHARD = "mutation-statystyki"
KROK_SHARDU = "statystyki mutmuta shardu"
KATALOG_DOWODOW = "dowody"
# Atrapa tools/statystyki_mutmuta.py: dopisuje argv wywolania do pliku i konczy sie zadanym kodem.
ATRAPA_STATYSTYKI = """import os
import sys

with open(os.environ["ATRAPA_ARGV_STATYSTYKI"], "a", encoding="utf-8") as plik:
    plik.write(" ".join(sys.argv[1:]) + "\\n")
sys.exit(int(os.environ["ATRAPA_KOD_STATYSTYK"]))
"""


class PrzebiegStatystyk:
    def __init__(self, tmp_path: Path):
        self.kod = -1
        self.wyjscie = ""
        self.argv_plik = tmp_path / "argv-statystyki.txt"

    @property
    def linie(self) -> list[str]:
        return self.wyjscie.splitlines()

    @property
    def wywolania(self) -> list[str]:
        if not self.argv_plik.exists():
            return []
        return self.argv_plik.read_text(encoding="utf-8").splitlines()


def uruchom_krok_statystyk(
    tmp_path: Path, zadanie: str, nazwa_kroku: str, *, kod: int = 0, wyniki: str | None = None
) -> PrzebiegStatystyk:
    """Uruchamia `run` kroku z atrapa tools/statystyki_mutmuta.py; `wyniki` nadpisuje WYNIKI_SHARDOW."""
    praca = tmp_path / "praca"
    (praca / "tools").mkdir(parents=True)
    _atrapa(praca / "tools", "statystyki_mutmuta.py", ATRAPA_STATYSTYKI)
    narzedzia = tmp_path / "narzedzia"
    narzedzia.mkdir()
    (narzedzia / "python3").symlink_to(sys.executable)

    przebieg = PrzebiegStatystyk(tmp_path)
    krok = _krok(zadanie, nazwa_kroku)
    assert "${{" not in krok["run"], "skrypt kroku uzywa wyrazenia GitHub Actions zamiast zmiennej srodowiska"
    skrypt = tmp_path / "krok.sh"
    skrypt.write_text(krok["run"], encoding="utf-8")
    srodowisko = {
        "PATH": f"{narzedzia}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "ATRAPA_ARGV_STATYSTYKI": str(przebieg.argv_plik),
        "ATRAPA_KOD_STATYSTYK": str(kod),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "podsumowanie.md"),
        **_srodowisko_kroku(krok),
    }
    if wyniki is not None:
        srodowisko["WYNIKI_SHARDOW"] = wyniki
    przebieg.kod, przebieg.wyjscie = _uruchom_powloke(_polecenie_powloki(krok, skrypt), praca, srodowisko)
    return przebieg


def _kroki_zadania(zadanie: str) -> list[dict]:
    return _zadanie(zadanie)["steps"]


def _indeks_w_zadaniu(zadanie: str, predykat) -> int:
    return next(i for i, krok in enumerate(_kroki_zadania(zadanie)) if predykat(krok))


# --- job shardow ---------------------------------------------------------------------------


def test_macierz_shardow_ma_co_najmniej_dwa_kolejne_indeksy_od_zera():
    shardy = _zadanie(ZADANIE_SHARD)["strategy"]["matrix"]["shard"]

    assert len(shardy) >= 2
    assert shardy == list(range(len(shardy)))


def test_zadanie_statystyk_shardow_nie_przywraca_ani_nie_zapisuje_cache_mutmuta():
    # Shard liczy statystyki od zera; cache przywrocilby statystyki z innego stanu (HAR-132: wynik ze starego stanu).
    assert _kroki_uses(ZADANIE_SHARD, "actions/cache") == []


def test_krok_shardu_dostaje_indeks_i_liczbe_shardow_ze_zmiennych_srodowiska():
    krok = _krok(ZADANIE_SHARD, KROK_SHARDU)

    assert krok["env"] == {"SHARD": "${{ matrix.shard }}", "LICZBA_SHARDOW": "${{ strategy.job-total }}"}
    assert "${{" not in krok["run"]


def test_zaden_krok_run_zadania_statystyk_shardow_nie_uzywa_wyrazen_github_actions_w_skrypcie():
    for krok in _kroki_zadania(ZADANIE_SHARD):
        assert "${{" not in krok.get("run", ""), krok.get("name")


def test_krok_shardu_stoi_po_instalacji_zaleznosci_z_mutmutem():
    instalacja = _indeks_w_zadaniu(ZADANIE_SHARD, lambda k: "pip install" in k.get("run", ""))
    shard = _indeks_w_zadaniu(ZADANIE_SHARD, _czy_nazwa(KROK_SHARDU))

    assert instalacja < shard


def test_krok_shardu_woła_narzedzie_z_indeksem_liczba_shardow_i_katalogiem_dowodow(tmp_path):
    przebieg = uruchom_krok_statystyk(tmp_path, ZADANIE_SHARD, KROK_SHARDU)

    assert przebieg.kod == 0, przebieg.wyjscie
    assert przebieg.wywolania == [f"shard --indeks 2 --liczba 4 --katalog-dowodow {KATALOG_DOWODOW}"]


@pytest.mark.parametrize("kod", [1, 2, 3])
def test_niezerowy_kod_narzedzia_statystyk_oblewa_krok_shardu(tmp_path, kod):
    przebieg = uruchom_krok_statystyk(tmp_path, ZADANIE_SHARD, KROK_SHARDU, kod=kod)

    assert przebieg.kod != 0, przebieg.wyjscie
    assert len(przebieg.wywolania) == 1


def test_dowod_shardu_jest_wgrywany_jako_artefakt_o_nazwie_z_indeksem_shardu_po_kroku_shardu():
    wgrania = _kroki_uses(ZADANIE_SHARD, "actions/upload-artifact")

    assert len(wgrania) == 1
    assert wgrania[0]["with"]["name"] == "dowody-${{ matrix.shard }}"
    assert wgrania[0]["with"]["path"] == KATALOG_DOWODOW
    assert _indeks_w_zadaniu(ZADANIE_SHARD, _czy_nazwa(KROK_SHARDU)) < _indeks_w_zadaniu(
        ZADANIE_SHARD, _czy_uses("actions/upload-artifact")
    )


def test_zadanie_statystyk_shardow_nie_swieci_na_zielono_mimo_czerwonego_kroku_ani_nie_ukrywa_bledu():
    zadanie = _zadanie(ZADANIE_SHARD)

    assert zadanie.get("continue-on-error") not in (True, "true")
    for krok in zadanie["steps"]:
        assert krok.get("continue-on-error") not in (True, "true"), krok
    for linia in _linie_skryptow(ZADANIE_SHARD):
        assert not UKRYCIE_BLEDU.search(linia), linia


def test_zadanie_po_scaleniu_czeka_na_shardy_mutantow_a_shardy_na_statystyki():
    assert _zadanie(ZADANIE_MAIN)["needs"] == [ZADANIE_MAIN_SHARD]
    assert _zadanie(ZADANIE_MAIN_SHARD)["needs"] == ZADANIE_SHARD


# =============================================================================
# Pelny przebieg w shardach (`mutation-main-shard`): jeden job nie miescil sie w 240 min
# (run 45061686542: anulowany przy 14799/15011 mutantow). Shard mutuje swoje pliki, `mutation-main`
# skleja wyniki i liczy zapadke.
# =============================================================================

KROK_SHARDU_MAIN = "mutanty shardu pelnego przebiegu"
WZORCE_ATRAPY = ["cockpit.services.runs.x_*", "cockpit.services.runs.xǁ*"]
# Atrapa tools/shardy_mutantow.py i tools/statystyki_mutmuta.py: dopisuje "<narzedzie> argv" do dziennika,
# konczy sie kodem z ATRAPA_KOD_<narzedzie>_<podkomenda> (domyslnie 0); `wzorce` i `wyniki` cos wypisuja.
ATRAPA_NARZEDZIA_SHARDU = """import os
import sys
from pathlib import Path

narzedzie = Path(sys.argv[0]).stem
with open(os.environ["ATRAPA_DZIENNIK"], "a", encoding="utf-8") as plik:
    plik.write("\\t".join([narzedzie, *sys.argv[1:]]) + "\\n")
if narzedzie == "shardy_mutantow" and sys.argv[1] == "wzorce":
    print(os.environ["ATRAPA_WZORCE"])
if narzedzie == "shardy_mutantow" and sys.argv[1] == "wyniki":
    print("cockpit.services.runs.x_a__mutmut_1: killed")
sys.exit(int(os.environ.get(f"ATRAPA_KOD_{narzedzie}_{sys.argv[1]}".replace("-", "_"), "0")))
"""


class PrzebiegShardu:
    def __init__(self, tmp_path: Path, praca: Path):
        self.kod = -1
        self.wyjscie = ""
        self.praca = praca
        self.dziennik = tmp_path / "dziennik.txt"
        self.log_mutmut = tmp_path / "log-mutmut.txt"

    @property
    def linie(self) -> list[str]:
        return self.wyjscie.splitlines()

    @property
    def wywolania(self) -> list[list[str]]:
        if not self.dziennik.exists():
            return []
        return [linia.split("\t") for linia in self.dziennik.read_text(encoding="utf-8").splitlines()]

    @property
    def wywolania_mutmut(self) -> list[str]:
        if not self.log_mutmut.exists():
            return []
        return self.log_mutmut.read_text(encoding="utf-8").splitlines()


def uruchom_krok_shardu_main(tmp_path: Path, *, mutmut_na_path: bool = True, kody: dict[str, int] | None = None):
    praca = tmp_path / "praca"
    (praca / "tools").mkdir(parents=True)
    for nazwa in ("shardy_mutantow.py", "statystyki_mutmuta.py"):
        _atrapa(praca / "tools", nazwa, ATRAPA_NARZEDZIA_SHARDU)
    # Plik pasujacy do wzorca jako glob: rozwiniecie gwiazdki przez powloke podmieniloby wzorzec na nazwe pliku.
    (praca / "cockpit.services.runs.x_plik").write_text("", encoding="utf-8")
    narzedzia = tmp_path / "narzedzia"
    narzedzia.mkdir()
    (narzedzia / "python3").symlink_to(sys.executable)
    atrapy = tmp_path / "atrapy"
    atrapy.mkdir()
    if mutmut_na_path:
        _atrapa(atrapy, "mutmut", ATRAPA_MUTMUT)
    raport = tmp_path / "raport-atrapy.txt"
    raport.write_text(_linia_mutanta(1, "killed") + "\n", encoding="utf-8")

    przebieg = PrzebiegShardu(tmp_path, praca)
    krok = _krok(ZADANIE_MAIN_SHARD, KROK_SHARDU_MAIN)
    assert "${{" not in krok["run"], "skrypt kroku uzywa wyrazenia GitHub Actions zamiast zmiennej srodowiska"
    skrypt = tmp_path / "krok.sh"
    skrypt.write_text(krok["run"], encoding="utf-8")
    srodowisko = {
        "PATH": f"{atrapy}:{narzedzia}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "ATRAPA_DZIENNIK": str(przebieg.dziennik),
        "ATRAPA_WZORCE": "\n".join(WZORCE_ATRAPY),
        "ATRAPA_LOG_MUTMUT": str(przebieg.log_mutmut),
        "ATRAPA_RAPORT": str(raport),
        "ATRAPA_KOD_RUN": "0",
        "ATRAPA_WYJSCIE_RUN": "",
        **{f"ATRAPA_KOD_{nazwa}".replace("-", "_"): str(kod) for nazwa, kod in (kody or {}).items()},
        **_srodowisko_kroku(krok),
    }
    przebieg.kod, przebieg.wyjscie = _uruchom_powloke(_polecenie_powloki(krok, skrypt), praca, srodowisko)
    return przebieg


def test_liczba_shardow_w_kroku_zapadki_jest_rowna_macierzy_shardow_pelnego_przebiegu():
    shardy = _zadanie(ZADANIE_MAIN_SHARD)["strategy"]["matrix"]["shard"]

    assert len(shardy) >= 2
    assert shardy == list(range(len(shardy)))
    assert int(_krok(ZADANIE_MAIN, KROK_MAIN)["env"]["LICZBA_SHARDOW_MAIN"]) == len(shardy)


def test_shard_pelnego_przebiegu_scala_statystyki_mutuje_swoje_wzorce_i_zapisuje_swoje_wyniki(tmp_path):
    przebieg = uruchom_krok_shardu_main(tmp_path)

    assert przebieg.kod == 0, przebieg.wyjscie
    assert przebieg.wywolania == [
        ["statystyki_mutmuta", "scal", "--katalog-dowodow", KATALOG_DOWODOW],
        ["shardy_mutantow", "wzorce", "--indeks", "2", "--liczba", "4"],
        ["statystyki_mutmuta", "mutmut-run", "--katalog-dowodow", KATALOG_DOWODOW, *WZORCE_ATRAPY],
        ["shardy_mutantow", "wyniki", "--indeks", "2", "--liczba", "4", "--raport", "wyniki-mutmuta.txt"],
    ]
    assert przebieg.wywolania_mutmut == ["results --all true"]
    assert (przebieg.praca / "wyniki-mutmuta.txt").read_text(encoding="utf-8") == _linia_mutanta(1, "killed") + "\n"
    assert (przebieg.praca / "wyniki" / "shard-2.txt").read_text(encoding="utf-8") == (
        "cockpit.services.runs.x_a__mutmut_1: killed\n"
    )


def test_blad_mutmut_run_shardu_oblewa_krok_i_nie_zbiera_wynikow(tmp_path):
    przebieg = uruchom_krok_shardu_main(tmp_path, kody={"statystyki_mutmuta_mutmut-run": 1})

    assert przebieg.kod != 0
    assert "::error::mutmut run shardu 2 zakonczyl sie bledem - sprawdz log mutmut run." in przebieg.linie
    assert przebieg.wywolania_mutmut == []
    assert not (przebieg.praca / "wyniki" / "shard-2.txt").exists()


def test_shard_bez_mutmuta_na_runnerze_oblewa_krok_zanim_cokolwiek_uruchomi(tmp_path):
    przebieg = uruchom_krok_shardu_main(tmp_path, mutmut_na_path=False)

    assert przebieg.kod != 0
    assert (
        "::error::narzedzie mutacyjne (mutmut) nie jest zainstalowane na runnerze - nic nie zmierzono."
        in przebieg.linie
    )
    assert przebieg.wywolania == []


@pytest.mark.parametrize(
    "podkomenda", ["statystyki_mutmuta_scal", "shardy_mutantow_wzorce", "shardy_mutantow_wyniki"]
)
def test_blad_narzedzia_shardu_oblewa_krok(tmp_path, podkomenda):
    przebieg = uruchom_krok_shardu_main(tmp_path, kody={podkomenda: 2})

    assert przebieg.kod != 0, przebieg.wyjscie


def test_wyniki_shardow_sa_wgrywane_pod_nazwa_i_sciezka_pobierana_przez_zadanie_zapadki():
    wgranie = _kroki_uses(ZADANIE_MAIN_SHARD, "actions/upload-artifact")[0]["with"]
    pobranie = _kroki_uses(ZADANIE_MAIN, "actions/download-artifact")[0]["with"]

    assert wgranie["name"] == "wyniki-mutacji-${{ matrix.shard }}"
    assert pobranie["pattern"] == "wyniki-mutacji-*"
    assert pobranie["merge-multiple"] is True
    assert wgranie["path"] == pobranie["path"] == "wyniki"


def test_shard_pelnego_przebiegu_pobiera_dowody_statystyk_pod_nazwa_wgrywana_przez_shardy_statystyk():
    pobranie = _kroki_uses(ZADANIE_MAIN_SHARD, "actions/download-artifact")[0]["with"]
    wgranie = _kroki_uses(ZADANIE_SHARD, "actions/upload-artifact")[0]["with"]

    assert wgranie["name"] == "dowody-${{ matrix.shard }}"
    assert pobranie["pattern"] == "dowody-*"
    assert pobranie["merge-multiple"] is True
    assert pobranie["path"] == wgranie["path"] == KATALOG_DOWODOW


# =============================================================================
# Mutanty zmienionych funkcji w shardach (`mutation-zmiany`): w HAR-181 ten krok w jednym jobie trwal 37 min.
# Shard mutuje co N-ty mutant zmienionych funkcji, `mutation` skleja wyniki (`--z-shardow`).
# =============================================================================

