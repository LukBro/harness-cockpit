// Graf krokow i walidacja na zywo Buildera (HAR-196).
import { useEffect, useRef, useState } from "react";
import type { KrokStruktury, OdpowiedzWalidacji, Pozycja, ProblemKroku } from "../api";
import { fetchZSesja } from "../Konto";

const ZWLOKA_MS = 300;
export const BRAK_POLACZENIA = "brak połączenia z kokpitem";
export const NIECZYTELNA_ODPOWIEDZ = "nieczytelna odpowiedź kokpitu";

export type Dokument = { kroki: KrokStruktury[]; pozycje: Record<string, Pozycja> };

/** Wszystkie kroki, od ktorych `id` zalezy przez `needs` (z `id` tylko wtedy, gdy lezy w cyklu). */
export function przodkowie(kroki: KrokStruktury[], id: string): Set<string> {
  const needs = new Map(kroki.map((k) => [k.id, k.needs]));
  const widziane = new Set<string>();
  const stos = [...(needs.get(id) ?? [])];
  while (stos.length > 0) {
    const n = stos.pop()!;
    if (widziane.has(n)) continue;
    widziane.add(n);
    stos.push(...(needs.get(n) ?? []));
  }
  return widziane;
}

/** Krawedz od->do (czyli `do` potrzebuje `od`) zamyka petle: takze petla na siebie. */
export function zamykaCykl(kroki: KrokStruktury[], od: string, doKroku: string): boolean {
  return od === doKroku || przodkowie(kroki, od).has(doKroku);
}

const BRAKUJACY = /^artefakt (.+) nie jest produkowany przez zadnego przodka kroku$/;

/** Nazwy artefaktow, ktorych walidator nie znalazl u przodkow kroku. */
export function brakujaceArtefakty(problemy: ProblemKroku[], krok: string): string[] {
  return problemy.flatMap((p) => {
    const m = p.kod === "brak_artefaktu" && p.krok === krok ? BRAKUJACY.exec(p.komunikat) : null;
    return m ? [m[1]] : [];
  });
}

/** `detail` odpowiedzi bledu jako napis. */
export async function szczegolBledu(r: Response): Promise<string> {
  const d = (await r.json().catch(() => null))?.detail;
  if (typeof d === "string") return d;
  if (Array.isArray(d)) return d.map((e) => String(e?.msg ?? e)).join("; ");
  return `błąd ${r.status}`;
}

type Wynik = { kroki: KrokStruktury[]; odswiezenie: number; problemy: ProblemKroku[]; blad: string | null };

// Stala: nowa pusta tablica przy kazdym renderze zapetlilaby efekty Buildera.
const BRAK_PROBLEMOW: ProblemKroku[] = [];

/** Problemy biezacej struktury. `aktualne` = false: ostatnie znane, ale dla biezacej niesprawdzone.
    Przesuwanie nie waliduje: zalezy tylko od `kroki` i numeru `odswiezenie`. */
export function useWalidacja(url: string, dokument: Dokument, offline: boolean, poczatkowe: ProblemKroku[], odswiezenie: number) {
  const { kroki } = dokument;
  const pozycje = useRef(dokument.pozycje);
  pozycje.current = dokument.pozycje;
  const [wynik, setWynik] = useState<Wynik>({ kroki, odswiezenie, problemy: poczatkowe, blad: null });
  const ostatni = useRef(wynik);
  ostatni.current = wynik;
  const biezace = useRef(kroki);
  biezace.current = kroki;
  const numer = useRef(odswiezenie);
  numer.current = odswiezenie;

  useEffect(() => {
    if (kroki.length === 0 || offline) return;
    if (ostatni.current.kroki === kroki && ostatni.current.odswiezenie === odswiezenie && ostatni.current.blad === null) return;
    let anulowano = false;
    const timer = setTimeout(async () => {
      let nowy: Wynik;
      let powod = BRAK_POLACZENIA;
      try {
        const r = await fetchZSesja(url, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ kroki, pozycje: pozycje.current }),
        });
        powod = NIECZYTELNA_ODPOWIEDZ;
        if (r.ok) {
          const dane: OdpowiedzWalidacji = await r.json();
          nowy = { kroki, odswiezenie, problemy: dane.problemy, blad: null };
        } else nowy = { kroki, odswiezenie, problemy: ostatni.current.problemy, blad: await szczegolBledu(r) };
      } catch {
        // Ostatnie znane problemy zostaja: nieudane sprawdzenie nie moze wygasic czerwonych portow.
        nowy = { kroki, odswiezenie, problemy: ostatni.current.problemy, blad: powod };
      }
      if (!anulowano) setWynik(nowy);
    }, ZWLOKA_MS);
    return () => {
      anulowano = true;
      clearTimeout(timer);
    };
  }, [url, kroki, offline, odswiezenie]);

  // Po usunieciu wszystkich krokow nie ma czego walidowac. Plik wczytany bez krokow zachowuje problemy.
  const oprozniony = kroki.length === 0 && wynik.kroki !== kroki;

  return {
    problemy: oprozniony ? BRAK_PROBLEMOW : wynik.problemy,
    aktualne: !offline && kroki.length > 0 && wynik.kroki === kroki && wynik.odswiezenie === odswiezenie && wynik.blad === null,
    blad: oprozniony ? null : wynik.blad,
    // Spozniona odpowiedz zapisu nie moze nadpisac nowszej walidacji.
    przyjmij: (dla: KrokStruktury[], problemy: ProblemKroku[]) => {
      // `odswiezenie` z chwili wyslania zapisu: odpowiedz sprzed odswiezenia tez jest spozniona.
      if (dla === biezace.current && odswiezenie === numer.current) setWynik({ kroki: dla, odswiezenie, problemy, blad: null });
    },
  };
}
