import { useEffect, useState, type CSSProperties } from "react";
import type { PocztaTestowaWyslana, UstawieniaPoczty } from "./api";
import { fetchZSesja } from "./Konto";

const KOMUNIKAT_SIEC = "Brak połączenia z kokpitem.";
const KOMUNIKAT_OGOLNY = "Nie udało się. Spróbuj ponownie.";
const stylBlad: CSSProperties = { color: "#A5201A" };
const stylSzary: CSSProperties = { color: "#58616D" };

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

// Kolejne sekcje ustawien (HAR-127) dochodza obok SekcjaPoczty.
export function Ustawienia({ rola }: { rola: string }) {
  return (
    <div style={{ fontFamily: "system-ui", maxWidth: 720, margin: "40px auto" }}>
      <SekcjaPoczty rola={rola} />
    </div>
  );
}
