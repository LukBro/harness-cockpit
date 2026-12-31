// Sekcja Skille (HAR-195): biblioteka kafelkow aktywnego projektu i edytor.
import { useEffect, useState } from "react";
import { odczytaj, type CapabilitiesProjektu, type ListaRol, type ListaSkilli } from "./api";
import { EdytorSkilla, type Role } from "./skille/EdytorSkilla";
import { KafelekSkilla } from "./skille/KafelekSkilla";
import { Przycisk } from "./ui/Przycisk";
import { Siatka } from "./ui/Siatka";
import { StanBledu } from "./ui/StanBledu";

const KLASA_FILTRA = "ml-2 rounded-control border border-solid border-control-line bg-control-bg px-3 py-2 font-sans text-[14px] text-ink";

export function Skille({ projektId }: { projektId: string }) {
  const [proba, setProba] = useState(0);
  const [skille, setSkille] = useState<ListaSkilli | { blad: string } | null>(null);
  const [role, setRole] = useState<Role>("ladowanie");
  const [capabilities, setCapabilities] = useState<Record<string, string> | null>(null);
  const [filtrRoli, setFiltrRoli] = useState("");
  const [filtrZakresu, setFiltrZakresu] = useState("");
  // skillId null = nowy skill
  const [edytor, setEdytor] = useState<{ skillId: string | null } | null>(null);
  const [odswiezanie, setOdswiezanie] = useState<"nie" | "tak" | { blad: string }>("nie");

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
    try {
      await odczytaj("/api/katalog/odswiez", { method: "POST" });
      setOdswiezanie("nie");
      setProba((p) => p + 1);
    } catch (e) {
      setOdswiezanie({ blad: (e as Error).message });
    }
  }

  if (projektId === "") return <p className="text-muted">Wybierz projekt, aby zobaczyć skille.</p>;

  function biblioteka() {
    if (skille === null) return <p className="text-muted">Ładowanie skilli…</p>;
    if ("blad" in skille) return <StanBledu onPonow={() => setProba((p) => p + 1)}>Nie udało się pobrać skilli: {skille.blad}</StanBledu>;
    if (skille.skille.length === 0) {
      return <p className="text-muted">{skille.odswiezono_at === null ? "Katalog tego projektu nie ma skilli albo nie był jeszcze odświeżony." : "W tym projekcie nie ma skilli."}</p>;
    }
    const widoczne = skille.skille.filter((s) => (filtrRoli === "" || s.role === filtrRoli) && (filtrZakresu === "" || s.zakres === filtrZakresu));
    if (widoczne.length === 0) return <p className="text-muted">Żaden skill nie pasuje do filtrów.</p>;
    return (
      <Siatka>
        {widoczne.map((s) => (
          <KafelekSkilla key={s.id} skill={s} capabilities={capabilities} onEdytuj={(skillId) => setEdytor({ skillId })} />
        ))}
      </Siatka>
    );
  }

  return (
    <div className="max-w-[720px]">
      <div className="mb-4 flex flex-wrap items-center gap-3">
        <Przycisk onClick={() => setEdytor({ skillId: null })}>Nowy skill</Przycisk>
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
      <section aria-label="Biblioteka skilli">{biblioteka()}</section>
      {edytor && (
        <EdytorSkilla
          skillId={edytor.skillId}
          projektId={projektId}
          role={role}
          skille={skille && "skille" in skille ? skille.skille : []}
          capabilities={capabilities}
          onZamknij={() => setEdytor(null)}
          onZmiana={() => setProba((p) => p + 1)}
        />
      )}
    </div>
  );
}
