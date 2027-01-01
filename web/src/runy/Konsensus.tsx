import { useEffect, useState } from "react";
import { odczytaj, type KonsensusKroku, type WariantKonsensusu, type ZdarzenieRunu } from "../api";
import type { StanRunnera } from "../WidokRunu";
import { BRAK_DANYCH, KartaWariantu } from "./KartaWariantu";

// Zdarzenia, po ktorych odpowiedz trasy konsensusu moze byc inna: wszystkie z `MAPA_KROKOW`
// (services/kroki.py, zmieniaja wiersz kroku) i manifest (model, backend, sciezka).
const ZMIENIAJACE = new Set([
  "step_started",
  "step_finished",
  "step_failed",
  "step_aborted",
  "step_skipped",
  "step_waiting",
  "context_manifest",
]);
const STATUS = { zdany: "krok zdany", nieudany: "krok nieudany", w_toku: "krok w toku" } as const;
const BRAK_API = "API tej decyzji jeszcze nie istnieje, więc przyciski są wyłączone.";

function PozornyKonsensus({ warianty }: { warianty: WariantKonsensusu[] }) {
  const backendy = warianty.map((w) => w.backend);
  if (backendy.includes(null)) {
    return <p style={{ color: "var(--muted)" }}>Pozorny konsensus: nie można ocenić (brak danych o backendzie).</p>;
  }
  if (new Set(backendy).size !== 1) return null;
  const modele = [...new Set(warianty.map((w) => w.model ?? BRAK_DANYCH))].join(", ");
  return (
    <p data-ramka="pozorny-konsensus" style={{ border: "2px solid var(--attention)", borderRadius: 6, padding: 8 }}>
      Pozorny konsensus: wszystkie warianty pochodzą od jednego dostawcy (model: {modele}). Zgodność nie jest niezależnym
      potwierdzeniem.
    </p>
  );
}

export function Konsensus({
  runId,
  stepId,
  zdarzenia,
  stanRunnera,
}: {
  runId: string;
  stepId: string;
  zdarzenia: ZdarzenieRunu[];
  stanRunnera: StanRunnera;
}) {
  const [dane, setDane] = useState<KonsensusKroku | null>(null);
  const [blad, setBlad] = useState<string | null>(null);
  const [proba, setProba] = useState(0);
  const zmiany = zdarzenia.filter((z) => z.step_id === stepId && ZMIENIAJACE.has(z.kind)).length;

  // Przy ponownym pobraniu stare dane zostaja, zeby otwarty podglad nie zniknal.
  useEffect(() => {
    let anulowano = false;
    setBlad(null);
    odczytaj<KonsensusKroku>(`/api/runs/${encodeURIComponent(runId)}/konsensus/${encodeURIComponent(stepId)}`).then(
      (d) => {
        if (!anulowano) setDane(d);
      },
      (e: Error) => {
        if (!anulowano) setBlad(e.message);
      },
    );
    return () => {
      anulowano = true;
    };
  }, [runId, stepId, zmiany, stanRunnera, proba]);

  const offline = stanRunnera === "offline";
  const bezWerdyktu = dane?.warianty.filter((w) => w.werdykt === null).length ?? 0;
  const odstajace = dane?.warianty.filter((w) => w.odstaje === true).map((w) => w.agent_id) ?? [];

  return (
    <section aria-label="Konsensus" style={{ border: "1px solid var(--line-strong)", borderRadius: 6, padding: 8, marginBottom: 8 }}>
      <h3 style={{ fontSize: 15, margin: "0 0 8px" }}>Konsensus: {stepId}</h3>
      {offline && <p style={{ color: "var(--muted)" }}>Runner offline: definicja kroku i artefakty mogą być niedostępne.</p>}
      {blad && (
        <p role="alert" style={{ color: "var(--fail)" }}>
          Nie można pobrać konsensusu: {blad}{" "}
          <button type="button" onClick={() => setProba((p) => p + 1)}>
            Spróbuj ponownie
          </button>
        </p>
      )}
      {!dane && !blad && <p style={{ color: "var(--muted)" }}>Ładowanie wariantów…</p>}
      {dane && dane.warianty.length === 0 && <p style={{ color: "var(--muted)" }}>Brak wariantów tego kroku.</p>}
      {dane && dane.warianty.length > 0 && (
        <>
          <p>
            <b>{dane.zgodne === null || dane.n === null ? `Zgodność wariantów: ${BRAK_DANYCH}` : `${dane.zgodne} z ${dane.n} zgodnych`}</b>
            {" · "}
            {dane.status === null ? `stan kroku: ${BRAK_DANYCH}` : STATUS[dane.status]}
            {bezWerdyktu > 0 && ` · brak danych dla ${bezWerdyktu}`}
          </p>
          <PozornyKonsensus warianty={dane.warianty} />
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(200px, 100%), 1fr))", gap: 8 }}>
            {dane.warianty.map((w) => (
              // nowy werdykt = nowa karta: otwarty podglad mogl byc pobrany, zanim wariant nadpisal plik
              <KartaWariantu key={`${w.agent_id}:${w.werdykt}`} runId={runId} wariant={w} offline={offline} />
            ))}
          </div>
          <p>
            <button type="button" disabled aria-describedby="konsensus-brak-api">
              Przyjmij wynik i idź dalej
            </button>{" "}
            <button type="button" disabled aria-describedby="konsensus-brak-api">
              Uznaj uwagę recenzenta {odstajace.join(", ")}
            </button>
          </p>
          <p id="konsensus-brak-api" style={{ color: "var(--muted)" }}>
            {BRAK_API}
          </p>
        </>
      )}
    </section>
  );
}
