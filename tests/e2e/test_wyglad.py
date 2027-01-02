"""Wyglad Ustawien i belki (HAR-321): telefon 390 px, zakladki, karty runnerow.

Kontrakt z frontem:
- `role="tablist"` "Sekcje ustawień" z zakladkami Instancja (domyslna), Zespół, Tokeny, Runnery;
- panele `role="tabpanel"` sa stale zamontowane, nieaktywne maja `hidden`;
- regiony: Poczta i Powiadomienia (Instancja), Zespół, Tokeny runnerów, Runnery;
- panel Runnery: ladowanie "Ładowanie…", blad `role="alert"`, pusta lista bez obu.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from test_wybor_ticketu import _zasiej_projekt
from test_zespol import (
    LIMIT_MS,
    NAZWA_B,
    _czlonek_tylko_jednego_zespolu,
    _dwa_zespoly,
    _osoba_w_zespole,
    _otworz_zakladke,
    _przelacznik,
    _w_bazie,
    _zespoly_sesji,
)
from cockpit.db.models import Runner, Tenant
from sesja_testowa import zaloz_runnera

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

SZEROKOSC = 390
ZAKLADKI = ["Instancja", "Zespół", "Tokeny", "Runnery"]
REGIONY = {
    "Instancja": ["Poczta", "Powiadomienia"],
    "Zespół": ["Zespół"],
    "Tokeny": ["Tokeny runnerów"],
    "Runnery": ["Runnery"],
}
# Dlugie nazwy sciskaja belke: przy krotkich etykieta miesci sie takze bez reguly.
DLUGI_ZESPOL = "Piekarnia-Rzemieslnicza-Na-Rogu-Dlugiej-I-Krotkiej"
DLUGI_PROJEKT = "sklep-internetowy-z-pieczywem-i-wypiekami-sezonowymi"

# Pola, przyciski i zakladki widoczne na ekranie; dla checkboxa i radia klika sie cala etykiete.
ELEMENTY = """() => [...document.querySelectorAll(
    '[data-testid="belka-gorna"] select, [data-testid="belka-gorna"] button, '
    + '[data-testid="tresc"] input:not([type="hidden"]), [data-testid="tresc"] select, '
    + '[data-testid="tresc"] textarea, [data-testid="tresc"] button, [data-testid="tresc"] [role="tab"]')]
  .filter(e => e.checkVisibility())
  .map(e => {
    const cel = ['checkbox', 'radio'].includes(e.type) ? (e.closest('label') || e) : e;
    const r = cel.getBoundingClientRect();
    return {
      opis: `${e.tagName.toLowerCase()}[${e.type || ''}] `
        + (e.getAttribute('aria-label') || e.closest('label')?.innerText || e.innerText || '').slice(0, 60),
      w_panelu: e.closest('[role="tabpanel"]') !== null,
      wysokosc: r.height, lewo: r.left, prawo: r.right,
    };
  })"""

# Liczba wierszy, w ktorych przegladarka narysowala samo slowo etykiety (0 = nie ma etykiety).
WIERSZE_SLOWA = """(belka, slowo) => {
  const wezly = document.createTreeWalker(belka, NodeFilter.SHOW_TEXT);
  for (let w = wezly.nextNode(); w; w = wezly.nextNode()) {
    if (w.textContent.trim() !== slowo || w.parentElement.closest('option')) continue;
    const zakres = document.createRange();
    const od = w.textContent.indexOf(slowo);
    zakres.setStart(w, od);
    zakres.setEnd(w, od + slowo.length);
    return new Set([...zakres.getClientRects()].map(r => Math.round(r.top))).size;
  }
  return 0;
}"""


# Styl strzalki kazdej widocznej listy. Polozenie porownujemy z probka, bo przegladarka
# zapisuje "14 px od prawej" na rozne sposoby; szerokosc ikony to `background-size` albo sam SVG.
LISTY = """async () => {
  const probka = document.body.appendChild(document.createElement('div'));
  const polozenia = ['right 14px center', 'calc(100% - 14px) 50%'].map(p => {
    probka.style.backgroundPosition = p;
    const s = getComputedStyle(probka);
    return `${s.backgroundPositionX} | ${s.backgroundPositionY}`;
  });
  probka.remove();
  const listy = [...document.querySelectorAll('select')]
    .filter(e => e.checkVisibility() && !e.multiple && e.size <= 1);
  return Promise.all(listy.map(async e => {
    const s = getComputedStyle(e);
    const adres = /^url\\("(.*)"\\)$/s.exec(s.backgroundImage)?.[1].replace(/\\\\"/g, '"') ?? '';
    let szerokosc = parseFloat(s.backgroundSize);
    if (Number.isNaN(szerokosc) && adres) {
      const obraz = new Image();
      obraz.src = adres;
      await Promise.race([obraz.decode(), new Promise((_, nie) => setTimeout(() => nie(new Error('ikona')), 5000))]);
      szerokosc = obraz.naturalWidth;
    }
    return {
      opis: e.getAttribute('aria-label') || e.closest('label')?.innerText.slice(0, 40) || '',
      w_belce: e.closest('[data-testid="belka-gorna"]') !== null,
      appearance: s.appearance, obraz: s.backgroundImage, powtarzanie: s.backgroundRepeat,
      na_miejscu: polozenia.includes(`${s.backgroundPositionX} | ${s.backgroundPositionY}`),
      polozenie: `${s.backgroundPositionX} | ${s.backgroundPositionY}`,
      ikona: szerokosc || 0, odstep: parseFloat(s.paddingRight),
    };
  }));
}"""


def _region(page, nazwa: str):
    return page.get_by_role("region", name=nazwa, exact=True)


def _zakladki(page):
    return page.get_by_role("tablist", name="Sekcje ustawień", exact=True).get_by_role("tab")


def _ustawienia(page, adres: str) -> None:
    page.goto(f"{adres}/ustawienia")
    expect(_zakladki(page)).to_have_text(ZAKLADKI, timeout=LIMIT_MS)


def _wygeneruj_token(page):
    sekcja = _region(page, "Tokeny runnerów")
    sekcja.get_by_label("Nazwa", exact=True).fill("laptop-testowy", timeout=LIMIT_MS)
    sekcja.get_by_role("button", name="Wygeneruj token", exact=True).click(timeout=LIMIT_MS)
    pole = sekcja.get_by_label("Token", exact=True)
    expect(pole).to_be_visible(timeout=LIMIT_MS)
    return pole


def _zapros(page, email: str):
    sekcja = _region(page, "Zespół")
    formularz = sekcja.get_by_role("form", name="Zaproś do zespołu", exact=True)
    formularz.get_by_label("E-mail").fill(email, timeout=LIMIT_MS)
    formularz.get_by_role("button", name="Zaproś", exact=True).click(timeout=LIMIT_MS)
    link = sekcja.get_by_label("Link zaproszenia")
    expect(link).to_be_visible(timeout=LIMIT_MS)
    return link


def _wypelnij_zakladke(page, zakladka: str, runner: str) -> None:
    """Doprowadza zakladke do stanu z kompletem pol i przyciskow i czeka, az sie narysuja."""
    if zakladka == "Instancja":
        _region(page, "Powiadomienia").get_by_label("Cisza nocna").check(timeout=LIMIT_MS)
        expect(page.get_by_label("Strefa czasowa")).to_be_visible(timeout=LIMIT_MS)
        expect(_region(page, "Poczta").get_by_role(
            "button", name="Wyślij wiadomość testową", exact=True)).to_be_visible(timeout=LIMIT_MS)
    elif zakladka == "Zespół":
        _zapros(page, "nowa-osoba@example.com")
        expect(_region(page, "Zespół").get_by_role(
            "button", name="Przekaż własność", exact=True)).to_be_visible(timeout=LIMIT_MS)
        expect(_region(page, "Zespół").get_by_role(
            "button", name="Wyślij ponownie", exact=True)).to_be_visible(timeout=LIMIT_MS)
    elif zakladka == "Tokeny":
        _wygeneruj_token(page)
        expect(_region(page, "Tokeny runnerów").get_by_role(
            "button", name="Odwołaj", exact=True).first).to_be_visible(timeout=LIMIT_MS)
    else:
        expect(_region(page, "Runnery").get_by_text(runner)).to_be_visible(timeout=LIMIT_MS)


@pytest.mark.parametrize("zakladka", ZAKLADKI)
def test_na_telefonie_kazde_pole_i_przycisk_w_ustawieniach_ma_44_px_i_miesci_sie_w_oknie(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela, tmp_path, zakladka
):
    page = zalogowana_strona
    (zespol,) = _zespoly_sesji(czysta_baza, dane_wlasciciela[0])
    _zasiej_projekt(tmp_path / "sklep", DLUGI_PROJEKT)
    _osoba_w_zespole(czysta_baza, zespol)
    page.set_viewport_size({"width": SZEROKOSC, "height": 800})
    _ustawienia(page, adres_kokpitu)
    _otworz_zakladke(page, zakladka)
    (runner,) = _nazwy_runnerow(czysta_baza)
    _wypelnij_zakladke(page, zakladka, runner)

    elementy = page.evaluate(ELEMENTY)

    assert elementy, "nie znaleziono zadnego pola ani przycisku"
    # karty runnerow to sama tresc; na pozostalych zakladkach brak kontrolek = nic nie zbadano
    if zakladka != "Runnery":
        assert [e for e in elementy if e["w_panelu"]], f"panel {zakladka} bez pol i przyciskow"
    za_niskie = [e for e in elementy if e["wysokosc"] < 43.5]
    assert not za_niskie, za_niskie
    poza_oknem = [e for e in elementy if e["lewo"] < -0.5 or e["prawo"] > SZEROKOSC + 0.5]
    assert not poza_oknem, poza_oknem
    assert page.evaluate("document.documentElement.scrollWidth") <= SZEROKOSC


def _nazwy_runnerow(url: str) -> list[str]:
    async def op(maker):
        async with maker() as s:
            return list((await s.execute(select(Runner.name))).scalars())

    return _w_bazie(url, op)


@pytest.mark.parametrize("szerokosc", [1360, SZEROKOSC])
def test_kazda_lista_rozwijana_ma_wspolna_strzalke_14_px_od_prawej_i_tekst_pod_nia_nie_wchodzi(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela, tmp_path, szerokosc
):
    page = zalogowana_strona
    (zespol,) = _zespoly_sesji(czysta_baza, dane_wlasciciela[0])
    _zasiej_projekt(tmp_path / "sklep", DLUGI_PROJEKT)
    _osoba_w_zespole(czysta_baza, zespol)
    page.set_viewport_size({"width": szerokosc, "height": 900})
    _ustawienia(page, adres_kokpitu)
    for nazwa in ("Zespół", "Projekt"):
        expect(page.get_by_test_id("belka-gorna").get_by_role(
            "combobox", name=nazwa, exact=True)).to_be_visible(timeout=LIMIT_MS)
    znalezione = {}

    for zakladka in ZAKLADKI:
        _otworz_zakladke(page, zakladka)
        if zakladka == "Zespół":    # rola wlasciciela, drugiej osoby i w zaproszeniu
            expect(_region(page, "Zespół").get_by_role("combobox")).to_have_count(3, timeout=LIMIT_MS)
        znalezione[zakladka] = page.evaluate(LISTY)

    assert len([e for e in znalezione["Zespół"] if not e["w_belce"]]) >= 3, znalezione["Zespół"]
    listy = [e for z in znalezione.values() for e in z]
    assert len([e for e in listy if e["w_belce"]]) >= 2, "nie zbadano list w belce"
    domyslne = [e for e in listy if e["appearance"] != "none"]
    assert not domyslne, f"domyslna strzalka przegladarki: {domyslne}"
    assert all(e["obraz"].startswith('url("data:image/svg+xml') for e in listy), listy
    assert len({e["obraz"] for e in listy}) == 1, "listy maja rozne strzalki"
    zle_polozone = [e for e in listy if not e["na_miejscu"] or e["powtarzanie"] != "no-repeat"]
    assert not zle_polozone, zle_polozone
    pod_strzalka = [e for e in listy if not 0 < e["ikona"] <= 24 or e["odstep"] < 14 + e["ikona"]]
    assert not pod_strzalka, pod_strzalka


def test_na_telefonie_etykiety_zespol_i_projekt_w_belce_nie_lamia_sie_na_dwa_wiersze(
    zalogowana_strona, czysta_baza, dane_wlasciciela, tmp_path
):
    page = zalogowana_strona
    (zespol,) = _zespoly_sesji(czysta_baza, dane_wlasciciela[0])

    async def nazwij(maker):
        async with maker() as s:
            (await s.get(Tenant, zespol)).name = DLUGI_ZESPOL
            await s.commit()

    _w_bazie(czysta_baza, nazwij)
    _zasiej_projekt(tmp_path / "sklep", DLUGI_PROJEKT)
    page.set_viewport_size({"width": SZEROKOSC, "height": 800})
    page.reload()
    belka = page.get_by_test_id("belka-gorna")
    wybory = [belka.get_by_role("combobox", name=n, exact=True) for n in ("Zespół", "Projekt")]
    for wybor in wybory:
        expect(wybor).to_be_visible(timeout=LIMIT_MS)

    for slowo in ("Zespół", "Projekt"):
        assert belka.evaluate(WIERSZE_SLOWA, slowo) == 1, f"etykieta {slowo} zlamana albo zgubiona"

    for wybor in wybory:
        ramka = wybor.bounding_box()
        assert ramka["x"] >= 0 and ramka["x"] + ramka["width"] <= SZEROKOSC, ramka


def test_na_telefonie_przycisk_usun_stoi_w_jednym_wierszu_z_lista_roli_tej_osoby(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela
):
    page = zalogowana_strona
    (zespol,) = _zespoly_sesji(czysta_baza, dane_wlasciciela[0])
    email, _ = _osoba_w_zespole(czysta_baza, zespol)
    page.set_viewport_size({"width": SZEROKOSC, "height": 800})
    _ustawienia(page, adres_kokpitu)
    _otworz_zakladke(page, "Zespół")
    wiersz = _region(page, "Zespół").get_by_role("row").filter(has_text=email)
    lista = wiersz.get_by_role("combobox", name=f"Rola: {email}", exact=True)
    usun = wiersz.get_by_role("button", name="Usuń", exact=True)
    expect(lista).to_be_visible(timeout=LIMIT_MS)
    expect(usun).to_be_visible(timeout=LIMIT_MS)

    # jeden odczyt: dwa osobne pomiary potrafia trafic na uklad przed i po przelaniu strony
    rola, przycisk = wiersz.evaluate("""w => [
        w.querySelector('select'),
        [...w.querySelectorAll('button')].find(b => b.textContent.trim() === 'Usuń'),
    ].map(e => { const r = e.getBoundingClientRect();
                 return {x: r.x, y: r.y, width: r.width, height: r.height}; })""")

    # ukryty element ma same zera i przeszedlby obie asercje ponizej
    assert all(r["width"] > 0 and r["height"] > 0 for r in (rola, przycisk)), (rola, przycisk)
    srodki = [r["y"] + r["height"] / 2 for r in (rola, przycisk)]
    assert abs(srodki[0] - srodki[1]) <= 3, (rola, przycisk)
    assert przycisk["x"] >= rola["x"] + rola["width"], (rola, przycisk)


def test_przy_768_px_dlugi_adres_czlonka_nie_wypycha_przyciskow_poza_karte_zespolu(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela
):
    page = zalogowana_strona
    (zespol,) = _zespoly_sesji(czysta_baza, dane_wlasciciela[0])
    # bez lacznika: adresu nie da sie zlamac w zwyklym miejscu
    adres = "aleksandra.wisniewskakowalczykowska@przedsiebiorstwo.pl"
    _czlonek_tylko_jednego_zespolu(czysta_baza, zespol, adres, "haslo-pomiarowe-1")
    page.set_viewport_size({"width": 768, "height": 900})
    _ustawienia(page, adres_kokpitu)
    _otworz_zakladke(page, "Zespół")
    sekcja = _region(page, "Zespół")
    expect(sekcja.get_by_role("row").filter(has_text=adres)).to_be_visible(timeout=LIMIT_MS)
    for nazwa in ("Opuść zespół", "Usuń", "Przekaż własność"):
        expect(sekcja.get_by_role("button", name=nazwa, exact=True)).to_be_visible(timeout=LIMIT_MS)
    karta = sekcja.bounding_box()

    ramki = {p.inner_text(): p.bounding_box() for p in sekcja.get_by_role("table").get_by_role("button").all()}

    poza_karta = {
        nazwa: round(r["x"] + r["width"] - karta["x"] - karta["width"])
        for nazwa, r in ramki.items()
        if r["x"] < karta["x"] - 0.5 or r["x"] + r["width"] > karta["x"] + karta["width"] + 0.5
    }
    assert not poza_karta, f"przyciski wystaja poza karte (px w prawo): {poza_karta}"


def _kolor(page, token: str) -> str:
    """Token z :root jako `rgb(...)`, czyli tak, jak przegladarka podaje kolory elementow."""
    return page.evaluate("""t => {
        const probka = document.body.appendChild(document.createElement('div'));
        probka.style.color = `var(${t})`;
        const kolor = getComputedStyle(probka).color;
        probka.remove();
        return kolor;
    }""", token)


def test_pole_lista_i_przycisk_wybrane_klawiatura_maja_obrys_w_kolorze_akcentu(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela
):
    page = zalogowana_strona
    email, _ = dane_wlasciciela
    _ustawienia(page, adres_kokpitu)
    _otworz_zakladke(page, "Zespół")
    sekcja = _region(page, "Zespół")
    formularz = sekcja.get_by_role("form", name="Zaproś do zespołu", exact=True)
    akcent = _kolor(page, "--accent")
    def obrys(element) -> None:
        expect(element).to_be_focused(timeout=LIMIT_MS)
        expect(element).to_have_css("outline-style", "solid", timeout=LIMIT_MS)
        expect(element).to_have_css("outline-width", "2px", timeout=LIMIT_MS)
        expect(element).to_have_css("outline-color", akcent, timeout=LIMIT_MS)

    pole = formularz.get_by_label("Adres e-mail")
    pole.click(timeout=LIMIT_MS)
    obrys(pole)
    page.keyboard.press("Tab")
    obrys(formularz.get_by_role("combobox"))
    page.keyboard.press("Tab")
    obrys(formularz.get_by_role("button", name="Zaproś", exact=True))
    # przycisk w tabeli ma inny styl bazowy niz "Zaprosz"
    sekcja.get_by_role("combobox", name=f"Rola: {email}", exact=True).focus(timeout=LIMIT_MS)
    page.keyboard.press("Tab")
    obrys(sekcja.get_by_role("button", name="Opuść zespół", exact=True))


def test_komorki_tabeli_czlonkow_maja_jeden_odstep_i_linie_miedzy_wierszami(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela
):
    page = zalogowana_strona
    (zespol,) = _zespoly_sesji(czysta_baza, dane_wlasciciela[0])
    _osoba_w_zespole(czysta_baza, zespol)
    _ustawienia(page, adres_kokpitu)
    _otworz_zakladke(page, "Zespół")
    tabela = _region(page, "Zespół").get_by_role("table")
    expect(tabela.get_by_role("row")).to_have_count(3, timeout=LIMIT_MS)    # naglowek i dwie osoby
    wiersze = tabela.evaluate("""t => [...t.rows].map(w => {
        const linia = e => { const s = getComputedStyle(e);
            return `${s.borderBottomWidth} ${s.borderBottomStyle} ${s.borderBottomColor}`; };
        return {wiersz: linia(w), komorki: [...w.cells].map(k => {
            const s = getComputedStyle(k);
            return {linia: linia(k), gora: s.paddingTop, dol: s.paddingBottom,
                    lewo: s.paddingLeft, prawo: s.paddingRight};
        })};
    })""")

    komorki = [k for w in wiersze[1:] for k in w["komorki"]]
    odstepy = {(k["gora"], k["dol"]) for k in komorki}
    assert len(odstepy) == 1 and "0px" not in odstepy.pop(), komorki
    brzegi = {(w["komorki"][0]["lewo"], w["komorki"][-1]["prawo"]) for w in wiersze}
    assert len(brzegi) == 1 and "0px" not in brzegi.pop(), wiersze
    # linie rysuje wiersz albo kazda jego komorka; pod ostatnim wierszem stoi juz ramka karty
    kreska = f"1px solid {_kolor(page, '--line')}"
    for w in wiersze[:-1]:
        assert w["wiersz"] == kreska or all(k["linia"] == kreska for k in w["komorki"]), w


def test_kazda_zakladka_pokazuje_swoja_tresc_i_chowa_tresc_pozostalych(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela
):
    page = zalogowana_strona
    (zespol,) = _zespoly_sesji(czysta_baza, dane_wlasciciela[0])

    async def drugi_runner(maker):
        await zaloz_runnera(maker, zespol, "runner-z-bazy", "token-runnera-z-bazy")

    _w_bazie(czysta_baza, drugi_runner)
    _ustawienia(page, adres_kokpitu)
    expect(_zakladki(page).and_(page.locator("[aria-selected='true']"))).to_have_text(["Instancja"])

    for zakladka in [*ZAKLADKI[1:], ZAKLADKI[0]]:
        _otworz_zakladke(page, zakladka)

        expect(_zakladki(page).and_(page.locator("[aria-selected='true']"))).to_have_text([zakladka])
        expect(page.get_by_role("tabpanel")).to_have_count(1)
        for inna, regiony in REGIONY.items():
            for nazwa in regiony:
                expect(_region(page, nazwa)).to_have_count(1 if inna == zakladka else 0, timeout=LIMIT_MS)
        if zakladka == "Runnery":
            expect(_region(page, "Runnery")).to_contain_text("runner-z-bazy", timeout=LIMIT_MS)


def test_token_jednorazowy_link_zaproszenia_i_niezapisany_formularz_przezywaja_zmiane_zakladki(
    zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    _ustawienia(page, adres_kokpitu)
    powiadomienia = _region(page, "Powiadomienia")
    powiadomienia.get_by_label("Cisza nocna").check(timeout=LIMIT_MS)
    powiadomienia.get_by_label("Strefa czasowa").fill("Europe/Lisbon")
    _otworz_zakladke(page, "Tokeny")
    pole_tokenu = _wygeneruj_token(page)
    token = pole_tokenu.input_value(timeout=LIMIT_MS)
    assert token
    _otworz_zakladke(page, "Zespół")
    pole_linku = _zapros(page, "nowa-osoba@example.com")
    link = pole_linku.input_value(timeout=LIMIT_MS)
    assert link

    _otworz_zakladke(page, "Runnery")
    _otworz_zakladke(page, "Instancja")
    expect(powiadomienia.get_by_label("Strefa czasowa")).to_have_value("Europe/Lisbon")
    _otworz_zakladke(page, "Tokeny")
    expect(pole_tokenu).to_have_value(token)
    _otworz_zakladke(page, "Zespół")
    expect(pole_linku).to_have_value(link)


@pytest.mark.parametrize(("online", "stan"), [(True, "online"), (False, "offline")])
def test_karta_runnera_pokazuje_nazwe_wersje_stan_i_backendy(
    zalogowana_strona, adres_kokpitu, online, stan
):
    page = zalogowana_strona
    page.route("**/api/runners", lambda t: t.fulfill(json=[{
        "id": "r1", "name": "macbook-testowy", "version": "9.8.7", "online": online,
        "backends": [{"nazwa": "claude", "auth": "subscription"}, {"nazwa": "codex", "auth": "api_key"}],
        "last_seen_at": None,
    }]))
    _ustawienia(page, adres_kokpitu)

    _otworz_zakladke(page, "Runnery")

    karty = _region(page, "Runnery")
    for napis in ("macbook-testowy", "9.8.7", stan, "claude — subskrypcja", "codex — klucz API"):
        expect(karty).to_contain_text(napis, timeout=LIMIT_MS)
    expect(karty).not_to_contain_text("offline" if online else "online")

    tlo = "e => getComputedStyle(e).backgroundColor.match(/[\\d.]+/g).slice(0, 3).map(Number)"
    subskrypcja = karty.get_by_text("claude — subskrypcja", exact=True).evaluate(tlo)
    klucz = karty.get_by_text("codex — klucz API", exact=True).evaluate(tlo)
    assert subskrypcja != klucz, "chip subskrypcji i klucza API maja to samo tlo"
    zielone = [t[1] > max(t[0], t[2]) for t in (subskrypcja, klucz)]
    assert zielone == [True, False], (subskrypcja, klucz)


TYLKO_ODCZYT = (
    "Projekty tego runnera są w trybie tylko do odczytu — "
    "edycja skilli i uruchamianie wymagają połączenia."
)


@pytest.mark.parametrize(("online", "widziany_dni_temu", "stan"), [
    (False, 2, "offline od 2 dni"),
    (False, None, "offline"),
    (True, 2, "online"),
])
def test_runner_bez_polaczenia_mowi_od_kiedy_i_ze_jego_projekty_sa_tylko_do_odczytu(
    zalogowana_strona, adres_kokpitu, online, widziany_dni_temu, stan
):
    widziany = None
    if widziany_dni_temu is not None:    # godzina zapasu: "2 dni" i przy obcinaniu, i przy zaokraglaniu
        widziany = (datetime.now(timezone.utc) - timedelta(days=widziany_dni_temu, hours=1)).isoformat()
    page = zalogowana_strona
    page.route("**/api/runners", lambda t: t.fulfill(json=[{
        "id": "r1", "name": "macbook-testowy", "version": "9.8.7", "online": online,
        "backends": [], "last_seen_at": widziany,
    }]))
    _ustawienia(page, adres_kokpitu)

    _otworz_zakladke(page, "Runnery")

    karty = _region(page, "Runnery")
    expect(karty).to_contain_text("macbook-testowy", timeout=LIMIT_MS)
    expect(karty).to_contain_text(stan, timeout=LIMIT_MS)
    if widziany is None or online:
        expect(karty).not_to_contain_text("offline od")
    if online:
        expect(karty).not_to_contain_text("offline")
        expect(karty).not_to_contain_text(TYLKO_ODCZYT)
    else:
        expect(karty).to_contain_text(TYLKO_ODCZYT)


def test_ladowanie_blad_i_brak_runnerow_to_trzy_rozne_komunikaty(zalogowana_strona, adres_kokpitu):
    page = zalogowana_strona
    karty = _region(page, "Runnery")
    alert = karty.get_by_role("alert")

    def otworz(obsluga) -> None:
        page.unroute_all(behavior="ignoreErrors")
        page.route("**/api/runners", obsluga)
        _ustawienia(page, adres_kokpitu)
        _otworz_zakladke(page, "Runnery")

    otworz(lambda t: None)    # bez odpowiedzi: trwa ladowanie
    expect(karty).to_contain_text("Ładowanie…", timeout=LIMIT_MS)
    expect(alert).to_have_count(0)
    ladowanie = karty.inner_text()

    otworz(lambda t: t.fulfill(status=500, json={"detail": "awaria"}))
    expect(alert).to_be_visible(timeout=LIMIT_MS)
    expect(karty).not_to_contain_text("Ładowanie…")
    blad = karty.inner_text()

    otworz(lambda t: t.fulfill(json=[]))
    expect(karty).not_to_contain_text("Ładowanie…", timeout=LIMIT_MS)
    expect(alert).to_have_count(0)
    pusto = karty.inner_text()
    assert "Brak runnerów." in pusto

    assert len({ladowanie, blad, pusto}) == 3, (ladowanie, blad, pusto)


# ------------------------------------------------------------- rework po review: wyglad wg planszy


@pytest.mark.parametrize("stan", ["zespol-bez-projektow", "link-do-innego-zespolu", "nieudane-przelaczenie"])
def test_na_telefonie_komunikat_w_belce_nie_zaslania_ani_nie_zweza_list_zespolu_i_projektu(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela, stan
):
    page = zalogowana_strona
    belka = page.get_by_test_id("belka-gorna")
    zespol_b = None
    if stan != "zespol-bez-projektow":
        _, zespol_b = _dwa_zespoly(czysta_baza, dane_wlasciciela[0])
    page.set_viewport_size({"width": SZEROKOSC, "height": 800})
    page.goto(f"{adres_kokpitu}/?zespol={zespol_b}" if stan == "link-do-innego-zespolu" else adres_kokpitu)
    nazwy = ["Zespół"] if stan == "zespol-bez-projektow" else ["Zespół", "Projekt"]
    listy = {n: belka.get_by_role("combobox", name=n, exact=True) for n in nazwy}
    for lista in listy.values():
        expect(lista).to_be_visible(timeout=LIMIT_MS)
    if stan == "zespol-bez-projektow":
        komunikat = belka.get_by_text("Brak projektów.")
    elif stan == "link-do-innego-zespolu":
        komunikat = belka.get_by_role("status")
    else:
        page.route("**/api/zespoly/aktywny", lambda t: t.fulfill(status=500, json={"detail": "awaria"}))
        _przelacznik(page).select_option(label=NAZWA_B, timeout=LIMIT_MS)
        komunikat = belka.get_by_role("alert")
    expect(komunikat).to_be_visible(timeout=LIMIT_MS)

    ramki = {n: e.bounding_box() for n, e in [*listy.items(), ("komunikat", komunikat)]}
    pomiar = {n: {k: round(v) for k, v in r.items()} for n, r in ramki.items()}
    szerokosc_strony = page.evaluate("document.documentElement.scrollWidth")

    bledy = []
    nazwane = list(ramki.items())
    for i, (a, r) in enumerate(nazwane):
        if r["x"] < -0.5 or r["x"] + r["width"] > SZEROKOSC + 0.5:
            bledy.append(f"{a} poza oknem")
        for b, s in nazwane[i + 1:]:
            if (min(r["x"] + r["width"], s["x"] + s["width"]) - max(r["x"], s["x"]) > 0.5
                    and min(r["y"] + r["height"], s["y"] + s["height"]) - max(r["y"], s["y"]) > 0.5):
                bledy.append(f"{a} nachodzi na: {b}")
    bledy += [f"lista {n} wezsza niz 80 px" for n in nazwy if ramki[n]["width"] < 80]
    if len(nazwy) == 2 and abs(ramki["Zespół"]["y"] - ramki["Projekt"]["y"]) > 3:
        bledy.append("listy Zespol i Projekt w roznych rzedach")
    if szerokosc_strony > SZEROKOSC:
        bledy.append(f"przewijanie w poziomie: {szerokosc_strony}")
    assert not bledy, (bledy, pomiar)


STYL = """e => { const s = getComputedStyle(e); return {
    tekst: s.fontSize, waga: s.fontWeight, promien: s.borderTopLeftRadius,
    wysokosc: Math.round(e.getBoundingClientRect().height)}; }"""

# Styl elementu, ktory bezposrednio trzyma dany napis.
STYL_NAPISU = """(korzen, napis) => {
  const wezly = document.createTreeWalker(korzen, NodeFilter.SHOW_TEXT);
  for (let w = wezly.nextNode(); w; w = wezly.nextNode()) {
    if (w.textContent.trim() !== napis || w.parentElement.closest('option')) continue;
    const s = getComputedStyle(w.parentElement);
    return {tekst: s.fontSize, waga: s.fontWeight};
  }
  return null;
}"""


def _zespol_z_druga_osoba(page, adres: str, url: str, email: str, szerokosc: int) -> str:
    """Otwiera zakladke Zespół z dwiema osobami; zwraca adres drugiej."""
    (zespol,) = _zespoly_sesji(url, email)
    druga, _ = _osoba_w_zespole(url, zespol)
    page.set_viewport_size({"width": szerokosc, "height": 900})
    _ustawienia(page, adres)
    _otworz_zakladke(page, "Zespół")
    expect(_region(page, "Zespół").get_by_role("row").filter(has_text=druga)).to_be_visible(timeout=LIMIT_MS)
    return druga


def _formularz_zaproszenia(page):
    return _region(page, "Zespół").get_by_role("form", name="Zaproś do zespołu", exact=True)


def _cisza_nocna(page):
    powiadomienia = _region(page, "Powiadomienia")
    powiadomienia.get_by_label("Cisza nocna").check(timeout=LIMIT_MS)
    return powiadomienia


POLE_TELEFONU = {"tekst": "16px", "promien": "8px", "wysokosc": 46}
GLOWNY_TELEFONU = {"promien": "8px", "wysokosc": 46}
# nazwa: (zakladka, jak znalezc, czego oczekuje plansza telefonu)
KONTROLKI = {
    "adres-zaproszenia": ("Zespół", lambda p: _formularz_zaproszenia(p).get_by_label("Adres e-mail"), POLE_TELEFONU),
    "rola-w-zaproszeniu": ("Zespół", lambda p: _formularz_zaproszenia(p).get_by_role("combobox"), POLE_TELEFONU),
    "nazwa-tokenu": (
        "Tokeny", lambda p: _region(p, "Tokeny runnerów").get_by_label("Nazwa", exact=True), POLE_TELEFONU),
    "godzina-ciszy": ("Instancja", lambda p: _cisza_nocna(p).get_by_label("Od", exact=True), POLE_TELEFONU),
    "zwykly-przycisk": (
        "Zespół", lambda p: _region(p, "Zespół").get_by_role("button", name="Przekaż własność", exact=True),
        {"tekst": "14px", "promien": "8px"}),
    "przycisk-zapros": (
        "Zespół", lambda p: _formularz_zaproszenia(p).get_by_role("button", name="Zaproś", exact=True),
        GLOWNY_TELEFONU),
    "przycisk-token": (
        "Tokeny", lambda p: _region(p, "Tokeny runnerów").get_by_role("button", name="Wygeneruj token", exact=True),
        GLOWNY_TELEFONU),
    "przycisk-powiadomien": (
        "Instancja",
        lambda p: _region(p, "Powiadomienia").get_by_role("button", name="Zapisz powiadomienia", exact=True),
        GLOWNY_TELEFONU),
    "rola-czlonka": (
        "Zespół", lambda p: _region(p, "Zespół").get_by_role("combobox", name="Rola: druga-"),
        {"tekst": "14px", "promien": "8px", "wysokosc": 44}),
}


@pytest.mark.parametrize("kontrolka", KONTROLKI)
def test_na_telefonie_pola_listy_i_przyciski_maja_rozmiary_z_planszy(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela, kontrolka
):
    page = zalogowana_strona
    zakladka, znajdz, oczekiwane = KONTROLKI[kontrolka]
    _zespol_z_druga_osoba(page, adres_kokpitu, czysta_baza, dane_wlasciciela[0], SZEROKOSC)
    _otworz_zakladke(page, zakladka)
    # "Cisza nocna" pokazuje przycisk zapisu i pola godzin dopiero po pobraniu ustawien
    element = znajdz(page)
    expect(element).to_be_visible(timeout=LIMIT_MS)

    styl = element.evaluate(STYL)

    assert {k: styl[k] for k in oczekiwane} == oczekiwane


@pytest.mark.parametrize("napis", ["Adres e-mail", "Rola", "Od", "Do"])
def test_na_telefonie_etykieta_pola_ma_14_px_i_polgruba_czcionke(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela, napis
):
    page = zalogowana_strona
    _zespol_z_druga_osoba(page, adres_kokpitu, czysta_baza, dane_wlasciciela[0], SZEROKOSC)
    if napis in ("Od", "Do"):
        _otworz_zakladke(page, "Instancja")
        korzen = _cisza_nocna(page)
        expect(korzen.get_by_label(napis, exact=True)).to_be_visible(timeout=LIMIT_MS)
    else:
        korzen = _formularz_zaproszenia(page)
        expect(korzen).to_be_visible(timeout=LIMIT_MS)

    assert korzen.evaluate(STYL_NAPISU, napis) == {"tekst": "14px", "waga": "500"}


@pytest.mark.parametrize("tytul", ["Czeka na decyzję", "Do odbioru", "Przerwany", "Nieudany", "E-mail", "Cisza nocna"])
def test_na_telefonie_tytul_opcji_powiadomien_jest_polgruby(zalogowana_strona, adres_kokpitu, tytul):
    page = zalogowana_strona
    page.set_viewport_size({"width": SZEROKOSC, "height": 900})
    _ustawienia(page, adres_kokpitu)
    powiadomienia = _region(page, "Powiadomienia")
    expect(powiadomienia.get_by_text(tytul, exact=True)).to_be_visible(timeout=LIMIT_MS)

    assert powiadomienia.evaluate(STYL_NAPISU, tytul) == {"tekst": "15px", "waga": "500"}


@pytest.mark.parametrize("szerokosc", [1360, SZEROKOSC])
def test_adres_czlonka_na_liscie_jest_pogrubiony_jak_na_planszy(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela, szerokosc
):
    page = zalogowana_strona
    druga = _zespol_z_druga_osoba(page, adres_kokpitu, czysta_baza, dane_wlasciciela[0], szerokosc)

    styl = _region(page, "Zespół").evaluate(STYL_NAPISU, druga)

    assert styl and int(styl["waga"]) >= 500, styl


@pytest.mark.parametrize("formularz", ["Zespół", "Tokeny"])
def test_na_szerokim_ekranie_pola_listy_i_przycisk_w_formularzu_maja_rowna_wysokosc(
    zalogowana_strona, adres_kokpitu, czysta_baza, dane_wlasciciela, formularz
):
    page = zalogowana_strona
    _zespol_z_druga_osoba(page, adres_kokpitu, czysta_baza, dane_wlasciciela[0], 1360)
    _otworz_zakladke(page, formularz)
    if formularz == "Zespół":
        korzen = _formularz_zaproszenia(page)
    else:
        korzen = _region(page, "Tokeny runnerów").locator("form")
    expect(korzen.get_by_role("button")).to_be_visible(timeout=LIMIT_MS)

    wysokosci = korzen.evaluate("""f => [...f.querySelectorAll('input, select, button')]
        .map(e => [`${e.tagName.toLowerCase()}[${e.type}]`, e.getBoundingClientRect().height])""")

    assert len(wysokosci) == 3, wysokosci
    assert max(h for _, h in wysokosci) - min(h for _, h in wysokosci) <= 1, wysokosci

    # stala wysokosc z nietknietym paddingiem zsuwa napis ponizej srodka przycisku
    przesuniecie = korzen.get_by_role("button").evaluate("""b => {
        const r = document.createRange();
        r.selectNodeContents(b);
        const t = r.getBoundingClientRect(), p = b.getBoundingClientRect();
        return (t.top + t.bottom) / 2 - (p.top + p.bottom) / 2;
    }""")
    assert abs(przesuniecie) <= 1, f"napis {przesuniecie} px od srodka przycisku"


def test_na_szerokim_ekranie_karty_runnerow_dzieli_odstep_z_planszy(zalogowana_strona, adres_kokpitu):
    page = zalogowana_strona
    nazwy = ("runner-testowy-1", "runner-testowy-2")
    page.route("**/api/runners", lambda t: t.fulfill(json=[
        {"id": n, "name": n, "version": "1.0.0", "online": True, "backends": [], "last_seen_at": None}
        for n in nazwy
    ]))
    page.set_viewport_size({"width": 1360, "height": 900})
    _ustawienia(page, adres_kokpitu)
    _otworz_zakladke(page, "Runnery")
    karty = _region(page, "Runnery")
    expect(karty.get_by_text(nazwy[1])).to_be_visible(timeout=LIMIT_MS)

    # karta = najblizszy przodek nazwy z ramka
    ramki = [karty.get_by_text(n).evaluate("""e => {
        while (parseFloat(getComputedStyle(e).borderTopWidth) === 0) e = e.parentElement;
        const r = e.getBoundingClientRect();
        return [r.top, r.bottom];
    }""") for n in nazwy]

    assert 12 <= ramki[1][0] - ramki[0][1] <= 16, ramki


# ------------------------------------------------------------- brakujace testy widocznosci


def test_przy_oczekujacym_zaproszeniu_widac_odwolaj_a_przy_nowym_linku_kopiuj_i_zamknij(
    zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    _ustawienia(page, adres_kokpitu)
    _otworz_zakladke(page, "Zespół")
    _zapros(page, "nowa-osoba@example.com")
    sekcja = _region(page, "Zespół")
    zaproszenie = sekcja.get_by_role("list", name="Oczekujące zaproszenia", exact=True).get_by_role(
        "listitem").filter(has_text="nowa-osoba@example.com")

    expect(zaproszenie.get_by_role("button", name="Odwołaj", exact=True)).to_be_visible(timeout=LIMIT_MS)
    for nazwa in ("Kopiuj", "Zamknij"):
        expect(sekcja.get_by_role("button", name=nazwa, exact=True)).to_be_visible(timeout=LIMIT_MS)


def test_po_nieudanym_pobraniu_powiadomien_sprobuj_ponownie_pokazuje_ustawienia(
    zalogowana_strona, adres_kokpitu
):
    page = zalogowana_strona
    ustawienia = "**/api/powiadomienia/ustawienia"
    page.route(ustawienia, lambda t: t.fulfill(status=500, json={"detail": "awaria"}))
    _ustawienia(page, adres_kokpitu)
    powiadomienia = _region(page, "Powiadomienia")
    ponow = powiadomienia.get_by_role("button", name="Spróbuj ponownie", exact=True)
    expect(ponow).to_be_visible(timeout=LIMIT_MS)
    page.unroute(ustawienia)

    ponow.click(timeout=LIMIT_MS)

    expect(powiadomienia.get_by_label("Cisza nocna")).to_be_visible(timeout=LIMIT_MS)
    expect(powiadomienia.get_by_role("alert")).to_have_count(0)
