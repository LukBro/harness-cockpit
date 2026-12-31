// Gotowosc projektu (HAR-194). Zadanie uruchamia komendy na maszynie uzytkownika: tylko na klikniecie.
import { useState } from "react";
import { pobierzJson, type Gotowosc, type WarunekGotowosci } from "../api";
import { Przycisk } from "../ui/Przycisk";
import { StanBledu } from "../ui/StanBledu";

const STAN_WARUNKU: Record<WarunekGotowosci["stan"], { napis: string; klasa: string }> = {
  tak: { napis: "tak", klasa: "text-ok" },
  nie: { napis: "nie", klasa: "text-fail" },
  nie_sprawdzono: { napis: "nie sprawdzono", klasa: "text-wait" },
};

const ETYKIETY: Record<string, string> = {
  runner_online: "Runner online",
  claude: "Claude",
  capabilities: "Komendy projektu",
  integracja_ticketowa: "Integracja ticketowa",
  skille: "Skille",
  hooki: "Hooki",
};

function etykieta(warunek: string): string {
  if (warunek.startsWith("capability:")) return `Komenda ${warunek.slice("capability:".length)}`;
  return ETYKIETY[warunek] ?? warunek;
}

// Stan i powod jako osobne elementy; nieznany stan pokazujemy surowo, nigdy jako "tak".
export function StanIPowod({ warunek: { stan, powod } }: { warunek: WarunekGotowosci }) {
  const opis = Object.hasOwn(STAN_WARUNKU, stan) ? STAN_WARUNKU[stan] : { napis: stan, klasa: "text-wait" };
  return (
    <>
      <span className={opis.klasa}>{opis.napis}</span>
      {powod && <span className="text-muted">{powod}</span>}
    </>
  );
}

export function GotowoscProjektu({
  projektId,
  warunki,
  nieaktualne,
  naWynik,
}: {
  projektId: string;
  warunki: WarunekGotowosci[] | null;
  nieaktualne: boolean;
  naWynik: (w: WarunekGotowosci[] | null) => void;
}) {
  const [wToku, setWToku] = useState(false);
  const [blad, setBlad] = useState<string | null>(null);

  async function sprawdz() {
    setWToku(true);
    setBlad(null);
    naWynik(null);
    try {
      const g = await pobierzJson<Gotowosc>(`/api/projects/${encodeURIComponent(projektId)}/gotowosc`, "POST");
      if (!Array.isArray(g.warunki) || g.warunki.length === 0) throw new Error("Kokpit nie zwrócił żadnego warunku — nie sprawdzono.");
      naWynik(g.warunki);
    } catch (e) {
      setBlad((e as Error).message);
    } finally {
      setWToku(false);
    }
  }

  return (
    <section aria-label="Gotowość">
      <h2 className="m-0 mb-3 text-[16px] font-semibold">Gotowość</h2>
      <Przycisk disabled={wToku} onClick={() => void sprawdz()}>
        Sprawdź gotowość projektu
      </Przycisk>
      {wToku && <p className="mb-0 text-muted">Sprawdzam gotowość…</p>}
      {blad && (
        <div className="mt-3">
          <StanBledu>{blad}</StanBledu>
        </div>
      )}
      {nieaktualne && <p className="mb-0 text-wait">Wynik sprzed zmiany komend jest nieaktualny. Uruchom sprawdzenie ponownie.</p>}
      {warunki && (
        <ul className="mb-0 flex list-none flex-col gap-2 p-0">
          {warunki.map((w) => (
            <li key={w.warunek} className="flex flex-wrap gap-3 rounded-card border border-solid border-line bg-panel px-3 py-2.5">
              <b>{etykieta(w.warunek)}</b>
              <StanIPowod warunek={w} />
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
