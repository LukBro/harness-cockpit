"""Wyglad logowania, rejestracji i resetu hasla wg makiety (HAR-322).

Karte i przycisk glowny rozpoznajemy po wyliczonym stylu, nie po roli ani testid: karta to pierwszy
przodek pola z wlasnym tlem i ramka, przycisk glowny to element z tlem w kolorze `--accent`.
"""
from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

LIMIT_MS = 10_000
TELEFON = {"width": 390, "height": 844}
DESKTOP = {"width": 1360, "height": 900}
PODPIS_GOOGLE = "Ten przycisk widać tylko wtedy"
EKRANY = ["logowanie", "rejestracja", "reset", "nowe_haslo"]
PRZYCISK_GLOWNY = {"logowanie": "Zaloguj się", "rejestracja": "Zarejestruj",
                   "reset": "Wyślij link", "nowe_haslo": "Ustaw nowe hasło"}

# Widoczne pola, przyciski i linki; `checkVisibility` pomija ukryte stylem.
ELEMENTY = """() => [...document.querySelectorAll('input:not([type="hidden"]), button, a')]
  .filter(e => e.checkVisibility())
  .map(e => {
    const r = e.getBoundingClientRect();
    return { opis: (e.innerText || e.type || e.tagName).trim(), typ: e.type || e.tagName.toLowerCase(),
             wysokosc: r.height, lewo: r.left, prawo: r.right };
  })"""

GLOWNE = """() => {
  const probka = document.body.appendChild(document.createElement('div'));
  probka.style.backgroundColor = 'var(--accent)';
  const akcent = getComputedStyle(probka).backgroundColor;
  probka.remove();
  return [...document.querySelectorAll('button, a, [role="button"], input[type="submit"]')]
    .filter(e => e.checkVisibility() && getComputedStyle(e).backgroundColor === akcent)
    .map(e => (e.innerText || e.value || '').trim());
}"""

KARTA = """pole => {
  for (let e = pole.parentElement; e && e !== document.body; e = e.parentElement) {
    const s = getComputedStyle(e);
    if (s.backgroundColor !== 'rgba(0, 0, 0, 0)' && s.borderTopStyle !== 'none'
        && parseFloat(s.borderTopWidth) > 0) {
      const r = e.getBoundingClientRect();
      return { x: r.x, y: r.y, width: r.width, height: r.height };
    }
  }
  return null;
}"""


def _otworz(page: Page, adres: str, ekran: str, okno: dict) -> None:
    """Ekran goscia z wlaczonym resetem i Google: bez nich polowy elementow nie byloby do zmierzenia."""
    page.set_viewport_size(okno)
    page.route("**/api/konto/konfiguracja",
               lambda t: t.fulfill(json={"reset_hasla": True, "google": True}))
    if ekran == "nowe_haslo":
        page.goto(f"{adres}/#reset=Ab_9-Z")
        expect(page.get_by_role("heading", name="Nowe hasło")).to_be_visible(timeout=LIMIT_MS)
        return
    page.goto(adres)
    expect(page.get_by_role("link", name="Zaloguj przez Google")).to_be_visible(timeout=LIMIT_MS)
    if ekran == "rejestracja":
        page.get_by_role("button", name="Załóż konto", exact=True).click(timeout=LIMIT_MS)
        expect(page.get_by_role("heading", name="Rejestracja")).to_be_visible(timeout=LIMIT_MS)
    elif ekran == "reset":
        page.get_by_role("button", name="Nie pamiętam hasła", exact=True).click(timeout=LIMIT_MS)
        expect(page.get_by_role("button", name="Wyślij link")).to_be_visible(timeout=LIMIT_MS)


def _karta(page: Page) -> dict:
    karta = page.locator("input").first.evaluate(KARTA)
    assert karta, "formularz nie stoi na karcie (brak przodka z tlem i ramka)"
    return karta


@pytest.mark.parametrize("ekran", EKRANY)
def test_ekran_goscia_ma_dokladnie_jeden_przycisk_glowny(page, adres_kokpitu, ekran):
    _otworz(page, adres_kokpitu, ekran, DESKTOP)

    assert page.evaluate(GLOWNE) == [PRZYCISK_GLOWNY[ekran]]


@pytest.mark.parametrize("ekran", EKRANY)
def test_formularz_goscia_stoi_na_wysrodkowanej_karcie_szerokiej_na_420_px(
    page, adres_kokpitu, ekran
):
    _otworz(page, adres_kokpitu, ekran, DESKTOP)

    karta = _karta(page)

    assert abs(karta["width"] - 420) <= 0.5, karta
    assert abs(karta["x"] + karta["width"] / 2 - DESKTOP["width"] / 2) <= 1, karta


def _za_male_lub_poza_oknem(page: Page) -> tuple[list, list]:
    elementy = page.evaluate(ELEMENTY)
    assert elementy, "nie znaleziono zadnego pola ani przycisku"
    za_niskie = [e for e in elementy if e["wysokosc"] < 43.5]
    poza_oknem = [e for e in elementy if e["lewo"] < -0.5 or e["prawo"] > TELEFON["width"] + 0.5]
    return za_niskie, poza_oknem


@pytest.mark.parametrize("ekran", EKRANY)
def test_na_telefonie_kazde_pole_i_przycisk_goscia_ma_44_px_i_miesci_sie_w_oknie(
    page, adres_kokpitu, ekran
):
    _otworz(page, adres_kokpitu, ekran, TELEFON)

    za_niskie, poza_oknem = _za_male_lub_poza_oknem(page)

    assert not za_niskie, za_niskie
    assert not poza_oknem, poza_oknem
    assert page.evaluate("document.documentElement.scrollWidth") <= TELEFON["width"]
    # po pomiarze: komplet zbadanych elementow, nie tylko te, ktore akurat byly na ekranie
    opisy = [e["opis"] for e in page.evaluate(ELEMENTY)]
    assert PRZYCISK_GLOWNY[ekran] in opisy, opisy
    if ekran == "logowanie":
        for napis in ("email", "password", "Nie pamiętam hasła", "Załóż konto", "Zaloguj przez Google"):
            assert any(napis in o for o in opisy), (napis, opisy)


def test_na_telefonie_kazde_pole_i_przycisk_konta_ma_44_px_i_miesci_sie_w_oknie(zalogowana_strona):
    page = zalogowana_strona
    page.set_viewport_size(TELEFON)
    page.get_by_test_id("pasek-dolny").get_by_role("button", name="Ja", exact=True).click()
    expect(page.get_by_role("button", name="Zmień hasło", exact=True)).to_be_visible(timeout=LIMIT_MS)

    za_niskie, poza_oknem = _za_male_lub_poza_oknem(page)

    assert not za_niskie, za_niskie
    assert not poza_oknem, poza_oknem
    assert page.evaluate("document.documentElement.scrollWidth") <= TELEFON["width"]


@pytest.mark.parametrize("ekran", EKRANY)
def test_kazdy_ekran_goscia_ma_nazwe_kokpitu_i_zdanie_czym_jest(page, adres_kokpitu, ekran):
    _otworz(page, adres_kokpitu, ekran, DESKTOP)

    expect(page.get_by_role("heading", name="Harness Cockpit", level=1)).to_be_visible()
    expect(page.get_by_text("Buduj i obserwuj workflow agentowe", exact=True)).to_be_visible()


def test_naglowek_logowania_zostaje_tylko_dla_czytnika_ekranu(page, adres_kokpitu):
    _otworz(page, adres_kokpitu, "logowanie", DESKTOP)
    naglowek = page.get_by_role("heading", name="Logowanie", level=2)
    expect(naglowek).to_have_count(1)

    ramka = naglowek.bounding_box()

    assert ramka["width"] <= 1 and ramka["height"] <= 1, ramka


def test_nie_pamietam_hasla_to_jeden_przycisk_w_wierszu_etykiety_hasla(page, adres_kokpitu):
    _otworz(page, adres_kokpitu, "logowanie", DESKTOP)
    link = page.get_by_text("Nie pamiętam hasła")
    expect(link).to_have_count(1)
    assert link.evaluate("e => e.closest('button') !== null && e.closest('label') === null")

    przycisk = link.bounding_box()
    haslo = page.get_by_label("Hasło", exact=True).bounding_box()

    assert 0 <= haslo["y"] - (przycisk["y"] + przycisk["height"]) <= 16, (przycisk, haslo)
    assert przycisk["x"] > haslo["x"] + haslo["width"] / 2, (przycisk, haslo)
    assert przycisk["x"] + przycisk["width"] <= haslo["x"] + haslo["width"] + 1


@pytest.mark.parametrize(("okno", "widoczny"), [(DESKTOP, True), (TELEFON, False)],
                         ids=["komputer", "telefon"])
def test_dopisek_o_przycisku_google_widac_tylko_na_komputerze(page, adres_kokpitu, okno, widoczny):
    _otworz(page, adres_kokpitu, "logowanie", okno)

    expect(page.get_by_text(PODPIS_GOOGLE)).to_be_visible(visible=widoczny)


def test_zacheta_do_zalozenia_konta_stoi_pod_karta(page, adres_kokpitu):
    _otworz(page, adres_kokpitu, "logowanie", DESKTOP)
    karta = _karta(page)

    for element in (page.get_by_text("Nie masz konta?"),
                    page.get_by_role("button", name="Załóż konto", exact=True)):
        assert element.bounding_box(timeout=LIMIT_MS)["y"] >= karta["y"] + karta["height"]


def test_przelaczenie_logowania_i_rejestracji_z_klawiatury_zostawia_fokus_na_przelaczniku(
    page, adres_kokpitu
):
    _otworz(page, adres_kokpitu, "logowanie", DESKTOP)
    zaloz = page.get_by_role("button", name="Załóż konto", exact=True)
    mam = page.get_by_role("button", name="Mam już konto", exact=True)
    zaloz.focus()

    page.keyboard.press("Enter")
    expect(mam).to_be_focused(timeout=LIMIT_MS)
    page.keyboard.press("Enter")
    expect(zaloz).to_be_focused(timeout=LIMIT_MS)


def test_blad_wylogowania_widac_w_karcie_z_przyciskami_wylogowania(zalogowana_strona):
    page = zalogowana_strona
    page.set_viewport_size(TELEFON)
    page.route("**/api/konto/wyloguj",
               lambda t: t.fulfill(status=500, json={"detail": "Wylogowanie nieudane."}))
    page.get_by_test_id("pasek-dolny").get_by_role("button", name="Ja", exact=True).click()

    page.get_by_role("button", name="Wyloguj", exact=True).click(timeout=LIMIT_MS)
    komunikat = page.get_by_role("alert").filter(has_text="Wylogowanie nieudane.")
    expect(komunikat).to_be_visible(timeout=LIMIT_MS)

    # karta komunikatu: pierwszy przodek z tlem i ramka (jak w KARTA)
    napisy = komunikat.evaluate("""e => {
      for (let k = e.parentElement; k && k !== document.body; k = k.parentElement) {
        const s = getComputedStyle(k);
        if (s.backgroundColor !== 'rgba(0, 0, 0, 0)' && s.borderTopStyle !== 'none'
            && parseFloat(s.borderTopWidth) > 0)
          return [...k.querySelectorAll('button')].map(b => b.innerText.trim());
      }
      return null;
    }""")
    assert napisy == ["Wyloguj", "Wyloguj ze wszystkich urządzeń"], napisy


@pytest.mark.parametrize(("fragment", "rola"), [("#zaproszenie=Ab_9-Z", "status"),
                                                ("#google_blad=anulowano", "alert")],
                         ids=["zaproszenie", "blad_google"])
def test_komunikat_dla_goscia_miesci_sie_w_szerokosci_karty(page, adres_kokpitu, fragment, rola):
    page.set_viewport_size(DESKTOP)
    page.goto(f"{adres_kokpitu}/{fragment}")
    komunikat = page.get_by_role(rola)
    expect(komunikat).to_be_visible(timeout=LIMIT_MS)

    karta, ramka = _karta(page), komunikat.bounding_box()

    assert ramka["x"] >= karta["x"] - 0.5, (ramka, karta)
    assert ramka["x"] + ramka["width"] <= karta["x"] + karta["width"] + 0.5, (ramka, karta)
