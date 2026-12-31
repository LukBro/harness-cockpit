// Edytor skilla (HAR-195). Zapis idzie przez runnera; PUT nadpisuje plik bez kopii.
import { defaultKeymap, history, historyKeymap } from "@codemirror/commands";
import { EditorState } from "@codemirror/state";
import { EditorView, keymap } from "@codemirror/view";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import {
  odczytaj,
  type KrokStruktury,
  type NowySkill,
  type RolaZProfilem,
  type SkillNaLiscie,
  type SkillSzczegoly,
  type StrukturaWorkflowu,
  type WorkflowNaLiscie,
  type ZapisSkilla,
} from "../api";
import { Przycisk } from "../ui/Przycisk";
import { RamkaOstrzezenia } from "../ui/RamkaOstrzezenia";
import { StanBledu } from "../ui/StanBledu";
import { zmienFrontmatter, type Zmiany } from "./frontmatter";
import { RozniceZakresow } from "./RozniceZakresow";

const BRAK_PRODUCES = "Podaj przynajmniej jeden artefakt: puste pole dopuszcza tylko rola reviewer.";
const NIE_SPRAWDZONO = "Nie sprawdzono wpływu na workflow";
const KLASA_POLA = "box-border w-full rounded-control border border-solid border-control-line bg-control-bg px-3 py-2 font-sans text-[14px] text-ink";

export type Role = RolaZProfilem[] | "ladowanie" | { blad: string };
type Wspolne = {
  projektId: string;
  role: Role;
  skille: SkillNaLiscie[] | null; // null: listy nie pobrano
  capabilities: Record<string, string> | null;
  onZamknij: () => void;
  onZmiana: () => void;
  onKomunikat: (komunikat: string) => void;
};
// Trwajacy zapis blokuje zamkniecie: inaczej blad ginie, a spozniony sukces zamyka nowy edytor.
type Blokada = { zajete: boolean; setZajete: (z: boolean) => void };
type Pola = { nazwa: string; rola: string; consumes: string; produces: string; needs: string };
// `baza` to zawartosc pliku, z ktorego powstaje zapis; `pola` i `brief` to stan poczatkowy formularza.
type Wzor = { frontmatter: string; baza: Pola; pola: Pola; brief: string };

const PUSTE: Pola = { nazwa: "", rola: "", consumes: "", produces: "", needs: "" };
const PUSTY_WZOR: Wzor = { frontmatter: "", baza: PUSTE, pola: PUSTE, brief: "" };

const lista = (tekst: string) => tekst.split(",").map((x) => x.trim()).filter(Boolean);
const polaSkilla = (s: SkillSzczegoly): Pola => ({
  nazwa: s.name,
  rola: s.role,
  consumes: s.consumes.join(", "),
  produces: s.produces.join(", "),
  needs: s.needs.join(", "),
});

export function EdytorSkilla({ skillId, ...wspolne }: Wspolne & { skillId: string | null }) {
  const ref = useRef<HTMLDialogElement>(null);
  const idTytulu = useId();
  const [duplikat, setDuplikat] = useState<Wzor | null>(null);
  const [zajete, setZajete] = useState(false);
  const blokada = { zajete, setZajete };
  useEffect(() => {
    const d = ref.current!;
    if (!d.open) d.showModal();
  }, []);
  const nowy = skillId === null || duplikat !== null;
  return (
    <dialog
      ref={ref}
      aria-labelledby={idTytulu}
      // Sam `onCancel` nie wystarcza: powtorzony Escape zamyka dialog mimo preventDefault.
      onCancel={(e) => zajete && e.preventDefault()}
      onClose={() => (zajete ? ref.current!.showModal() : wspolne.onZamknij())}
      className="box-border w-[760px] max-w-[95vw] rounded-card border border-solid border-line bg-panel p-6 text-ink"
    >
      <h2 id={idTytulu} className="m-0 mb-4 text-[16px] font-semibold">
        {nowy ? "Nowy skill" : `Skill ${skillId}`}
      </h2>
      {nowy ? (
        <Formularz key="nowy" {...wspolne} {...blokada} wzor={duplikat ?? PUSTY_WZOR} />
      ) : (
        <Istniejacy {...wspolne} {...blokada} skillId={skillId} onDuplikuj={setDuplikat} />
      )}
      <Przycisk wariant="tekstowy" className="mt-4 -ml-2 px-2" disabled={zajete} onClick={wspolne.onZamknij}>
        Zamknij
      </Przycisk>
    </dialog>
  );
}

const adresSkilla = (id: string, projektId: string) => `/api/skills/${encodeURIComponent(id)}?project=${encodeURIComponent(projektId)}`;

// Bez udanego odczytu nie ma formularza: pusty formularz nadpisalby plik.
function Istniejacy({ skillId, onDuplikuj, ...wspolne }: Wspolne & Blokada & { skillId: string; onDuplikuj: (w: Wzor) => void }) {
  const [proba, setProba] = useState(0);
  const [wynik, setWynik] = useState<SkillSzczegoly | { blad: string } | null>(null);
  useEffect(() => {
    let anulowano = false;
    setWynik(null);
    odczytaj<SkillSzczegoly>(adresSkilla(skillId, wspolne.projektId)).then(
      (s) => !anulowano && setWynik(s),
      (e: Error) => !anulowano && setWynik({ blad: e.message }),
    );
    return () => {
      anulowano = true;
    };
  }, [skillId, wspolne.projektId, proba]);

  if (wynik === null) return <p className="text-muted">Ładowanie skilla…</p>;
  if ("blad" in wynik) return <StanBledu onPonow={() => setProba((p) => p + 1)}>Nie udało się odczytać skilla: {wynik.blad}</StanBledu>;
  const pola = polaSkilla(wynik);
  return (
    <Formularz
      {...wspolne}
      skill={wynik}
      wzor={{ frontmatter: wynik.frontmatter, baza: pola, pola, brief: wynik.brief }}
      onDuplikuj={onDuplikuj}
    />
  );
}

function Formularz({
  projektId,
  role,
  skille,
  capabilities,
  onZamknij,
  onZmiana,
  onKomunikat,
  zajete,
  setZajete,
  skill,
  wzor,
  onDuplikuj,
}: Wspolne & Blokada & { skill?: SkillSzczegoly; wzor: Wzor; onDuplikuj?: (w: Wzor) => void }) {
  const [id, setId] = useState("");
  const [pola, setPola] = useState(wzor.pola);
  const [brief, setBrief] = useState(wzor.brief);
  const [brakProduces, setBrakProduces] = useState(false);
  const [blad, setBlad] = useState<string | null>(null);
  const [potwierdzenie, setPotwierdzenie] = useState<"usun" | "przywroc" | null>(null);
  const idPowodu = useId();
  const idUsuwania = useId();
  const idTytuluUsuniecia = useId();

  // Nowy skill: pierwsza rola z kokpitu, poki czlowiek nie wybral.
  const rola = pola.rola || (Array.isArray(role) ? (role[0]?.rola ?? "") : "");
  const profil = Array.isArray(role) ? role.find((r) => r.rola === rola) : undefined;
  const ustaw = (klucz: keyof Pola) => (v: string) => {
    setPola((p) => ({ ...p, [klucz]: v }));
    if (klucz === "produces" || klucz === "rola") setBrakProduces(false);
  };

  // Kokpit zapisuje i usuwa tylko w .cockpit/skills (repo albo dom runnera).
  const edytowalny = !skill || /^(~\/)?\.cockpit\/skills\//.test(skill.sciezka);
  const powod = skill && !edytowalny
    ? `Skill leży w ${skill.sciezka.replace(/^~\//, "").split("/").slice(0, 2).join("/")}: kokpit zapisuje i usuwa tylko w .cockpit/skills.`
    : null;
  const lokalny = skill?.sciezka.startsWith(".cockpit/skills/") ?? false;
  const nadpisany = skill?.zakres === "nadpisany";

  // Nowy skill i duplikat przeslaniaja skill o tym samym id. Lista skilli pochodzi z cache, wiec
  // brak id na niej nie wystarcza: pytamy tez workflowy czytane na zywo, a nieodczytany liczy sie jak uzycie.
  const idCelu = skill ? skill.id : id.trim();
  const workflowy = useWorkflowy(projektId);
  const ostrzegac = skill
    ? pola.rola !== wzor.baza.rola || (["consumes", "produces", "needs"] as const).some((k) => pola[k] !== wzor.baza[k])
    : idCelu !== "" &&
      (skille === null ||
        skille.some((s) => s.id === idCelu) ||
        !Array.isArray(workflowy) ||
        workflowy.some(({ struktura }) => !czytelna(struktura) || struktura.kroki.some((k) => k.skill === idCelu)));
  const sprawdzam = ostrzegac && workflowy === "ladowanie";

  const brakujace = capabilities === null ? [] : lista(pola.needs).filter((n) => !Object.hasOwn(capabilities, n));

  // `sprawdz` biegnie po udanym zapisie i sam obsluguje swoje bledy.
  async function wyslij(url: string, init: RequestInit, sprawdz?: () => Promise<void>) {
    setZajete(true);
    setBlad(null);
    try {
      await odczytaj(url, init);
    } catch (e) {
      setBlad((e as Error).message);
      setPotwierdzenie(null);
      setZajete(false);
      return;
    }
    onZmiana();
    await sprawdz?.();
    onZamknij();
  }

  function zapisz(cel: "nadpisz" | "nowy" | "lokalny") {
    setBlad(null);
    if (rola !== "reviewer" && lista(pola.produces).length === 0) {
      setBrakProduces(true);
      return;
    }
    const skillId = cel === "nowy" ? id.trim() : skill!.id;
    // Nowy plik i kopia spoza .cockpit/skills moga nie miec id/name/role, a kokpit ich wymaga.
    const wymus = cel === "nowy" || !edytowalny;
    const zmiany: Zmiany = {};
    if (wymus) zmiany.id = skillId;
    if (wymus || pola.nazwa !== wzor.baza.nazwa) zmiany.name = pola.nazwa;
    if (wymus || rola !== wzor.baza.rola) zmiany.role = rola;
    for (const k of ["consumes", "produces", "needs"] as const) {
      if (pola[k] !== wzor.baza[k]) zmiany[k] = lista(pola[k]);
    }
    const wynik = zmienFrontmatter(wzor.frontmatter, zmiany);
    if ("klucz" in wynik) {
      setBlad(`Nie potrafię bezpiecznie zmienić pola „${wynik.klucz}” w tym pliku. Popraw go ręcznie.`);
      return;
    }
    const tresc = { frontmatter: wynik.tekst, brief };
    const projekt = `?project=${encodeURIComponent(projektId)}`;
    const json = (method: string, body: ZapisSkilla | NowySkill): RequestInit => ({
      method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (cel === "nadpisz") {
      void wyslij(adresSkilla(skillId, projektId), json("PUT", { ...tresc, scope: skill!.zakres === "globalny" ? "global" : "project" }));
    } else {
      void wyslij(`/api/skills${projekt}`, json("POST", { ...tresc, id: skillId, scope: "project" }));
    }
  }

  const usun = (scope: "project" | "global", sprawdz?: () => Promise<void>) =>
    void wyslij(`${adresSkilla(skill!.id, projektId)}&scope=${scope}`, { method: "DELETE" }, sprawdz);

  // Po usunieciu lokalnego moze wygrac .claude/skills albo .agents/skills, nie globalny.
  async function sprawdzPrzywrocenie() {
    try {
      const s = await odczytaj<SkillSzczegoly>(adresSkilla(skill!.id, projektId));
      if (s.zakres !== "globalny") onKomunikat(`Lokalny skill ${s.id} usunięty, ale zamiast globalnej obowiązuje wersja z ${s.sciezka}.`);
    } catch (e) {
      onKomunikat(`Lokalny skill ${skill!.id} usunięty, ale nie sprawdzono, która wersja obowiązuje: ${(e as Error).message}`);
    }
  }

  return (
    <div className="flex flex-col gap-3">
      {!skill && <Pole nazwa="Identyfikator" wartosc={id} onZmiana={setId} />}
      <Pole nazwa="Nazwa" wartosc={pola.nazwa} onZmiana={ustaw("nazwa")} />
      <PoleRoli role={role} rola={rola} profil={profil} onZmiana={ustaw("rola")} />
      <Pole nazwa="Konsumuje" wartosc={pola.consumes} onZmiana={ustaw("consumes")} podpowiedz="Artefakty po przecinku." />
      <Pole nazwa="Produkuje" wartosc={pola.produces} onZmiana={ustaw("produces")} podpowiedz="Artefakty po przecinku." blad={brakProduces ? BRAK_PRODUCES : null} />
      <Pole nazwa="Wymaga" wartosc={pola.needs} onZmiana={ustaw("needs")} podpowiedz={podpowiedzWymaga(capabilities)} />
      {brakujace.length > 0 && (
        <RamkaOstrzezenia>
          W projekcie {brakujace.map((n) => `brak ${n}`).join(", ")}. Uzupełnij capabilities w .cockpit/project.yaml.
        </RamkaOstrzezenia>
      )}
      {capabilities === null && lista(pola.needs).length > 0 && <p className="m-0 text-muted">Nie sprawdzono capabilities projektu.</p>}
      <div>
        <div className="mb-1">Brief</div>
        <Brief poczatek={wzor.brief} onZmiana={setBrief} />
      </div>
      {ostrzegac && <OstrzezenieWorkflow workflowy={workflowy} skille={skille} role={role} skillId={idCelu} baza={skill && wzor.baza} po={{ ...pola, rola }} />}
      {blad !== null && <StanBledu>{blad}</StanBledu>}
      {powod !== null && (
        <p id={idPowodu} className="m-0 text-muted">
          {powod}
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        <Przycisk disabled={zajete || sprawdzam || powod !== null} aria-describedby={powod !== null ? idPowodu : undefined} onClick={() => zapisz(skill ? "nadpisz" : "nowy")}>
          Zapisz
        </Przycisk>
        {skill && !lokalny && (
          <Przycisk wariant="drugorzedny" disabled={zajete || sprawdzam} onClick={() => zapisz("lokalny")}>
            Zapisz jako lokalny w tym projekcie
          </Przycisk>
        )}
        {skill && (
          <>
            <Przycisk wariant="drugorzedny" disabled={zajete} onClick={() => onDuplikuj!({ ...wzor, pola, brief })}>
              Duplikuj
            </Przycisk>
            {/* Przy nadpisanym usuniecie lokalnego to "Przywroc globalny": zawsze z roznica. */}
            <Przycisk
              wariant="drugorzedny"
              disabled={zajete || powod !== null || nadpisany}
              aria-describedby={powod !== null ? idPowodu : nadpisany ? idUsuwania : undefined}
              onClick={() => setPotwierdzenie("usun")}
            >
              Usuń
            </Przycisk>
          </>
        )}
        {nadpisany && (
          <Przycisk wariant="drugorzedny" disabled={zajete || powod !== null} aria-describedby={powod !== null ? idPowodu : undefined} onClick={() => setPotwierdzenie("przywroc")}>
            Przywróć globalny
          </Przycisk>
        )}
      </div>
      {nadpisany && powod === null && (
        <p id={idUsuwania} className="m-0 text-[13px] text-muted">
          Skill nadpisuje globalny: wersję lokalną usuwa „Przywróć globalny”, po pokazaniu różnicy.
        </p>
      )}
      {skill && potwierdzenie === "usun" && (
        <div role="alertdialog" aria-labelledby={idTytuluUsuniecia} className="rounded-card border border-solid border-warn-line bg-warn-bg p-4">
          <h3 id={idTytuluUsuniecia} className="m-0 mb-2 text-[15px] font-semibold">
            Usunąć skill {skill.id}?
          </h3>
          <p className="m-0 mb-3">
            Plik {skill.sciezka} zostanie usunięty{skill.zakres === "globalny" && " i zniknie ze wszystkich projektów tego runnera"}. Nie da się tego cofnąć z kokpitu.
          </p>
          <div className="flex gap-2">
            <Przycisk wariant="drugorzedny" disabled={zajete} onClick={() => setPotwierdzenie(null)}>
              Anuluj
            </Przycisk>
            <Przycisk disabled={zajete} onClick={() => usun(skill.zakres === "globalny" ? "global" : "project")}>
              Usuń skill
            </Przycisk>
          </div>
        </div>
      )}
      {skill && potwierdzenie === "przywroc" && (
        <RozniceZakresow
          adres={adresSkilla(skill.id, projektId)}
          skillId={skill.id}
          zajete={zajete}
          onAnuluj={() => setPotwierdzenie(null)}
          onPrzywroc={() => usun("project", sprawdzPrzywrocenie)}
        />
      )}
    </div>
  );
}

function podpowiedzWymaga(capabilities: Record<string, string> | null) {
  if (capabilities === null) return "Capabilities po przecinku. Nie odczytano capabilities projektu.";
  const nazwy = Object.keys(capabilities);
  return nazwy.length > 0 ? `Capabilities projektu po przecinku: ${nazwy.join(", ")}.` : "Projekt nie ma zdefiniowanych capabilities.";
}

// Opis i blad poza <label>: nazwa dostepna pola to sama etykieta.
function Pole({ nazwa, wartosc, onZmiana, podpowiedz, blad }: { nazwa: string; wartosc: string; onZmiana: (v: string) => void; podpowiedz?: string; blad?: string | null }) {
  const id = useId();
  const opisy = [podpowiedz && `${id}-opis`, blad && `${id}-blad`].filter(Boolean).join(" ");
  return (
    <div>
      <label htmlFor={id} className="mb-1 block">
        {nazwa}
      </label>
      <input id={id} value={wartosc} onChange={(e) => onZmiana(e.target.value)} aria-describedby={opisy || undefined} aria-invalid={blad ? true : undefined} className={KLASA_POLA} />
      {podpowiedz && (
        <p id={`${id}-opis`} className="m-0 mt-1 text-[12px] text-muted">
          {podpowiedz}
        </p>
      )}
      {blad && (
        <p id={`${id}-blad`} className="m-0 mt-1 text-[13px] text-fail">
          {blad}
        </p>
      )}
    </div>
  );
}

function PoleRoli({ role, rola, profil, onZmiana }: { role: Role; rola: string; profil?: RolaZProfilem; onZmiana: (v: string) => void }) {
  const id = useId();
  let opis: ReactNode = "Ładowanie ról…";
  if (Array.isArray(role)) opis = profil ? `tier ${profil.tier}, ${profil.zapis ? "z prawem zapisu" : "bez prawa zapisu"}` : "Skutek roli nieznany.";
  else if (role !== "ladowanie") opis = `Nie udało się pobrać ról: ${role.blad}`;
  return (
    <div>
      <label htmlFor={id} className="mb-1 block">
        Rola
      </label>
      <select id={id} value={rola} onChange={(e) => onZmiana(e.target.value)} aria-describedby={`${id}-opis`} className={KLASA_POLA}>
        {Array.isArray(role) ? (
          role.map((r) => (
            <option key={r.rola} value={r.rola}>
              {r.rola}
            </option>
          ))
        ) : (
          <option value={rola}>{rola}</option>
        )}
      </select>
      <p id={`${id}-opis`} className="m-0 mt-1 text-[12px] text-muted">
        {opis}
      </p>
    </div>
  );
}

// Nieedytowany brief idzie do zapisu jako oryginalny napis; `\r` zostaje trescia linii.
function Brief({ poczatek, onZmiana }: { poczatek: string; onZmiana: (v: string) => void }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const widok = new EditorView({
      parent: ref.current!,
      state: EditorState.create({
        doc: poczatek,
        extensions: [
          EditorState.lineSeparator.of("\n"),
          history(),
          keymap.of([...defaultKeymap, ...historyKeymap]),
          EditorView.lineWrapping,
          EditorView.contentAttributes.of({ "aria-label": "Brief" }),
          EditorView.updateListener.of((u) => {
            if (u.docChanged) onZmiana(u.state.sliceDoc());
          }),
        ],
      }),
    });
    return () => widok.destroy();
    // Edytor powstaje raz; `poczatek` i `onZmiana` sa stale przez zycie formularza.
  }, []);
  return <div ref={ref} className="max-h-[320px] min-h-[120px] overflow-auto rounded-control border border-solid border-control-line bg-control-bg font-mono text-[13px] [&_.cm-content]:min-h-[110px]" />;
}

// ---- ostrzezenie o workflow (AC5) ----------------------------------------------------------

type Workflow = { nazwa: string; struktura: StrukturaWorkflowu | null };
type Workflowy = Workflow[] | "ladowanie" | "blad";

// Bez krokow albo z niepoprawnym krokiem nie wiadomo, ktorych skilli workflow uzywa.
const czytelna = (s: StrukturaWorkflowu | null): s is StrukturaWorkflowu => s !== null && s.niepoprawne.length === 0 && s.kroki.length > 0;

// Pobierane przy otwarciu edytora, zeby wynik byl gotowy przed zapisem.
function useWorkflowy(projektId: string): Workflowy {
  const [wynik, setWynik] = useState<Workflowy>("ladowanie");
  useEffect(() => {
    let anulowano = false;
    const projekt = `?project=${encodeURIComponent(projektId)}`;
    (async () => {
      const nazwy = await odczytaj<WorkflowNaLiscie[]>(`/api/workflows${projekt}`);
      return Promise.all(
        nazwy.map(async ({ name }) => ({
          nazwa: name,
          struktura: await odczytaj<StrukturaWorkflowu>(`/api/workflows/${encodeURIComponent(name)}${projekt}`).catch(() => null),
        })),
      );
    })().then(
      (w) => !anulowano && setWynik(w),
      () => !anulowano && setWynik("blad"),
    );
    return () => {
      anulowano = true;
    };
  }, [projektId]);
  return wynik;
}

type Artefakty = { consumes: string[]; produces: string[] };

// Kontrakt krokow systemowych: powtorzenie `opis_kroku` z services/kroki_systemowe.py.
function systemowy({ system, capability }: KrokStruktury): Artefakty {
  if (system === "diff") return { consumes: [], produces: ["zmiana.diff", "zmienione-linie.json"] };
  if (system !== "check" || !capability) return { consumes: [], produces: [] };
  const dowod = `dowod-${capability}.json`;
  return capability === "mutate_diff"
    ? { consumes: ["zmienione-linie.json"], produces: [dowod, "mutanty.json"] }
    : { consumes: [], produces: [dowod] };
}

// Regula BRAK_ARTEFAKTU z services/workflow_walidacja.py: artefakt musi produkowac ktorys przodek.
function braki(kroki: KrokStruktury[], artefakty: (k: KrokStruktury) => Artefakty): string[] {
  const poId = new Map(kroki.map((k) => [k.id, k]));
  return kroki.flatMap((krok) => {
    const przodkowie = new Set<string>();
    const stos = [...(krok.needs ?? [])];
    for (let id = stos.pop(); id !== undefined; id = stos.pop()) {
      if (przodkowie.has(id) || !poId.has(id)) continue;
      przodkowie.add(id);
      stos.push(...(poId.get(id)!.needs ?? []));
    }
    const dostepne = new Set([...przodkowie].flatMap((id) => artefakty(poId.get(id)!).produces));
    const potrzebne = [...artefakty(krok).consumes];
    if (krok.skill && krok.foreach?.includes("#")) potrzebne.push(krok.foreach.split("#")[0]);
    return potrzebne.filter((a) => !dostepne.has(a)).map((a) => `${krok.id}:${a}`);
  });
}

function OstrzezenieWorkflow({ workflowy, skille, role, skillId, baza, po }: { workflowy: Workflowy; skille: SkillNaLiscie[] | null; role: Role; skillId: string; baza?: Pola; po: Pola }) {
  const profil = (rola: string | null | undefined) => (Array.isArray(role) ? role.find((r) => r.rola === rola) : undefined);
  function tresc() {
    if (workflowy === "ladowanie") return <p className="m-0 text-muted">Sprawdzam wpływ na workflow…</p>;
    if (workflowy === "blad") return <RamkaOstrzezenia>{NIE_SPRAWDZONO}: nie udało się pobrać listy workflow.</RamkaOstrzezenia>;
    const rejestr = new Map(skille?.map((s) => [s.id, s]));
    // "Przed" istniejacego skilla to plik z formularza (`baza`), bo lista bywa nieswieza;
    // nowego i duplikatu to wpis listy o docelowym id: to jego przesloni zapis.
    const przed = baza
      ? { role: baza.rola, consumes: lista(baza.consumes), produces: lista(baza.produces), needs: lista(baza.needs) }
      : rejestr.get(skillId);
    const profilPrzed = profil(przed?.role);
    const profilPo = profil(po.rola);
    // Rola bez prawa zapisu nie ma Basha, wiec skill z `needs` psuje krok (workflow_walidacja.py).
    const bezBasha = (needs: string[], p: RolaZProfilem | undefined) => needs.length > 0 && p !== undefined && !p.zapis;
    const zepsute: string[] = [];
    const niesprawdzone: string[] = [];
    for (const { nazwa, struktura } of workflowy) {
      // Skill spoza rejestru albo z problemem: jego artefaktow nie znamy.
      const nieznany = (k: KrokStruktury) => !!k.skill && (!rejestr.has(k.skill) || rejestr.get(k.skill)!.problem != null);
      if (skille === null || !czytelna(struktura) || struktura.kroki.some(nieznany)) {
        niesprawdzone.push(nazwa);
        continue;
      }
      // Workflow bez tego skilla nie zmienia sie od zapisu.
      if (!struktura.kroki.some((k) => k.skill === skillId)) continue;
      const z = (edytowany: Artefakty) => (k: KrokStruktury): Artefakty => {
        if (!k.skill) return systemowy(k);
        if (k.skill === skillId) return edytowany;
        const s = rejestr.get(k.skill);
        return { consumes: s?.consumes ?? [], produces: s?.produces ?? [] };
      };
      const byly = new Set(braki(struktura.kroki, z({ consumes: przed?.consumes ?? [], produces: przed?.produces ?? [] })));
      const nowe = braki(struktura.kroki, z({ consumes: lista(po.consumes), produces: lista(po.produces) }));
      const stracilBasha = bezBasha(lista(po.needs), profilPo) && !bezBasha(przed?.needs ?? [], profilPrzed);
      if (nowe.some((b) => !byly.has(b)) || (przed?.needs != null && stracilBasha)) zepsute.push(nazwa);
      // Struktura kroku nie niesie `tier`, wiec zmiany tieru nie ma z czym porownac.
      if (przed?.needs == null || !profilPrzed || !profilPo || profilPrzed.tier !== profilPo.tier) niesprawdzone.push(nazwa);
    }
    return (
      <>
        {zepsute.length > 0 && <RamkaOstrzezenia>Po zapisie przestaną się walidować: {zepsute.join(", ")}.</RamkaOstrzezenia>}
        {niesprawdzone.length > 0 && (
          <RamkaOstrzezenia>
            {NIE_SPRAWDZONO}: {niesprawdzone.join(", ")}.
          </RamkaOstrzezenia>
        )}
        {zepsute.length === 0 && niesprawdzone.length === 0 && <p className="m-0 text-muted">Żaden workflow tego projektu nie straci artefaktu ani nie zyska capability w roli bez prawa zapisu.</p>}
      </>
    );
  }
  return (
    <section aria-label="Ostrzeżenie o workflow" className="flex flex-col gap-2">
      {tresc()}
    </section>
  );
}
