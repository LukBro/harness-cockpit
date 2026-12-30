import type { ReactNode } from "react";

// Przerywany obrys: "niedostepne" to nie blad i nie pusto.
export function StanNiedostepny({ children }: { children: ReactNode }) {
  return (
    <div role="status" className="rounded-card border border-dashed border-skipped p-[18px] text-[14px] text-muted">
      {children}
    </div>
  );
}
