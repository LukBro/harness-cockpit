import { useEffect, useState, type CSSProperties, type FormEvent } from "react";
import type { NowyTokenRunnera, PocztaTestowaWyslana, TokenRunnera, TokenRunneraWydany, UstawieniaPoczty } from "./api";
import { fetchZSesja } from "./Konto";

const KOMUNIKAT_SIEC = "Brak połączenia z kokpitem.";
const KOMUNIKAT_OGOLNY = "Nie udało się. Spróbuj ponownie.";
const stylBlad: CSSProperties = { color: "var(--fail)" };
const stylSzary: CSSProperties = { color: "var(--muted)" };

async function detail(r: Response): Promise<string> {
  try {
    const d = (await r.json()).detail;
    if (typeof d === "string" && d) return d;
  } catch {
    // brak ciala JSON: komunikat ogolny
  }
  return KOMUNIKAT_OGOLNY;
}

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
    <section aria-label="Poczta">
      <h2 style={{ fontSize: 16 }}>Poczta</h2>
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
    <section aria-label="Tokeny runnerów">
      <h2 style={{ fontSize: 16 }}>Runnery</h2>
      {moze && (
        <form onSubmit={wygeneruj}>
          <label>
            Nazwa <input value={nazwa} onChange={(e) => setNazwa(e.target.value)} required maxLength={200} />
          </label>{" "}
          <label>
            Ważny do <input type="date" value={waznyDo} max="9999-12-31" onChange={(e) => setWaznyDo(e.target.value)} />
          </label>{" "}
          <button type="submit" disabled={zajety}>
            Wygeneruj token
          </button>
        </form>
      )}
      {token && (
        <div>
          <p>Zapisz token teraz: po zamknięciu nie zobaczysz go ponownie.</p>
          <label>
            Token <input readOnly value={token} size={50} />
          </label>{" "}
          <button type="button" onClick={() => void kopiuj(token)}>
            Kopiuj
          </button>{" "}
          <button type="button" onClick={() => setToken(null)}>
            Zamknij
          </button>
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
      <ul>
        {tokeny?.map((t) => (
          <li key={t.runner_id}>
            <strong>{t.nazwa}</strong> <code>{t.token_prefiks ?? "—"}</code> <span>{stanTokenu(t)}</span>
            <span style={stylSzary}>
              {" "}
              · ostatnie użycie: {t.token_uzyty_at ? data(t.token_uzyty_at) : "nigdy"} · ważny do:{" "}
              {t.token_wazny_do ? data(t.token_wazny_do) : "bezterminowo"}
            </span>{" "}
            {moze && !t.odwolany_at && (
              <button type="button" onClick={() => odwolaj(t)} disabled={zajety}>
                Odwołaj
              </button>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}

export function Ustawienia({ rola }: { rola: string }) {
  return (
    <div style={{ fontFamily: "system-ui", maxWidth: 720, margin: "40px auto" }}>
      <SekcjaPoczty rola={rola} />
      <SekcjaRunnerow rola={rola} />
    </div>
  );
}
