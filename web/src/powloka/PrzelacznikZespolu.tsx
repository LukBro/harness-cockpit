// Aktywny zespol sesji: przelacznik w belce i przelaczenie, gdy sesja stracila czlonkostwo (HAR-217).
import { useEffect, useState } from "react";
import type { TokenCsrf, ZespolUzytkownika } from "../api";
import { fetchZSesja, ustawToken } from "../Konto";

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
async function przelacz(zespolId: string): Promise<void> {
  const r = await fetchZSesja("/api/zespoly/aktywny", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ zespol_id: zespolId }),
  });
  if (!r.ok) throw new Error(`aktywny: ${r.status}`);
  window.location.assign("/");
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

  if (zespoly === "ladowanie") return <p className="m-0 text-muted">Ładowanie zespołów…</p>;
  if (zespoly === "blad") return <p className="m-0 text-fail">Nie udało się pobrać zespołów.</p>;
  if (zespoly.length === 0) return <p className="m-0 text-muted">Brak zespołów.</p>;
  return (
    <>
      <label className="flex min-w-0 items-center gap-2.5">
        Zespół{" "}
        <select
          value={zespoly.find((z) => z.aktywny)?.id ?? ""}
          disabled={zajety}
          onChange={(e) => {
            if (!moznaPorzucic()) return;
            setZajety(true);
            setBladPrzelaczenia(false);
            przelacz(e.target.value).catch(() => {
              setBladPrzelaczenia(true);
              setZajety(false);
            });
          }}
          className="min-w-0 rounded-control border border-solid border-control-line bg-control-bg px-[13px] py-2 font-sans text-[14px] font-medium text-ink"
        >
          {zespoly.map((z) => (
            <option key={z.id} value={z.id}>
              {z.nazwa}
            </option>
          ))}
        </select>
      </label>
      {bladPrzelaczenia && (
        <p role="alert" className="m-0 text-fail">
          Nie udało się przełączyć zespołu.
        </p>
      )}
    </>
  );
}
