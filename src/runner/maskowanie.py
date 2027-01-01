"""Maskowanie sekretow w logach runnera i kokpitu (HAR-86, BRO-98).

Kazdy rekord `logging` przechodzi przez filtr, ktory zamienia znane sekrety na
prefiks + gwiazdki (`mask()` z `runner.secrets`).
"""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping

from runner.secrets import mask
from runner.straznik import WZORZEC_TOKENU

_SEKRETY: set[str] = set()
# Wzorzec zmiennej z tokenem kokpitu jest jeden, w straznik.py (obejmuje pusty srodek:
# get_token("") czyta COCKPIT__TOKEN); ten sam wycina je ze srodowiska agenta.
_ZMIENNA_TOKENU = WZORZEC_TOKENU
_BEARER = re.compile(r"(Bearer\s+)(\S+)")
# HAR-219: komenda Basha w zdarzeniu ToolDenied. Wartosc przypisania `NAZWA=wartosc`, gdy nazwa
# (bez rozroznienia wielkosci liter) zawiera czlon sekretu; wartosc w cudzyslowach moze miec spacje.
# HAR-239: powloka skleja sasiednie fragmenty w jeden token, wiec wartosc to ciag segmentow do
# pierwszej spacji spoza cudzyslowu: tekst bez spacji, "..." (z ucieczkami `\"`), '...', ucieczka
# `\x`. Niedomkniety cudzyslow albo apostrof maskuje do konca napisu (nie umiemy ocenic, gdzie konczy).
# Ucieczka w cudzyslowie ma znak opcjonalny (`\\[\s\S]?`): samotny `\` na koncu napisu
# (`TOKEN="ab\`) tez jest niedomknietym cudzyslowem, a nie brakiem dopasowania (wyciek `ab`).
# Wzorce sa pelnymi literalami (sasiednie literaly skleja ast), bo mutmut nie widzi wzorca zlozonego
# przez `+` ani ze zmiennej; fragment wartosci jest wiec powtorzony w obu wzorcach.
_PRZYPISANIE_SEKRETU = re.compile(
    r"(\b\w*(?:TOKEN|SECRET|PASSWORD|PASSWD|KEY|AUTH)\w*=)"
    r"(?:\"(?:\\[\s\S]?|[^\"\\])*(?:\"|\Z)"
    r"|'[^']*(?:'|\Z)"
    r"|\\[\s\S]?"
    r"|[^\s\"'\\])+",
    re.IGNORECASE,
)
# ... oraz wartosc opcji `--token x` i `--token=x` (takze `--password`, `--secret`).
_OPCJA_SEKRETU = re.compile(
    r"(--(?:token|password|secret)(?:=|\s+))"
    r"(?:\"(?:\\[\s\S]?|[^\"\\])*(?:\"|\Z)"
    r"|'[^']*(?:'|\Z)"
    r"|\\[\s\S]?"
    r"|[^\s\"'\\])+",
    re.IGNORECASE,
)
# HAR-296: ksztalty z wyjscia komendy. Kazdy jest liniowy: zadnego nieograniczonego `\w*`
# przed ani po czlonie, a skany od kolejnych `://` sie nie nakladaja (obie klasy wykluczaja `/`).
# Haslo w `schemat://user:haslo@host` siega do ostatniego `@` przed `/?#`; user bywa pusty.
_HASLO_W_URL = re.compile(r"(://[^\s/?#:\"']*:)[^\s/?#\"']+(?=@)")
# `klucz: wartosc` (JSON, repr, YAML) w jednej linii. Po czlonie moze stac `S` i przyrostek od
# `-`, `_` albo cyfry (`KeyError:`, `Author:`, `keyspace:` zostaja). Klucz bez cudzyslowu wymaga
# spacji po `:` (`http://auth:8080`, `TestAuth::test_y`). Maskujemy cala wartosc: gdy po
# cudzyslowie zamykajacym nie stoi separator albo go nie ma, to do konca linii. Goly sekret siega
# do spacji, po kluczu w cudzyslowie (grupa 2, JSON) konczy go tez `,`, `}`, `]`. Grupa 3 to
# ukosniki JSON-a w napisie (`\"x\"`). Struktura (`{`, `[`), po ktorej otwarciu w tej samej linii
# stoi cokolwiek poza spacja i tabulatorem (takze `[]`, `[1, 2]`), znika do konca linii, po kluczu
# w cudzyslowie i bez niego; samo otwarcie zostaje, a dalsze linie nie sa przez to maskowane.
# Goly sekret, w ktorym `(` albo `<` (krotka, wywolanie, `<...>`) stoi przed pierwszym bialym
# znakiem, cudzyslowem, `,`, `)`, klamra i nawiasem kwadratowym, tez znika do konca linii, po kluczu
# w cudzyslowie i bez niego; maska zabiera wtedy cala reszte linii, takze tekst niebedacy sekretem.
_KLUCZ_WARTOSC = re.compile(
    r"((?:TOKEN|SECRET|PASSWORD|PASSWD|KEY|AUTH)S?(?:[-_0-9][-\w]{0,32})?"
    r"(?:(\\{0,8}[\"'])[ \t]*:[ \t]*|[ \t]*:[ \t]+))"
    r"(?:[bru]{0,2}\"(?:\\[^\r\n]?|[^\"\\\r\n])*(?:\"(?![^\s,;}\])])|[^\r\n]*)"
    r"|[bru]{0,2}'(?:\\[^\r\n]?|[^'\\\r\n])*(?:'(?![^\s,;}\])])|[^\r\n]*)"
    r"|(\\{1,8})\"[^\"\\\r\n]*(?:\3\"(?![^\s,;}\])])|[^\r\n]*)"
    r"|[{\[][ \t]*[^ \t\r\n][^\r\n]*"
    r"|[^\s\"'(){}\[\],<]*[(<][^\r\n]*"
    r"|(?(2)[^\s\"'{\[,}\]][^\s\"',}\]]*(?:(?=[\"'])[^\r\n]*)?"
    r"|(?![{\[])(?:(?:Basic|Bearer|Digest|Token|ApiKey)[ \t]+)?\S+))",
    re.IGNORECASE,
)
# Naglowek Authorization. Znany schemat z jednym poswiadczeniem (grupa 2) zostaje, maskowane jest
# poswiadczenie; kazdy inny ksztalt znika caly (do zamykajacego cudzyslowu albo konca linii).
# `Bearer x` pomijamy, bo maskuje go juz `_BEARER` (inna pisownia `bearer` idzie tedy).
# `***` po znanym schemacie to poswiadczenie juz zamaskowane (komenda bywa maskowana dwa razy);
# obowiazuje je ten sam koniec co poswiadczenie, wiec `***x` znika cale.
_AUTHORIZATION = re.compile(
    r"(AUTHORIZATION(?:\\{0,8}[\"'][ \t]*:[ \t]*|[ \t]*:[ \t]+)"
    r"(?![bru]{0,2}\\{0,8}[\"']?(?-i:Bearer)[ \t])"
    r"((?:[bru]{0,2}\\{0,8}[\"'])?(?:Basic|Bearer|Digest|Token|ApiKey)[ \t]+"
    r"(?=(?:[-\w.~+/]+=*|\*\*\*)(?:\s|\Z|\\{0,8}[\"'](?![^\s,;}\])]))))?)"
    r"(?(2)(?:[-\w.~+/]+=*|\*\*\*)"
    r"|(?:[bru]{0,2}\"(?:\\[^\r\n]?|[^\"\\\r\n])*(?:\"(?![^\s,;}\])])|[^\r\n]*)"
    r"|[bru]{0,2}'(?:\\[^\r\n]?|[^'\\\r\n])*(?:'(?![^\s,;}\])])|[^\r\n]*)"
    r"|(?:[{\[][ \t]*[^ \t\r\n]|(?![{\[])\S)[^\r\n]*))",
    re.IGNORECASE,
)
# Token o znanym przedrostku (GitHub, Linear, Anthropic) bez zadnej nazwy obok. Przed nim granica
# slowa, sekwencja ANSI CSI (kolor `m`, takze `K` z `grep --color`) albo doslowne `\n`, `\t`,
# `\r`; to, co stoi przed (grupa 1), zostaje.
_GOLY_TOKEN = re.compile(
    r"(\x1b\[[0-9;]{0,16}[A-Za-z]|\\[ntr]|\b)"
    r"(?:(?:gh[pousr]|github_pat|lin_api)_[A-Za-z0-9_]{10,}|sk-ant-[-A-Za-z0-9_]{10,})"
)
_GWIAZDKI = "***"


def zarejestruj_sekret(wartosc: object) -> None:
    """Dodaje sekret do rejestru maskowanych wartosci; pusty napis i nie-napis ignoruje.

    WHY: plik sekretow bywa uszkodzony (lista, dict) - rejestracja nie moze rzucic
    TypeError; odrzucenie takiej wartosci to sprawa adapterow.
    """
    if isinstance(wartosc, str) and wartosc:
        _SEKRETY.add(wartosc)


class FiltrSekretow(logging.Filter):
    """Maskuje sekrety w tresci i argumentach rekordu; nigdy nie odrzuca rekordu."""

    def maskuj(self, tekst: str) -> str:
        sekrety = set(_SEKRETY)
        for nazwa, wartosc in os.environ.items():
            if wartosc and _ZMIENNA_TOKENU.fullmatch(nazwa):
                sekrety.add(wartosc)
        for sekret in sorted(sekrety, key=len, reverse=True):
            tekst = tekst.replace(sekret, mask(sekret))
        return _BEARER.sub(lambda m: m.group(1) + mask(m.group(2)), tekst)

    def _maskuj_wartosc(self, wartosc: object) -> object:
        return self.maskuj(wartosc) if isinstance(wartosc, str) else wartosc

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self.maskuj(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(self._maskuj_wartosc(a) for a in record.args)
        elif isinstance(record.args, Mapping):
            record.args = {k: self._maskuj_wartosc(v) for k, v in record.args.items()}
        return True


def maskuj_komende(tekst: str) -> str:
    """Maskuje sekrety w komendzie Basha i jej wyjsciu: znane sekrety, przypisania i opcje
    z sekretem (HAR-219), haslo w URL, `klucz: wartosc` i goly token (HAR-296)."""
    tekst = FiltrSekretow().maskuj(tekst)
    for wzorzec in (
        _PRZYPISANIE_SEKRETU, _OPCJA_SEKRETU, _HASLO_W_URL, _KLUCZ_WARTOSC, _AUTHORIZATION,
        _GOLY_TOKEN,
    ):
        tekst = wzorzec.sub(lambda m: m.group(1) + _GWIAZDKI, tekst)
    return tekst


_LOGGERY_MASKOWANE = ("uvicorn", "uvicorn.error", "uvicorn.access", "httpx")
_FILTR = FiltrSekretow()


def zainstaluj_maskowanie() -> None:
    """Zaklada filtr na loggerach i ich handlerach (idempotentnie).

    WHY: dictConfig uvicorna wymienia handlery, a filtry loggera przezywaja;
    filtr loggera nie lapie rekordow z loggerow potomnych, wiec filtr idzie tez
    na handlery (korzenia i wymienionych loggerow); korzen bez handlerow
    wypisuje rekordy przez `logging.lastResort`, wiec filtr idzie i tam.
    """
    for logger in (logging.getLogger(), *(logging.getLogger(n) for n in _LOGGERY_MASKOWANE)):
        logger.addFilter(_FILTR)
        for handler in logger.handlers:
            handler.addFilter(_FILTR)
    if logging.lastResort is not None:
        logging.lastResort.addFilter(_FILTR)
