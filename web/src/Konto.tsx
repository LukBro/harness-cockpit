import { useEffect, useState, type CSSProperties, type FormEvent } from "react";
import type { DodanieHasla, KonfiguracjaKonta, Profil, ResetPrzyjety, TokenCsrf } from "./api";

export type Ja = Profil;

const KOMUNIKAT_SIEC = "Brak połączenia z kokpitem.";
const KOMUNIKAT_OGOLNY = "Nie udało się. Sprawdź dane i spróbuj ponownie.";

const stylBlad: CSSProperties = { color: "var(--fail)" };
const stylSzary: CSSProperties = { color: "var(--muted)" };
const stylPole: CSSProperties = { display: "block", marginBottom: 12 };

// Token w pamieci modulu: po przeladowaniu strony zawsze bierzemy nowy z "ja".
let tokenCsrf: string | null = null;
let poWylogowaniu: () => void = () => {};
let poUtracieCzlonkostwa: () => void = () => {};
// Wspolna obietnica: rownolegle odswiezenia (start, 403, StrictMode) to jedno zadanie.
let odswiezanie: Promise<Ja | null> | null = null;

export function ustawToken(csrf: string | null) {
  tokenCsrf = csrf;
}

// Zespol, ktory ta karta pokazuje. Ustawia go tylko App (ladowanie, logowanie), nigdy odswiezSesje:
// odnowienie CSRF podmieniloby go na zespol wybrany w drugiej karcie.
let zespolKarty: string | null = null;

export function ustawZespol(id: string | null) {
  zespolKarty = id;
}

// Osoba, ktora ta karta pokazuje (e-mail). Jak zespolKarty: ciasteczko jest wspolne, wiec druga karta
// moze zalogowac kogos innego, a tokenu tej osoby ta karta nie bierze.
let osobaKarty: string | null = null;

export function ustawOsobe(email: string | null) {
  osobaKarty = email;
}

export function ustawPowrotDoLogowania(cb: () => void) {
  poWylogowaniu = cb;
}

export function ustawPoUtracieCzlonkostwa(cb: () => void) {
  poUtracieCzlonkostwa = cb;
}

// Sesje przelaczono w innej karcie. Domyslnie przeladowanie; widok z niezapisanymi zmianami rejestruje wlasna obsluge.
export let poZmianieZespolu: () => void = () => window.location.assign("/");

export function ustawPoZmianieZespolu(cb: () => void) {
  poZmianieZespolu = cb;
}

// Po zgodzie na porzucenie zmian przegladarka nie pyta drugi raz. Flaga dopiero tuz przed
// przeladowaniem: gdy zadanie padnie, straznik niezapisanych zmian dziala dalej.
export let zgodaNaPrzeladowanie = false;

export function przeladujPoZgodzie(cel?: string) {
  zgodaNaPrzeladowanie = true;
  if (cel === undefined) window.location.reload();
  else window.location.assign(cel);
}

function sesjaWygasla() {
  tokenCsrf = null;
  poWylogowaniu();
}

function brakCzlonkostwa(e: unknown): boolean {
  return e instanceof Error && e.message === "ja: 403";
}

function innaOsoba(ja: Ja): boolean {
  return osobaKarty !== null && ja.email !== osobaKarty;
}

// false = sesja wygasla, zalogowany jest ktos inny albo nie ma skad wziac tokenu.
async function odnowToken(): Promise<boolean> {
  try {
    const ja = await odswiezSesje();
    return ja !== null && !innaOsoba(ja);
  } catch (e) {
    if (!brakCzlonkostwa(e)) throw e;
  }
  // 403 nie mowi, czyja to sesja: karta z pokazana osoba nie bierze tokenu w ciemno.
  if (osobaKarty !== null) {
    poZmianieZespolu();
    return false;
  }
  // Bez czlonkostwa "ja" nie da tokenu, a wylogowanie i przyjecie zaproszenia maja dzialac.
  const r = await fetch("/api/zespoly/token");
  if (r.status === 401) sesjaWygasla();
  if (!r.ok) return false;
  tokenCsrf = ((await r.json()) as TokenCsrf).csrf;
  return true;
}

// Zwraca null przy 401 (token czyszczony, callback wywolany); inne bledy to wyjatek.
export function odswiezSesje(): Promise<Ja | null> {
  if (odswiezanie) return odswiezanie;
  const p = (async () => {
    const r = await fetch("/api/konto/ja");
    if (r.status === 401) {
      sesjaWygasla();
      return null;
    }
    if (!r.ok) throw new Error(`ja: ${r.status}`);
    const ja: Ja = await r.json();
    // ja, nie null: null znaczy "sesja wygasla", a ta zyje, tylko nalezy do kogos innego.
    if (innaOsoba(ja)) poZmianieZespolu();
    else tokenCsrf = ja.csrf;
    return ja;
  })();
  odswiezanie = p;
  const zwolnij = () => {
    if (odswiezanie === p) odswiezanie = null;
  };
  p.then(zwolnij, zwolnij);
  return p;
}

// "" gdy brak ciala JSON albo detail nie jest napisem; cialo zostaje dla wolajacego.
async function detailZKopii(r: Response): Promise<string> {
  try {
    const d = (await r.clone().json()).detail;
    return typeof d === "string" ? d : "";
  } catch {
    return "";
  }
}

async function bladCsrf(r: Response): Promise<boolean> {
  return r.status === 403 && (await detailZKopii(r)).includes("CSRF");
}

export async function fetchZSesja(url: string, init: RequestInit = {}): Promise<Response> {
  const zmienia = (init.method ?? "GET").toUpperCase() !== "GET";
  const wyslij = () => {
    const headers = new Headers(init.headers);
    if (zmienia && tokenCsrf) headers.set("X-CSRF-Token", tokenCsrf);
    if (zmienia && zespolKarty) headers.set("X-Cockpit-Zespol", zespolKarty);
    return fetch(url, { ...init, headers });
  };
  let r = await wyslij();
  if (zmienia && (await bladCsrf(r))) {
    // Inna karta mogla uniewaznic token: jedno odswiezenie i jedna ponowna proba.
    if (!(await odnowToken())) return r;
    r = await wyslij();
  }
  if (r.status === 401) sesjaWygasla();
  // Sesje przelaczono w innej karcie: ta pokazuje nie ten zespol.
  if (r.status === 409 && (await detailZKopii(r)) === "aktywny zespół się zmienił") poZmianieZespolu();
  // 403 na odczycie: zwykla odmowa albo utrata czlonkostwa - rozstrzyga "ja" (tam 403 = brak czlonkostwa).
  // Inny blad "ja" pomijamy: nastepny polling sprawdzi ponownie.
  if (!zmienia && r.status === 403) {
    void odswiezSesje().catch((e: unknown) => {
      if (brakCzlonkostwa(e)) poUtracieCzlonkostwa();
    });
  }
  return r;
}

async function komunikatBledu(r: Response): Promise<string> {
  try {
    const d = (await r.json()).detail;
    if (typeof d === "string" && d) return d;
  } catch {
    // brak ciala JSON: komunikat ogolny
  }
  return KOMUNIKAT_OGOLNY;
}

// Token resetu z fragmentu (#reset=...), nie z query: fragment nie trafia do logow serwera.
// Czytany raz przy ladowaniu modulu i od razu usuwany z paska — drugi efekt StrictMode widzialby pusty hash.
export function wytnijTokenResetu(): string | null {
  const m = /^#reset=([A-Za-z0-9_-]+)$/.exec(window.location.hash);
  if (!m) return null;
  history.replaceState(null, "", window.location.pathname + window.location.search);
  return m[1];
}

const KOMUNIKAT_GOOGLE_NIEZNANY = "Logowanie przez Google nie powiodło się. Spróbuj ponownie.";
const KOMUNIKATY_GOOGLE = new Map([
  ["wylaczone", "Logowanie przez Google jest wyłączone w tej instancji. Zaloguj się hasłem."],
  ["anulowano", "Logowanie przez Google zostało anulowane."],
  ["stan", "Logowanie przez Google wygasło albo zaczęło się w innej przeglądarce. Spróbuj ponownie."],
  ["niezweryfikowany", "Adres e-mail tego konta Google jest niepotwierdzony. Potwierdź go w Google i spróbuj ponownie."],
  ["dostawca", "Google nie odpowiada poprawnie. Spróbuj ponownie za chwilę."],
  ["token", "Nie udało się zweryfikować odpowiedzi Google. Spróbuj ponownie."],
]);

// Wynik powrotu z Google (#google_blad=<kod>, #google=polaczono); jak token resetu: czytany raz i usuwany.
export function wytnijWynikGoogle(): { blad: string | null; polaczono: boolean } {
  const m = /^#(?:google_blad=([a-z_]+)|google=polaczono)$/.exec(window.location.hash);
  if (!m) return { blad: null, polaczono: false };
  history.replaceState(null, "", window.location.pathname + window.location.search);
  if (m[1] === undefined) return { blad: null, polaczono: true };
  return { blad: KOMUNIKATY_GOOGLE.get(m[1]) ?? KOMUNIKAT_GOOGLE_NIEZNANY, polaczono: false };
}

async function wyslijJson(url: string, body: object): Promise<Response> {
  // Zwykly fetch: 401 przy resecie to wygasniecie linku, nie sesji.
  return fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
}

function NoweHaslo({ token, poResecie }: { token: string; poResecie: () => void }) {
  const [nowe, setNowe] = useState("");
  const [blad, setBlad] = useState<string | null>(null);
  const [gotowe, setGotowe] = useState(false);
  const [zajety, setZajety] = useState(false);

  async function wyslij(e: FormEvent) {
    e.preventDefault();
    setZajety(true);
    setBlad(null);
    try {
      const r = await wyslijJson("/api/konto/reset/potwierdz", { token, nowe_haslo: nowe });
      if (r.ok) setGotowe(true);
      else setBlad(await komunikatBledu(r));
    } catch {
      setBlad(KOMUNIKAT_SIEC);
    } finally {
      setZajety(false);
    }
  }

  return (
    <main style={{ fontFamily: "system-ui", maxWidth: 360, margin: "40px auto" }}>
      <h1 style={{ fontSize: 20 }}>Harness Cockpit</h1>
      <h2 style={{ fontSize: 16 }}>Nowe hasło</h2>
      {gotowe ? (
        <>
          <p role="status">Hasło zmienione. Możesz się zalogować.</p>
          <button type="button" onClick={poResecie}>
            Przejdź do logowania
          </button>
        </>
      ) : (
        <form onSubmit={wyslij}>
          <label htmlFor="konto-reset-nowe" style={stylPole}>
            Nowe hasło
            <input
              id="konto-reset-nowe"
              type="password"
              value={nowe}
              onChange={(e) => setNowe(e.target.value)}
              required
              style={{ display: "block", width: "100%" }}
            />
          </label>
          {blad && (
            <p role="alert" style={stylBlad}>
              {blad}
            </p>
          )}
          <button type="submit" disabled={zajety}>
            Ustaw nowe hasło
          </button>{" "}
          <button type="button" onClick={poResecie}>
            Wróć do logowania
          </button>
        </form>
      )}
    </main>
  );
}

export function Konto({
  onZalogowano,
  tokenResetu = null,
  poResecie = () => {},
}: {
  onZalogowano: () => void;
  tokenResetu?: string | null;
  poResecie?: () => void;
}) {
  const [rejestracja, setRejestracja] = useState(false);
  const [prosbaResetu, setProsbaResetu] = useState(false);
  const [komunikatResetu, setKomunikatResetu] = useState<string | null>(null);
  const [resetDostepny, setResetDostepny] = useState(false);
  const [googleDostepny, setGoogleDostepny] = useState(false);

  useEffect(() => {
    let anulowano = false;
    // Blad albo brak odpowiedzi = brak linku: nie obiecujemy resetu, ktorego serwer nie wykona.
    fetch("/api/konto/konfiguracja")
      .then(async (r) => {
        if (!r.ok) return;
        const k: KonfiguracjaKonta = await r.json();
        if (anulowano) return;
        setResetDostepny(k.reset_hasla === true);
        setGoogleDostepny(k.google === true);
      })
      .catch(() => {});
    return () => {
      anulowano = true;
    };
  }, []);
  const [email, setEmail] = useState("");
  const [haslo, setHaslo] = useState("");
  const [zespol, setZespol] = useState("");
  const [blad, setBlad] = useState<string | null>(null);
  const [wysylam, setWysylam] = useState(false);

  async function poprosOReset(e: FormEvent) {
    e.preventDefault();
    setWysylam(true);
    setBlad(null);
    setKomunikatResetu(null);
    try {
      const r = await wyslijJson("/api/konto/reset", { email });
      if (!r.ok) {
        setBlad(await komunikatBledu(r));
        return;
      }
      const p: ResetPrzyjety = await r.json();
      setKomunikatResetu(p.komunikat);
    } catch {
      setBlad(KOMUNIKAT_SIEC);
    } finally {
      setWysylam(false);
    }
  }

  async function wyslij(e: FormEvent) {
    e.preventDefault();
    setWysylam(true);
    setBlad(null);
    try {
      const body: Record<string, string> = { email, haslo };
      if (rejestracja && zespol.trim()) body.nazwa_zespolu = zespol.trim();
      // Bez fetchZSesja: przed sesja nie ma tokenu, a 401 to zle dane, nie wygasniecie.
      const r = await fetch(rejestracja ? "/api/konto/rejestracja" : "/api/konto/logowanie", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!r.ok) {
        setBlad(await komunikatBledu(r));
        return;
      }
      tokenCsrf = (await r.json()).csrf;
      onZalogowano();
    } catch {
      setBlad(KOMUNIKAT_SIEC);
    } finally {
      setWysylam(false);
    }
  }

  if (tokenResetu) return <NoweHaslo token={tokenResetu} poResecie={poResecie} />;

  if (prosbaResetu) {
    return (
      <main style={{ fontFamily: "system-ui", maxWidth: 360, margin: "40px auto" }}>
        <h1 style={{ fontSize: 20 }}>Harness Cockpit</h1>
        <h2 style={{ fontSize: 16 }}>Zapomniałem hasła</h2>
        <form onSubmit={poprosOReset}>
          <label htmlFor="konto-reset-email" style={stylPole}>
            E-mail
            <input
              id="konto-reset-email"
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              required
              style={{ display: "block", width: "100%" }}
            />
          </label>
          {blad && (
            <p role="alert" style={stylBlad}>
              {blad}
            </p>
          )}
          {komunikatResetu && <p role="status">{komunikatResetu}</p>}
          <button type="submit" disabled={wysylam}>
            Wyślij link
          </button>{" "}
          <button
            type="button"
            onClick={() => {
              setProsbaResetu(false);
              setBlad(null);
              setKomunikatResetu(null);
            }}
          >
            Wróć do logowania
          </button>
        </form>
      </main>
    );
  }

  return (
    <main style={{ fontFamily: "system-ui", maxWidth: 360, margin: "40px auto" }}>
      <h1 style={{ fontSize: 20 }}>Harness Cockpit</h1>
      <h2 style={{ fontSize: 16 }}>{rejestracja ? "Rejestracja" : "Logowanie"}</h2>
      <form onSubmit={wyslij}>
        <label htmlFor="konto-email" style={stylPole}>
          E-mail
          <input
            id="konto-email"
            type="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            required
            style={{ display: "block", width: "100%" }}
          />
        </label>
        <label htmlFor="konto-haslo" style={stylPole}>
          Hasło
          <input
            id="konto-haslo"
            type="password"
            value={haslo}
            onChange={(e) => setHaslo(e.target.value)}
            required
            style={{ display: "block", width: "100%" }}
          />
        </label>
        {rejestracja && (
          <label htmlFor="konto-zespol" style={stylPole}>
            Nazwa zespołu
            <input
              id="konto-zespol"
              type="text"
              value={zespol}
              onChange={(e) => setZespol(e.target.value)}
              style={{ display: "block", width: "100%" }}
            />
          </label>
        )}
        {blad && (
          <p role="alert" style={stylBlad}>
            {blad}
          </p>
        )}
        <button type="submit" disabled={wysylam}>
          {rejestracja ? "Zarejestruj" : "Zaloguj"}
        </button>{" "}
        <button
          type="button"
          onClick={() => {
            setRejestracja(!rejestracja);
            setBlad(null);
          }}
        >
          {rejestracja ? "Mam już konto" : "Załóż konto"}
        </button>
        {resetDostepny && !rejestracja && (
          <p>
            <button
              type="button"
              onClick={() => {
                setProsbaResetu(true);
                setBlad(null);
              }}
            >
              Zapomniałem hasła
            </button>
          </p>
        )}
      </form>
      {googleDostepny && !rejestracja && (
        <div style={{ textAlign: "center", marginTop: 16 }}>
          <p style={stylSzary}>albo</p>
          {/* Zwykly link: logowanie to nawigacja przegladarki, nie fetch. */}
          <a href="/api/auth/google/start">Zaloguj przez Google</a>
          <p style={{ ...stylSzary, fontSize: 13 }}>
            Ten przycisk widać tylko wtedy, gdy instancja ma skonfigurowaną aplikację OAuth. Logowanie hasłem działa zawsze.
          </p>
        </div>
      )}
    </main>
  );
}

export function PanelKonta({ email, maHaslo, poUstawieniuHasla }: { email: string; maHaslo: boolean; poUstawieniuHasla: () => void }) {
  const [stare, setStare] = useState("");
  const [nowe, setNowe] = useState("");
  const [blad, setBlad] = useState<string | null>(null);
  const [sukces, setSukces] = useState<string | null>(null);
  const [zajety, setZajety] = useState(false);

  async function wyloguj(url: string) {
    setBlad(null);
    try {
      const r = await fetchZSesja(url, { method: "POST" });
      // 401 wywolalo juz powrot do logowania; sukces to 204.
      if (r.status === 204) sesjaWygasla();
      else if (r.status !== 401) setBlad(await komunikatBledu(r));
    } catch {
      setBlad(KOMUNIKAT_SIEC);
    }
  }

  async function zmienHaslo(e: FormEvent) {
    e.preventDefault();
    setZajety(true);
    setBlad(null);
    setSukces(null);
    const dodanie: DodanieHasla = { nowe };
    try {
      const r = await fetchZSesja(maHaslo ? "/api/konto/haslo" : "/api/konto/haslo/dodaj", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(maHaslo ? { stare, nowe } : dodanie),
      });
      if (r.status !== 204) {
        // 401 wywolalo juz powrot do logowania; 422 (np. zle haslo) to blad formularza.
        if (r.status !== 401) setBlad(await komunikatBledu(r));
        return;
      }
      setStare("");
      setNowe("");
      setSukces(maHaslo ? "Hasło zmienione." : "Hasło ustawione.");
      if (!maHaslo) poUstawieniuHasla();
    } catch {
      setBlad(KOMUNIKAT_SIEC);
    } finally {
      setZajety(false);
    }
  }

  return (
    <aside style={{ fontFamily: "system-ui", maxWidth: 720, margin: "40px auto 0" }}>
      <p style={stylSzary}>
        {email}{" "}
        <button type="button" onClick={() => void wyloguj("/api/konto/wyloguj")}>
          Wyloguj
        </button>{" "}
        <button type="button" onClick={() => void wyloguj("/api/konto/wyloguj-wszedzie")}>
          Wyloguj ze wszystkich urządzeń
        </button>
      </p>
      <form onSubmit={zmienHaslo}>
        {maHaslo && (
          <label htmlFor="konto-stare" style={{ marginRight: 12 }}>
            Obecne hasło{" "}
            <input
              id="konto-stare"
              type="password"
              value={stare}
              onChange={(e) => setStare(e.target.value)}
              required
            />
          </label>
        )}
        <label htmlFor="konto-nowe" style={{ marginRight: 12 }}>
          Nowe hasło{" "}
          <input
            id="konto-nowe"
            type="password"
            value={nowe}
            onChange={(e) => setNowe(e.target.value)}
            required
          />
        </label>
        <button type="submit" disabled={zajety}>
          {maHaslo ? "Zmień hasło" : "Ustaw hasło"}
        </button>
      </form>
      {blad && (
        <p role="alert" style={stylBlad}>
          {blad}
        </p>
      )}
      {sukces && (
        <p role="status" style={stylSzary}>
          {sukces}
        </p>
      )}
    </aside>
  );
}
