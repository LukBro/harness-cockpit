// Zespol w Ustawieniach (czlonkowie, zaproszenia) i przyjecie zaproszenia z linku (HAR-217).
import { useEffect, useState, type CSSProperties, type FormEvent } from "react";
import type {
  CzlonekZespolu,
  PrzyjmijZaproszenieIn,
  RolaNazwa,
  ZaproszenieIn,
  ZaproszenieOczekujace,
  ZaproszenieWystawione,
} from "./api";
import { fetchZSesja, przeladujPoZgodzie } from "./Konto";
import { pobierzTokenZespolow } from "./powloka/PrzelacznikZespolu";
import { cn, Przycisk } from "./ui/Przycisk";

const KOMUNIKAT_SIEC = "Brak połączenia z kokpitem.";
const KOMUNIKAT_OGOLNY = "Nie udało się. Spróbuj ponownie.";
const stylBlad: CSSProperties = { color: "var(--fail)" };
const stylSzary: CSSProperties = { color: "var(--muted)" };

// Ramka, nie tylko napis: akcje usuwajace maja sie odrozniac od reszty.
export const stylGrozny: CSSProperties = { color: "var(--fail)", borderColor: "var(--fail-line)" };

// Wspolne dla sekcji Ustawien: naglowek nad biala karta i pole z etykieta nad nim na telefonie.
export const SEKCJA = "mb-6 text-[13px]";
export const KARTA = "mb-6 rounded-card border border-solid border-line bg-panel p-4 text-[13px] md:px-[18px] *:first:mt-0 *:last:mb-0";
// Pozycja listy: na telefonie przyciski pod tekstem, na desktopie po prawej.
export const POZYCJA_LISTY =
  "flex flex-col gap-2 border-0 border-b border-solid border-line py-2.5 last:border-b-0 md:flex-row md:items-center md:justify-between md:gap-4";
// Male przyciski przy pozycjach na desktopie (plansza 1360: 28 px). Z rodzica: wlasna klasa zabralaby styl bazowy.
const MALE_PRZYCISKI = "md:[&_button]:px-3 md:[&_button]:py-1.5 md:[&_button]:text-[12px]";
export const AKCJE_POZYCJI = cn("flex flex-wrap gap-2 max-md:gap-2.5 max-md:*:flex-1 md:shrink-0 md:justify-end", MALE_PRZYCISKI);
export const POLE = "flex flex-col gap-1.5 md:flex-row md:items-center md:gap-2 max-md:text-[14px] max-md:font-medium";
export const FORMULARZ = "flex flex-col gap-3 md:flex-row md:flex-wrap md:items-center";

export function Naglowek({ tytul, zdanie }: { tytul: string; zdanie: string }) {
  return (
    <>
      <h2 className="m-0 text-[16px] font-semibold">{tytul}</h2>
      <p className="mt-1 mb-3.5 text-muted">{zdanie}</p>
    </>
  );
}

const NAZWY_ROL: Record<RolaNazwa, string> = {
  owner: "właściciel",
  admin: "administrator",
  member: "członek",
  viewer: "obserwator",
};
const WIERSZ =
  "border-0 border-b border-solid border-line max-md:flex max-md:flex-wrap max-md:items-center max-md:gap-2.5 max-md:px-4 max-md:py-3";
const KOMORKA = "md:px-0 md:py-3 md:first:pl-4 md:last:pr-4 max-md:p-0";
const NAGLOWEK_KOLUMNY = "bg-table-head text-[12px] font-semibold lowercase text-muted md:py-2.5";
const ZNACZNIK = "inline-block whitespace-nowrap rounded-chip max-md:rounded-[5px] bg-info-bg px-2 py-[3px] text-[12px] font-medium text-(--link-hover)";

const DOBA_MS = 24 * 60 * 60 * 1000;
// Dni kalendarzowe od dzisiaj; round, bo doba przy zmianie czasu nie ma 24 h.
function zaIleDni(iso: string): number {
  return Math.round((new Date(iso).setHours(0, 0, 0, 0) - new Date().setHours(0, 0, 0, 0)) / DOBA_MS);
}

function dataDolaczenia(iso: string): string {
  const dni = zaIleDni(iso);
  if (dni === 0) return "dzisiaj";
  if (dni === -1) return "wczoraj";
  const d = new Date(iso);
  const rok = d.getFullYear() === new Date().getFullYear() ? undefined : "numeric";
  return d.toLocaleDateString("pl-PL", { day: "numeric", month: "long", year: rok });
}

function wygasniecie(iso: string): string {
  if (new Date(iso).getTime() <= Date.now()) return "wygasło";
  const dni = zaIleDni(iso);
  if (dni === 0) return "wygasa dzisiaj";
  return dni === 1 ? "wygasa jutro" : `wygasa za ${dni} dni`;
}
// Administrator rusza tylko role ponizej swojej; wlasciciela nie zaprasza nikt.
const PONIZEJ_ADMINA: RolaNazwa[] = ["member", "viewer"];

export async function detail(r: Response): Promise<string> {
  try {
    const d = (await r.json()).detail;
    if (typeof d === "string" && d) return d;
  } catch {
    // brak ciala JSON: komunikat ogolny
  }
  return KOMUNIKAT_OGOLNY;
}

function json(method: string, body: object): RequestInit {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
}

async function pobierz<T>(url: string): Promise<T> {
  const r = await fetchZSesja(url);
  if (!r.ok) throw new Error(String(r.status));
  return r.json();
}

export function SekcjaZespolu({ rola, email, moznaPorzucic }: { rola: string; email: string; moznaPorzucic: () => boolean }) {
  const [czlonkowie, setCzlonkowie] = useState<CzlonekZespolu[] | null>(null);
  const [zaproszenia, setZaproszenia] = useState<ZaproszenieOczekujace[] | null>(null);
  const [bladPobrania, setBladPobrania] = useState(false);
  const [blad, setBlad] = useState<string | null>(null);
  const [zajety, setZajety] = useState(false);
  const [wersja, setWersja] = useState(0);
  const [adresat, setAdresat] = useState("");
  const [nowaRola, setNowaRola] = useState<RolaNazwa>("member");
  const [wystawione, setWystawione] = useState<ZaproszenieWystawione | null>(null);
  const [kopia, setKopia] = useState<string | null>(null);

  const wlasciciel = rola === "owner";
  const zarzadza = wlasciciel || rola === "admin";
  const moze = (cel: RolaNazwa) => wlasciciel || (rola === "admin" && PONIZEJ_ADMINA.includes(cel));
  const roleDoZaproszenia: RolaNazwa[] = wlasciciel ? ["admin", ...PONIZEJ_ADMINA] : PONIZEJ_ADMINA;
  // Wlasnosc daje tylko "Przekaz wlasnosc"; "owner" w liscie jedynie tam, gdzie juz jest.
  const roleDoZmiany = (obecna: RolaNazwa): RolaNazwa[] => (obecna === "owner" ? ["owner", ...roleDoZaproszenia] : roleDoZaproszenia);
  const link = wystawione && new URL(wystawione.link, window.location.origin).href;

  useEffect(() => {
    let anulowano = false;
    Promise.all([
      pobierz<CzlonekZespolu[]>("/api/zespol/czlonkowie"),
      zarzadza ? pobierz<ZaproszenieOczekujace[]>("/api/zespol/zaproszenia") : null,
    ]).then(
      ([c, z]) => {
        if (anulowano) return;
        setCzlonkowie(c);
        setZaproszenia(z);
        setBladPobrania(false);
      },
      () => {
        if (!anulowano) setBladPobrania(true);
      },
    );
    return () => {
      anulowano = true;
    };
  }, [wersja, zarzadza]);

  async function zmien(url: string, init: RequestInit, poSukcesie?: (r: Response) => Promise<void> | void) {
    setZajety(true);
    setBlad(null);
    try {
      const r = await fetchZSesja(url, init);
      if (r.ok) await poSukcesie?.(r);
      else if (r.status !== 401) setBlad(await detail(r));
      // Takze po odmowie: lista mogla sie zmienic pod nami. Po opuszczeniu juz jej nie pytamy (403).
      if (!(r.ok && url === "/api/zespol/opusc")) setWersja((w) => w + 1);
    } catch {
      setBlad(KOMUNIKAT_SIEC);
    } finally {
      setZajety(false);
    }
  }

  function zmienRole(c: CzlonekZespolu, cel: RolaNazwa) {
    const ja = c.email === email;
    if (ja && !window.confirm(`Zmienić swoją rolę na „${NAZWY_ROL[cel]}”? Sam jej nie przywrócisz.`)) return;
    // Przed zadaniem: po sukcesie przeladowanie, a operacji nie da sie cofnac.
    if (ja && !moznaPorzucic()) return;
    if (!ja && c.rola === "owner" && !window.confirm(`Odebrać własność osobie ${c.email}?`)) return;
    // Zmiana wlasnej roli: przeladowanie, bo reszta aplikacji trzyma stara.
    void zmien(`/api/zespol/czlonkowie/${encodeURIComponent(c.user_id)}`, json("PATCH", { rola: cel }), ja ? () => przeladujPoZgodzie() : undefined);
  }

  function usun(c: CzlonekZespolu) {
    if (!window.confirm(`Usunąć ${c.email} z zespołu? Tej operacji nie można cofnąć.`)) return;
    void zmien(`/api/zespol/czlonkowie/${encodeURIComponent(c.user_id)}`, { method: "DELETE" });
  }

  function opusc() {
    if (!window.confirm("Opuścić zespół? Wrócisz tylko z nowym zaproszeniem.")) return;
    if (!moznaPorzucic()) return;
    // Po przeladowaniu "ja" daje 403 i App przelacza na inny zespol.
    void zmien("/api/zespol/opusc", { method: "POST" }, () => przeladujPoZgodzie("/"));
  }

  function przekaz(c: CzlonekZespolu) {
    if (!window.confirm(`Przekazać własność zespołu osobie ${c.email}? Zostaniesz administratorem i sam tego nie cofniesz.`)) return;
    if (!moznaPorzucic()) return;
    void zmien("/api/zespol/wlasnosc", json("POST", { user_id: c.user_id }), () => przeladujPoZgodzie());
  }

  async function pokazLink(r: Response) {
    setWystawione((await r.json()) as ZaproszenieWystawione);
    setKopia(null);
  }

  function zapros(e: FormEvent) {
    e.preventDefault();
    setWystawione(null);
    const body: ZaproszenieIn = { email: adresat, rola: nowaRola };
    void zmien("/api/zespol/zaproszenia", json("POST", body), async (r) => {
      await pokazLink(r);
      setAdresat("");
    });
  }

  function ponow(z: ZaproszenieOczekujace) {
    setWystawione(null);
    void zmien(`/api/zespol/zaproszenia/${encodeURIComponent(z.id)}/ponow`, { method: "POST" }, pokazLink);
  }

  function odwolaj(z: ZaproszenieOczekujace) {
    if (!window.confirm(`Odwołać zaproszenie dla ${z.email}?`)) return;
    setWystawione(null);
    void zmien(`/api/zespol/zaproszenia/${encodeURIComponent(z.id)}`, { method: "DELETE" });
  }

  async function kopiuj(wartosc: string) {
    try {
      // poza https i localhost navigator.clipboard nie istnieje: tez trafia do catch
      await navigator.clipboard.writeText(wartosc);
      setKopia("Skopiowano.");
    } catch {
      setKopia("Nie można skopiować automatycznie. Zaznacz link i skopiuj go ręcznie.");
    }
  }

  return (
    <section aria-label="Zespół" className={SEKCJA}>
      {/* Telefon: tytul daje zakladka, plansza nie ma tu naglowka; zostaje dla czytnika. */}
      <div className="max-md:sr-only">
        <h2 className="m-0 text-[20px] font-semibold">Członkowie zespołu</h2>
        <p className="mt-1 mb-[18px] text-muted">
          Definicje workflow i skilli są współdzielone przez repozytorium. Runner, ścieżki i tokeny integracji pozostają osobiste.
        </p>
      </div>
      {blad && (
        <p role="alert" style={stylBlad}>
          {blad}
        </p>
      )}
      <div className="mb-3.5 overflow-hidden rounded-[12px] border border-solid border-line bg-panel md:rounded-card">
        {czlonkowie === null && !bladPobrania && <p className="px-4" style={stylSzary}>Ładowanie…</p>}
        {bladPobrania && (
          <p role="alert" className="px-4" style={stylBlad}>
            Nie udało się pobrać danych zespołu.
          </p>
        )}
        {czlonkowie?.length === 0 && <p className="px-4" style={stylSzary}>Brak członków.</p>}
        {czlonkowie !== null && czlonkowie.length > 0 && (
          // Na telefonie wiersz staje sie kafelkiem; `display` gubi semantyke tabeli, stad jawne role.
          <table role="table" className="w-full border-collapse text-left max-md:block">
            <thead role="rowgroup" className="max-md:sr-only">
              <tr role="row" className={WIERSZ}>
                <th role="columnheader" className={cn(KOMORKA, NAGLOWEK_KOLUMNY, "md:w-[260px]")}>Osoba</th>
                <th role="columnheader" className={cn(KOMORKA, NAGLOWEK_KOLUMNY, "md:w-[150px]")}>Rola</th>
                <th role="columnheader" className={cn(KOMORKA, NAGLOWEK_KOLUMNY)}>Dołączył</th>
                <th role="columnheader" className={cn(KOMORKA, NAGLOWEK_KOLUMNY)}>
                  <span className="sr-only">Akcje</span>
                </th>
              </tr>
            </thead>
            <tbody role="rowgroup" className="max-md:block">
              {czlonkowie.map((c) => {
                const ja = c.email === email;
                const edytowalna = moze(c.rola);
                return (
                  <tr role="row" key={c.user_id} className={`${WIERSZ} last:border-b-0`}>
                    <td role="cell" className={cn(KOMORKA, "max-md:min-w-0 max-md:text-[15px] font-medium [overflow-wrap:anywhere]", edytowalna ? "max-md:basis-full" : "max-md:flex-1", ja && edytowalna && "max-md:flex max-md:flex-wrap max-md:items-center max-md:gap-x-2")}>
                      {c.email}
                      {ja && edytowalna && <span className={cn(ZNACZNIK, "md:hidden")}>to Ty</span>}
                    </td>
                    <td role="cell" className={cn(KOMORKA, edytowalna && "max-md:min-w-0 max-md:flex-1")}>
                      {edytowalna ? (
                        <select className="max-md:min-h-11 max-md:w-full max-md:text-[14px] md:h-[26px] md:py-0 md:text-[12px]" aria-label={`Rola: ${c.email}`} value={c.rola} disabled={zajety} onChange={(e) => zmienRole(c, e.target.value as RolaNazwa)}>
                          {roleDoZmiany(c.rola).map((r) => (
                            <option key={r} value={r}>
                              {NAZWY_ROL[r]}
                            </option>
                          ))}
                        </select>
                      ) : (
                        <span className={ZNACZNIK}>
                          {NAZWY_ROL[c.rola]}
                          {ja && <span className="md:hidden">, to Ty</span>}
                        </span>
                      )}
                    </td>
                    <td role="cell" className={cn(KOMORKA, "text-muted max-md:hidden")}>{dataDolaczenia(c.dolaczyl_at)}</td>
                    {/* Telefon: `contents`, zeby "Usun" stanal obok listy rol. */}
                    <td role="cell" className={cn(KOMORKA, "max-md:contents")}>
                      <div className={cn("flex flex-wrap items-center gap-2 max-md:contents md:justify-end md:[&>button]:min-w-[90px]", MALE_PRZYCISKI)}>
                        {ja ? (
                          <>
                            <span className={cn("md:contents", !edytowalna && "max-md:basis-full max-md:*:w-full")}>
                              <button type="button" onClick={opusc} disabled={zajety}>
                                Opuść zespół
                              </button>
                            </span>
                            <span className="text-[12px] text-skipped max-md:hidden">to Ty</span>
                          </>
                        ) : (
                          <>
                            {edytowalna && (
                              <button type="button" onClick={() => usun(c)} disabled={zajety} style={stylGrozny}>
                                Usuń
                              </button>
                            )}
                            {wlasciciel && (
                              <span className="max-md:basis-full max-md:*:w-full md:contents">
                                <button type="button" onClick={() => przekaz(c)} disabled={zajety}>
                                  Przekaż własność
                                </button>
                              </span>
                            )}
                          </>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </div>
      {zarzadza && (
        <>
          {/* Karta tylko na telefonie: plansza 1360 ma formularz wprost na tle. */}
          <div className="mt-6 mb-[22px] max-md:mt-0 max-md:mb-3.5 max-md:rounded-[12px] max-md:border max-md:border-solid max-md:border-line max-md:bg-panel max-md:p-4">
            <h3 className="m-0 text-[15px] font-semibold md:text-[16px]">Zaproś do zespołu</h3>
            <p className="mt-1 mb-3.5 text-muted">Link jest jednorazowy i wygasa po 7 dniach. Przyjmie go wyłącznie konto o tym adresie.</p>
            <form aria-label="Zaproś do zespołu" onSubmit={zapros} className={cn(FORMULARZ, "md:gap-2.5 md:[&_:is(input,select,button)]:h-[39px] md:[&_button]:py-0")}>
              <label className={`${POLE} md:flex-1`}>
                <span className="md:sr-only">Adres e-mail</span>
                <input className="min-w-0 md:flex-1" type="email" placeholder="adres e-mail" value={adresat} onChange={(e) => setAdresat(e.target.value)} required maxLength={320} />
              </label>
              <label className={POLE}>
                <span className="md:sr-only">Rola</span>
                <select value={nowaRola} onChange={(e) => setNowaRola(e.target.value as RolaNazwa)}>
                  {roleDoZaproszenia.map((r) => (
                    <option key={r} value={r}>
                      {NAZWY_ROL[r]}
                    </option>
                  ))}
                </select>
              </label>
              <Przycisk type="submit" className="max-md:mt-0.5 max-md:w-full" disabled={zajety}>
                Zaproś
              </Przycisk>
            </form>
            {wystawione && link && (
              <div>
                <p role="status">
                  {wystawione.wyslano
                    ? "Wysłaliśmy zaproszenie e-mailem. Możesz też przekazać link."
                    : "E-mail nie został wysłany. Skopiuj link i przekaż go zaproszonej osobie."}
                </p>
                <div className={FORMULARZ}>
                  <label className={`${POLE} md:flex-1`}>
                    Link zaproszenia <input className="min-w-0 md:flex-1" readOnly value={link} />
                  </label>
                  <button type="button" onClick={() => void kopiuj(link)}>
                    Kopiuj
                  </button>
                  <button type="button" onClick={() => setWystawione(null)}>
                    Zamknij
                  </button>
                </div>
                {kopia && <p role="status">{kopia}</p>}
              </div>
            )}
          </div>
          <h3 className="mt-0 mb-2.5 text-[13px] font-semibold uppercase text-muted max-md:sr-only">Oczekujące</h3>
          {zaproszenia === null && !bladPobrania && <p style={stylSzary}>Ładowanie…</p>}
          {zaproszenia?.length === 0 && <p style={stylSzary}>Brak oczekujących zaproszeń.</p>}
          <ul aria-label="Oczekujące zaproszenia" className="m-0 flex list-none flex-col gap-2.5 p-0">
            {zaproszenia?.map((z) => (
              <li key={z.id} className="flex flex-col gap-2.5 rounded-[12px] border border-solid border-line bg-panel p-4 md:flex-row md:items-center md:rounded-card md:py-3">
                <div className="min-w-0 [overflow-wrap:anywhere] md:flex md:flex-1 md:items-center">
                  <span className="block text-[15px] font-medium md:box-border md:w-[260px] md:pr-3 md:text-[13px] md:font-normal">{z.email}</span>
                  <span className="text-muted md:w-[150px]">{NAZWY_ROL[z.rola]}</span>
                  <span className="text-muted md:hidden"> · </span>
                  <span className="text-wait" title={new Date(z.wygasa_at).toLocaleString("pl-PL")}>
                    <span className="md:hidden">zaproszenie </span>
                    {wygasniecie(z.wygasa_at)}
                  </span>
                </div>
                {moze(z.rola) && (
                  <div className={cn(AKCJE_POZYCJI, "max-md:[&>button:first-child]:flex-[1.3] max-md:[&>button:first-child]:px-2 max-md:[&>button:last-child]:px-4")}>
                    <button type="button" onClick={() => ponow(z)} disabled={zajety}>
                      Wyślij ponownie
                    </button>
                    <button type="button" onClick={() => odwolaj(z)} disabled={zajety} style={stylGrozny}>
                      Odwołaj
                    </button>
                  </div>
                )}
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}

// Token z fragmentu #zaproszenie=. Zostaje w adresie do konca przyjecia: przetrwa logowanie i przeladowanie.
export function zaproszenieZAdresu(): string | null {
  return /^#zaproszenie=([A-Za-z0-9_-]+)$/.exec(window.location.hash)?.[1] ?? null;
}

// Przycisk, nie efekt: podwojny efekt StrictMode zuzylby token i pokazal falszywe 404.
export function PrzyjecieZaproszenia({ token, inneKonto }: { token: string; inneKonto: () => void }) {
  const [blad, setBlad] = useState<string | null>(null);
  const [zajety, setZajety] = useState(false);
  // Pelne przeladowanie bez fragmentu: nowy aktywny zespol i czyste dane.
  const doKokpitu = () => window.location.assign("/");

  async function przyjmij() {
    setZajety(true);
    setBlad(null);
    try {
      // Takze bez czlonkostwa w zadnym zespole, gdy "ja" nie da tokenu CSRF.
      await pobierzTokenZespolow();
      const body: PrzyjmijZaproszenieIn = { token };
      const r = await fetchZSesja("/api/zaproszenia/przyjmij", json("POST", body));
      if (r.ok) return doKokpitu();
      if (r.status !== 401) setBlad(await detail(r));
    } catch {
      setBlad(KOMUNIKAT_SIEC);
    }
    setZajety(false);
  }

  // Do logowania tylko po potwierdzonym wylogowaniu: inaczej sesja zostalaby aktywna.
  async function naInneKonto() {
    setZajety(true);
    setBlad(null);
    try {
      await pobierzTokenZespolow();
      const r = await fetchZSesja("/api/konto/wyloguj", { method: "POST" });
      if (r.status === 204) return inneKonto();
      // 401 wywolalo juz powrot do logowania.
      if (r.status !== 401) setBlad(await detail(r));
    } catch {
      setBlad(KOMUNIKAT_SIEC);
    }
    setZajety(false);
  }

  return (
    <main style={{ fontFamily: "system-ui", maxWidth: 360, margin: "40px auto" }}>
      <h1 style={{ fontSize: 20 }}>Harness Cockpit</h1>
      <h2 style={{ fontSize: 16 }}>Zaproszenie do zespołu</h2>
      {blad && (
        <p role="alert" style={stylBlad}>
          {blad}
        </p>
      )}
      <button type="button" onClick={() => void przyjmij()} disabled={zajety}>
        Przyjmij zaproszenie
      </button>{" "}
      <button type="button" onClick={doKokpitu}>
        Pomiń
      </button>{" "}
      <button type="button" onClick={() => void naInneKonto()} disabled={zajety}>
        Zaloguj na inne konto
      </button>
    </main>
  );
}
