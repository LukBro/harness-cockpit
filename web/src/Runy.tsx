import { useEffect, useState } from "react";
import { fetchZSesja } from "./Konto";
import type { KrokGrafu, KrokRunu, ZdarzenieRunu } from "./api";
import { napisStanuKroku, type StanRunnera } from "./WidokRunu";
import { Konsensus } from "./runy/Konsensus";
import { StrumienSubagenta } from "./runy/StrumienSubagenta";

const KOMUNIKAT_BRAK_ZALEZNOSCI = "Brak danych o zależnościach kroków";

// Mniejsza liczba = pilniejszy; nieznany i nierozpoczety na koncu.
const PILNOSC: Record<KrokRunu["status"], number> = { waiting: 0, failed: 1, running: 2, finished: 3, skipped: 4 };
const pilnosc = (stan: KrokRunu["status"] | undefined) => (stan === undefined ? 5 : (PILNOSC[stan] ?? 5));

// Stan kroku: ostatnia proba kazdego agenta, z nich najpilniejsza.
function stanKroku(kroki: KrokRunu[], stepId: string): KrokRunu["status"] | undefined {
  const ostatnie = new Map<string, KrokRunu>();
  for (const k of kroki) {
    if (k.step_id !== stepId) continue;
    const poprzedni = ostatnie.get(k.agent_id);
    if (!poprzedni || k.attempt >= poprzedni.attempt) ostatnie.set(k.agent_id, k);
  }
  return [...ostatnie.values()].map((k) => k.status).sort((a, b) => pilnosc(a) - pilnosc(b))[0];
}

// Rzad = poziom w grafie `needs`. null: graf nie do ulozenia (cykl, nieznany krok), czyli brak danych.
function rzedyGrafu(graf: KrokGrafu[]): string[][] | null {
  const rzedy: string[][] = [];
  const postawione = new Set<string>();
  let zostale = graf;
  while (zostale.length > 0) {
    const rzad = zostale.filter((k) => k.needs.every((n) => postawione.has(n))).map((k) => k.id);
    if (rzad.length === 0) return null;
    rzad.forEach((id) => postawione.add(id));
    zostale = zostale.filter((k) => !postawione.has(k.id));
    rzedy.push(rzad);
  }
  return rzedy;
}

// Subagent to niepusty agent_id rozny od step_id (fanout 1 nie jest osobnym subagentem).
// Zrodlem sa wiersze krokow i zdarzenia; agent_type: ostatni niepusty.
function subagenci(kroki: KrokRunu[], zdarzenia: ZdarzenieRunu[]): Map<string, Map<string, string>> {
  const wynik = new Map<string, Map<string, string>>();
  const dodaj = (step: string, agent: string | undefined, typ: string | undefined) => {
    if (!step || !agent || agent === step) return;
    const agenci = wynik.get(step) ?? new Map<string, string>();
    agenci.set(agent, typ || agenci.get(agent) || "");
    wynik.set(step, agenci);
  };
  for (const k of kroki) dodaj(k.step_id, k.agent_id, undefined);
  for (const z of zdarzenia) dodaj(z.step_id, z.agent_id, z.agent_type);
  return wynik;
}

// undefined = ladowanie, null = brak danych. Raz pobrany graf zostaje (definicja runu sie nie zmienia).
// shortcut: po odmowie ponawiamy dopiero przy nowym kroku albo powrocie runnera, nie z timera.
function useGraf(runId: string, stanRunnera: StanRunnera, liczbaKrokow: number): KrokGrafu[] | null | undefined {
  const [graf, setGraf] = useState<KrokGrafu[] | null>();
  const mamy = Array.isArray(graf);
  useEffect(() => {
    if (mamy) return;
    let anulowano = false;
    (async () => {
      try {
        const r = await fetchZSesja(`/api/runs/${encodeURIComponent(runId)}/graf`);
        const dane: unknown = r.ok ? await r.json() : null;
        const poprawne = Array.isArray(dane) && dane.every((k) => typeof k?.id === "string" && Array.isArray(k?.needs));
        if (!anulowano) setGraf(poprawne ? (dane as KrokGrafu[]) : null);
      } catch {
        if (!anulowano) setGraf(null);
      }
    })();
    return () => {
      anulowano = true;
    };
  }, [runId, stanRunnera, liczbaKrokow, mamy]);
  return graf;
}

export function PrzebiegKrokow({
  runId,
  kroki,
  zdarzenia,
  stanRunnera,
}: {
  runId: string;
  kroki: KrokRunu[];
  zdarzenia: ZdarzenieRunu[];
  stanRunnera: StanRunnera;
}) {
  const rozpoczete = [...new Set(kroki.map((k) => k.step_id))];
  const graf = useGraf(runId, stanRunnera, rozpoczete.length);
  const [wybrany, setWybrany] = useState<{ step: string; agent: string } | null>(null);
  const [konsensus, setKonsensus] = useState<string | null>(null);
  const rzedy = graf ? rzedyGrafu(graf) : null;
  const agenci = subagenci(kroki, zdarzenia);
  const wGrafie = new Set(rzedy?.flat());
  const pozaRzedami = rozpoczete.filter((id) => !wGrafie.has(id));

  // jak API konsensusu: liczy sie tylko najwyzsza proba, sam `skipped` to 404
  function maKonsensus(stepId: string): boolean {
    const wiersze = kroki.filter((k) => k.step_id === stepId);
    const proba = Math.max(...wiersze.map((k) => k.attempt));
    return (
      wiersze.some((k) => k.attempt === proba && k.status !== "skipped") &&
      graf?.find((k) => k.id === stepId)?.consensus != null
    );
  }

  function karta(stepId: string) {
    const stan = stanKroku(kroki, stepId);
    return (
      <div key={stepId} data-krok={stepId} style={{ border: "1px solid var(--line-strong)", borderRadius: 6, padding: 8, minWidth: 0 }}>
        <b>{stepId}</b>
        <div style={{ color: "var(--muted)" }}>{stan === undefined ? "nierozpoczęty" : napisStanuKroku(stan)}</div>
        {[...(agenci.get(stepId) ?? [])].map(([agent, typ]) => (
          <button
            key={agent}
            type="button"
            data-subagent={agent}
            aria-pressed={wybrany?.step === stepId && wybrany.agent === agent}
            onClick={() => setWybrany({ step: stepId, agent })}
            style={{ display: "block", width: "100%", textAlign: "left", marginTop: 4, overflowWrap: "anywhere" }}
          >
            {typ || "subagent"} · {agent}
          </button>
        ))}
        {maKonsensus(stepId) && (
          <button
            type="button"
            aria-pressed={konsensus === stepId}
            onClick={() => setKonsensus(konsensus === stepId ? null : stepId)}
            style={{ display: "block", marginTop: 4 }}
          >
            Konsensus
          </button>
        )}
        {stan !== undefined && (
          <button type="button" disabled title="Powtórzenie kroku nie jest jeszcze dostępne." style={{ marginTop: 4 }}>
            Powtórz krok
          </button>
        )}
      </div>
    );
  }

  const siatka = {
    display: "grid",
    gridTemplateColumns: "repeat(auto-fit, minmax(min(140px, 100%), 1fr))",
    gap: 8,
    marginBottom: 8,
  } as const;
  const posortowane = (ids: string[]) => [...ids].sort((a, b) => pilnosc(stanKroku(kroki, a)) - pilnosc(stanKroku(kroki, b)));

  return (
    <section aria-label="Przebieg kroków">
      <h2 style={{ fontSize: 16 }}>Przebieg kroków</h2>
      {graf === undefined && <p style={{ color: "var(--muted)" }}>Ładowanie zależności kroków…</p>}
      {graf !== undefined && rzedy === null && <p style={{ color: "var(--muted)" }}>{KOMUNIKAT_BRAK_ZALEZNOSCI}</p>}
      {rzedy?.map((rzad, i) => (
        <div key={i} data-rzad={i} style={siatka}>
          {posortowane(rzad).map(karta)}
        </div>
      ))}
      {rzedy !== null && pozaRzedami.length > 0 && <p style={{ color: "var(--muted)" }}>Kroki spoza definicji workflow:</p>}
      {/* Bez grafu jedna kolumna bez rzedow: nie sugerujemy ukladu, ktorego nie znamy. */}
      {pozaRzedami.map((id) => (
        <div key={id} style={{ marginBottom: 8 }}>
          {karta(id)}
        </div>
      ))}
      {konsensus && maKonsensus(konsensus) && (
        // nowa proba kroku montuje widok od zera: werdykty i podglady starej proby znikaja
        <Konsensus
          key={`${konsensus}:${Math.max(0, ...kroki.filter((k) => k.step_id === konsensus).map((k) => k.attempt))}`}
          runId={runId}
          stepId={konsensus}
          zdarzenia={zdarzenia}
          stanRunnera={stanRunnera}
        />
      )}
      {wybrany && <StrumienSubagenta stepId={wybrany.step} agentId={wybrany.agent} zdarzenia={zdarzenia} />}
    </section>
  );
}
