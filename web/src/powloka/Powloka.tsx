// Powloka aplikacji wg makiety Main (HAR-192) i trasy na History API.
import { useEffect, useRef, useState, type ReactNode } from "react";
import { cn } from "../ui/Przycisk";
import { BelkaGorna } from "./BelkaGorna";
import { DolnyPasek, Nawigacja, SEKCJE, type Adres } from "./Nawigacja";

// Koncowy ukosnik dopisuje serwer plikow przy wejsciu wprost; nieznany adres to Workflowy.
function adresZPaska(): Adres {
  const sciezka = window.location.pathname.replace(/\/+$/, "") || "/";
  return SEKCJE.find((s) => s.adres === sciezka)?.adres ?? "/";
}

export function useTrasa() {
  const [adres, setAdres] = useState<Adres>(adresZPaska);
  // Otwarty run (?run=) wraca do adresu po powrocie do Workflowow.
  const zapytanie = useRef(adres === "/" ? window.location.search : "");

  useEffect(() => {
    const poCofnieciu = () => setAdres(adresZPaska());
    window.addEventListener("popstate", poCofnieciu);
    return () => window.removeEventListener("popstate", poCofnieciu);
  }, []);

  function idz(cel: Adres) {
    // Zapytanie poza Workflowami powstaje, gdy start runu skonczyl sie po zmianie sekcji.
    if (adresZPaska() === "/" || window.location.search) zapytanie.current = window.location.search;
    window.history.pushState(null, "", cel === "/" ? `/${zapytanie.current}` : cel);
    setAdres(cel);
  }

  function otworzRun(id: string, stepId?: string | null) {
    zapytanie.current = `?run=${encodeURIComponent(id)}${stepId ? `&step_id=${encodeURIComponent(stepId)}` : ""}`;
    window.history.pushState(null, "", `/${zapytanie.current}`);
    setAdres("/");
  }

  // Porzucony run nie moze wrocic do adresu, takze gdy start padl po zmianie sekcji.
  function zapomnijRun() {
    zapytanie.current = "";
  }

  return { adres, idz, otworzRun, zapomnijRun };
}

export function Powloka({
  adres,
  idz,
  belka,
  konto,
  licznik,
  children,
}: {
  adres: Adres;
  idz: (a: Adres) => void;
  belka: ReactNode;
  konto: ReactNode;
  // Nieprzeczytane powiadomienia przy "Runy".
  licznik: number;
  children: ReactNode;
}) {
  // "Ja" istnieje tylko na telefonie; na desktopie konto stoi stale pod nawigacja.
  const [ja, setJa] = useState(false);
  useEffect(() => {
    const zamknijJa = () => setJa(false);
    window.addEventListener("popstate", zamknijJa);
    return () => window.removeEventListener("popstate", zamknijJa);
  }, []);
  const przejdz = (a: Adres) => {
    setJa(false);
    idz(a);
  };
  return (
    // Dlugie identyfikatory i sciezki lamia sie zamiast rozpychac strone na telefonie (HAR-213).
    <div className="min-h-screen [overflow-wrap:anywhere] md:flex">
      <div className={cn("flex flex-col bg-nav md:w-[220px] md:flex-none", !ja && "max-md:hidden", ja && "max-md:min-h-screen")}>
        <div data-testid="pasek-boczny" className="w-[220px] bg-nav py-5 max-md:hidden">
          <div className="px-5 pb-6 text-[15px] font-semibold tracking-tight text-nav-strong">Harness Cockpit</div>
          <Nawigacja adres={adres} idz={przejdz} licznik={licznik} />
        </div>
        <div className="konto px-5 pb-5 text-[13px] max-md:pt-5 max-md:pb-20 md:mt-auto">{konto}</div>
      </div>
      <div className={cn("flex min-w-0 flex-1 flex-col", ja && "max-md:hidden")}>
        <BelkaGorna>{belka}</BelkaGorna>
        <div data-testid="tresc" className="flex-1 bg-ground p-4 pb-20 md:p-7">
          {children}
        </div>
      </div>
      <DolnyPasek adres={adres} ja={ja} idz={przejdz} pokazJa={() => setJa(true)} licznik={licznik} />
    </div>
  );
}
