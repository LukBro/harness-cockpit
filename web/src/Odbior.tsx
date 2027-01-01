import { useEffect, useRef, useState } from "react";
import { fetchZSesja } from "./Konto";
import type { DiffRunu, ZdarzenieRunu as Zdarzenie } from "./api";

const KOMUNIKAT_SIEC_ODBIORU = "Brak połączenia z kokpitem.";
const KOMUNIKAT_NIECZYTELNY = "Nie udało się odczytać szczegółów tego wpisu.";
const KOMUNIKAT_PUSTY_DIFF = "Brak zmian do pokazania.";
const OGRANICZENIE_SLADU =
  "Oznaczenie „poza śladem narzędzi” dotyczy plików z diffu, których żadne narzędzie zapisu (Write, Edit, MultiEdit, NotebookEdit) nie zapisało: po zmianie przez Bash, w runie sprzed śledzenia zapisów albo przy ścieżce dłuższej niż 500 znaków. Nie wykrywamy: zmian przez Bash w pliku zapisanym także narzędziem, kolizji z udziałem zmian przez Bash, zmian przez Bash w plikach ignorowanych przez .gitignore ani kolizji między wariantami jednego kroku.";

const ETYKIETA_WPISU: Record<string, string> = {
  integrated: "Zintegrowano",
  committed: "Zacommitowano",
};

// Czas czytelnie; nieparsowalny zostaje surowy (nigdy pusto, nigdy "Invalid Date").
function czas(at: string): string {
  const d = new Date(at);
  return Number.isNaN(d.getTime()) ? at : d.toLocaleString("pl-PL");
}

// Opis wpisu historii z JSON w text. Nie-JSON albo brak email = komunikat, nie pusty wiersz.
function opisWpisu(z: Zdarzenie): string {
  let dane: unknown;
  try {
    dane = JSON.parse(z.text);
  } catch {
    return KOMUNIKAT_NIECZYTELNY;
  }
  // null: odczyt pola rzucilby wyjatek; liczba, napis i tablica nie maja pola email nizej
  if (dane === null) return KOMUNIKAT_NIECZYTELNY;
  const rekord = dane as Record<string, unknown>;
  if (typeof rekord.email !== "string" || rekord.email === "") return KOMUNIKAT_NIECZYTELNY;
  const sha = z.kind === "committed" && typeof rekord.sha === "string" && rekord.sha ? `, ${rekord.sha}` : "";
  return `${rekord.email}${sha}`;
}

async function detailLubKod(r: Response): Promise<string> {
  const detail = await r.json().then(
    (j) => (typeof j?.detail === "string" && j.detail ? (j.detail as string) : null),
    () => null,
  );
  return detail ?? `błąd ${r.status}`;
}

export function Odbior({ runId, zdarzenia, odswiez }: { runId: string; zdarzenia: Zdarzenie[]; odswiez: () => void }) {
  // slad opcjonalny mimo kontraktu: starszy kokpit pod nowym frontem nie moze wywrocic widoku
  const [wynik, setWynik] = useState<{ diff: string; slad?: DiffRunu["slad"] } | null>(null);
  const [pobieramDiff, setPobieramDiff] = useState(false);
  const [potwierdzam, setPotwierdzam] = useState(false);
  const [wysylam, setWysylam] = useState(false);
  const [blad, setBlad] = useState<string | null>(null);
  const zywy = useRef(true);
  useEffect(() => {
    zywy.current = true;
    return () => {
      zywy.current = false;
    };
  }, []);

  const wpisy = zdarzenia.filter((z) => z.kind === "integrated" || z.kind === "committed");
  const zintegrowany = wpisy.some((z) => z.kind === "integrated");
  const zacommitowany = wpisy.some((z) => z.kind === "committed");
  const adres = `/api/runs/${encodeURIComponent(runId)}`;

  async function pokazDiff() {
    setPobieramDiff(true);
    setBlad(null);
    try {
      const r = await fetchZSesja(`${adres}/diff`);
      if (!r.ok) {
        const powod = await detailLubKod(r);
        setBlad(`Nie udało się pobrać diffu: ${powod}`);
        return;
      }
      const dane: DiffRunu = await r.json();
      setWynik({ diff: typeof dane.diff === "string" ? dane.diff : "", slad: dane.slad });
    } catch {
      setBlad(`Nie udało się pobrać diffu: ${KOMUNIKAT_SIEC_ODBIORU}`);
    } finally {
      setPobieramDiff(false);
    }
  }

  async function wykonaj(akcja: "integrate" | "commit", opis: string) {
    setWysylam(true);
    setBlad(null);
    try {
      const r = await fetchZSesja(`${adres}/${akcja}`, { method: "POST" });
      // Odpowiedz po przejsciu na inny run nie odswieza nowego runu (setState po odmontowaniu React pomija).
      if (!zywy.current) return;
      if (!r.ok) {
        const powod = await detailLubKod(r);
        setBlad(`Nie udało się ${opis}: ${powod}`);
        // Stan na ekranie mogl sie rozjechac z kokpitem (np. 409): pokaz prawde.
        odswiez();
        return;
      }
      // Poprawna odpowiedz bez JSON nie jest sukcesem, o ktorym wiemy: odswiez i tak pokaze zdarzenie.
      await r.json().catch(() => null);
      setPotwierdzam(false);
      odswiez();
    } catch {
      setBlad(`Nie udało się ${opis}: ${KOMUNIKAT_SIEC_ODBIORU}`);
    } finally {
      setWysylam(false);
    }
  }

  return (
    <section aria-label="Odbiór runu" data-testid="odbior">
      <h2 style={{ fontSize: 16 }}>Odbiór</h2>
      <button data-testid="odbior-pokaz-diff" onClick={() => void pokazDiff()} disabled={pobieramDiff}>
        {pobieramDiff ? "Pobieram diff…" : "Pokaż diff"}
      </button>
      {wynik !== null && (
        <>
          <div style={{ display: "flex", gap: 16, alignItems: "flex-start" }}>
            <div data-testid="slad-kolumna-narzedzia" style={{ flex: "1 1 0", minWidth: 0, overflowWrap: "anywhere" }}>
              <h3 style={{ fontSize: 14 }}>Zapisy narzędzi</h3>
              {!wynik.slad ? (
                <p>Kokpit nie przysłał śladu zapisów.</p>
              ) : wynik.slad.zapisy.length === 0 ? (
                <p>Brak zapisów narzędzi.</p>
              ) : (
                <ul>
                  {wynik.slad.zapisy.map((z) => (
                    <li key={JSON.stringify([z.sciezka, z.step_id, z.agent_id])} data-testid="slad-zapis">
                      <code>{z.sciezka}</code> · {z.step_id} · {z.agent_id || "wątek główny"}
                    </li>
                  ))}
                </ul>
              )}
            </div>
            <div data-testid="slad-kolumna-git" style={{ flex: "1 1 0", minWidth: 0 }}>
              <h3 style={{ fontSize: 14 }}>Diff z gita</h3>
              {wynik.diff === "" ? (
                <p data-testid="odbior-diff-pusty">{KOMUNIKAT_PUSTY_DIFF}</p>
              ) : (
                <pre data-testid="odbior-diff" style={{ overflowX: "auto", background: "var(--code-bg)", padding: 8 }}>
                  {wynik.diff}
                </pre>
              )}
            </div>
          </div>
          {wynik.slad?.poza_sladem.map((sciezka) => (
            <p key={sciezka} data-testid="slad-poza">
              {sciezka} — zmienione poza śladem narzędzi
            </p>
          ))}
          {wynik.slad?.kolizje.map((k) => (
            <p key={k.sciezka} data-testid="slad-kolizja">
              Uwaga: {k.sciezka} zapisały równoległe kroki: {k.kroki.join(", ")}
            </p>
          ))}
          <p data-testid="slad-ograniczenie">{OGRANICZENIE_SLADU}</p>
        </>
      )}
      {!zintegrowany && (
        <p>
          {!potwierdzam ? (
            <button data-testid="odbior-integruj" onClick={() => setPotwierdzam(true)}>
              Integruj
            </button>
          ) : (
            <>
              <span data-testid="odbior-pytanie-integracji">Zmiany z runu trafią do kopii roboczej repozytorium. Kontynuować?</span>{" "}
              <button data-testid="odbior-potwierdz-integracje" onClick={() => void wykonaj("integrate", "zintegrować zmian")} disabled={wysylam}>
                {wysylam ? "Integruję…" : "Potwierdź"}
              </button>{" "}
              <button data-testid="odbior-anuluj-integracje" onClick={() => setPotwierdzam(false)} disabled={wysylam}>
                Anuluj
              </button>
            </>
          )}
        </p>
      )}
      {zintegrowany && !zacommitowany && (
        <p>
          <button data-testid="odbior-commituj" onClick={() => void wykonaj("commit", "zacommitować zmian")} disabled={wysylam}>
            {wysylam ? "Commituję…" : "Commituj"}
          </button>
        </p>
      )}
      {blad && (
        <p role="alert" data-testid="odbior-blad" style={{ color: "var(--fail)" }}>
          {blad}
        </p>
      )}
      {wpisy.length > 0 && (
        <ul aria-label="Historia odbioru" data-testid="odbior-historia">
          {wpisy.map((z) => (
            <li key={z.seq} data-testid="odbior-historia-wpis" data-kind={z.kind}>
              <b>{ETYKIETA_WPISU[z.kind]}</b> · {opisWpisu(z)} · <time dateTime={z.at}>{czas(z.at)}</time>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
