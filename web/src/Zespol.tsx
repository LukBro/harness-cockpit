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

const KOMUNIKAT_SIEC = "Brak połączenia z kokpitem.";
const KOMUNIKAT_OGOLNY = "Nie udało się. Spróbuj ponownie.";
const stylBlad: CSSProperties = { color: "var(--fail)" };
const stylSzary: CSSProperties = { color: "var(--muted)" };

const NAZWY_ROL: Record<RolaNazwa, string> = {
  owner: "właściciel",
  admin: "administrator",
  member: "członek",
  viewer: "obserwator",
};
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
    <section aria-label="Zespół">
      <h2 style={{ fontSize: 16 }}>Zespół</h2>
      {blad && (
        <p role="alert" style={stylBlad}>
          {blad}
        </p>
      )}
      {czlonkowie === null && !bladPobrania && <p style={stylSzary}>Ładowanie…</p>}
      {bladPobrania && (
        <p role="alert" style={stylBlad}>
          Nie udało się pobrać danych zespołu.
        </p>
      )}
      {czlonkowie?.length === 0 && <p style={stylSzary}>Brak członków.</p>}
      {czlonkowie !== null && czlonkowie.length > 0 && (
        <table style={{ borderCollapse: "collapse", width: "100%", textAlign: "left" }}>
          <thead>
            <tr>
              <th>Osoba</th>
              <th>Rola</th>
              <th>Dołączył</th>
              <th>Akcje</th>
            </tr>
          </thead>
          <tbody>
            {czlonkowie.map((c) => (
              <tr key={c.user_id}>
                <td>{c.email}</td>
                <td>
                  {moze(c.rola) ? (
                    <select aria-label={`Rola: ${c.email}`} value={c.rola} disabled={zajety} onChange={(e) => zmienRole(c, e.target.value as RolaNazwa)}>
                      {roleDoZmiany(c.rola).map((r) => (
                        <option key={r} value={r}>
                          {NAZWY_ROL[r]}
                        </option>
                      ))}
                    </select>
                  ) : (
                    NAZWY_ROL[c.rola]
                  )}
                </td>
                <td>{new Date(c.dolaczyl_at).toLocaleDateString("pl-PL")}</td>
                <td>
                  {c.email === email ? (
                    <button type="button" onClick={opusc} disabled={zajety}>
                      Opuść zespół
                    </button>
                  ) : (
                    <>
                      {moze(c.rola) && (
                        <button type="button" onClick={() => usun(c)} disabled={zajety}>
                          Usuń
                        </button>
                      )}{" "}
                      {wlasciciel && (
                        <button type="button" onClick={() => przekaz(c)} disabled={zajety}>
                          Przekaż własność
                        </button>
                      )}
                    </>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {zarzadza && (
        <>
          <h3 style={{ fontSize: 14 }}>Zaproś do zespołu</h3>
          <p style={stylSzary}>Link jest jednorazowy i wygasa po 7 dniach.</p>
          <form aria-label="Zaproś do zespołu" onSubmit={zapros}>
            <label>
              E-mail <input type="email" value={adresat} onChange={(e) => setAdresat(e.target.value)} required maxLength={320} />
            </label>{" "}
            <label>
              Rola{" "}
              <select value={nowaRola} onChange={(e) => setNowaRola(e.target.value as RolaNazwa)}>
                {roleDoZaproszenia.map((r) => (
                  <option key={r} value={r}>
                    {NAZWY_ROL[r]}
                  </option>
                ))}
              </select>
            </label>{" "}
            <button type="submit" disabled={zajety}>
              Zaproś
            </button>
          </form>
          {wystawione && link && (
            <div>
              <p role="status">
                {wystawione.wyslano
                  ? "Wysłaliśmy zaproszenie e-mailem. Możesz też przekazać link."
                  : "E-mail nie został wysłany. Skopiuj link i przekaż go zaproszonej osobie."}
              </p>
              <label>
                Link zaproszenia <input readOnly value={link} size={60} />
              </label>{" "}
              <button type="button" onClick={() => void kopiuj(link)}>
                Kopiuj
              </button>{" "}
              <button type="button" onClick={() => setWystawione(null)}>
                Zamknij
              </button>
              {kopia && <p role="status">{kopia}</p>}
            </div>
          )}
          <h3 style={{ fontSize: 14 }}>Oczekujące</h3>
          {zaproszenia === null && !bladPobrania && <p style={stylSzary}>Ładowanie…</p>}
          {zaproszenia?.length === 0 && <p style={stylSzary}>Brak oczekujących zaproszeń.</p>}
          <ul aria-label="Oczekujące zaproszenia">
            {zaproszenia?.map((z) => (
              <li key={z.id}>
                <strong>{z.email}</strong> <span>{NAZWY_ROL[z.rola]}</span>
                <span style={stylSzary}>
                  {" "}
                  · {new Date(z.wygasa_at).getTime() <= Date.now() ? "wygasło" : "wygasa"}: {new Date(z.wygasa_at).toLocaleString("pl-PL")}
                </span>{" "}
                {moze(z.rola) && (
                  <>
                    <button type="button" onClick={() => ponow(z)} disabled={zajety}>
                      Wyślij ponownie
                    </button>{" "}
                    <button type="button" onClick={() => odwolaj(z)} disabled={zajety}>
                      Odwołaj
                    </button>
                  </>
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
