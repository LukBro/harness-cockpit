// Tabela capabilities: edycja, zapis i sprawdzenie komendy (HAR-194).
import { useRef, useState } from "react";
import { pobierzJson, type CapabilitiesProjektu, type WynikSprawdzenia, type ZmianaProjektu } from "../api";
import { Przycisk } from "../ui/Przycisk";

const STALE = ["typecheck", "test_narrow", "test_full", "lint", "security", "e2e"];

const STAN: Record<WynikSprawdzenia["stan"], { napis: string; klasa: string }> = {
  zaliczona: { napis: "działa", klasa: "text-ok" },
  niezaliczona: { napis: "nie działa", klasa: "text-fail" },
  limit_czasu: { napis: "przekroczony limit czasu", klasa: "text-wait" },
};

type NaZapis = (nazwa: string, komenda: string | undefined) => void;
type NaNieznany = (nazwa: string) => void;

type Tabela = { projektId: string; zapisane: Record<string, string>; nieznane: string[]; naZapis: NaZapis; naNieznany: NaNieznany };

export function TabelaCapability({ projektId, zapisane, nieznane, naZapis, naNieznany }: Tabela) {
  // Nazwy z pierwszego odczytu: usunieta komenda zostaje wierszem (z napisem "Zapisano").
  const [nazwy] = useState(() => [...new Set([...STALE, ...Object.keys(zapisane)])]);
  return (
    <div className="overflow-x-auto">
      <table className="w-full border-collapse text-left">
        <tbody>
          {nazwy.map((n) => (
            <Wiersz
              key={n}
              projektId={projektId}
              nazwa={n}
              zapisana={zapisane[n] ?? ""}
              nieznana={nieznane.includes(n)}
              naZapis={naZapis}
              naNieznany={naNieznany}
            />
          ))}
        </tbody>
      </table>
    </div>
  );
}

type PolaWiersza = { projektId: string; nazwa: string; zapisana: string; nieznana: boolean; naZapis: NaZapis; naNieznany: NaNieznany };

// `nieznana`: skutek zapisu nieznany, wiec `zapisana` moze nie byc tym, co jest w pliku.
function Wiersz({ projektId, nazwa, zapisana, nieznana, naZapis, naNieznany }: PolaWiersza) {
  const [szkic, setSzkic] = useState(zapisana);
  const [zapisuje, setZapisuje] = useState(false);
  const [sprawdzam, setSprawdzam] = useState(false);
  const [zapisano, setZapisano] = useState(false);
  const [blad, setBlad] = useState<string | null>(null);
  const [bladOdczytu, setBladOdczytu] = useState<string | null>(null);
  // `komenda`: wynik dotyczy tylko tej zapisanej komendy, dla ktorej go uzyskano.
  const [wynik, setWynik] = useState<(WynikSprawdzenia & { komenda: string }) | null>(null);
  const url = `/api/projects/${encodeURIComponent(projektId)}`;
  // Zapis w trakcie sprawdzenia uniewaznia je w calosci.
  const zapisy = useRef(0);
  // Wpisanego po zapisie lub sprawdzeniu nie nadpisuje odczyt, takze gdy rowna sie `zapisana`.
  const edytowane = useRef(false);
  const zmieniona = szkic !== zapisana;
  const odczytuje = nieznana && bladOdczytu === null;

  async function zapisz() {
    zapisy.current += 1;
    edytowane.current = false;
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
      naNieznany(nazwa);
      void odczytaj();
    } finally {
      setZapisuje(false);
    }
  }

  // Tylko klucz tego wiersza (spozniony odczyt nie cofa zapisow innych); wpisany szkic i blad zapisu zostaja.
  async function odczytaj() {
    setBladOdczytu(null);
    try {
      const odp = await pobierzJson<CapabilitiesProjektu>(url);
      if (!odp.capabilities) throw new Error("Nieczytelna odpowiedź kokpitu.");
      const nowa = Object.hasOwn(odp.capabilities, nazwa) ? odp.capabilities[nazwa] : undefined;
      naZapis(nazwa, nowa);
      setSzkic((s) => (s === zapisana && !edytowane.current ? (nowa ?? "") : s));
    } catch (e) {
      setBladOdczytu((e as Error).message);
    }
  }

  // Runner uruchamia komende z pliku z chwili sprawdzenia, wiec wynik przypisujemy dopiero po odczycie.
  async function sprawdz() {
    const sprawdzana = zapisana;
    const nr = zapisy.current;
    edytowane.current = false;
    setSprawdzam(true);
    setZapisano(false);
    setBlad(null);
    setWynik(null);
    try {
      let w: WynikSprawdzenia;
      try {
        w = await pobierzJson<WynikSprawdzenia>(`${url}/capabilities/${encodeURIComponent(nazwa)}/sprawdzenie`, "POST");
        if (!Object.hasOwn(STAN, w.stan)) throw new Error("Nieczytelny wynik sprawdzenia.");
      } catch (e) {
        if (zapisy.current === nr) setBlad((e as Error).message);
        return;
      }
      if (zapisy.current !== nr) return;
      try {
        const odp = await pobierzJson<CapabilitiesProjektu>(url);
        if (!odp.capabilities) throw new Error("Nieczytelna odpowiedź kokpitu.");
        if (zapisy.current !== nr) return;
        const nowa = Object.hasOwn(odp.capabilities, nazwa) ? odp.capabilities[nazwa] : undefined;
        if (nowa === sprawdzana) {
          setWynik({ ...w, komenda: sprawdzana });
          return;
        }
        naZapis(nazwa, nowa);
        setSzkic((s) => (s === sprawdzana && !edytowane.current ? (nowa ?? "") : s));
        setBlad("Komenda zmieniła się w pliku projektu — wynik pominięty.");
      } catch (e) {
        if (zapisy.current !== nr) return;
        setBladOdczytu((e as Error).message);
        naNieznany(nazwa);
      }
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
              edytowane.current = true;
              setSzkic(e.target.value);
              setZapisano(false);
              setBlad(null);
            }}
            className="min-w-[180px] flex-1 rounded-control border border-solid border-control-line bg-control-bg px-3 py-2 font-mono text-[13px] text-ink"
          />
          <Przycisk
            wariant="drugorzedny"
            aria-label={`Sprawdź ${nazwa}`}
            disabled={zmieniona || nieznana || zapisana === "" || sprawdzam || zapisuje}
            onClick={() => void sprawdz()}
          >
            Sprawdź
          </Przycisk>
          <Przycisk aria-label={`Zapisz ${nazwa}`} disabled={!zmieniona || zapisuje || odczytuje} onClick={() => void zapisz()}>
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
        {odczytuje && <p className="mb-0 text-muted">Odczytuję zapisaną komendę…</p>}
        {nieznana && bladOdczytu !== null && (
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <span className="text-fail">Nie wiadomo, jaka komenda jest zapisana: {bladOdczytu}</span>
            <Przycisk wariant="drugorzedny" aria-label={`Odczytaj ponownie ${nazwa}`} disabled={zapisuje} onClick={() => void odczytaj()}>
              Odczytaj ponownie
            </Przycisk>
          </div>
        )}
        {wynik && !nieznana && !zmieniona && wynik.komenda === zapisana && (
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
