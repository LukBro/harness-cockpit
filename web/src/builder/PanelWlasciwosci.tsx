// Panel wlasciwosci zaznaczonego kroku (HAR-196). Edytuje fan-out, consensus i zatwierdzenie.
import { useState } from "react";
import type { KrokStruktury, ProblemKroku, SkillNaLiscie } from "../api";

const SKUTEK_ROLI: Record<string, string> = {
  author: "tier judgment, może zapisywać pliki",
  reviewer: "tier judgment, tylko odczyt",
  executor: "tier execution, może zapisywać pliki",
  gatherer: "tier retrieval, tylko odczyt",
};

// Niekontrolowane pole: zatwierdzenie przy wyjsciu albo Enterze to jeden wpis w historii.
function PoleLiczby({ etykieta, wartosc, puste, zmien }: { etykieta: string; wartosc: number | null; puste: number | null; zmien: (w: number | null) => void }) {
  // Nowy klucz przywraca poprzednia wartosc: przypisanie "" nie czysci tekstu typu "2e".
  const [odrzucone, setOdrzucone] = useState(0);
  return (
    <label className="mb-3 block">
      {etykieta}
      <input
        key={`${wartosc}:${odrzucone}`}
        type="number"
        min={1}
        step={1}
        defaultValue={wartosc ?? ""}
        onKeyDown={(e) => {
          if (e.key === "Enter") e.currentTarget.blur();
        }}
        onBlur={(e) => {
          // badInput: przegladarka oddaje "" takze dla tekstu, ktory nie jest liczba.
          if (e.target.validity.badInput) return setOdrzucone((n) => n + 1);
          const tekst = e.target.value;
          const n = tekst === "" ? puste : Number(tekst);
          if (n === null || (Number.isSafeInteger(n) && n >= 1)) zmien(n);
          else setOdrzucone((n) => n + 1);
        }}
        className="box-border mt-1 block w-full rounded-control border border-solid border-control-line bg-control-bg px-2 py-1 text-ink"
      />
    </label>
  );
}

export function PanelWlasciwosci({
  krok,
  skill,
  wejscia,
  problemy,
  zmien,
}: {
  krok: KrokStruktury;
  skill: SkillNaLiscie | undefined;
  wejscia: { nazwa: string; brak: boolean }[];
  problemy: ProblemKroku[];
  zmien: (pola: Partial<KrokStruktury>) => void;
}) {
  const rola = skill?.role ?? null;
  return (
    <aside aria-label="Właściwości kroku" className="box-border w-[280px] flex-none overflow-y-auto border-0 border-l border-solid border-line p-3 text-[13px]">
      <h2 className="mt-0 text-[15px]">{krok.id}</h2>
      <p className="font-mono text-muted">{krok.skill ?? `system: ${krok.system ?? "—"}`}</p>
      <p>
        Rola: <strong>{rola ?? "—"}</strong>
        <span className="block text-muted">{rola ? SKUTEK_ROLI[rola] : "krok bez roli skilla"}</span>
      </p>
      <PoleLiczby etykieta="Równolegle (fan-out)" wartosc={krok.fanout} puste={1} zmien={(n) => zmien({ fanout: n ?? 1 })} />
      <PoleLiczby etykieta="Consensus" wartosc={krok.consensus ?? null} puste={null} zmien={(n) => zmien({ consensus: n })} />
      <label className="mb-3 block">
        <input type="checkbox" checked={krok.approval} onChange={(e) => zmien({ approval: e.target.checked })} /> Wymaga zatwierdzenia
      </label>
      <h3 className="text-[13px]">Wejścia</h3>
      <ul className="pl-4 font-mono">
        {wejscia.length === 0 && <li className="text-muted">brak</li>}
        {wejscia.map((w) => (
          <li key={w.nazwa} className={w.brak ? "text-fail" : undefined}>
            {w.nazwa}
            {w.brak && " (brak źródła)"}
          </li>
        ))}
      </ul>
      <h3 className="text-[13px]">Wyjścia</h3>
      <ul className="pl-4 font-mono">
        {!skill?.produces?.length && <li className="text-muted">brak danych</li>}
        {skill?.produces?.map((p) => <li key={p}>{p}</li>)}
      </ul>
      {problemy.map((p, i) => (
        <p key={i} className={p.poziom === "blad" ? "text-fail" : "text-wait"}>
          {p.komunikat}
        </p>
      ))}
    </aside>
  );
}
