// Panel uruchomienia na ekranie Workflowy (HAR-323): wybor ticketu, "Co sie stanie" i start runu.
import { useEffect, useRef, useState } from "react";
import { fetchZSesja } from "./Konto";
import { pobierzJson, type PodsumowaniePresetow, type PodsumowaniePresetu, type Preset, type RunUtworzony, type TicketRunuWklejony, type TicketRunuZProjektu } from "./api";
import { KOMUNIKAT_OFFLINE, KOMUNIKAT_SIEC, opisOffline, type StanRunnera } from "./WidokRunu";
import { useListyProjektu, WyborTicketu, type Zakladka } from "./WyborTicketu";
import type { StanProjektu } from "./powloka/Projekt";
import type { Adres } from "./powloka/Nawigacja";
import { Przycisk } from "./ui/Przycisk";
import { RamkaOstrzezenia } from "./ui/RamkaOstrzezenia";

// Liczby w panelu i zadanie startu musza mowic o tym samym presecie.
const PRESET: Preset = "standardowy";

function czytelny(p: PodsumowaniePresetu | undefined): p is PodsumowaniePresetu {
  return (
    p !== undefined &&
    [p.kroki, p.procesy, p.zatwierdzenia].every((n) => typeof n === "number") &&
    [p.pominiete, p.foreach, p.ostrzezenia].every(Array.isArray)
  );
}

// Liczby presetu przed startem. Wynik niesie klucz (projekt, workflow): odpowiedz o innym sie nie liczy.
function usePreset(projektId: string, workflow: string, offline: boolean, widoczny: boolean, zmianyWorkflow: number, katalog: number) {
  const [proba, setProba] = useState(0);
  const klucz = JSON.stringify([projektId, workflow]);
  const [wynik, setWynik] = useState<{ klucz: string; dane: PodsumowaniePresetu | null; blad: string | null } | null>(null);

  useEffect(() => {
    // Takze po ukryciu widoku: po powrocie stare liczby nie moga udawac aktualnych.
    setWynik(null);
    if (!widoczny || offline || projektId === "" || workflow === "") return;
    let anulowano = false;
    (async () => {
      let dane: PodsumowaniePresetu | null = null;
      let blad: string | null = null;
      try {
        const o = await pobierzJson<PodsumowaniePresetow>(`/api/workflows/${encodeURIComponent(workflow)}/presets?project=${encodeURIComponent(projektId)}`);
        const p = Array.isArray(o.presety) ? o.presety.find((x) => x.preset === PRESET) : undefined;
        if (czytelny(p)) dane = p;
        else blad = "nieczytelna odpowiedź kokpitu";
      } catch (e) {
        blad = e instanceof Error ? e.message : KOMUNIKAT_SIEC;
      }
      if (!anulowano) setWynik({ klucz, dane, blad });
    })();
    return () => {
      anulowano = true;
    };
  }, [projektId, workflow, offline, widoczny, zmianyWorkflow, katalog, proba]);

  const biezacy = !offline && wynik?.klucz === klucz ? wynik : null;
  return { dane: biezacy?.dane ?? null, blad: offline ? "runner jest offline" : (biezacy?.blad ?? null), ponow: () => setProba((p) => p + 1) };
}

function Wiersz({ nazwa, wartosc, wyroznienie = "" }: { nazwa: string; wartosc: string | number; wyroznienie?: string }) {
  return (
    <div className="flex justify-between gap-3 py-[5px]">
      <dt className="text-muted">{nazwa}</dt>
      <dd className={`m-0 font-mono ${wyroznienie}`}>{wartosc}</dd>
    </div>
  );
}

export function PanelUruchomienia({
  stanRunnera,
  projekt,
  naUstawienia,
  wybranyRun,
  zapomnijRun,
  setRunId,
  zKafelka,
  idz,
  zmianyWorkflow,
  katalog,
}: {
  stanRunnera: StanRunnera;
  // Aktywny projekt z powloki (belka gorna).
  projekt: StanProjektu;
  naUstawienia?: () => void;
  // Run klikniety na liscie runow (widok "Runy").
  wybranyRun?: { id: string; stepId?: string | null };
  // Czysci ?run= zapamietane przez powloke dla powrotu do Workflowow.
  zapomnijRun: () => void;
  // Run pokazywany obok w WidokRunu.
  setRunId: (id: string | null) => void;
  // Workflow klikniety na kafelku (HAR-212).
  zKafelka?: { nazwa: string };
  // Brak = widok ukryty: stanu pustego nie renderujemy.
  idz?: (a: Adres) => void;
  // Rosnie, gdy kafelki zmienily liste workflow (duplikat, import).
  zmianyWorkflow: number;
  // Rosnie po odswiezeniu katalogu definicji: od skilli zaleza liczby.
  katalog: number;
}) {
  const offline = stanRunnera === "offline";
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
  // Kazdy wybor z listy to nowy obiekt: po nim spozniony start nie moze ruszac widoku.
  const wybranyRunRef = useRef(wybranyRun);
  wybranyRunRef.current = wybranyRun;

  // Wybor z kafelka. Poki trwa, start rusza tylko ten workflow: nigdy "szkielet" ani
  // jedyny dostepny, ktory useListyProjektu podstawia za niedostepny.
  const [wybranyZKafelka, setWybranyZKafelka] = useState<string | null>(null);
  const oknoRef = useRef<HTMLDivElement>(null);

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
  }, [wybranyRun]);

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

  // Bez ticketu i kafelka klik rusza "szkielet", wiec nie pokazujemy liczb innego workflow.
  const opisywany = !niedostepnyZKafelka && (zProjektem || wybranyZKafelka !== null) ? listy.workflow : "";
  const preset = usePreset(projektId, opisywany, offline, idz !== undefined, zmianyWorkflow, katalog);
  const dane = preset.dane;
  const coNajmniej = dane && dane.foreach.length > 0 ? "co najmniej " : "";
  // Zero procesow przy krokach z listy to nie "zero agentow": liczbe da dopiero lista.
  const tylkoZListy = dane !== null && dane.foreach.length > 0 && dane.procesy === 0;
  let napisStartu = "Uruchom";
  if (zProjektem && !niegotowe && dane) {
    if (tylkoZListy) napisStartu = "Uruchom agentów (liczba zależy od listy)";
    else if (dane.procesy > 0) napisStartu = `Uruchom ${coNajmniej}${dane.procesy} ${dane.procesy === 1 ? "agenta" : "agentów"}`;
  }

  async function wyslijStart(potwierdz: boolean) {
    setUruchamiam(true);
    setBladUruchomienia(null);
    setOstrzezenie(null);
    // Porazka czysci "stary" run z ekranu i adresu, chyba ze w trakcie czekania otwarto run z listy.
    // runId=null domyka stary strumien w cleanupie efektu w WidokRunu.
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
          ...(zProjektem ? { project_id: projektId, preset: PRESET } : {}),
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

  return (
    <div className="md:bg-panel lg:order-last lg:w-[340px] lg:flex-none lg:border-0 lg:border-l lg:border-solid lg:border-line">
      <div ref={oknoRef} className="box-border text-[13px] max-md:text-[14px] md:p-6 lg:sticky lg:top-0 lg:max-h-screen lg:overflow-y-auto">
        <h2 className="m-0 text-[16px] font-semibold max-md:hidden">{opisywany ? `Uruchomienie: ${opisywany}` : "Uruchomienie"}</h2>
        <p className="m-0 mt-1 mb-5 text-muted max-md:hidden">Sprawdź, zanim ruszy.</p>
        {wybranyZKafelka !== null && <p>Wybrany workflow: {wybranyZKafelka}</p>}
        <div className="[&_[role=tablist]]:mb-3 [&_input]:mt-1 [&_input]:w-full md:[&_input]:font-mono [&_label]:mb-3 [&_label]:block [&_label]:font-medium [&_select]:mt-1 [&_select]:w-full [&_textarea]:mt-1 [&_textarea]:w-full">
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
        </div>
        {niedostepnyZKafelka ? (
          <p className="text-fail">Wybrany workflow {wybranyZKafelka} jest niedostępny: wybierz inny kafelek.</p>
        ) : (
          wybranyZKafelka !== null && !maTicket && <p className="text-muted">Podaj ticket, aby uruchomić wybrany workflow.</p>
        )}
        {(offline || opisywany !== "") && (
          <section aria-label="Co się stanie" className="mt-4 box-border rounded-[8px] border border-solid border-line bg-ground p-3.5 max-md:rounded-[12px] max-md:bg-panel max-md:p-4">
            <h3 className="m-0 mb-3 text-[13px] font-semibold max-md:text-[15px]">Co się stanie</h3>
            {preset.blad !== null ? (
              <>
                <p className="m-0 text-muted">{`brak danych: ${preset.blad}`}</p>
                {!offline && (
                  <Przycisk wariant="drugorzedny" className="mt-3" onClick={preset.ponow}>
                    Pobierz liczby ponownie
                  </Przycisk>
                )}
              </>
            ) : dane === null ? (
              <p className="m-0 text-muted">Ładowanie liczb…</p>
            ) : (
              <>
                <dl className="m-0">
                  <Wiersz nazwa="kroków do wykonania" wartosc={dane.kroki} />
                  <Wiersz nazwa="procesów agentów" wartosc={tylkoZListy ? "liczba zależy od listy" : `${coNajmniej}${dane.procesy}`} wyroznienie="text-right font-semibold" />
                  <Wiersz nazwa="kroki pominięte" wartosc={dane.pominiete.length} wyroznienie={dane.pominiete.length > 0 ? "text-wait" : ""} />
                  <Wiersz nazwa="zatwierdzenia" wartosc={dane.zatwierdzenia} />
                </dl>
                <p className="m-0 mt-2 text-muted">Liczby z zapisanego pliku; run startuje z ostatniego commita, więc niezacommitowane zmiany workflow nie wejdą.</p>
              </>
            )}
          </section>
        )}
        {dane && dane.pominiete.length > 0 && (
          <div className="mt-3">
            <RamkaOstrzezenia>
              {dane.pominiete.map((p) => (
                <span key={p.krok} className="block">
                  Pominięte: <b>{p.krok}</b> — {p.powod}
                </span>
              ))}
            </RamkaOstrzezenia>
          </div>
        )}
        {dane && dane.ostrzezenia.length > 0 && (
          <div className="mt-3">
            <RamkaOstrzezenia>
              {dane.ostrzezenia.map((o, i) => (
                <span key={i} className="block">
                  {o}
                </span>
              ))}
            </RamkaOstrzezenia>
          </div>
        )}
        <Przycisk className="mt-4 w-full max-md:min-h-[52px] max-md:text-[16px]" onClick={() => void wyslijStart(false)} disabled={uruchamiam || offline || niegotowe} {...opisOffline(offline)}>
          {uruchamiam ? "Uruchamiam…" : napisStartu}
        </Przycisk>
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
        {bladUruchomienia && <p className="text-fail">{bladUruchomienia}</p>}
      </div>
    </div>
  );
}
