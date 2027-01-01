// Sekcja Skille (HAR-195): biblioteka kafelkow aktywnego projektu i edytor.
import { useEffect, useState } from "react";
import { odczytaj, type CapabilitiesProjektu, type ListaRol, type ListaSkilli, type RunnerZespolu } from "./api";
import type { Adres } from "./powloka/Nawigacja";
import type { StanProjektu } from "./powloka/Projekt";
import { EdytorSkilla, type Role } from "./skille/EdytorSkilla";
import { KafelekSkilla } from "./skille/KafelekSkilla";
import { krokBezProjektu } from "./stany-puste";
import { Przycisk } from "./ui/Przycisk";
import { RamkaOstrzezenia } from "./ui/RamkaOstrzezenia";
import { Siatka } from "./ui/Siatka";
import { StanBledu } from "./ui/StanBledu";
import { StanPusty } from "./ui/StanPusty";

const KLASA_FILTRA = "ml-2 rounded-control border border-solid border-control-line bg-control-bg px-3 py-2 font-sans text-[14px] text-ink";

export function Skille({
  projektId,
  runnerOnline,
  runnery,
  projekty,
  idz,
}: {
  projektId: string;
  runnerOnline: boolean;
  runnery: RunnerZespolu[] | null;
  projekty: StanProjektu["projekty"];
  idz: (a: Adres) => void;
}) {
  const [proba, setProba] = useState(0);
  const [skille, setSkille] = useState<ListaSkilli | { blad: string } | null>(null);
  const [role, setRole] = useState<Role>("ladowanie");
  const [capabilities, setCapabilities] = useState<Record<string, string> | null>(null);
  const [filtrRoli, setFiltrRoli] = useState("");
  const [filtrZakresu, setFiltrZakresu] = useState("");
  // skillId null = nowy skill
  const [edytor, setEdytor] = useState<{ skillId: string | null } | null>(null);
  const [odswiezanie, setOdswiezanie] = useState<"nie" | "tak" | { blad: string }>("nie");

  // Skutek akcji, ktora sie udala, ale nie tak, jak czlowiek mogl oczekiwac.
  const [komunikat, setKomunikat] = useState<string | null>(null);

  useEffect(() => {
    if (projektId === "") return;
    let anulowano = false;
    const id = encodeURIComponent(projektId);
    odczytaj<ListaSkilli>(`/api/skills?project=${id}`).then(
      (l) => !anulowano && setSkille(l),
      (e: Error) => !anulowano && setSkille({ blad: e.message }),
    );
    odczytaj<ListaRol>("/api/role").then(
      (l) => !anulowano && setRole(l.role),
      (e: Error) => !anulowano && setRole({ blad: e.message }),
    );
    odczytaj<CapabilitiesProjektu>(`/api/projects/${id}`).then(
      (c) => !anulowano && setCapabilities(c.capabilities),
      () => !anulowano && setCapabilities(null),
    );
    return () => {
      anulowano = true;
    };
  }, [projektId, proba]);

  async function odswiezKatalog() {
    setOdswiezanie("tak");
    setKomunikat(null);
    // Trasa pyta pierwszego runnera online w zespole: skutek dla tego projektu pokazuje tylko data.
    const data = () =>
      odczytaj<ListaSkilli>(`/api/skills?project=${encodeURIComponent(projektId)}`).then(
        (l) => ({ at: l.odswiezono_at }),
        (e: Error) => ({ blad: e.message }),
      );
    const przed = await data();
    try {
      await odczytaj("/api/katalog/odswiez", { method: "POST" });
    } catch (e) {
      setOdswiezanie({ blad: (e as Error).message });
      return;
    }
    setProba((p) => p + 1);
    const po = await data();
    if ("blad" in przed || "blad" in po) {
      const powod = "blad" in po ? po.blad : "blad" in przed ? przed.blad : "";
      setKomunikat(`Nie sprawdzono, czy odświeżono katalog tego projektu: ${powod}`);
    } else if (po.at === przed.at) {
      setKomunikat(
        po.at === null
          ? "Nie potwierdzono odświeżenia katalogu tego projektu: nie ma w nim skilli, które by to pokazały."
          : "Katalogu tego projektu nie odświeżono: data katalogu się nie zmieniła. Odświeżenie mogło trafić na inny runner zespołu.",
      );
    }
    setOdswiezanie("nie");
  }

  function otworz(skillId: string | null) {
    setKomunikat(null);
    setEdytor({ skillId });
  }

  if (projektId === "") {
    const krok = krokBezProjektu(runnery, projekty);
    if (krok) return <StanPusty id={krok} runnery={runnery} naAkcje={idz} />;
    return <p className="text-muted">Wybierz projekt, aby zobaczyć skille.</p>;
  }

  function biblioteka() {
    if (skille === null) return <p className="text-muted">Ładowanie skilli…</p>;
    if ("blad" in skille) return <StanBledu onPonow={() => setProba((p) => p + 1)}>Nie udało się pobrać skilli: {skille.blad}</StanBledu>;
    if (skille.skille.length === 0) {
      return <p className="text-muted">{skille.odswiezono_at === null ? "Katalog tego projektu nie ma skilli albo nie był jeszcze odświeżony." : "W tym projekcie nie ma skilli."}</p>;
    }
    const widoczne = skille.skille.filter((s) => (filtrRoli === "" || s.role === filtrRoli) && (filtrZakresu === "" || s.zakres === filtrZakresu));
    // Liczone z calej listy, nie z filtrow. odswiezono_at === null = nie wiadomo.
    const globalny = skille.skille.find((s) => s.zakres === "globalny" && s.problem === null);
    const tylkoGlobalne = runnerOnline && skille.odswiezono_at !== null && skille.skille.every((s) => s.zakres === "globalny");
    return (
      <>
        {tylkoGlobalne && globalny && <StanPusty id="zero-skilli" naAkcje={() => otworz(globalny.id)} />}
        {widoczne.length === 0 ? (
          <p className="text-muted">Żaden skill nie pasuje do filtrów.</p>
        ) : (
          <Siatka>
            {widoczne.map((s) => (
              <KafelekSkilla key={s.id} skill={s} capabilities={capabilities} onEdytuj={otworz} />
            ))}
          </Siatka>
        )}
      </>
    );
  }

  return (
    <div className="max-w-[720px]">
      <div className="mb-4 flex flex-wrap items-center gap-3">
        <Przycisk onClick={() => otworz(null)}>Nowy skill</Przycisk>
        <Przycisk wariant="drugorzedny" disabled={odswiezanie === "tak"} onClick={() => void odswiezKatalog()}>
          {odswiezanie === "tak" ? "Odświeżam…" : "Odśwież katalog"}
        </Przycisk>
        <label>
          Filtr roli
          <select value={filtrRoli} onChange={(e) => setFiltrRoli(e.target.value)} className={KLASA_FILTRA}>
            <option value="">wszystkie</option>
            {Array.isArray(role) &&
              role.map((r) => (
                <option key={r.rola} value={r.rola}>
                  {r.rola}
                </option>
              ))}
          </select>
        </label>
        <label>
          Filtr zakresu
          <select value={filtrZakresu} onChange={(e) => setFiltrZakresu(e.target.value)} className={KLASA_FILTRA}>
            <option value="">wszystkie</option>
            {["globalny", "lokalny", "nadpisany"].map((z) => (
              <option key={z} value={z}>
                {z}
              </option>
            ))}
          </select>
        </label>
      </div>
      {typeof odswiezanie === "object" && <StanBledu>Nie udało się odświeżyć katalogu: {odswiezanie.blad}</StanBledu>}
      <div role="status">{komunikat !== null && <RamkaOstrzezenia>{komunikat}</RamkaOstrzezenia>}</div>
      <section aria-label="Biblioteka skilli">{biblioteka()}</section>
      {edytor && (
        <EdytorSkilla
          skillId={edytor.skillId}
          projektId={projektId}
          role={role}
          skille={skille && "skille" in skille ? skille.skille : null}
          capabilities={capabilities}
          onZamknij={() => setEdytor(null)}
          onZmiana={() => setProba((p) => p + 1)}
          onKomunikat={setKomunikat}
        />
      )}
    </div>
  );
}
