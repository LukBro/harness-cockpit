import type { ReactNode } from "react";
import { cn } from "./Przycisk";

const PODSTAWA = "box-border block w-full rounded-card border-solid bg-panel p-[18px] text-left text-ink";

// Z onWybierz kafelek jest przyciskiem: wybor dziala z klawiatury, stan niesie aria-pressed.
export function Kafelek({ wybrany = false, onWybierz, children }: { wybrany?: boolean; onWybierz?: () => void; children: ReactNode }) {
  const klasy = cn(PODSTAWA, wybrany ? "border-2 border-accent" : "border border-line");
  if (!onWybierz) return <div className={klasy}>{children}</div>;
  return (
    <button type="button" className={cn(klasy, "cursor-pointer font-sans text-[14px]")} aria-pressed={wybrany} onClick={onWybierz}>
      {children}
    </button>
  );
}
