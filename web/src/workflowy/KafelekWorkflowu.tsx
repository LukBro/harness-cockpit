import { useEffect, useState } from "react";
import type { DuplikatIn, OdpowiedzWalidacji, RunNaLiscie, WorkflowNaLiscie } from "../api";
import { fetchZSesja } from "../Konto";
import { Kafelek } from "../ui/Kafelek";
import { PanelBoczny } from "../ui/PanelBoczny";
import { Przycisk } from "../ui/Przycisk";
import { RamkaOstrzezenia } from "../ui/RamkaOstrzezenia";
import { napisStatusuRunu } from "../WidokRunu";
import { Blad, POLE, post, zadanie } from "./ImportWorkflowu";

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
        } else {
          const detail = (await r.json())?.detail;
          if (typeof detail === "string") wynik = [detail];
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

// Eksport, duplikat i usuniecie (HAR-282).
function AkcjePliku({ name, projektId, odswiez }: { name: string; projektId: string; odswiez: () => void }) {
  const [panel, setPanel] = useState<"duplikuj" | "usun" | null>(null);
  const [kopia, setKopia] = useState("");
  const [blad, setBlad] = useState<string | null>(null);
  const [zajety, setZajety] = useState(false);
  const adres = (akcja = "") => `/api/workflows/${encodeURIComponent(name)}${akcja}?project=${encodeURIComponent(projektId)}`;

  async function wykonaj(akcja: () => Promise<void>) {
    setZajety(true);
    setBlad(null);
    try {
      await akcja();
    } catch (e) {
      setBlad((e as Error).message);
    } finally {
      setZajety(false);
    }
  }

  const eksportuj = () =>
    wykonaj(async () => {
      const url = URL.createObjectURL(await (await zadanie(adres("/export"))).blob());
      const a = document.createElement("a");
      a.href = url;
      a.download = `${name}.workflow.json`;
      a.click();
      URL.revokeObjectURL(url);
    });

  const usun = () =>
    wykonaj(async () => {
      await zadanie(adres(), { method: "DELETE" });
      odswiez();
    });

  const duplikuj = () =>
    wykonaj(async () => {
      const cialo: DuplikatIn = { new_name: kopia };
      await zadanie(adres("/duplicate"), post(cialo));
      odswiez();
    });

  function otworz(nowy: "duplikuj" | "usun") {
    setKopia("");
    setBlad(null);
    setPanel(nowy);
  }
  const zamknij = () => setPanel(null);

  return (
    <>
      <div className="flex flex-wrap gap-2">
        <Przycisk wariant="drugorzedny" disabled={zajety} aria-label={`Eksportuj workflow ${name}`} onClick={() => void eksportuj()}>
          Eksportuj
        </Przycisk>
        <Przycisk wariant="drugorzedny" aria-label={`Duplikuj workflow ${name}`} onClick={() => otworz("duplikuj")}>
          Duplikuj
        </Przycisk>
        <Przycisk wariant="drugorzedny" aria-label={`Usuń workflow ${name}`} onClick={() => otworz("usun")}>
          Usuń
        </Przycisk>
      </div>
      {panel === null && <Blad tresc={blad} />}
      <PanelBoczny otwarty={panel === "duplikuj"} tytul={`Duplikuj workflow ${name}`} onZamknij={zamknij}>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void duplikuj();
          }}
        >
          <label className="block">
            Nazwa kopii
            <input className={POLE} value={kopia} onChange={(e) => setKopia(e.target.value)} />
          </label>
          {panel === "duplikuj" && <Blad tresc={blad} />}
          <div className="flex flex-wrap gap-2">
            <Przycisk type="submit" disabled={zajety || kopia === ""}>
              Utwórz kopię
            </Przycisk>
            <Przycisk wariant="tekstowy" onClick={zamknij}>
              Anuluj
            </Przycisk>
          </div>
        </form>
      </PanelBoczny>
      <PanelBoczny otwarty={panel === "usun"} tytul={`Usunąć workflow ${name}?`} onZamknij={zamknij}>
        <p>Plik .cockpit/workflows/{name}.yaml zostanie skasowany z repozytorium. Niezacommitowanych zmian nie da się odzyskać.</p>
        {panel === "usun" && <Blad tresc={blad} />}
        <div className="flex flex-wrap gap-2">
          <Przycisk disabled={zajety} onClick={() => void usun()}>
            Usuń plik
          </Przycisk>
          <Przycisk wariant="tekstowy" onClick={zamknij}>
            Anuluj
          </Przycisk>
        </div>
      </PanelBoczny>
    </>
  );
}

export function KafelekWorkflowu({
  workflow: { name, liczba_krokow, liczba_bledow },
  projektId,
  ostatniRun,
  odswiez,
  uruchom,
  otworzBuilder,
}: {
  workflow: WorkflowNaLiscie;
  projektId: string;
  ostatniRun: OstatniRun;
  odswiez: () => void;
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
          <AkcjePliku name={name} projektId={projektId} odswiez={odswiez} />
        </div>
      </Kafelek>
    </article>
  );
}
