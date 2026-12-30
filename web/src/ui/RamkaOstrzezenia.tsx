import type { ReactNode } from "react";

export function RamkaOstrzezenia({ children }: { children: ReactNode }) {
  return (
    <div className="flex items-start gap-2.5 rounded-control border border-solid border-warn-line bg-warn-bg px-3 py-2.5">
      <span aria-hidden="true" className="font-mono text-[12px] font-medium text-wait">
        !
      </span>
      <span className="text-[13px] text-warn-ink">{children}</span>
    </div>
  );
}
