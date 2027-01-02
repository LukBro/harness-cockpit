"""Ustawienia → Tokeny: token pokazany raz, lista i odwolanie (HAR-127).

Selektory wg kontraktu UI: sekcja "Tokeny runnerów" (aria-label; panel "Runnery" to co innego),
pola "Nazwa", "Ważny do", "Token", przyciski "Wygeneruj token", "Kopiuj", "Zamknij", "Odwołaj".
Wiersz listy rozpoznajemy po prefiksie tokenu: nazwe runnera nadpisuje jego zameldowanie.
"""
from __future__ import annotations

import asyncio
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from procesy import uruchom_i_zbierz
from test_zespol import _otworz_zakladke

pytestmark = [pytest.mark.e2e, pytest.mark.baza]

KORZEN = Path(__file__).resolve().parents[2]
LIMIT_S = 10
LIMIT_MS = LIMIT_S * 1000
LIMIT_RUNNERA_S = 30
DLUGOSC_PREFIKSU = 8


def _baza(zapytanie: str, parametry: dict | None = None) -> list[tuple]:
    async def _pytaj():
        engine = create_async_engine(os.environ["COCKPIT_TEST_DATABASE_URL"])
        try:
            async with engine.begin() as conn:
                wynik = await conn.execute(text(zapytanie), parametry or {})
                return [tuple(w) for w in wynik.fetchall()] if wynik.returns_rows else []
        finally:
            await engine.dispose()

    # sync API playwrighta trzyma petle zdarzen w watku testu: osobny watek i petla
    with ThreadPoolExecutor(max_workers=1) as pula:
        return pula.submit(lambda: asyncio.run(_pytaj())).result(timeout=60)


def _odwolany(runner_id: str) -> bool:
    wiersze = _baza("SELECT odwolany_at FROM runner WHERE id = :i", {"i": runner_id})
    assert len(wiersze) == 1
    return wiersze[0][0] is not None


def _heartbeat(adres: str, token: str) -> int:
    return httpx.post(
        f"{adres}/api/runners/heartbeat",
        headers={"Authorization": f"Bearer {token}"}, timeout=LIMIT_S,
    ).status_code


def _sekcja(strona: Page) -> Locator:
    strona.get_by_role("button", name="Ustawienia", exact=True).click()
    _otworz_zakladke(strona, "Tokeny")
    sekcja = strona.get_by_label("Tokeny runnerów", exact=True)
    expect(sekcja).to_be_visible(timeout=LIMIT_MS)
    return sekcja


def _wiersz(sekcja: Locator, token: str) -> Locator:
    wiersze = sekcja.get_by_role("row").or_(sekcja.get_by_role("listitem"))
    return wiersze.filter(has_text=token[:DLUGOSC_PREFIKSU])


def _wygeneruj(strona: Page, sekcja: Locator, nazwa: str, wazny_do: str = "") -> tuple[str, str]:
    """Wydaje token formularzem; zwraca `(runner_id, token)` z odpowiedzi kokpitu."""
    sekcja.get_by_label("Nazwa", exact=True).fill(nazwa)
    sekcja.get_by_label("Ważny do", exact=True).fill(wazny_do)
    with strona.expect_response(
        lambda r: r.url.endswith("/api/runnery") and r.request.method == "POST", timeout=LIMIT_MS
    ) as info:
        sekcja.get_by_role("button", name="Wygeneruj token", exact=True).click()
    assert info.value.status == 200, info.value.text()
    wydany = info.value.json()
    expect(sekcja.get_by_label("Token", exact=True)).to_have_value(wydany["token"], timeout=LIMIT_MS)
    return wydany["runner_id"], wydany["token"]


def _strona_zawiera(strona: Page, fragment: str) -> bool:
    """Caly DOM, wartosci pol (moga nie byc w HTML) i magazyny przegladarki."""
    pola = strona.evaluate(
        "() => [...document.querySelectorAll('input, textarea')].map(e => e.value)"
        ".concat(Object.values(localStorage), Object.values(sessionStorage))"
    )
    return fragment in strona.content() or any(fragment in p for p in pola)


def test_wydany_token_jest_widoczny_raz_a_po_przeladowaniu_zostaje_tylko_prefiks(
    zalogowana_strona,
):
    strona = zalogowana_strona
    sekcja = _sekcja(strona)

    runner_id, token = _wygeneruj(strona, sekcja, "laptop-testowy")

    pole = sekcja.get_by_label("Token", exact=True)
    expect(pole).not_to_be_editable()
    expect(sekcja).to_contain_text("nie zobaczysz go ponownie")
    assert _strona_zawiera(strona, token)   # kontrola: sprawdzenie nizej umie znalezc token
    assert _baza(
        "SELECT name, token_prefiks, token_wazny_do FROM runner WHERE id = :i", {"i": runner_id}
    ) == [("laptop-testowy", token[:DLUGOSC_PREFIKSU], None)]

    strona.reload()
    sekcja = _sekcja(strona)

    wiersz = _wiersz(sekcja, token)
    expect(wiersz).to_contain_text("laptop-testowy", timeout=LIMIT_MS)
    expect(wiersz.get_by_text("aktywny", exact=True)).to_be_visible()
    expect(sekcja.get_by_label("Token", exact=True)).to_have_count(0)
    assert not _strona_zawiera(strona, token)


def test_zamkniecie_okna_z_tokenem_usuwa_token_ze_strony(zalogowana_strona):
    strona = zalogowana_strona
    sekcja = _sekcja(strona)
    _, token = _wygeneruj(strona, sekcja, "laptop-testowy")

    sekcja.get_by_role("button", name="Zamknij", exact=True).click()

    expect(sekcja.get_by_label("Token", exact=True)).to_have_count(0)
    expect(_wiersz(sekcja, token)).to_be_visible(timeout=LIMIT_MS)
    assert not _strona_zawiera(strona, token)


def test_polecenie_uruchomienia_przekazuje_token_zmienna_srodowiskowa_i_daje_sie_skopiowac(
    zalogowana_strona, adres_kokpitu
):
    strona = zalogowana_strona
    strona.context.grant_permissions(["clipboard-read", "clipboard-write"])
    sekcja = _sekcja(strona)
    _, token = _wygeneruj(strona, sekcja, "laptop-testowy")

    expect(sekcja).to_contain_text(
        f"COCKPIT_RUNNER_TOKEN={token} COCKPIT_URL={adres_kokpitu} cockpit-runner"
    )
    expect(sekcja).not_to_contain_text("--token")

    sekcja.get_by_role("button", name="Kopiuj").first.click()
    # `evaluate` czeka na Promise; zapis do schowka po kliknieciu jest asynchroniczny
    schowek = ""
    for _ in range(LIMIT_MS // 100):
        schowek = strona.evaluate("() => navigator.clipboard.readText()")
        if token in schowek:
            break
        strona.wait_for_timeout(100)
    assert token in schowek


def test_data_waznosci_z_formularza_ogranicza_waznosc_wydanego_tokenu(zalogowana_strona):
    strona = zalogowana_strona
    sekcja = _sekcja(strona)

    runner_id, _ = _wygeneruj(strona, sekcja, "laptop-na-czas", wazny_do="2030-05-17")

    [(wazny_do,)] = _baza("SELECT token_wazny_do FROM runner WHERE id = :i", {"i": runner_id})
    assert wazny_do is not None
    # zapas na strefe czasowa i wybor godziny w obrebie dnia
    assert abs(wazny_do - datetime(2030, 5, 17, 12, tzinfo=timezone.utc)) <= timedelta(hours=36)


def test_lista_rozroznia_token_aktywny_wygasly_i_odwolany(zalogowana_strona):
    strona = zalogowana_strona
    sekcja = _sekcja(strona)
    tokeny = {}
    for nazwa in ("czynny", "przeterminowany", "cofniety"):
        tokeny[nazwa] = _wygeneruj(strona, sekcja, nazwa)
        sekcja.get_by_role("button", name="Zamknij", exact=True).click()
    _baza(
        "UPDATE runner SET token_wazny_do = now() - interval '1 day' WHERE id IN (:a, :b)",
        {"a": tokeny["przeterminowany"][0], "b": tokeny["cofniety"][0]},
    )
    # wygasly i odwolany naraz: odwolanie jest wazniejsze (jak w services/runs.py)
    _baza("UPDATE runner SET odwolany_at = now() WHERE id = :i", {"i": tokeny["cofniety"][0]})

    strona.reload()
    sekcja = _sekcja(strona)

    for nazwa, stan in (
        ("czynny", "aktywny"), ("przeterminowany", "wygasł"), ("cofniety", "odwołany")
    ):
        wiersz = _wiersz(sekcja, tokeny[nazwa][1])
        expect(wiersz.get_by_text(stan, exact=True)).to_be_visible(timeout=LIMIT_MS)
        for inny in {"aktywny", "wygasł", "odwołany"} - {stan}:
            expect(wiersz.get_by_text(inny, exact=True)).to_have_count(0)


def test_odwolanie_po_potwierdzeniu_odcina_runnera_z_tym_tokenem(
    zalogowana_strona, adres_kokpitu, tmp_path
):
    strona = zalogowana_strona
    sekcja = _sekcja(strona)
    runner_id, token = _wygeneruj(strona, sekcja, "do-odwolania")
    sekcja.get_by_role("button", name="Zamknij", exact=True).click()
    inny_id, inny_token = _wygeneruj(strona, sekcja, "zostaje")
    sekcja.get_by_role("button", name="Zamknij", exact=True).click()
    assert _heartbeat(adres_kokpitu, token) == 200   # kontrola: przed odwolaniem token dziala
    przycisk = _wiersz(sekcja, token).get_by_role("button", name="Odwołaj", exact=True)

    # rezygnacja w pytaniu o potwierdzenie niczego nie odwoluje
    pytania: list[str] = []
    odwolania: list[str] = []
    strona.on("request", lambda r: odwolania.append(r.url) if r.method == "DELETE" else None)
    strona.once("dialog", lambda d: (pytania.append(d.type), d.dismiss()))
    przycisk.click()
    strona.wait_for_timeout(500)   # czas, w ktorym bledny front wyslalby DELETE
    assert pytania == ["confirm"]
    assert odwolania == []
    assert not _odwolany(runner_id)

    strona.once("dialog", lambda d: d.accept())
    przycisk.click()

    expect(_wiersz(sekcja, token).get_by_text("odwołany", exact=True)).to_be_visible(
        timeout=LIMIT_MS
    )
    expect(_wiersz(sekcja, inny_token).get_by_text("aktywny", exact=True)).to_be_visible()
    assert _odwolany(runner_id)
    assert not _odwolany(inny_id)
    assert _heartbeat(adres_kokpitu, token) == 401
    assert _heartbeat(adres_kokpitu, inny_token) == 200

    env = {k: v for k, v in os.environ.items() if not k.startswith("COCKPIT_")}
    env["PYTHONPATH"] = os.pathsep.join(
        [str(KORZEN / "src"), *filter(None, [env.get("PYTHONPATH")])]
    )
    env.update(
        COCKPIT_CONFIG=str(tmp_path / "brak-pliku-sekretow.json"),
        COCKPIT_RUNNER_TOKEN=token, COCKPIT_URL=adres_kokpitu,
    )
    # runner, ktory by sie polaczyl, dzialalby bez konca: limit konczy go i oblewa test
    wynik = uruchom_i_zbierz(
        [sys.executable, "-m", "runner"], env=env, cwd=KORZEN,
        capture_output=True, text=True, timeout=LIMIT_RUNNERA_S,
    )
    log = wynik.stdout + wynik.stderr
    assert wynik.returncode != 0, log
    assert "token odrzucony przez kokpit" in log
    assert token not in log


@pytest.mark.parametrize(
    ("rola", "moze_wydawac"), [("admin", True), ("member", True), ("viewer", False)]
)
def test_formularz_tokenu_i_odwolanie_widzi_tylko_rola_z_prawem_podlaczania(
    page, adres_kokpitu, dane_wlasciciela, rola, moze_wydawac
):
    email, haslo = dane_wlasciciela
    with httpx.Client(base_url=adres_kokpitu, timeout=LIMIT_S) as klient:
        logowanie = klient.post("/api/konto/logowanie", json={"email": email, "haslo": haslo})
        assert logowanie.status_code == 200, logowanie.text
        wydany = klient.post(
            "/api/runnery", json={"nazwa": "wspolny"},
            headers={"X-CSRF-Token": logowanie.json()["csrf"]},
        )
        assert wydany.status_code == 200, wydany.text
    token = wydany.json()["token"]
    zmiana = {"rola": rola, "e": email}
    gdzie = 'WHERE user_id IN (SELECT id FROM "user" WHERE email = :e)'
    _baza(f"UPDATE membership SET rola = :rola {gdzie}", zmiana)
    assert _baza(f"SELECT rola FROM membership {gdzie}", zmiana) == [(rola,)]

    page.goto(adres_kokpitu)
    page.get_by_label("Adres e-mail", exact=True).fill(email)
    page.get_by_label("Hasło", exact=True).fill(haslo)
    page.get_by_role("button", name="Zaloguj się", exact=True).click()
    sekcja = _sekcja(page)

    wiersz = _wiersz(sekcja, token)
    expect(wiersz).to_contain_text("wspolny", timeout=LIMIT_MS)
    ile = 1 if moze_wydawac else 0
    expect(sekcja.get_by_label("Nazwa", exact=True)).to_have_count(ile)
    expect(sekcja.get_by_role("button", name="Wygeneruj token", exact=True)).to_have_count(ile)
    expect(wiersz.get_by_role("button", name="Odwołaj", exact=True)).to_have_count(ile)
