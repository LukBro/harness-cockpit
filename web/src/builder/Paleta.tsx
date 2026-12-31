// Paleta skilli projektu (HAR-196).
import { useState } from "react";
import type { ListaSkilli } from "../api";
import { cn } from "../ui/Przycisk";

export const TYP_PRZECIAGANIA = "application/x-cockpit-skill";

export function Paleta({
  skille,
  capabilities,
  dodaj,
}: {
  skille: ListaSkilli | "ladowanie" | "blad";
  capabilities: Set<string> | null;
  dodaj: (skill: string) => void;
}) {
  const [szukane, setSzukane] = useState("");

  function lista() {
    if (skille === "ladowanie") return <p className="text-muted">Ładowanie skilli…</p>;
    if (skille === "blad") return <p className="text-fail">Nie udało się pobrać skilli.</p>;
    if (skille.odswiezono_at === null) return <p className="text-muted">Katalog jeszcze nie odświeżony.</p>;
    if (skille.skille.length === 0) return <p className="text-muted">W tym projekcie nie ma skilli.</p>;
    const widoczne = skille.skille.filter((s) => `${s.id} ${s.name}`.toLowerCase().includes(szukane.toLowerCase()));
    if (widoczne.length === 0) return <p className="text-muted">Nic nie pasuje.</p>;
    return widoczne.map((s) => {
      const brak = capabilities ? (s.needs ?? []).filter((n) => !capabilities.has(n)) : [];
      const zepsuty = s.problem !== null;
      return (
        <div
          key={s.id}
          data-testid={`paleta-skill-${s.id}`}
          role="button"
          tabIndex={zepsuty ? -1 : 0}
          aria-disabled={zepsuty || undefined}
          draggable={!zepsuty}
          onDragStart={(e) => e.dataTransfer.setData(TYP_PRZECIAGANIA, s.id)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !zepsuty) dodaj(s.id);
          }}
          className={cn(
            "mb-2 cursor-grab rounded-control border border-solid border-line bg-panel px-3 py-2",
            (zepsuty || brak.length > 0) && "border-dashed bg-disabled-bg text-muted",
            zepsuty && "cursor-default",
          )}
        >
          <div className="font-medium">{s.name}</div>
          <div className="font-mono text-[11px] text-muted">
            {s.role ?? "brak roli"} · → {s.produces?.join(", ") || "—"}
          </div>
          {brak.length > 0 && <div className="text-[11px]">wymaga: {brak.join(", ")}</div>}
          {zepsuty && <div className="text-[11px] text-fail">{s.problem}</div>}
        </div>
      );
    });
  }

  return (
    <aside aria-label="Paleta skilli" className="box-border w-[230px] flex-none overflow-y-auto border-0 border-r border-solid border-line p-3 text-[13px]">
      <label className="mb-3 block">
        szukaj
        <input
          type="search"
          value={szukane}
          onChange={(e) => setSzukane(e.target.value)}
          className="box-border mt-1 block w-full rounded-control border border-solid border-control-line bg-control-bg px-2 py-1 text-ink"
        />
      </label>
      {lista()}
    </aside>
  );
}
