import type { ReactNode } from "react";

export function WierszTabeli({ identyfikator, children }: { identyfikator: string; children: ReactNode }) {
  return (
    <div className="mb-2 flex flex-wrap items-center gap-3.5 rounded-lg border border-solid border-line bg-panel px-[13px] py-[11px] text-[13px]">
      <span className="w-[72px] font-mono text-[12px] text-muted">{identyfikator}</span>
      {children}
    </div>
  );
}
