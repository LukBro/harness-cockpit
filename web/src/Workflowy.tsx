// Kafelki workflow aktywnego projektu (HAR-212).
import { useEffect, useState } from "react";
import type { RunnerZespolu, RunNaLiscie, RunStatus, WorkflowNaLiscie } from "./api";
import { fetchZSesja } from "./Konto";
import type { Adres } from "./powloka/Nawigacja";
import type { StanProjektu } from "./powloka/Projekt";
import { przeszkoda } from "./stany-puste";
import { Przycisk } from "./ui/Przycisk";
import { Siatka } from "./ui/Siatka";
import { StanPusty } from "./ui/StanPusty";
import { ImportWorkflowu } from "./workflowy/ImportWorkflowu";
import { KafelekWorkflowu, type OstatniRun } from "./workflowy/KafelekWorkflowu";

const ODSWIEZANIE_RUNOW_MS = 5000;
// Rowny LIMIT_LISTY_RUNOW w services/runs.py: tyle wierszy znaczy, ze starsze mogly sie nie zmiescic.
const LIMIT_LISTY = 100;
// STATUSY_AKTYWNE w services/runs.py.
const AKTYWNE: ReadonlySet<RunStatus> = new Set<RunStatus>(["pending", "running", "waiting"]);

// Runy projektu; null = przed odpowiedzia. Odpytujemy, bo run startuje z okna obok.
function useRunyProjektu(projektId: string) {
  const [wynik, setWynik] = useState<{ projekt: string; lista: RunNaLiscie[] | null } | null>(null);

  useEffect(() => {
    if (projektId === "") return;
    let anulowano = false;
    async function pobierz() {
      let lista: RunNaLiscie[] | null = null;
      try {
        const r = await fetchZSesja(`/api/runs?project=${encodeURIComponent(projektId)}`);
        const dane = r.ok ? await r.json() : null;
        if (Array.isArray(dane)) lista = dane;
      } catch {
        // lista zostaje null: stan nieznany
      }
      if (!anulowano) setWynik({ projekt: projektId, lista });
    }
    void pobierz();
    const timer = setInterval(() => void pobierz(), ODSWIEZANIE_RUNOW_MS);
    return () => {
      anulowano = true;
      clearInterval(timer);
    };
  }, [projektId]);

  return (workflow: string): OstatniRun => {
    if (wynik?.projekt !== projektId) return "ladowanie";
    if (wynik.lista === null) return "nieznany";
    // Odpowiedz idzie po created_at malejaco; pierwszenstwo aktywnych dziala tylko przy doborze do limitu.
    const najnowszy = wynik.lista.find((r) => r.workflow === workflow);
    const pelna = wynik.lista.length >= LIMIT_LISTY;
    if (!najnowszy) return pelna ? "nieznany" : "nigdy";
    // Aktywny wchodzi do pelnej listy niezaleznie od wieku: nowszy zakonczony mogl z niej wypasc,
    // chyba ze na liscie jest zakonczony nie mlodszy od znalezionego.
    if (pelna && AKTYWNE.has(najnowszy.status) && !wynik.lista.some((r) => !AKTYWNE.has(r.status) && r.created_at <= najnowszy.created_at)) {
      return "nieznany";
    }
    return najnowszy;
  };
}

export function Workflowy({
  projektId,
  offline,
  uruchom,
  otworzBuilder,
  nowyWorkflow,
  runnery,
  projekty,
  idz,
  naZmiane,
}: {
  projektId: string;
  offline: boolean;
  uruchom: (nazwa: string) => void;
  otworzBuilder: (nazwa: string) => void;
  nowyWorkflow: () => void;
  runnery: RunnerZespolu[] | null;
  projekty: StanProjektu["projekty"];
  // Brak = widok ukryty: stanu pustego nie renderujemy.
  idz?: (a: Adres) => void;
  naZmiane: () => void;
}) {
  const [proba, setProba] = useState(0);
  const [wynik, setWynik] = useState<{ projekt: string; lista: WorkflowNaLiscie[]; blad: string | null } | null>(null);
  const ostatniRun = useRunyProjektu(projektId);
  const odswiez = () => {
    setWynik(null);
    setProba((p) => p + 1);
    naZmiane();
  };
  const widoczny = idz !== undefined;

  // Powrot na ekran pobiera od nowa: w ukryciu Builder mogl zapisac pierwszy workflow.
  useEffect(() => {
    // Pusta lista i blad sprzed tego odczytu to "nie wiadomo"; kafelki zostaja (maja otwarte panele).
    setWynik((w) => (w?.lista.length ? w : null));
    if (!widoczny || offline || projektId === "") return;
    let anulowano = false;
    (async () => {
      let lista: WorkflowNaLiscie[] = [];
      let blad: string | null = null;
      try {
        const r = await fetchZSesja(`/api/workflows?project=${encodeURIComponent(projektId)}`);
        const dane = await r.json().catch(() => null);
        if (r.ok && Array.isArray(dane)) lista = dane;
        else blad = typeof dane?.detail === "string" ? dane.detail : `błąd ${r.status}`;
      } catch {
        blad = "brak połączenia z kokpitem";
      }
      if (!anulowano) setWynik({ projekt: projektId, lista, blad });
    })();
    return () => {
      anulowano = true;
    };
  }, [projektId, offline, proba, widoczny]);

  function tresc() {
    // offline zawsze daje przeszkode (brak runnera albo runner offline).
    const stoi = przeszkoda(runnery, projekty);
    if (stoi) return idz ? <StanPusty id={stoi} runnery={runnery} naAkcje={idz} /> : null;
    if (projektId === "") return <p className="text-muted">Wybierz projekt, aby zobaczyć workflow.</p>;
    if (wynik?.projekt !== projektId) return <p className="text-muted">Ładowanie kafelków…</p>;
    if (wynik.blad !== null) {
      return (
        <>
          <p className="text-fail">Nie udało się pobrać listy workflow: {wynik.blad}</p>
          <Przycisk wariant="drugorzedny" onClick={odswiez}>
            Spróbuj ponownie pobrać kafelki
          </Przycisk>
        </>
      );
    }
    if (wynik.lista.length === 0) return idz ? <StanPusty id="zero-workflow" naAkcje={idz} /> : null;
    return (
      // Na telefonie "/" to sam panel uruchomienia (HAR-323); stany puste i bledy zostaja.
      <div className="max-md:hidden">
        <Siatka>
          {wynik.lista.map((w) => (
            <KafelekWorkflowu
              key={w.name}
              workflow={w}
              projektId={projektId}
              ostatniRun={ostatniRun(w.name)}
              odswiez={odswiez}
              uruchom={uruchom}
              otworzBuilder={otworzBuilder}
            />
          ))}
        </Siatka>
      </div>
    );
  }

  return (
    <section aria-label="Lista workflow" className="mb-6 max-w-[720px]">
      <div className="max-md:hidden">
        <ImportWorkflowu key={projektId} projektId={projektId} wylaczony={offline || projektId === ""} odswiez={odswiez} />
        <Przycisk className="mb-4 ml-2" disabled={offline || projektId === ""} onClick={nowyWorkflow}>
          Nowy workflow
        </Przycisk>
      </div>
      {tresc()}
    </section>
  );
}
