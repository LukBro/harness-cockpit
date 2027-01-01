import { useEffect, useState } from "react";
import { fetchZSesja } from "../Konto";
import type { ListaPowiadomien, Powiadomienie, Projekt, RunnerZespolu, RunNaLiscie, RunStatus } from "../api";
import type { Adres } from "../powloka/Nawigacja";
import type { StanProjektu } from "../powloka/Projekt";
import { przeszkoda } from "../stany-puste";
import { StanPusty } from "../ui/StanPusty";
import { napisStatusuRunu, STATUS_RUNU } from "../WidokRunu";

const ODSWIEZANIE_MS = 5000;
// Rowny LIMIT_LISTY_RUNOW w services/runs.py: tyle wierszy znaczy, ze starsze mogly sie nie zmiescic.
const LIMIT_LISTY = 100;

// Mniejsza liczba = pilniejszy. Record po enumie z OpenAPI: nowy status psuje tsc.
const PILNOSC: Record<RunStatus, number> = {
  waiting: 0,
  failed: 1,
  running: 2,
  pending: 3,
  to_accept: 4,
  rejected: 5,
  aborted: 6,
  skipped: 7,
};
const pilnosc = (s: RunStatus) => PILNOSC[s] ?? 8;

// Record po enumie z OpenAPI: nowy rodzaj psuje tsc.
const RODZAJ_POWIADOMIENIA: Record<Powiadomienie["rodzaj"], string> = {
  approval: "czeka na decyzję",
  do_odbioru: "do odbioru",
  przerwany: "przerwany",
  nieudany: "nieudany",
};

const czas = (iso: string) => `${iso.slice(0, 16).replace("T", " ")} UTC`;

function ListaNieprzeczytanych({ dane, blad, onOtworz }: { dane: ListaPowiadomien | null; blad: boolean; onOtworz: (p: Powiadomienie) => void }) {
  const nieprzeczytane = dane?.powiadomienia.filter((p) => p.przeczytane_at === null);
  return (
    <section aria-label="Nieprzeczytane powiadomienia" data-lista-powiadomien style={{ fontFamily: "system-ui", maxWidth: 720, margin: "40px auto" }}>
      <h2 style={{ fontSize: 16 }}>Powiadomienia</h2>
      {blad && <p style={{ color: "var(--fail)" }}>Nie udało się pobrać powiadomień. Ponawiam; pokazane mogą być nieaktualne.</p>}
      {dane === null && !blad && <p style={{ color: "var(--muted)" }}>Ładowanie powiadomień…</p>}
      {nieprzeczytane?.length === 0 && <p style={{ color: "var(--muted)" }}>Brak nieprzeczytanych powiadomień.</p>}
      {nieprzeczytane?.map((p) => (
        <button
          key={p.id}
          type="button"
          data-powiadomienie={p.id}
          onClick={() => onOtworz(p)}
          style={{ display: "block", width: "100%", textAlign: "left", marginTop: 8, padding: 8, overflowWrap: "anywhere", border: "1px solid var(--line-strong)", background: "transparent", borderRadius: 6 }}
        >
          <b>{RODZAJ_POWIADOMIENIA[p.rodzaj] ?? p.rodzaj}</b> · {p.workflow} · {p.ticket ?? "bez ticketu"} · <time dateTime={p.utworzone_at}>{czas(p.utworzone_at)}</time>
        </button>
      ))}
    </section>
  );
}

export function ListaRunow({
  onOtworz,
  powiadomienia,
  onPowiadomienie,
  runnery,
  projektyPowloki,
  idz,
}: {
  onOtworz: (id: string) => void;
  powiadomienia: { dane: ListaPowiadomien | null; blad: boolean };
  onPowiadomienie: (p: Powiadomienie) => void;
  runnery: RunnerZespolu[] | null;
  // Osobno od lokalnych `projekty`: tam [] znaczy tez "jeszcze nie wiadomo".
  projektyPowloki: StanProjektu["projekty"];
  idz: (a: Adres) => void;
}) {
  const [runy, setRuny] = useState<RunNaLiscie[] | null>(null);
  const [projekty, setProjekty] = useState<Projekt[]>([]);
  const [blad, setBlad] = useState(false);
  const [filtr, setFiltr] = useState("");

  useEffect(() => {
    let anulowano = false;
    async function pobierz() {
      try {
        const r = await fetchZSesja("/api/runs");
        const lista = r.ok ? await r.json() : null;
        if (anulowano) return;
        if (!Array.isArray(lista)) return setBlad(true);
        setRuny(lista);
        setBlad(false);
      } catch {
        if (!anulowano) setBlad(true);
      }
      // Nazwy projektow to dodatek: bez nich lista nadal dziala.
      try {
        const r = await fetchZSesja("/api/projects");
        const lista = r.ok ? await r.json() : null;
        if (!anulowano && Array.isArray(lista)) setProjekty(lista);
      } catch {
        // zostaja ostatnie znane nazwy
      }
    }
    void pobierz();
    const timer = setInterval(() => void pobierz(), ODSWIEZANIE_MS);
    return () => {
      anulowano = true;
      clearInterval(timer);
    };
  }, []);

  const nazwaProjektu = (id: string | null) => (id === null ? "bez projektu" : (projekty.find((p) => p.id === id)?.name ?? "nieznany projekt"));
  const pelna = (runy?.length ?? 0) >= LIMIT_LISTY;
  const widoczne = (runy ?? [])
    .filter((r) => filtr === "" || r.status === filtr)
    .sort((a, b) => pilnosc(a.status) - pilnosc(b.status) || b.created_at.localeCompare(a.created_at));
  const stoi = przeszkoda(runnery, projektyPowloki);

  return (
    <>
    <ListaNieprzeczytanych dane={powiadomienia.dane} blad={powiadomienia.blad} onOtworz={onPowiadomienie} />
      <section aria-label="Lista runów" style={{ fontFamily: "system-ui", maxWidth: 720, margin: "40px auto" }}>
        <h2 style={{ fontSize: 16 }}>Runy</h2>
        <label>
          Status{" "}
          <select value={filtr} onChange={(e) => setFiltr(e.target.value)}>
            <option value="">wszystkie</option>
            {Object.entries(STATUS_RUNU).map(([status, napis]) => (
              <option key={status} value={status}>
                {napis}
              </option>
            ))}
          </select>
        </label>
        {blad && <p style={{ color: "var(--fail)" }}>Nie udało się pobrać listy runów. Ponawiam; pokazana lista może być nieaktualna.</p>}
        {runy === null && !blad && <p style={{ color: "var(--muted)" }}>Ładowanie listy runów…</p>}
        {!blad &&
          runy?.length === 0 &&
          (stoi === undefined ? <p style={{ color: "var(--muted)" }}>Brak runów.</p> : <StanPusty id={stoi ?? "zero-runow"} runnery={runnery} naAkcje={idz} />)}
        {pelna && <p style={{ color: "var(--muted)" }}>Lista obejmuje runy aktywne i najnowsze, do {LIMIT_LISTY}.</p>}
        {runy !== null && runy.length > 0 && widoczne.length === 0 && (
          <p style={{ color: "var(--muted)" }}>{pelna ? "Na tej liście nie ma runów w tym stanie; starsze mogą być poza nią." : "Brak runów w tym stanie."}</p>
        )}
        {widoczne.map((r) => {
          const czeka = r.status === "waiting";
          return (
            <button
              key={r.id}
              type="button"
              data-run={r.id}
              data-wyrozniony={czeka}
              onClick={() => onOtworz(r.id)}
              style={{
                display: "block",
                width: "100%",
                textAlign: "left",
                marginTop: 8,
                padding: 8,
                overflowWrap: "anywhere",
                border: czeka ? "2px solid var(--attention)" : "1px solid var(--line-strong)",
                background: czeka ? "var(--attention-bg)" : "transparent",
                borderRadius: 6,
              }}
            >
              <b>{napisStatusuRunu(r.status)}</b> · {nazwaProjektu(r.project_id)} · {r.workflow} · {r.ticket_id ?? "bez ticketu"} ·{" "}
              <time dateTime={r.created_at}>{czas(r.created_at)}</time>
            </button>
          );
        })}
      </section>
    </>
  );
}
