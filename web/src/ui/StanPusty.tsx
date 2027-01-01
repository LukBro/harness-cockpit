// Stan pusty: nazwa, jedno zdanie, jeden przycisk (HAR-193).
import type { RunnerZespolu } from "../api";
import type { Adres } from "../powloka/Nawigacja";
import { STANY_PUSTE, type IdStanuPustego } from "../stany-puste";
import { Przycisk } from "./Przycisk";

export function StanPusty({ id, runnery, naAkcje }: { id: IdStanuPustego; runnery?: RunnerZespolu[] | null; naAkcje: (cel: Adres) => void }) {
  const { nazwa, zdanie, przycisk, cel } = STANY_PUSTE[id];
  return (
    <div data-testid="stan-pusty" data-stan={id} className="my-3 rounded-card border border-solid border-line bg-panel p-[18px] text-[14px]">
      <h3 className="m-0 text-[16px] font-semibold">{nazwa}</h3>
      {/* Funkcja, nie napis: "$" w nazwie runnera nie moze dzialac jak wzorzec zamiany. */}
      <p className="text-muted">{zdanie.replace("{runner}", () => runnery?.[0]?.name ?? "runner")}</p>
      <Przycisk onClick={() => naAkcje(cel)}>{przycisk}</Przycisk>
    </div>
  );
}
