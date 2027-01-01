"""Sekcja Projekty w prawdziwej przegladarce (HAR-194).

Kokpit i runner to procesy produkcyjne. Atrapami sa tylko programy na PATH runnera (`zenity`,
`claude`) i dostawca ticketow (z test_wybor_ticketu). Skutek sprawdzamy w bazie, na dysku i w logu
atrapy. `page.route` sluzy wylacznie wstrzymanym i spoznionym odpowiedziom oraz stanom, ktorych
prawdziwy backend nie da w rozsadnym czasie (ksztalty z web/openapi.json).

KONTRAKT UI (adres `/projekty`; kazda czesc to `<section aria-label=...>`, czyli role=region)

Powloka bez zmian: jeden naglowek h1 "Projekty", jeden combobox "Projekt" (belka), zadnego
widocznego przycisku o nazwie dokladnie "Uruchom". Widok projektu dotyczy projektu wybranego w
belce (`projektId`); po zmianie projektu caly widok zaczyna od zera, a spozniona odpowiedz
poprzedniego niczego nie pokazuje. Sekcja sama pobiera liste projektow, belka po podlaczeniu tez.
Otwarcie sekcji wysyla tylko GET: nigdy gotowosci, sprawdzenia ani diagnostyki.
Czesci 1-3 sa zawsze, czesci 4-8 tylko przy wybranym projekcie. Po podlaczeniu belka wybiera
projekt sama tylko wtedy, gdy jest jedyny i zaden nie byl wybrany.
Komunikaty bledow API (`detail`) pokazujemy doslownie, w elemencie role=alert, w tej czesci,
ktorej dotyczyla akcja.

1. region "Lista projektów": jeden listitem na projekt z nazwa, sciezka i stosem (elementy stosu
   jako tekst, np. "node, python"). Pusta lista: stan pusty (test_stany_puste). Nieudane pobranie:
   "Nie udało się pobrać projektów." (nigdy stan pusty).
2. region "Podłączanie repozytorium" (dziala takze bez zadnego projektu): przycisk
   "Podłącz repozytorium"; ZADNEGO input, textarea ani contenteditable.
   - kilku runnerow online: combobox "Runner" (value opcji = id runnera, pierwsza opcja pusta);
     przycisk wylaczony, dopoki nic nie wybrano. Jeden runner online: wybrany sam.
   - zero runnerow online: przycisk wylaczony, tekst "Brak runnera online".
   - w toku: przycisk wylaczony, tekst "Czekam na wybór katalogu na maszynie runnera…".
   - `wybrano`: front sam wysyla POST /api/projects; potem "Podłączono projekt <nazwa>" i
     lista zawiera projekt bez przeladowania.
   - `anulowano`: "Anulowano wybór katalogu."
   - `brak_sesji`: "Runner nie ma sesji graficznej — nie może otworzyć okna wyboru."
   - `przekroczony_czas`: "Upłynął czas na wybór katalogu."
3. region "Dostęp do powłoki": ramka z tekstem zawierajacym "Agent ma dostęp do powłoki".
4. region "Capabilities": tabela; wiersze typecheck, test_narrow, test_full, lint, security, e2e
   oraz pozostale klucze z API. Nazwa capability to rowheader (`<th scope="row">`). W wierszu:
   textbox "Komenda <nazwa>", przyciski "Sprawdź <nazwa>" i "Zapisz <nazwa>" (aria-label).
   - "Zapisz" wylaczony bez zmiany; po udanym zapisie tekst "Zapisano" w wierszu. Wyczyszczone
     pole + "Zapisz" usuwa capability. Po bledzie pole zachowuje wpisana tresc, bez "Zapisano".
   - "Sprawdź" wylaczony przy niezapisanej zmianie i przy pustej zapisanej komendzie.
     W toku (moze trwac 600 s): przycisk wylaczony i tekst "Sprawdzam…" w wierszu.
   - wynik w wierszu, osobne elementy: stan dokladnie "działa" (zaliczona), "nie działa"
     (niezaliczona) albo "przekroczony limit czasu" (limit_czasu) - decyduje `stan`, nie kod;
     "kod wyjścia <n>" albo "brak kodu wyjścia" (null, nigdy 0); wyjscie doslownie; `powod`,
     ale tylko gdy rozni sie od napisu o kodzie (API daje powod "kod wyjścia 1" - nie dublowac).
     Wynik widac tylko, gdy tekst w polu jest rowny zapisanej komendzie.
   - zapis bez potwierdzenia (blad albo zerwane polaczenie): front czyta projekt ponownie,
     zachowujac wpisany tekst i komunikat; do udanego odczytu "Sprawdź" wiersza jest wylaczony,
     a wynik gotowosci jest nieaktualny jak po udanym zapisie. W trakcie odczytu w wierszu jest
     "Odczytuję zapisaną komendę…"; po nieudanym: "Nie wiadomo, jaka komenda jest zapisana: <detail>"
     i przycisk "Odczytaj ponownie <nazwa>".
   - po udanym POST sprawdzenia front robi GET projektu i porownuje komende (runner uruchamia te
     z pliku w chwili sprawdzenia). Inna niz zapamietana: role=alert w wierszu z tekstem
     "zmieniła się w pliku", bez wyniku, pole pokazuje komende z pliku. Nieudany GET: stan jak po
     zapisie bez potwierdzenia (bez wyniku, "Sprawdź" wylaczony).
   - GET /api/projects/{id} z bledem: role=alert i BRAK tabeli (nieznane to nie puste).
5. region "Skille pomijane": z GET /api/skills?project= i zapisanych capabilities. Skill odpada,
   gdy brakuje ktoregokolwiek z `needs`.
   - "1 skill zostanie pominięty" / "2 skille zostaną pominięte" (2-4) / "5 skilli zostanie
     pominiętych" (liczy SKILLE, nie puste capability); nazwy jako listitem (tylko pominiete
     i o nieznanych wymaganiach).
   - komplet znany i nic nie odpada: "Żaden skill nie zostanie pominięty".
   - skill z `needs: null`: tekst "Nie wiadomo" i jego nazwa w listitem; bez "Żaden skill".
   - `odswiezono_at: null` albo nieznane capabilities: "Nie wiadomo, które skille zostaną
     pominięte", bez zadnej liczby i bez "Żaden skill".
6. region "Gotowość": przycisk "Sprawdź gotowość projektu". W toku wylaczony i tekst
   "Sprawdzam gotowość…". Udany zapis komendy (takze w trakcie sprawdzania) uniewaznia wynik:
   lista warunkow i wiersz w "Integracje" znikaja, jest "Wynik sprzed zmiany komend jest
   nieaktualny. Uruchom sprawdzenie ponownie.". Wlaczony takze przy runnerze offline (API odpowiada 200 z
   runner_online "nie"). Wynik: jeden listitem na warunek; w nim osobne elementy: etykieta,
   stan dokladnie "tak" / "nie" / "nie sprawdzono", `powod` doslownie, gdy jest. Etykiety:
   runner_online "Runner online", claude "Claude", capability:<n> "Komenda <n>", capabilities
   "Komendy projektu", integracja_ticketowa "Integracja ticketowa", skille "Skille", hooki
   "Hooki", nieznany warunek - jego klucz doslownie. Blad: role=alert, stara lista znika.
7. region "Spójność instrukcji": przycisk "Sprawdź spójność instrukcji" zawsze wylaczony, tekst
   "Sprawdzenie spójności instrukcji nie jest jeszcze dostępne".
8. region "Integracje": `StanNiedostepny` (role=status) z tekstem "Kokpit nie ma jeszcze API do
   odczytu i zapisu konfiguracji integracji" oraz "Linear: zespół i wzorzec identyfikatora,
   GitHub, brak". Zadnych pol, przelacznikow ani przyciskow; nie "brak integracji" i nie "nie
   skonfigurowano". Po gotowosci dodatkowo, z tej samej odpowiedzi: "Integracja ticketowa", stan
   dokladnie "tak" / "nie" / "nie sprawdzono" i `powod` jako osobne elementy.
"""
from __future__ import annotations

import contextlib
import os
import re
import uuid
from pathlib import Path

import pytest
from playwright.sync_api import expect

from test_wybor_ticketu import (
    _polecenie_runu,
    _repozytorium,
    _rozwin_definicje,
    _runner,
    _wklej,
    _zapytaj_baze,
    _zasiej_drugiego_runnera,
    _zasiej_projekt,
)

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

LIMIT_MS = 15_000     # operacje ida przez runnera i uruchamiaja prawdziwe komendy
STALE = ["typecheck", "test_narrow", "test_full", "lint", "security", "e2e"]
NIEAKTUALNY = "Wynik sprzed zmiany komend jest nieaktualny. Uruchom sprawdzenie ponownie."

SPRAWDZENIE = re.compile(r"/api/projects/[^/]+/capabilities/[^/]+/sprawdzenie$")
GOTOWOSC = re.compile(r"/api/projects/[^/]+/gotowosc$")
PROJEKT = re.compile(r"/api/projects/[0-9a-f-]{36}$")
WYBOR = re.compile(r"/api/projects/wybor-katalogu$")

# Programy uzytkownika: zachowanie zenity wybiera plik `okno` obok skryptu, log to dowod wywolania.
ZENITY = """#!/bin/sh
dir=$(dirname "$0")
echo "$*" >> "$dir/zenity.log"
tryb=$(cat "$dir/okno" 2>/dev/null)
case "$tryb" in
  anuluj) exit 1 ;;
  czekaj) exec sleep 30 ;;
  *) printf '%s\\n' "$tryb" ;;
esac
"""
CLAUDE = """#!/bin/sh
echo '{"loggedIn": true}'
"""


# --------------------------------------------------------------------------- repozytorium i baza

def _repo(katalog: Path, capabilities: dict[str, str] | None, skille: dict[str, list[str]] | None = None) -> Path:
    """Katalog projektu; `capabilities=None` to repo bez `.cockpit/project.yaml`.
    `pada.sh` konczy sie kodem 1 z wyjsciem, `slad.sh` dopisuje do `slad.txt`."""
    (katalog / ".cockpit").mkdir(parents=True)
    (katalog / "pyproject.toml").write_text("")
    (katalog / "package.json").write_text("{}")
    (katalog / "pada.sh").write_text("echo wynik-komendy-ktora-pada\nexit 1\n")
    (katalog / "cisza.sh").write_text("exit 0\n")
    (katalog / "slad.sh").write_text("echo uruchomiono >> slad.txt\necho slad\n")
    if capabilities is not None:
        linie = "".join(f"  {n}: {k}\n" for n, k in capabilities.items())
        (katalog / ".cockpit" / "project.yaml").write_text(
            "# komentarz wlasciciela\ncapabilities:" + ("\n" + linie if linie else " {}\n"))
    for nazwa, needs in (skille or {}).items():
        _skill(katalog, nazwa, f"role: executor\nneeds: [{', '.join(needs)}]\n")
    return katalog


def _skill(repo: Path, nazwa: str, pola: str) -> None:
    katalog = repo / ".cockpit" / "skills" / nazwa
    katalog.mkdir(parents=True)
    (katalog / "SKILL.md").write_text(f"---\nid: {nazwa}\nname: {nazwa}\n{pola}---\nbrief\n")


def _yaml(repo: Path) -> str:
    return (repo / ".cockpit" / "project.yaml").read_text()


def _projekty_w_bazie() -> list[tuple]:
    return _zapytaj_baze("SELECT runner_id, path, name FROM project ORDER BY path")


def _id_runnerow() -> list[str]:
    return [w[0] for w in _zapytaj_baze("SELECT id FROM runner")]


def _zdarzenie_hooka(projekt: str) -> None:
    run_id, zdarzenie = str(uuid.uuid4()), str(uuid.uuid4())
    _zapytaj_baze(
        "INSERT INTO run (id, tenant_id, runner_id, runner_kind, workflow, status, project_id, created_at)"
        " SELECT :id, tenant_id, runner_id, 'local', 'szkielet', 'to_accept', id, now()"
        " FROM project WHERE id = :p", {"id": run_id, "p": projekt})
    _zapytaj_baze(
        "INSERT INTO event (id, tenant_id, run_id, seq, step_id, agent_id, agent_type, kind, text,"
        " cost_source, at, event_id) SELECT :z, tenant_id, id, 1, 's0', '', '', 'hook:post_tool_use',"
        " '', 'unavailable', now(), :z FROM run WHERE id = :r", {"z": zdarzenie, "r": run_id})


# --------------------------------------------------------------------------- runner

@pytest.fixture
def uruchom_runnera(adres_kokpitu, token_runnera, tmp_path):
    """Fabryka: `with uruchom_runnera(repo, ...) as atrapy` - katalog z `zenity.log` i plikiem `okno`."""
    @contextlib.contextmanager
    def uruchom(*repozytoria, nazwa: str = "runner", token: str | None = None, **env: str):
        atrapy = tmp_path / f"atrapy-{nazwa}"
        atrapy.mkdir()
        for program, tresc in (("zenity", ZENITY), ("claude", CLAUDE)):
            (atrapy / program).write_text(tresc)
            (atrapy / program).chmod(0o755)
        env.setdefault("DISPLAY", ":99")
        with _runner(adres_kokpitu, token or token_runnera, tmp_path / nazwa, repozytoria,
                     PATH=f"{atrapy}{os.pathsep}{os.environ['PATH']}", **env) as polecenia:
            (atrapy / "polecenia").symlink_to(polecenia)
            yield atrapy
    return uruchom


def _wywolania_okna(atrapy: Path) -> list[str]:
    log = atrapy / "zenity.log"
    return log.read_text().splitlines() if log.exists() else []


# --------------------------------------------------------------------------- UI

def _region(page, nazwa: str):
    return page.get_by_role("region", name=nazwa, exact=True)


def _otworz(page, adres: str) -> None:
    """Swieze wejscie pod adres sekcji: belka pobiera wtedy projekty zasiane po logowaniu."""
    page.goto(f"{adres}/projekty")
    expect(page.get_by_role("heading", name="Projekty", exact=True, level=1)).to_be_visible(timeout=LIMIT_MS)


def _nawigacja(page, sekcja: str) -> None:
    page.get_by_test_id("pasek-boczny").locator("nav").get_by_role("button", name=sekcja, exact=True).click()


def _wiersz(page, nazwa: str):
    caps = _region(page, "Capabilities")
    return caps.get_by_role("row").filter(has=page.get_by_role("rowheader", name=nazwa, exact=True))


def _komenda(page, nazwa: str):
    return _region(page, "Capabilities").get_by_role("textbox", name=f"Komenda {nazwa}", exact=True)


def _przycisk(page, nazwa: str):
    return page.get_by_role("button", name=nazwa, exact=True)


def _tekst(obszar, tekst: str):
    return obszar.get_by_text(tekst, exact=True)


def _warunek(page, etykieta: str):
    return _region(page, "Gotowość").get_by_role("listitem").filter(has=page.get_by_text(etykieta, exact=True))


def _sprawdz_gotowosc(page) -> None:
    _przycisk(page, "Sprawdź gotowość projektu").click()


def _podlacz(page):
    przycisk = _przycisk(page, "Podłącz repozytorium")
    przycisk.click(timeout=LIMIT_MS)
    return _region(page, "Podłączanie repozytorium")


def _bez_pola_na_sciezke(page) -> None:
    expect(_region(page, "Podłączanie repozytorium").locator("input, textarea, [contenteditable]")).to_have_count(0)
    # tylko treść: pasek boczny powłoki ma pola haseł panelu konta, które Playwright liczy jako textbox
    expect(page.get_by_test_id("tresc").get_by_role("textbox")).to_have_count(0)
    expect(page.get_by_role("dialog")).to_have_count(0)


# ------------------------------------------------------- kryterium 1: lista i podlaczanie

def test_podlaczenie_repozytorium_otwiera_okno_na_maszynie_runnera_bez_pola_na_sciezke_i_dodaje_projekt(
    zalogowana_strona, adres_kokpitu, uruchom_runnera, tmp_path
):
    page = zalogowana_strona
    repo = _repo(tmp_path / "sklep", {})
    with uruchom_runnera(repo) as atrapy:
        (atrapy / "okno").write_text(str(repo))
        _otworz(page, adres_kokpitu)
        lista = _region(page, "Lista projektów")
        expect(lista.locator('[data-testid="stan-pusty"][data-stan="zero-projektow"]')).to_be_visible(
            timeout=LIMIT_MS)
        wstrzymane = []
        page.route(WYBOR, lambda r: wstrzymane.append(r))
        with page.expect_request(WYBOR, timeout=LIMIT_MS):
            obszar = _podlacz(page)
        expect(obszar.get_by_text("Czekam na wybór katalogu na maszynie runnera…")).to_be_visible()
        expect(_przycisk(page, "Podłącz repozytorium")).to_be_disabled()
        _bez_pola_na_sciezke(page)

        wstrzymane[0].continue_()

        expect(obszar.get_by_text("Podłączono projekt sklep")).to_be_visible(timeout=LIMIT_MS)
        wpis = lista.get_by_role("listitem")
        expect(wpis).to_have_count(1)
        for fragment in ("sklep", str(repo), "node, python"):
            expect(wpis).to_contain_text(fragment)
        # jedyny projekt powloka wybiera sama: pola komend sa zamierzone, czekamy na nie i nie ma innych
        komendy = _region(page, "Capabilities").get_by_role("textbox", name=re.compile("^Komenda "))
        expect(komendy.first).to_be_visible(timeout=LIMIT_MS)
        expect(page.get_by_test_id("tresc").get_by_role("textbox")).to_have_count(komendy.count())
        expect(obszar.locator("input, textarea, [contenteditable]")).to_have_count(0)
        expect(page.get_by_role("dialog")).to_have_count(0)
        assert len(_wywolania_okna(atrapy)) == 1
        assert "--directory" in _wywolania_okna(atrapy)[0]
    assert _projekty_w_bazie() == [(_id_runnerow()[0], str(repo), "sklep")]


@pytest.mark.parametrize(("okno", "env", "komunikat", "wywolan"), [
    ("anuluj", {}, "Anulowano wybór katalogu.", 1),
    ("anuluj", {"DISPLAY": "", "WAYLAND_DISPLAY": ""},
     "Runner nie ma sesji graficznej — nie może otworzyć okna wyboru.", 0),
], ids=["czlowiek_zamknal_okno", "runner_bez_sesji_graficznej"])
def test_okno_bez_wybranego_katalogu_mowi_dlaczego_i_niczego_nie_podlacza(
    zalogowana_strona, adres_kokpitu, uruchom_runnera, tmp_path, okno, env, komunikat, wywolan
):
    page = zalogowana_strona
    with uruchom_runnera(_repo(tmp_path / "sklep", {}), **env) as atrapy:
        (atrapy / "okno").write_text(okno)
        _otworz(page, adres_kokpitu)

        obszar = _podlacz(page)

        expect(obszar.get_by_text(komunikat)).to_be_visible(timeout=LIMIT_MS)
        expect(_przycisk(page, "Podłącz repozytorium")).to_be_enabled()
        _bez_pola_na_sciezke(page)
        assert len(_wywolania_okna(atrapy)) == wywolan
    assert _projekty_w_bazie() == []


@pytest.mark.parametrize("dodatkowe_env_kokpitu", [{"COCKPIT_RUNNER_WYBOR_KATALOGU_TIMEOUT_S": "2"}])
def test_okno_zostawione_bez_odpowiedzi_konczy_sie_komunikatem_o_uplywie_czasu(
    zalogowana_strona, adres_kokpitu, uruchom_runnera, tmp_path
):
    page = zalogowana_strona
    with uruchom_runnera(_repo(tmp_path / "sklep", {})) as atrapy:
        (atrapy / "okno").write_text("czekaj")
        _otworz(page, adres_kokpitu)

        obszar = _podlacz(page)

        expect(obszar.get_by_text("Upłynął czas na wybór katalogu.")).to_be_visible(timeout=LIMIT_MS)
        assert len(_wywolania_okna(atrapy)) == 1
    assert _projekty_w_bazie() == []


def test_podlaczenie_juz_podlaczonego_katalogu_pokazuje_odmowe_kokpitu(
    zalogowana_strona, adres_kokpitu, uruchom_runnera, tmp_path
):
    page = zalogowana_strona
    repo = _repo(tmp_path / "sklep", {})
    _zasiej_projekt(repo, "sklep")
    with uruchom_runnera(repo) as atrapy:
        (atrapy / "okno").write_text(str(repo))
        _otworz(page, adres_kokpitu)

        obszar = _podlacz(page)

        expect(obszar.get_by_role("alert")).to_contain_text(
            "ten katalog jest juz projektem zespolu na tym runnerze", timeout=LIMIT_MS)
        expect(obszar.get_by_text("Podłączono projekt")).to_have_count(0)
    assert len(_projekty_w_bazie()) == 1


def test_przy_dwoch_runnerach_okno_otwiera_sie_tylko_na_wybranym(
    zalogowana_strona, adres_kokpitu, uruchom_runnera, tmp_path
):
    page = zalogowana_strona
    (pierwszy,) = _id_runnerow()
    token_drugiego = _zasiej_drugiego_runnera()
    (drugi,) = set(_id_runnerow()) - {pierwszy}
    repo = _repo(tmp_path / "sklep", {})
    with uruchom_runnera(repo) as atrapy_pierwszego, \
            uruchom_runnera(repo, nazwa="drugi", token=token_drugiego) as atrapy_drugiego:
        (atrapy_drugiego / "okno").write_text(str(repo))
        _otworz(page, adres_kokpitu)
        wybor = _region(page, "Podłączanie repozytorium").get_by_role("combobox", name="Runner", exact=True)
        expect(wybor).to_have_value("", timeout=LIMIT_MS)
        expect(_przycisk(page, "Podłącz repozytorium")).to_be_disabled()

        wybor.select_option(value=drugi)
        obszar = _podlacz(page)

        expect(obszar.get_by_text("Podłączono projekt sklep")).to_be_visible(timeout=LIMIT_MS)
        assert len(_wywolania_okna(atrapy_drugiego)) == 1
        assert _wywolania_okna(atrapy_pierwszego) == []
    assert _projekty_w_bazie() == [(drugi, str(repo), "sklep")]


def test_nieudane_pobranie_listy_projektow_nie_udaje_pustej_listy(zalogowana_strona, adres_kokpitu):
    page = zalogowana_strona
    page.route("**/api/projects", lambda r: r.fulfill(status=500, json={"detail": "awaria"}))

    _otworz(page, adres_kokpitu)

    lista = _region(page, "Lista projektów")
    expect(lista.get_by_text("Nie udało się pobrać projektów.")).to_be_visible(timeout=LIMIT_MS)
    expect(lista.get_by_test_id("stan-pusty")).to_have_count(0)


def test_bez_runnera_nie_da_sie_podlaczyc_a_nieznane_komendy_nie_wygladaja_jak_puste(
    zalogowana_strona, adres_kokpitu, tmp_path
):
    page = zalogowana_strona
    _zasiej_projekt(tmp_path / "sklep", "sklep")

    _otworz(page, adres_kokpitu)

    caps = _region(page, "Capabilities")
    expect(caps.get_by_role("alert")).to_contain_text("runner offline", timeout=LIMIT_MS)
    expect(caps.get_by_role("table")).to_have_count(0)
    skille = _region(page, "Skille pomijane")
    expect(skille.get_by_text("Nie wiadomo, które skille zostaną pominięte")).to_be_visible()
    expect(skille.get_by_text("Żaden skill")).to_have_count(0)
    expect(_region(page, "Podłączanie repozytorium").get_by_text("Brak runnera online")).to_be_visible()
    expect(_przycisk(page, "Podłącz repozytorium")).to_be_disabled()


def test_sekcja_ostrzega_ze_agent_ma_dostep_do_powloki(zalogowana_strona, adres_kokpitu):
    page = zalogowana_strona

    _otworz(page, adres_kokpitu)

    expect(_region(page, "Dostęp do powłoki")).to_contain_text("Agent ma dostęp do powłoki", timeout=LIMIT_MS)


# ------------------------------------------------------- kryterium 2: capabilities i Sprawdz

@pytest.fixture
def projekt_z_komendami(zalogowana_strona, adres_kokpitu, uruchom_runnera, tmp_path):
    """(strona na /projekty, repo) projektu z dzialajaca, padajaca i niema komenda."""
    repo = _repo(tmp_path / "sklep", {
        "test_narrow": "git --version", "test_full": "sh pada.sh", "lint": "sh cisza.sh", "deploy": "git --version"})
    _zasiej_projekt(repo, "sklep")
    with uruchom_runnera(repo):
        _otworz(zalogowana_strona, adres_kokpitu)
        expect(_komenda(zalogowana_strona, "test_full")).to_have_value("sh pada.sh", timeout=LIMIT_MS)
        yield zalogowana_strona, repo


def test_tabela_ma_szesc_stalych_komend_i_te_dodane_w_pliku_projektu(projekt_z_komendami):
    page, _ = projekt_z_komendami

    for nazwa in [*STALE, "deploy"]:
        expect(_wiersz(page, nazwa)).to_have_count(1)
    expect(_komenda(page, "deploy")).to_have_value("git --version")
    expect(_komenda(page, "security")).to_have_value("")
    expect(_przycisk(page, "Sprawdź security")).to_be_disabled()


@pytest.mark.parametrize(("nazwa", "stan", "kod", "wyjscie"), [
    ("test_full", "nie działa", "kod wyjścia 1", "wynik-komendy-ktora-pada"),
    ("test_narrow", "działa", "kod wyjścia 0", "git version"),
    ("lint", "nie działa", "kod wyjścia 0", "puste wyjście"),
], ids=["kod_1", "kod_0_z_wyjsciem", "kod_0_bez_wyjscia_to_nie_dowod"])
def test_sprawdzenie_komendy_pokazuje_stan_kod_i_wyjscie(projekt_z_komendami, nazwa, stan, kod, wyjscie):
    page, _ = projekt_z_komendami

    _przycisk(page, f"Sprawdź {nazwa}").click()

    wiersz = _wiersz(page, nazwa)
    expect(_tekst(wiersz, stan)).to_be_visible(timeout=LIMIT_MS)
    expect(_tekst(wiersz, "działa" if stan == "nie działa" else "nie działa")).to_have_count(0)
    expect(_tekst(wiersz, kod)).to_be_visible()
    expect(wiersz).to_contain_text(wyjscie)


def test_przekroczony_limit_czasu_to_osobny_stan_a_brak_kodu_nie_jest_zerem(projekt_z_komendami):
    page, _ = projekt_z_komendami
    page.route(SPRAWDZENIE, lambda r: r.fulfill(json={
        "stan": "limit_czasu", "kod_wyjscia": None, "wyjscie": "urwane", "powod": "przekroczony limit 600 s"}))

    _przycisk(page, "Sprawdź test_full").click()

    wiersz = _wiersz(page, "test_full")
    expect(_tekst(wiersz, "przekroczony limit czasu")).to_be_visible(timeout=LIMIT_MS)
    expect(_tekst(wiersz, "brak kodu wyjścia")).to_be_visible()
    expect(_tekst(wiersz, "przekroczony limit 600 s")).to_be_visible()
    expect(wiersz.get_by_text("kod wyjścia 0")).to_have_count(0)
    expect(_tekst(wiersz, "działa")).to_have_count(0)


def test_niezapisanej_komendy_nie_da_sie_sprawdzic_a_po_zapisie_mozna(projekt_z_komendami):
    page, repo = projekt_z_komendami
    expect(_przycisk(page, "Zapisz test_full")).to_be_disabled()

    _komenda(page, "test_full").fill("git --version")

    expect(_przycisk(page, "Sprawdź test_full")).to_be_disabled()
    assert "test_full: sh pada.sh" in _yaml(repo)
    _przycisk(page, "Zapisz test_full").click()
    expect(_tekst(_wiersz(page, "test_full"), "Zapisano")).to_be_visible(timeout=LIMIT_MS)
    plik = _yaml(repo)
    for fragment in ("test_full: git --version", "lint: sh cisza.sh", "# komentarz wlasciciela"):
        assert fragment in plik
    expect(_przycisk(page, "Sprawdź test_full")).to_be_enabled()


def test_wyczyszczenie_komendy_i_zapis_usuwa_ja_z_pliku_projektu(projekt_z_komendami):
    page, repo = projekt_z_komendami

    _komenda(page, "test_full").fill("")
    _przycisk(page, "Zapisz test_full").click()

    expect(_tekst(_wiersz(page, "test_full"), "Zapisano")).to_be_visible(timeout=LIMIT_MS)
    assert "test_full" not in _yaml(repo)
    assert "test_narrow: git --version" in _yaml(repo)
    expect(_przycisk(page, "Sprawdź test_full")).to_be_disabled()


def test_odmowa_sprawdzenia_pokazuje_komunikat_i_nie_zostawia_poprzedniego_wyniku(projekt_z_komendami):
    page, _ = projekt_z_komendami
    wiersz = _wiersz(page, "test_narrow")
    _przycisk(page, "Sprawdź test_narrow").click()
    expect(_tekst(wiersz, "działa")).to_be_visible(timeout=LIMIT_MS)
    page.route(SPRAWDZENIE, lambda r: r.fulfill(status=409, json={"detail": "runner zajety czym innym"}))

    _przycisk(page, "Sprawdź test_narrow").click()

    expect(wiersz.get_by_role("alert")).to_contain_text("runner zajety czym innym", timeout=LIMIT_MS)
    expect(_tekst(wiersz, "działa")).to_have_count(0)


def test_repozytorium_bez_pliku_projektu_odmawia_zapisu_i_zachowuje_wpisana_komende(
    zalogowana_strona, adres_kokpitu, uruchom_runnera, tmp_path
):
    page = zalogowana_strona
    repo = _repo(tmp_path / "sklep", None)
    _zasiej_projekt(repo, "sklep")
    with uruchom_runnera(repo):
        _otworz(page, adres_kokpitu)
        _komenda(page, "lint").fill("ruff check .", timeout=LIMIT_MS)

        _przycisk(page, "Zapisz lint").click()

        wiersz = _wiersz(page, "lint")
        expect(wiersz.get_by_role("alert")).to_contain_text("sciezka nie istnieje", timeout=LIMIT_MS)
        expect(_komenda(page, "lint")).to_have_value("ruff check .")
        expect(wiersz.get_by_text("Zapisano")).to_have_count(0)
        expect(_przycisk(page, "Sprawdź lint")).to_be_disabled()
    assert not (repo / ".cockpit" / "project.yaml").exists()


# ------------------------------------------------------- kryterium 3: skille pomijane

def _odswiez_katalog(page, adres: str) -> None:
    """Jak uzytkownik: przyciskiem "Odśwież" katalogu definicji na ekranie Workflowy."""
    page.goto(adres)
    _rozwin_definicje(page)
    definicje = _region(page, "Definicje")
    przycisk = definicje.get_by_role("button", name="Odśwież", exact=True)
    expect(przycisk).to_be_enabled(timeout=LIMIT_MS)
    with page.expect_response("**/api/katalog/odswiez", timeout=LIMIT_MS) as odpowiedz:
        przycisk.click()
    assert odpowiedz.value.status == 200, odpowiedz.value.text()


def _ustawione_poza(*puste: str) -> dict[str, str]:
    return {n: "git --version" for n in STALE if n not in puste}


@pytest.mark.parametrize(("puste", "skille", "zdanie", "pominiete"), [
    (("e2e", "security"),
     {"przegladarka": ["e2e"], "skaner": ["security"], "porzadki": ["lint"]},
     "2 skille zostaną pominięte", ["przegladarka", "skaner"]),
    (("e2e", "security"), {"przeglad-calosci": ["e2e", "security"], "porzadki": ["lint"]},
     "1 skill zostanie pominięty", ["przeglad-calosci"]),
    (("e2e",), {f"scenariusz-{i}": ["lint", "e2e"] for i in range(5)},
     "5 skilli zostanie pominiętych", [f"scenariusz-{i}" for i in range(5)]),
    ((), {"wdrozenie": ["deploy"], "porzadki": ["lint"]},
     "1 skill zostanie pominięty", ["wdrozenie"]),
], ids=["kryterium", "dwie_puste_jeden_skill", "jedna_pusta_piec_skilli", "wlasna_komenda_spoza_tabeli"])
def test_liczba_i_nazwy_pomijanych_skilli_zgadzaja_sie_z_ich_wymaganiami(
    zalogowana_strona, adres_kokpitu, uruchom_runnera, tmp_path, puste, skille, zdanie, pominiete
):
    page = zalogowana_strona
    repo = _repo(tmp_path / "sklep", _ustawione_poza(*puste), skille)
    _zasiej_projekt(repo, "sklep")
    with uruchom_runnera(repo):
        _odswiez_katalog(page, adres_kokpitu)

        _otworz(page, adres_kokpitu)

        obszar = _region(page, "Skille pomijane")
        expect(obszar).to_contain_text(zdanie, timeout=LIMIT_MS)
        expect(obszar.get_by_role("listitem")).to_have_count(len(pominiete))
        for nazwa in pominiete:
            expect(obszar.get_by_role("listitem").filter(has_text=nazwa)).to_have_count(1)


def test_po_zapisaniu_brakujacej_komendy_zaden_skill_nie_jest_juz_pomijany(
    zalogowana_strona, adres_kokpitu, uruchom_runnera, tmp_path
):
    page = zalogowana_strona
    repo = _repo(tmp_path / "sklep", _ustawione_poza("e2e"), {"przegladarka": ["e2e"]})
    _zasiej_projekt(repo, "sklep")
    with uruchom_runnera(repo):
        _odswiez_katalog(page, adres_kokpitu)
        _otworz(page, adres_kokpitu)
        obszar = _region(page, "Skille pomijane")
        expect(obszar).to_contain_text("1 skill zostanie pominięty", timeout=LIMIT_MS)

        _komenda(page, "e2e").fill("git --version")
        expect(obszar).to_contain_text("1 skill zostanie pominięty")   # liczy zapisane, nie wpisane
        _przycisk(page, "Zapisz e2e").click()

        expect(obszar).to_contain_text("Żaden skill nie zostanie pominięty", timeout=LIMIT_MS)
        expect(obszar.get_by_role("listitem")).to_have_count(0)


def test_skill_o_nieznanych_wymaganiach_nie_jest_liczony_jako_spelniony(
    zalogowana_strona, adres_kokpitu, uruchom_runnera, tmp_path
):
    page = zalogowana_strona
    repo = _repo(tmp_path / "sklep", _ustawione_poza())
    _skill(repo, "popsuty", "needs: [lint]\n")   # brak `role`: API oddaje needs=null
    _zasiej_projekt(repo, "sklep")
    with uruchom_runnera(repo):
        _odswiez_katalog(page, adres_kokpitu)

        _otworz(page, adres_kokpitu)

        obszar = _region(page, "Skille pomijane")
        expect(obszar.get_by_text("Nie wiadomo")).to_be_visible(timeout=LIMIT_MS)
        expect(obszar.get_by_role("listitem").filter(has_text="popsuty")).to_have_count(1)
        expect(obszar.get_by_text("Żaden skill")).to_have_count(0)


def test_przed_odswiezeniem_katalogu_nie_wiadomo_ktore_skille_odpadna(
    zalogowana_strona, adres_kokpitu, uruchom_runnera, tmp_path
):
    page = zalogowana_strona
    repo = _repo(tmp_path / "sklep", _ustawione_poza("e2e"), {"przegladarka": ["e2e"]})
    _zasiej_projekt(repo, "sklep")
    with uruchom_runnera(repo):
        _otworz(page, adres_kokpitu)
        expect(_komenda(page, "lint")).to_have_value("git --version", timeout=LIMIT_MS)

        obszar = _region(page, "Skille pomijane")
        expect(obszar.get_by_text("Nie wiadomo, które skille zostaną pominięte")).to_be_visible(timeout=LIMIT_MS)
        expect(obszar).not_to_contain_text(re.compile(r"\d|Żaden skill"))


# ------------------------------------------------------- kryterium 4: gotowosc i integracja

@pytest.fixture
def projekt_do_gotowosci(zalogowana_strona, adres_kokpitu, uruchom_runnera, tmp_path):
    """(strona, repo, id projektu): jedna komenda zawodzi, komenda `test_narrow` zostawia slad."""
    repo = _repo(tmp_path / "sklep", {"test_narrow": "sh slad.sh", "lint": "sh pada.sh"},
                 {"porzadki": ["lint"]})
    projekt = _zasiej_projekt(repo, "sklep")
    with uruchom_runnera(repo):
        _otworz(zalogowana_strona, adres_kokpitu)
        expect(_komenda(zalogowana_strona, "lint")).to_have_value("sh pada.sh", timeout=LIMIT_MS)
        yield zalogowana_strona, repo, projekt


def test_gotowosc_z_jedna_zawodzaca_komenda_pokazuje_ja_jako_nie_a_reszte_jako_tak(projekt_do_gotowosci):
    page, _, projekt = projekt_do_gotowosci
    _zdarzenie_hooka(projekt)

    _sprawdz_gotowosc(page)

    oczekiwane = {
        "Runner online": "tak", "Claude": "tak", "Komenda test_narrow": "tak", "Komenda lint": "nie",
        "Integracja ticketowa": "tak", "Skille": "tak", "Hooki": "tak"}
    expect(_region(page, "Gotowość").get_by_role("listitem")).to_have_count(len(oczekiwane), timeout=60_000)
    for etykieta, stan in oczekiwane.items():
        expect(_tekst(_warunek(page, etykieta), stan)).to_be_visible()
    expect(_tekst(_warunek(page, "Komenda lint"), "kod wyjścia 1")).to_be_visible()


def test_warunek_ktorego_nie_dalo_sie_sprawdzic_nie_wyglada_jak_spelniony_i_ma_powod(projekt_do_gotowosci):
    page, _, _ = projekt_do_gotowosci   # zaden run nie przyslal hooka

    _sprawdz_gotowosc(page)

    hooki = _warunek(page, "Hooki")
    expect(_tekst(hooki, "nie sprawdzono")).to_be_visible(timeout=60_000)
    expect(_tekst(hooki, "zaden run projektu nie przyslal zdarzenia hooka")).to_be_visible()
    expect(_tekst(hooki, "tak")).to_have_count(0)


def test_komendy_na_maszynie_uzytkownika_startuja_dopiero_po_kliknieciu_gotowosci(
    projekt_do_gotowosci, adres_kokpitu
):
    page, repo, _ = projekt_do_gotowosci
    zadania = []
    page.on("request", lambda r: zadania.append((r.method, r.url)))
    _otworz(page, adres_kokpitu)
    expect(_komenda(page, "lint")).to_have_value("sh pada.sh", timeout=LIMIT_MS)
    expect(_przycisk(page, "Sprawdź gotowość projektu")).to_be_enabled()
    page.wait_for_load_state("networkidle")
    assert [u for _, u in zadania if GOTOWOSC.search(u) or SPRAWDZENIE.search(u)] == []
    assert not (repo / "slad.txt").exists()

    _sprawdz_gotowosc(page)

    expect(_tekst(_warunek(page, "Komenda test_narrow"), "tak")).to_be_visible(timeout=60_000)
    assert [m for m, u in zadania if GOTOWOSC.search(u)] == ["POST"]
    assert (repo / "slad.txt").read_text() == "uruchomiono\n"


def test_nieznany_warunek_gotowosci_jest_pokazany_a_blad_nie_zostawia_starej_listy(projekt_do_gotowosci):
    page, _, _ = projekt_do_gotowosci
    page.route(GOTOWOSC, lambda r: r.fulfill(json={"warunki": [
        {"warunek": "nowy_warunek", "stan": "tak", "powod": None}]}))
    _sprawdz_gotowosc(page)
    expect(_tekst(_warunek(page, "nowy_warunek"), "tak")).to_be_visible(timeout=LIMIT_MS)
    page.route(GOTOWOSC, lambda r: r.fulfill(status=500, json={"detail": "awaria gotowosci"}))

    _sprawdz_gotowosc(page)

    obszar = _region(page, "Gotowość")
    expect(obszar.get_by_role("alert")).to_contain_text("awaria gotowosci", timeout=LIMIT_MS)
    expect(obszar.get_by_role("listitem")).to_have_count(0)


def test_integracje_sa_jawnie_niedostepne_bez_pol_i_otwarcie_sekcji_nie_sprawdza_gotowosci(
    zalogowana_strona, adres_kokpitu, tmp_path
):
    page = zalogowana_strona
    _zasiej_projekt(tmp_path / "sklep", "sklep")
    zadania = []
    page.on("request", lambda r: zadania.append(r.url))

    _otworz(page, adres_kokpitu)

    obszar = _region(page, "Integracje")
    niedostepne = obszar.get_by_role("status")
    expect(niedostepne).to_contain_text(
        "Kokpit nie ma jeszcze API do odczytu i zapisu konfiguracji integracji", timeout=LIMIT_MS)
    expect(niedostepne).to_contain_text("Linear: zespół i wzorzec identyfikatora, GitHub, brak")
    expect(obszar.locator("input, select, textarea, button, [contenteditable], [role=switch]")).to_have_count(0)
    expect(obszar).not_to_contain_text(re.compile("brak integracji|nie skonfigurowano", re.IGNORECASE))
    expect(obszar.get_by_text("Integracja ticketowa")).to_have_count(0)
    page.wait_for_load_state("networkidle")
    assert [u for u in zadania if GOTOWOSC.search(u)] == []


@pytest.mark.parametrize(("stan", "napis", "powod"), [
    ("tak", "tak", None),
    ("nie", "nie", "Linear: brak tokenu."),
    ("nie_sprawdzono", "nie sprawdzono", "runner projektu jest offline"),
])
def test_wynik_integracji_ticketowej_po_sprawdzeniu_gotowosci_jest_w_sekcji_integracje(
    zalogowana_strona, adres_kokpitu, tmp_path, stan, napis, powod
):
    page = zalogowana_strona
    _zasiej_projekt(tmp_path / "sklep", "sklep")
    page.route(GOTOWOSC, lambda r: r.fulfill(json={"warunki": [
        {"warunek": "integracja_ticketowa", "stan": stan, "powod": powod}]}))
    _otworz(page, adres_kokpitu)

    _sprawdz_gotowosc(page)

    obszar = _region(page, "Integracje")
    expect(obszar.get_by_text("Integracja ticketowa")).to_be_visible(timeout=LIMIT_MS)
    for inny in ("tak", "nie", "nie sprawdzono"):
        expect(_tekst(obszar, inny)).to_have_count(1 if inny == napis else 0)
    if powod:
        expect(_tekst(obszar, powod)).to_be_visible()
    expect(_tekst(_warunek(page, "Integracja ticketowa"), napis)).to_be_visible()


# ------------------------------------------------------- kryterium 5: spojnosc instrukcji

DOZWOLONE = {
    "GET": re.compile(
        r"/api/(projects(/[0-9a-f-]{36})?|runners|skills|runs(/.*)?|katalog|workflows(/[^/]+(/(validate|presets))?)?"
        r"|tickety(/[^/]+)?|konto/[a-z-]+)"),
    "POST": re.compile(r"/api/(runs|konto/[a-z-]+)"),
}


def test_otwarcie_sekcji_i_uruchomienie_runu_nie_sprawdza_spojnosci_instrukcji(
    zalogowana_strona, adres_kokpitu, uruchom_runnera, tmp_path
):
    page = zalogowana_strona
    repo = _repozytorium(tmp_path / "sklep", "przeplyw")
    _zasiej_projekt(repo, "sklep")
    with uruchom_runnera(repo) as atrapy:
        page.reload()   # belka pobiera projekt zasiany po logowaniu
        expect(_przycisk(page, "Uruchom")).to_be_visible(timeout=LIMIT_MS)
        page.wait_for_load_state("networkidle")
        zadania = []
        page.on("request", lambda r: zadania.append((r.method, r.url)))

        _nawigacja(page, "Projekty")
        obszar = _region(page, "Spójność instrukcji")
        expect(_przycisk(page, "Sprawdź spójność instrukcji")).to_be_disabled(timeout=LIMIT_MS)
        expect(obszar).to_contain_text("Sprawdzenie spójności instrukcji nie jest jeszcze dostępne")
        expect(_komenda(page, "smoke")).to_have_value("git --version", timeout=LIMIT_MS)
        assert [z for z in zadania if z[0] != "GET"] == []

        _nawigacja(page, "Workflowy")
        _wklej(page)
        _przycisk(page, "Uruchom").click()
        page.wait_for_url(lambda u: "run=" in u, timeout=LIMIT_MS)
        polecenie = _polecenie_runu(atrapy / "polecenia", page.url.split("run=")[1].split("&")[0])
        assert polecenie["type"] == "run_workflow"
        _nawigacja(page, "Projekty")
        expect(_region(page, "Spójność instrukcji")).to_be_visible()
        page.wait_for_timeout(1000)   # czas na zadanie, ktore nie powinno pojsc

        api = [(m, u.split(adres_kokpitu)[1].split("?")[0]) for m, u in zadania if "/api/" in u]
        assert ("POST", "/api/runs") in api
        assert [(m, s) for m, s in api if not (m in DOZWOLONE and DOZWOLONE[m].fullmatch(s))] == []


# ------------------------------------------------------- zmiana projektu w trakcie zadania

def test_zmiana_projektu_nie_przenosi_wyniku_gotowosci_na_drugi_projekt(
    zalogowana_strona, adres_kokpitu, tmp_path
):
    page = zalogowana_strona
    _zasiej_projekt(tmp_path / "a", "Projekt A")
    _zasiej_projekt(tmp_path / "b", "Projekt B")
    page.route(GOTOWOSC, lambda r: r.fulfill(json={"warunki": [
        {"warunek": "integracja_ticketowa", "stan": "tak", "powod": None}]}))
    _otworz(page, adres_kokpitu)
    wybor = page.get_by_role("combobox", name="Projekt", exact=True)
    wybor.select_option(label="Projekt A", timeout=LIMIT_MS)
    _sprawdz_gotowosc(page)
    expect(_tekst(_warunek(page, "Integracja ticketowa"), "tak")).to_be_visible(timeout=LIMIT_MS)

    wybor.select_option(label="Projekt B")

    expect(_region(page, "Gotowość").get_by_role("listitem")).to_have_count(0)
    expect(_region(page, "Integracje").get_by_text("Integracja ticketowa")).to_have_count(0)


def _start_sprawdzenia(page) -> None:
    _przycisk(page, "Sprawdź lint").click()


def _start_zapisu(page) -> None:
    _komenda(page, "lint").fill("git --exec-path")
    _przycisk(page, "Zapisz lint").click()


@pytest.mark.parametrize(("wzorzec", "metoda", "start", "odpowiedz"), [
    (PROJEKT, "GET", None, {"json": {"project_id": "a", "capabilities": {"lint": "spozniona-z-A"}}}),
    (SPRAWDZENIE, "POST", _start_sprawdzenia, {"json": {
        "stan": "zaliczona", "kod_wyjscia": 0, "wyjscie": "spozniona-z-A", "powod": None}}),
    (PROJEKT, "PATCH", _start_zapisu, {"status": 409, "json": {"detail": "spozniona-z-A"}}),
    (GOTOWOSC, "POST", _sprawdz_gotowosc, {"json": {"warunki": [
        {"warunek": "integracja_ticketowa", "stan": "nie", "powod": "spozniona-z-A"}]}}),
], ids=["odczyt_komend", "sprawdzenie", "zapis", "gotowosc"])
def test_spozniona_odpowiedz_poprzedniego_projektu_nie_pojawia_sie_w_nowym(
    zalogowana_strona, adres_kokpitu, uruchom_runnera, tmp_path, wzorzec, metoda, start, odpowiedz
):
    page = zalogowana_strona
    repo_a = _repo(tmp_path / "a", {"lint": "git --version"})
    repo_b = _repo(tmp_path / "b", {"lint": "git --help"})
    a = _zasiej_projekt(repo_a, "Projekt A")
    _zasiej_projekt(repo_b, "Projekt B")
    with uruchom_runnera(repo_a, repo_b):
        _otworz(page, adres_kokpitu)
        wybor = page.get_by_role("combobox", name="Projekt", exact=True)
        wstrzymane = []

        def wstrzymaj(route):
            if route.request.method == metoda and a in route.request.url and not wstrzymane:
                wstrzymane.append(route)
            else:
                route.fallback()

        page.route(wzorzec, wstrzymaj)
        if start is None:
            with page.expect_request(wzorzec, timeout=LIMIT_MS):
                wybor.select_option(label="Projekt A", timeout=LIMIT_MS)
        else:
            wybor.select_option(label="Projekt A", timeout=LIMIT_MS)
            expect(_komenda(page, "lint")).to_have_value("git --version", timeout=LIMIT_MS)
            with page.expect_request(wzorzec, timeout=LIMIT_MS):
                start(page)
        if start is _start_sprawdzenia:
            expect(_wiersz(page, "lint").get_by_text("Sprawdzam…")).to_be_visible()
            expect(_przycisk(page, "Sprawdź lint")).to_be_disabled()
        if start is _sprawdz_gotowosc:
            expect(_region(page, "Gotowość").get_by_text("Sprawdzam gotowość…")).to_be_visible()
            expect(_przycisk(page, "Sprawdź gotowość projektu")).to_be_disabled()

        wybor.select_option(label="Projekt B")
        expect(_komenda(page, "lint")).to_have_value("git --help", timeout=LIMIT_MS)
        wstrzymane[0].fulfill(**odpowiedz)   # front moze tez przerwac zadanie: stad bez expect_response
        page.wait_for_timeout(500)   # czas na obsluge spoznionej odpowiedzi

        expect(_komenda(page, "lint")).to_have_value("git --help")
        expect(page.get_by_text("spozniona-z-A")).to_have_count(0)
        expect(_tekst(_wiersz(page, "lint"), "działa")).to_have_count(0)
        expect(_przycisk(page, "Sprawdź gotowość projektu")).to_be_enabled()
        expect(_przycisk(page, "Sprawdź lint")).to_be_enabled()


# ------------------------------------------------------- zapis komendy uniewaznia wynik gotowosci

def test_po_zapisaniu_komendy_wczesniejszy_wynik_gotowosci_znika(projekt_do_gotowosci):
    page, repo, _ = projekt_do_gotowosci
    gotowosc = _region(page, "Gotowość")
    integracje = _region(page, "Integracje")
    _sprawdz_gotowosc(page)
    expect(_tekst(_warunek(page, "Komenda test_narrow"), "tak")).to_be_visible(timeout=60_000)
    expect(_tekst(integracje, "tak")).to_be_visible(timeout=LIMIT_MS)

    _start_zapisu(page)   # zapisuje lint, czyli inna komende niz ta z wynikiem "tak"

    expect(_tekst(_wiersz(page, "lint"), "Zapisano")).to_be_visible(timeout=LIMIT_MS)
    assert "lint: git --exec-path" in _yaml(repo)
    expect(gotowosc.get_by_role("listitem")).to_have_count(0, timeout=LIMIT_MS)
    expect(integracje.get_by_text("Integracja ticketowa")).to_have_count(0, timeout=LIMIT_MS)
    expect(gotowosc.get_by_text(NIEAKTUALNY)).to_be_visible(timeout=LIMIT_MS)


def test_wynik_gotowosci_spozniony_po_zapisie_komendy_nie_pojawia_sie(projekt_do_gotowosci):
    page, repo, _ = projekt_do_gotowosci
    wstrzymane = []
    page.route(GOTOWOSC, lambda r: wstrzymane.append(r))
    with page.expect_request(GOTOWOSC, timeout=LIMIT_MS):
        _sprawdz_gotowosc(page)
    expect(_region(page, "Gotowość").get_by_text("Sprawdzam gotowość…")).to_be_visible(timeout=LIMIT_MS)
    _start_zapisu(page)
    expect(_tekst(_wiersz(page, "lint"), "Zapisano")).to_be_visible(timeout=LIMIT_MS)
    assert "lint: git --exec-path" in _yaml(repo)

    wstrzymane[0].fulfill(json={"warunki": [   # front moze tez przerwac zadanie: stad bez expect_response
        {"warunek": "capability:lint", "stan": "tak", "powod": "spozniony-wynik"},
        {"warunek": "integracja_ticketowa", "stan": "tak", "powod": "spozniony-wynik"}]})
    page.wait_for_timeout(500)   # czas na obsluge spoznionej odpowiedzi

    expect(page.get_by_text("spozniony-wynik")).to_have_count(0)
    expect(_region(page, "Gotowość").get_by_role("listitem")).to_have_count(0)
    expect(_region(page, "Integracje").get_by_text("Integracja ticketowa")).to_have_count(0)
    expect(page.get_by_text("Sprawdzam gotowość…")).to_have_count(0)
    expect(_przycisk(page, "Sprawdź gotowość projektu")).to_be_enabled()
    expect(_region(page, "Gotowość").get_by_text(NIEAKTUALNY)).to_be_visible()


# ------------------------------------------------------- zapis o nieznanym wyniku i stare wyniki

def _konflikt(route) -> None:
    route.fulfill(status=409, json={"detail": "runner nie odpowiedzial w limicie czasu"})


def _zerwane_polaczenie(route) -> None:
    route.abort("connectionreset")


ZGUBIONE_ODPOWIEDZI = {"argvalues": [_konflikt, _zerwane_polaczenie], "ids": ["limit_czasu_409", "zerwane_polaczenie"]}


def _zapisz_bez_potwierdzenia(page, repo, odpowiedz, odczyt_tez_zawodzi: bool = False) -> list[str]:
    """Zapis `lint` dochodzi do kokpitu i runnera, ale przegladarka nie dostaje potwierdzenia.
    Zwraca liste ponownych odczytow projektu, ktorym celowo odmowiono."""
    odmowione_odczyty: list[str] = []

    def obsluz(route):
        if route.request.method == "PATCH":
            route.fetch(timeout=LIMIT_MS)
            odpowiedz(route)
        elif route.request.method == "GET" and odczyt_tez_zawodzi:
            odmowione_odczyty.append(route.request.url)
            route.fulfill(status=500, json={"detail": "awaria odczytu"})
        else:
            route.fallback()

    page.route(PROJEKT, obsluz)
    _start_zapisu(page)
    expect(_wiersz(page, "lint").get_by_role("alert")).to_be_visible(timeout=LIMIT_MS)
    assert "lint: git --exec-path" in _yaml(repo)
    return odmowione_odczyty


@pytest.mark.parametrize("odpowiedz", **ZGUBIONE_ODPOWIEDZI)
def test_zapis_o_nieznanym_wyniku_uniewaznia_wczesniejszy_wynik_gotowosci(projekt_do_gotowosci, odpowiedz):
    page, repo, _ = projekt_do_gotowosci
    gotowosc = _region(page, "Gotowość")
    integracje = _region(page, "Integracje")
    _sprawdz_gotowosc(page)
    expect(_tekst(_warunek(page, "Komenda test_narrow"), "tak")).to_be_visible(timeout=60_000)
    expect(_tekst(integracje, "tak")).to_be_visible(timeout=LIMIT_MS)

    _zapisz_bez_potwierdzenia(page, repo, odpowiedz)

    expect(gotowosc.get_by_role("listitem")).to_have_count(0, timeout=LIMIT_MS)
    expect(integracje.get_by_text("Integracja ticketowa")).to_have_count(0, timeout=LIMIT_MS)
    expect(gotowosc.get_by_text(NIEAKTUALNY)).to_be_visible(timeout=LIMIT_MS)
    expect(_komenda(page, "lint")).to_have_value("git --exec-path")
    expect(_wiersz(page, "lint").get_by_role("alert")).to_be_visible()


@pytest.mark.parametrize("odpowiedz", **ZGUBIONE_ODPOWIEDZI)
def test_po_zapisie_o_nieznanym_wyniku_nie_da_sie_sprawdzic_nowej_komendy_pod_nazwa_starej(
    projekt_do_gotowosci, odpowiedz
):
    page, repo, _ = projekt_do_gotowosci
    sprawdzenia = []
    page.on("request", lambda r: SPRAWDZENIE.search(r.url) and sprawdzenia.append(r.url))
    _zapisz_bez_potwierdzenia(page, repo, odpowiedz)
    # czekanie na koniec ponownego odczytu: spozniony odczyt nadpisalby tekst wpisany ponizej
    expect(_przycisk(page, "Sprawdź lint")).to_be_enabled(timeout=LIMIT_MS)

    _komenda(page, "lint").fill("sh pada.sh")   # tekst sprzed zapisu; w pliku jest juz inna komenda

    expect(_przycisk(page, "Sprawdź lint")).to_be_disabled(timeout=LIMIT_MS)
    expect(_tekst(_wiersz(page, "lint"), "działa")).to_have_count(0)
    assert sprawdzenia == []
    # kokpit zna juz komende z pliku, wiec te wlasnie mozna sprawdzic
    _komenda(page, "lint").fill("git --exec-path")
    expect(_przycisk(page, "Sprawdź lint")).to_be_enabled(timeout=LIMIT_MS)
    _przycisk(page, "Sprawdź lint").click()
    expect(_tekst(_wiersz(page, "lint"), "działa")).to_be_visible(timeout=LIMIT_MS)


def test_gdy_po_nieudanym_zapisie_nie_da_sie_odczytac_komend_nie_mozna_sprawdzic_wiersza(projekt_do_gotowosci):
    page, repo, _ = projekt_do_gotowosci
    odczyty = _zapisz_bez_potwierdzenia(page, repo, _konflikt, odczyt_tez_zawodzi=True)

    _komenda(page, "lint").fill("sh pada.sh")

    expect(_przycisk(page, "Sprawdź lint")).to_be_disabled(timeout=LIMIT_MS)
    page.wait_for_timeout(500)   # czas na dokonczenie nieudanego odczytu
    assert odczyty
    expect(_przycisk(page, "Sprawdź lint")).to_be_disabled()


def test_w_trakcie_ponownego_odczytu_komendy_nie_mozna_zapisac_wiersza(projekt_do_gotowosci):
    page, _, _ = projekt_do_gotowosci
    odczyty = []

    def obsluz(route):
        if route.request.method == "PATCH":
            _konflikt(route)
        else:
            odczyty.append(route)   # odczyt wstrzymany

    page.route(PROJEKT, obsluz)
    with page.expect_request(lambda r: r.method == "GET" and bool(PROJEKT.search(r.url)), timeout=LIMIT_MS):
        _start_zapisu(page)
    expect(_wiersz(page, "lint").get_by_text("Odczytuję zapisaną komendę…")).to_be_visible(timeout=LIMIT_MS)
    expect(_przycisk(page, "Zapisz lint")).to_be_disabled()

    odczyty[0].continue_()

    expect(_przycisk(page, "Zapisz lint")).to_be_enabled(timeout=LIMIT_MS)
    expect(_wiersz(page, "lint").get_by_text("Odczytuję zapisaną komendę…")).to_have_count(0)


def test_po_nieudanym_odczycie_ponowny_odczyt_pozwala_znow_sprawdzic_komende_z_pliku(projekt_do_gotowosci):
    page, repo, _ = projekt_do_gotowosci
    _zapisz_bez_potwierdzenia(page, repo, _konflikt, odczyt_tez_zawodzi=True)
    ponow = _przycisk(page, "Odczytaj ponownie lint")
    expect(ponow).to_be_visible(timeout=LIMIT_MS)
    page.unroute(PROJEKT)

    ponow.click()

    expect(_przycisk(page, "Sprawdź lint")).to_be_enabled(timeout=LIMIT_MS)
    expect(_komenda(page, "lint")).to_have_value("git --exec-path")
    expect(ponow).to_have_count(0)


def test_wynik_sprawdzenia_nie_pojawia_sie_gdy_w_jego_trakcie_zapis_skonczyl_sie_niewiadoma(projekt_do_gotowosci):
    page, repo, _ = projekt_do_gotowosci
    wstrzymane = []
    page.route(SPRAWDZENIE, lambda r: wstrzymane.append(r))
    with page.expect_request(SPRAWDZENIE, timeout=LIMIT_MS):
        _start_sprawdzenia(page)
    _zapisz_bez_potwierdzenia(page, repo, _konflikt, odczyt_tez_zawodzi=True)
    _komenda(page, "lint").fill("sh pada.sh")

    wstrzymane[0].fulfill(json={"stan": "zaliczona", "kod_wyjscia": 0, "wyjscie": "ok", "powod": None})

    expect(_wiersz(page, "lint").get_by_text("Sprawdzam…")).to_have_count(0, timeout=LIMIT_MS)
    expect(_tekst(_wiersz(page, "lint"), "działa")).to_have_count(0)


def test_po_zapisie_o_nieznanym_wyniku_nie_wiadomo_ktore_skille_odpadna(
    zalogowana_strona, adres_kokpitu, uruchom_runnera, tmp_path
):
    page = zalogowana_strona
    repo = _repo(tmp_path / "sklep", _ustawione_poza("e2e"), {"porzadki": ["lint"]})
    _zasiej_projekt(repo, "sklep")
    with uruchom_runnera(repo):
        _odswiez_katalog(page, adres_kokpitu)
        _otworz(page, adres_kokpitu)
        obszar = _region(page, "Skille pomijane")
        expect(obszar).to_contain_text("Żaden skill nie zostanie pominięty", timeout=LIMIT_MS)

        _zapisz_bez_potwierdzenia(page, repo, _konflikt, odczyt_tez_zawodzi=True)

        expect(obszar.get_by_text("Nie wiadomo, które skille zostaną pominięte")).to_be_visible(timeout=LIMIT_MS)
        expect(obszar.get_by_text("Żaden skill")).to_have_count(0)


def test_wpisanie_innej_komendy_bez_zapisu_usuwa_wynik_sprawdzenia_z_wiersza(projekt_z_komendami):
    page, repo = projekt_z_komendami
    wiersz = _wiersz(page, "test_narrow")
    _przycisk(page, "Sprawdź test_narrow").click()
    expect(_tekst(wiersz, "działa")).to_be_visible(timeout=LIMIT_MS)

    _komenda(page, "test_narrow").fill("sh pada.sh")

    expect(_tekst(wiersz, "działa")).to_have_count(0, timeout=LIMIT_MS)
    expect(_tekst(wiersz, "kod wyjścia 0")).to_have_count(0)
    assert "test_narrow: git --version" in _yaml(repo)


# ------------------------------------------------------- komenda zmieniona w pliku poza kokpitem

def _zmien_lint_w_pliku(repo: Path) -> None:
    """Edycja `project.yaml` z pominieciem UI: przegladarka nadal pamieta `sh pada.sh`."""
    plik = repo / ".cockpit" / "project.yaml"
    plik.write_text(_yaml(repo).replace("lint: sh pada.sh", "lint: git --exec-path"))
    assert "lint: git --exec-path" in _yaml(repo)


def test_wynik_komendy_zmienionej_w_pliku_nie_jest_przypisany_komendzie_widocznej_wczesniej(projekt_do_gotowosci):
    page, repo, _ = projekt_do_gotowosci
    wiersz = _wiersz(page, "lint")
    _zmien_lint_w_pliku(repo)

    _przycisk(page, "Sprawdź lint").click()

    expect(wiersz.get_by_role("alert")).to_contain_text("zmieniła się w pliku", timeout=LIMIT_MS)
    expect(_tekst(wiersz, "działa")).to_have_count(0)
    expect(_komenda(page, "lint")).to_have_value("git --exec-path")

    _przycisk(page, "Sprawdź lint").click()

    expect(_tekst(wiersz, "działa")).to_be_visible(timeout=LIMIT_MS)
    expect(wiersz.get_by_text("zmieniła się w pliku")).to_have_count(0)


def test_gdy_po_sprawdzeniu_nie_da_sie_odczytac_komendy_wynik_nie_jest_pokazany(projekt_do_gotowosci):
    page, repo, _ = projekt_do_gotowosci
    wiersz = _wiersz(page, "lint")
    _zmien_lint_w_pliku(repo)   # sprawdzenie sie udaje, wiec bez odczytu pokazaloby "działa"
    page.route(PROJEKT, lambda r: r.fulfill(status=500, json={"detail": "awaria odczytu"}))

    with page.expect_response(SPRAWDZENIE, timeout=LIMIT_MS) as sprawdzenie:
        _przycisk(page, "Sprawdź lint").click()
    assert sprawdzenie.value.status == 200

    expect(wiersz.get_by_text("Nie wiadomo, jaka komenda jest zapisana: awaria odczytu")).to_be_visible(
        timeout=LIMIT_MS)
    expect(_tekst(wiersz, "działa")).to_have_count(0)
    expect(_przycisk(page, "Sprawdź lint")).to_be_disabled()

    page.unroute(PROJEKT)
    _przycisk(page, "Odczytaj ponownie lint").click()

    expect(_przycisk(page, "Odczytaj ponownie lint")).to_have_count(0, timeout=LIMIT_MS)
    expect(_komenda(page, "lint")).to_have_value("git --exec-path")
    expect(_przycisk(page, "Zapisz lint")).to_be_disabled()


def test_zapis_nowej_komendy_w_trakcie_sprawdzenia_nie_jest_zgloszony_jako_zmiana_w_pliku(projekt_do_gotowosci):
    page, repo, _ = projekt_do_gotowosci
    wiersz = _wiersz(page, "lint")
    wstrzymane = []
    page.route(SPRAWDZENIE, lambda r: wstrzymane.append(r))
    with page.expect_request(SPRAWDZENIE, timeout=LIMIT_MS):
        _start_sprawdzenia(page)
    _start_zapisu(page)
    expect(_tekst(wiersz, "Zapisano")).to_be_visible(timeout=LIMIT_MS)
    assert "lint: git --exec-path" in _yaml(repo)

    wstrzymane[0].fulfill(json={"stan": "zaliczona", "kod_wyjscia": 0, "wyjscie": "stary-wynik", "powod": None})

    expect(wiersz.get_by_text("Sprawdzam…")).to_have_count(0, timeout=LIMIT_MS)
    page.wait_for_timeout(1000)   # czas na ewentualny odczyt projektu po sprawdzeniu
    expect(wiersz.get_by_text("Odczytuję zapisaną komendę…")).to_have_count(0, timeout=LIMIT_MS)
    expect(_tekst(wiersz, "działa")).to_have_count(0)
    expect(wiersz.get_by_text("stary-wynik")).to_have_count(0)
    expect(_komenda(page, "lint")).to_have_value("git --exec-path")
    expect(page.get_by_text("zmieniła się w pliku")).to_have_count(0)


def test_komenda_wpisana_w_trakcie_sprawdzenia_zostaje_w_polu_mimo_zmiany_w_pliku(projekt_do_gotowosci):
    page, repo, _ = projekt_do_gotowosci
    wstrzymane = []
    page.route(SPRAWDZENIE, lambda r: wstrzymane.append(r))
    _zmien_lint_w_pliku(repo)
    with page.expect_request(SPRAWDZENIE, timeout=LIMIT_MS):
        _start_sprawdzenia(page)
    _komenda(page, "lint").fill("sh inna.sh")
    _komenda(page, "lint").fill("sh pada.sh")   # z powrotem komenda sprzed sprawdzenia

    wstrzymane[0].continue_()

    expect(_wiersz(page, "lint").get_by_role("alert")).to_contain_text("zmieniła się w pliku", timeout=LIMIT_MS)
    expect(_komenda(page, "lint")).to_have_value("sh pada.sh")


def test_komenda_wpisana_w_trakcie_ponownego_odczytu_zostaje_w_polu(projekt_do_gotowosci):
    page, repo, _ = projekt_do_gotowosci
    odczyty = []
    page.route(PROJEKT, lambda r: odczyty.append(r))   # odczyt po zapisie wstrzymany
    _zapisz_bez_potwierdzenia(page, repo, _konflikt)   # zapis dochodzi do pliku
    odczytywanie = _wiersz(page, "lint").get_by_text("Odczytuję zapisaną komendę…")
    expect(odczytywanie).to_be_visible(timeout=LIMIT_MS)
    assert len(odczyty) == 1

    _komenda(page, "lint").fill("sh pada.sh")   # dokladnie komenda sprzed zapisu
    odczyty[0].continue_()

    expect(odczytywanie).to_have_count(0, timeout=LIMIT_MS)
    expect(_komenda(page, "lint")).to_have_value("sh pada.sh")
