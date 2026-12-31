// Import workflow z pliku eksportu (HAR-282): najpierw braki, zapis dopiero po potwierdzeniu.
import { useState } from "react";
import type { BrakiImportu, EksportWorkflowu, ImportWorkflowuIn } from "../api";
import { fetchZSesja } from "../Konto";
import { PanelBoczny } from "../ui/PanelBoczny";
import { Przycisk } from "../ui/Przycisk";

export const POLE = "mt-1 mb-3 box-border block w-full rounded-control border border-solid border-control-line bg-panel p-2 text-ink";

// Odpowiedz inna niz sukces albo brak polaczenia = Error z napisem dla czlowieka.
export async function zadanie(url: string, init?: RequestInit): Promise<Response> {
  const r = await fetchZSesja(url, init).catch(() => {
    throw new Error("brak połączenia z kokpitem");
  });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null))?.detail;
    throw new Error(typeof detail === "string" ? detail : `błąd ${r.status}`);
  }
  return r;
}

export const post = (cialo: unknown): RequestInit => ({
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(cialo),
});

export function Blad({ tresc }: { tresc: string | null }) {
  if (tresc === null) return null;
  return (
    <p role="alert" className="text-fail">
      {tresc}
    </p>
  );
}

// null = to nie jest plik eksportu. Zwraca tylko pola, ktore przyjmuje API.
function odczytajEksport(tekst: string): EksportWorkflowu | null {
  let d;
  try {
    d = JSON.parse(tekst);
  } catch {
    return null;
  }
  if (typeof d?.name !== "string" || typeof d.tresc !== "string" || !Array.isArray(d.skille)) return null;
  const skille: unknown[] = d.skille;
  const poprawne = skille.every((s) => {
    const skill = s as { id?: unknown; nazwa?: unknown } | null;
    return typeof skill?.id === "string" && typeof skill.nazwa === "string";
  });
  if (!poprawne) return null;
  return { name: d.name, tresc: d.tresc, skille: (skille as EksportWorkflowu["skille"]).map(({ id, nazwa }) => ({ id, nazwa })) };
}

function Formularz({ projektId, zapisano, anuluj }: { projektId: string; zapisano: () => void; anuluj: () => void }) {
  const [plik, setPlik] = useState<EksportWorkflowu | null>(null);
  const [nazwa, setNazwa] = useState("");
  const [braki, setBraki] = useState<BrakiImportu["braki"] | null>(null);
  const [blad, setBlad] = useState<string | null>(null);
  const [zajety, setZajety] = useState(false);
  const projekt = `project=${encodeURIComponent(projektId)}`;

  async function wybierz(wybrany: File | undefined) {
    setPlik(null);
    setNazwa("");
    setBraki(null);
    setBlad(null);
    if (!wybrany) return;
    const dane = odczytajEksport(await wybrany.text().catch(() => ""));
    if (dane === null) return setBlad("To nie jest plik eksportu workflow.");
    setPlik(dane);
    setNazwa(dane.name);
  }

  async function wyslij(akcja: (cialo: ImportWorkflowuIn) => Promise<void>) {
    if (plik === null) return;
    setZajety(true);
    setBlad(null);
    try {
      await akcja({ ...plik, name: nazwa });
    } catch (e) {
      setBlad((e as Error).message);
    } finally {
      setZajety(false);
    }
  }

  const sprawdz = () =>
    wyslij(async (cialo) => {
      const r = await zadanie(`/api/workflow-import/check?${projekt}`, post(cialo));
      setBraki(((await r.json()) as BrakiImportu).braki);
    });

  const zapisz = () =>
    wyslij(async (cialo) => {
      await zadanie(`/api/workflow-import?${projekt}`, post(cialo));
      zapisano();
    });

  return (
    <>
      {/* Pola zablokowane na czas zadania: wynik nie moze dotyczyc innych danych niz widoczne. */}
      <label className="block">
        Plik eksportu
        <input type="file" accept=".json,application/json" className={POLE} disabled={zajety} onChange={(e) => void wybierz(e.target.files?.[0])} />
      </label>
      <label className="block">
        Nazwa w projekcie
        <input
          className={POLE}
          value={nazwa}
          disabled={zajety}
          onChange={(e) => {
            setNazwa(e.target.value);
            setBraki(null);
            setBlad(null);
          }}
        />
      </label>
      <Blad tresc={blad} />
      {zajety && (
        <p role="status" className="text-muted">
          Czekam na odpowiedź runnera…
        </p>
      )}
      {braki !== null && braki.length === 0 && <p>Projekt ma wszystkie skille, do których odwołuje się workflow.</p>}
      {braki !== null && braki.length > 0 && (
        <>
          <p>Brakujące skille</p>
          <ul>
            {braki.map((b) => (
              <li key={b.id}>
                {b.nazwa}: {b.globalny ? "jest w rejestrze globalnym — można skopiować do .cockpit/skills projektu" : "nie ma go nigdzie"}
              </li>
            ))}
          </ul>
        </>
      )}
      <div className="flex flex-wrap gap-2">
        <Przycisk wariant="drugorzedny" disabled={zajety || plik === null || nazwa === ""} onClick={() => void sprawdz()}>
          Sprawdź braki
        </Przycisk>
        {braki !== null && (
          <Przycisk disabled={zajety} onClick={() => void zapisz()}>
            Zapisz w projekcie
          </Przycisk>
        )}
        <Przycisk wariant="tekstowy" onClick={anuluj}>
          Anuluj
        </Przycisk>
      </div>
    </>
  );
}

export function ImportWorkflowu({ projektId, wylaczony, odswiez }: { projektId: string; wylaczony: boolean; odswiez: () => void }) {
  const [otwarty, setOtwarty] = useState(false);
  const zamknij = () => setOtwarty(false);

  return (
    <>
      <Przycisk wariant="drugorzedny" className="mb-4" disabled={wylaczony} onClick={() => setOtwarty(true)}>
        Importuj workflow
      </Przycisk>
      <PanelBoczny otwarty={otwarty} tytul="Import workflow" onZamknij={zamknij}>
        {otwarty && (
          <Formularz
            projektId={projektId}
            anuluj={zamknij}
            zapisano={() => {
              zamknij();
              odswiez();
            }}
          />
        )}
      </PanelBoczny>
    </>
  );
}
