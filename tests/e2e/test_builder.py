"""Builder: kanwa workflow w prawdziwej przegladarce (HAR-196).

Kokpit i runner to prawdziwe procesy, skille i workflow to pliki w repozytorium projektu,
katalog skilli trafia do bazy przez produkcyjne "Odśwież", a walidacje liczy produkcyjny walidator.
Zmiany sprawdzamy w danych: odpowiedz API i plik YAML na dysku, nie sam widok.

Kontrakt z frontem:
- paleta: `paleta-skill-<skillId>`; kanwa: `kanwa`; wezel: `.react-flow__node[data-id=<krok>]`
  z `wezel-<krok>` w srodku; id kroku z palety to id skilla;
- uchwyty: `wyjscie-<krok>`, `wejscie-<krok>`; krawedz: `.react-flow__edge[data-id="<od>-><do>"]`;
- port wejscia `port-<krok>-<artefakt>` (`data-brak="true"`), wezel pominiety `data-pominiety="true"`;
- "Zapisz", po udanym zapisie "Zapisano"; pasek `stan-walidacji`; wejscie wprost na /builder:
  pole "Nazwa workflow" i "Otwórz" (nowy albo istniejacy plik).
"""
from __future__ import annotations

import re
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import expect
from ruamel.yaml import YAML
from sqlalchemy import select

from cockpit.db.models import Membership, RolaWZespole, Run, RunStatus, User
from test_zespol import (
    DANE_A,
    DANE_B,
    NAZWA_A,
    NAZWA_B,
    _aktywny_w_przelaczniku,
    _druga_karta_przelacza_na,
    _dwa_zespoly,
    _otworz_zespol,
    _przelacz_na,
    _przelacznik,
    _rola,
    _w_bazie,
    _zespoly_sesji,
)
from test_wybor_ticketu import (
    NAZWA_PROJEKTU,
    _repozytorium,
    _rozwin_definicje,
    _runner,
    _zasiej_projekt,
)

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

LIMIT_MS = 5_000
LIMIT_KLATKI_MS = 100      # p95 odstepu klatek przy przeciaganiu; 10 kl./s, zapas na 2 rdzenie CI
MIN_PROBEK_KLATEK = 20
TOLERANCJA_PX = 0.5        # "co do piksela": tylko zaokraglenia zapisu transform w CSS
KOLOR_BLEDU = "rgb(165, 32, 26)"   # --fail
NIEZNANY_WYNIK = re.compile("Nie wiadomo, czy plik zapisano")

# id skilla -> (rola, consumes, produces, needs)
SKILLE = {
    "zbieracz": ("gatherer", [], ["gather.md"], []),
    "planista": ("author", ["gather.md"], ["plan"], []),
    "programista": ("executor", ["plan"], ["diff.patch"], []),
    "recenzent": ("reviewer", ["diff.patch"], ["werdykt.json"], []),
    "raport": ("executor", ["werdykt.json"], ["raport.md"], []),
    # `plan` jest podciagiem `plan-testow`: dopasowanie podciagiem zaczerwieni zly port
    "weryfikator": ("reviewer", ["plan", "plan-testow"], ["ocena.md"], []),
    "tester-e2e": ("executor", [], ["e2e.md"], ["e2e"]),
    "tester-smoke": ("executor", [], ["smoke.md"], ["smoke"]),
}
PIATKA = ["zbieracz", "planista", "programista", "recenzent", "raport"]
# miejsca upuszczenia na kanwie, z dala od siebie (wezel ma 200x76)
MIEJSCA = [(40, 40), (340, 40), (640, 40), (40, 240), (340, 240)]


# --------------------------------------------------------------------------- pomocnicze

def _zapisz_skill(repo: Path, id_: str) -> None:
    rola, consumes, produces, needs = SKILLE[id_]
    plik = repo / ".cockpit" / "skills" / id_ / "SKILL.md"
    plik.parent.mkdir(parents=True)
    plik.write_text(
        f"---\nid: {id_}\nname: Skill {id_}\nrole: {rola}\nconsumes: {consumes}\n"
        f"produces: {produces}\nneeds: {needs}\n---\nBrief.\n", encoding="utf-8")


def _plik(repo: Path, nazwa: str) -> Path:
    return repo / ".cockpit" / "workflows" / f"{nazwa}.yaml"


def _kroki_z_pliku(plik: Path) -> dict:
    return YAML(typ="safe").load(plik.read_text(encoding="utf-8"))["steps"]


@pytest.fixture
def builder(adres_kokpitu, token_runnera, tmp_path, request):
    """Projekt ze skillami (capability tylko `smoke`), runner i zalogowana strona z katalogiem."""
    repo = _repozytorium(tmp_path / "projekt", "start")
    for id_ in SKILLE:
        _zapisz_skill(repo, id_)
    projekt = _zasiej_projekt(repo, NAZWA_PROJEKTU)
    with _runner(adres_kokpitu, token_runnera, tmp_path / "runner", [repo]):
        page = request.getfixturevalue("zalogowana_strona")
        page.set_viewport_size({"width": 1600, "height": 1000})
        _rozwin_definicje(page)
        odswiez = page.get_by_role("region", name="Definicje").get_by_role(
            "button", name="Odśwież", exact=True)
        with page.expect_response("**/api/katalog/odswiez", timeout=LIMIT_MS * 2) as odpowiedz:
            odswiez.click()
        assert odpowiedz.value.status == 200, odpowiedz.value.text()
        skille = page.request.get(f"{adres_kokpitu}/api/skills?project={projekt}").json()
        assert {s["id"]: s["problem"] for s in skille["skille"]} == dict.fromkeys(SKILLE), skille
        yield SimpleNamespace(page=page, adres=adres_kokpitu, repo=repo, projekt=projekt)


def _otworz(b, nazwa: str) -> None:
    b.page.goto(f"{b.adres}/builder")
    b.page.get_by_label("Nazwa workflow").fill(nazwa)
    b.page.get_by_role("button", name="Otwórz", exact=True).click()
    expect(b.page.get_by_test_id("kanwa")).to_be_visible(timeout=LIMIT_MS)
    expect(b.page.get_by_test_id("paleta-skill-zbieracz")).to_be_visible(timeout=LIMIT_MS)


def _wezel(page, krok: str):
    return page.locator(f'.react-flow__node[data-id="{krok}"]')


def _krawedz(page, od: str, do: str):
    return page.locator(f'.react-flow__edge[data-id="{od}->{do}"]')


def _upusc(page, skill: str, miejsce: tuple[int, int]) -> None:
    page.get_by_test_id(f"paleta-skill-{skill}").drag_to(
        page.get_by_test_id("kanwa"), target_position={"x": miejsce[0], "y": miejsce[1]})
    expect(_wezel(page, skill)).to_be_visible(timeout=LIMIT_MS)


def _srodek(lokator) -> tuple[float, float]:
    r = lokator.bounding_box()
    assert r is not None, f"element niewidoczny: {lokator}"
    return r["x"] + r["width"] / 2, r["y"] + r["height"] / 2


def _przeciagnij(page, skad: tuple[float, float], dokad: tuple[float, float]) -> None:
    page.mouse.move(*skad)
    page.mouse.down()
    page.mouse.move(*dokad, steps=12)
    page.mouse.up()


def _polacz(page, od: str, do: str) -> None:
    _przeciagnij(page, _srodek(page.get_by_test_id(f"wyjscie-{od}")),
                 _srodek(page.get_by_test_id(f"wejscie-{do}")))


def _przesun(page, krok: str, dx: int, dy: int) -> None:
    x, y = _srodek(page.get_by_test_id(f"wezel-{krok}"))
    _przeciagnij(page, (x, y), (x + dx, y + dy))


def _polozenie(page, krok: str) -> tuple[float, float]:
    """Wspolrzedne flow wezla (transform), niezalezne od przesuniecia i zoomu widoku."""
    transform = _wezel(page, krok).evaluate("e => e.style.transform")
    m = re.search(r"translate\((-?[\d.]+)px,\s*(-?[\d.]+)px\)", transform)
    assert m, f"wezel {krok} bez pozycji: {transform!r}"
    return float(m[1]), float(m[2])


def _przycisk_zapisz(page):
    return page.get_by_role("button", name="Zapisz", exact=True)


def _zapisz_z_odpowiedzia(page):
    with page.expect_response(
        lambda o: o.request.method == "PUT" and "/structure" in o.url, timeout=LIMIT_MS
    ) as odpowiedz:
        _przycisk_zapisz(page).click()
    return odpowiedz.value


def _zapisz(page) -> None:
    odpowiedz = _zapisz_z_odpowiedzia(page)
    assert odpowiedz.status == 200, odpowiedz.text()
    expect(page.get_by_text("Zapisano", exact=True)).to_be_visible(timeout=LIMIT_MS)


def _z_api(b, nazwa: str) -> dict:
    odpowiedz = b.page.request.get(f"{b.adres}/api/workflows/{nazwa}?project={b.projekt}")
    assert odpowiedz.status == 200, odpowiedz.text()
    return odpowiedz.json()


def _needs(b, nazwa: str) -> dict[str, tuple[str, list[str]]]:
    return {k["id"]: (k["skill"], sorted(k["needs"])) for k in _z_api(b, nazwa)["kroki"]}


def _ustaw_fanout(page, krok: str, wartosc: int) -> None:
    page.get_by_test_id(f"wezel-{krok}").click()
    pole = page.get_by_label("Równolegle (fan-out)")
    pole.fill(str(wartosc))
    pole.press("Tab")
    expect(page.get_by_test_id(f"wezel-{krok}")).to_contain_text(f"×{wartosc}", timeout=LIMIT_MS)


def _kolory(lokator) -> list[str]:
    """Kolory tekstu, tla i ramek elementu z potomkami (tylko widoczne ramki)."""
    return lokator.evaluate(
        "e => [e, ...e.querySelectorAll('*')].flatMap(x => { const s = getComputedStyle(x);"
        " return [s.color, s.backgroundColor,"
        " ...(parseFloat(s.borderTopWidth) > 0 ? [s.borderTopColor] : [])]; })")


# --------------------------------------------------------------------------- kryteria

def test_piec_skilli_przeciagnietych_i_polaczonych_mysza_zapisuje_sie_jako_piec_krokow_z_needs(
    builder,
):
    page = builder.page
    _otworz(builder, "piatka")

    for skill, miejsce in zip(PIATKA, MIEJSCA, strict=True):
        _upusc(page, skill, miejsce)
    for od, do in zip(PIATKA, PIATKA[1:], strict=False):
        _polacz(page, od, do)
        expect(_krawedz(page, od, do)).to_have_count(1, timeout=LIMIT_MS)
    _zapisz(page)

    oczekiwane = {s: (s, [] if i == 0 else [PIATKA[i - 1]]) for i, s in enumerate(PIATKA)}
    assert _needs(builder, "piatka") == oczekiwane
    assert set(_kroki_z_pliku(_plik(builder.repo, "piatka"))) == set(PIATKA)


def test_polaczenia_zamykajacego_cykl_ani_petli_na_siebie_nie_da_sie_narysowac(builder):
    page = builder.page
    _otworz(builder, "bez-cyklu")
    for skill, miejsce in zip(PIATKA, MIEJSCA, strict=True):
        _upusc(page, skill, miejsce)
    for od, do in zip(PIATKA, PIATKA[1:], strict=False):
        _polacz(page, od, do)
        expect(_krawedz(page, od, do)).to_have_count(1, timeout=LIMIT_MS)

    # oba uchwyty kazdej proby utworzyly juz krawedz w lancuchu, wiec gest na nich dziala
    _polacz(page, "recenzent", "planista")     # cykl przechodni
    _polacz(page, "planista", "planista")      # petla na siebie
    # kontrola dodatnia: ten sam gest tworzy legalna krawedz
    _polacz(page, "zbieracz", "programista")

    expect(_krawedz(page, "zbieracz", "programista")).to_have_count(1, timeout=LIMIT_MS)
    expect(page.locator(".react-flow__edge")).to_have_count(5)
    _zapisz(page)
    assert _needs(builder, "bez-cyklu") == {
        "zbieracz": ("zbieracz", []),
        "planista": ("planista", ["zbieracz"]),
        "programista": ("programista", ["planista", "zbieracz"]),
        "recenzent": ("recenzent", ["programista"]),
        "raport": ("raport", ["recenzent"]),
    }


def test_brakujacy_artefakt_czerwieni_port_z_jego_nazwa_od_razu_po_wczytaniu(builder):
    _plik(builder.repo, "brak-planu").write_text(
        "name: brak-planu\nsteps:\n"
        "  zbierz: {skill: zbieracz}\n"
        "  plan: {skill: planista, needs: [zbierz]}\n"
        "  sprawdz: {skill: weryfikator, needs: [plan]}\n", encoding="utf-8")
    page = builder.page

    _otworz(builder, "brak-planu")   # zadnej akcji po wczytaniu

    port = page.get_by_test_id("port-sprawdz-plan-testow")
    expect(port).to_have_attribute("data-brak", "true", timeout=LIMIT_MS)
    expect(port).to_contain_text("plan-testow")
    assert KOLOR_BLEDU in _kolory(port), f"port nie jest czerwony: {_kolory(port)}"
    spelniony = page.get_by_test_id("port-sprawdz-plan")
    expect(spelniony).to_be_visible()
    expect(spelniony).not_to_have_attribute("data-brak", "true")
    assert KOLOR_BLEDU not in _kolory(spelniony), "port ze zrodlem nie moze byc czerwony"
    expect(page.get_by_test_id("stan-walidacji")).to_contain_text("błędy: 1")
    expect(page.get_by_role("button", name="Waliduj")).to_have_count(0)


def test_czerwony_port_upuszczonego_skilla_znika_po_podlaczeniu_zrodla_artefaktu(builder):
    page = builder.page
    _otworz(builder, "na-zywo")
    _upusc(page, "zbieracz", MIEJSCA[0])
    _upusc(page, "planista", MIEJSCA[1])
    port = page.get_by_test_id("port-planista-gather.md")
    expect(port).to_have_attribute("data-brak", "true", timeout=LIMIT_MS)

    _polacz(page, "zbieracz", "planista")

    expect(port).not_to_have_attribute("data-brak", "true", timeout=LIMIT_MS)
    expect(page.get_by_test_id("stan-walidacji")).to_contain_text("bez błędów", timeout=LIMIT_MS)


def test_skill_wymagajacy_e2e_w_projekcie_bez_e2e_jest_wyszarzony_jako_pominiety(builder):
    page = builder.page
    _otworz(builder, "bez-e2e")

    _upusc(page, "tester-e2e", MIEJSCA[0])
    _upusc(page, "tester-smoke", MIEJSCA[1])

    pominiety = page.get_by_test_id("wezel-tester-e2e")
    aktywny = page.get_by_test_id("wezel-tester-smoke")
    expect(pominiety).to_have_attribute("data-pominiety", "true", timeout=LIMIT_MS)
    expect(pominiety).to_contain_text("skipped: brak e2e")
    expect(aktywny).not_to_have_attribute("data-pominiety", "true")
    expect(aktywny).not_to_contain_text("skipped")
    # sam napis nie wystarcza: pominiety nie moze wygladac jak aktywny
    page.get_by_test_id("kanwa").click(position={"x": 700, "y": 300})   # bez zaznaczenia
    styl = ("e => { const s = getComputedStyle(e);"
            " return [s.backgroundColor, s.opacity, s.borderTopStyle, s.filter]; }")
    assert pominiety.evaluate(styl) != aktywny.evaluate(styl)


def test_po_zapisie_i_ponownym_wczytaniu_wszystkie_wezly_wracaja_w_to_samo_miejsce(builder):
    page = builder.page
    _otworz(builder, "uklad")
    for skill, miejsce in zip(PIATKA, MIEJSCA, strict=True):
        _upusc(page, skill, miejsce)
    przed_przesunieciem = _polozenie(page, "planista")
    _przesun(page, "planista", 137, 53)
    assert _polozenie(page, "planista") != przed_przesunieciem, "wezel sie nie przesunal"
    przed = {s: _polozenie(page, s) for s in PIATKA}
    assert len(set(przed.values())) == len(PIATKA)
    _zapisz(page)

    zapisane = _z_api(builder, "uklad")["pozycje"]
    assert set(zapisane) == set(PIATKA)
    for krok, (x, y) in przed.items():
        assert (zapisane[krok]["x"], zapisane[krok]["y"]) == pytest.approx(
            (x, y), abs=TOLERANCJA_PX), krok

    _otworz(builder, "uklad")

    for krok, polozenie in przed.items():
        expect(_wezel(page, krok)).to_be_visible(timeout=LIMIT_MS)
        assert _polozenie(page, krok) == pytest.approx(polozenie, abs=TOLERANCJA_PX), krok


def test_przy_trzydziestu_wezlach_przeciaganie_wezla_nie_przycina(builder):
    kroki = "".join(f"  k{i}: {{skill: zbieracz}}\n" for i in range(30))
    pozycje = "".join(
        f"  k{i}: {{x: {i % 6 * 240}, y: {i // 6 * 120}}}\n" for i in range(30))
    _plik(builder.repo, "trzydziesci").write_text(
        f"name: trzydziesci\nsteps:\n{kroki}positions:\n{pozycje}", encoding="utf-8")
    page = builder.page
    _otworz(builder, "trzydziesci")
    expect(page.locator(".react-flow__node")).to_have_count(30, timeout=LIMIT_MS)
    przed = _polozenie(page, "k7")
    x, y = _srodek(page.get_by_test_id("wezel-k7"))
    page.mouse.move(x, y)
    page.mouse.down()
    page.evaluate(
        "() => { window.__klatki = []; const t = (c) => { window.__klatki.push(c);"
        " if (window.__klatki.length < 2000) requestAnimationFrame(t); };"
        " requestAnimationFrame(t); }")

    for i in range(1, 41):
        page.mouse.move(x + i * 4, y + i * 2)
        page.wait_for_timeout(16)

    klatki = page.evaluate("() => window.__klatki.slice()")
    page.mouse.up()
    assert _polozenie(page, "k7") != przed, "wezel sie nie przesunal"
    odstepy = sorted(b - a for a, b in zip(klatki, klatki[1:], strict=False))
    assert len(odstepy) >= MIN_PROBEK_KLATEK, f"za malo probek: {len(odstepy)}"
    p95 = odstepy[int(len(odstepy) * 0.95)]
    assert p95 < LIMIT_KLATKI_MS, f"p95 klatki {p95:.0f} ms"


# --------------------------------------------------------------------------- utrata danych

WORKFLOW_Z_POLAMI_SPOZA_PANELU = """name: pelny
steps:
  zbierz: {skill: zbieracz, budget_usd: 1.5, max_turns: 7}
  plan: {skill: planista, needs: [zbierz], require_distinct_vendors: true, optional: true}
  kod: {skill: programista, needs: [plan], on_fail: {retry: plan, max: 2}}
  popsuty: {skill: zbieracz, fanout: "3"}
  testy: {system: check, capability: smoke, needs: [kod, popsuty]}
positions:
  zbierz: {x: 0, y: 0}
  plan: {x: 280, y: 0}
  kod: {x: 560, y: 0}
  popsuty: {x: 0, y: 200}
  testy: {x: 280, y: 200}
"""


def test_zapis_z_kanwy_zachowuje_pola_i_kroki_ktorych_panel_nie_edytuje(builder):
    plik = _plik(builder.repo, "pelny")
    plik.write_text(WORKFLOW_Z_POLAMI_SPOZA_PANELU, encoding="utf-8")
    oczekiwane = _kroki_z_pliku(plik)
    oczekiwane["plan"]["fanout"] = 2
    page = builder.page
    _otworz(builder, "pelny")
    expect(_wezel(page, "testy")).to_be_visible(timeout=LIMIT_MS)

    _ustaw_fanout(page, "plan", 2)
    _zapisz(page)

    assert _kroki_z_pliku(plik) == oczekiwane


def test_zapis_po_zmianie_pliku_poza_kokpitem_dostaje_odmowe_i_nie_nadpisuje_go(builder):
    plik = _plik(builder.repo, "wspolny")
    plik.write_text("name: wspolny\nsteps:\n  zbierz: {skill: zbieracz}\n", encoding="utf-8")
    page = builder.page
    _otworz(builder, "wspolny")
    expect(_wezel(page, "zbierz")).to_be_visible(timeout=LIMIT_MS)
    cudza = plik.read_bytes() + b"  plan: {skill: planista, needs: [zbierz]}\n"
    plik.write_bytes(cudza)
    _ustaw_fanout(page, "zbierz", 2)

    assert _zapisz_z_odpowiedzia(page).status == 409

    komunikat = page.get_by_text(re.compile("zmieni", re.I)).locator("visible=true").first
    expect(komunikat).to_be_visible(timeout=LIMIT_MS)
    assert plik.read_bytes() == cudza
    # drugi klik (jesli front go pozwala): nie moze po cichu pobrac nowej wersji i nadpisac pliku
    if _przycisk_zapisz(page).is_enabled():
        assert _zapisz_z_odpowiedzia(page).status == 409
        assert plik.read_bytes() == cudza
    expect(page.get_by_text("Zapisano", exact=True)).to_have_count(0)
    # jawna odmowa serwera: wynik zapisu jest znany
    expect(page.get_by_text(re.compile("^Nie zapisano"))).to_be_visible()
    expect(page.get_by_text(NIEZNANY_WYNIK)).to_have_count(0)


# ------------------------------------------------------- niezapisane zmiany i poprawki frontu

PARA = ("name: {nazwa}\nsteps:\n  zbierz: {{skill: zbieracz}}\n"
        "  plan: {{skill: planista, needs: [zbierz]}}\n")


def _para(b, nazwa: str, reszta: str = "") -> Path:
    plik = _plik(b.repo, nazwa)
    plik.write_text(PARA.format(nazwa=nazwa) + reszta, encoding="utf-8")
    return plik


def _otworz_pare(b, nazwa: str) -> None:
    _otworz(b, nazwa)
    expect(_wezel(b.page, "plan")).to_be_visible(timeout=LIMIT_MS)


def _przejdz(page, sekcja: str) -> None:
    """Nawigacja w aplikacji: `goto` przeladowaloby strone i samo zgubilo zmiany."""
    page.get_by_role("navigation", name="Sekcje").get_by_role(
        "button", name=sekcja, exact=True).click()


def _odpowiedz_na_pytanie(page, *, przyjmij: bool) -> list[str]:
    pytania: list[str] = []

    def obsluz(dialog):
        pytania.append(dialog.message)
        dialog.accept() if przyjmij else dialog.dismiss()

    page.once("dialog", obsluz)
    return pytania


def test_odmowa_porzucenia_zmian_przy_otwarciu_innego_workflow_z_kafelka_zostawia_zmiane(builder):
    plik = _para(builder, "pierwszy")
    _para(builder, "drugi")
    page = builder.page
    _otworz_pare(builder, "pierwszy")
    _ustaw_fanout(page, "plan", 3)
    _przejdz(page, "Workflowy")

    pytania = _odpowiedz_na_pytanie(page, przyjmij=False)
    page.get_by_role("link", name="Otwórz drugi w Builderze", exact=True).click()

    assert pytania == ["Porzucić niezapisane zmiany?"]
    _przejdz(page, "Builder")
    _zapisz(page)
    assert _kroki_z_pliku(plik)["plan"]["fanout"] == 3


def test_odmowa_porzucenia_zmian_przyciskiem_inny_workflow_zostawia_zmiane(builder):
    plik = _para(builder, "pierwszy")
    page = builder.page
    _otworz_pare(builder, "pierwszy")
    _ustaw_fanout(page, "plan", 3)

    pytania = _odpowiedz_na_pytanie(page, przyjmij=False)
    page.get_by_role("button", name="Inny workflow", exact=True).click()

    assert pytania == ["Porzucić niezapisane zmiany?"]
    _zapisz(page)
    assert _kroki_z_pliku(plik)["plan"]["fanout"] == 3


@pytest.mark.parametrize("przyjmij", [False, True], ids=["odmowa", "zgoda"])
def test_zmiana_projektu_porzuca_niezapisane_zmiany_tylko_za_zgoda(builder, tmp_path, przyjmij):
    plik = _para(builder, "pierwszy")
    przed = plik.read_bytes()
    drugi = _zasiej_projekt(tmp_path / "drugi", "Drugi projekt")
    page = builder.page
    wybor = page.get_by_label("Projekt")
    # dwa projekty: zaden nie wybiera sie sam, a wybor nie przezywa `goto`
    page.goto(f"{builder.adres}/builder")
    wybor.select_option(builder.projekt)
    page.get_by_label("Nazwa workflow").fill("pierwszy")
    page.get_by_role("button", name="Otwórz", exact=True).click()
    expect(_wezel(page, "plan")).to_be_visible(timeout=LIMIT_MS)
    _ustaw_fanout(page, "plan", 3)

    pytania = _odpowiedz_na_pytanie(page, przyjmij=przyjmij)
    wybor.select_option(drugi)

    assert pytania == ["Porzucić niezapisane zmiany?"]
    if przyjmij:
        expect(wybor).to_have_value(drugi)
        expect(page.get_by_test_id("kanwa")).to_have_count(0, timeout=LIMIT_MS)
        assert plik.read_bytes() == przed
    else:
        expect(wybor).to_have_value(builder.projekt)
        _zapisz(page)
        assert _kroki_z_pliku(plik)["plan"]["fanout"] == 3


@pytest.mark.parametrize("przyjmij", [False, True], ids=["odmowa", "zgoda"])
def test_zmiana_zespolu_porzuca_niezapisane_zmiany_tylko_za_zgoda(
    builder, czysta_baza, dane_wlasciciela, przyjmij
):
    plik = _para(builder, "pierwszy")
    przed = plik.read_bytes()
    email, _ = dane_wlasciciela
    zespol_a, zespol_b = _dwa_zespoly(czysta_baza, email)
    page = builder.page
    # zespol ma teraz dwa projekty: zaden nie wybiera sie sam
    page.goto(f"{builder.adres}/builder")
    page.get_by_label("Projekt").select_option(builder.projekt)
    page.get_by_label("Nazwa workflow").fill("pierwszy")
    page.get_by_role("button", name="Otwórz", exact=True).click()
    expect(_wezel(page, "plan")).to_be_visible(timeout=LIMIT_MS)
    _ustaw_fanout(page, "plan", 3)

    # staly nasluch, nie `once`: bez nasluchu Playwright sam przyjalby drugie pytanie (`beforeunload`)
    pytania: list[tuple[str, str]] = []

    def obsluz(dialog):
        pytania.append((dialog.type, dialog.message))
        dialog.accept() if przyjmij else dialog.dismiss()

    page.on("dialog", obsluz)
    if przyjmij:
        _przelacz_na(page, NAZWA_B)
        assert _zespoly_sesji(czysta_baza, email) == {zespol_b}
        assert plik.read_bytes() == przed
    else:
        _przelacznik(page).select_option(label=NAZWA_B)
        _aktywny_w_przelaczniku(page, NAZWA_A)
        _zapisz(page)
        assert _kroki_z_pliku(plik)["plan"]["fanout"] == 3
        assert _zespoly_sesji(czysta_baza, email) == {zespol_a}
    # po przeladowaniu (nowy zespol widoczny): przegladarka nie zapytala drugi raz
    assert pytania == [("confirm", "Porzucić niezapisane zmiany?")]


# ------------------------------------ niezapisane zmiany a zmiana zespolu poza przelacznikiem (HAR-217)

PYTANIE_O_PORZUCENIE = "Porzucić niezapisane zmiany?"
# akcja w Ustawieniach -> poczatek jej wlasnego pytania
AKCJE_W_ZESPOLE = {
    "zmiana-wlasnej-roli": "Zmienić swoją rolę",
    "opuszczenie-zespolu": "Opuścić zespół?",
    "przekazanie-wlasnosci": "Przekazać własność",
}


def _dosiej_osobe(url: str, tenant_id: str, rola: RolaWZespole) -> str:
    """Drugi czlonek zespolu: bez niego serwer sam odmowilby ostatniemu wlascicielowi."""
    email = f"osoba-{uuid.uuid4().hex[:10]}@example.com"

    async def op(maker):
        async with maker() as s:
            osoba = User(email=email, haslo_skrot="nieuzywany")
            s.add(osoba)
            await s.flush()
            s.add(Membership(tenant_id=tenant_id, user_id=osoba.id, rola=rola))
            await s.commit()

    _w_bazie(url, op)
    return email


@pytest.mark.parametrize("akcja", AKCJE_W_ZESPOLE)
def test_odmowa_porzucenia_zmian_wstrzymuje_akcje_w_zespole_i_zostawia_zmiane(
    builder, czysta_baza, dane_wlasciciela, akcja
):
    plik = _para(builder, "pierwszy")
    email, _ = dane_wlasciciela
    (zespol,) = _zespoly_sesji(czysta_baza, email)
    rola_drugiej = RolaWZespole.member if akcja == "przekazanie-wlasnosci" else RolaWZespole.owner
    druga_osoba = _dosiej_osobe(czysta_baza, zespol, rola_drugiej)
    page = builder.page
    _otworz_pare(builder, "pierwszy")
    _ustaw_fanout(page, "plan", 3)
    sekcja = _otworz_zespol(page)
    pytania: list[str] = []
    zadania: list[str] = []

    def obsluz(dialog):
        pytania.append(dialog.message)
        dialog.dismiss() if dialog.message == PYTANIE_O_PORZUCENIE else dialog.accept()

    page.on("dialog", obsluz)
    page.on("request", lambda z: zadania.append(f"{z.method} {z.url}")
            if z.method != "GET" and "/api/zespol/" in z.url else None)

    if akcja == "zmiana-wlasnej-roli":
        sekcja.get_by_label(f"Rola: {email}").select_option(label="członek", timeout=LIMIT_MS)
    elif akcja == "opuszczenie-zespolu":
        sekcja.get_by_role("button", name="Opuść zespół", exact=True).click(timeout=LIMIT_MS)
    else:
        sekcja.get_by_role("row").filter(has_text=druga_osoba).get_by_role(
            "button", name="Przekaż własność", exact=True).click(timeout=LIMIT_MS)
    page.wait_for_timeout(1500)   # bledne zadanie i przeladowanie maja czas sie wydarzyc

    assert _rola(czysta_baza, email, zespol) == RolaWZespole.owner, "rola zmieniona mimo odmowy"
    assert _rola(czysta_baza, druga_osoba, zespol) == rola_drugiej
    assert zadania == []
    assert len(pytania) == 2, pytania
    assert pytania[0].startswith(AKCJE_W_ZESPOLE[akcja]), pytania
    assert pytania[1] == PYTANIE_O_PORZUCENIE
    _przejdz(page, "Builder")
    expect(page.get_by_test_id("wezel-plan")).to_contain_text("×3", timeout=LIMIT_MS)
    _zapisz(page)
    assert _kroki_z_pliku(plik)["plan"]["fanout"] == 3


def _dwa_zespoly_i_otwarta_para(b, url: str, email: str, przed_otwarciem=None) -> tuple[str, str]:
    """Zespol A dostaje drugi projekt, wiec projekt Buildera trzeba wybrac."""
    zespoly = _dwa_zespoly(url, email)
    page = b.page
    page.goto(b.adres)
    _aktywny_w_przelaczniku(page, NAZWA_A)
    page.get_by_label("Projekt").select_option(b.projekt, timeout=LIMIT_MS)
    if przed_otwarciem:
        przed_otwarciem()
    _przejdz(page, "Builder")
    page.get_by_label("Nazwa workflow").fill("pierwszy")
    page.get_by_role("button", name="Otwórz", exact=True).click()
    expect(_wezel(page, "plan")).to_be_visible(timeout=LIMIT_MS)
    expect(page.get_by_test_id("stan-walidacji")).to_have_text("bez błędów", timeout=LIMIT_MS * 2)
    return zespoly


def _zamroz_runnery(b) -> None:
    """Zespol B ma runnera offline: bez tego polling wylaczylby zapis, zanim padnie 409."""
    lista = b.page.request.get(f"{b.adres}/api/runners").json()
    assert any(r["online"] for r in lista), lista
    b.page.route("**/api/runners", lambda trasa: trasa.fulfill(json=lista))


def _zmien_niezapisana_i_poczekaj(page) -> None:
    _ustaw_fanout(page, "plan", 3)
    expect(page.get_by_test_id("stan-walidacji")).to_have_text("bez błędów", timeout=LIMIT_MS * 2)


def _komunikat_o_zmianie_zespolu(page):
    return page.get_by_role("alert").filter(has_text="innej karcie")


def test_po_zmianie_zespolu_w_drugiej_karcie_niezapisana_zmiana_zostaje_az_czlowiek_przeladuje(
    builder, czysta_baza, dane_wlasciciela
):
    plik = _para(builder, "pierwszy")
    przed = plik.read_bytes()
    email, _ = dane_wlasciciela
    _, zespol_b = _dwa_zespoly_i_otwarta_para(builder, czysta_baza, email)
    page = builder.page
    _zmien_niezapisana_i_poczekaj(page)
    _zamroz_runnery(builder)
    dialogi: list[str] = []
    page.on("dialog", lambda d: (dialogi.append(d.message), d.dismiss()))
    _druga_karta_przelacza_na(page, builder.adres, NAZWA_B)

    with page.expect_response(
        lambda o: "/validate?" in o.url and o.status == 409, timeout=LIMIT_MS * 2
    ):
        pole = page.get_by_label("Równolegle (fan-out)")
        pole.fill("4")
        pole.press("Tab")

    komunikat = _komunikat_o_zmianie_zespolu(page)
    expect(komunikat).to_be_visible(timeout=LIMIT_MS)
    expect(komunikat).to_contain_text("zesp")
    expect(page.get_by_test_id("wezel-plan")).to_contain_text("×4")
    # zapis z tej karty nadal dostaje odmowe i nie rusza pliku
    assert _zapisz_z_odpowiedzia(page).status == 409
    assert plik.read_bytes() == przed
    page.wait_for_timeout(1000)
    expect(page.get_by_test_id("wezel-plan")).to_contain_text("×4")
    expect(komunikat).to_have_count(1)
    assert dialogi == []

    page.unroute("**/api/runners")
    with page.expect_navigation(timeout=LIMIT_MS * 2):
        page.get_by_role("button", name=re.compile("Przeładuj")).click(timeout=LIMIT_MS)

    _aktywny_w_przelaczniku(page, NAZWA_B)
    expect(page).to_have_url(f"{builder.adres}/", timeout=LIMIT_MS)
    assert _zespoly_sesji(czysta_baza, email) == {zespol_b}
    assert plik.read_bytes() == przed


def test_w_widoku_konta_widac_ze_zespol_zmieniono_w_drugiej_karcie_i_mozna_przeladowac(
    builder, czysta_baza, dane_wlasciciela
):
    _para(builder, "pierwszy")
    email, haslo = dane_wlasciciela
    _dwa_zespoly_i_otwarta_para(builder, czysta_baza, email)
    page = builder.page
    _zmien_niezapisana_i_poczekaj(page)
    _zamroz_runnery(builder)
    _druga_karta_przelacza_na(page, builder.adres, NAZWA_B)

    page.get_by_test_id("wejscie-w-konto").click()
    page.get_by_label("Obecne hasło").fill(haslo)
    page.get_by_label("Nowe hasło").fill(haslo + "-nowe")
    with page.expect_response(
        lambda o: o.url.endswith("/api/konto/haslo") and o.status == 409, timeout=LIMIT_MS * 2
    ):
        page.get_by_role("button", name="Zmień hasło", exact=True).click()

    expect(_komunikat_o_zmianie_zespolu(page)).to_be_visible(timeout=LIMIT_MS)
    expect(page.get_by_role("button", name=re.compile("Przeładuj"))).to_be_visible()


def test_po_zmianie_zespolu_w_drugiej_karcie_bez_niezapisanych_zmian_strona_przeladowuje_sie_sama(
    builder, czysta_baza, dane_wlasciciela
):
    _para(builder, "pierwszy")
    email, _ = dane_wlasciciela
    _dwa_zespoly_i_otwarta_para(builder, czysta_baza, email)
    page = builder.page
    _przejdz(page, "Workflowy")
    _zamroz_runnery(builder)
    _druga_karta_przelacza_na(page, builder.adres, NAZWA_B)

    _rozwin_definicje(page)
    with page.expect_navigation(timeout=LIMIT_MS * 2):
        page.get_by_role("region", name="Definicje").get_by_role(
            "button", name="Odśwież", exact=True).click(timeout=LIMIT_MS)

    _aktywny_w_przelaczniku(page, NAZWA_B)
    expect(page).to_have_url(f"{builder.adres}/", timeout=LIMIT_MS)
    expect(_komunikat_o_zmianie_zespolu(page)).to_have_count(0)


@pytest.mark.parametrize("dodatkowe_env_kokpitu", [{"COCKPIT_SESJA_KONTROLA_S": "1"}])
def test_zamkniety_strumien_runu_po_zmianie_zespolu_w_drugiej_karcie_nie_gubi_niezapisanej_zmiany(
    builder, czysta_baza, dane_wlasciciela
):
    plik = _para(builder, "pierwszy")
    przed = plik.read_bytes()
    email, _ = dane_wlasciciela
    page = builder.page

    def otworz_run_w_toku():
        async def w_toku(maker):
            async with maker() as s:
                run = (await s.execute(
                    select(Run).where(Run.ticket_id == DANE_A["ticket"]))).scalar_one()
                run.status = RunStatus.running
                await s.commit()

        _w_bazie(czysta_baza, w_toku)
        _przejdz(page, "Runy")
        with page.expect_response(lambda o: o.url.endswith("/events"), timeout=LIMIT_MS) as strumien:
            page.get_by_role("region", name="Lista runów", exact=True).get_by_text(
                DANE_A["ticket"]).click(timeout=LIMIT_MS)
        assert strumien.value.status == 200, "widok runu nie otworzyl strumienia"

    _dwa_zespoly_i_otwarta_para(builder, czysta_baza, email, otworz_run_w_toku)
    _zmien_niezapisana_i_poczekaj(page)
    _zamroz_runnery(builder)

    # "ja" pyta tylko obsluga zamknietego strumienia: karta nic tu sama nie zapisuje
    with page.expect_response("**/api/konto/ja", timeout=LIMIT_MS * 3):
        _druga_karta_przelacza_na(page, builder.adres, NAZWA_B)

    expect(_komunikat_o_zmianie_zespolu(page)).to_be_visible(timeout=LIMIT_MS)
    expect(page.get_by_test_id("wezel-plan")).to_contain_text("×3")
    strumienie: list[str] = []
    page.on("request", lambda z: strumienie.append(z.url) if z.url.endswith("/events") else None)
    page.wait_for_timeout(4000)   # domyslne ponowienie EventSource to ok. 3 s
    assert strumienie == [], "strumien laczy sie w kolko"
    expect(page.get_by_test_id("wezel-plan")).to_contain_text("×3")
    expect(page.get_by_role("button", name="Zaloguj się", exact=True)).to_have_count(0)
    assert plik.read_bytes() == przed


def test_ponowne_pobranie_projektow_z_jednym_innym_nie_zmienia_wybranego_i_nie_gubi_zmiany(
    builder, czysta_baza, dane_wlasciciela
):
    plik = _para(builder, "pierwszy")
    email, _ = dane_wlasciciela
    _dwa_zespoly_i_otwarta_para(builder, czysta_baza, email)
    page = builder.page
    _zmien_niezapisana_i_poczekaj(page)
    wybor = page.get_by_label("Projekt")

    # runner zespolu B jest offline: zmiana stanu ponawia pobranie projektow
    with page.expect_response(re.compile(r"/api/projects$"), timeout=LIMIT_MS * 3) as odpowiedz:
        _druga_karta_przelacza_na(page, builder.adres, NAZWA_B)

    lista = odpowiedz.value.json()
    assert [p["name"] for p in lista] == [DANE_B["projekt"]], lista
    expect(wybor.locator("option", has_text=DANE_B["projekt"])).to_have_count(1, timeout=LIMIT_MS)
    page.wait_for_timeout(500)
    expect(page.get_by_test_id("wezel-plan")).to_contain_text("×3")
    expect(wybor).not_to_have_value(lista[0]["id"])

    # po powrocie na zespol A ta sama karta zapisuje te sama zmiane
    _przelacz_na(page.context.pages[-1], NAZWA_A)
    expect(wybor).to_have_value(builder.projekt, timeout=LIMIT_MS * 3)
    expect(page.get_by_test_id("stan-walidacji")).to_have_text("bez błędów", timeout=LIMIT_MS * 3)
    # druga karta obrocila token CSRF: pierwszy PUT dostaje 403, front odnawia token i ponawia
    with page.expect_response(
        lambda o: o.request.method == "PUT" and "/structure" in o.url and o.status == 200,
        timeout=LIMIT_MS * 3,
    ):
        _przycisk_zapisz(page).click()
    expect(page.get_by_text("Zapisano", exact=True)).to_be_visible(timeout=LIMIT_MS)
    assert _kroki_z_pliku(plik)["plan"]["fanout"] == 3


def test_klawisz_usuwania_w_innej_sekcji_i_powrot_nie_gubia_kroku_ani_zmiany(builder):
    plik = _para(builder, "pierwszy")
    page = builder.page
    _otworz_pare(builder, "pierwszy")
    _ustaw_fanout(page, "plan", 3)
    page.get_by_test_id("wezel-plan").click()   # fokus poza polem panelu
    zaznaczony = re.compile(r"\bselected\b")
    expect(_wezel(page, "plan")).to_have_class(zaznaczony)

    _przejdz(page, "Statystyki")
    page.keyboard.press("Backspace")
    page.wait_for_timeout(300)
    _przejdz(page, "Builder")

    expect(_wezel(page, "plan")).to_have_class(zaznaczony, timeout=LIMIT_MS)
    _zapisz(page)
    kroki = _kroki_z_pliku(plik)
    assert set(kroki) == {"zbierz", "plan"}
    assert kroki["plan"]["fanout"] == 3
    # kontrola dodatnia: w widocznym Builderze ten sam klawisz usuwa krok
    page.get_by_test_id("wezel-plan").click()
    page.keyboard.press("Backspace")
    expect(_wezel(page, "plan")).to_have_count(0, timeout=LIMIT_MS)


def test_klawisze_usuwania_w_widoku_konta_nie_usuwaja_kroku_z_ukrytego_buildera(builder):
    plik = _para(builder, "pierwszy")
    page = builder.page
    _otworz_pare(builder, "pierwszy")
    _ustaw_fanout(page, "plan", 3)
    page.get_by_test_id("wezel-plan").click()   # fokus poza polem panelu
    zaznaczony = re.compile(r"\bselected\b")
    expect(_wezel(page, "plan")).to_have_class(zaznaczony)

    page.get_by_test_id("wejscie-w-konto").click()
    expect(page.get_by_role("heading", name="Konto", exact=True)).to_be_visible(timeout=LIMIT_MS)
    for klawisz in ("Delete", "Backspace"):
        page.keyboard.press(klawisz)
        page.wait_for_timeout(300)
    _przejdz(page, "Builder")

    expect(_wezel(page, "plan")).to_have_class(zaznaczony, timeout=LIMIT_MS)
    _zapisz(page)
    kroki = _kroki_z_pliku(plik)
    assert set(kroki) == {"zbierz", "plan"}
    assert kroki["plan"]["fanout"] == 3


def test_nieczytelna_pozycja_kroku_zostaje_w_pliku_dopoki_czlowiek_nie_przesunie_wezla(builder):
    plik = _para(builder, "zla-pozycja", 'positions:\n  plan: {x: "a", y: 0}\n')
    page = builder.page
    _otworz_pare(builder, "zla-pozycja")
    _ustaw_fanout(page, "plan", 3)

    _zapisz(page)

    dane = YAML(typ="safe").load(plik.read_text(encoding="utf-8"))
    assert dane["steps"]["plan"]["fanout"] == 3
    assert dane["positions"]["plan"] == {"x": "a", "y": 0}

    przed = _polozenie(page, "plan")
    _przesun(page, "plan", 120, 80)
    po = _polozenie(page, "plan")
    assert po != przed, "wezel sie nie przesunal"
    _zapisz(page)

    wpis = YAML(typ="safe").load(plik.read_text(encoding="utf-8"))["positions"]["plan"]
    assert (wpis["x"], wpis["y"]) == pytest.approx(po, abs=TOLERANCJA_PX)


def test_tekst_ktory_nie_jest_liczba_przywraca_poprzednia_wartosc_pola(builder):
    plik = _para(builder, "liczby")
    page = builder.page
    _otworz_pare(builder, "liczby")
    page.get_by_test_id("wezel-plan").click()
    panel = page.get_by_role("complementary", name="Właściwości kroku")
    pola = {"Równolegle (fan-out)": "3", "Consensus": "2"}
    for etykieta, wartosc in pola.items():
        pole = panel.get_by_label(etykieta)
        pole.fill(wartosc)
        pole.press("Tab")

    for etykieta, wartosc in pola.items():
        pole = panel.get_by_label(etykieta)
        pole.press("Control+a")
        pole.press_sequentially("2e")
        assert pole.evaluate("e => e.validity.badInput"), f"{etykieta}: to nie jest zly tekst"
        pole.press("Tab")
        expect(panel.get_by_label(etykieta)).to_have_value(wartosc, timeout=LIMIT_MS)

    _zapisz(page)
    plan = _kroki_z_pliku(plik)["plan"]
    assert (plan["fanout"], plan["consensus"]) == (3, 2)


def test_po_odswiezeniu_definicji_builder_waliduje_od_nowa_i_zachowuje_niezapisana_zmiane(builder):
    plik = _para(builder, "swieze", "  kod: {skill: programista, needs: [plan]}\n")
    page = builder.page
    _otworz_pare(builder, "swieze")
    stan = page.get_by_test_id("stan-walidacji")
    expect(stan).to_contain_text("bez błędów", timeout=LIMIT_MS)
    _ustaw_fanout(page, "plan", 3)
    skill = builder.repo / ".cockpit" / "skills" / "planista" / "SKILL.md"
    skill.write_text(
        skill.read_text(encoding="utf-8")
        .replace("name: Skill planista", "name: Nowy planista")
        .replace("produces: ['plan']", "produces: ['inny']"), encoding="utf-8")

    # odpowiedz odswiezenia przychodzi dopiero po powrocie: liczy sie ona, nie sam powrot
    wstrzymane = []
    # lambda, nie `wstrzymane.append`: Playwright dopisuje atrybut do handlera, a metoda wbudowana go nie przyjmie
    page.route("**/api/katalog/odswiez", lambda trasa: wstrzymane.append(trasa))
    _przejdz(page, "Workflowy")
    _rozwin_definicje(page)
    with page.expect_request("**/api/katalog/odswiez", timeout=LIMIT_MS):
        page.get_by_role("region", name="Definicje").get_by_role(
            "button", name="Odśwież", exact=True).click()
    _przejdz(page, "Builder")
    paleta = page.get_by_test_id("paleta-skill-planista")
    expect(stan).to_contain_text("bez błędów", timeout=LIMIT_MS)
    expect(paleta).to_contain_text("Skill planista")
    assert len(wstrzymane) == 1
    with page.expect_response("**/api/katalog/odswiez", timeout=LIMIT_MS * 2) as odpowiedz:
        wstrzymane[0].continue_()
    assert odpowiedz.value.status == 200, odpowiedz.value.text()

    expect(paleta).to_contain_text("Nowy planista", timeout=LIMIT_MS)
    expect(stan).to_contain_text("błędy: 1", timeout=LIMIT_MS)
    _zapisz(page)
    assert _kroki_z_pliku(plik)["plan"]["fanout"] == 3


def test_ostrzezenie_o_zepsutej_sekcji_pozycji_znika_po_usunieciu_wszystkich_krokow(builder):
    _para(builder, "nie-mapa", "positions: [1]\n")
    page = builder.page
    _otworz_pare(builder, "nie-mapa")
    komunikat = page.get_by_text("sekcja positions musi byc mapa")
    expect(komunikat).to_be_visible(timeout=LIMIT_MS)

    for krok in ("plan", "zbierz"):
        page.get_by_test_id(f"wezel-{krok}").click()
        page.keyboard.press("Backspace")
        expect(_wezel(page, krok)).to_have_count(0, timeout=LIMIT_MS)

    expect(komunikat).to_have_count(0, timeout=LIMIT_MS)


# ------------------------------------------------------------------ nieznany wynik zapisu

# jak gubi sie odpowiedz na zapis, ktory serwer juz wykonal
ZGUBIONE_ODPOWIEDZI = {
    "urwana-odpowiedz-200": lambda trasa: trasa.fulfill(
        status=200, content_type="application/json", body='{"wersja": "'),
    "zerwane-polaczenie": lambda trasa: trasa.abort(),
    "blad-serwera-502": lambda trasa: trasa.fulfill(status=502, body="Bad Gateway"),
    "limit-czasu-runnera-409": lambda trasa: trasa.fulfill(
        status=409, content_type="application/json", body='{"detail": "runner nie odpowiedzial w limicie czasu"}'),
}


@pytest.mark.parametrize("zgub", ZGUBIONE_ODPOWIEDZI.values(), ids=ZGUBIONE_ODPOWIEDZI.keys())
def test_gdy_wynik_zapisu_jest_nieznany_builder_nie_twierdzi_ze_nie_zapisal(builder, zgub):
    plik = _para(builder, "nieznany")
    page = builder.page
    _otworz_pare(builder, "nieznany")
    _ustaw_fanout(page, "plan", 3)
    statusy = []

    def przepusc_i_zgub(trasa):
        statusy.append(trasa.fetch().status)   # serwer naprawde zapisuje plik
        zgub(trasa)

    page.route(re.compile(r"/structure\?"), lambda trasa: przepusc_i_zgub(trasa))
    _przycisk_zapisz(page).click()

    expect(page.get_by_role("alert")).to_be_visible(timeout=LIMIT_MS)
    assert statusy == [200]
    assert _kroki_z_pliku(plik)["plan"]["fanout"] == 3
    pytania = _odpowiedz_na_pytanie(page, przyjmij=False)
    page.get_by_role("button", name="Inny workflow", exact=True).click()
    assert pytania == ["Porzucić niezapisane zmiany?"]
    komunikat = page.get_by_text(NIEZNANY_WYNIK)
    expect(komunikat).to_be_visible(timeout=LIMIT_MS)
    expect(komunikat).to_contain_text(re.compile(r"wczyta[jć].{0,40}ponownie", re.I))
    expect(page.get_by_text("Nie zapisano")).to_have_count(0)
    expect(page.get_by_text("Zapisano", exact=True)).to_have_count(0)
    # Po cofnieciu dokument jest rowny wczytanemu, a plik nie: pyta juz tylko dzieki oznaczeniu "niezapisane".
    page.get_by_role("button", name="Cofnij", exact=True).click()
    pytania_po_cofnieciu = _odpowiedz_na_pytanie(page, przyjmij=False)
    page.get_by_role("button", name="Inny workflow", exact=True).click()
    assert pytania_po_cofnieciu == ["Porzucić niezapisane zmiany?"]


# ------------------------------------------------------------ ochrona recznie pisanych krokow

def test_skill_z_palety_nie_przejmuje_id_kroku_czekajacego_na_reczna_poprawke(builder):
    plik = _para(builder, "zajete-id", '  zbieracz: {skill: zbieracz, fanout: "3"}\n')
    zepsuty = _kroki_z_pliku(plik)["zbieracz"]
    page = builder.page
    _otworz_pare(builder, "zajete-id")

    page.get_by_test_id("paleta-skill-zbieracz").drag_to(
        page.get_by_test_id("kanwa"), target_position={"x": 640, "y": 300})
    expect(page.get_by_role("button", name="Cofnij", exact=True)).to_be_enabled(timeout=LIMIT_MS)
    _zapisz(page)

    kroki = _kroki_z_pliku(plik)
    assert kroki["zbieracz"] == zepsuty
    assert kroki["zbieracz-2"]["skill"] == "zbieracz"


def test_klawisz_usuwania_na_kroku_do_recznej_poprawki_nie_rusza_zaleznosci_od_niego(builder):
    plik = _plik(builder.repo, "pelny")
    plik.write_text(WORKFLOW_Z_POLAMI_SPOZA_PANELU, encoding="utf-8")
    oczekiwane = _kroki_z_pliku(plik)
    oczekiwane["plan"]["fanout"] = 2
    page = builder.page
    _otworz(builder, "pelny")
    page.get_by_test_id("wezel-popsuty").click()
    expect(_wezel(page, "popsuty")).to_have_class(re.compile(r"\bselected\b"))

    page.keyboard.press("Backspace")
    _ustaw_fanout(page, "plan", 2)
    _zapisz(page)

    assert _kroki_z_pliku(plik) == oczekiwane


def test_cofniecie_po_zapisie_jest_niezapisana_zmiana_o_ktora_builder_pyta(builder):
    plik = _para(builder, "po-zapisie")
    page = builder.page
    _otworz_pare(builder, "po-zapisie")
    _ustaw_fanout(page, "plan", 3)
    _zapisz(page)
    assert _kroki_z_pliku(plik)["plan"]["fanout"] == 3
    page.get_by_role("button", name="Cofnij", exact=True).click()

    pytania = _odpowiedz_na_pytanie(page, przyjmij=False)
    page.get_by_role("button", name="Inny workflow", exact=True).click()

    assert pytania == ["Porzucić niezapisane zmiany?"]
    _zapisz(page)
    assert _kroki_z_pliku(plik)["plan"].get("fanout", 1) == 1


# ------------------------------------------------------------------------- zakres ticketu

def test_cofniecie_i_ponowienie_zmiany_rownoleglosci_trafiaja_do_pliku(builder):
    plik = _para(builder, "historia")
    page = builder.page
    _otworz_pare(builder, "historia")
    _ustaw_fanout(page, "plan", 3)

    page.get_by_role("button", name="Cofnij", exact=True).click()
    _zapisz(page)
    assert _kroki_z_pliku(plik)["plan"].get("fanout", 1) == 1

    page.get_by_role("button", name="Ponów", exact=True).click()
    _zapisz(page)
    assert _kroki_z_pliku(plik)["plan"]["fanout"] == 3


def test_krawedzie_cyklu_zapisanego_w_pliku_sa_wyroznione_a_pozostale_nie(builder):
    _plik(builder.repo, "cykl").write_text(
        "name: cykl\nsteps:\n  zbierz: {skill: zbieracz}\n"
        "  plan: {skill: planista, needs: [zbierz, kod]}\n"
        "  kod: {skill: programista, needs: [plan]}\n", encoding="utf-8")
    page = builder.page
    _otworz_pare(builder, "cykl")
    cykl = re.compile(r"\bkrawedz-cyklu\b")

    expect(_krawedz(page, "kod", "plan")).to_have_class(cykl, timeout=LIMIT_MS)
    expect(_krawedz(page, "plan", "kod")).to_have_class(cykl)
    expect(_krawedz(page, "zbierz", "plan")).to_have_count(1)
    expect(_krawedz(page, "zbierz", "plan")).not_to_have_class(cykl)


def test_consensus_wiekszy_niz_rownoleglosc_zaznacza_blad_na_wezle_tego_kroku(builder):
    _para(builder, "consensus")
    page = builder.page
    _otworz_pare(builder, "consensus")
    wezel = page.get_by_test_id("wezel-plan")
    _ustaw_fanout(page, "plan", 2)
    stan = page.get_by_test_id("stan-walidacji")
    expect(stan).to_contain_text("bez błędów", timeout=LIMIT_MS)
    expect(wezel).not_to_have_css("border-top-color", KOLOR_BLEDU)

    pole = page.get_by_role("spinbutton", name="Consensus")
    pole.fill("3")
    pole.press("Tab")

    expect(stan).to_contain_text("błędy: 1", timeout=LIMIT_MS)
    expect(wezel).to_have_css("border-top-color", KOLOR_BLEDU)
    expect(page.get_by_test_id("wezel-zbierz")).not_to_have_css("border-top-color", KOLOR_BLEDU)


def test_zaznaczone_w_panelu_zatwierdzenie_kroku_zapisuje_sie_w_pliku(builder):
    plik = _para(builder, "zatwierdzenie")
    page = builder.page
    _otworz_pare(builder, "zatwierdzenie")
    page.get_by_test_id("wezel-plan").click()

    page.get_by_label("Wymaga zatwierdzenia").check()
    _zapisz(page)

    assert _kroki_z_pliku(plik)["plan"]["approval"] is True


# ---------------------------------------------------- brak sprawdzenia to nie brak bledow

def _zepsuj_mozliwosci(b) -> None:
    b.page.route(re.compile(rf"/api/projects/{b.projekt}$"),
                 lambda trasa: trasa.fulfill(status=500, body="{}"))


def test_nieudane_sprawdzenie_struktury_nie_pokazuje_ze_nie_ma_bledow(builder):
    _para(builder, "walidacja-pada")
    page = builder.page
    _otworz_pare(builder, "walidacja-pada")
    stan = page.get_by_test_id("stan-walidacji")
    expect(stan).to_have_text("bez błędów", timeout=LIMIT_MS)
    page.route(re.compile(r"/validate\?"), lambda trasa: trasa.fulfill(status=500, body="{}"))

    _ustaw_fanout(page, "plan", 3)

    expect(page.get_by_text("Nie sprawdzono: błąd 500")).to_be_visible(timeout=LIMIT_MS)
    expect(stan).to_have_text("nie sprawdzono")


def test_bez_odczytu_mozliwosci_projektu_builder_nie_twierdzi_ze_nie_ma_bledow(builder):
    _para(builder, "bez-mozliwosci")
    _zepsuj_mozliwosci(builder)
    page = builder.page

    with page.expect_response(re.compile(rf"/api/projects/{builder.projekt}$"),
                              timeout=LIMIT_MS * 2) as odpowiedz:
        _otworz_pare(builder, "bez-mozliwosci")
    assert odpowiedz.value.status == 500
    expect(page.get_by_test_id("wezel-plan")).to_contain_text("Skill planista", timeout=LIMIT_MS)
    page.wait_for_timeout(500)   # napis bywa tez stanem przejsciowym: czekamy, az sie ustali

    expect(page.get_by_test_id("stan-walidacji")).to_have_text("nie sprawdzono")


def test_nieudany_ponowny_odczyt_mozliwosci_projektu_uniewaznia_wynik_bez_bledow(builder):
    _para(builder, "ponowny-odczyt")
    page = builder.page
    _otworz_pare(builder, "ponowny-odczyt")
    stan = page.get_by_test_id("stan-walidacji")
    expect(stan).to_have_text("bez błędów", timeout=LIMIT_MS)
    _przejdz(page, "Workflowy")
    _zepsuj_mozliwosci(builder)

    # powrot do Buildera sprawdza od nowa: struktura przechodzi, mozliwosci juz nie
    with page.expect_response(re.compile(r"/validate\?"), timeout=LIMIT_MS) as walidacja:
        _przejdz(page, "Builder")
    assert walidacja.value.status == 200
    page.wait_for_timeout(500)

    expect(stan).to_have_text("nie sprawdzono")


# ------------------------------------------ niezapisane zmiany a link z zaproszeniem (HAR-298)

LINK_ZAPROSZENIA = "#zaproszenie=abc"   # format z services/zespol.py


def test_odmowa_porzucenia_zmian_po_wklejeniu_linku_zaproszenia_zostawia_zmiane_i_usuwa_link(builder):
    plik = _para(builder, "pierwszy")
    page = builder.page
    _otworz_pare(builder, "pierwszy")
    _ustaw_fanout(page, "plan", 3)
    _przejdz(page, "Workflowy")
    expect(page).to_have_url(f"{builder.adres}/", timeout=LIMIT_MS)

    pytania = _odpowiedz_na_pytanie(page, przyjmij=False)
    with page.expect_event("dialog", timeout=LIMIT_MS):
        page.evaluate("h => { location.hash = h }", LINK_ZAPROSZENIA)

    assert pytania == [PYTANIE_O_PORZUCENIE]
    expect(page).to_have_url(f"{builder.adres}/", timeout=LIMIT_MS)
    expect(page.get_by_role("heading", name="Zaproszenie do zespołu")).to_have_count(0)
    _przejdz(page, "Builder")
    expect(page.get_by_test_id("wezel-plan")).to_contain_text("×3", timeout=LIMIT_MS)
    _zapisz(page)
    assert _kroki_z_pliku(plik)["plan"]["fanout"] == 3


def test_otwarcie_linku_zaproszenia_w_karcie_z_niezapisana_zmiana_pyta_i_po_odmowie_ja_zostawia(builder):
    plik = _para(builder, "pierwszy")
    page = builder.page
    _otworz_pare(builder, "pierwszy")
    _ustaw_fanout(page, "plan", 3)   # prawdziwe klikniecia: bez nich przegladarka nie pyta
    rodzaje: list[str] = []

    def odmow(dialog):
        rodzaje.append(dialog.type)
        dialog.dismiss()

    page.on("dialog", odmow)
    przed = page.url
    # nawigacja odlozona: odrzucona przez czlowieka nie zawiesza wywolania, jak zrobilby to `goto`
    with page.expect_event("dialog", timeout=LIMIT_MS):
        page.evaluate("url => { setTimeout(() => location.assign(url), 0) }",
                      f"{builder.adres}/{LINK_ZAPROSZENIA}")

    assert rodzaje == ["beforeunload"]
    expect(page).to_have_url(przed, timeout=LIMIT_MS)
    expect(page.get_by_test_id("wezel-plan")).to_contain_text("×3", timeout=LIMIT_MS)
    _zapisz(page)
    assert _kroki_z_pliku(plik)["plan"]["fanout"] == 3
