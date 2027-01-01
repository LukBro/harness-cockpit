import { useEffect, useRef, useState } from "react";
import { fetchZSesja } from "./Konto";
import type { DecyzjaIn, DecyzjaPrzyjeta, KrokRunu, RunSzczegoly as Run, RunStatus, RunUtworzony, ZdarzenieRunu as Zdarzenie } from "./api";
import type { PokrycieRunu, PominiecieIn, RunAnulowany } from "./api";
import { PrzebiegKrokow } from "./Runy";
import { PanelRunu } from "./runy/PanelRunu";
import { Odbior } from "./Odbior";
import { OdbiorDowody } from "./OdbiorDowody";
import type { TicketRunuWklejony, TicketRunuZProjektu } from "./api";
import { useListyProjektu, WyborTicketu, type Zakladka } from "./WyborTicketu";
import type { StanProjektu } from "./powloka/Projekt";
import type { Adres } from "./powloka/Nawigacja";

// "nieznany": brak odpowiedzi albo blad pobrania. Nie blokujemy akcji, bo backend i tak broni sie 409.
export type StanRunnera = "nieznany" | "online" | "offline";

export const PODPOWIEDZ_OFFLINE_ID = "podpowiedz-runner-offline";
export const PODPOWIEDZ_OFFLINE = "Wymaga runnera online. Uruchom runnera na swojej maszynie.";
export const KOMUNIKAT_OFFLINE = "Runner jest offline. Uruchom runnera na swojej maszynie.";
export const KOMUNIKAT_SIEC = "Brak połączenia z kokpitem.";
const KOMUNIKAT_STRUMIEN = "Brak połączenia ze strumieniem zdarzeń. Ponawiam; historia poniżej może być niepełna.";

// Record po enumie z OpenAPI: nowa wartosc po stronie backendu psuje tsc.
export const STAN_KROKU: Record<KrokRunu["status"], string> = {
  running: "w toku",
  finished: "zakończony",
  failed: "nieudany",
  skipped: "pominięty",
  waiting: "czeka",
};

// Nigdy "gotowe": o przyjeciu wyniku decyduje czlowiek (RunStatus.to_accept).
export const STATUS_RUNU: Record<RunStatus, string> = {
  pending: "oczekuje",
  running: "w toku",
  waiting: "czeka",
  to_accept: "do odbioru",
  failed: "nieudany",
  skipped: "pominięty",
  aborted: "przerwany",
  rejected: "odrzucony",
};

// Nieznana wartosc w runtime (nowszy backend): pokazujemy surowa, nigdy jako sukces.
export function napisStatusuRunu(status: string): string {
  return Object.hasOwn(STATUS_RUNU, status) ? STATUS_RUNU[status as RunStatus] : status;
}
export function napisStanuKroku(status: string): string {
  return Object.hasOwn(STAN_KROKU, status) ? STAN_KROKU[status as KrokRunu["status"]] : status;
}

// Zdarzenia, po ktorych stan kroku sie zmienil: wtedy dociagamy GET (steps wylicza backend).
const KINDY_KROKU = new Set(["step_started", "step_skipped", "step_waiting", "step_aborted", "run_cancelled"]);

// Prefiks z runnera (HAR-246): odroznia ostrzezenie o atrapie od ostrzezen walidatora startu.
const PREFIKS_ATRAPY = "atrapa bramki — ";

// Ostrzezenia atrapy kroku; `pominiete` tylko, gdy pominiecie jest nowsze niz ostatnie z nich.
// Wejscie posortowane po seq (scal).
function atrapyKroku(stepId: string, zdarzenia: Zdarzenie[]) {
  const ostrzezenia: Zdarzenie[] = [];
  let pominiete = false;
  for (const z of zdarzenia) {
    if (z.step_id !== stepId) continue;
    if (z.kind === "warning" && z.text.startsWith(PREFIKS_ATRAPY)) {
      ostrzezenia.push(z);
      pominiete = false;
    } else if (z.kind === "atrapa_pominieta") {
      pominiete = true;
    }
  }
  return { ostrzezenia, pominiete };
}

// Atrybuty wspolne dla przyciskow wymagajacych runnera.
export function opisOffline(offline: boolean) {
  return offline ? { "aria-describedby": PODPOWIEDZ_OFFLINE_ID, title: PODPOWIEDZ_OFFLINE } : {};
}

function runZAdresu(): string | null {
  return new URLSearchParams(window.location.search).get("run");
}

// Krok z linku (?step_id=), do ktorego trzeba przewinac.
function krokZAdresu(): { step: string } | null {
  const step = new URLSearchParams(window.location.search).get("step_id");
  return step ? { step } : null;
}

// Scalanie po seq: historia z GET i strumien zbiegaja sie bez duplikatow.
function scal(stare: Zdarzenie[], nowe: Zdarzenie[]): Zdarzenie[] {
  const mapa = new Map<number, Zdarzenie>();
  for (const z of stare) mapa.set(z.seq, z);
  for (const z of nowe) mapa.set(z.seq, z);
  return [...mapa.values()].sort((a, b) => a.seq - b.seq);
}

// Powod kroku: niepusty steps[].reason; dla pominietego, gdy backend go nie ma,
// tekst ostatniego (po seq) zdarzenia step_skipped tego kroku.
function powodKroku(krok: KrokRunu, zdarzenia: Zdarzenie[]): string | null {
  if (krok.reason) return krok.reason;
  if (krok.status !== "skipped") return null;
  let ostatnie: Zdarzenie | null = null;
  for (const z of zdarzenia) {
    if (z.kind === "step_skipped" && z.step_id === krok.step_id && (ostatnie === null || z.seq > ostatnie.seq)) {
      ostatnie = z;
    }
  }
  return ostatnie && ostatnie.text ? ostatnie.text : null;
}

export function WidokRunu({
  poWygasnieciuSesji,
  stanRunnera,
  projekt,
  naUstawienia,
  wybranyRun,
  zapomnijRun,
  zKafelka,
  idz,
  zmianyWorkflow,
}: {
  poWygasnieciuSesji: () => void;
  stanRunnera: StanRunnera;
  // Aktywny projekt z powloki (belka gorna).
  projekt: StanProjektu;
  naUstawienia?: () => void;
  // Run klikniety na liscie runow (widok "Runy").
  wybranyRun?: { id: string; stepId?: string | null };
  // Czysci ?run= zapamietane przez powloke dla powrotu do Workflowow.
  zapomnijRun: () => void;
  // Workflow klikniety na kafelku (HAR-212).
  zKafelka?: { nazwa: string };
  // Brak = widok ukryty: stanu pustego nie renderujemy.
  idz?: (a: Adres) => void;
  // Rosnie, gdy kafelki zmienily liste workflow (duplikat, import).
  zmianyWorkflow: number;
}) {
  const offline = stanRunnera === "offline";
  const [runId, setRunId] = useState<string | null>(runZAdresu);
  // Obiekt: ponowny klik w to samo powiadomienie ma przewinac jeszcze raz.
  const [celKroku, setCelKroku] = useState(krokZAdresu);
  const [zdarzenia, setZdarzenia] = useState<Zdarzenie[]>([]);
  const [kroki, setKroki] = useState<KrokRunu[]>([]);
  const [status, setStatus] = useState<string | null>(null);
  const [reason, setReason] = useState<string | null>(null);
  const [pokrycie, setPokrycie] = useState<PokrycieRunu | null>(null);
  const [blad, setBlad] = useState<string | null>(null);
  // Osobno od bledu historii: udany GET nie moze zgasic komunikatu o strumieniu.
  const [bladStrumienia, setBladStrumienia] = useState<string | null>(null);
  // Blad samego uruchomienia (np. runner offline); nie nalezy do zadnego runu.
  const [bladUruchomienia, setBladUruchomienia] = useState<string | null>(null);
  const [uruchamiam, setUruchamiam] = useState(false);
  const [ticket, setTicket] = useState("");
  const [zakladka, setZakladka] = useState<Zakladka>("lista");
  const { projektId, projekty, wyboryCzlowieka } = projekt;
  const [wklejony, setWklejony] = useState("");
  const [adres, setAdres] = useState("");
  const listy = useListyProjektu(projektId, offline, idz !== undefined, zmianyWorkflow);
  const [ostrzezenie, setOstrzezenie] = useState<{ aktywnyRunId: string } | null>(null);
  const [powod, setPowod] = useState("");
  const [bladDecyzji, setBladDecyzji] = useState<string | null>(null);
  const [wysylamDecyzje, setWysylamDecyzje] = useState(false);
  const [bladPominiecia, setBladPominiecia] = useState<string | null>(null);
  const [wysylamPominiecie, setWysylamPominiecie] = useState(false);
  const [bladPrzerwania, setBladPrzerwania] = useState<string | null>(null);
  const [przerywam, setPrzerywam] = useState(false);
  // dociagnij() zyje w efekcie (zalezy od runId); decyzja odswieza widok przez ten uchwyt.
  const dociagnijRef = useRef<(() => Promise<void>) | null>(null);
  const runIdRef = useRef<string | null>(runId);
  runIdRef.current = runId;
  // Kazdy wybor z listy to nowy obiekt: po nim spozniony start nie moze ruszac widoku.
  const wybranyRunRef = useRef(wybranyRun);
  wybranyRunRef.current = wybranyRun;

  // Wybor z kafelka. Poki trwa, start rusza tylko ten workflow: nigdy "szkielet" ani
  // jedyny dostepny, ktory useListyProjektu podstawia za niedostepny.
  const [wybranyZKafelka, setWybranyZKafelka] = useState<string | null>(null);
  const oknoRef = useRef<HTMLElement>(null);

  // Tylko wybor projektu przez czlowieka czysci pola; auto-wybor jedynego projektu nie kasuje ID.
  // Filtr stanu czysci klucz WyborTicketu.
  useEffect(() => {
    if (wyboryCzlowieka === 0) return;
    setTicket("");
    setOstrzezenie(null);
    setWybranyZKafelka(null);
    listy.wybierz("");
  }, [wyboryCzlowieka]);

  useEffect(() => {
    if (!zKafelka) return;
    setWybranyZKafelka(zKafelka.nazwa);
    listy.wybierz(zKafelka.nazwa);
    setOstrzezenie(null);
    setBladUruchomienia(null);
    oknoRef.current?.scrollIntoView({ block: "start" });
  }, [zKafelka]);

  useEffect(() => {
    if (!wybranyRun) return;
    setBladUruchomienia(null);
    setOstrzezenie(null);
    setRunId(wybranyRun.id);
    setCelKroku(wybranyRun.stepId ? { step: wybranyRun.stepId } : null);
  }, [wybranyRun]);

  // Karta kroku pojawia sie po pobraniu runu, a po nadejsciu grafu montuje sie od nowa w innym miejscu:
  // przewijamy do kazdego nowego wezla, az czlowiek sam ruszy strone.
  useEffect(() => {
    const okno = oknoRef.current;
    if (!celKroku || !okno) return;
    let ostatni: Element | null = null;
    const przewin = () => {
      const karta = okno.querySelector(`[data-krok="${CSS.escape(celKroku.step)}"]`);
      if (!karta || karta === ostatni) return;
      ostatni = karta;
      karta.scrollIntoView({ block: "center" });
    };
    const obserwator = new MutationObserver(przewin);
    // Tresc nad runem (np. stan pusty) potrafi dojsc pozniej i wypchnac karte: wysokosc strony sie zmienia.
    const rozmiar = new ResizeObserver(() => {
      ostatni = null;
      przewin();
    });
    const zdarzeniaCzlowieka = ["wheel", "touchmove", "keydown", "pointerdown"];
    const przestan = () => {
      rozmiar.disconnect();
      obserwator.disconnect();
      zdarzeniaCzlowieka.forEach((z) => window.removeEventListener(z, przestan));
    };
    obserwator.observe(okno, { childList: true, subtree: true });
    rozmiar.observe(document.body);
    zdarzeniaCzlowieka.forEach((z) => window.addEventListener(z, przestan));
    przewin();
    return przestan;
  }, [celKroku]);

  useEffect(() => {
    // Nowy runId (lub brak): nic z poprzedniego runu nie moze zostac na ekranie.
    setZdarzenia([]);
    setKroki([]);
    setStatus(null);
    setReason(null);
    setPokrycie(null);
    setBlad(null);
    setBladStrumienia(null);
    setPowod("");
    setBladDecyzji(null);
    setWysylamDecyzje(false);
    setBladPominiecia(null);
    setWysylamPominiecie(false);
    setBladPrzerwania(null);
    setPrzerywam(false);
    if (!runId) return;
    let anulowano = false;
    // Najwyzszy posiadany seq (GET i strumien). Zmienna efektu: stan Reacta bylby tu nieswiezy.
    let najwyzszySeq = 0;
    const przyjmij = (nowe: Zdarzenie[]) => {
      for (const z of nowe) najwyzszySeq = Math.max(najwyzszySeq, z.seq);
      setZdarzenia((p) => scal(p, nowe));
    };

    async function dociagnij() {
      try {
        const zapytanie = najwyzszySeq > 0 ? `?po_seq=${najwyzszySeq}` : "";
        const r = await fetch(`/api/runs/${encodeURIComponent(runId!)}${zapytanie}`);
        if (anulowano) return;
        if (r.status === 404) {
          setBlad("Nie znaleziono runu o tym identyfikatorze.");
          return;
        }
        if (!r.ok) {
          setBlad(KOMUNIKAT_SIEC);
          return;
        }
        const run: Run = await r.json();
        if (anulowano) return;
        setBlad(null);
        setStatus(run.status);
        setReason(run.reason);
        setKroki(run.steps);
        setPokrycie(run.pokrycie ?? null);
        przyjmij(run.events);
      } catch {
        if (!anulowano) setBlad(KOMUNIKAT_SIEC);
      }
    }

    // Serwer wznawia strumien od Last-Event-ID; GET i onopen zostaja jako obrona
    // w glab (steps/status/pokrycie). Scalanie po seq.
    dociagnijRef.current = dociagnij;
    const es = new EventSource(`/api/runs/${encodeURIComponent(runId)}/events`);
    void dociagnij();
    es.onopen = () => {
      if (anulowano) return;
      setBladStrumienia(null);
      void dociagnij();
    };
    es.onerror = () => {
      if (!anulowano) setBladStrumienia(KOMUNIKAT_STRUMIEN);
    };
    // Serwer zamyka strumien po tym zdarzeniu; close() przed onerror, zeby nie bylo ponawiania.
    // Dane zdarzenia nie sa potrzebne (stały tekst UI), wiec nie ma parsowania.
    es.addEventListener("sesja_wygasla", () => {
      es.close();
      if (anulowano) return;
      poWygasnieciuSesji();
    });
    es.addEventListener("run", (e) => {
      if (anulowano) return;
      const z: Zdarzenie = JSON.parse((e as MessageEvent).data);
      przyjmij([z]);
      if (z.kind === "step_finished" || z.kind === "step_failed" || z.kind === "run_finished" || KINDY_KROKU.has(z.kind)) void dociagnij();
    });
    return () => {
      anulowano = true;
      dociagnijRef.current = null;
      es.close();
    };
  }, [runId]);

  // Puste pola pomijamy: API odrzuca pusty napis (min_length=1) i nadmiarowe klucze.
  function zadanieTicketu(): { ticket?: TicketRunuZProjektu | TicketRunuWklejony; ticket_id?: string } {
    if (zakladka === "reczna") {
      const url = adres.trim();
      return wklejony.trim() ? { ticket: { wklejony, ...(url ? { url } : {}) } } : {};
    }
    const id = ticket.trim();
    if (!id) return {};
    // Bez projektu zostaje stara sciezka ticket_id.
    // ticket_id jedzie zawsze: ostrzezenie o rownoleglym runie (HAR-58) czyta tylko to pole.
    return { ticket_id: id, ...(projektId ? { ticket: { projekt: projektId, id } } : {}) };
  }

  // Projekt i workflow jada tylko z ticketem; start bez ticketu to stara sciezka "szkielet" bez projektu.
  const maTicket = (zakladka === "reczna" ? wklejony : ticket).trim() !== "";
  const zProjektem = maTicket && projektId !== "";
  const innyNizZKafelka = wybranyZKafelka !== null && listy.workflow !== wybranyZKafelka;
  // Przed odpowiedzia z lista nie wiemy, czy wybrany jest niedostepny.
  const niedostepnyZKafelka = innyNizZKafelka && listy.workflowy !== null && !listy.workflowy.blad;
  const niegotowe =
    (wybranyZKafelka !== null && (!zProjektem || innyNizZKafelka)) ||
    (zakladka === "reczna" && !zProjektem) ||
    // Ticketu z listy nie wysylamy przed odpowiedzia dostawcy ani z pola wylaczonego przez 409.
    (zakladka === "lista" && maTicket && (listy.czekaNaListe || listy.blokada !== null)) ||
    (zProjektem && listy.workflow === "");

  async function wyslijStart(potwierdz: boolean) {
    setUruchamiam(true);
    setBladUruchomienia(null);
    setOstrzezenie(null);
    // Porazka czysci "stary" run z ekranu i adresu, chyba ze w trakcie czekania otwarto run z listy.
    // runId=null domyka stary strumien w cleanupie efektu.
    const otwartoInny = () => wybranyRunRef.current !== wybranyRun;
    const porzucRun = () => {
      if (otwartoInny()) return;
      window.history.replaceState(null, "", window.location.pathname);
      zapomnijRun();
      setRunId(null);
    };
    try {
      const r = await fetchZSesja("/api/runs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        // Pusty ticket: klucz pomijamy, bo API odrzuca pusty napis (min_length=1).
        body: JSON.stringify({
          workflow: zProjektem ? listy.workflow : "szkielet",
          ...(zProjektem ? { project_id: projektId } : {}),
          ...zadanieTicketu(),
          ...(potwierdz ? { potwierdz_rownolegly: true } : {}),
        }),
      });
      if (r.status === 409) {
        // Pole aktywny_run_id odroznia ostrzezenie o rownoleglym runie od "runner offline".
        // Nieczytelne ciało traktujemy jak offline. Biezacego widoku nie zrywamy: decyzja jest u człowieka.
        const aktywny = await r.json().then(
          (j) => (typeof j?.aktywny_run_id === "string" ? (j.aktywny_run_id as string) : null),
          () => null,
        );
        if (aktywny !== null) {
          setOstrzezenie({ aktywnyRunId: aktywny });
          return;
        }
        // Stan pusty zamiast bledu: mow, co zrobic (BRO-123).
        porzucRun();
        setBladUruchomienia(KOMUNIKAT_OFFLINE);
        // Runner projektu mogl zniknac: odswiez listy, zeby pojawil sie stan i "Sprobuj ponownie".
        listy.ponow();
        return;
      }
      if (!r.ok) {
        porzucRun();
        setBladUruchomienia(`Nie udało się uruchomić (błąd ${r.status}).`);
        return;
      }
      const utworzony: RunUtworzony = await r.json();
      const id = utworzony.run_id;
      // Nowy run zostaje na liscie "Runy"; nie wypiera tego, ktory czlowiek wlasnie otworzyl.
      if (otwartoInny()) return;
      window.history.pushState(null, "", `?run=${encodeURIComponent(id)}`);
      setRunId(id);
    } catch {
      porzucRun();
      setBladUruchomienia(KOMUNIKAT_SIEC);
    } finally {
      setUruchamiam(false);
    }
  }

  // Wspolna wysylka akcji czlowieka na biezacym runie.
  // Podwojnego zadania broni disabled na przyciskach: React nie wola onClick przycisku
  // wylaczonego w propsach, wiec handler w trakcie wysylki nie startuje.
  async function wyslijAkcje<T>(
    koncowka: string,
    tresc: DecyzjaIn | PominiecieIn | Record<string, never>,
    prefiksBledu: string,
    ustawBlad: (blad: string | null) => void,
    ustawWysylam: (trwa: boolean) => void,
    przyjmij: (odpowiedz: T) => void,
  ) {
    const id = runId;
    if (!id) return;
    ustawWysylam(true);
    ustawBlad(null);
    const nieaktualny = () => runIdRef.current !== id;
    try {
      const r = await fetchZSesja(`/api/runs/${encodeURIComponent(id)}/${koncowka}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(tresc),
      });
      // Zmiane runu sprawdzamy dopiero po ostatnim await galezi (po r.json()): spozniona
      // odpowiedz runu A nie moze dotknac widoku runu B takze w oknie parsowania ciala.
      if (!r.ok) {
        // detail z JSON, a gdy go brak albo nie jest napisem: kod HTTP. Nigdy cisza.
        const detail = await r.json().then(
          (j) => (typeof j?.detail === "string" && j.detail ? (j.detail as string) : null),
          () => null,
        );
        if (nieaktualny()) return;
        ustawBlad(`${prefiksBledu}: ${detail ?? `błąd ${r.status}`}`);
        // Stan na ekranie mogl sie rozjechac z kokpitem (np. 409): pokaz prawde.
        void dociagnijRef.current?.();
        return;
      }
      const odpowiedz: T = await r.json();
      if (nieaktualny()) return;
      przyjmij(odpowiedz);
      void dociagnijRef.current?.();
    } catch {
      if (!nieaktualny()) ustawBlad(`${prefiksBledu}: ${KOMUNIKAT_SIEC}`);
    } finally {
      if (!nieaktualny()) ustawWysylam(false);
    }
  }

  const wyslijDecyzje = (tresc: DecyzjaIn) =>
    wyslijAkcje<DecyzjaPrzyjeta>("decision", tresc, "Decyzja nieprzyjęta", setBladDecyzji, setWysylamDecyzje, (przyjeta) => {
      setStatus(przyjeta.status);
      setPowod("");
    });

  // Stan "pominiete" bierze sie wylacznie ze zdarzen (GET/SSE), nie z samej odpowiedzi POST.
  const pominOstrzezenie = (stepId: string) =>
    wyslijAkcje(
      "pominiecie-ostrzezenia",
      { step_id: stepId },
      "Pominięcie nieprzyjęte",
      setBladPominiecia,
      setWysylamPominiecie,
      () => {},
    );

  const przerwij = () =>
    wyslijAkcje<RunAnulowany>("cancel", {}, "Przerwanie nieprzyjęte", setBladPrzerwania, setPrzerywam, (anulowany) => {
      setStatus(anulowany.status);
      setReason(anulowany.reason);
    });

  const odswiezRun = () => {
    void dociagnijRef.current?.();
  };
  const krokBramki = kroki.find((k) => k.status === "waiting")?.step_id;
  // Ostrzezenia atrapy pokazujemy raz na krok: w jego ostatnim wierszu.
  const ostatniWiersz = new Map(kroki.map((k, i) => [k.step_id, i]));

  return (
    <main ref={oknoRef} style={{ maxWidth: 720 }}>
      {wybranyZKafelka !== null && <p>Wybrany workflow: {wybranyZKafelka}</p>}
      <WyborTicketu
        key={wyboryCzlowieka}
        offline={offline}
        zakladka={zakladka}
        ustawZakladke={(z) => {
          setZakladka(z);
          setOstrzezenie(null);
        }}
        projektId={projektId}
        projekty={projekty}
        ticket={ticket}
        // Ostrzezenie dotyczylo starej wartosci pola.
        ustawTicket={(t) => {
          setTicket(t);
          setOstrzezenie(null);
        }}
        wklejony={wklejony}
        ustawWklejony={setWklejony}
        adres={adres}
        ustawAdres={setAdres}
        naUstawienia={naUstawienia}
        idz={idz}
        listy={{
          ...listy,
          // Niedostepny wybor z kafelka: lista w oknie nie pokazuje podstawionego jako wybranego.
          workflow: niedostepnyZKafelka ? "" : listy.workflow,
          // Zmiana w oknie zastepuje wybor z kafelka; "— wybierz —" konczy tryb kafelka.
          wybierz: (w) => {
            if (wybranyZKafelka !== null && typeof w === "string") setWybranyZKafelka(w || null);
            listy.wybierz(w);
          },
          ponow: () => {
            setBladUruchomienia(null);
            listy.ponow();
          },
        }}
      />
      {niedostepnyZKafelka ? (
        <p style={{ color: "var(--fail)" }}>Wybrany workflow {wybranyZKafelka} jest niedostępny: wybierz inny kafelek.</p>
      ) : (
        wybranyZKafelka !== null && !maTicket && <p style={{ color: "var(--muted)" }}>Podaj ticket, aby uruchomić wybrany workflow.</p>
      )}
      <button
        onClick={() => void wyslijStart(false)}
        disabled={uruchamiam || offline || niegotowe}
        {...opisOffline(offline)}
      >
        {uruchamiam ? "Uruchamiam…" : "Uruchom"}
      </button>
      {ostrzezenie && (
        <div role="alert" style={{ color: "var(--attention)" }}>
          <p>
            Na tym tickecie trwa już run{" "}
            <a href={`?run=${encodeURIComponent(ostrzezenie.aktywnyRunId)}`}>{ostrzezenie.aktywnyRunId}</a>. Uruchomić drugi?
          </p>
          <button onClick={() => void wyslijStart(true)} disabled={uruchamiam || offline || niegotowe} {...opisOffline(offline)}>
            Uruchom mimo to
          </button>{" "}
          <button onClick={() => setOstrzezenie(null)} disabled={uruchamiam}>
            Anuluj
          </button>
        </div>
      )}
      {bladUruchomienia && <p style={{ color: "var(--fail)" }}>{bladUruchomienia}</p>}
      {blad && <p style={{ color: "var(--fail)" }}>{blad}</p>}
      {bladStrumienia && <p style={{ color: "var(--fail)" }}>{bladStrumienia}</p>}
      {runId && (
        <p style={{ color: "var(--muted)" }}>
          run {runId}
          {status && <> · status: {status}</>}
        </p>
      )}
      {runId && status && <p>Stan runu: {napisStatusuRunu(status)}</p>}
      {runId && status === "waiting" && (
        <div>
          <p>czeka na decyzję: krok {krokBramki ?? "—"}</p>
          <button onClick={() => void wyslijDecyzje({ decyzja: "approve" })} disabled={wysylamDecyzje}>
            Zatwierdź
          </button>{" "}
          <label>
            Powód odrzucenia{" "}
            <input type="text" value={powod} onChange={(e) => setPowod(e.target.value)} />
          </label>{" "}
          <button
            onClick={() => void wyslijDecyzje({ decyzja: "reject", powod: powod.trim() })}
            disabled={wysylamDecyzje || powod.trim() === ""}
          >
            Odrzuć
          </button>
        </div>
      )}
      {runId && bladDecyzji && (
        <p role="alert" style={{ color: "var(--fail)" }}>
          {bladDecyzji}
        </p>
      )}
      {runId && bladPominiecia && (
        <p role="alert" style={{ color: "var(--fail)" }}>
          {bladPominiecia}
        </p>
      )}
      {runId && status === "rejected" && <p style={{ color: "var(--fail)" }}>odrzucony{reason ? `: ${reason}` : ""}</p>}
      {runId && status !== "rejected" && reason && <p style={{ color: "var(--fail)" }}>{reason}</p>}
      {runId && status === "to_accept" && (
        <Odbior key={runId} runId={runId} zdarzenia={zdarzenia} odswiez={() => void dociagnijRef.current?.()} />
      )}
      {status === "to_accept" && runId ? (
        <OdbiorDowody key={`dowody-${runId}`} runId={runId} odswiez={odswiezRun} />
      ) : null}
      {runId && pokrycie !== null && (
        <div>
          {pokrycie.stan === "niesprawdzony" ? (
            <p role="alert" style={{ color: "var(--fail)" }}>
              {`Nic tego nie sprawdziło: pominięto ${pokrycie.pominiete} z ${pokrycie.zaplanowane} bramek`}
            </p>
          ) : (
            <p>{`Sprawdzono ${pokrycie.wykonane} z ${pokrycie.zaplanowane} bramek`}</p>
          )}
          {Object.keys(pokrycie.powody).length > 0 && (
            <ul>
              {Object.entries(pokrycie.powody).map(([krok, kod]) => (
                <li key={krok}>{`${krok}: ${kod}`}</li>
              ))}
            </ul>
          )}
        </div>
      )}
      {runId && status !== null && kroki.length > 0 && (
        <PrzebiegKrokow key={`przebieg-${runId}`} runId={runId} kroki={kroki} zdarzenia={zdarzenia} stanRunnera={stanRunnera} />
      )}
      {runId && status !== null && (
        <PanelRunu
          key={`panel-${runId}`}
          runId={runId}
          status={status}
          kroki={kroki}
          stanRunnera={stanRunnera}
          przerwij={() => void przerwij()}
          przerywam={przerywam}
          bladPrzerwania={bladPrzerwania}
        />
      )}
      {runId && kroki.length > 0 && (
        <div style={{ overflowX: "auto" }}>
          <table aria-label="Kroki runu" style={{ borderCollapse: "collapse", width: "100%", textAlign: "left" }}>
            <thead>
              <tr>
                <th>Krok</th>
                <th>Agent</th>
                <th>Próba</th>
                <th>Stan</th>
                <th>Powód</th>
              </tr>
            </thead>
            <tbody>
              {kroki.map((k, i) => {
                const atrapy = ostatniWiersz.get(k.step_id) === i ? atrapyKroku(k.step_id, zdarzenia) : null;
                return (
                  <tr key={`${k.step_id}:${k.agent_id}:${k.attempt}`}>
                    <td>{k.step_id}</td>
                    <td>{k.agent_id || "—"}</td>
                    <td>próba {k.attempt}</td>
                    <td>{napisStanuKroku(k.status)}</td>
                    <td>
                      {powodKroku(k, zdarzenia) ?? "—"}
                      {/* Brak sygnalu = nic: nigdy "bramka aktywna" (HAR-246). */}
                      {atrapy && atrapy.ostrzezenia.length > 0 && (
                        <div style={{ color: "var(--attention)" }}>
                          {atrapy.ostrzezenia.map((z) => (
                            <div key={z.seq}>{z.text}</div>
                          ))}
                          {atrapy.pominiete ? (
                            <div>ostrzeżenie pominięte przez człowieka</div>
                          ) : (
                            <button onClick={() => void pominOstrzezenie(k.step_id)} disabled={wysylamPominiecie}>
                              Uruchom mimo to — krok {k.step_id}
                            </button>
                          )}
                        </div>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      <ul>
        {zdarzenia.map((z) => (
          <li key={z.seq}>
            {/* Napis o pominieciu stoi przy kroku w tabeli; w dzienniku nie dublujemy go po nowym ostrzezeniu. */}
            <b>{z.kind}</b> {z.kind === "atrapa_pominieta" ? `krok ${z.step_id}` : z.text}
            {z.text_truncated && (
              // === null, nie truthiness: brak pomiaru to "nieznana", nigdy 0 (measured_or_null).
              <span style={{ color: "var(--muted)" }}>
                {" "}
                obcięte, pełna długość {z.text_full_len === null ? "nieznana" : `${z.text_full_len} znaków`}
              </span>
            )}
          </li>
        ))}
      </ul>
    </main>
  );
}
