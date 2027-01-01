import { useEffect, useState, type CSSProperties, type FormEvent } from "react";
import type { NowyTokenRunnera, PocztaTestowaWyslana, RunnerZespolu, TokenRunnera, TokenRunneraWydany, UstawieniaGoogle, UstawieniaPoczty } from "./api";
import { fetchZSesja } from "./Konto";
import { cn, Przycisk } from "./ui/Przycisk";
import { AKCJE_POZYCJI, detail, FORMULARZ, KARTA, Naglowek, POLE, POZYCJA_LISTY, SEKCJA, SekcjaZespolu, stylGrozny } from "./Zespol";
import { SekcjaPowiadomien } from "./UstawieniaPowiadomien";

const KOMUNIKAT_SIEC = "Brak połączenia z kokpitem.";
const stylBlad: CSSProperties = { color: "var(--fail)" };
const stylSzary: CSSProperties = { color: "var(--muted)" };

function SekcjaPoczty({ rola }: { rola: string }) {
  const [poczta, setPoczta] = useState<UstawieniaPoczty | null>(null);
  const [blad, setBlad] = useState<string | null>(null);
  const [bladPobrania, setBladPobrania] = useState(false);
  const [wynik, setWynik] = useState<string | null>(null);
  const [zajety, setZajety] = useState(false);

  useEffect(() => {
    let anulowano = false;
    fetchZSesja("/api/ustawienia/poczta")
      .then(async (r) => {
        if (!r.ok) throw new Error(String(r.status));
        const p: UstawieniaPoczty = await r.json();
        if (!anulowano) setPoczta(p);
      })
      .catch(() => {
        if (!anulowano) setBladPobrania(true);
      });
    return () => {
      anulowano = true;
    };
  }, []);

  async function wyslijTest() {
    setZajety(true);
    setBlad(null);
    setWynik(null);
    try {
      const r = await fetchZSesja("/api/ustawienia/poczta/test", { method: "POST" });
      if (r.ok) setWynik(`Wysłano wiadomość testową do ${((await r.json()) as PocztaTestowaWyslana).do}.`);
      else if (r.status !== 401) setBlad(await detail(r));
    } catch {
      setBlad(KOMUNIKAT_SIEC);
    } finally {
      setZajety(false);
    }
  }

  const moze = rola === "owner" || rola === "admin";
  return (
    <section aria-label="Poczta" className={SEKCJA}>
      <Naglowek tytul="Poczta" zdanie="Potrzebna do resetu hasła i zaproszeń." />
      <div className={cn(KARTA, "md:[&>button]:h-[35px]")}>
        {poczta === null && !bladPobrania && <p style={stylSzary}>Ładowanie…</p>}
        {bladPobrania && (
          <p role="alert" style={stylBlad}>
            Nie udało się pobrać ustawień poczty.
          </p>
        )}
        {poczta !== null && (
          <p style={stylSzary}>
            {poczta.skonfigurowana ? "Poczta skonfigurowana." : "Poczta nieskonfigurowana."}
            {poczta.powod ? ` ${poczta.powod}` : ""}
          </p>
        )}
        {moze && (
          <button type="button" onClick={() => void wyslijTest()} disabled={zajety}>
            Wyślij wiadomość testową
          </button>
        )}
        {wynik && <p role="status">{wynik}</p>}
        {blad && (
          <p role="alert" style={stylBlad}>
            {blad}
          </p>
        )}
      </div>
    </section>
  );
}

// Tylko do odczytu: konfiguracja to zmienne srodowiskowe kokpitu, sekretu front nigdy nie dostaje.
function SekcjaGoogle() {
  const [google, setGoogle] = useState<UstawieniaGoogle | null>(null);
  const [bladPobrania, setBladPobrania] = useState(false);
  const [kopia, setKopia] = useState<string | null>(null);

  useEffect(() => {
    let anulowano = false;
    fetchZSesja("/api/ustawienia/google")
      .then(async (r) => {
        if (!r.ok) throw new Error(String(r.status));
        const g: UstawieniaGoogle = await r.json();
        if (!anulowano) setGoogle(g);
      })
      .catch(() => {
        if (!anulowano) setBladPobrania(true);
      });
    return () => {
      anulowano = true;
    };
  }, []);

  async function kopiuj(adres: string) {
    try {
      // poza https i localhost navigator.clipboard nie istnieje: tez trafia do catch
      await navigator.clipboard.writeText(adres);
      setKopia("Skopiowano.");
    } catch {
      setKopia("Nie można skopiować automatycznie. Zaznacz adres i skopiuj go ręcznie.");
    }
  }

  return (
    <section aria-label="Google" className={SEKCJA}>
      <Naglowek tytul="Logowanie przez Google" zdanie="Aplikacja OAuth tej instancji." />
      <div className={KARTA}>
      {google === null && !bladPobrania && <p style={stylSzary}>Ładowanie…</p>}
      {bladPobrania && (
        <p role="alert" style={stylBlad}>
          Nie udało się pobrać ustawień logowania Google.
        </p>
      )}
      {google !== null && (
        <>
          <p style={stylSzary}>{google.skonfigurowana ? "Logowanie przez Google włączone." : "Logowanie przez Google nieskonfigurowane."}</p>
          <p>Identyfikator aplikacji: {google.identyfikator ? <code style={{ overflowWrap: "anywhere" }}>{google.identyfikator}</code> : "nie ustawiono"}</p>
          <p>Sekret: {google.sekret_ustawiony ? "ustawiony" : "nie ustawiono"}</p>
          <p>
            Adres zwrotny: <code style={{ overflowWrap: "anywhere" }}>{google.adres_zwrotny}</code>{" "}
            <button type="button" onClick={() => void kopiuj(google.adres_zwrotny)}>
              Kopiuj adres zwrotny
            </button>
          </p>
          {kopia && <p role="status">{kopia}</p>}
          <p style={stylSzary}>
            Konfigurację ustawiają zmienne środowiskowe kokpitu <code>COCKPIT_GOOGLE_CLIENT_ID</code> i <code>COCKPIT_GOOGLE_CLIENT_SECRET</code>.
          </p>
        </>
      )}
      </div>
    </section>
  );
}

function data(iso: string): string {
  return new Date(iso).toLocaleString("pl-PL");
}

// Odwolanie wygrywa z wygasnieciem (jak w services/runs.py).
function stanTokenu(t: TokenRunnera): string {
  if (t.odwolany_at) return "odwołany";
  if (t.token_wazny_do && new Date(t.token_wazny_do).getTime() <= Date.now()) return "wygasł";
  return "aktywny";
}

function SekcjaRunnerow({ rola }: { rola: string }) {
  const [tokeny, setTokeny] = useState<TokenRunnera[] | null>(null);
  const [wersja, setWersja] = useState(0);
  const [bladPobrania, setBladPobrania] = useState(false);
  const [blad, setBlad] = useState<string | null>(null);
  const [zajety, setZajety] = useState(false);
  const [nazwa, setNazwa] = useState("");
  const [waznyDo, setWaznyDo] = useState("");
  const [token, setToken] = useState<string | null>(null);
  const [kopia, setKopia] = useState<string | null>(null);

  useEffect(() => {
    let anulowano = false;
    fetchZSesja("/api/runnery")
      .then(async (r) => {
        if (!r.ok) throw new Error(String(r.status));
        const lista: TokenRunnera[] = await r.json();
        if (!anulowano) {
          setTokeny(lista);
          setBladPobrania(false);
        }
      })
      .catch(() => {
        if (!anulowano) setBladPobrania(true);
      });
    return () => {
      anulowano = true;
    };
  }, [wersja]);

  async function zmien(url: string, init: RequestInit, poSukcesie: (r: Response) => Promise<void>) {
    setZajety(true);
    setBlad(null);
    try {
      const r = await fetchZSesja(url, init);
      if (r.ok) {
        await poSukcesie(r);
        setWersja((w) => w + 1);
      } else if (r.status !== 401) setBlad(await detail(r));
    } catch {
      setBlad(KOMUNIKAT_SIEC);
    } finally {
      setZajety(false);
    }
  }

  function wygeneruj(e: FormEvent) {
    e.preventDefault();
    const nowy: NowyTokenRunnera = {
      nazwa,
      wazny_do: waznyDo ? new Date(`${waznyDo}T23:59:59`).toISOString() : null,
    };
    const init = { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(nowy) };
    void zmien("/api/runnery", init, async (r) => {
      setToken(((await r.json()) as TokenRunneraWydany).token);
      setKopia(null);
      setNazwa("");
      setWaznyDo("");
    });
  }

  function odwolaj(t: TokenRunnera) {
    if (!window.confirm(`Odwołać token runnera „${t.nazwa}”?`)) return;
    void zmien(`/api/runnery/${encodeURIComponent(t.runner_id)}`, { method: "DELETE" }, async () => {});
  }

  async function kopiuj(wartosc: string) {
    try {
      // poza https i localhost navigator.clipboard nie istnieje: tez trafia do catch
      await navigator.clipboard.writeText(wartosc);
      setKopia("Skopiowano.");
    } catch {
      setKopia("Nie można skopiować automatycznie. Zaznacz token i skopiuj go ręcznie.");
    }
  }

  const moze = rola !== "viewer";
  return (
    <section aria-label="Tokeny runnerów" className={SEKCJA}>
      <Naglowek tytul="Tokeny runnerów" zdanie="Token łączy runnera z zespołem. Pokazujemy go raz." />
      <div className={KARTA}>
        {moze && (
          <form onSubmit={wygeneruj} className={cn(FORMULARZ, "md:[&_:is(input,button)]:h-9 md:[&_button]:py-0")}>
            <label className={POLE}>
              Nazwa <input placeholder="np. laptop domowy" value={nazwa} onChange={(e) => setNazwa(e.target.value)} required maxLength={200} />
            </label>
            <label className={POLE}>
              Ważny do <input type="date" value={waznyDo} max="9999-12-31" onChange={(e) => setWaznyDo(e.target.value)} />
            </label>
            <Przycisk type="submit" disabled={zajety}>
              Wygeneruj token
            </Przycisk>
          </form>
        )}
        {token && (
          <div>
            <p>Zapisz token teraz: po zamknięciu nie zobaczysz go ponownie.</p>
            <div className={FORMULARZ}>
              <label className={`${POLE} md:flex-1`}>
                Token <input className="min-w-0 md:flex-1" readOnly value={token} />
              </label>
              <button type="button" onClick={() => void kopiuj(token)}>
                Kopiuj
              </button>
              <button type="button" onClick={() => setToken(null)}>
                Zamknij
              </button>
            </div>
            {kopia && <p role="status">{kopia}</p>}
            <p style={stylSzary}>Uruchom runnera poleceniem:</p>
            <code style={{ overflowWrap: "anywhere" }}>
              {`COCKPIT_RUNNER_TOKEN=${token} COCKPIT_URL=${window.location.origin} cockpit-runner`}
            </code>
          </div>
        )}
        {blad && (
          <p role="alert" style={stylBlad}>
            {blad}
          </p>
        )}
        {tokeny === null && !bladPobrania && <p style={stylSzary}>Ładowanie…</p>}
        {bladPobrania && (
          <p role="alert" style={stylBlad}>
            Nie udało się pobrać listy tokenów.
          </p>
        )}
        {tokeny?.length === 0 && <p style={stylSzary}>Brak tokenów runnerów.</p>}
        <ul className="m-0 list-none p-0">
          {tokeny?.map((t) => (
            <li key={t.runner_id} className={POZYCJA_LISTY}>
              <div className="min-w-0 [overflow-wrap:anywhere]">
                <strong>{t.nazwa}</strong> <code>{t.token_prefiks ?? "—"}</code> <span>{stanTokenu(t)}</span>
                <span style={stylSzary}>
                  {" "}
                  · ostatnie użycie: {t.token_uzyty_at ? data(t.token_uzyty_at) : "nigdy"} · ważny do:{" "}
                  {t.token_wazny_do ? data(t.token_wazny_do) : "bezterminowo"}
                </span>
              </div>
              {moze && !t.odwolany_at && (
                <div className={cn(AKCJE_POZYCJI, "md:[&>button]:min-w-[90px]")}>
                  <button type="button" onClick={() => odwolaj(t)} disabled={zajety} style={stylGrozny}>
                    Odwołaj
                  </button>
                </div>
              )}
            </li>
          ))}
        </ul>
      </div>
    </section>
  );
}

const ODSWIEZANIE_RUNNEROW_MS = 5000;

// null = brak daty albo nieczytelna. Minimum 1 min: swiezo rozlaczony runner i rozjazd zegarow.
function odKiedy(iso: string | null): string | null {
  const ms = iso === null ? NaN : new Date(iso).getTime();
  if (Number.isNaN(ms)) return null;
  const minuty = Math.max(1, Math.floor((Date.now() - ms) / 60_000));
  if (minuty < 60) return `${minuty} min`;
  if (minuty < 24 * 60) return `${Math.floor(minuty / 60)} godz.`;
  const dni = Math.floor(minuty / (24 * 60));
  return dni === 1 ? "1 dnia" : `${dni} dni`;
}

const NAZWY_AUTH: Record<string, string> = { subscription: "subskrypcja", api_key: "klucz API" };

function stanRunnera(r: RunnerZespolu): string {
  if (r.online) return "online";
  const od = odKiedy(r.last_seen_at);
  return od ? `offline od ${od}` : "offline";
}

// Stan i wersja runnerow zespolu; odswiezane tylko przy otwartej zakladce.
function SekcjaKartRunnerow({ aktywna }: { aktywna: boolean }) {
  const [runnery, setRunnery] = useState<RunnerZespolu[] | null>(null);
  const [bladPobrania, setBladPobrania] = useState(false);

  useEffect(() => {
    if (!aktywna) return;
    let anulowano = false;
    const pobierz = () =>
      fetchZSesja("/api/runners")
        .then(async (r) => {
          const lista: unknown = r.ok ? await r.json() : null;
          if (!Array.isArray(lista)) throw new Error(String(r.status));
          if (anulowano) return;
          setRunnery(lista as RunnerZespolu[]);
          setBladPobrania(false);
        })
        .catch(() => {
          if (!anulowano) setBladPobrania(true);
        });
    void pobierz();
    const timer = setInterval(() => void pobierz(), ODSWIEZANIE_RUNNEROW_MS);
    return () => {
      anulowano = true;
      clearInterval(timer);
    };
  }, [aktywna]);

  return (
    <section aria-label="Runnery" className={SEKCJA}>
      <Naglowek tytul="Runnery" zdanie="Wykonanie dzieje się na Twojej maszynie. Platforma nie przechowuje żadnego klucza modelu." />
      {runnery === null && !bladPobrania && <p style={stylSzary}>Ładowanie…</p>}
      {bladPobrania && (
        <p role="alert" style={stylBlad}>
          {runnery === null
            ? "Nie udało się pobrać listy runnerów. Ponawiam co kilka sekund."
            : "Nie udało się odświeżyć listy runnerów. Ponawiam; pokazana lista może być nieaktualna."}
        </p>
      )}
      {runnery?.length === 0 && <p style={stylSzary}>Brak runnerów. Wygeneruj token w zakładce Tokeny i uruchom cockpit-runner.</p>}
      {runnery?.map((r) => (
        <div key={r.id} className={cn(KARTA, "mb-3.5")}>
          <div className="mb-2.5 flex flex-wrap items-center gap-2.5">
            <span aria-hidden="true" className={cn("inline-block size-2 rounded-full", r.online ? "bg-ok" : "bg-never")} />
            <strong className={cn("text-[14px]", !r.online && "text-muted")}>{r.name}</strong>
            <span className="font-mono text-[12px] text-muted">
              {r.version ? `v${r.version}` : "wersja nieznana"} · {stanRunnera(r)}
            </span>
          </div>
          {!r.online && (
            <p className="mt-0 mb-2.5 text-muted">
              Projekty tego runnera są w trybie tylko do odczytu — edycja skilli i uruchamianie wymagają połączenia.
            </p>
          )}
          <div className="flex flex-wrap gap-2">
            {r.backends.length === 0 && <span style={stylSzary}>Brak backendów.</span>}
            {r.backends.map((b) => (
              <span
                key={b.nazwa}
                className={cn("rounded-chip px-2 py-1 text-[12px]", b.auth === "subscription" ? "bg-ok-bg text-ok" : "bg-control-bg text-muted")}
              >
                {b.nazwa} — {NAZWY_AUTH[b.auth] ?? b.auth}
              </span>
            ))}
          </div>
        </div>
      ))}
    </section>
  );
}

const ZAKLADKI = ["Instancja", "Zespół", "Tokeny", "Runnery"] as const;
type Zakladka = (typeof ZAKLADKI)[number];

export function Ustawienia({ rola, email, moznaPorzucic }: { rola: string; email: string; moznaPorzucic: () => boolean }) {
  const [wybrana, setWybrana] = useState<Zakladka>("Instancja");
  // Panele zostaja zamontowane: token jednorazowy, link i niezapisany formularz przezywaja przelaczenie.
  const panel = (z: Zakladka) => ({ role: "tabpanel", id: `panel-${z}`, "aria-labelledby": `zakladka-${z}`, hidden: wybrana !== z });
  return (
    <div>
      {/* Ujemne marginesy znosza padding tresci: pasek pod belka na cala szerokosc. Pod alertem zostaje odstep. */}
      <div
        role="tablist"
        aria-label="Sekcje ustawień"
        className="-mx-4 -mt-4 mb-6 flex gap-2 border-0 border-b border-solid border-line bg-panel px-2 md:-mx-7 md:-mt-7 md:gap-[22px] md:px-7 [[role=alert]~*_&]:mt-0"
      >
        {ZAKLADKI.map((z) => (
          <button
            key={z}
            type="button"
            role="tab"
            id={`zakladka-${z}`}
            aria-controls={`panel-${z}`}
            aria-selected={wybrana === z}
            onClick={() => setWybrana(z)}
            className={cn(
              "min-h-11 cursor-pointer border-0 border-b-2 border-solid bg-transparent px-2 font-sans text-[14px] md:px-0",
              wybrana === z ? "border-accent font-medium text-ink" : "border-transparent text-muted",
            )}
          >
            {z}
          </button>
        ))}
      </div>
      <div className="max-w-[980px]">
        <div {...panel("Instancja")}>
          <SekcjaPoczty rola={rola} />
          <SekcjaGoogle />
          <SekcjaPowiadomien email={email} />
        </div>
        <div {...panel("Zespół")}>
          <SekcjaZespolu rola={rola} email={email} moznaPorzucic={moznaPorzucic} />
        </div>
        <div {...panel("Tokeny")}>
          <SekcjaRunnerow rola={rola} />
        </div>
        <div {...panel("Runnery")}>
          <SekcjaKartRunnerow aktywna={wybrana === "Runnery"} />
        </div>
      </div>
    </div>
  );
}
