import { useEffect, useState, type FormEvent, type ReactNode } from "react";
import type { DodanieHasla, KonfiguracjaKonta, Profil, ResetPrzyjety, TokenCsrf } from "./api";
import { cn, Przycisk } from "./ui/Przycisk";

export type Ja = Profil;

const KOMUNIKAT_SIEC = "Brak połączenia z kokpitem.";
const KOMUNIKAT_OGOLNY = "Nie udało się. Sprawdź dane i spróbuj ponownie.";

const ETYKIETA = "mb-1.5 block text-[13px] font-medium max-md:text-[14px]";
// md: przy rozmiarze, bo na telefonie zostaje 16 px z tokeny.css.
const POLE = "mb-4 block w-full md:py-[10px] md:text-[14px]";
const LINK = "cursor-pointer border-0 bg-transparent p-0 font-sans text-[13px] text-accent max-md:text-[15px] hover:underline max-md:underline";
const PRZYCISK_GLOWNY = "w-full max-md:min-h-[50px]";
const KARTA = "box-border rounded-card border border-solid border-line bg-panel p-[26px] max-md:rounded-[12px] max-md:p-5";
const NAGLOWEK = "m-0 mb-4 text-[16px] font-semibold";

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

// Wspolny uklad ekranow goscia: naglowek, komunikaty i karta 420 px, pod nia `pod`.
export function EkranGoscia({ komunikaty, pod, children }: { komunikaty?: ReactNode; pod?: ReactNode; children: ReactNode }) {
  return (
    <main className="box-border flex min-h-screen flex-col items-center justify-center p-4 font-sans">
      <div className="w-full max-w-[420px]">
        <div className="mb-7 text-center max-md:mb-6">
          <h1 className="m-0 mb-1 text-[20px] font-semibold tracking-tight max-md:text-[24px] max-md:tracking-normal">Harness Cockpit</h1>
          <p className="m-0 text-[14px] text-muted max-md:text-[15px]">Buduj i obserwuj workflow agentowe</p>
        </div>
        {komunikaty}
        <div className={KARTA}>{children}</div>
        {pod && <div className="mt-[18px] flex items-center justify-center gap-1.5 text-[13px] text-muted max-md:mt-3 max-md:text-[15px]">{pod}</div>}
      </div>
    </main>
  );
}

function Blad({ tekst }: { tekst: string | null }) {
  return tekst ? (
    <p role="alert" className="mt-0 mb-4 text-[13px] text-fail">
      {tekst}
    </p>
  ) : null;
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
    <EkranGoscia>
      <h2 className={NAGLOWEK}>Nowe hasło</h2>
      {gotowe ? (
        <>
          <p role="status" className="mt-0 mb-4 text-[14px]">Hasło zmienione. Możesz się zalogować.</p>
          <Przycisk className={PRZYCISK_GLOWNY} onClick={poResecie}>
            Przejdź do logowania
          </Przycisk>
        </>
      ) : (
        <form onSubmit={wyslij}>
          <label htmlFor="konto-reset-nowe" className={ETYKIETA}>
            Nowe hasło
          </label>
          <input
            id="konto-reset-nowe"
            type="password"
            value={nowe}
            onChange={(e) => setNowe(e.target.value)}
            required
            className={POLE}
          />
          <Blad tekst={blad} />
          <Przycisk type="submit" className={PRZYCISK_GLOWNY} disabled={zajety}>
            Ustaw nowe hasło
          </Przycisk>
          <div className="mt-3 text-center text-[13px]">
            <button type="button" className={LINK} onClick={poResecie}>
              Wróć do logowania
            </button>
          </div>
        </form>
      )}
    </EkranGoscia>
  );
}

export function Konto({
  onZalogowano,
  tokenResetu = null,
  poResecie = () => {},
  komunikaty,
}: {
  onZalogowano: () => void;
  tokenResetu?: string | null;
  poResecie?: () => void;
  komunikaty?: ReactNode;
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
      <EkranGoscia komunikaty={komunikaty}>
        <h2 className={NAGLOWEK}>Nie pamiętam hasła</h2>
        <form onSubmit={poprosOReset}>
          <label htmlFor="konto-reset-email" className={ETYKIETA}>
            Adres e-mail
          </label>
          <input
            id="konto-reset-email"
            type="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            required
            className={POLE}
          />
          <Blad tekst={blad} />
          {komunikatResetu && <p role="status" className="mt-0 mb-4 text-[14px]">{komunikatResetu}</p>}
          <Przycisk type="submit" className={PRZYCISK_GLOWNY} disabled={wysylam}>
            Wyślij link
          </Przycisk>
          <div className="mt-3 text-center text-[13px]">
            <button
              type="button"
              className={LINK}
              onClick={() => {
                setProsbaResetu(false);
                setBlad(null);
                setKomunikatResetu(null);
              }}
            >
              Wróć do logowania
            </button>
          </div>
        </form>
      </EkranGoscia>
    );
  }

  const przelaczTryb = (
    <button
      type="button"
      className={LINK}
      onClick={() => {
        setRejestracja(!rejestracja);
        setBlad(null);
      }}
    >
      {rejestracja ? "Mam już konto" : "Załóż konto"}
    </button>
  );

  return (
    <EkranGoscia
      komunikaty={komunikaty}
      // Ta sama struktura w obu trybach: React nie montuje przycisku od nowa i fokus zostaje.
      pod={<>{!rejestracja && "Nie masz konta? "}{przelaczTryb}</>}
    >
      <h2 className={rejestracja ? NAGLOWEK : "sr-only"}>{rejestracja ? "Rejestracja" : "Logowanie"}</h2>
      {/* Siatka: "Nie pamiętam hasła" to jeden element, na komputerze przy etykiecie, na telefonie na koncu. */}
      <div className="grid grid-cols-[minmax(0,1fr)_auto]">
        <form onSubmit={wyslij} className="contents">
          <label htmlFor="konto-email" className={cn(ETYKIETA, "col-span-2")}>
            Adres e-mail
          </label>
          <input
            id="konto-email"
            type="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            required
            className={cn(POLE, "col-span-2")}
          />
          <label htmlFor="konto-haslo" className={ETYKIETA}>
            Hasło
          </label>
          <input
            id="konto-haslo"
            type="password"
            value={haslo}
            onChange={(e) => setHaslo(e.target.value)}
            required
            className={cn(POLE, "col-span-2", !rejestracja && "mb-5 max-md:mb-[18px]")}
          />
          {rejestracja && (
            <>
              <label htmlFor="konto-zespol" className={cn(ETYKIETA, "col-span-2")}>
                Nazwa zespołu
              </label>
              <input
                id="konto-zespol"
                type="text"
                value={zespol}
                onChange={(e) => setZespol(e.target.value)}
                className={cn(POLE, "col-span-2 mb-5")}
              />
            </>
          )}
          <div className="col-span-2">
            <Blad tekst={blad} />
            <Przycisk type="submit" className={PRZYCISK_GLOWNY} disabled={wysylam}>
              {rejestracja ? "Zarejestruj" : "Zaloguj się"}
            </Przycisk>
          </div>
        </form>
        {googleDostepny && !rejestracja && (
          <div className="col-span-2 mt-[18px] text-center max-md:mt-4">
            <div className="mb-[18px] max-md:mb-4 flex items-center gap-3 text-[12px] text-muted max-md:text-[13px]">
              <span className="h-px flex-1 bg-line" />
              albo
              <span className="h-px flex-1 bg-line" />
            </div>
            {/* Zwykly link: logowanie to nawigacja przegladarki, nie fetch. */}
            <a
              href="/api/auth/google/start"
              className="box-border flex w-full items-center justify-center gap-[9px] rounded-control border border-solid border-control-line bg-panel px-5 py-[11px] text-[14px] font-medium text-ink no-underline hover:text-ink max-md:min-h-[50px] max-md:rounded-[8px] max-md:text-[15px]"
            >
              <span aria-hidden="true" className="font-mono text-muted max-md:hidden">G</span>
              Zaloguj przez Google
            </a>
            <p className="mt-[11px] mb-0 text-[12px] leading-normal text-muted max-md:hidden">
              Ten przycisk widać tylko wtedy, gdy instancja ma skonfigurowaną aplikację OAuth. Logowanie hasłem działa zawsze.
            </p>
          </div>
        )}
        {/* Ostatni w DOM: Tab z e-maila idzie do hasla. Na komputerze wraca do wiersza etykiety. */}
        {resetDostepny && !rejestracja && (
          <button
            type="button"
            className={cn(LINK, "mb-1.5 self-end text-[12px] md:col-start-2 md:row-start-3 max-md:col-span-2 max-md:mt-2 max-md:mb-0 max-md:text-[14px]")}
            onClick={() => {
              setProsbaResetu(true);
              setBlad(null);
            }}
          >
            Nie pamiętam hasła
          </button>
        )}
      </div>
    </EkranGoscia>
  );
}

export function PanelKonta({ email, maHaslo, poUstawieniuHasla }: { email: string; maHaslo: boolean; poUstawieniuHasla: () => void }) {
  const [stare, setStare] = useState("");
  const [nowe, setNowe] = useState("");
  const [blad, setBlad] = useState<string | null>(null);
  const [sukces, setSukces] = useState<string | null>(null);
  const [zajety, setZajety] = useState(false);
  const [bladWylogowania, setBladWylogowania] = useState<string | null>(null);

  async function wyloguj(url: string) {
    setBladWylogowania(null);
    try {
      const r = await fetchZSesja(url, { method: "POST" });
      // 401 wywolalo juz powrot do logowania; sukces to 204.
      if (r.status === 204) sesjaWygasla();
      else if (r.status !== 401) setBladWylogowania(await komunikatBledu(r));
    } catch {
      setBladWylogowania(KOMUNIKAT_SIEC);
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
    <aside className="flex max-w-[720px] flex-col gap-4 text-[14px]">
      <div className={KARTA}>
        <p className="mt-0 mb-4 text-muted">{email}</p>
        <div className="flex flex-wrap gap-2.5">
          <Przycisk wariant="drugorzedny" onClick={() => void wyloguj("/api/konto/wyloguj")}>
            Wyloguj
          </Przycisk>
          <Przycisk wariant="drugorzedny" onClick={() => void wyloguj("/api/konto/wyloguj-wszedzie")}>
            Wyloguj ze wszystkich urządzeń
          </Przycisk>
        </div>
        {bladWylogowania && (
          <p role="alert" className="mt-4 mb-0 text-fail">
            {bladWylogowania}
          </p>
        )}
      </div>
      <div className={KARTA}>
        <form onSubmit={zmienHaslo} className="max-w-[360px]">
          {maHaslo && (
            <>
              <label htmlFor="konto-stare" className={ETYKIETA}>
                Obecne hasło
              </label>
              <input
                id="konto-stare"
                type="password"
                value={stare}
                onChange={(e) => setStare(e.target.value)}
                required
                className={POLE}
              />
            </>
          )}
          <label htmlFor="konto-nowe" className={ETYKIETA}>
            Nowe hasło
          </label>
          <input
            id="konto-nowe"
            type="password"
            value={nowe}
            onChange={(e) => setNowe(e.target.value)}
            required
            className={POLE}
          />
          <Przycisk type="submit" className="max-md:w-full" disabled={zajety}>
            {maHaslo ? "Zmień hasło" : "Ustaw hasło"}
          </Przycisk>
        </form>
        {blad && (
          <p role="alert" className="mt-4 mb-0 text-fail">
            {blad}
          </p>
        )}
        {sukces && (
          <p role="status" className="mt-4 mb-0 text-muted">
            {sukces}
          </p>
        )}
      </div>
    </aside>
  );
}
