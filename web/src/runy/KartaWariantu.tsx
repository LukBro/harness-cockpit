import type { WariantKonsensusu } from "../api";
import { opisOffline } from "../WidokRunu";
import { useArtefakt, WynikArtefaktu } from "./PanelRunu";

export const BRAK_DANYCH = "brak danych";

export function KartaWariantu({ runId, wariant, offline }: { runId: string; wariant: WariantKonsensusu; offline: boolean }) {
  // Osobny podglad na karte: spozniona odpowiedz jednego wariantu nie trafi pod drugi.
  const { plik, blad, ladowanie, pokaz } = useArtefakt(runId);
  const { sciezka } = wariant;
  return (
    <div
      data-wariant={wariant.agent_id}
      style={{
        border: `1px solid ${wariant.odstaje === true ? "var(--attention)" : "var(--line-strong)"}`,
        borderRadius: 6,
        padding: 8,
        minWidth: 0,
        overflowWrap: "anywhere",
      }}
    >
      <b>{wariant.agent_id}</b>
      {wariant.odstaje === true && <b style={{ color: "var(--attention)" }}> · odstaje</b>}
      <div>Model: {wariant.model ?? BRAK_DANYCH}</div>
      <div>Werdykt: {wariant.werdykt ?? BRAK_DANYCH}</div>
      <div>Powód: {wariant.powod ?? BRAK_DANYCH}</div>
      <div>
        Artefakt:{" "}
        {sciezka === null ? (
          BRAK_DANYCH
        ) : (
          <button type="button" onClick={() => void pokaz(sciezka)} disabled={offline || ladowanie} {...opisOffline(offline)}>
            {sciezka}
          </button>
        )}
        {ladowanie && " Wczytuję…"}
      </div>
      <WynikArtefaktu plik={plik} blad={blad} />
    </div>
  );
}
