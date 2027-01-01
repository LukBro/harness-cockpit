// Builder: kanwa workflow na React Flow z walidacja nanoszona na wezly (HAR-196).
import {
  Background,
  Controls,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  type Connection,
  type Edge,
  type OnNodesChange,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { useCallback, useEffect, useLayoutEffect, useMemo, useReducer, useState, type DragEvent, type FormEvent, type RefObject } from "react";
import type {
  CapabilitiesProjektu,
  KrokStruktury,
  ListaSkilli,
  OdpowiedzZapisuStruktury,
  Pozycja,
  SkillNaLiscie,
  StrukturaWorkflowu,
  WorkflowNaLiscie,
  RunnerZespolu,
} from "./api";
import { Paleta, TYP_PRZECIAGANIA } from "./builder/Paleta";
import { PanelWlasciwosci } from "./builder/PanelWlasciwosci";
import { BRAK_POLACZENIA, brakujaceArtefakty, NIECZYTELNA_ODPOWIEDZ, przodkowie, szczegolBledu, useWalidacja, zamykaCykl, type Dokument } from "./builder/walidacja";
import { WezelKroku, type Wezel } from "./builder/WezelKroku";
import { fetchZSesja } from "./Konto";
import type { Adres } from "./powloka/Nawigacja";
import type { StanProjektu } from "./powloka/Projekt";
import { krokBezProjektu } from "./stany-puste";
import { Przycisk } from "./ui/Przycisk";
import { StanPusty } from "./ui/StanPusty";

// Stala tresc odmowy odczytu brakujacego pliku (KOMUNIKAT_BRAK_PLIKU w services/projekty.py).
const BRAK_PLIKU = "sciezka nie istnieje";
// 409 po limicie czasu (services/zapytania_runnera.py) nie mowi, czy runner zdazyl zapisac.
const LIMIT_CZASU_RUNNERA = "runner nie odpowiedzial w limicie czasu";
const NIEZNANY_WYNIK = "Nie wiadomo, czy plik zapisano. Wczytaj workflow ponownie.";
// Poza komponentem: nowy obiekt przy kazdym renderze przemontowalby wezly.
const TYPY_WEZLOW = { krok: WezelKroku };
const KLAWISZE_USUWANIA = ["Backspace", "Delete"];
const DOPASOWANIE = { maxZoom: 1 };

type Historia = { przeszle: Dokument[]; teraz: Dokument; przyszle: Dokument[] };
type Akcja = { typ: "zmien"; zmiana: (d: Dokument) => Dokument } | { typ: "cofnij" } | { typ: "ponow" };

function historia(h: Historia, a: Akcja): Historia {
  if (a.typ === "cofnij") {
    if (h.przeszle.length === 0) return h;
    return { przeszle: h.przeszle.slice(0, -1), teraz: h.przeszle[h.przeszle.length - 1], przyszle: [h.teraz, ...h.przyszle] };
  }
  if (a.typ === "ponow") {
    if (h.przyszle.length === 0) return h;
    return { przeszle: [...h.przeszle, h.teraz], teraz: h.przyszle[0], przyszle: h.przyszle.slice(1) };
  }
  const teraz = a.zmiana(h.teraz);
  return teraz === h.teraz ? h : { przeszle: [...h.przeszle, h.teraz], teraz, przyszle: [] };
}

function nowyKrok(d: Dokument, skill: string, pozycja: Pozycja, niepoprawne: string[]): Dokument {
  const zajete = new Set([...d.kroki.flatMap((k) => [k.id, ...k.needs]), ...niepoprawne]);
  let id = skill;
  for (let n = 2; zajete.has(id); n++) id = `${skill}-${n}`;
  const krok: KrokStruktury = {
    id, skill, needs: [], fanout: 1, approval: false, optional: false,
    require_distinct_vendors: false, fail_on_survivors: false,
  };
  return { kroki: [...d.kroki, krok], pozycje: { ...d.pozycje, [id]: pozycja } };
}

/** Kroki bez pozycji w pliku: kolumna wg glebokosci `needs`, wiersz wg kolejnosci.
    Za wpis nie do odczytania pozycja trafia do `zastepcze`: tylko do wyswietlenia, nie do zapisu. */
function zUkladem({ kroki, niepoprawne, pozycje, problemy }: StrukturaWorkflowu) {
  const wynik = { ...pozycje };
  const zastepcze: Record<string, Pozycja> = {};
  const nieczytelne = problemy.filter((p) => p.kod === "blad_pozycji");
  // `krok === null`: cala sekcja `positions` nie jest mapa.
  const czyNieczytelny = (id: string) => nieczytelne.some((p) => p.krok === null || p.krok === id);
  const wKolumnie = new Map<number, number>();
  for (const id of [...kroki.map((k) => k.id), ...niepoprawne]) {
    if (wynik[id]) continue;
    const glebokosc = przodkowie(kroki, id).size;
    const wiersz = wKolumnie.get(glebokosc) ?? 0;
    wKolumnie.set(glebokosc, wiersz + 1);
    (czyNieczytelny(id) ? zastepcze : wynik)[id] = { x: 40 + glebokosc * 260, y: 40 + wiersz * 140 };
  }
  return { dokument: { kroki, pozycje: wynik }, zastepcze };
}

type Wczytane = { dokument: Dokument; zastepcze: Record<string, Pozycja>; wersja: string | null; niepoprawne: string[]; problemy: StrukturaWorkflowu["problemy"] };

export function Builder({
  widoczny,
  katalog,
  niezapisaneRef,
  projekt,
  projektId,
  offline,
  nazwa,
  otworz,
  runnery,
  projekty,
  idz,
}: {
  runnery: RunnerZespolu[] | null;
  projekty: StanProjektu["projekty"];
  idz: (a: Adres) => void;
  widoczny: boolean;
  katalog: number;
  // Dla App: kafelek otwierajacy inny workflow pyta przed porzuceniem zmian.
  niezapisaneRef: RefObject<boolean>;
  projekt: string;
  projektId: string;
  offline: boolean;
  nazwa: string | null;
  otworz: (nazwa: string | null) => void;
}) {
  // Anuluj = ponowne wczytanie: nowy klucz montuje edytor od zera.
  const [proba, setProba] = useState(0);
  if (projektId === "") {
    // Ukryty Builder nie renderuje stanow pustych.
    const krok = widoczny ? krokBezProjektu(runnery, projekty) : null;
    if (krok) return <StanPusty id={krok} runnery={runnery} naAkcje={idz} />;
    return <p className="text-muted">Wybierz projekt, aby otworzyć Builder.</p>;
  }
  if (nazwa === null) return <WyborWorkflow projektId={projektId} offline={offline} otworz={otworz} />;
  return (
    <Wczytanie
      key={`${nazwa}:${proba}`}
      widoczny={widoczny}
      katalog={katalog}
      niezapisaneRef={niezapisaneRef}
      projekt={projekt}
      projektId={projektId}
      nazwa={nazwa}
      offline={offline}
      odNowa={() => setProba((p) => p + 1)}
      zamknij={() => otworz(null)}
    />
  );
}

function WyborWorkflow({ projektId, offline, otworz }: { projektId: string; offline: boolean; otworz: (n: string) => void }) {
  const [lista, setLista] = useState<WorkflowNaLiscie[] | "ladowanie" | { blad: string }>("ladowanie");
  const [wpisana, setWpisana] = useState("");

  useEffect(() => {
    if (offline) return;
    let anulowano = false;
    setLista("ladowanie");
    (async () => {
      let wynik: WorkflowNaLiscie[] | { blad: string };
      let powod = BRAK_POLACZENIA;
      try {
        const r = await fetchZSesja(`/api/workflows?project=${encodeURIComponent(projektId)}`);
        powod = NIECZYTELNA_ODPOWIEDZ;
        wynik = r.ok ? await r.json() : { blad: await szczegolBledu(r) };
      } catch {
        wynik = { blad: powod };
      }
      if (!anulowano) setLista(wynik);
    })();
    return () => {
      anulowano = true;
    };
  }, [projektId, offline]);

  function wyslij(e: FormEvent) {
    e.preventDefault();
    if (wpisana !== "") otworz(wpisana);
  }

  return (
    <div className="max-w-[520px]">
      <form onSubmit={wyslij} className="flex items-end gap-2">
        <label>
          Nazwa workflow
          <input
            value={wpisana}
            onChange={(e) => setWpisana(e.target.value)}
            required
            maxLength={64}
            pattern="[A-Za-z0-9][A-Za-z0-9_.\-]*"
            title="litery, cyfry, _ - . (do 64 znaków, pierwszy znak litera lub cyfra)"
            className="mt-1 block rounded-control border border-solid border-control-line bg-control-bg px-3 py-2 text-ink"
          />
        </label>
        <Przycisk type="submit">Otwórz</Przycisk>
      </form>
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

type PropsEdytora = { widoczny: boolean; katalog: number; niezapisaneRef: RefObject<boolean>; projekt: string; projektId: string; nazwa: string; offline: boolean; odNowa: () => void; zamknij: () => void };

function adresWorkflow(nazwa: string, projektId: string, koncowka = "") {
  return `/api/workflows/${encodeURIComponent(nazwa)}${koncowka}?project=${encodeURIComponent(projektId)}`;
}

function Wczytanie(props: PropsEdytora) {
  const { projektId, nazwa, odNowa, zamknij } = props;
  const [katalogStartu] = useState(props.katalog);
  const [stan, setStan] = useState<Wczytane | "ladowanie" | { blad: string }>("ladowanie");

  // Raz na montaz: powrot runnera nie moze przeladowac kanwy z niezapisanymi zmianami.
  useEffect(() => {
    let anulowano = false;
    (async () => {
      let wynik: Wczytane | { blad: string };
      let powod = BRAK_POLACZENIA;
      try {
        const r = await fetchZSesja(adresWorkflow(nazwa, projektId));
        powod = NIECZYTELNA_ODPOWIEDZ;
        if (r.ok) {
          const w: StrukturaWorkflowu = await r.json();
          wynik = {
            ...zUkladem(w),
            wersja: w.wersja,
            niepoprawne: w.niepoprawne,
            problemy: w.problemy,
          };
        } else {
          const blad = await szczegolBledu(r);
          // Tylko jawny brak pliku to nowy workflow; kazda inna odmowa to blad.
          wynik =
            r.status === 409 && blad === BRAK_PLIKU
              ? { dokument: { kroki: [], pozycje: {} }, zastepcze: {}, wersja: null, niepoprawne: [], problemy: [] }
              : { blad };
        }
      } catch {
        wynik = { blad: powod };
      }
      if (!anulowano) setStan(wynik);
    })();
    return () => {
      anulowano = true;
    };
  }, [projektId, nazwa]);

  if (stan === "ladowanie") return <p className="text-muted">Ładowanie workflow…</p>;
  if ("blad" in stan) {
    return (
      <div>
        <p className="text-fail">Nie udało się wczytać workflow {nazwa}: {stan.blad}</p>
        <Przycisk onClick={odNowa}>Spróbuj ponownie</Przycisk>{" "}
        <Przycisk wariant="drugorzedny" onClick={zamknij}>Inny workflow</Przycisk>
      </div>
    );
  }
  return (
    <ReactFlowProvider>
      <Edytor {...props} wczytane={stan} katalogStartu={katalogStartu} />
    </ReactFlowProvider>
  );
}

function useSkilleICapabilities(projektId: string, offline: boolean, odswiezenie: number) {
  const [skille, setSkille] = useState<ListaSkilli | "ladowanie" | "blad">("ladowanie");
  // null = nie zmierzono (runner offline, blad): nic nie wyszarzamy i nie mowimy "bez bledow".
  const [capabilities, setCapabilities] = useState<Set<string> | null>(null);

  // Numer odswiezenia, dla ktorego oba pobrania sie udaly; stare dane zostaja na ekranie.
  const [pobrane, setPobrane] = useState(-1);

  useEffect(() => {
    let anulowano = false;
    setPobrane(-1);
    const pobierz = async <T,>(url: string): Promise<T | null> => {
      try {
        const r = await fetchZSesja(url);
        return r.ok ? ((await r.json()) as T) : null;
      } catch {
        return null;
      }
    };
    // Osobne `.then`: paleta i nazwy wezlow nie czekaja na wolniejsze capabilities.
    const skilleP = pobierz<ListaSkilli>(`/api/skills?project=${encodeURIComponent(projektId)}`);
    const capabilitiesP = pobierz<CapabilitiesProjektu>(`/api/projects/${encodeURIComponent(projektId)}`);
    void skilleP.then((s) => {
      if (!anulowano) setSkille((p) => s ?? (typeof p === "string" ? "blad" : p));
    });
    void capabilitiesP.then((c) => {
      if (!anulowano && c) setCapabilities(new Set(Object.keys(c.capabilities)));
    });
    void Promise.all([skilleP, capabilitiesP]).then(([s, c]) => {
      if (!anulowano && s && c) setPobrane(odswiezenie);
    });
    return () => {
      anulowano = true;
    };
  }, [projektId, offline, odswiezenie]);

  return { skille, capabilities, swieze: pobrane === odswiezenie };
}

function Edytor({ widoczny, katalog, niezapisaneRef, projekt, projektId, nazwa, offline, odNowa, zamknij, wczytane, katalogStartu }: PropsEdytora & { wczytane: Wczytane; katalogStartu: number }) {
  const [{ przeszle, teraz, przyszle }, wykonaj] = useReducer(historia, { przeszle: [], teraz: wczytane.dokument, przyszle: [] });
  const zmien = useCallback((zmiana: (d: Dokument) => Dokument) => wykonaj({ typ: "zmien", zmiana }), []);
  const { niepoprawne, zastepcze } = wczytane;
  // Powrot do Buildera i odswiezony katalog: poprzednie skille i walidacja moga byc nieaktualne.
  const [{ odswiezenie, byl }, setOdswiezenie] = useState({ odswiezenie: 0, byl: { widoczny, katalog: katalogStartu } });
  if (byl.widoczny !== widoczny || byl.katalog !== katalog) {
    const nowe = (widoczny && !byl.widoczny) || katalog !== byl.katalog;
    setOdswiezenie({ odswiezenie: odswiezenie + (nowe ? 1 : 0), byl: { widoczny, katalog } });
  }
  const { skille, capabilities, swieze } = useSkilleICapabilities(projektId, offline, odswiezenie);
  const poId = useMemo(
    () => new Map<string, SkillNaLiscie>(typeof skille === "string" ? [] : skille.skille.map((s) => [s.id, s])),
    [skille],
  );
  const walidacja = useWalidacja(adresWorkflow(nazwa, projektId, "/validate"), teraz, offline, wczytane.problemy, odswiezenie);
  const { problemy } = walidacja;
  const { screenToFlowPosition } = useReactFlow();

  const wejscia = useCallback(
    (k: KrokStruktury) => {
      const brak = new Set(brakujaceArtefakty(problemy, k.id));
      const zeSkilla = (k.skill ? poId.get(k.skill)?.consumes : null) ?? [];
      return [...new Set([...zeSkilla, ...brak])].map((n) => ({ nazwa: n, brak: brak.has(n) }));
    },
    [problemy, poId],
  );

  const dane = useMemo(() => {
    const zKrokow = teraz.kroki.map((k) => {
      const skill = k.skill ? poId.get(k.skill) : undefined;
      const wymagane = k.system === "check" && k.capability ? [k.capability] : (skill?.needs ?? []);
      const znaczniki = [];
      if (k.fanout > 1) znaczniki.push(`×${k.fanout}`);
      if (k.consensus != null) znaczniki.push(`${k.consensus} z ${k.fanout}`);
      if (k.foreach) znaczniki.push("dla każdego");
      if (k.approval) znaczniki.push("zatwierdzenie");
      return {
        id: k.id,
        data: {
          nazwa: skill?.name ?? k.skill ?? `system: ${k.system ?? "—"}`,
          opis: `${skill?.role ?? (k.system ? "system" : "—")} · → ${skill?.produces?.join(", ") || "—"}`,
          znaczniki,
          porty: wejscia(k),
          brakCapabilities: capabilities ? wymagane.filter((n) => !capabilities.has(n)) : [],
          bledy: problemy.filter((p) => p.krok === k.id && p.poziom === "blad").length,
          niepoprawny: false,
        },
      };
    });
    const zepsute = niepoprawne
      .filter((id) => !teraz.kroki.some((k) => k.id === id))
      .map((id) => ({
        id,
        data: {
          nazwa: id, opis: "krok do ręcznej poprawki w pliku", znaczniki: [], porty: [],
          brakCapabilities: [], bledy: 1, niepoprawny: true,
        },
      }));
    return [...zKrokow, ...zepsute];
  }, [teraz.kroki, poId, capabilities, problemy, niepoprawne, wejscia]);

  // Stan React Flow (zaznaczenie, wymiary, pozycja w trakcie ciagniecia) obok dokumentu.
  const [wezly, setWezly] = useState<Wezel[]>([]);
  useLayoutEffect(() => {
    setWezly((stare) => {
      const poprzednie = new Map(stare.map((w) => [w.id, w]));
      return dane.map((d) => ({
        ...poprzednie.get(d.id),
        ...d,
        type: "krok" as const,
        // Odpowiedz walidacji w trakcie przeciagania nie cofa wezla.
        position: (poprzednie.get(d.id)?.dragging ? poprzednie.get(d.id)!.position : (teraz.pozycje[d.id] ?? zastepcze[d.id])) ?? { x: 0, y: 0 },
        deletable: !d.data.niepoprawny,
      }));
    });
  }, [dane, teraz.pozycje, zastepcze]);

  const poZmianieWezlow = useCallback<OnNodesChange<Wezel>>(
    (zmiany) => {
      setWezly((w) => zmiany.applyTo(w));
      // Koniec przeciagania (takze wielu naraz i strzalkami) to jeden wpis w historii.
      const przesuniete = zmiany.getByType("position").filter((z) => z.dragging === false && z.position);
      if (przesuniete.length === 0) return;
      zmien((d) => {
        const nowe = przesuniete.filter((z) => {
          const stara = d.pozycje[z.id] ?? zastepcze[z.id];
          return stara?.x !== z.position!.x || stara?.y !== z.position!.y;
        });
        if (nowe.length === 0) return d;
        return { ...d, pozycje: { ...d.pozycje, ...Object.fromEntries(nowe.map((z) => [z.id, { x: z.position!.x, y: z.position!.y }])) } };
      });
    },
    [zmien, zastepcze],
  );

  const [zaznaczoneKrawedzie, setZaznaczoneKrawedzie] = useState<ReadonlySet<string>>(new Set());
  const krawedzie = useMemo<Edge[]>(() => {
    const widoczne = new Set([...teraz.kroki.map((k) => k.id), ...niepoprawne]);
    return teraz.kroki.flatMap((k) =>
      [...new Set(k.needs)]
        .filter((od) => widoczne.has(od))
        .map((od) => {
          const id = `${od}->${k.id}`;
          const cykl = zamykaCykl(teraz.kroki, od, k.id);
          return {
            id,
            source: od,
            target: k.id,
            selected: zaznaczoneKrawedzie.has(id),
            className: cykl ? "krawedz-cyklu" : undefined,
            style: cykl ? { stroke: "var(--fail)", strokeWidth: 2 } : undefined,
          };
        }),
    );
  }, [teraz.kroki, niepoprawne, zaznaczoneKrawedzie]);

  const wolnoPolaczyc = useCallback(
    ({ source, target }: Connection | Edge) =>
      !niepoprawne.includes(target) && !zamykaCykl(teraz.kroki, source, target),
    [teraz.kroki, niepoprawne],
  );

  function polacz({ source, target }: Connection) {
    zmien((d) => {
      const cel = d.kroki.find((k) => k.id === target);
      if (!cel || cel.needs.includes(source) || zamykaCykl(d.kroki, source, target)) return d;
      return { ...d, kroki: d.kroki.map((k) => (k === cel ? { ...k, needs: [...k.needs, source] } : k)) };
    });
  }

  function usun({ nodes, edges }: { nodes: Wezel[]; edges: Edge[] }) {
    const kroki = new Set(nodes.map((n) => n.id));
    const usuniete = new Set(edges.map((e) => e.id));
    zmien((d) => ({
      kroki: d.kroki
        .filter((k) => !kroki.has(k.id))
        .map((k) => {
          const needs = k.needs.filter((n) => !kroki.has(n) && !usuniete.has(`${n}->${k.id}`));
          return needs.length === k.needs.length ? k : { ...k, needs };
        }),
      pozycje: Object.fromEntries(Object.entries(d.pozycje).filter(([id]) => !kroki.has(id))),
    }));
  }

  function dodaj(skill: string, pozycja?: Pozycja) {
    zmien((d) => nowyKrok(d, skill, pozycja ?? { x: 40, y: 40 + d.kroki.length * 140 }, niepoprawne));
  }

  function upusc(e: DragEvent) {
    const skill = e.dataTransfer.getData(TYP_PRZECIAGANIA);
    if (!skill) return;
    e.preventDefault();
    dodaj(skill, screenToFlowPosition({ x: e.clientX, y: e.clientY }));
  }

  const [wersja, setWersja] = useState(wczytane.wersja);
  const [zapisuje, setZapisuje] = useState(false);
  const [zapisany, setZapisany] = useState<Dokument | null>(null);
  const [bladZapisu, setBladZapisu] = useState<string | null>(null);

  async function zapisz() {
    setZapisuje(true);
    setBladZapisu(null);
    const dokument = teraz;
    const nieznany = () => {
      setBladZapisu(NIEZNANY_WYNIK);
      // Kopia nie jest zadnym wpisem historii: plik moze sie roznic od kazdego, wiec wyjscie pyta.
      setZapisany({ ...dokument });
    };
    try {
      const r = await fetchZSesja(adresWorkflow(nazwa, projektId, "/structure"), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...dokument, wersja }),
      });
      if (r.ok) {
        const w: OdpowiedzZapisuStruktury = await r.json();
        setWersja(w.wersja);
        setZapisany(dokument);
        walidacja.przyjmij(dokument.kroki, w.problemy);
      } else {
        // Wersji nie odswiezamy: kolejny klik nie moze po cichu nadpisac cudzej zmiany.
        const blad = await szczegolBledu(r);
        if (r.status >= 500 || blad === LIMIT_CZASU_RUNNERA) nieznany();
        else setBladZapisu(`Nie zapisano: ${blad}`);
      }
    } catch {
      nieznany();
    } finally {
      setZapisuje(false);
    }
  }

  // Wzgledem ostatniego zapisu albo wczytania: cofniecie po zapisie to tez niezapisana zmiana.
  const niezapisane = teraz !== (zapisany ?? wczytane.dokument);
  useEffect(() => {
    niezapisaneRef.current = niezapisane;
    return () => {
      niezapisaneRef.current = false;
    };
  }, [niezapisane, niezapisaneRef]);

  const bledy = problemy.filter((p) => p.poziom === "blad").length;
  // Skill bez pomiaru needs/consumes albo nieznane capabilities: brak bledow niczego nie dowodzi.
  const niepewne =
    !swieze ||
    capabilities === null ||
    teraz.kroki.some((k) => k.skill && (poId.get(k.skill)?.needs == null || poId.get(k.skill)?.consumes == null));
  const stanWalidacji = !walidacja.aktualne ? "nie sprawdzono" : bledy > 0 ? `błędy: ${bledy}` : niepewne ? "nie sprawdzono" : "bez błędów";

  const zaznaczone = wezly.filter((w) => w.selected);
  const wybrany = zaznaczone.length === 1 ? teraz.kroki.find((k) => k.id === zaznaczone[0].id) : undefined;
  const ogolne = problemy.filter((p) => p.krok === null);

  return (
    <div className="flex h-[calc(100vh-200px)] min-h-[560px] flex-col border-0 border-t border-solid border-line md:-mx-7 md:-mb-7">
      <div className="flex flex-wrap items-center gap-2 border-0 border-b border-solid border-line bg-panel px-3 py-2 text-[13px]">
        <strong>{nazwa}</strong>
        <span className="text-muted">— {projekt}</span>
        <span data-testid="stan-walidacji" role="status" className={walidacja.aktualne && bledy > 0 ? "text-fail" : "text-muted"}>
          {stanWalidacji}
        </span>
        <span className="flex-1" />
        {zapisany === teraz && !zapisuje && !bladZapisu && <span role="status" className="text-ok">Zapisano</span>}
        <Przycisk
          wariant="tekstowy"
          onClick={() => {
            if (!niezapisane || window.confirm("Porzucić niezapisane zmiany?")) zamknij();
          }}
        >
          Inny workflow
        </Przycisk>
        <Przycisk wariant="drugorzedny" disabled={przeszle.length === 0} onClick={() => wykonaj({ typ: "cofnij" })}>Cofnij</Przycisk>
        <Przycisk wariant="drugorzedny" disabled={przyszle.length === 0} onClick={() => wykonaj({ typ: "ponow" })}>Ponów</Przycisk>
        <Przycisk wariant="drugorzedny" onClick={odNowa} disabled={offline || zapisuje}>Anuluj</Przycisk>
        <Przycisk onClick={() => void zapisz()} disabled={offline || zapisuje || teraz.kroki.length === 0}>Zapisz</Przycisk>
      </div>
      {offline && <p className="m-0 px-3 py-1 text-muted">Runner jest offline: zapis i walidacja są niedostępne.</p>}
      {bladZapisu && <p role="alert" className="m-0 px-3 py-1 text-fail">{bladZapisu}</p>}
      {!offline && walidacja.blad && <p className="m-0 px-3 py-1 text-muted">Nie sprawdzono: {walidacja.blad}</p>}
      {ogolne.map((p, i) => (
        <p key={i} className="m-0 px-3 py-1 text-fail">{p.komunikat}</p>
      ))}
      {niepoprawne.length > 0 && (
        <p className="m-0 px-3 py-1 text-wait">Kroki do ręcznej poprawki w pliku: {niepoprawne.join(", ")}</p>
      )}
      <div className="flex min-h-0 flex-1">
        <Paleta skille={skille} capabilities={capabilities} dodaj={dodaj} />
        <div
          data-testid="kanwa"
          className="min-w-0 flex-1"
          onDragOver={(e) => {
            if (e.dataTransfer.types.includes(TYP_PRZECIAGANIA)) e.preventDefault();
          }}
          onDrop={upusc}
        >
          <ReactFlow
            nodes={wezly}
            edges={krawedzie}
            nodeTypes={TYPY_WEZLOW}
            onNodesChange={poZmianieWezlow}
            onEdgesChange={(zmiany) =>
              setZaznaczoneKrawedzie((s) => {
                const nowe = new Set(s);
                for (const z of zmiany) if (z.type === "select") nowe[z.selected ? "add" : "delete"](z.id);
                return nowe;
              })
            }
            onConnect={polacz}
            isValidConnection={wolnoPolaczyc}
            onDelete={usun}
            // Ukryty Builder zostaje zamontowany: Backspace w innej sekcji nie moze usuwac krokow.
            deleteKeyCode={widoczny ? KLAWISZE_USUWANIA : null}
            selectNodesOnDrag={false}
            autoPanOnConnect={false}
            fitView={wczytane.dokument.kroki.length > 0}
            fitViewOptions={DOPASOWANIE}
            minZoom={0.2}
          >
            <Background />
            <Controls showInteractive={false} />
          </ReactFlow>
        </div>
        {wybrany && (
          <PanelWlasciwosci
            key={wybrany.id}
            krok={wybrany}
            skill={wybrany.skill ? poId.get(wybrany.skill) : undefined}
            wejscia={wejscia(wybrany)}
            problemy={problemy.filter((p) => p.krok === wybrany.id)}
            zmien={(pola) =>
              zmien((d) => {
                const k = d.kroki.find((x) => x.id === wybrany.id);
                if (!k || Object.entries(pola).every(([n, w]) => (k[n as keyof KrokStruktury] ?? null) === w)) return d;
                return { ...d, kroki: d.kroki.map((x) => (x === k ? { ...k, ...pola } : x)) };
              })
            }
          />
        )}
      </div>
    </div>
  );
}
