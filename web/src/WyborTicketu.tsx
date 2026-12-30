import { useEffect, useState } from "react";
import { fetchZSesja } from "./Konto";
import type { Projekt, SkrotTicketu, TicketPobrany } from "./api";

export type Zakladka = "lista" | "reczna";

const KOMUNIKAT_SIEC = "Brak połączenia z kokpitem.";
const KOMUNIKAT_OFFLINE_WYBOR = "Runner jest offline: lista i podgląd ticketów są niedostępne. Wklej ticket ręcznie albo sprawdź";
// Opoznienie, zeby nie pytac dostawcy o kazdy wpisany znak.
const OPOZNIENIE_PODGLADU_MS = 300;

// Tresc od runnera w `detail` (np. brak tokenu dostawcy); bez niej komunikat ogolny. Nigdy nie rzuca.
async function detailBledu(r: Response): Promise<string> {
  return r.json().then(
    (j) => (typeof j?.detail === "string" && j.detail ? (j.detail as string) : "Dostawca ticketów jest niedostępny."),
    () => "Dostawca ticketów jest niedostępny.",
  );
}

function LinkUstawien({ naUstawienia }: { naUstawienia?: () => void }) {
  return (
    <a
      href="#ustawienia"
      onClick={(e) => {
        e.preventDefault();
        naUstawienia?.();
      }}
    >
      Ustawienia
    </a>
  );
}

export function WyborTicketu({
  offline,
  zakladka,
  ustawZakladke,
  projektId,
  ustawProjekt,
  ticket,
  ustawTicket,
  wklejony,
  ustawWklejony,
  adres,
  ustawAdres,
  naUstawienia,
}: {
  offline: boolean;
  zakladka: Zakladka;
  ustawZakladke: (z: Zakladka) => void;
  projektId: string;
  ustawProjekt: (id: string) => void;
  ticket: string;
  ustawTicket: (t: string) => void;
  wklejony: string;
  ustawWklejony: (t: string) => void;
  adres: string;
  ustawAdres: (t: string) => void;
  naUstawienia?: () => void;
}) {
  const [projekty, setProjekty] = useState<Projekt[] | "ladowanie" | "blad">("ladowanie");
  const [skroty, setSkroty] = useState<SkrotTicketu[]>([]);
  const [podglad, setPodglad] = useState<TicketPobrany | null>(null);
  const [bladPodgladu, setBladPodgladu] = useState<string | null>(null);
  // Komunikat z 409 listy: dostawca nieosiagalny, pole wyboru wylaczone (reczne wklejenie dziala dalej).
  const [blokada, setBlokada] = useState<string | null>(null);
  const idTicketu = ticket.trim();
  const wybor = zakladka === "lista" && projektId !== "" && !offline;

  // Offline: zadnych zapytan do API; po powrocie runnera efekt pobiera dane od nowa.
  useEffect(() => {
    if (offline) return;
    let anulowano = false;
    setProjekty("ladowanie");
    (async () => {
      try {
        const r = await fetchZSesja("/api/projects");
        if (anulowano) return;
        if (!r.ok) return setProjekty("blad");
        const lista: Projekt[] = await r.json();
        if (anulowano) return;
        setProjekty(lista);
        // Jedyny projekt jest domyslny.
        if (lista.length === 1) ustawProjekt(lista[0].id);
      } catch {
        if (!anulowano) setProjekty("blad");
      }
    })();
    return () => {
      anulowano = true;
    };
  }, [offline]);

  useEffect(() => {
    setBlokada(null);
    setSkroty([]);
    if (!wybor) return;
    let anulowano = false;
    (async () => {
      try {
        const r = await fetchZSesja(`/api/tickety?projekt=${encodeURIComponent(projektId)}`);
        if (anulowano) return;
        if (r.status === 409) {
          const d = await detailBledu(r);
          if (!anulowano) setBlokada(d);
          return;
        }
        // Lista to podpowiedz; bez niej pole nadal przyjmuje wpisany identyfikator.
        if (!r.ok) return;
        const dane: SkrotTicketu[] = await r.json();
        if (!anulowano) setSkroty(dane);
      } catch {
        // brak listy nie blokuje wpisania identyfikatora
      }
    })();
    return () => {
      anulowano = true;
    };
  }, [wybor, projektId]);

  useEffect(() => {
    setPodglad(null);
    setBladPodgladu(null);
    if (!wybor || blokada !== null || idTicketu === "") return;
    let anulowano = false;
    const czas = setTimeout(async () => {
      try {
        const r = await fetchZSesja(`/api/tickety/${encodeURIComponent(idTicketu)}?projekt=${encodeURIComponent(projektId)}`);
        if (anulowano) return;
        if (!r.ok) {
          const opis = r.status === 409 ? await detailBledu(r) : r.status === 404 ? "Nie znaleziono ticketu." : `Nie udało się pobrać ticketu (błąd ${r.status}).`;
          if (!anulowano) setBladPodgladu(opis);
          return;
        }
        const dane: TicketPobrany = await r.json();
        if (!anulowano) setPodglad(dane);
      } catch {
        if (!anulowano) setBladPodgladu(KOMUNIKAT_SIEC);
      }
    }, OPOZNIENIE_PODGLADU_MS);
    return () => {
      anulowano = true;
      clearTimeout(czas);
    };
  }, [wybor, projektId, idTicketu, blokada]);

  return (
    <div>
      {!offline && projekty === "ladowanie" && <p>Ładowanie projektów…</p>}
      {!offline && projekty === "blad" && <p style={{ color: "#A5201A" }}>Nie udało się pobrać projektów.</p>}
      {Array.isArray(projekty) && projekty.length > 0 && (
        <label>
          Projekt{" "}
          <select value={projektId} disabled={offline} onChange={(e) => ustawProjekt(e.target.value)}>
            <option value="">— wybierz —</option>
            {projekty.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </label>
      )}
      <div role="tablist">
        <button type="button" role="tab" aria-selected={zakladka === "lista"} onClick={() => ustawZakladke("lista")}>
          Wybierz z listy
        </button>{" "}
        <button type="button" role="tab" aria-selected={zakladka === "reczna"} onClick={() => ustawZakladke("reczna")}>
          Wklej ręcznie
        </button>
      </div>
      {zakladka === "lista" ? (
        <div role="tabpanel">
          <label>
            Identyfikator ticketu{" "}
            <input
              type="text"
              list="lista-identyfikatorow"
              value={ticket}
              disabled={offline || blokada !== null}
              onChange={(e) => ustawTicket(e.target.value)}
            />
          </label>
          {/* Tytuly w atrybucie label, nie w tekscie: podglad jest jedynym miejscem z tytulem na ekranie. */}
          <datalist id="lista-identyfikatorow">
            {skroty.map((s) => (
              <option key={s.id} value={s.id} label={s.tytul} />
            ))}
          </datalist>
          {offline && (
            <p role="status" style={{ color: "#58616D" }}>
              {KOMUNIKAT_OFFLINE_WYBOR} <LinkUstawien naUstawienia={naUstawienia} />.
            </p>
          )}
          {blokada !== null && (
            <p role="alert" style={{ color: "#A5201A" }}>
              {blokada} <LinkUstawien naUstawienia={naUstawienia} />
            </p>
          )}
          {bladPodgladu && <p style={{ color: "#A5201A" }}>{bladPodgladu}</p>}
          {podglad && (
            <div>
              <h2 style={{ fontSize: 16 }}>{podglad.ticket.title}</h2>
              {podglad.ticket.source.startsWith("mcp:") && <p style={{ color: "#8A5A00" }}>mapowanie orientacyjne</p>}
              <p style={{ whiteSpace: "pre-wrap" }}>{podglad.ticket.description}</p>
              {podglad.ostrzezenia.map((o) => (
                <p key={o} style={{ color: "#8A5A00" }}>
                  {o}
                </p>
              ))}
            </div>
          )}
        </div>
      ) : (
        <div role="tabpanel">
          <label>
            Treść ticketu{" "}
            <textarea rows={6} value={wklejony} onChange={(e) => ustawWklejony(e.target.value)} />
          </label>
          <br />
          <label>
            Adres ticketu{" "}
            <input type="text" value={adres} onChange={(e) => ustawAdres(e.target.value)} />
          </label>
          {projektId === "" && <p style={{ color: "#58616D" }}>Wklejony ticket wymaga projektu: wybierz projekt powyżej.</p>}
        </div>
      )}
    </div>
  );
}
