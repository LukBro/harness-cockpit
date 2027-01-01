"""Konfiguracja: zmienna srodowiskowa ma pierwszenstwo nad plikiem (BRO-98)."""
from pydantic import BaseModel, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class CenaModelu(BaseModel):
    """Cena modelu w USD za milion tokenow (HAR-248)."""
    wejscie_usd_za_mln: float = Field(ge=0, allow_inf_nan=False)
    wyjscie_usd_za_mln: float = Field(ge=0, allow_inf_nan=False)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="COCKPIT_", env_file=".env")

    # W produkcji PostgreSQL. SQLite tylko w testach szkieletu.
    database_url: str = "postgresql+asyncpg://cockpit:cockpit@localhost/cockpit"
    runner_offline_after_s: int = 60   # prog z BRO-109, w konfiguracji a nie w kodzie
    # Co ile sekund kokpit szuka runow runnerow offline (HAR-37; env COCKPIT_RUNNER_SWEEP_S).
    # ge=1: 0 oznaczaloby petle bez przerwy.
    runner_sweep_s: int = Field(default=10, ge=1)
    # Najwiekszy zapisywany tekst zdarzenia, w znakach (HAR-56; env COCKPIT_LIMIT_TEKSTU_ZDARZENIA).
    # Dluzszy jest obcinany ze znacznikiem i pelna dlugoscia. ge=1: 0 obcinalby kazdy tekst.
    limit_tekstu_zdarzenia: int = Field(default=64_000, ge=1)
    # Ile dni jest wazna sesja (HAR-44; env COCKPIT_SESJA_WAZNA_DNI). ge=1: 0 wygasalaby od razu.
    sesja_wazna_dni: int = Field(default=30, ge=1)
    # Co ile sekund otwarty strumien runu sprawdza sesje (HAR-70; env COCKPIT_SESJA_KONTROLA_S).
    # Bez tego cisza w szynie trzymalaby strumien wygaslej sesji. ge=1: 0 sprawdzalby bez przerwy.
    sesja_kontrola_s: int = Field(default=15, ge=1)
    # Cennik do kosztu szacunkowego (HAR-248; env COCKPIT_CENNIK jako JSON
    # {model: {wejscie_usd_za_mln, wyjscie_usd_za_mln}}). Pusty: szacunku nie ma, cen nie zgadujemy.
    cennik: dict[str, CenaModelu] = {}
    # Ciasteczko sesji z flaga Secure (HAR-48; env COCKPIT_CIASTECZKO_SECURE). Lokalny development
    # po http://localhost ustawia COCKPIT_CIASTECZKO_SECURE=0, inaczej przegladarka nie odesle ciasteczka.
    ciasteczko_secure: bool = True
    # Blokada logowania (HAR-46; env COCKPIT_LOGOWANIE_*). ge=1: 0 blokowaloby od pierwszej proby
    # albo okno liczylo od zera.
    logowanie_limit_prob: int = Field(default=5, ge=1)            # nieudane proby pary (adres, IP)
    logowanie_okno_s: int = Field(default=900, ge=1)              # okno liczenia prob pary
    logowanie_blokada_s: int = Field(default=900, ge=1)           # czas blokady (para i globalna)
    logowanie_limit_globalny: int = Field(default=50, ge=1)       # nieudane proby adresu z dowolnych IP
    logowanie_okno_globalne_s: int = Field(default=3600, ge=1)    # okno limitu globalnego
    # Ile sekund wazny jest link resetu hasla (HAR-105; env COCKPIT_RESET_WAZNY_S). ge=1: 0 wygasalby od razu.
    reset_wazny_s: int = Field(default=3600, ge=1, le=86400)   # le: doba
    # Zapytania kokpitu do runnera (HAR-49; env COCKPIT_RUNNER_ZAPYTANIE_TIMEOUT_S,
    # COCKPIT_RUNNER_ODPOWIEDZ_MAX_KB). gt/ge: 0 czekaloby bez sensu albo odrzucalo wszystko.
    runner_zapytanie_timeout_s: float = Field(default=15, gt=0)
    # HAR-281: ile runner trzyma otwarte okno wyboru katalogu (czlowiek klika w nim po dysku).
    runner_wybor_katalogu_timeout_s: float = Field(default=120, gt=0)
    # 4096 KB (HAR-55): json.dumps rozdyma znak sterujacy do 6 bajtow (\u0001), a runner oddaje
    # plik do 512 KB; 6 x 512 = 3072 KB tresci plus opakowanie odpowiedzi - 4096 daje zapas.
    runner_odpowiedz_max_kb: int = Field(default=4096, ge=1)
    # Poczta SMTP (HAR-91; env COCKPIT_SMTP_*, COCKPIT_ADRES_PUBLICZNY). Bez hosta poczta jest
    # wylaczona i kokpit mowi, ktorej zmiennej brakuje. Haslo to sekret: nie trafia do repr ani logow.
    # ge/le: port poza 1-65535 i limit czasu 0 (czekanie bez konca) to bledy konfiguracji.
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_uzytkownik: str | None = None
    smtp_haslo: SecretStr | None = None
    smtp_nadawca: str | None = None
    smtp_starttls: bool = True
    smtp_timeout_s: int = Field(default=10, ge=1, le=3600)   # HAR-91: COCKPIT_SMTP_TIMEOUT_S, gorna granica chroni socket.settimeout
    adres_publiczny: str | None = None   # adres kokpitu w linkach z listow
    # Logowanie przez Google (HAR-216; env COCKPIT_GOOGLE_*): wlaczone, gdy jest id i sekret.
    google_client_id: str | None = None
    google_client_secret: SecretStr | None = None
    google_issuer: str = "https://accounts.google.com"
    # None = ustal z progu; po konstrukcji zawsze int (walidator nizej)
    heartbeat_co_s: int | None = None
    host: str = "127.0.0.1"            # faza testowa; publicznie za Caddym (BRO-76)
    port: int = 8765
    # Naglowki X-Forwarded-* (HAR-113; env COCKPIT_PROXY_HEADERS, COCKPIT_FORWARDED_ALLOW_IPS).
    # Zaufany tylko adres proxy: "*" pozwala sfalszowac IP i obejsc blokade logowania pary.
    proxy_headers: bool = True
    forwarded_allow_ips: str = "127.0.0.1"

    @model_validator(mode="after")
    def _domyslny_heartbeat(self) -> "Settings":
        if self.heartbeat_co_s is None:
            # max(1, ..): prog < 4 s dalby 0, czyli petle bez przerwy
            self.heartbeat_co_s = max(1, self.runner_offline_after_s // 4)
        if self.heartbeat_co_s >= self.runner_offline_after_s:
            raise ValueError(
                f"heartbeat_co_s ({self.heartbeat_co_s}) musi byc mniejszy niz "
                f"runner_offline_after_s ({self.runner_offline_after_s}): inaczej runner "
                "bylby offline miedzy meldunkami"
            )
        return self


settings = Settings()
