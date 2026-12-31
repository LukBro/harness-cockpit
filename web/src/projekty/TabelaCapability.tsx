// Tabela capabilities: edycja, zapis i sprawdzenie komendy (HAR-194).
import { useState } from "react";
import { pobierzJson, type CapabilitiesProjektu, type WynikSprawdzenia, type ZmianaProjektu } from "../api";
import { Przycisk } from "../ui/Przycisk";

const STALE = ["typecheck", "test_narrow", "test_full", "lint", "security", "e2e"];

const STAN: Record<WynikSprawdzenia["stan"], { napis: string; klasa: string }> = {
  zaliczona: { napis: "działa", klasa: "text-ok" },
  niezaliczona: { napis: "nie działa", klasa: "text-fail" },
  limit_czasu: { napis: "przekroczony limit czasu", klasa: "text-wait" },
};

type NaZapis = (nazwa: string, komenda: string | undefined) => void;

export function TabelaCapability({ projektId, zapisane, naZapis }: { projektId: string; zapisane: Record<string, string>; naZapis: NaZapis }) {
  // Nazwy z pierwszego odczytu: usunieta komenda zostaje wierszem (z napisem "Zapisano").
  const [nazwy] = useState(() => [...new Set([...STALE, ...Object.keys(zapisane)])]);
  return (
    <div className="overflow-x-auto">
      <table className="w-full border-collapse text-left">
        <tbody>
          {nazwy.map((n) => (
            <Wiersz key={n} projektId={projektId} nazwa={n} zapisana={zapisane[n] ?? ""} naZapis={naZapis} />
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Wiersz({ projektId, nazwa, zapisana, naZapis }: { projektId: string; nazwa: string; zapisana: string; naZapis: NaZapis }) {
  const [szkic, setSzkic] = useState(zapisana);
  const [zapisuje, setZapisuje] = useState(false);
  const [sprawdzam, setSprawdzam] = useState(false);
  const [zapisano, setZapisano] = useState(false);
  const [blad, setBlad] = useState<string | null>(null);
  // `komenda`: wynik dotyczy tylko tej zapisanej komendy, dla ktorej go uzyskano.
  const [wynik, setWynik] = useState<(WynikSprawdzenia & { komenda: string }) | null>(null);
  const url = `/api/projects/${encodeURIComponent(projektId)}`;
  const zmieniona = szkic !== zapisana;

  async function zapisz() {
    setZapisuje(true);
    setZapisano(false);
    setBlad(null);
    setWynik(null);
    try {
      const zmiana: ZmianaProjektu = { capabilities: { [nazwa]: szkic === "" ? null : szkic } };
      const odp = await pobierzJson<CapabilitiesProjektu>(url, "PATCH", zmiana);
      if (!odp.capabilities) throw new Error("Nieczytelna odpowiedź kokpitu.");
      const nowa = Object.hasOwn(odp.capabilities, nazwa) ? odp.capabilities[nazwa] : undefined;
      setSzkic(nowa ?? "");
      naZapis(nazwa, nowa);
      setZapisano(true);
    } catch (e) {
      setBlad((e as Error).message);
    } finally {
      setZapisuje(false);
    }
  }

  async function sprawdz() {
    setSprawdzam(true);
    setZapisano(false);
    setBlad(null);
    setWynik(null);
    try {
      const w = await pobierzJson<WynikSprawdzenia>(`${url}/capabilities/${encodeURIComponent(nazwa)}/sprawdzenie`, "POST");
      if (!Object.hasOwn(STAN, w.stan)) throw new Error("Nieczytelny wynik sprawdzenia.");
      setWynik({ ...w, komenda: zapisana });
    } catch (e) {
      setBlad((e as Error).message);
    } finally {
      setSprawdzam(false);
    }
  }

  const kod = wynik && (wynik.kod_wyjscia === null ? "brak kodu wyjścia" : `kod wyjścia ${wynik.kod_wyjscia}`);
  return (
    <tr className="border-0 border-b border-solid border-line align-top">
      <th scope="row" className="py-3 pr-3 font-mono text-[12px] font-medium">
        {nazwa}
      </th>
      <td className="py-2">
        <div className="flex flex-wrap items-center gap-2">
          <input
            aria-label={`Komenda ${nazwa}`}
            value={szkic}
            readOnly={zapisuje}
            onChange={(e) => {
              setSzkic(e.target.value);
              setZapisano(false);
              setBlad(null);
            }}
            className="min-w-[180px] flex-1 rounded-control border border-solid border-control-line bg-control-bg px-3 py-2 font-mono text-[13px] text-ink"
          />
          <Przycisk
            wariant="drugorzedny"
            aria-label={`Sprawdź ${nazwa}`}
            disabled={zmieniona || zapisana === "" || sprawdzam || zapisuje}
            onClick={() => void sprawdz()}
          >
            Sprawdź
          </Przycisk>
          <Przycisk aria-label={`Zapisz ${nazwa}`} disabled={!zmieniona || zapisuje} onClick={() => void zapisz()}>
            Zapisz
          </Przycisk>
        </div>
        {sprawdzam && <p className="mb-0 text-muted">Sprawdzam…</p>}
        {zapisano && !zmieniona && <p className="mb-0 text-ok">Zapisano</p>}
        {blad && (
          <p role="alert" className="mb-0 text-fail">
            {blad}
          </p>
        )}
        {wynik && wynik.komenda === zapisana && (
          <div className="mt-2">
            <div className="flex flex-wrap gap-3">
              <span className={STAN[wynik.stan].klasa}>{STAN[wynik.stan].napis}</span>
              <span className="text-muted">{kod}</span>
              {wynik.powod && wynik.powod !== kod && <span className="text-muted">{wynik.powod}</span>}
            </div>
            {wynik.wyjscie && (
              <pre className="mb-0 max-h-[240px] overflow-auto whitespace-pre-wrap rounded-control bg-ground p-2 font-mono text-[12px]">{wynik.wyjscie}</pre>
            )}
          </div>
        )}
      </td>
    </tr>
  );
}
