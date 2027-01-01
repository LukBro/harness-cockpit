"""Sekcja Workflowy w przegladarce (HAR-212): kafelki, powod blokady, stan runu, Uruchom.

Kokpit i runner to prawdziwe procesy, workflow to pliki w repozytorium projektu, a powod
blokady liczy produkcyjny walidator. Silnik i dostawca ticketow to atrapy z test_wybor_ticketu.

Kontrakt z frontem:
- kafelki leza w `section` o nazwie "Lista workflow", kazdy to `article` o nazwie "Workflow <nazwa>";
- na kafelku: nazwa, "Kroki: N", "Ostatni run: <stan>" z elementem `time`, link i przyciski
  z nazwami dostepnymi jak w funkcjach nizej; napisy to stale tego modulu;
- po wyborze z kafelka okno uruchomienia pokazuje "Wybrany workflow: <nazwa>".

Eksport, import, duplikat i usuniecie (HAR-282): okna to panele boczne (`dialog` o nazwie jak
tytul), blad akcji to element `alert`, a skutek sprawdzamy w plikach repozytorium.
"""
from __future__ import annotations

import json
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
ZAJETA_NAZWA = "plik o tej nazwie juz istnieje"
BLAD_LISTY = "Nie udało się pobrać listy workflow"
LISTA_BEZ_PROJEKTU = "Wybierz projekt, aby zobaczyć workflow."
PASEK_OFFLINE = "Runner offline — tryb tylko do odczytu"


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


def _zero_workflow(page):
    return _lista(page).locator('[data-testid="stan-pusty"][data-stan="zero-workflow"]')


def _runner_przechodzi_offline(page, adres: str) -> None:
    """Ta sama lista runnerow co z kokpitu, tylko offline; pusta lista to "brak runnera"."""
    odpowiedz = page.context.request.get(f"{adres}/api/runners", timeout=LIMIT_MS)
    assert odpowiedz.status == 200, odpowiedz.text()
    runnery = [{**r, "online": False} for r in odpowiedz.json()]
    assert runnery
    page.route(RUNNERY, lambda r: r.fulfill(json=runnery))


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


# --------------------------------------------- eksport, import, duplikat, usuniecie (HAR-282)

def _plik_wf(repo: Path, nazwa: str) -> Path:
    return repo / ".cockpit" / "workflows" / f"{nazwa}.yaml"


def _skill(baza: Path, skill_id: str, nazwa: str | None = None) -> None:
    plik = baza / ".cockpit" / "skills" / skill_id / "SKILL.md"
    plik.parent.mkdir(parents=True)
    plik.write_text(
        f"---\nid: {skill_id}\nname: {nazwa or skill_id}\nrole: author\n---\nBrief.\n",
        encoding="utf-8")


def _panel(page, tytul: str):
    return page.get_by_role("dialog", name=tytul, exact=True)


def _przycisk(obszar, nazwa: str):
    return obszar.get_by_role("button", name=nazwa, exact=True)


def _akcja(page, akcja: str, nazwa: str) -> None:
    _przycisk(_kafelek(page, nazwa), f"{akcja} workflow {nazwa}").click(timeout=LIMIT_MS)


def _alert(page, tekst: str):
    return page.get_by_role("alert").filter(has_text=tekst)


def _zapytania(page, metoda: str, fragment: str) -> list[str]:
    """Adresy zadan `metoda` wyslanych od teraz, ktorych URL zawiera `fragment`."""
    wyslane: list[str] = []
    page.on("request", lambda z: wyslane.append(z.url)
            if z.method == metoda and fragment in z.url else None)
    return wyslane


def _otworz_import(page):
    _przycisk(_lista(page), "Importuj workflow").click(timeout=LIMIT_MS)
    panel = _panel(page, "Import workflow")
    expect(panel).to_be_visible(timeout=LIMIT_MS)
    return panel


def _plik_eksportu(nazwa: str, tresc: str, skille=()) -> dict:
    cialo = json.dumps({"name": nazwa, "tresc": tresc, "skille": list(skille)})
    return {"name": f"{nazwa}.workflow.json", "mimeType": "application/json",
            "buffer": cialo.encode()}


def test_eksport_i_import_w_drugim_projekcie_pokazuje_braki_i_zapisuje_dopiero_po_potwierdzeniu(
    kokpit, tmp_path
):
    page = kokpit.page
    nazwa = "przenoszony"
    zrodlo = _plik_wf(kokpit.repo, nazwa)
    zrodlo.write_text(
        f"# komentarz\nname: {nazwa}\nsteps:\n"
        "  a: {skill: tylko-zrodlo}\n  b: {skill: ocen-plan}\n  c: {skill: nigdzie}\n"
        "  d: {skill: w-obu}\n")
    for skill, baza in (("tylko-zrodlo", kokpit.repo), ("w-obu", kokpit.repo),
                        ("w-obu", kokpit.repo_drugie)):
        _skill(baza, skill)
    _skill(tmp_path / "runner" / "dom", "ocen-plan", "Oceń plan")
    _zasiej_projekt(kokpit.repo_drugie, NAZWA_DRUGIEGO_PROJEKTU)
    page.reload()
    _wybor_projektu(page).select_option(label=NAZWA_PROJEKTU, timeout=LIMIT_MS)

    with page.expect_download(timeout=LIMIT_MS) as pobranie:
        _akcja(page, "Eksportuj", nazwa)
    assert pobranie.value.suggested_filename == f"{nazwa}.workflow.json"
    eksport = tmp_path / f"{nazwa}.workflow.json"
    pobranie.value.save_as(eksport)
    dane = json.loads(eksport.read_text())
    assert set(dane) == {"name", "tresc", "skille"}
    assert (dane["name"], dane["tresc"]) == (nazwa, zrodlo.read_text())
    assert "Brief." not in eksport.read_text() and "SKILL.md" not in eksport.read_text()
    assert {"id": "ocen-plan", "nazwa": "Oceń plan"} in dane["skille"]

    _wybor_projektu(page).select_option(label=NAZWA_DRUGIEGO_PROJEKTU)
    expect(_kafelek(page, WORKFLOW_DRUGIEGO)).to_be_visible(timeout=LIMIT_MS)
    cel = _plik_wf(kokpit.repo_drugie, nazwa)
    panel = _otworz_import(page)
    panel.get_by_label("Plik eksportu").set_input_files(eksport)
    expect(panel.get_by_label("Nazwa w projekcie")).to_have_value(nazwa, timeout=LIMIT_MS)
    expect(_przycisk(panel, "Zapisz w projekcie")).to_have_count(0)
    _przycisk(panel, "Sprawdź braki").click()

    expect(panel.get_by_text("Brakujące skille")).to_be_visible(timeout=LIMIT_MS)
    expect(panel.get_by_text(
        "Oceń plan: jest w rejestrze globalnym — można skopiować do .cockpit/skills projektu",
        exact=True)).to_be_visible()
    for skill in ("nigdzie", "tylko-zrodlo"):
        expect(panel.get_by_text(f"{skill}: nie ma go nigdzie", exact=True)).to_be_visible()
    expect(panel).not_to_contain_text("w-obu")
    expect(panel.get_by_role("listitem").filter(has_text="nigdzie:")).not_to_contain_text("skopiować")
    assert not cel.exists(), "sprawdzenie brakow nie moze niczego zapisac"

    _przycisk(panel, "Zapisz w projekcie").click()

    expect(_kafelek(page, nazwa)).to_be_visible(timeout=LIMIT_MS)
    assert cel.read_bytes() == zrodlo.read_bytes()


def test_zmiana_nazwy_albo_pliku_kasuje_wynik_sprawdzenia_brakow(kokpit):
    page = kokpit.page
    page.reload()
    panel = _otworz_import(page)
    bez_skilli = "steps:\n  sprawdz: {system: check, capability: smoke}\n"
    komplet = panel.get_by_text(
        "Projekt ma wszystkie skille, do których odwołuje się workflow.", exact=True)
    zapisz = _przycisk(panel, "Zapisz w projekcie")

    panel.get_by_label("Plik eksportu").set_input_files(_plik_eksportu("pierwszy", bez_skilli))
    _przycisk(panel, "Sprawdź braki").click(timeout=LIMIT_MS)
    expect(komplet).to_be_visible(timeout=LIMIT_MS)
    expect(zapisz).to_be_visible()
    panel.get_by_label("Nazwa w projekcie").fill("inna")
    expect(zapisz).to_have_count(0)
    expect(komplet).to_have_count(0)

    _przycisk(panel, "Sprawdź braki").click()
    expect(zapisz).to_be_visible(timeout=LIMIT_MS)
    panel.get_by_label("Plik eksportu").set_input_files(_plik_eksportu("drugi", bez_skilli))
    expect(zapisz).to_have_count(0)
    expect(komplet).to_have_count(0)

    _przycisk(panel, "Anuluj").click()
    expect(panel).to_be_hidden(timeout=LIMIT_MS)
    for nazwa in ("pierwszy", "inna", "drugi"):
        assert not _plik_wf(kokpit.repo, nazwa).exists()


@pytest.mark.parametrize("zawartosc", [
    b"to nie json", b"[]", b'{"name": 1, "tresc": "x", "skille": []}',
    b'{"name": "x", "skille": []}',
], ids=["nie_json", "lista", "nazwa_liczba", "brak_tresci"])
def test_plik_ktory_nie_jest_eksportem_daje_blad_bez_zadnego_zapytania(kokpit, zawartosc):
    page = kokpit.page
    page.reload()
    wyslane = _zapytania(page, "POST", "/api/workflow-import")
    panel = _otworz_import(page)

    panel.get_by_label("Plik eksportu").set_input_files(
        {"name": "x.workflow.json", "mimeType": "application/json", "buffer": zawartosc})

    expect(_alert(page, "To nie jest plik eksportu workflow.")).to_be_visible(timeout=LIMIT_MS)
    expect(_przycisk(panel, "Zapisz w projekcie")).to_have_count(0)
    assert wyslane == []


def test_import_pod_zajeta_nazwe_pokazuje_powod_a_plik_zostaje_bajt_w_bajt(kokpit):
    page = kokpit.page
    page.reload()
    przed = _plik_wf(kokpit.repo, WORKFLOW).read_bytes()
    panel = _otworz_import(page)
    panel.get_by_label("Plik eksportu").set_input_files(
        _plik_eksportu(WORKFLOW, "steps:\n  inny: {system: check, capability: smoke}\n"))
    _przycisk(panel, "Sprawdź braki").click(timeout=LIMIT_MS)

    _przycisk(panel, "Zapisz w projekcie").click(timeout=LIMIT_MS)

    expect(_alert(page, ZAJETA_NAZWA)).to_be_visible(timeout=LIMIT_MS)
    assert _plik_wf(kokpit.repo, WORKFLOW).read_bytes() == przed


def test_duplikat_tworzy_kopie_pod_nowa_nazwa_a_anulowanie_i_zajeta_nazwa_niczego(kokpit):
    page = kokpit.page
    page.reload()
    oryginal = _plik_wf(kokpit.repo, WORKFLOW)
    przed = oryginal.read_bytes()
    tytul = f"Duplikuj workflow {WORKFLOW}"

    _akcja(page, "Duplikuj", WORKFLOW)
    _panel(page, tytul).get_by_label("Nazwa kopii").fill("niechciana")
    _przycisk(_panel(page, tytul), "Anuluj").click()
    expect(_panel(page, tytul)).to_be_hidden(timeout=LIMIT_MS)
    assert not _plik_wf(kokpit.repo, "niechciana").exists()

    _akcja(page, "Duplikuj", WORKFLOW)
    _panel(page, tytul).get_by_label("Nazwa kopii").fill(WORKFLOW)
    _przycisk(_panel(page, tytul), "Utwórz kopię").click()
    expect(_alert(page, ZAJETA_NAZWA)).to_be_visible(timeout=LIMIT_MS)
    assert oryginal.read_bytes() == przed

    _panel(page, tytul).get_by_label("Nazwa kopii").fill("kopia")
    _przycisk(_panel(page, tytul), "Utwórz kopię").click()
    expect(_kafelek(page, "kopia")).to_be_visible(timeout=LIMIT_MS)
    assert _plik_wf(kokpit.repo, "kopia").read_text() == oryginal.read_text().replace(
        f"name: {WORKFLOW}", 'name: "kopia"')
    assert oryginal.read_bytes() == przed


def test_usuniecie_workflow_wymaga_potwierdzenia(kokpit):
    page = kokpit.page
    page.reload()
    plik = _plik_wf(kokpit.repo, WORKFLOW)
    wyslane = _zapytania(page, "DELETE", "/api/workflows/")
    tytul = f"Usunąć workflow {WORKFLOW}?"

    _akcja(page, "Usuń", WORKFLOW)
    panel = _panel(page, tytul)
    expect(panel).to_contain_text(
        f"Plik .cockpit/workflows/{WORKFLOW}.yaml zostanie skasowany z repozytorium. "
        "Niezacommitowanych zmian nie da się odzyskać.", timeout=LIMIT_MS)
    _przycisk(panel, "Anuluj").click()
    expect(panel).to_be_hidden(timeout=LIMIT_MS)
    assert plik.exists()
    assert wyslane == []

    _akcja(page, "Usuń", WORKFLOW)
    _przycisk(_panel(page, tytul), "Usuń plik").click()

    expect(_zero_workflow(page)).to_be_visible(timeout=LIMIT_MS)
    assert not plik.exists()


@pytest.mark.parametrize(("cialo", "napis"), [
    ({"detail": "odmowa z kokpitu"}, "odmowa z kokpitu"),
    ({"detail": [{"msg": "x"}]}, "błąd 500"),
], ids=["opis", "opis_nie_jest_napisem"])
def test_nieudana_akcja_na_workflow_pokazuje_powod_w_komunikacie_bledu(kokpit, cialo, napis):
    page = kokpit.page
    page.reload()
    page.route(re.compile(r"/api/workflows/[^/]+\?"),
               lambda r: r.fulfill(status=500, json=cialo) if r.request.method == "DELETE"
               else r.continue_())

    _akcja(page, "Usuń", WORKFLOW)
    _przycisk(_panel(page, f"Usunąć workflow {WORKFLOW}?"), "Usuń plik").click()

    expect(_alert(page, napis)).to_be_visible(timeout=LIMIT_MS)
    assert _plik_wf(kokpit.repo, WORKFLOW).exists()


def test_import_jest_dostepny_tylko_z_wybranym_projektem_i_runnerem_online(kokpit):
    page = kokpit.page
    _zasiej_projekt(kokpit.repo_drugie, NAZWA_DRUGIEGO_PROJEKTU)
    page.reload()
    przycisk = _przycisk(_lista(page), "Importuj workflow")
    expect(_lista(page)).to_contain_text(LISTA_BEZ_PROJEKTU, timeout=LIMIT_MS)
    expect(przycisk).to_be_disabled()

    _wybor_projektu(page).select_option(label=NAZWA_PROJEKTU)
    expect(przycisk).to_be_enabled(timeout=LIMIT_MS)

    _runner_przechodzi_offline(page, kokpit.adres)
    expect(page.get_by_text(PASEK_OFFLINE)).to_be_visible(timeout=LIMIT_SONDY_MS)
    expect(przycisk).to_be_disabled()


def test_workflow_ze_zla_nazwa_pliku_pokazuje_dlaczego_nie_ma_powodu_blokady(kokpit):
    page = kokpit.page
    zla = "zla nazwa"
    _zapisz_workflow(kokpit.repo, zla, YAML_ZEPSUTY)
    page.reload()

    kafelek = _kafelek(page, zla)
    expect(kafelek).to_contain_text(
        "nazwa workflow musi byc nazwa pliku", timeout=LIMIT_MS)
    expect(kafelek).not_to_contain_text(BEZ_POWODU)
    expect(_uruchom_z_kafelka(page, zla)).to_be_disabled()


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
    expect(_lista(page).get_by_test_id("stan-pusty")).to_have_count(0)


def test_projekt_bez_plikow_workflow_proponuje_zaczac_od_szablonu(kokpit):
    page = kokpit.page
    (kokpit.repo / ".cockpit" / "workflows" / f"{WORKFLOW}.yaml").unlink()
    page.reload()

    expect(_zero_workflow(page)).to_be_visible(timeout=LIMIT_MS)


def test_bez_wybranego_projektu_lista_workflow_prosi_o_jego_wybor(kokpit):
    page = kokpit.page
    _zasiej_projekt(kokpit.repo_drugie, NAZWA_DRUGIEGO_PROJEKTU)
    page.reload()

    expect(_lista(page)).to_contain_text(LISTA_BEZ_PROJEKTU, timeout=LIMIT_MS)
    expect(_lista(page).get_by_test_id("stan-pusty")).to_have_count(0)


def test_przy_runnerze_offline_lista_workflow_pokazuje_stan_runner_offline(kokpit):
    page = kokpit.page
    _runner_przechodzi_offline(page, kokpit.adres)
    page.reload()

    expect(_lista(page).locator('[data-testid="stan-pusty"][data-stan="runner-offline"]')
           ).to_be_visible(timeout=LIMIT_SONDY_MS)
    expect(_zero_workflow(page)).to_have_count(0)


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
    _runner_przechodzi_offline(page, kokpit.adres)
    expect(page.get_by_text(PASEK_OFFLINE)).to_be_visible(timeout=LIMIT_SONDY_MS)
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
