"""Sekcja Workflowy w przegladarce (HAR-212): kafelki, powod blokady, stan runu, Uruchom.

Kokpit i runner to prawdziwe procesy, workflow to pliki w repozytorium projektu, a powod
blokady liczy produkcyjny walidator. Silnik i dostawca ticketow to atrapy z test_wybor_ticketu.

Kontrakt z frontem:
- kafelki leza w `section` o nazwie "Lista workflow", kazdy to `article` o nazwie "Workflow <nazwa>";
- na kafelku: nazwa, "Kroki: N", "Ostatni run: <stan>" z elementem `time`, link i przyciski
  z nazwami dostepnymi jak w funkcjach nizej; napisy to stale tego modulu;
- po wyborze z kafelka okno uruchomienia pokazuje "Wybrany workflow: <nazwa>".

Eksport, import i usuwanie nie maja API: sprawdzamy tylko, ze sa wylaczone i opisane.
To NIE jest pokrycie AC4 ani AC5 z ticketu.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import expect

from test_wybor_ticketu import (
    LIMIT_SONDY_MS,
    NAZWA_DRUGIEGO_PROJEKTU,
    NAZWA_PROJEKTU,
    WORKFLOW,
    WORKFLOW_DRUGIEGO,
    _liczba_runow,
    _polecenie_runu,
    _przycisk_uruchom,
    _repozytorium,
    _runner,
    _uruchom,
    _uruchomiony_run,
    _wklej,
    _wstrzymaj,
    _wybor_projektu,
    _zakladka,
    _zapytaj_baze,
    _zasiej_projekt,
)

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

LIMIT_MS = 5_000
LIMIT_PONOWNEGO_ONLINE_MS = 2 * LIMIT_SONDY_MS     # sonda offline, potem sonda online
LIMIT_LISTY_RUNOW = 100                            # services/runs.py
RUNNERY = "**/api/runners"
RUNY = re.compile(r"/api/runs\?")                  # sama lista projektu, nie start i nie szczegoly
LISTA_WORKFLOW = re.compile(r"/api/workflows\?")
WALIDACJA = re.compile(r"/api/workflows/[^/]+/validate")

DRUGI = "drugi-przeplyw"
ZEPSUTY = "zepsuty"
KROK_Z_BLEDEM = "testy-mutacyjne"
BRAKUJACY_ARTEFAKT = "zmienione-linie.json"
TEKST_OSTRZEZENIA = "nie ma jeszcze skutku"

YAML_POPRAWNY = "name: {nazwa}\nsteps:\n  sprawdz: {{system: check, capability: smoke}}\n"
# mutate_diff bez kroku `diff` przed soba: walidator zglasza brak artefaktu (blad);
# `optional` w drugim kroku to samo ostrzezenie
YAML_ZEPSUTY = (
    "name: {nazwa}\nsteps:\n"
    f"  {KROK_Z_BLEDEM}: {{{{system: check, capability: mutate_diff}}}}\n"
    "  lint: {{system: check, capability: smoke, optional: true}}\n"
)

NIGDY = "Ostatni run: nigdy uruchamiany"
NIEZNANY = "Ostatni run: stan nieznany"
BEZ_POWODU = "Nie udało się pobrać powodu blokady."
NAPRAW = "Napraw w Builderze"
BLEDY_ZNIKLY = "Walidacja nie zwraca już błędów. Odśwież listę."
BEZ_TICKETU = "Podaj ticket, aby uruchomić wybrany workflow."
BRAK_API = "Eksport, import, duplikowanie i usuwanie są niedostępne: brakuje API."
BLAD_LISTY = "Nie udało się pobrać listy workflow"
LISTA_PUSTA = "W tym projekcie nie ma workflow."
LISTA_BEZ_PROJEKTU = "Wybierz projekt, aby zobaczyć workflow."
LISTA_OFFLINE = "Runner jest offline: lista workflow jest niedostępna."


# --------------------------------------------------------------------------- pomocnicze

@pytest.fixture
def kokpit(zalogowana_strona, adres_kokpitu, token_runnera, tmp_path):
    """Projekt z jednym poprawnym workflow i runner."""
    repo = _repozytorium(tmp_path / "projekt", WORKFLOW)
    repo_drugie = _repozytorium(tmp_path / "drugi-projekt", WORKFLOW_DRUGIEGO)
    projekt = _zasiej_projekt(repo, NAZWA_PROJEKTU)
    with _runner(adres_kokpitu, token_runnera, tmp_path / "runner",
                 (repo, repo_drugie)) as polecenia:
        yield SimpleNamespace(
            page=zalogowana_strona, adres=adres_kokpitu, projekt=projekt, repo=repo,
            repo_drugie=repo_drugie, polecenia=polecenia)


def _zapisz_workflow(repo: Path, nazwa: str, wzor: str = YAML_POPRAWNY) -> None:
    (repo / ".cockpit" / "workflows" / f"{nazwa}.yaml").write_text(wzor.format(nazwa=nazwa))


def _lista(page):
    return page.get_by_role("region", name="Lista workflow", exact=True)


def _kafelek(page, nazwa: str):
    return _lista(page).get_by_role("article", name=f"Workflow {nazwa}", exact=True)


def _uruchom_z_kafelka(page, nazwa: str):
    return _kafelek(page, nazwa).get_by_role(
        "button", name=f"Uruchom workflow {nazwa}", exact=True)


def _wybierz_z_kafelka(page, nazwa: str) -> None:
    _uruchom_z_kafelka(page, nazwa).click(timeout=LIMIT_MS)
    expect(page.get_by_text(f"Wybrany workflow: {nazwa}", exact=True)).to_be_visible(
        timeout=LIMIT_MS)


def _id_runow(page, adres: str) -> set[str]:
    odpowiedz = page.context.request.get(f"{adres}/api/runs", timeout=LIMIT_MS)
    assert odpowiedz.status == 200, odpowiedz.text()
    return {r["id"] for r in odpowiedz.json()}


def _zasiej_run(projekt: str, workflow: str, status: str, minut_temu: int = 0) -> datetime:
    """Run projektu wpisany wprost do bazy; zwraca czas jego utworzenia."""
    assert status in ("running", "waiting", "to_accept", "failed")
    czas = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=minut_temu)
    _zapytaj_baze(
        "INSERT INTO run (id, tenant_id, runner_id, runner_kind, workflow, status, project_id,"
        f" created_at) SELECT :id, tenant_id, runner_id, 'local', :workflow, '{status}', id, :czas"
        " FROM project WHERE id = :projekt",
        {"id": str(uuid.uuid4()), "workflow": workflow, "projekt": projekt, "czas": czas})
    return czas


def _zapelnij_liste_runow(
    projekt: str, workflow: str, ile: int = LIMIT_LISTY_RUNOW, minut_temu: int = 0
) -> None:
    """`ile` zakonczonych (nieudanych) runow jednego workflow."""
    czas = datetime.now(timezone.utc) - timedelta(minutes=minut_temu)
    _zapytaj_baze(
        "INSERT INTO run (id, tenant_id, runner_id, runner_kind, workflow, status, project_id,"
        " created_at) SELECT gen_random_uuid()::text, tenant_id, runner_id, 'local', :workflow,"
        " 'failed', id, :czas FROM project, generate_series(1, :ile) WHERE id = :projekt",
        {"workflow": workflow, "projekt": projekt, "ile": ile, "czas": czas})


def _awaria_500(cialo):
    # poprawny JSON w ciele: o wyniku ma decydowac kod odpowiedzi, nie nieudane parsowanie
    return lambda route: route.fulfill(status=500, json=cialo)


def _zerwanie(cialo):
    return lambda route: route.abort()


AWARIE = pytest.mark.parametrize("awaria", [_awaria_500, _zerwanie],
                                 ids=["blad_500", "zerwane_polaczenie"])


# ------------------------------------------------------------------------- kafelki i powod

def test_kafelek_pokazuje_nazwe_liczbe_krokow_i_prowadzi_do_buildera(kokpit):
    page = kokpit.page
    page.reload()

    kafelek = _kafelek(page, WORKFLOW)
    expect(kafelek.get_by_text(WORKFLOW, exact=True)).to_be_visible(timeout=LIMIT_MS)
    expect(kafelek.get_by_text("Kroki: 1", exact=True)).to_be_visible()
    kafelek.get_by_role("link", name=f"Otwórz {WORKFLOW} w Builderze", exact=True).click()

    expect(page).to_have_url(re.compile(r"/builder/?$"), timeout=LIMIT_MS)


def test_workflow_z_bledem_ma_wylaczone_uruchom_oraz_nazwe_kroku_i_brakujacy_artefakt(kokpit):
    page = kokpit.page
    _zapisz_workflow(kokpit.repo, ZEPSUTY, YAML_ZEPSUTY)
    page.reload()

    zepsuty = _kafelek(page, ZEPSUTY)
    expect(zepsuty).to_contain_text(KROK_Z_BLEDEM, timeout=LIMIT_MS)
    expect(zepsuty).to_contain_text(BRAKUJACY_ARTEFAKT)
    expect(zepsuty.get_by_text("Kroki: 2", exact=True)).to_be_visible()
    expect(zepsuty).not_to_contain_text(TEKST_OSTRZEZENIA)    # ostrzezenie nie jest powodem
    expect(_uruchom_z_kafelka(page, ZEPSUTY)).to_be_disabled()
    # poprawny workflow obok: bez cudzego powodu i z dzialajacym przyciskiem
    expect(_kafelek(page, WORKFLOW)).not_to_contain_text(BRAKUJACY_ARTEFAKT)
    expect(_uruchom_z_kafelka(page, WORKFLOW)).to_be_enabled()


def test_zablokowany_workflow_prowadzi_do_naprawy_w_builderze(kokpit):
    page = kokpit.page
    _zapisz_workflow(kokpit.repo, ZEPSUTY, YAML_ZEPSUTY)
    page.reload()

    link = _kafelek(page, ZEPSUTY).get_by_role("link", name=f"{NAPRAW}: {ZEPSUTY}", exact=True)
    expect(link).to_have_text(NAPRAW, timeout=LIMIT_MS)
    # kafelek bez bledow zostaje bez zmian
    expect(_kafelek(page, WORKFLOW).get_by_role(
        "link", name=f"Otwórz {WORKFLOW} w Builderze", exact=True)
    ).to_have_text("Otwórz w Builderze")
    link.click()

    expect(page).to_have_url(re.compile(r"/builder/?$"), timeout=LIMIT_MS)


def test_klikniecie_wylaczonego_uruchom_nie_tworzy_runu_ani_nie_wybiera_workflow(kokpit):
    page = kokpit.page
    _zapisz_workflow(kokpit.repo, ZEPSUTY, YAML_ZEPSUTY)
    page.reload()
    _wklej(page)
    przycisk = _uruchom_z_kafelka(page, ZEPSUTY)
    expect(przycisk).to_be_disabled(timeout=LIMIT_MS)
    przed = _id_runow(page, kokpit.adres)

    przycisk.click(force=True)
    page.wait_for_timeout(1_000)    # czas na ewentualny, bledny start

    assert _id_runow(page, kokpit.adres) == przed
    assert list(kokpit.polecenia.iterdir()) == []
    expect(page.get_by_text(f"Wybrany workflow: {ZEPSUTY}")).to_have_count(0)


@AWARIE
def test_nieudane_pobranie_powodu_blokady_jest_widoczne_a_uruchom_zostaje_wylaczone(
    kokpit, awaria
):
    page = kokpit.page
    _zapisz_workflow(kokpit.repo, ZEPSUTY, YAML_ZEPSUTY)
    page.route(WALIDACJA, awaria({"problemy": []}))
    page.reload()

    expect(_kafelek(page, ZEPSUTY)).to_contain_text(BEZ_POWODU, timeout=LIMIT_MS)
    expect(_uruchom_z_kafelka(page, ZEPSUTY)).to_be_disabled()
    expect(_kafelek(page, WORKFLOW)).not_to_contain_text(BEZ_POWODU)


def test_gdy_walidacja_nie_zwraca_juz_bledow_kafelek_prosi_o_odswiezenie_listy(kokpit):
    page = kokpit.page
    _zapisz_workflow(kokpit.repo, ZEPSUTY, YAML_ZEPSUTY)
    page.route(WALIDACJA, lambda route: route.fulfill(json={"problemy": []}))
    page.reload()

    expect(_kafelek(page, ZEPSUTY)).to_contain_text(BLEDY_ZNIKLY, timeout=LIMIT_MS)
    expect(_kafelek(page, ZEPSUTY)).not_to_contain_text(BEZ_POWODU)
    expect(_uruchom_z_kafelka(page, ZEPSUTY)).to_be_disabled()


def test_akcje_bez_api_sa_widoczne_wylaczone_i_wyjasnione(kokpit):
    page = kokpit.page
    page.reload()

    kafelek = _kafelek(page, WORKFLOW)
    expect(kafelek).to_be_visible(timeout=LIMIT_MS)
    przyciski = [
        _lista(page).get_by_role("button", name="Importuj workflow", exact=True),
        *(kafelek.get_by_role("button", name=f"{akcja} workflow {WORKFLOW}", exact=True)
          for akcja in ("Eksportuj", "Duplikuj", "Usuń")),
    ]
    for przycisk in przyciski:
        expect(przycisk).to_be_visible()
        expect(przycisk).to_be_disabled()
    expect(_lista(page).get_by_text(BRAK_API)).to_be_visible()


# ---------------------------------------------------------------------------- stan runu

@pytest.mark.parametrize("status, napis", [("to_accept", "do odbioru"), ("failed", "nieudany")])
def test_kafelek_pokazuje_stan_i_czas_najnowszego_runu_tego_workflow(kokpit, status, napis):
    page = kokpit.page
    _zapisz_workflow(kokpit.repo, DRUGI)
    # starszy run jest aktywny (czeka na czlowieka), a i tak przegrywa z nowszym
    _zasiej_run(kokpit.projekt, WORKFLOW, "waiting", minut_temu=120)
    czas = _zasiej_run(kokpit.projekt, WORKFLOW, status, minut_temu=60)
    _zasiej_run(kokpit.projekt, DRUGI, "running", minut_temu=1)    # nowszy, ale innego workflow
    page.reload()

    kafelek = _kafelek(page, WORKFLOW)
    expect(kafelek).to_contain_text(f"Ostatni run: {napis}", timeout=LIMIT_MS)
    expect(kafelek).not_to_contain_text("gotow")
    znacznik = kafelek.locator("time")
    expect(znacznik).to_contain_text(czas.strftime("%Y-%m-%d %H:%M UTC"))
    assert datetime.fromisoformat(znacznik.get_attribute("datetime")) == czas
    expect(_kafelek(page, DRUGI)).to_contain_text("Ostatni run: w toku")


def test_workflow_bez_runu_w_tym_projekcie_ma_napis_nigdy_uruchamiany(kokpit):
    page = kokpit.page
    drugi = _zasiej_projekt(kokpit.repo_drugie, NAZWA_DRUGIEGO_PROJEKTU)
    _zasiej_run(drugi, WORKFLOW, "to_accept")    # ta sama nazwa, inny projekt
    page.reload()
    _wybor_projektu(page).select_option(label=NAZWA_PROJEKTU, timeout=LIMIT_MS)

    expect(_kafelek(page, WORKFLOW)).to_contain_text(NIGDY, timeout=LIMIT_MS)


@AWARIE
def test_nieudane_pobranie_runow_daje_stan_nieznany_a_nie_nigdy_uruchamiany(kokpit, awaria):
    page = kokpit.page
    page.route(RUNY, awaria([]))
    page.reload()

    kafelek = _kafelek(page, WORKFLOW)
    expect(kafelek).to_contain_text(NIEZNANY, timeout=LIMIT_MS)
    expect(kafelek).not_to_contain_text("nigdy uruchamiany")


def test_przed_odpowiedzia_o_runach_kafelek_nie_twierdzi_ze_nigdy_uruchamiany(kokpit):
    page = kokpit.page
    wstrzymane, pusc = _wstrzymaj(page, RUNY)
    page.reload()
    kafelek = _kafelek(page, WORKFLOW)
    expect(kafelek).to_be_visible(timeout=LIMIT_MS)
    expect(kafelek).not_to_contain_text("nigdy uruchamiany")

    pusc()

    expect(kafelek).to_contain_text(NIGDY, timeout=LIMIT_MS)


def test_gdy_lista_runow_jest_pelna_a_workflow_na_niej_brak_stan_jest_nieznany(kokpit):
    page = kokpit.page
    _zapisz_workflow(kokpit.repo, DRUGI)
    _zapelnij_liste_runow(kokpit.projekt, DRUGI)
    page.reload()

    expect(_kafelek(page, DRUGI)).to_contain_text("Ostatni run: nieudany", timeout=LIMIT_MS)
    expect(_kafelek(page, WORKFLOW)).to_contain_text(NIEZNANY)
    expect(_kafelek(page, WORKFLOW)).not_to_contain_text("nigdy uruchamiany")


def test_aktywny_run_starszy_niz_obciete_zakonczone_nie_jest_pokazany_jako_ostatni(kokpit):
    page = kokpit.page
    _zapisz_workflow(kokpit.repo, DRUGI)
    _zasiej_run(kokpit.projekt, WORKFLOW, "waiting", minut_temu=120)
    # nowszy od czekajacego, ale nie miesci sie na liscie: czekajacy i 99 nowszych ja wypelniaja
    _zasiej_run(kokpit.projekt, WORKFLOW, "to_accept", minut_temu=60)
    _zapelnij_liste_runow(kokpit.projekt, DRUGI, ile=LIMIT_LISTY_RUNOW - 1)
    page.reload()

    # drugi kafelek dowodzi, ze lista runow juz przyszla
    expect(_kafelek(page, DRUGI)).to_contain_text("Ostatni run: nieudany", timeout=LIMIT_MS)
    expect(_kafelek(page, WORKFLOW)).to_contain_text(NIEZNANY)
    expect(_kafelek(page, WORKFLOW)).not_to_contain_text("czeka")


def test_aktywny_run_nowszy_niz_najstarszy_zakonczony_na_pelnej_liscie_jest_pokazany(kokpit):
    page = kokpit.page
    _zapisz_workflow(kokpit.repo, DRUGI)
    _zapelnij_liste_runow(kokpit.projekt, DRUGI, ile=LIMIT_LISTY_RUNOW - 1, minut_temu=60)
    _zasiej_run(kokpit.projekt, WORKFLOW, "waiting", minut_temu=30)
    page.reload()

    expect(_kafelek(page, WORKFLOW)).to_contain_text("Ostatni run: czeka", timeout=LIMIT_MS)


# ---------------------------------------------------------------------- stany listy workflow

@AWARIE
def test_nieudane_pobranie_listy_workflow_to_blad_a_nie_pusta_lista(kokpit, awaria):
    page = kokpit.page
    page.route(LISTA_WORKFLOW, awaria([]))
    page.reload()

    expect(_lista(page)).to_contain_text(BLAD_LISTY, timeout=LIMIT_MS)
    expect(_lista(page)).not_to_contain_text(LISTA_PUSTA)


def test_projekt_bez_plikow_workflow_ma_wlasny_komunikat(kokpit):
    page = kokpit.page
    (kokpit.repo / ".cockpit" / "workflows" / f"{WORKFLOW}.yaml").unlink()
    page.reload()

    expect(_lista(page)).to_contain_text(LISTA_PUSTA, timeout=LIMIT_MS)


def test_bez_wybranego_projektu_lista_workflow_prosi_o_jego_wybor(kokpit):
    page = kokpit.page
    _zasiej_projekt(kokpit.repo_drugie, NAZWA_DRUGIEGO_PROJEKTU)
    page.reload()

    expect(_lista(page)).to_contain_text(LISTA_BEZ_PROJEKTU, timeout=LIMIT_MS)
    expect(_lista(page)).not_to_contain_text(LISTA_PUSTA)


def test_przy_runnerze_offline_lista_workflow_mowi_ze_jest_niedostepna(kokpit):
    page = kokpit.page
    page.route(RUNNERY, lambda r: r.fulfill(json=[]))
    page.reload()

    expect(_lista(page)).to_contain_text(LISTA_OFFLINE, timeout=LIMIT_SONDY_MS)
    expect(_lista(page)).not_to_contain_text(LISTA_PUSTA)


# ----------------------------------------------------------------------- Uruchom z kafelka

def test_uruchom_z_kafelka_z_ticketem_tworzy_run_wybranego_workflow(kokpit):
    page = kokpit.page
    _zapisz_workflow(kokpit.repo, DRUGI)    # dwa poprawne: nic nie wybiera sie samo
    page.reload()
    przed = _liczba_runow()

    _wybierz_z_kafelka(page, DRUGI)
    assert _liczba_runow() == przed, "kafelek otwiera okno, nie uruchamia"
    _wklej(page)
    _uruchom(page)

    run_id = _uruchomiony_run(page)
    assert _zapytaj_baze("SELECT workflow, project_id FROM run WHERE id = :id",
                         {"id": run_id}) == [(DRUGI, kokpit.projekt)]
    assert _polecenie_runu(kokpit.polecenia, run_id)["workflow"] == DRUGI


def test_workflow_z_kafelka_bez_ticketu_nie_uruchamia_niczego_takze_szkieletu(kokpit):
    page = kokpit.page
    page.reload()
    przed = _liczba_runow()

    _wybierz_z_kafelka(page, WORKFLOW)

    # zakladka "Wybierz z listy" bez identyfikatora: bez kafelka ten stan uruchamia `szkielet`
    expect(_zakladka(page, "Wybierz z listy")).to_have_attribute("aria-selected", "true")
    expect(page.get_by_text(BEZ_TICKETU)).to_be_visible(timeout=LIMIT_MS)
    expect(_przycisk_uruchom(page)).to_be_disabled()
    _przycisk_uruchom(page).click(force=True)
    page.wait_for_timeout(1_000)    # czas na ewentualny, bledny start
    assert _liczba_runow() == przed
    assert list(kokpit.polecenia.iterdir()) == []


def test_gdy_wybrany_z_kafelka_workflow_przestal_byc_dostepny_nie_rusza_zaden_inny(kokpit):
    page = kokpit.page
    _zapisz_workflow(kokpit.repo, DRUGI)
    page.reload()
    przed = _liczba_runow()
    _wybierz_z_kafelka(page, DRUGI)
    _wklej(page)
    expect(_przycisk_uruchom(page)).to_be_enabled(timeout=LIMIT_MS)

    # plik psuje sie po wyborze; powrot runnera kaze oknu pobrac liste od nowa,
    # a jedynym dostepnym zostaje inny workflow
    _zapisz_workflow(kokpit.repo, DRUGI, YAML_ZEPSUTY)
    page.route(RUNNERY, lambda r: r.fulfill(json=[]))
    expect(_lista(page)).to_contain_text(LISTA_OFFLINE, timeout=LIMIT_SONDY_MS)
    page.unroute(RUNNERY)

    # dowod, ze okno ma juz NOWA liste (offline tez nie ma listy, wiec sam komunikat to za malo)
    wybor = page.get_by_role("combobox", name="Workflow", exact=True)
    expect(wybor.locator(f"option[value='{DRUGI}'][disabled]")).to_have_count(
        1, timeout=LIMIT_PONOWNEGO_ONLINE_MS)
    komunikat = f"Wybrany workflow {DRUGI} jest niedostępny: wybierz inny kafelek."
    expect(page.get_by_text(komunikat)).to_be_visible(timeout=LIMIT_MS)
    expect(_przycisk_uruchom(page)).to_be_disabled()
    _przycisk_uruchom(page).click(force=True)
    page.wait_for_timeout(1_000)
    assert _liczba_runow() == przed
    assert list(kokpit.polecenia.iterdir()) == []

    # blokada nie jest trwala: wybor innego kafelka odblokowuje start tego, co wybrano
    _wybierz_z_kafelka(page, WORKFLOW)
    expect(page.get_by_text(komunikat)).to_have_count(0)
    _uruchom(page)
    run_id = _uruchomiony_run(page)
    assert _zapytaj_baze("SELECT workflow FROM run WHERE id = :id", {"id": run_id}) == [(WORKFLOW,)]


def test_zmiana_workflow_w_oknie_zastepuje_wybor_z_kafelka(kokpit):
    page = kokpit.page
    _zapisz_workflow(kokpit.repo, DRUGI)
    page.reload()
    _wybierz_z_kafelka(page, DRUGI)
    _wklej(page)

    page.get_by_role("combobox", name="Workflow", exact=True).select_option(value=WORKFLOW)

    expect(page.get_by_text(f"Wybrany workflow: {WORKFLOW}", exact=True)).to_be_visible(
        timeout=LIMIT_MS)
    _uruchom(page)
    run_id = _uruchomiony_run(page)
    assert _zapytaj_baze("SELECT workflow FROM run WHERE id = :id", {"id": run_id}) == [(WORKFLOW,)]


def test_zmiana_projektu_czysci_workflow_wybrany_z_kafelka(kokpit):
    page = kokpit.page
    _zasiej_projekt(kokpit.repo_drugie, NAZWA_DRUGIEGO_PROJEKTU)
    page.reload()
    _wybor_projektu(page).select_option(label=NAZWA_PROJEKTU, timeout=LIMIT_MS)
    _wybierz_z_kafelka(page, WORKFLOW)

    _wybor_projektu(page).select_option(label=NAZWA_DRUGIEGO_PROJEKTU)

    expect(_kafelek(page, WORKFLOW_DRUGIEGO)).to_be_visible(timeout=LIMIT_MS)
    expect(_kafelek(page, WORKFLOW)).to_have_count(0)
    expect(page.get_by_text("Wybrany workflow")).to_have_count(0)
    expect(page.get_by_text(BEZ_TICKETU)).to_have_count(0)
    # bez wyboru z kafelka wraca dotychczasowy start bez ticketu
    expect(_przycisk_uruchom(page)).to_be_enabled()
