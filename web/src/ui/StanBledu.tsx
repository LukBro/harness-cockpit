import type { ReactNode } from "react";
import { Przycisk } from "./Przycisk";

export function StanBledu({ children, onPonow }: { children: ReactNode; onPonow?: () => void }) {
  return (
    <div role="alert" className="rounded-card border border-solid border-fail bg-panel p-[18px] text-[14px] text-fail">
      <b>Błąd:</b> {children}
      {onPonow && (
        <div className="mt-3">
          <Przycisk wariant="drugorzedny" onClick={onPonow}>
            Spróbuj ponownie
          </Przycisk>
        </div>
      )}
    </div>
  );
}
