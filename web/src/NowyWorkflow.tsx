// Ekran wyboru zamiast pustej kanwy (HAR-197): szablony, duplikat istniejacego, pusta kanwa, lista.
import { useEffect, useRef, useState, type FormEvent } from "react";
import { pobierzJson, type DefinicjaKatalogu, type EksportWorkflowu, type ImportWorkflowuIn, type Katalog, type Projekt, type WorkflowNaLiscie } from "./api";
import { KafelekSzablonu } from "./builder/KafelekSzablonu";
import { fetchZSesja } from "./Konto";
import type { StanProjektu } from "./powloka/Projekt";
import { Przycisk } from "./ui/Przycisk";
import { Siatka } from "./ui/Siatka";
import { Blad, POLE, post } from "./workflowy/ImportWorkflowu";

// Tresc bledu runnera (`_utworz_plik` w runner/operacje.py): tylko ona pozwala ponowic z inna nazwa.
const NAZWA_ZAJETA = "plik o tej nazwie juz istnieje";
// 409 po limicie czasu (services/zapytania_runnera.py) nie mowi, czy runner zdazyl zapisac.
const LIMIT_CZASU_RUNNERA = "runner nie odpowiedzial w limicie czasu";
const LIMIT_PROB = 20;
const LIMIT_NAZWY = 64;

type Lista = WorkflowNaLiscie[] | "ladowanie" | { blad: string };

// Workflow projektu na zywo przez runnera; "" = nie pobieramy.
function useLista(projektId: string, offline: boolean, wersja = 0): Lista {
  const [wynik, setWynik] = useState<{ projekt: string; lista: Lista }>({ projekt: "", lista: "ladowanie" });

  useEffect(() => {
    setWynik({ projekt: projektId, lista: "ladowanie" });
    if (offline || projektId === "") return;
    let anulowano = false;
    pobierzJson<WorkflowNaLiscie[]>(`/api/workflows?project=${encodeURIComponent(projektId)}`).then(
      (lista) => {
        if (!anulowano) setWynik({ projekt: projektId, lista: Array.isArray(lista) ? lista : { blad: "Nieczytelna odpowiedź kokpitu." } });
      },
      (e: Error) => {
        if (!anulowano) setWynik({ projekt: projektId, lista: { blad: e.message } });
      },
    );
    return () => {
      anulowano = true;
    };
  }, [projektId, offline, wersja]);

  // Lista poprzedniego projektu nie moze mignac pod nowym wyborem.
  return wynik.projekt === projektId ? wynik.lista : "ladowanie";
}

type Kopiuj = (zrodlo: string, nazwa: string) => void;

// Zapis mogl sie udac mimo braku potwierdzenia; `message` to nazwa probowanej kopii.
class NieznanyWynik extends Error {}

// Kopia pliku do biezacego projektu pod wolna nazwa; `zajety` blokuje oba wejscia.
function useKopia(projektId: string, otworz: (nazwa: string) => void, nieznany: () => void) {
  const [zajety, setZajety] = useState(false);
  const [blad, setBlad] = useState<string | null>(null);
  // Spozniona kopia nie moze podmienic edytora otwartego w miedzyczasie.
  const zamontowany = useRef(false);
  useEffect(() => {
    zamontowany.current = true;
    return () => {
      zamontowany.current = false;
    };
  }, []);

  async function zapisz(zrodlo: string, nazwa: string): Promise<string> {
    const eksport = await pobierzJson<EksportWorkflowu>(`/api/workflows/${encodeURIComponent(nazwa)}/export?project=${encodeURIComponent(zrodlo)}`);
    for (let n = 1; ; n++) {
      const sufiks = n === 1 ? "-kopia" : `-kopia-${n}`;
      const cialo: ImportWorkflowuIn = { ...eksport, name: nazwa.slice(0, LIMIT_NAZWY - sufiks.length) + sufiks };
      const r = await fetchZSesja(`/api/workflow-import?project=${encodeURIComponent(projektId)}`, post(cialo)).catch(() => null);
      if (r?.ok) return cialo.name;
      const detail: unknown = (await r?.json().catch(() => null))?.detail;
      // Zerwane polaczenie, 5xx, limit czasu albo nieczytelne 409: plik mogl powstac, wiec nie ponawiamy.
      if (r === null || r.status >= 500 || detail === LIMIT_CZASU_RUNNERA || (r.status === 409 && detail === undefined))
        throw new NieznanyWynik(cialo.name);
      if (detail !== NAZWA_ZAJETA || n === LIMIT_PROB) throw new Error(typeof detail === "string" ? detail : `błąd ${r.status}`);
    }
  }

  const kopiuj: Kopiuj = (zrodlo, nazwa) => {
    setZajety(true);
    setBlad(null);
    zapisz(zrodlo, nazwa).then(
      (nowa) => {
        if (!zamontowany.current) return;
        setZajety(false);
        otworz(nowa);
      },
      (e: Error) => {
        setZajety(false);
        if (e instanceof NieznanyWynik) {
          setBlad(`Nie wiadomo, czy kopia ${e.message} powstała. Sprawdź listę „Workflow w tym projekcie”, zanim skopiujesz ponownie.`);
          nieznany();
        } else setBlad(`Nie udało się skopiować workflow ${nazwa}: ${e.message}`);
      },
    );
  };

  return { kopiuj, zajety, blad };
}

// Osobno na projekt zrodlowy: blad jednej listy nie chowa pozostalych szablonow.
function SzablonyProjektu({ projekt, szablony, offline, wylaczony, kopiuj }: {
  projekt: Projekt;
  szablony: DefinicjaKatalogu[];
  offline: boolean;
  wylaczony: boolean;
  kopiuj: Kopiuj;
}) {
  const lista = useLista(projekt.id, offline);
  // Zero przy bledach walidacji to plik nie do odczytania, nie pomiar.
  const kroki = (nazwa: string) => {
    const w = Array.isArray(lista) ? lista.find((x) => x.name === nazwa) : undefined;
    return !w || (w.liczba_krokow === 0 && w.liczba_bledow > 0) ? null : w.liczba_krokow;
  };
  return (
    <>
      {typeof lista !== "string" && "blad" in lista && (
        <p className="m-0 text-fail">Nie udało się policzyć kroków w {projekt.name}: {lista.blad}</p>
      )}
      {szablony.map((s) => (
        <KafelekSzablonu
          key={s.klucz}
          nazwa={s.nazwa}
          projekt={projekt.name}
          liczbaKrokow={kroki(s.nazwa)}
          wylaczony={wylaczony}
          uzyj={() => kopiuj(projekt.id, s.nazwa)}
        />
      ))}
    </>
  );
}

function Szablony({ projekty, offline, wylaczony, kopiuj }: {
  projekty: StanProjektu["projekty"];
  offline: boolean;
  wylaczony: boolean;
  kopiuj: Kopiuj;
}) {
  const [katalog, setKatalog] = useState<Katalog | null>(null);
  // Osobno: udany odczyt czysci tylko blad odczytu, nie blad odswiezenia.
  const [bladOdczytu, setBladOdczytu] = useState<string | null>(null);
  const [bladOdswiezenia, setBladOdswiezenia] = useState<string | null>(null);
  const blad = bladOdswiezenia ?? bladOdczytu;
  const [odswiezam, setOdswiezam] = useState(false);
  // Po odswiezeniu katalog i liczby krokow czytamy od nowa; spozniony pierwszy odczyt jest anulowany.
  const [wersja, setWersja] = useState(0);

  useEffect(() => {
    let anulowano = false;
    pobierzJson<Katalog>("/api/katalog").then(
      (k) => {
        if (anulowano) return;
        setKatalog(k);
        setBladOdczytu(null);
      },
      (e: Error) => {
        if (!anulowano) setBladOdczytu(e.message);
      },
    );
    return () => {
      anulowano = true;
    };
  }, [wersja]);

  async function odswiez() {
    setOdswiezam(true);
    setBladOdswiezenia(null);
    try {
      await pobierzJson("/api/katalog/odswiez", "POST");
      setWersja((w) => w + 1);
    } catch (e) {
      setBladOdswiezenia((e as Error).message);
    } finally {
      setOdswiezam(false);
    }
  }

  function tresc() {
    if (katalog === null) return blad === null ? <p className="text-muted">Ładowanie szablonów…</p> : null;
    if (katalog.odswiezono_at === null) return <p className="text-muted">Katalog jeszcze nie odświeżony</p>;
    const szablony = katalog.definicje.filter((d) => d.rodzaj === "workflow");
    if (szablony.length === 0) return <p className="text-muted">W katalogu nie ma żadnego szablonu</p>;
    if (projekty === "ladowanie") return <p className="text-muted">Ładowanie szablonów…</p>;
    if (projekty === "blad") return <p className="text-fail">Nie udało się pobrać projektów, więc szablonów nie da się pokazać.</p>;
    const zrodla = projekty
      .map((p) => ({ projekt: p, szablony: szablony.filter((d) => d.runner_id === p.runner_id && d.projekt === p.path) }))
      .filter((z) => z.szablony.length > 0);
    const bezProjektu = szablony.filter((d) => !projekty.some((p) => p.runner_id === d.runner_id && p.path === d.projekt)).length;
    return (
      <>
        <Siatka>
          {zrodla.map((z) => (
            <SzablonyProjektu key={`${z.projekt.id}:${wersja}`} {...z} offline={offline} wylaczony={wylaczony} kopiuj={kopiuj} />
          ))}
        </Siatka>
        {bezProjektu > 0 && <p className="text-muted">Szablony bez podłączonego projektu (niepokazane): {bezProjektu}</p>}
      </>
    );
  }

  return (
    <>
      <h2 className="text-[16px]">Szablony</h2>
      <Przycisk wariant="drugorzedny" className="mb-3" disabled={offline || odswiezam} onClick={() => void odswiez()}>
        Odśwież szablony
      </Przycisk>
      <Blad tresc={blad} />
      {tresc()}
    </>
  );
}

function Duplikat({ projekty, offline, wylaczony, kopiuj }: {
  projekty: StanProjektu["projekty"];
  offline: boolean;
  wylaczony: boolean;
  kopiuj: Kopiuj;
}) {
  const [zrodlo, setZrodlo] = useState("");
  const [wybrany, setWybrany] = useState("");
  const lista = useLista(zrodlo, offline);

  return (
    <>
      <h2 className="text-[16px]">Duplikuj istniejący</h2>
      {/* Etykieta obok selecta: w opakowujacej nazwy opcji weszlyby do nazwy pola. */}
      <label htmlFor="zrodlo-kopii">Źródło kopii</label>
      <select
        id="zrodlo-kopii"
        className={POLE}
        value={zrodlo}
        onChange={(e) => {
          setZrodlo(e.target.value);
          setWybrany("");
        }}
      >
        <option value="">— wybierz —</option>
        {Array.isArray(projekty) && projekty.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
      </select>
      <label htmlFor="workflow-do-kopii">Workflow do skopiowania</label>
      <select id="workflow-do-kopii" className={POLE} value={wybrany} onChange={(e) => setWybrany(e.target.value)}>
        <option value="">— wybierz —</option>
        {Array.isArray(lista) && lista.map((w) => <option key={w.name} value={w.name}>{w.name}</option>)}
      </select>
      {offline ? (
        <p className="text-muted">Runner jest offline: kopiowanie jest niedostępne.</p>
      ) : zrodlo === "" ? null : lista === "ladowanie" ? (
        <p className="text-muted">Ładowanie workflow źródła…</p>
      ) : "blad" in lista ? (
        <p className="text-fail">Nie udało się pobrać workflow źródła: {lista.blad}</p>
      ) : lista.length === 0 ? (
        <p className="text-muted">To źródło nie ma żadnego workflow do skopiowania.</p>
      ) : null}
      <Przycisk disabled={wylaczony || wybrany === "" || !Array.isArray(lista)}onClick={() => kopiuj(zrodlo, wybrany)}>
        Duplikuj
      </Przycisk>
    </>
  );
}

export function NowyWorkflow({ projektId, projekty, offline, otworz }: {
  projektId: string;
  projekty: StanProjektu["projekty"];
  offline: boolean;
  otworz: (nazwa: string) => void;
}) {
  const [wersjaListy, setWersjaListy] = useState(0);
  const lista = useLista(projektId, offline, wersjaListy);
  const [wpisana, setWpisana] = useState("");
  const { kopiuj, zajety, blad } = useKopia(projektId, otworz, () => setWersjaListy((w) => w + 1));
  const wylaczony = offline || zajety;

  function wyslij(e: FormEvent) {
    e.preventDefault();
    if (wpisana !== "") otworz(wpisana);
  }

  return (
    <div className="max-w-[720px]">
      {zajety && <p role="status" className="text-muted">Kopiuję workflow…</p>}
      <Blad tresc={blad} />
      <Szablony projekty={projekty} offline={offline} wylaczony={wylaczony} kopiuj={kopiuj} />
      <Duplikat projekty={projekty} offline={offline} wylaczony={wylaczony} kopiuj={kopiuj} />
      <div className="mt-6 rounded-control border border-dashed border-line px-4 pb-4 text-muted">
        <h2 className="text-[16px]">Pusta kanwa</h2>
        <form onSubmit={wyslij} className="flex items-end gap-2">
          <label>
            Nazwa workflow
            <input
              value={wpisana}
              onChange={(e) => setWpisana(e.target.value)}
              required
              maxLength={LIMIT_NAZWY}
              pattern="[A-Za-z0-9][A-Za-z0-9_.\-]*"
              title="litery, cyfry, _ - . (do 64 znaków, pierwszy znak litera lub cyfra)"
              className="mt-1 block rounded-control border border-solid border-control-line bg-control-bg px-3 py-2 text-ink"
            />
          </label>
          <Przycisk type="submit" wariant="drugorzedny">Otwórz</Przycisk>
        </form>
      </div>
      <h2 className="text-[16px]">Workflow w tym projekcie</h2>
      {offline ? (
        <p className="text-muted">Runner jest offline: lista workflow jest niedostępna.</p>
      ) : lista === "ladowanie" ? (
        <p className="text-muted">Ładowanie listy…</p>
      ) : "blad" in lista ? (
        <p className="text-fail">Nie udało się pobrać listy workflow: {lista.blad}</p>
      ) : lista.length === 0 ? (
        <p className="text-muted">W tym projekcie nie ma workflow. Wpisz nazwę nowego.</p>
      ) : (
        <ul className="pl-0">
          {lista.map((w) => (
            <li key={w.name} className="mb-2 list-none">
              <Przycisk wariant="drugorzedny" onClick={() => otworz(w.name)}>
                {w.name}
              </Przycisk>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
