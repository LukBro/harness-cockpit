import { useEffect, useState } from "react";
import type { OdpowiedzWalidacji, RunNaLiscie, WorkflowNaLiscie } from "../api";
import { fetchZSesja } from "../Konto";
import { Kafelek } from "../ui/Kafelek";
import { Przycisk } from "../ui/Przycisk";
import { RamkaOstrzezenia } from "../ui/RamkaOstrzezenia";
import { napisStatusuRunu } from "../WidokRunu";

// "nieznany" to nie "nigdy": blad pobrania albo pelna lista nie dowodza braku runu.
export type OstatniRun = RunNaLiscie | "ladowanie" | "nieznany" | "nigdy";

const BEZ_POWODU = "Nie udało się pobrać powodu blokady.";

// Komunikaty walidatora o poziomie "blad"; wywolywac tylko dla workflow z bledami.
function PowodBlokady({ nazwa, projektId }: { nazwa: string; projektId: string }) {
  const [powody, setPowody] = useState<string[] | null>(null);

  useEffect(() => {
    let anulowano = false;
    (async () => {
      let wynik = [BEZ_POWODU];
      try {
        const r = await fetchZSesja(`/api/workflows/${encodeURIComponent(nazwa)}/validate?project=${encodeURIComponent(projektId)}`);
        if (r.ok) {
          const odp: OdpowiedzWalidacji = await r.json();
          const bledy = odp.problemy.filter((p) => p.poziom === "blad").map((p) => `${p.krok === null ? "cały plik" : `krok ${p.krok}`}: ${p.komunikat}`);
          wynik = bledy.length > 0 ? bledy : ["Walidacja nie zwraca już błędów. Odśwież listę."];
        }
      } catch {
        // zostaje BEZ_POWODU
      }
      if (!anulowano) setPowody(wynik);
    })();
    return () => {
      anulowano = true;
    };
  }, [nazwa, projektId]);

  return (
    <RamkaOstrzezenia>
      {powody === null && "Ładowanie powodu blokady…"}
      {powody?.map((p, i) => (
        <span key={i} className="block">
          {p}
        </span>
      ))}
    </RamkaOstrzezenia>
  );
}

function StanRunu({ run }: { run: OstatniRun }) {
  if (run === "ladowanie") return <p className="m-0 text-muted">Ostatni run: ładowanie…</p>;
  if (run === "nieznany") return <p className="m-0 text-muted">Ostatni run: stan nieznany</p>;
  if (run === "nigdy") return <p className="m-0 text-muted">Ostatni run: nigdy uruchamiany</p>;
  return (
    <p className="m-0 text-muted">
      Ostatni run: {napisStatusuRunu(run.status)}
      {" · "}
      <time dateTime={run.created_at}>{run.created_at.slice(0, 16).replace("T", " ")} UTC</time>
    </p>
  );
}

export function KafelekWorkflowu({
  workflow: { name, liczba_krokow, liczba_bledow },
  projektId,
  ostatniRun,
  opisBrakuApi,
  uruchom,
  otworzBuilder,
}: {
  workflow: WorkflowNaLiscie;
  projektId: string;
  ostatniRun: OstatniRun;
  // id elementu z wyjasnieniem, czemu akcje sa wylaczone.
  opisBrakuApi: string;
  uruchom: (nazwa: string) => void;
  otworzBuilder: (nazwa: string) => void;
}) {
  return (
    <article aria-label={`Workflow ${name}`} className="min-w-0">
      <Kafelek>
        <div className="flex flex-col gap-2.5">
          <h3 className="m-0 text-[15px] font-semibold">{name}</h3>
          <p className="m-0 text-muted">Kroki: {liczba_krokow}</p>
          <StanRunu run={ostatniRun} />
          {liczba_bledow > 0 && <PowodBlokady nazwa={name} projektId={projektId} />}
          <div className="flex flex-wrap items-center gap-2">
            <Przycisk aria-label={`Uruchom workflow ${name}`} disabled={liczba_bledow > 0} onClick={() => uruchom(name)}>
              Uruchom
            </Przycisk>
            <a
              href="/builder"
              aria-label={liczba_bledow > 0 ? `Napraw w Builderze: ${name}` : `Otwórz ${name} w Builderze`}
              onClick={(e) => {
                // Klik z modyfikatorem zostaje przegladarce (nowa karta).
                if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
                e.preventDefault();
                otworzBuilder(name);
              }}
            >
              {liczba_bledow > 0 ? "Napraw w Builderze" : "Otwórz w Builderze"}
            </a>
          </div>
          <div className="flex flex-wrap gap-2">
            {["Eksportuj", "Duplikuj", "Usuń"].map((akcja) => (
              <Przycisk key={akcja} wariant="drugorzedny" disabled aria-label={`${akcja} workflow ${name}`} aria-describedby={opisBrakuApi}>
                {akcja}
              </Przycisk>
            ))}
          </div>
        </div>
      </Kafelek>
    </article>
  );
}
