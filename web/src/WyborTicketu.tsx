import { useEffect, useState } from "react";
import { fetchZSesja } from "./Konto";
import type { Projekt, SkrotTicketu, TicketPobrany, WorkflowNaLiscie } from "./api";

export type Zakladka = "lista" | "reczna";

const KOMUNIKAT_SIEC = "Brak połączenia z kokpitem.";
const KOMUNIKAT_OFFLINE_WYBOR =
  "Runner jest offline: lista i podgląd ticketów są niedostępne. Treść możesz wkleić teraz, a po powrocie runnera kliknij „Uruchom” (run nie ruszy sam). Sprawdź";
const KOMUNIKAT_DOSTAWCY = "Dostawca ticketów jest niedostępny.";
// Opoznienie, zeby nie pytac dostawcy o kazdy wpisany znak.
const OPOZNIENIE_PODGLADU_MS = 300;

// Tresc od runnera w `detail` (np. brak tokenu dostawcy); bez niej komunikat ogolny. Nigdy nie rzuca.
async function detailBledu(r: Response, ogolny = KOMUNIKAT_DOSTAWCY): Promise<string> {
  return r.json().then(
    (j) => (typeof j?.detail === "string" && j.detail ? (j.detail as string) : ogolny),
    () => ogolny,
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

// Listy zalezne od projektu: tickety (409 blokuje pole) i workflow. Stany sa osobne, bo brak tokenu
// dotyczy tylko ticketow. Wynik niesie id projektu: odpowiedz o innym projekcie sie nie liczy.
export function useListyProjektu(projektId: string, offline: boolean) {
  const [proba, setProba] = useState(0);
  const [tickety, setTickety] = useState<{ projekt: string; skroty: SkrotTicketu[]; blokada: string | null; blad: boolean } | null>(null);
  const [workflowy, setWorkflowy] = useState<{ projekt: string; lista: WorkflowNaLiscie[]; blad: string | null } | null>(null);
  const [wybrany, wybierz] = useState("");

  // Poprzedni wynik (i blokada) zostaje do czasu nowej odpowiedzi: ponowienie nie odblokowuje na chwile.
  useEffect(() => {
    // Po powrocie runnera odpowiedz sprzed utraty nie zastepuje nowej.
    if (offline) setTickety(null);
    if (offline || projektId === "") return;
    let anulowano = false;
    const zapisz = (w: { skroty?: SkrotTicketu[]; blokada?: string; blad?: boolean }) => {
      if (!anulowano) setTickety({ projekt: projektId, skroty: [], blokada: null, blad: false, ...w });
    };
    (async () => {
      try {
        const r = await fetchZSesja(`/api/tickety?projekt=${encodeURIComponent(projektId)}`);
        if (r.status === 409) return zapisz({ blokada: await detailBledu(r) });
        if (!r.ok) return zapisz({ blad: true });
        const skroty: SkrotTicketu[] = await r.json();
        zapisz(Array.isArray(skroty) ? { skroty } : { blad: true });
      } catch {
        zapisz({ blad: true });
      }
    })();
    return () => {
      anulowano = true;
    };
  }, [projektId, offline, proba]);

  // null = ladowanie.
  useEffect(() => {
    setWorkflowy(null);
    if (offline || projektId === "") return;
    let anulowano = false;
    const zapisz = (lista: WorkflowNaLiscie[], blad: string | null) => {
      if (!anulowano) setWorkflowy({ projekt: projektId, lista, blad });
    };
    (async () => {
      try {
        const r = await fetchZSesja(`/api/workflows?project=${encodeURIComponent(projektId)}`);
        if (!r.ok) return zapisz([], await detailBledu(r, `błąd ${r.status}`));
        const lista: WorkflowNaLiscie[] = await r.json();
        if (!Array.isArray(lista)) return zapisz([], "nieczytelna odpowiedź");
        zapisz(lista, null);
      } catch {
        zapisz([], KOMUNIKAT_SIEC);
      }
    })();
    return () => {
      anulowano = true;
    };
  }, [projektId, offline, proba]);

  const biezace = !offline && tickety?.projekt === projektId ? tickety : null;
  const wf = !offline && workflowy?.projekt === projektId ? workflowy : null;
  const dostepne = wf ? wf.lista.filter((w) => w.liczba_bledow === 0).map((w) => w.name) : [];
  return {
    skroty: biezace?.skroty ?? [],
    blokada: biezace?.blokada ?? null,
    bladListy: biezace?.blad ?? false,
    // Brak odpowiedzi to nie brak blokady.
    czekaNaListe: projektId !== "" && biezace === null,
    workflowy: wf,
    // Jedyny dostepny jest domyslny; "" = nie ma czego uruchomic.
    workflow: dostepne.includes(wybrany) ? wybrany : dostepne.length === 1 ? dostepne[0] : "",
    brakWorkflow: wf !== null && dostepne.length === 0,
    wybierz,
    ponow: () => setProba((p) => p + 1),
  };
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
  listy,
}: {
  listy: ReturnType<typeof useListyProjektu>;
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
  const [podglad, setPodglad] = useState<TicketPobrany | null>(null);
  const [bladPodgladu, setBladPodgladu] = useState<string | null>(null);
  const [filtr, setFiltr] = useState("");
  const idTicketu = ticket.trim();
  const wybor = zakladka === "lista" && projektId !== "" && !offline;
  const { skroty, blokada, bladListy, workflowy, workflow, brakWorkflow } = listy;
  const stany = [...new Set(skroty.map((s) => s.stan))];
  // Stan, ktorego nie ma na nowej liscie, nie moze zostac niewidocznym filtrem.
  const stan = stany.includes(filtr) ? filtr : "";
  const pokazWorkflow = projektId !== "" && !offline && (zakladka === "reczna" || (idTicketu !== "" && blokada === null));
  const ponowienie = wybor && blokada !== null ? true : pokazWorkflow && brakWorkflow;

  // Projekty pobieramy takze offline: wklejona tresc mozna przygotowac przed powrotem runnera.
  // Nieudane ponowne pobranie nie kasuje listy, ktora juz mamy.
  useEffect(() => {
    let anulowano = false;
    const porazka = () => {
      if (!anulowano) setProjekty((p) => (Array.isArray(p) ? p : "blad"));
    };
    setProjekty((p) => (Array.isArray(p) ? p : "ladowanie"));
    (async () => {
      try {
        const r = await fetchZSesja("/api/projects");
        if (!r.ok) return porazka();
        const lista: Projekt[] = await r.json();
        if (!Array.isArray(lista)) return porazka();
        if (anulowano) return;
        setProjekty(lista);
        // Jedyny projekt jest domyslny.
        if (lista.length === 1) ustawProjekt(lista[0].id);
      } catch {
        porazka();
      }
    })();
    return () => {
      anulowano = true;
    };
  }, [offline]);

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
      {projekty === "ladowanie" && <p>Ładowanie projektów…</p>}
      {projekty === "blad" && <p style={{ color: "#A5201A" }}>Nie udało się pobrać projektów.</p>}
      {Array.isArray(projekty) && projekty.length === 0 && <p>Brak projektów. Uruchomienie wklejonego ticketu wymaga projektu.</p>}
      {Array.isArray(projekty) && projekty.length > 0 && (
        <label>
          Projekt{" "}
          <select
            value={projektId}
            onChange={(e) => {
              // Tylko wybor czlowieka czysci pola; auto-wybor jedynego projektu nie kasuje ID.
              ustawProjekt(e.target.value);
              ustawTicket("");
              setFiltr("");
              listy.wybierz("");
            }}
          >
            <option value="">— wybierz —</option>
            {projekty.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </label>
      )}
      {offline && (
        <p role="status" style={{ color: "#58616D" }}>
          {KOMUNIKAT_OFFLINE_WYBOR} <LinkUstawien naUstawienia={naUstawienia} />.
        </p>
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
          {blokada !== null && ticket !== "" && (
            <button type="button" onClick={() => ustawTicket("")}>
              Wyczyść
            </button>
          )}
          {stany.length > 0 && (
            <label>
              {" "}
              Stan{" "}
              <select value={stan} onChange={(e) => setFiltr(e.target.value)}>
                <option value="">— wszystkie —</option>
                {stany.map((n) => (
                  <option key={n} value={n}>
                    {n}
                  </option>
                ))}
              </select>
            </label>
          )}
          {bladListy && <p style={{ color: "#A5201A" }}>Nie udało się pobrać listy ticketów; wpisz identyfikator.</p>}
          {/* Tytuly w atrybucie label, nie w tekscie: podglad jest jedynym miejscem z tytulem na ekranie. */}
          <datalist id="lista-identyfikatorow">
            {skroty.filter((s) => stan === "" || s.stan === stan).map((s) => (
              <option key={s.id} value={s.id} label={s.tytul} />
            ))}
          </datalist>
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
          {Array.isArray(projekty) && projekty.length > 0 && projektId === "" && <p style={{ color: "#58616D" }}>Wklejony ticket wymaga projektu: wybierz projekt powyżej.</p>}
        </div>
      )}
      {pokazWorkflow && workflowy === null && <p>Ładowanie listy workflow…</p>}
      {pokazWorkflow && brakWorkflow && (
        <p role="alert" style={{ color: "#A5201A" }}>
          {workflowy?.blad
            ? `Nie udało się pobrać listy workflow: ${workflowy.blad}`
            : "Brak workflow do uruchomienia w tym projekcie (.cockpit/workflows bez błędów)."}
        </p>
      )}
      {pokazWorkflow && workflowy !== null && !brakWorkflow && workflowy.lista.length > 1 && (
        <label>
          Workflow{" "}
          <select value={workflow} onChange={(e) => listy.wybierz(e.target.value)}>
            <option value="">— wybierz —</option>
            {workflowy.lista.map((w) => (
              <option key={w.name} value={w.name} disabled={w.liczba_bledow > 0}>
                {w.name}
              </option>
            ))}
          </select>
        </label>
      )}
      {ponowienie && (
        <p>
          <button type="button" onClick={listy.ponow}>
            Spróbuj ponownie
          </button>
        </p>
      )}
    </div>
  );
}
