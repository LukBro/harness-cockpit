import { useEffect, useState } from "react";
import { fetchZSesja } from "../Konto";
import { pobierzJson, type Artefakt, type KrokRunu, type SumaZuzycia } from "../api";
import { opisOffline, type StanRunnera } from "../WidokRunu";

const NIERAPORTOWANE = "nieraportowane";
const KOMUNIKAT_ARTEFAKTY_OFFLINE = "Artefakty niedostępne: runner offline";

// Suma calego runu z backendu. Brak pomiaru to nigdy 0; tylko `pelna` moze wygladac jak pelny wynik.
function pomiar(
  suma: SumaZuzycia | "blad" | null,
  wartosci: (s: SumaZuzycia) => (number | null)[],
  napis: (liczba: number) => string,
): string {
  if (suma === null) return "wczytuję…";
  if (suma === "blad") return "nie udało się pobrać";
  if (suma.stan === "brak_uprawnien") return "brak uprawnień";
  if (suma.stan === "nieraportowane") return NIERAPORTOWANE;
  const pola = wartosci(suma);
  const znane = pola.filter((w) => w != null);
  const wynik = znane.length ? napis(znane.reduce((a, b) => a + b, 0)) : NIERAPORTOWANE;
  // Nieznany stan (nowszy backend) trafia tutaj, nigdy do pelnej.
  if (suma.stan !== "pelna") return `${wynik} (suma niepełna: część zużycia nieraportowana albo run trwa)`;
  // `pelna` to koszt i tokeny w obu kierunkach u kazdej skladowej.
  return wynik;
}

// Kwota ponizej centa nie moze wygladac jak zmierzone zero.
const napisKosztu = (suma: number) => `$${suma.toFixed(suma > 0 && suma < 0.01 ? 4 : 2)}`;

// session_id przychodzi od runnera, a komenda trafia do terminala: tylko bezpieczne znaki,
// i bez "-" na poczatku, bo CLI przeczytaloby go jako flage.
const BEZPIECZNA_SESJA = /^[A-Za-z0-9][A-Za-z0-9_-]*$/;

export function PanelRunu({
  runId,
  status,
  kroki,
  stanRunnera,
  przerwij,
  przerywam,
  bladPrzerwania,
}: {
  runId: string;
  status: string;
  kroki: KrokRunu[];
  stanRunnera: StanRunnera;
  przerwij: () => void;
  przerywam: boolean;
  bladPrzerwania: string | null;
}) {
  const [potwierdzam, setPotwierdzam] = useState(false);
  const [kopia, setKopia] = useState<string | null>(null);
  const sesje = [...new Set(kroki.map((k) => k.session_id))].filter((s): s is string => !!s && BEZPIECZNA_SESJA.test(s));
  const [suma, setSuma] = useState<SumaZuzycia | "blad" | null>(null);

  // `kroki` to nowa tablica po kazdym pobraniu runu, wiec suma odswieza sie razem z widokiem.
  useEffect(() => {
    let nieaktualne = false;
    pobierzJson<SumaZuzycia>(`/api/runs/${encodeURIComponent(runId)}/zuzycie`).then(
      (s) => !nieaktualne && setSuma(s),
      () => !nieaktualne && setSuma("blad"),
    );
    return () => {
      nieaktualne = true;
    };
  }, [runId, kroki]);
  const szacunek = suma && suma !== "blad" && suma.stan !== "brak_uprawnien" ? suma : null;

  async function kopiuj(komenda: string) {
    try {
      // poza https i localhost navigator.clipboard nie istnieje: tez trafia do catch
      await navigator.clipboard.writeText(komenda);
      setKopia("Skopiowano.");
    } catch {
      setKopia("Nie można skopiować automatycznie. Zaznacz komendę i skopiuj ją ręcznie.");
    }
  }

  return (
    <section aria-label="Panel runu" style={{ border: "1px solid var(--line-strong)", borderRadius: 6, padding: 8, margin: "16px 0" }}>
      <h2 style={{ fontSize: 16, margin: "0 0 8px" }}>Panel runu</h2>
      <div data-pomiar="koszt">Koszt: {pomiar(suma, (s) => [s.cost_usd], napisKosztu)}</div>
      <div data-pomiar="tokeny">Tokeny: {pomiar(suma, (s) => [s.tokens_in, s.tokens_out], String)}</div>
      {szacunek && (
        <div data-pomiar="szacunek" style={{ color: "var(--muted)" }}>
          Szacunek z cennika (nie pomiar; może obejmować tylko część kroków):{" "}
          {szacunek.cost_estimate_usd == null ? "brak" : napisKosztu(szacunek.cost_estimate_usd)}
        </div>
      )}
      {sesje.map((sesja) => (
        <p key={sesja}>
          <code>{`claude --resume ${sesja}`}</code>{" "}
          <button type="button" onClick={() => void kopiuj(`claude --resume ${sesja}`)}>
            Kopiuj komendę
          </button>
        </p>
      ))}
      {kopia && <p style={{ color: "var(--muted)" }}>{kopia}</p>}
      <PodgladArtefaktu runId={runId} stanRunnera={stanRunnera} />
      {(status === "running" || status === "waiting") &&
        (potwierdzam ? (
          <p>
            Przerwać ten run? Tego nie można cofnąć.{" "}
            <button
              type="button"
              disabled={przerywam}
              onClick={() => {
                setPotwierdzam(false);
                przerwij();
              }}
            >
              Potwierdź przerwanie
            </button>{" "}
            <button type="button" onClick={() => setPotwierdzam(false)}>
              Rezygnuję
            </button>
          </p>
        ) : (
          <p>
            <button type="button" disabled={przerywam} onClick={() => setPotwierdzam(true)}>
              Przerwij run
            </button>
          </p>
        ))}
      {bladPrzerwania && (
        <p role="alert" style={{ color: "var(--fail)" }}>
          {bladPrzerwania}
        </p>
      )}
    </section>
  );
}

// Odczyt pliku z katalogu runu; wspolny dla panelu runu i kart wariantow (HAR-215).
export function useArtefakt(runId: string) {
  const [plik, setPlik] = useState<Artefakt | null>(null);
  const [blad, setBlad] = useState<string | null>(null);
  const [ladowanie, setLadowanie] = useState(false);

  async function pokaz(sciezka: string) {
    setPlik(null);
    setBlad(null);
    const czesci = sciezka.trim().split("/");
    // encodeURIComponent nie koduje kropek: "." i ".." przegladarka zwinelaby na inna trase.
    if (czesci.some((c) => c === "." || c === "..")) {
      setBlad("Ścieżka nie może zawierać „.” ani „..”.");
      return;
    }
    setLadowanie(true);
    try {
      const r = await fetchZSesja(`/api/runs/${encodeURIComponent(runId)}/artifacts/${czesci.map(encodeURIComponent).join("/")}`);
      const dane = await r.json().catch(() => null);
      if (r.ok && typeof dane?.text === "string") setPlik(dane as Artefakt);
      else setBlad(typeof dane?.detail === "string" ? dane.detail : `błąd ${r.status}`);
    } catch {
      setBlad("kokpit nie odpowiada");
    } finally {
      setLadowanie(false);
    }
  }

  return { plik, blad, ladowanie, pokaz };
}

export function WynikArtefaktu({ plik, blad }: { plik: Artefakt | null; blad: string | null }) {
  return (
    <>
      {blad && (
        <p role="alert" style={{ color: "var(--fail)" }}>
          Artefakt niedostępny: {blad}
        </p>
      )}
      {plik && (
        <>
          {plik.text === "" && <p style={{ color: "var(--muted)" }}>Plik jest pusty.</p>}
          {plik.truncated && <p style={{ color: "var(--attention)" }}>Pokazany tylko fragment; cały plik ma {plik.full_len} bajtów.</p>}
          <pre style={{ whiteSpace: "pre-wrap", maxHeight: 300, overflow: "auto" }}>{plik.text}</pre>
        </>
      )}
    </>
  );
}

// API nie ma listy artefaktow, wiec czlowiek podaje sciezke w katalogu runu.
function PodgladArtefaktu({ runId, stanRunnera }: { runId: string; stanRunnera: StanRunnera }) {
  const offline = stanRunnera === "offline";
  const [sciezka, setSciezka] = useState("workflow.yaml");
  const { plik, blad, ladowanie, pokaz } = useArtefakt(runId);

  return (
    <div style={{ marginTop: 8 }}>
      {offline && <p style={{ color: "var(--muted)" }}>{KOMUNIKAT_ARTEFAKTY_OFFLINE}</p>}
      <label>
        Ścieżka artefaktu <input type="text" value={sciezka} onChange={(e) => setSciezka(e.target.value)} />
      </label>{" "}
      <button type="button" onClick={() => void pokaz(sciezka)} disabled={offline || ladowanie || sciezka.trim() === ""} {...opisOffline(offline)}>
        {ladowanie ? "Wczytuję…" : "Pokaż artefakt"}
      </button>
      <WynikArtefaktu plik={plik} blad={blad} />
    </div>
  );
}
