// Aktywny projekt: globalny kontekst powloki (HAR-192).
import { useEffect, useState } from "react";
import type { Projekt } from "../api";
import { fetchZSesja } from "../Konto";

export function useProjekt(offline: boolean) {
  const [projekty, setProjekty] = useState<Projekt[] | "ladowanie" | "blad">("ladowanie");
  const [projektId, setProjektId] = useState("");
  // Licznik wyborow czlowieka: tylko one czyszcza pola zalezne od projektu, auto-wybor nie.
  const [wyboryCzlowieka, setWybory] = useState(0);
  // Podlaczenie repozytorium: bez ponownego pobrania zostalby stan "zero projektow".
  const [proba, setProba] = useState(0);

  // Projekty pobieramy takze offline: wklejona tresc mozna przygotowac przed powrotem runnera.
  // Nieudane ponowne pobranie nie kasuje niepustej listy; pusta to juz "nie wiadomo".
  useEffect(() => {
    let anulowano = false;
    const porazka = () => {
      if (!anulowano) setProjekty((p) => (Array.isArray(p) && p.length > 0 ? p : "blad"));
    };
    setProjekty((p) => (Array.isArray(p) && p.length > 0 ? p : "ladowanie"));
    (async () => {
      try {
        const r = await fetchZSesja("/api/projects");
        if (!r.ok) return porazka();
        const lista: Projekt[] = await r.json();
        if (!Array.isArray(lista)) return porazka();
        if (anulowano) return;
        setProjekty(lista);
        // Jedyny projekt jest domyslny, ale nie wypiera juz wybranego (przemontowalby Builder).
        if (lista.length === 1) setProjektId((id) => id || lista[0].id);
      } catch {
        porazka();
      }
    })();
    return () => {
      anulowano = true;
    };
  }, [offline, proba]);

  return {
    odswiez: () => setProba((p) => p + 1),
    projekty,
    projektId,
    wyboryCzlowieka,
    wybierz: (id: string) => {
      setProjektId(id);
      setWybory((n) => n + 1);
    },
  };
}

export type StanProjektu = ReturnType<typeof useProjekt>;

export function WyborProjektu({ projekt: { projekty, projektId, wybierz } }: { projekt: StanProjektu }) {
  if (projekty === "ladowanie") return <p className="m-0 text-muted">Ładowanie projektów…</p>;
  if (projekty === "blad") return <p className="m-0 text-fail">Nie udało się pobrać projektów.</p>;
  if (projekty.length === 0) return <p className="m-0 text-muted">Brak projektów. Uruchomienie wklejonego ticketu wymaga projektu.</p>;
  return (
    <label className="flex min-w-0 items-center gap-2.5 whitespace-nowrap max-md:flex-1">
      Projekt{" "}
      <select
        value={projektId}
        onChange={(e) => wybierz(e.target.value)}
        className="min-w-0 flex-1 rounded-control border border-solid border-control-line bg-control-bg px-[13px] py-2 font-sans text-[14px] font-medium text-ink"
      >
        <option value="">— wybierz —</option>
        {projekty.map((p) => (
          <option key={p.id} value={p.id}>
            {p.name}
          </option>
        ))}
      </select>
    </label>
  );
}
