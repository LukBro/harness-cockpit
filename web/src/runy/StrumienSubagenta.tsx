import type { ZdarzenieRunu } from "../api";

// Proza subagenta tylko tutaj; wywolanie narzedzia (hook:*) to jedna linia do rozwiniecia.
export function StrumienSubagenta({ stepId, agentId, zdarzenia }: { stepId: string; agentId: string; zdarzenia: ZdarzenieRunu[] }) {
  // Zdarzenia bez tresci (np. step_started) nic tu nie wnosza.
  const wpisy = zdarzenia.filter((z) => z.step_id === stepId && z.agent_id === agentId && (z.text || z.kind.startsWith("hook:")));
  const obciete = (z: ZdarzenieRunu) =>
    z.text_truncated && (
      // === null: brak pomiaru to "nieznana", nigdy 0 (measured_or_null).
      <div style={{ color: "var(--muted)" }}>obcięte, pełna długość {z.text_full_len === null ? "nieznana" : `${z.text_full_len} znaków`}</div>
    );
  return (
    <section aria-label={`Strumień subagenta ${agentId}`} style={{ border: "1px solid var(--line-strong)", borderRadius: 6, padding: 8 }}>
      <h3 style={{ fontSize: 14, margin: "0 0 8px" }}>
        Strumień subagenta {agentId} (krok {stepId})
      </h3>
      {!wpisy.some((z) => z.kind === "output" && z.text) && <p style={{ color: "var(--muted)" }}>Nie zarejestrowano treści tego subagenta.</p>}
      {wpisy.map((z) =>
        z.kind.startsWith("hook:") ? (
          <details key={z.seq}>
            <summary>{z.kind.slice("hook:".length)}</summary>
            <div style={{ whiteSpace: "pre-wrap" }}>{z.text}</div>
            {obciete(z)}
          </details>
        ) : (
          <div key={z.seq} style={{ whiteSpace: "pre-wrap" }}>
            {z.text}
            {obciete(z)}
          </div>
        ),
      )}
    </section>
  );
}
