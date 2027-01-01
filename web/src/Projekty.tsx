// Ekran /projekty (HAR-194). Kontrakt nazw: tests/e2e/test_sekcja_projekty.py.
import { useEffect, useRef, useState, type ReactNode } from "react";
import { pobierzJson } from "./api";
import type { CapabilitiesProjektu, ListaSkilli, NowyProjekt, Projekt, ProsbaOWyborKatalogu, RunnerZespolu, WarunekGotowosci, WyborKatalogu } from "./api";
import { GotowoscProjektu } from "./projekty/Gotowosc";
import { Integracje } from "./projekty/Integracje";
import { TabelaCapability } from "./projekty/TabelaCapability";
import type { Adres } from "./powloka/Nawigacja";
import { przeszkoda } from "./stany-puste";
import { Przycisk } from "./ui/Przycisk";
import { RamkaOstrzezenia } from "./ui/RamkaOstrzezenia";
import { StanBledu } from "./ui/StanBledu";
import { StanNiedostepny } from "./ui/StanNiedostepny";
import { StanPusty } from "./ui/StanPusty";

const ODSWIEZANIE_RUNNEROW_MS = 5000;
const NIEZNANE_SKILLE = "Nie wiadomo, które skille zostaną pominięte";

// Record po enumie z OpenAPI: nowy wynik po stronie backendu psuje tsc.
const WYNIK_BEZ_KATALOGU: Record<Exclude<WyborKatalogu["wynik"], "wybrano">, string> = {
  anulowano: "Anulowano wybór katalogu.",
  brak_sesji: "Runner nie ma sesji graficznej — nie może otworzyć okna wyboru.",
  przekroczony_czas: "Upłynął czas na wybór katalogu.",
};

// GET z ponawianiem; `poprawne` odrzuca odpowiedz o zlym ksztalcie (to blad, nie "pusto").
function useZapytanie<T>(url: string, poprawne: (d: T) => boolean, coMs?: number) {
  const [dane, setDane] = useState<T | null>(null);
  const [blad, setBlad] = useState<string | null>(null);
  const [proba, setProba] = useState(0);
  useEffect(() => {
    let anulowano = false;
    async function pobierz() {
      try {
        const d = await pobierzJson<T>(url);
        if (!poprawne(d)) throw new Error("Nieczytelna odpowiedź kokpitu.");
        if (anulowano) return;
        setDane(d);
        setBlad(null);
      } catch (e) {
        if (!anulowano) setBlad((e as Error).message);
      }
    }
    void pobierz();
    const timer = coMs ? setInterval(() => void pobierz(), coMs) : undefined;
    return () => {
      anulowano = true;
      clearInterval(timer);
    };
    // `poprawne` to stala funkcja modulu albo inline bez stanu.
  }, [url, proba, coMs]);
  const ponow = () => {
    setBlad(null);
    setProba((p) => p + 1);
  };
  return { dane, blad, setDane, ponow };
}

function Sekcja({ nazwa, children }: { nazwa: string; children: ReactNode }) {
  return (
    <section aria-label={nazwa}>
      <h2 className="m-0 mb-3 text-[16px] font-semibold">{nazwa}</h2>
      {children}
    </section>
  );
}

export function Projekty({
  projektId,
  runnery,
  idz,
  naPodlaczeniu,
}: {
  projektId: string;
  runnery: RunnerZespolu[] | null;
  idz: (a: Adres) => void;
  naPodlaczeniu: () => void;
}) {
  const lista = useZapytanie<Projekt[]>("/api/projects", Array.isArray);
  const podlaczanie = useRef<HTMLDivElement>(null);
  const stoi = lista.dane === null ? undefined : przeszkoda(runnery, lista.dane);
  // Brak runnera pokazujemy zawsze; pozostale tylko zamiast pustej listy.
  const stanPusty = stoi && (stoi === "brak-runnera" || lista.dane?.length === 0) ? stoi : null;
  // "Wybierz katalog" prowadzi na ten ekran: pokazujemy sekcje podlaczania.
  const akcja = (cel: Adres) => {
    if (cel !== "/projekty") return idz(cel);
    podlaczanie.current?.scrollIntoView({ block: "start" });
    podlaczanie.current?.querySelector<HTMLElement>("select, button:enabled")?.focus();
  };
  return (
    <div className="flex max-w-[860px] flex-col gap-8 text-[14px]">
      <Sekcja nazwa="Lista projektów">
        {lista.blad !== null ? (
          <StanBledu onPonow={lista.ponow}>Nie udało się pobrać projektów.</StanBledu>
        ) : lista.dane === null ? (
          <p className="m-0 text-muted">Ładowanie…</p>
        ) : (
          <>
            {stanPusty && <StanPusty id={stanPusty} runnery={runnery} naAkcje={akcja} />}
            {lista.dane.length > 0 ? (
              <ul className="m-0 flex list-none flex-col gap-2 p-0">
                {lista.dane.map((p) => (
                  <li key={p.id} className="rounded-card border border-solid border-line bg-panel px-3 py-2.5">
                    <b>{p.name}</b>
                    <div className="font-mono text-[12px] text-muted">{p.path}</div>
                    <div className="text-[12px] text-muted">{p.stack.join(", ")}</div>
                  </li>
                ))}
              </ul>
            ) : (
              // Stan runnerow nieznany: nie wiemy, ktory stan pusty sie nalezy.
              !stanPusty && <p className="m-0 text-muted">Nie ma jeszcze projektów.</p>
            )}
          </>
        )}
      </Sekcja>
      <div ref={podlaczanie}>
        <Podlaczanie
          naPodlaczeniu={() => {
            // Pusta lista sprzed podlaczenia to juz "nie wiadomo".
            lista.setDane((d) => (d?.length ? d : null));
            lista.ponow();
            naPodlaczeniu();
          }}
        />
      </div>
      <section aria-label="Dostęp do powłoki">
        <RamkaOstrzezenia>Agent ma dostęp do powłoki na maszynie runnera: może uruchamiać komendy w podłączonym repozytorium.</RamkaOstrzezenia>
      </section>
      {/* key: zmiana projektu zaczyna od zera, spoznione odpowiedzi trafiaja w odmontowany widok. */}
      {projektId !== "" && <WidokProjektu key={projektId} projektId={projektId} />}
    </div>
  );
}

function Podlaczanie({ naPodlaczeniu }: { naPodlaczeniu: () => void }) {
  const runnery = useZapytanie<RunnerZespolu[]>("/api/runners", Array.isArray, ODSWIEZANIE_RUNNEROW_MS);
  const [wybrany, setWybrany] = useState("");
  const [wToku, setWToku] = useState(false);
  const [komunikat, setKomunikat] = useState<string | null>(null);
  const [blad, setBlad] = useState<string | null>(null);
  const online = (runnery.dane ?? []).filter((r) => r.online);
  const runnerId = online.length === 1 ? online[0].id : online.some((r) => r.id === wybrany) ? wybrany : "";

  async function podlacz() {
    setWToku(true);
    setKomunikat(null);
    setBlad(null);
    try {
      const prosba: ProsbaOWyborKatalogu = { runner_id: runnerId };
      const w = await pobierzJson<WyborKatalogu>("/api/projects/wybor-katalogu", "POST", prosba);
      if (w.wynik !== "wybrano") {
        const opis = WYNIK_BEZ_KATALOGU[w.wynik];
        if (!opis) throw new Error(`Nieznany wynik wyboru katalogu: ${w.wynik}`);
        setKomunikat(opis);
        return;
      }
      if (!w.sciezka) throw new Error("Runner nie podał ścieżki wybranego katalogu.");
      const nowy: NowyProjekt = { runner_id: runnerId, path: w.sciezka };
      const p = await pobierzJson<Projekt>("/api/projects", "POST", nowy);
      setKomunikat(`Podłączono projekt ${p.name}`);
      naPodlaczeniu();
    } catch (e) {
      setBlad((e as Error).message);
    } finally {
      setWToku(false);
    }
  }

  return (
    <Sekcja nazwa="Podłączanie repozytorium">
      <div className="flex flex-wrap items-center gap-3">
        {online.length > 1 && (
          <label className="flex items-center gap-2">
            Runner
            <select
              value={runnerId}
              disabled={wToku}
              onChange={(e) => setWybrany(e.target.value)}
              className="rounded-control border border-solid border-control-line bg-control-bg px-3 py-2 font-sans text-[14px] text-ink"
            >
              <option value="">— wybierz —</option>
              {online.map((r) => (
                <option key={r.id} value={r.id}>
                  {r.name}
                </option>
              ))}
            </select>
          </label>
        )}
        <Przycisk disabled={wToku || runnerId === "" || runnery.blad !== null} onClick={() => void podlacz()}>
          Podłącz repozytorium
        </Przycisk>
      </div>
      {runnery.blad !== null ? (
        <p className="mb-0 text-fail">Nie udało się pobrać listy runnerów: {runnery.blad}</p>
      ) : runnery.dane === null ? (
        <p className="mb-0 text-muted">Ładowanie runnerów…</p>
      ) : (
        online.length === 0 && <p className="mb-0 text-muted">Brak runnera online</p>
      )}
      {wToku && <p className="mb-0 text-muted">Czekam na wybór katalogu na maszynie runnera…</p>}
      {komunikat && <p className="mb-0">{komunikat}</p>}
      {blad && (
        <p role="alert" className="mb-0 text-fail">
          {blad}
        </p>
      )}
    </Sekcja>
  );
}

function WidokProjektu({ projektId }: { projektId: string }) {
  const id = encodeURIComponent(projektId);
  const caps = useZapytanie<CapabilitiesProjektu>(`/api/projects/${id}`, (d) => typeof d.capabilities === "object" && d.capabilities !== null);
  const skille = useZapytanie<ListaSkilli>(`/api/skills?project=${id}`, (d) => Array.isArray(d.skille));
  const [gotowosc, setGotowosc] = useState<{ warunki: WarunekGotowosci[]; wersja: number } | null>(null);
  const [wersjaKomend, setWersjaKomend] = useState(0);
  const warunki = gotowosc?.wersja === wersjaKomend ? gotowosc.warunki : null;
  const zapisane = caps.dane?.capabilities ?? null;
  // Komendy po zapisie o nieznanym skutku, jeszcze nie odczytane ponownie z pliku.
  const [nieznane, setNieznane] = useState<string[]>([]);

  function poNieznanymZapisie(nazwa: string) {
    setWersjaKomend((v) => v + 1);
    setNieznane((n) => [...n, nazwa]);
  }

  // Jeden klucz z odpowiedzi: rownolegle zapisy innych wierszy sie nie nadpisuja.
  function poZapisie(nazwa: string, komenda: string | undefined) {
    setWersjaKomend((v) => v + 1);
    setNieznane((n) => n.filter((x) => x !== nazwa));
    caps.setDane((d) => {
      if (!d) return d;
      const nowe = { ...d.capabilities };
      if (komenda === undefined) delete nowe[nazwa];
      else nowe[nazwa] = komenda;
      return { ...d, capabilities: nowe };
    });
  }

  return (
    <>
      <Sekcja nazwa="Capabilities">
        {zapisane !== null ? (
          <TabelaCapability projektId={projektId} zapisane={zapisane} nieznane={nieznane} naZapis={poZapisie} naNieznany={poNieznanymZapisie} />
        ) : caps.blad !== null ? (
          <StanBledu onPonow={caps.ponow}>{caps.blad}</StanBledu>
        ) : (
          <p className="m-0 text-muted">Ładowanie…</p>
        )}
      </Sekcja>
      <Sekcja nazwa="Skille pomijane">
        <SkillePomijane
          lista={skille.dane}
          blad={skille.blad}
          ponow={skille.ponow}
          zapisane={nieznane.length > 0 ? null : zapisane}
          ladowanie={zapisane === null && caps.blad === null}
        />
      </Sekcja>
      {/* naWynik z chwili klikniecia niesie owczesna wersje: zapis w trakcie sprawdzania tez uniewaznia wynik. */}
      <GotowoscProjektu
        projektId={projektId}
        warunki={warunki}
        nieaktualne={gotowosc !== null && warunki === null}
        naWynik={(w) => setGotowosc(w && { warunki: w, wersja: wersjaKomend })}
      />
      <Sekcja nazwa="Spójność instrukcji">
        <Przycisk wariant="drugorzedny" disabled>
          Sprawdź spójność instrukcji
        </Przycisk>
        <div className="mt-3">
          <StanNiedostepny>Sprawdzenie spójności instrukcji nie jest jeszcze dostępne</StanNiedostepny>
        </div>
      </Sekcja>
      <Integracje warunek={warunki?.find((w) => w.warunek === "integracja_ticketowa")} />
    </>
  );
}

function odmianaPominietych(n: number): string {
  if (n === 1) return "1 skill zostanie pominięty";
  const kilka = n % 10 >= 2 && n % 10 <= 4 && (n % 100 < 12 || n % 100 > 14);
  return kilka ? `${n} skille zostaną pominięte` : `${n} skilli zostanie pominiętych`;
}

function SkillePomijane({
  lista,
  blad,
  ponow,
  zapisane,
  ladowanie,
}: {
  ladowanie: boolean;
  lista: ListaSkilli | null;
  blad: string | null;
  ponow: () => void;
  zapisane: Record<string, string> | null;
}) {
  if (blad !== null) {
    return (
      <>
        <StanBledu onPonow={ponow}>{blad}</StanBledu>
        <p className="mb-0 text-muted">{NIEZNANE_SKILLE}</p>
      </>
    );
  }
  if (lista === null || ladowanie) return <p className="m-0 text-muted">Ładowanie…</p>;
  // Pusty katalog to tez "nie wiadomo": nie ma dowodu, ze cokolwiek sprawdzono.
  if (zapisane === null || lista.odswiezono_at === null || lista.skille.length === 0) {
    return <p className="m-0 text-muted">{NIEZNANE_SKILLE}</p>;
  }
  const pominiete = lista.skille.filter((s) => s.needs?.some((n) => !Object.hasOwn(zapisane, n)));
  const nieznane = lista.skille.filter((s) => s.needs === null);
  const nazwy = (skille: ListaSkilli["skille"]) => (
    <ul className="my-2 pl-5">
      {skille.map((s) => (
        <li key={s.id}>{s.name}</li>
      ))}
    </ul>
  );
  return (
    <>
      {pominiete.length > 0 && (
        <>
          <p className="m-0 text-wait">{odmianaPominietych(pominiete.length)}</p>
          {nazwy(pominiete)}
        </>
      )}
      {nieznane.length > 0 && (
        <>
          <p className="m-0 text-muted">Nie wiadomo, czego wymagają:</p>
          {nazwy(nieznane)}
        </>
      )}
      {pominiete.length === 0 && nieznane.length === 0 && <p className="m-0">Żaden skill nie zostanie pominięty</p>}
    </>
  );
}
