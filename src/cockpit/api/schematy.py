"""Modele odpowiedzi API i opisy błędów w schemacie OpenAPI (HAR-69).

Modele odwzorowują 1:1 słowniki, które trasy zwracały przed tym ticketem — kontrakt jest
jawny, ale kształt JSON się nie zmienia. Wszystkie pola są wymagane: pole, którego wartość
bywa pusta (`reason`, `text_full_len`, `last_seen_at`), jest w odpowiedzi zawsze jako `null`,
nigdy pominięte (`measured_or_null`). Jedyny wyjątek to `Blad.aktywny_run_id`, który
handler błędów dokleja tylko przy konflikcie równoległego runu (bledy.py).

Plik z modelami nie ma logiki ani dostępu do bazy; z `cockpit.db.models` bierze wyłącznie
wyliczenia stanu runu i rodzaju runnera (dozwolone w `api/` przez tools/check_layers.py).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Any, Literal
from zoneinfo import available_timezones

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from cockpit.db.models import RunnerKind, RunStatus
from cockpit.services.invariants import Rola, Tier
from cockpit.services.workflow import (
    LIMIT_LISTY_STRUKTURY,
    KrokStruktury,
    NapisStruktury,
    Preset,
)


_BEZ_NUL = r"^[^\x00]*$"   # NUL wywraca PostgreSQL

_ListaKotwic = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=1000)]], Field(max_length=1000)]
_ListaArtefaktow = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=255)]], Field(max_length=100)]


class DowodIn(BaseModel):
    """Dowod kroku w ksztalcie, jaki wysyla silnik (`runner.dowody`); `argv` i `stdout_tail`
    zostaja w pliku dowodu u runnera (sekrety, HAR-66), wiec nieznany klucz to 422 (HAR-170)."""
    model_config = ConfigDict(extra="forbid", strict=True)

    capability: str = Field(max_length=200, min_length=1)
    # None przy przekroczeniu limitu czasu; strict odrzuca bool, napis i liczbe zmiennoprzecinkowa
    exit_code: int | None = Field(ge=-2_147_483_648, le=2_147_483_647)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    started_at: str = Field(min_length=1, max_length=64)
    finished_at: str = Field(min_length=1, max_length=64)
    source: Literal["engine", "agent"]
    plik: str = Field(min_length=1, max_length=255)


class WpisManifestuIn(BaseModel):
    """Wpis manifestu kroku (HAR-169): sciezka i hash, nigdy tresc; brak pomiaru to None, nie zero.
    Limity zgodne z `runner.kontekst` (runner sprawdza je przed wyslaniem)."""
    model_config = ConfigDict(extra="forbid", strict=True)

    warstwa: str = Field(min_length=1, max_length=64)
    sciezka: str | None = Field(default=None, min_length=1, max_length=255)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    rozmiar: int | None = Field(default=None, ge=0, le=2_147_483_647)
    id: str | None = Field(default=None, min_length=1, max_length=64)


_ListaManifestu = Annotated[list[WpisManifestuIn], Field(max_length=1000)]


RodzajZdarzenia = (
    Literal[
        "output", "step_started", "step_finished", "step_failed", "step_aborted",
        "step_skipped", "step_waiting", "run_finished", "resume_ignored", "context_manifest",
        "ticket_ostrzezenie",   # ticket bez opisu (HAR-117); nie rusza statusu runu ani kroku
        "warning",   # ostrzezenie walidatora przy starcie runu (HAR-99); nie rusza statusu
        # zarezerwowane dla czlowieka (services.runs.RODZAJE_CZLOWIEKA)
        "decision", "integrated", "committed", "acceptance", "run_cancelled", "atrapa_pominieta",
    ]
    | Annotated[str, StringConstraints(pattern=r"^hook:[A-Za-z0-9_]{1,45}$", max_length=50)]
)


class EventIn(BaseModel):
    run_id: str = Field(max_length=36)     # kolumny String(n): max_length = n (HAR-242)
    event_id: str = Field(min_length=1, max_length=36)    # nadaje runner; idempotencja (HAR-39)
    step_id: str = Field(min_length=1, max_length=100)
    agent_id: str = Field(default="", max_length=100)
    agent_type: str = Field(default="", max_length=100)
    # rodzaje silnika i czlowieka (te drugie odrzuca serwis niezmiennikiem approval_required)
    # albo `hook:<zdarzenie>` (runner buduje rodzaj hooka jako "hook:" + nazwa; HAR-208)
    kind: RodzajZdarzenia
    text: str = ""
    cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)  # None = brak pomiaru, nigdy 0 (BRO-87)
    cost_source: Literal["measured", "unavailable"] = "unavailable"
    # int4 PostgreSQL (HAR-208): wieksza wartosc to 422, nie 500
    tokens: int | None = Field(default=None, ge=0, le=2_147_483_647)
    duration_ms: int | None = Field(default=None, ge=0, le=2_147_483_647)
    wyslane_output: int | None = None      # ile output runner probowal wyslac (HAR-24)
    # pelna dlugosc tekstu przed obcieciem przez runnera; le = int4 PostgreSQL (HAR-56)
    text_full_len: int | None = Field(default=None, ge=0, le=2_147_483_647)
    # numer proby kroku; brak to None, nie 1; le = int4 PostgreSQL (HAR-78)
    attempt: int | None = Field(default=None, ge=1, le=2_147_483_647)
    # pomiar kroku z wyniku agenta (HAR-174); brak to None, nigdy 0; le = int4 PostgreSQL
    tokens_in: int | None = Field(default=None, ge=0, le=2_147_483_647)
    tokens_out: int | None = Field(default=None, ge=0, le=2_147_483_647)
    num_turns: int | None = Field(default=None, ge=0, le=2_147_483_647)
    session_id: str | None = Field(default=None, min_length=1, max_length=100)
    # HAR-248: model i liczba narzedzi z wyjscia agenta; `bez_agenta` to jawny sygnal, ze kroku
    # nie wykonywal agent (regule pilnuje services.runs)
    model: str | None = Field(default=None, min_length=1, max_length=100, pattern=_BEZ_NUL)
    tool_calls: int | None = Field(default=None, ge=0, le=2_147_483_647)
    bez_agenta: bool = False
    # kroki weryfikujace (D27) w `run_finished`; None = runner nie sklasyfikowal (HAR-178)
    kroki_weryfikujace: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = Field(
        default=None, max_length=1000)
    # kroki ze spelnionym `consensus` w `run_finished` (HAR-320); None = runner nie zglosil
    kroki_z_konsensusem: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = Field(
        default=None, max_length=1000)
    # dane konca kroku (HAR-170), tylko w step_finished/step_failed; brak to None
    dowod: DowodIn | None = None
    verdict: str | None = Field(default=None, min_length=1, max_length=200)
    kotwice: _ListaKotwic | None = None
    artefakty: _ListaArtefaktow | None = None
    manifest: _ListaManifestu | None = None    # tylko w context_manifest (HAR-169); egzekwuje services.runs
    # wariant kroku (HAR-215), tylko w context_manifest; limity jak `LIMITY_POL_WARIANTU` runnera.
    # `model_profilu` to model z profilu backendu; `model` wyzej to pomiar z wyjscia agenta
    model_profilu: str | None = Field(default=None, min_length=1, max_length=200)
    backend: str | None = Field(default=None, min_length=1, max_length=64)
    artefakt: str | None = Field(default=None, min_length=1, max_length=500)
    # HAR-266: plik zapisany narzedziem, wzgledem worktree; tylko w hook:PostToolUse
    sciezka: str | None = Field(default=None, min_length=1, max_length=500)

    @field_validator("sciezka")
    @classmethod
    def _sciezka_wewnatrz_worktree(cls, wartosc: str | None) -> str | None:
        if wartosc is not None and (wartosc.startswith("/") or ".." in wartosc.split("/")):
            raise ValueError("sciezka musi byc wzgledna i bez '..'")
        return wartosc

    def dane(self) -> dict | None:
        """Podane pola dowodowe jako `Event.dane`; zadne nie podane to None (SQL NULL), nie `{}`."""
        dane: dict = {}
        if self.dowod is not None:
            dane["dowod"] = self.dowod.model_dump()
        if self.verdict is not None:
            dane["verdict"] = self.verdict
        if self.kotwice is not None:
            dane["kotwice"] = self.kotwice
        if self.artefakty is not None:
            dane["artefakty"] = self.artefakty
        if self.manifest is not None:
            dane["manifest"] = [w.model_dump() for w in self.manifest]
        for pole in ("model_profilu", "backend", "artefakt", "sciezka"):
            if (wartosc := getattr(self, pole)) is not None:
                dane[pole] = wartosc
        return dane or None


class Zdrowie(BaseModel):
    status: str


class RunnerZameldowany(BaseModel):
    runner_id: str
    tenant_id: str
    heartbeat_co_s: int


class RunUtworzony(BaseModel):
    run_id: str


class DecyzjaIn(BaseModel):
    """Decyzja czlowieka na bramce; powod wymagany przy odrzuceniu (sprawdza serwis)."""
    decyzja: Literal["approve", "reject"]
    powod: str | None = Field(None, max_length=2000)


class DecyzjaPrzyjeta(BaseModel):
    run_id: str
    status: RunStatus
    step_id: str
    reason: str | None


class ZdarzeniePrzyjete(BaseModel):
    seq: int


class RunAnulowany(BaseModel):
    reason: str     # po anulowaniu powod jest zawsze ustawiony
    status: RunStatus
    run_id: str


class PominiecieIn(BaseModel):
    """Czlowiek pomija ostrzezenie o atrapie bramki kroku (HAR-246)."""
    step_id: str = Field(min_length=1, max_length=100)     # kolumna Event.step_id: String(100)


class OstrzezeniePominiete(BaseModel):
    run_id: str
    step_id: str


class ZdarzenieRunu(BaseModel):
    seq: int
    kind: str
    text: str
    step_id: str
    agent_type: str
    agent_id: str               # "" = zdarzenie bez subagenta (HAR-213)
    text_truncated: bool
    text_full_len: int | None   # brak pomiaru pełnej długości to null, nigdy 0
    at: datetime                # czas zapisu zdarzenia w UTC (HAR-121: „kto i kiedy” w odbiorze)


class KrokRunu(BaseModel):
    step_id: str
    agent_id: str
    attempt: int
    # wartosci StepStatus; Literal, bo api/ importuje z modeli tylko RunStatus i RunnerKind
    status: Literal["running", "finished", "failed", "skipped", "waiting"]
    reason: str | None
    # pomiar kroku (HAR-174): null = brak pomiaru, nigdy 0
    cost_usd: float | None
    tokens_in: int | None
    tokens_out: int | None
    num_turns: int | None
    session_id: str | None


class PokrycieRunu(BaseModel):
    zaplanowane: int
    wykonane: int
    pominiete: int
    powody: dict[str, str]    # krok -> kod powodu pominiecia (lista D4)
    stan: Literal["sprawdzony", "czesciowo", "niesprawdzony"]


class RunSzczegoly(BaseModel):
    id: str
    workflow: str
    status: RunStatus
    runner_kind: RunnerKind
    reason: str | None
    events: list[ZdarzenieRunu]
    steps: list[KrokRunu]
    pokrycie: PokrycieRunu | None    # brak pomiaru to null, nigdy "0 z 0" (HAR-178)


StanSumy = Literal["pelna", "niepelna", "nieraportowane", "brak_uprawnien"]


class SumaZuzycia(BaseModel):
    """Suma zuzycia (HAR-248): null = brak pomiaru, nigdy 0; `niepelna` niesie sume znanego."""
    stan: StanSumy
    tokens_in: int | None
    tokens_out: int | None
    cost_usd: float | None              # tylko koszt zmierzony
    cost_estimate_usd: float | None     # szacunek z cennika, nie wplywa na `stan`


class ZuzycieModelu(BaseModel):
    model: str | None                   # null = kroki bez znanego modelu
    stan: StanSumy
    tokens_in: int | None
    tokens_out: int | None
    cost_usd: float | None
    cost_estimate_usd: float | None


class ZuzycieRunu(BaseModel):
    run_id: str
    stan: StanSumy
    tokens_in: int | None
    tokens_out: int | None
    cost_usd: float | None
    cost_estimate_usd: float | None


class ZuzycieZespolu(BaseModel):
    suma: SumaZuzycia
    modele: list[ZuzycieModelu]
    najdrozsze: list[ZuzycieRunu]       # od najdrozszego


class RunNaLiscie(BaseModel):
    id: str
    workflow: str
    status: RunStatus
    created_at: str
    project_id: str | None
    ticket_id: str | None


class KrokGrafu(BaseModel):
    """Zaleznosci kroku z definicji zapisanej w katalogu runu (HAR-213)."""
    id: str
    needs: list[str]
    consensus: int | None


class WariantKonsensusu(BaseModel):
    """Ostatnia proba jednego wariantu (HAR-215); null to brak danych, nigdy zgadywana wartosc."""
    agent_id: str
    model: str | None
    backend: str | None
    werdykt: str | None
    powod: str | None
    sciezka: str | None       # wzgledem katalogu runu, dla trasy artefaktow
    odstaje: bool | None


class KonsensusKroku(BaseModel):
    step_id: str
    k: int | None
    n: int | None
    status: Literal["zdany", "nieudany", "w_toku"] | None
    zgodne: int | None        # liczebnosc najwiekszej grupy werdyktow
    warianty: list[WariantKonsensusu]


class Projekt(BaseModel):
    id: str
    runner_id: str
    path: str
    name: str
    stack: list[str]
    created_at: str


class WyborKatalogu(BaseModel):
    """Wynik okna wyboru katalogu na maszynie runnera (HAR-281); `sciezka` tylko dla `wybrano`."""
    wynik: Literal["wybrano", "anulowano", "brak_sesji", "przekroczony_czas"]
    sciezka: str | None


MAX_NAZWA_CAPABILITY = 100
MAX_KOMENDA_CAPABILITY = 1000


class ZmianaProjektu(BaseModel):
    """Zmiana capabilities projektu (HAR-180): nazwa -> komenda; pusta komenda albo null usuwa.
    Poza `capabilities` nic sie nie zmienia (`stack`, `tickets` to 422)."""

    model_config = ConfigDict(extra="forbid")

    capabilities: dict[
        Annotated[str, StringConstraints(min_length=1, max_length=MAX_NAZWA_CAPABILITY)],
        Annotated[str, StringConstraints(max_length=MAX_KOMENDA_CAPABILITY)] | None,
    ]

    @field_validator("capabilities")
    @classmethod
    def _komenda_nie_jest_samymi_bialymi_znakami(
        cls, capabilities: dict[str, str | None],
    ) -> dict[str, str | None]:
        for nazwa, komenda in capabilities.items():
            if komenda and not komenda.strip():
                raise ValueError(f"komenda capability {nazwa} sklada sie z samych bialych znakow")
        return capabilities


class CapabilitiesProjektu(BaseModel):
    project_id: str
    capabilities: dict[str, str]   # pelna mapa z pliku (GET: biezaca, PATCH: po zmianie), w kolejnosci pliku


class WynikSprawdzenia(BaseModel):
    stan: Literal["zaliczona", "niezaliczona", "limit_czasu"]
    kod_wyjscia: int | None
    wyjscie: str
    powod: str | None


class WarunekGotowosci(BaseModel):
    warunek: str
    stan: Literal["tak", "nie", "nie_sprawdzono"]
    powod: str | None


class Gotowosc(BaseModel):
    warunki: list[WarunekGotowosci]


ZakresSkilla = Literal["globalny", "lokalny", "nadpisany"]


class SkillNaLiscie(BaseModel):
    id: str
    name: str
    role: str | None   # null przy problemie: skill zepsuty nie ma roli
    consumes: list[str] | None   # null przy problemie: brak pomiaru, nie pusta lista
    produces: list[str] | None
    needs: list[str] | None   # null takze przed odswiezeniem katalogu po migracji 0019
    zakres: ZakresSkilla
    problem: str | None   # komunikat BlednySkill; null, gdy skill jest poprawny


class ListaSkilli(BaseModel):
    odswiezono_at: str | None   # null, gdy katalog projektu nie byl jeszcze odswiezony
    skille: list[SkillNaLiscie]


class SkillSzczegoly(BaseModel):
    id: str
    name: str
    role: str
    consumes: list[str]
    produces: list[str]
    needs: list[str]
    zakres: ZakresSkilla
    sciezka: str
    frontmatter: str   # tekst miedzy liniami granicznymi, bajt w bajt
    brief: str         # wszystko po zamykajacej linii granicznej, bajt w bajt


class RolaZProfilem(BaseModel):
    rola: Rola
    tier: Tier
    zapis: bool


class ListaRol(BaseModel):
    role: list[RolaZProfilem]


ZakresZapisuSkilla = Literal["project", "global"]
# Runner czyta plik do 512 KB BAJTOW, a znak w UTF-8 ma do 4 bajtow. Zlozony plik to dwa pola plus
# 8 bajtow linii granicznych (`---\n` x2), wiec limit na pole = (512 KB - 8) / (2 * 4) znakow:
# najgorszy przypadek miesci sie w 512 KB. Serwis i tak liczy bajty zlozonego pliku.
LIMIT_POLA_SKILLA = (512 * 1024 - len("---\n---\n")) // 8


class ZapisSkilla(BaseModel):
    """Zapis skilla z UI (HAR-181): kokpit sklada `---` + frontmatter + `---` + brief i waliduje
    plik przed zapisem. `project` to repo projektu, `global` to katalog domowy runnera."""

    model_config = ConfigDict(extra="forbid")

    scope: ZakresZapisuSkilla
    frontmatter: str = Field(max_length=LIMIT_POLA_SKILLA)
    brief: str = Field(max_length=LIMIT_POLA_SKILLA)


class NowySkill(ZapisSkilla):
    id: str   # nazwa katalogu skilla; wzorzec bezpiecznej nazwy sprawdza serwis


# Runner czyta plik do 512 KB BAJTOW (`DOMYSLNY_LIMIT_ODCZYTU_KB`); `max_length` liczy znaki,
# a znak w UTF-8 ma do 4 bajtow, wiec 512 KB / 4 gwarantuje, ze zapisany plik da sie odczytac.
LIMIT_TRESCI_WORKFLOWU = 512 * 1024 // 4


class ZapisWorkflowu(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tresc: str = Field(max_length=LIMIT_TRESCI_WORKFLOWU)


class DuplikatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    new_name: str   # wzorzec nazwy pliku sprawdza serwis


class SkillImportuIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(max_length=200)      # jak kolumny `definicja`
    nazwa: str = Field(max_length=200)


class ImportWorkflowuIn(ZapisWorkflowu):
    name: str = Field(max_length=64)
    skille: list[SkillImportuIn] = Field(max_length=LIMIT_LISTY_STRUKTURY)


class NazwaWorkflowu(BaseModel):
    name: str


class SkillEksportu(BaseModel):
    id: str
    nazwa: str


class EksportWorkflowu(BaseModel):
    name: str
    tresc: str
    skille: list[SkillEksportu]


class BrakSkilla(BaseModel):
    id: str
    nazwa: str
    globalny: bool


class BrakiImportu(BaseModel):
    braki: list[BrakSkilla]


class WorkflowNaLiscie(BaseModel):
    name: str
    liczba_krokow: int
    liczba_bledow: int


class ProblemKroku(BaseModel):
    poziom: Literal["blad", "ostrzezenie"]
    krok: str | None   # null = problem calego pliku
    komunikat: str
    kod: str


class OdpowiedzWalidacji(BaseModel):
    problemy: list[ProblemKroku]
    run_startuje_ze: Literal["HEAD"]      # run startuje z HEAD...
    stan: Literal["kopia robocza"]        # ...a walidowany jest plik z kopii roboczej




class KrokPominiety(BaseModel):
    krok: str
    powod: str


class PodsumowaniePresetu(BaseModel):
    """Pierwszy przebieg presetu; `procesy` bez krokow z listy `foreach` (HAR-248)."""
    preset: Preset
    kroki: int
    procesy: int
    foreach: list[str]
    ostrzezenia: list[str]
    pominiete: list[KrokPominiety]
    zatwierdzenia: int


class PodsumowaniePresetow(BaseModel):
    presety: list[PodsumowaniePresetu]


class Pozycja(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    x: float = Field(allow_inf_nan=False)
    y: float = Field(allow_inf_nan=False)


class WalidacjaStruktury(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kroki: list[KrokStruktury] = Field(max_length=LIMIT_LISTY_STRUKTURY)
    pozycje: dict[NapisStruktury, Pozycja] = Field(default={}, max_length=LIMIT_LISTY_STRUKTURY)


class ZapisStruktury(WalidacjaStruktury):
    wersja: str | None = Field(max_length=64)   # wymagane; null = nowy plik


class StrukturaWorkflowu(OdpowiedzWalidacji):
    kroki: list[KrokStruktury]
    pozycje: dict[str, Pozycja]
    niepoprawne: list[str]
    wersja: str


class OdpowiedzZapisuStruktury(OdpowiedzWalidacji):
    wersja: str


class Artefakt(BaseModel):
    path: str          # ścieżka względem katalogu runu, tak jak ją podano
    text: str
    truncated: bool
    full_len: int      # rozmiar całego pliku w bajtach, także bez obcięcia


class ZapisNarzedzia(BaseModel):
    sciezka: str
    step_id: str
    agent_id: str      # "" = watek glowny


class KolizjaZapisu(BaseModel):
    sciezka: str
    kroki: list[str]


class SladZmian(BaseModel):
    """Zapisy narzedziami obok diffu (HAR-266)."""
    zapisy: list[ZapisNarzedzia]
    poza_sladem: list[str]
    kolizje: list[KolizjaZapisu]


class DiffRunu(BaseModel):
    diff: str
    slad: SladZmian


class Zintegrowano(BaseModel):
    run_id: str
    at: datetime
    pliki: list[str]


class Zacommitowano(BaseModel):
    run_id: str
    at: datetime
    sha: str


class PlikOdczytany(BaseModel):
    sciezka: str
    tresc: str
    rozmiar: int


class WpisPliku(BaseModel):
    sciezka: str
    katalog: bool


class ListaPlikow(BaseModel):
    pliki: list[WpisPliku]
    obcieto: bool


class PlikZapisany(BaseModel):
    sciezka: str
    rozmiar: int


class BackendRunnera(BaseModel):
    nazwa: str
    auth: Literal["subscription", "api_key"]


class RunnerZespolu(BaseModel):
    id: str
    name: str
    version: str
    backends: list[BackendRunnera]
    online: bool
    last_seen_at: str | None


class NowyTokenRunnera(BaseModel):
    nazwa: str = Field(min_length=1, max_length=200)   # kolumna runner.name: String(200)
    wazny_do: datetime | None = None

    @field_validator("wazny_do")
    @classmethod
    def _wazny_do_w_utc(cls, v: datetime | None) -> datetime | None:
        if v is None:
            return None
        if v.tzinfo is None:
            return v.replace(tzinfo=timezone.utc)
        try:
            return v.astimezone(timezone.utc)
        except OverflowError as e:
            raise ValueError("wazny_do poza zakresem") from e


class TokenRunnera(BaseModel):
    """Wiersz listy tokenow: nigdy sam token ani jego skrot."""
    runner_id: str
    nazwa: str
    token_prefiks: str | None
    token_utworzony_at: str | None
    token_uzyty_at: str | None
    token_wazny_do: str | None
    odwolany_at: str | None


class TokenRunneraWydany(BaseModel):
    runner_id: str
    token: str   # jedyny moment, w ktorym kokpit zna jawny token


class DefinicjaKatalogu(BaseModel):
    runner_id: str
    projekt: str
    rodzaj: str
    klucz: str
    nazwa: str
    rola: str | None
    sciezka: str
    odswiezono_at: str


class Katalog(BaseModel):
    odswiezono_at: str | None
    definicje: list[DefinicjaKatalogu]


class KatalogOdswiezony(Katalog):
    pominiete: int


class TokenCsrf(BaseModel):
    csrf: str


class Profil(BaseModel):
    email: str
    zespol: str
    zespol_id: str   # karta odsyła go w nagłówku X-Cockpit-Zespol przy zapisie
    rola: str   # wartość RolaWZespole; samo wyliczenie jest poza api/ (check_layers)
    csrf: str
    ma_haslo: bool   # false: konto z Google, ktore moze dodac haslo bez podawania starego


class KonfiguracjaKonta(BaseModel):
    reset_hasla: bool   # czy kokpit moze wyslac link resetu (poczta i adres publiczny)
    google: bool   # czy instancja ma skonfigurowana aplikacje OAuth (HAR-216)


class UstawieniaGoogle(BaseModel):
    skonfigurowana: bool
    identyfikator: str | None
    sekret_ustawiony: bool   # wartosc sekretu nigdy nie opuszcza kokpitu
    adres_zwrotny: str


class ResetPrzyjety(BaseModel):
    komunikat: str   # ten sam dla kazdego adresu: odpowiedz nie zdradza, czy konto istnieje


class UstawieniaPoczty(BaseModel):
    skonfigurowana: bool
    powod: str | None   # brak powodu to null (poczta skonfigurowana), nigdy pusty napis


class PocztaTestowaWyslana(BaseModel):
    do: str


class ZdarzeniaPowiadomien(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval: bool
    do_odbioru: bool
    przerwany: bool
    nieudany: bool


_GODZINA = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"


class CiszaNocna(BaseModel):
    model_config = ConfigDict(extra="forbid")

    od: str = Field(pattern=_GODZINA)
    do: str = Field(pattern=_GODZINA)
    strefa: str = Field(max_length=64)

    @field_validator("strefa")
    @classmethod
    def _strefa_z_bazy_stref(cls, strefa: str) -> str:
        # zbior zamiast ZoneInfo(): pusty napis, sciezka i katalog rzucaja rozne wyjatki
        if strefa not in available_timezones():
            raise ValueError("nieznana strefa czasowa")
        return strefa


class UstawieniaPowiadomien(BaseModel):
    model_config = ConfigDict(extra="forbid")

    zdarzenia: ZdarzeniaPowiadomien
    email: bool
    cisza: CiszaNocna | None


# Odpowiedz bez walidacji wejscia: strefa zapisana kiedys moze zniknac z bazy stref,
# a czlowiek musi ja odczytac, zeby poprawic.
class CiszaNocnaZapisana(BaseModel):
    od: str
    do: str
    strefa: str


class UstawieniaPowiadomienZapisane(BaseModel):
    zdarzenia: ZdarzeniaPowiadomien
    email: bool
    cisza: CiszaNocnaZapisana | None


class Powiadomienie(BaseModel):
    id: str
    rodzaj: Literal["approval", "do_odbioru", "przerwany", "nieudany"]
    run_id: str
    step_id: str | None
    workflow: str
    ticket: str | None
    utworzone_at: datetime
    przeczytane_at: datetime | None


class ListaPowiadomien(BaseModel):
    nieprzeczytane: int
    powiadomienia: list[Powiadomienie]


class Blad(BaseModel):
    """Ciało każdej odpowiedzi błędu. `detail` to napis albo — przy 422 z walidacji — lista."""

    detail: str | list[dict[str, Any]]
    aktywny_run_id: str | None = None   # tylko 409 przy równoległym runie na tym samym tickecie
    problemy: None | list[ProblemKroku] = None   # tylko 422 ze startu runu z błędami workflow (HAR-182)


_OPISY_BLEDOW: dict[int, str] = {
    401: "Brak uwierzytelnienia: sesja albo token runnera nieprawidłowy",
    403: "Zabronione: brak uprawnienia, tokenu CSRF albo ścieżka poza zakresem runnera",
    404: "Nie znaleziono: zasób nie istnieje albo należy do innego zespołu",
    409: "Konflikt: stan nie pozwala na tę operację (runner offline, aktywny run, zajęty adres)",
    422: "Niepoprawne dane wejściowe",
    429: "Zbyt wiele prób",
    500: "Błąd wewnętrzny kokpitu",
    502: "Serwer poczty niedostępny albo poczta nieskonfigurowana",
}


def odpowiedzi_bledow(*kody: int) -> dict[int | str, dict[str, Any]]:
    """`responses=` trasy: każdy podany kod opisany modelem `Blad`; 500 zawsze.

    Nadpisanie 422 własnym modelem zapobiega temu, by FastAPI dołożył domyślne
    `HTTPValidationError` (dokłada je tylko trasom z parametrami, które 422 nie opisały).
    Dlatego każda trasa z parametrami (ścieżka, zapytanie, nagłówek, treść) MUSI podać 422
    jawnie: pominięcie go nie usuwa odpowiedzi z schematu, tylko zostawia domyślną, której
    kształt nie zgadza się z `Blad`. Pomocnik tego sam nie dokłada.
    """
    wszystkie = sorted({*kody, 500})
    nieznane = [k for k in wszystkie if k not in _OPISY_BLEDOW]
    if nieznane:
        raise ValueError(f"kod bez opisu błędu: {nieznane}")
    return {k: {"model": Blad, "description": _OPISY_BLEDOW[k]} for k in wszystkie}


LIMIT_UZASADNIENIA = 2000   # znaki uzasadnienia decyzji odbioru


class TwierdzenieRunu(BaseModel):
    step_id: str
    artefakt: str


class DowodKroku(BaseModel):
    step_id: str
    capability: str
    source: Literal["engine", "agent"]
    exit_code: int | None       # brak kodu (limit czasu) to null, nigdy 0
    sha256: str
    plik: str


class WerdyktKroku(BaseModel):
    step_id: str
    verdict: str
    zaliczony: bool            # koncowe zdarzenie kroku to step_finished


class BrakOdbioru(BaseModel):
    rodzaj: Literal["pominieta_bramka", "niesprawdzony", "werdykt_fail", "brak_dowodu", "niezmierzone"]
    step_id: str | None
    powod: str


class RyzykaRunu(BaseModel):
    kotwice: list[str] | None   # null = brak danych, [] = brak kotwic
    mutanty: list[str] | None   # zawsze null do czasu HAR-168


class PomiarKrokuOdbioru(BaseModel):
    step_id: str
    cost_usd: float | None      # null = niezmierzone, nigdy 0
    tokens_in: int | None       # brak pomiaru to null, nigdy 0
    tokens_out: int | None


class DecyzjaOdbioru(BaseModel):
    decyzja: Literal["accept", "send_back"]
    user_id: str
    email: str
    uzasadnienie: str | None
    at: datetime


class DowodyRunu(BaseModel):
    run_id: str
    twierdzenia: list[TwierdzenieRunu]
    dowody: list[DowodKroku]
    werdykty: list[WerdyktKroku]
    braki: list[BrakOdbioru]
    ryzyka: RyzykaRunu
    pomiary: list[PomiarKrokuOdbioru]
    decyzja: DecyzjaOdbioru | None


class DecyzjaOdbioruIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decyzja: Literal["accept", "send_back"]
    uzasadnienie: str | None = Field(default=None, max_length=LIMIT_UZASADNIENIA)


class SkrotTicketu(BaseModel):
    id: str
    tytul: str
    stan: str


class KomentarzTicketu(BaseModel):
    author: str
    body: str
    at: datetime | None


class TicketJsonOdp(BaseModel):
    """Kształt `ticket.json` (HAR-41) odwzorowany bez importu z runnera."""
    source: str
    id: str
    url: str | None
    title: str
    description: str
    acceptance_criteria: list[str]
    status: str | None
    priority: str | None
    labels: list[str]
    comments: list[KomentarzTicketu]
    fetched_at: datetime
    raw: dict[str, Any]


class TicketPobrany(BaseModel):
    ticket: TicketJsonOdp
    ostrzezenia: list[str]


# --- zespol i zaproszenia (HAR-217) ---

RolaNazwa = Literal["owner", "admin", "member", "viewer"]
# tokeny resetu i zaproszenia maja 43 znaki; limit chroni przed ogromnym cialem zadania
MAX_TOKEN = 200


class ZespolUzytkownika(BaseModel):
    id: str
    nazwa: str
    rola: RolaNazwa
    aktywny: bool


class AktywnyZespolIn(BaseModel):
    zespol_id: str = Field(max_length=36, pattern=_BEZ_NUL)


class PrzyjmijZaproszenieIn(BaseModel):
    token: str = Field(max_length=MAX_TOKEN)   # zly token to 404; za dlugi albo z surogatem to 422


class PrzyjeteZaproszenie(BaseModel):
    zespol_id: str


class CzlonekZespolu(BaseModel):
    user_id: str
    email: str
    rola: RolaNazwa
    dolaczyl_at: datetime


class ZmianaRoliIn(BaseModel):
    rola: RolaNazwa


class PrzeniesienieWlasnosciIn(BaseModel):
    user_id: str = Field(max_length=36, pattern=_BEZ_NUL)


class ZaproszenieIn(BaseModel):
    email: str = Field(max_length=320)   # Zaproszenie.email: String(320)
    rola: RolaNazwa


class ZaproszenieOczekujace(BaseModel):
    id: str
    email: str
    rola: RolaNazwa
    wygasa_at: datetime


class ZaproszenieWystawione(BaseModel):
    id: str
    link: str
    wyslano: bool
