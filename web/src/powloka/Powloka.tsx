// Powloka aplikacji wg makiety Main (HAR-192) i trasy na History API.
import { useEffect, useRef, useState, type ReactNode } from "react";
import { NaglowekSekcji } from "../ui/NaglowekSekcji";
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
  // Widok konta ("Ja") nie ma adresu; zamyka go kazda zmiana trasy.
  const [ja, setJa] = useState(false);
  // Otwarty run (?run=) wraca do adresu po powrocie do Workflowow.
  const zapytanie = useRef(adres === "/" ? window.location.search : "");

  useEffect(() => {
    const poCofnieciu = () => {
      setJa(false);
      setAdres(adresZPaska());
    };
    window.addEventListener("popstate", poCofnieciu);
    return () => window.removeEventListener("popstate", poCofnieciu);
  }, []);

  function idz(cel: Adres) {
    setJa(false);
    // Zapytanie poza Workflowami powstaje, gdy start runu skonczyl sie po zmianie sekcji.
    if (adresZPaska() === "/" || window.location.search) zapytanie.current = window.location.search;
    window.history.pushState(null, "", cel === "/" ? `/${zapytanie.current}` : cel);
    setAdres(cel);
  }

  function otworzRun(id: string, stepId?: string | null) {
    setJa(false);
    zapytanie.current = `?run=${encodeURIComponent(id)}${stepId ? `&step_id=${encodeURIComponent(stepId)}` : ""}`;
    window.history.pushState(null, "", `/${zapytanie.current}`);
    setAdres("/");
  }

  // Porzucony run nie moze wrocic do adresu, takze gdy start padl po zmianie sekcji.
  function zapomnijRun() {
    zapytanie.current = "";
  }

  return { adres, idz, otworzRun, zapomnijRun, ja, pokazJa: () => setJa(true) };
}

export function Powloka({
  adres,
  idz,
  ja,
  pokazJa,
  email,
  belka,
  konto,
  licznik,
  alert,
  children,
}: {
  adres: Adres;
  idz: (a: Adres) => void;
  ja: boolean;
  pokazJa: () => void;
  email: string;
  belka: ReactNode;
  konto: ReactNode;
  // Nieprzeczytane powiadomienia przy "Runy".
  licznik: number;
  alert: ReactNode;
  children: ReactNode;
}) {
  return (
    // Dlugie identyfikatory i sciezki lamia sie zamiast rozpychac strone na telefonie (HAR-213).
    <div className="min-h-screen [overflow-wrap:anywhere] md:flex">
      <div className="flex flex-col bg-nav max-md:hidden md:w-[220px] md:flex-none">
        <div data-testid="pasek-boczny" className="w-[220px] bg-nav py-5">
          <div className="px-5 pb-6 text-[15px] font-semibold tracking-tight text-nav-strong">Harness Cockpit</div>
          <Nawigacja adres={ja ? null : adres} idz={idz} licznik={licznik} />
        </div>
        <button
          type="button"
          data-testid="wejscie-w-konto"
          aria-current={ja ? "page" : undefined}
          onClick={pokazJa}
          className={cn(
            "mt-auto box-border w-full cursor-pointer border-0 px-5 py-4 text-left font-sans text-[13px] [overflow-wrap:anywhere] focus-visible:-outline-offset-2 focus-visible:outline-nav-active-bar",
            ja ? "bg-nav-active-bg text-nav-strong" : "bg-transparent text-nav-text",
          )}
        >
          {email}
        </button>
      </div>
      <div className="flex min-w-0 flex-1 flex-col">
        {/* Poza ukrywanymi widokami: ostrzezenie widac takze w widoku konta. */}
        {alert}
        {/* Oba widoki zostaja zamontowane: Builder i formularze nie gubia wpisanej tresci. */}
        <div className={cn("min-w-0 flex-1 p-4 pb-20 md:p-7", !ja && "hidden")}>
          <NaglowekSekcji tytul="Konto" />
          {konto}
        </div>
        <div className={cn("flex min-w-0 flex-1 flex-col", ja && "hidden")}>
          <BelkaGorna>{belka}</BelkaGorna>
          <div data-testid="tresc" className="flex-1 bg-ground p-4 pb-20 md:p-7">
            {children}
          </div>
        </div>
      </div>
      <DolnyPasek adres={adres} ja={ja} idz={idz} pokazJa={pokazJa} licznik={licznik} />
    </div>
  );
}
