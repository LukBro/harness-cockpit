// Aktywny zespol sesji: przelacznik w belce i przelaczenie, gdy sesja stracila czlonkostwo (HAR-217).
import { useEffect, useState } from "react";
import type { TokenCsrf, ZespolUzytkownika } from "../api";
import { fetchZSesja, przeladujPoZgodzie, ustawToken } from "../Konto";

// Bez czlonkostwa /api/konto/ja daje 403, wiec token CSRF bierzemy stad.
export async function pobierzTokenZespolow(): Promise<void> {
  // fetchZSesja: wygasla sesja (401) wraca do logowania, nie do "brak polaczenia".
  const r = await fetchZSesja("/api/zespoly/token");
  if (!r.ok) throw new Error(`token: ${r.status}`);
  ustawToken(((await r.json()) as TokenCsrf).csrf);
}

async function pobierzZespoly(): Promise<ZespolUzytkownika[]> {
  const r = await fetchZSesja("/api/zespoly");
  if (!r.ok) throw new Error(`zespoly: ${r.status}`);
  return r.json();
}

// Pelne przeladowanie: zadne dane ani ?run= poprzedniego zespolu nie zostaja.
// `cel` inny niz "/" tylko dla linku z listu, ktorego run nalezy do zespolu docelowego.
async function przelacz(zespolId: string, cel = "/"): Promise<void> {
  const r = await fetchZSesja("/api/zespoly/aktywny", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ zespol_id: zespolId }),
  });
  if (!r.ok) throw new Error(`aktywny: ${r.status}`);
  przeladujPoZgodzie(cel);
}

// Wspolna obietnica (jak odswiezanie w Konto): dwa przebiegi uniewaznialyby sobie token CSRF.
let przejscie: Promise<boolean> | null = null;

// false = konto nie ma zadnego zespolu; true = przelaczono i strona sie przeladowuje.
export function przejdzNaPierwszyZespol(): Promise<boolean> {
  przejscie ??= (async () => {
    await pobierzTokenZespolow();
    const [pierwszy] = await pobierzZespoly();
    if (!pierwszy) return false;
    await przelacz(pierwszy.id);
    return true;
  })().finally(() => {
    przejscie = null;
  });
  return przejscie;
}

// moznaPorzucic pyta przed zadaniem: przelaczenie przeladowuje strone i gubi niezapisane zmiany.
export function PrzelacznikZespolu({ moznaPorzucic }: { moznaPorzucic: () => boolean }) {
  const [zespoly, setZespoly] = useState<ZespolUzytkownika[] | "ladowanie" | "blad">("ladowanie");
  const [bladPrzelaczenia, setBladPrzelaczenia] = useState(false);
  const [zajety, setZajety] = useState(false);

  useEffect(() => {
    let anulowano = false;
    pobierzZespoly().then(
      (lista) => {
        if (!anulowano) setZespoly(lista);
      },
      () => {
        if (!anulowano) setZespoly("blad");
      },
    );
    return () => {
      anulowano = true;
    };
  }, []);

  function wybierz(zespolId: string, cel?: string) {
    if (!moznaPorzucic()) return;
    setZajety(true);
    setBladPrzelaczenia(false);
    przelacz(zespolId, cel).catch(() => {
      setBladPrzelaczenia(true);
      setZajety(false);
    });
  }

  if (zespoly === "ladowanie") return <p className="m-0 text-muted">Ładowanie zespołów…</p>;
  if (zespoly === "blad") return <p className="m-0 text-fail">Nie udało się pobrać zespołów.</p>;
  if (zespoly.length === 0) return <p className="m-0 text-muted">Brak zespołów.</p>;
  // Link z listu (?zespol=) do innego zespolu: tylko propozycja, i tylko czlonkowi tego zespolu.
  const zLinku = new URLSearchParams(window.location.search).get("zespol");
  const proponowany = zespoly.find((z) => z.id === zLinku && !z.aktywny);
  return (
    <>
      <label className="flex min-w-0 items-center gap-2.5 whitespace-nowrap max-md:flex-1">
        Zespół{" "}
        <select
          value={zespoly.find((z) => z.aktywny)?.id ?? ""}
          disabled={zajety}
          onChange={(e) => wybierz(e.target.value)}
          className="min-w-0 flex-1 rounded-control border border-solid border-control-line bg-control-bg px-[13px] py-2 font-sans text-[14px] font-medium text-ink"
        >
          {zespoly.map((z) => (
            <option key={z.id} value={z.id}>
              {z.nazwa}
            </option>
          ))}
        </select>
      </label>
      {proponowany && (
        <p role="status" className="m-0">
          Ten link prowadzi do zespołu {proponowany.nazwa}.{" "}
          <button type="button" disabled={zajety} onClick={() => wybierz(proponowany.id, `/${window.location.search}`)}>
            Przełącz zespół
          </button>
        </p>
      )}
      {bladPrzelaczenia && (
        <p role="alert" className="m-0 text-fail">
          Nie udało się przełączyć zespołu.
        </p>
      )}
    </>
  );
}
