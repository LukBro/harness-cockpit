// Wezel kroku na kanwie (HAR-196). Memo: przeciaganie jednego nie przerysowuje pozostalych.
import { Handle, Position, type Node, type NodeProps } from "@xyflow/react";
import { memo, type CSSProperties } from "react";
import { cn } from "../ui/Przycisk";

export type DaneWezla = {
  nazwa: string;
  opis: string;
  znaczniki: string[];
  porty: { nazwa: string; brak: boolean }[];
  brakCapabilities: string[];
  bledy: number;
  niepoprawny: boolean;
};
export type Wezel = Node<DaneWezla, "krok">;

// Styl inline: arkusz React Flow jest poza warstwami i wygrywa z klasami Tailwinda.
const UCHWYT: CSSProperties = { width: 12, height: 12, background: "var(--accent)", border: "2px solid var(--panel)" };

export const WezelKroku = memo(function WezelKroku({ id, data, selected }: NodeProps<Wezel>) {
  const pominiety = data.brakCapabilities.length > 0;
  return (
    <>
      {!data.niepoprawny && <Handle type="target" position={Position.Left} data-testid={`wejscie-${id}`} style={UCHWYT} />}
      <div
        data-testid={`wezel-${id}`}
        data-pominiety={pominiety ? "true" : undefined}
        className={cn(
          "box-border min-h-[76px] w-[200px] rounded-card border border-solid border-line bg-panel px-3 py-2 text-[12px] text-ink",
          (pominiety || data.niepoprawny) && "border-dashed bg-disabled-bg text-muted",
          data.bledy > 0 && "border-fail",
          selected && "outline-2 outline-solid outline-accent",
        )}
      >
        <div className="truncate text-[13px] font-semibold">{data.nazwa}</div>
        <div className="truncate font-mono text-muted">{data.opis}</div>
        {data.znaczniki.length > 0 && <div>{data.znaczniki.join(" · ")}</div>}
        {data.porty.length > 0 && (
          <div className="mt-1 flex flex-wrap gap-1">
            {data.porty.map((p) => (
              <span
                key={p.nazwa}
                data-testid={`port-${id}-${p.nazwa}`}
                data-brak={p.brak ? "true" : undefined}
                title={p.brak ? `brak artefaktu ${p.nazwa}` : `wejście ${p.nazwa}`}
                className={cn(
                  "rounded-chip border border-solid border-line px-1 font-mono text-muted",
                  p.brak && "border-fail font-semibold text-fail",
                )}
              >
                {p.nazwa}
              </span>
            ))}
          </div>
        )}
        {pominiety && <div>skipped: brak {data.brakCapabilities.join(", ")}</div>}
      </div>
      <Handle type="source" position={Position.Right} data-testid={`wyjscie-${id}`} style={UCHWYT} />
    </>
  );
});
