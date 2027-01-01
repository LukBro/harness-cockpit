"""Model danych szkieletu. tenant_id od pierwszej migracji (BRO-85, BRO-118)."""
from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON, Boolean, DateTime, Enum, Float, ForeignKey, Index, Integer, String, Text,
    UniqueConstraint, text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, validates


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class RunStatus(str, enum.Enum):
    pending = "pending"
    running = "running"
    waiting = "waiting"        # czeka na decyzje czlowieka (BRO-107)
    to_accept = "to_accept"    # sukces to "do odbioru", nie "gotowe" (BRO-108)
    failed = "failed"
    skipped = "skipped"
    aborted = "aborted"        # runner offline, brak miejsca (BRO-109)
    rejected = "rejected"      # odrzucony przez czlowieka na bramce (HAR-172)


class StepStatus(str, enum.Enum):
    """Stan jednej proby kroku, wyliczany ze zdarzen kroku (HAR-78)."""
    running = "running"
    finished = "finished"
    failed = "failed"
    skipped = "skipped"
    waiting = "waiting"


class RunnerKind(str, enum.Enum):
    local = "local"
    remote = "remote"
    platform = "platform"      # tryb platformowy, odlozony (BRO-88)


class RolaWZespole(str, enum.Enum):
    """Rola uzytkownika w zespole (BRO-118). Nie mylic z `Rola` skilla w services/invariants.py."""
    owner = "owner"
    admin = "admin"
    member = "member"
    viewer = "viewer"


class Tenant(Base):
    __tablename__ = "tenant"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Runner(Base):
    __tablename__ = "runner"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenant.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    version: Mapped[str] = mapped_column(String(50), default="")
    token_hash: Mapped[str] = mapped_column(String(128), index=True)   # nigdy sekret jawnie (BRO-98)
    # [{"nazwa": str, "auth": "subscription" | "api_key"}] - deklaracja runnera (HAR-34)
    backends: Mapped[list[dict]] = mapped_column(
        JSON, default=list, server_default=text("'[]'")
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # Metadane tokenu (HAR-119). Stare wiersze maja je puste: brak pomiaru to NULL, nie zero.
    token_prefiks: Mapped[str | None] = mapped_column(String(16), default=None)
    token_utworzony_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=_now)
    token_uzyty_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None)
    token_wazny_do: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None)
    odwolany_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None)


class Project(Base):
    """Katalog repozytorium na maszynie z runnerem (HAR-79); stos wykrywa runner."""
    __tablename__ = "project"
    __table_args__ = (
        UniqueConstraint("tenant_id", "runner_id", "path", name="uq_project_runner_path"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenant.id"), index=True)
    runner_id: Mapped[str] = mapped_column(ForeignKey("runner.id"))
    path: Mapped[str] = mapped_column(String(4096))
    name: Mapped[str] = mapped_column(String(200))
    stack: Mapped[list[str]] = mapped_column(JSON, default=list, server_default=text("'[]'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Run(Base):
    __tablename__ = "run"
    __table_args__ = (
        Index("ix_run_tenant_ticket", "tenant_id", "ticket_id"),
        # czesciowy: sweeper runnerow offline czyta tylko runy w toku i oczekujace (HAR-202)
        Index(
            "ix_run_status_w_toku", "status",
            postgresql_where=text("status IN ('running', 'waiting')"),
            sqlite_where=text("status IN ('running', 'waiting')"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenant.id"), index=True)
    runner_id: Mapped[str | None] = mapped_column(ForeignKey("runner.id"), default=None)
    runner_kind: Mapped[RunnerKind] = mapped_column(Enum(RunnerKind), default=RunnerKind.local)
    workflow: Mapped[str] = mapped_column(String(200), default="szkielet")
    base_commit: Mapped[str | None] = mapped_column(String(40), default=None)  # SHA, nie nazwa galezi
    status: Mapped[RunStatus] = mapped_column(Enum(RunStatus), default=RunStatus.pending)
    reason: Mapped[str | None] = mapped_column(Text, default=None)
    ticket_id: Mapped[str | None] = mapped_column(String(200), default=None)
    # projekt zespolu (HAR-79); run bez projektu to None
    project_id: Mapped[str | None] = mapped_column(
        ForeignKey("project.id"), index=True, default=None)
    # kto uruchomil run: adresat powiadomien (HAR-218); runy sprzed migracji maja None
    user_id: Mapped[str | None] = mapped_column(ForeignKey("user.id"), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # pokrycie bramkami (HAR-178); brak pomiaru to None w kazdej z pieciu kolumn, nigdy 0
    bramki_zaplanowane: Mapped[int | None] = mapped_column(Integer, default=None)
    bramki_wykonane: Mapped[int | None] = mapped_column(Integer, default=None)
    bramki_pominiete: Mapped[int | None] = mapped_column(Integer, default=None)
    stan_pokrycia: Mapped[str | None] = mapped_column(String(16), default=None)
    bramki_powody: Mapped[dict | None] = mapped_column(JSON, default=None)  # krok -> kod D4
    preset: Mapped[str | None] = mapped_column(String(20), default=None)     # HAR-248

    events: Mapped[list["Event"]] = relationship(back_populates="run")


class Event(Base):
    __tablename__ = "event"
    __table_args__ = (
        UniqueConstraint("run_id", "seq", name="uq_event_run_seq"),
        UniqueConstraint("run_id", "event_id", name="uq_event_run_event"),
        # zliczanie output kroku i powod pominiecia (HAR-202)
        Index("ix_event_run_step_kind", "run_id", "step_id", "kind"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    # identyfikator nadany przez runnera; ponowienie z tym samym nie tworzy duplikatu (HAR-39)
    event_id: Mapped[str] = mapped_column(String(36), default=_uuid)
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("run.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)      # numeracja pod Last-Event-ID (BRO-76)
    step_id: Mapped[str] = mapped_column(String(100), default="")
    agent_id: Mapped[str] = mapped_column(String(100), default="")
    agent_type: Mapped[str] = mapped_column(String(100), default="")
    # numer proby kroku; brak w zdarzeniu to None, nigdy 1 (measured_or_null)
    attempt: Mapped[int | None] = mapped_column(Integer, default=None)
    kind: Mapped[str] = mapped_column(String(50))
    text: Mapped[str] = mapped_column(Text, default="")
    text_truncated: Mapped[bool] = mapped_column(Boolean, default=False)
    # pelna dlugosc tekstu przed obcieciem; brak pomiaru to None, nigdy 0 (measured_or_null)
    text_full_len: Mapped[int | None] = mapped_column(Integer, default=None)
    # brak pomiaru to None, nigdy 0 (BRO-87)
    cost_usd: Mapped[float | None] = mapped_column(Float, default=None)
    cost_source: Mapped[str] = mapped_column(String(20), default="unavailable")
    tokens: Mapped[int | None] = mapped_column(Integer, default=None)
    duration_ms: Mapped[int | None] = mapped_column(Integer, default=None)
    # dowod, werdykt, kotwice i artefakty konca kroku (HAR-170); brak danych to SQL NULL,
    # nigdy `{}` ani JSON `null` (measured_or_null)
    dane: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True, default=None)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    run: Mapped[Run] = relationship(back_populates="events")


class StepRun(Base):
    """Stan kroku w runie: jeden wiersz na (krok, agent, proba) (HAR-78)."""
    __tablename__ = "step_run"
    __table_args__ = (
        UniqueConstraint("run_id", "step_id", "agent_id", "attempt", name="uq_step_run_klucz"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenant.id"), index=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("run.id"), index=True)
    step_id: Mapped[str] = mapped_column(String(100))
    agent_id: Mapped[str] = mapped_column(String(100), default="")
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[StepStatus] = mapped_column(Enum(StepStatus))
    reason: Mapped[str | None] = mapped_column(Text, default=None)
    # pomiar kroku (HAR-174): brak pomiaru to NULL, nigdy 0 (measured_or_null)
    cost_usd: Mapped[float | None] = mapped_column(Float, default=None)
    tokens_in: Mapped[int | None] = mapped_column(Integer, default=None)
    tokens_out: Mapped[int | None] = mapped_column(Integer, default=None)
    num_turns: Mapped[int | None] = mapped_column(Integer, default=None)
    session_id: Mapped[str | None] = mapped_column(String(100), default=None)
    # HAR-248: native | unavailable | bez_agenta; NULL = stary wiersz albo krok bez konca
    cost_source: Mapped[str | None] = mapped_column(String(20), default=None)
    model: Mapped[str | None] = mapped_column(String(100), default=None)
    duration_ms: Mapped[int | None] = mapped_column(Integer, default=None)
    tool_calls: Mapped[int | None] = mapped_column(Integer, default=None)
    # szacunek z cennika, liczony raz przy zapisie; nigdy nie udaje `cost_usd`
    cost_estimate_usd: Mapped[float | None] = mapped_column(Float, default=None)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class User(Base):
    __tablename__ = "user"
    __table_args__ = (UniqueConstraint("email", name="uq_user_email"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    email: Mapped[str] = mapped_column(String(320))
    haslo_skrot: Mapped[str] = mapped_column(String(255))   # skrot argon2id, nigdy haslo
    email_zweryfikowany_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    haslo_zmienione_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    @validates("email")
    def _normalizuj_email(self, _klucz: str, wartosc: str) -> str:
        """Adres zapisujemy bez bialych znakow i malymi literami.

        Walidator dziala tylko przez ORM (zapis SQL-em wprost go omija).
        """
        return wartosc.strip().lower()


class Membership(Base):
    __tablename__ = "membership"
    __table_args__ = (UniqueConstraint("tenant_id", "user_id", name="uq_membership_tenant_user"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenant.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("user.id"), index=True)
    rola: Mapped[RolaWZespole] = mapped_column(Enum(RolaWZespole))   # rola zyje na czlonkostwie (BRO-118)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # ustawienia powiadomien w tym zespole (HAR-218); NULL to domyslne
    powiadomienia: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), nullable=True, default=None)


class Powiadomienie(Base):
    """Powiadomienie o runie (HAR-218); unikalnosc (run, rodzaj) odcina duplikaty."""
    __tablename__ = "powiadomienie"
    __table_args__ = (
        UniqueConstraint("run_id", "rodzaj", name="uq_powiadomienie_run_rodzaj"),
        Index("ix_powiadomienie_odbiorca", "tenant_id", "user_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenant.id"))
    user_id: Mapped[str] = mapped_column(ForeignKey("user.id"))
    run_id: Mapped[str] = mapped_column(ForeignKey("run.id"))
    rodzaj: Mapped[str] = mapped_column(String(20))
    step_id: Mapped[str | None] = mapped_column(String(100), default=None)
    utworzone_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    przeczytane_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    wyslane_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # list swiadomie nie wyjdzie (kanal wylaczony, brak SMTP, adresat poza zespolem)
    pominiete_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class Sesja(Base):
    """Sesja: w bazie tylko skroty (BRO-115); jawny identyfikator zyje w ciasteczku httpOnly."""
    __tablename__ = "sesja"
    __table_args__ = (UniqueConstraint("skrot", name="uq_sesja_skrot"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    skrot: Mapped[str] = mapped_column(String(64))         # sha256 identyfikatora z ciasteczka
    user_id: Mapped[str] = mapped_column(ForeignKey("user.id"), index=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenant.id"))   # aktywny zespol sesji
    csrf_skrot: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    wygasa_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ostatnio_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    uniewazniona_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )


class TokenResetu(Base):
    """Jednorazowy token resetu hasla (HAR-105): w bazie tylko sha256, jawny token ma tylko list."""
    __tablename__ = "token_resetu"
    __table_args__ = (UniqueConstraint("skrot", name="uq_token_resetu_skrot"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("user.id"), index=True)
    skrot: Mapped[str] = mapped_column(String(64))         # sha256 tokenu z listu
    utworzony_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    wygasa_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    uzyty_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )


class Zaproszenie(Base):
    """Zaproszenie do zespolu (HAR-217): w bazie tylko sha256 tokenu, jawny token jest w linku."""
    __tablename__ = "zaproszenie"
    __table_args__ = (
        UniqueConstraint("token_skrot", name="uq_zaproszenie_token_skrot"),
        # jedno czynne zaproszenie adresu w zespole
        Index(
            "uq_zaproszenie_czynne", "tenant_id", "email", unique=True,
            postgresql_where=text("przyjete_at IS NULL AND odwolane_at IS NULL"),
            sqlite_where=text("przyjete_at IS NULL AND odwolane_at IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenant.id"), index=True)
    email: Mapped[str] = mapped_column(String(320))        # znormalizowany jak User.email
    rola: Mapped[RolaWZespole] = mapped_column(Enum(RolaWZespole))
    token_skrot: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    wygasa_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    przyjete_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    odwolane_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class BlokadaLogowania(Base):
    """Licznik nieudanych logowan (HAR-46): klucz to sha256 pary (adres, IP) albo adresu.

    Bez FK, bo licznik dziala tez dla adresu bez konta; jawnego adresu i IP nie zapisujemy.
    """
    __tablename__ = "blokada_logowania"

    klucz: Mapped[str] = mapped_column(String(64), primary_key=True)
    nieudane: Mapped[int] = mapped_column(Integer, nullable=False)
    pierwsza_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    zablokowane_do: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )


class Definicja(Base):
    """Katalog skilli i workflow odswiezany przez runnera (HAR-67): tylko metadane.

    Tresc briefu nie trafia do bazy (BRO-86). Wiersze runnera sa wymieniane hurtem przy odswiezeniu.
    """
    __tablename__ = "definicja"
    __table_args__ = (
        UniqueConstraint("tenant_id", "runner_id", "projekt", "rodzaj", "klucz",
                         name="uq_definicja_klucz"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenant.id"), index=True)
    runner_id: Mapped[str] = mapped_column(ForeignKey("runner.id"))
    projekt: Mapped[str] = mapped_column(String(1024))
    rodzaj: Mapped[str] = mapped_column(String(20))       # "skill" | "workflow"
    klucz: Mapped[str] = mapped_column(String(200))
    nazwa: Mapped[str] = mapped_column(String(200))
    rola: Mapped[str | None] = mapped_column(String(20), default=None)   # tylko skill
    sciezka: Mapped[str] = mapped_column(String(1024))
    odswiezono_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # HAR-180, tylko skill; brak wartosci to NULL, nigdy [] ani "" (measured_or_null).
    # Workflow ma wszystkie piec NULL. `problem` to komunikat BlednySkill: skill zepsuty
    # ma wiersz (bez roli i list), zeby lista dzialala takze offline.
    consumes: Mapped[list[str] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True, default=None)
    produces: Mapped[list[str] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True, default=None)
    # HAR-278: NULL takze dla wierszy sprzed migracji 0019 (do odswiezenia katalogu)
    needs: Mapped[list[str] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True, default=None)
    zakres: Mapped[str | None] = mapped_column(String(20), nullable=True, default=None)
    problem: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
