import type { SkillNaLiscie } from "../api";
import { Kafelek } from "../ui/Kafelek";
import { Przycisk } from "../ui/Przycisk";
import { RamkaOstrzezenia } from "../ui/RamkaOstrzezenia";

// null to brak pomiaru, nie pusta lista.
const lista = (v: string[] | null) => (v === null ? "nieznane" : v.length === 0 ? "—" : v.join(", "));

export function KafelekSkilla({
  skill,
  capabilities,
  onEdytuj,
}: {
  skill: SkillNaLiscie;
  // null: nie udalo sie (jeszcze) odczytac .cockpit/project.yaml
  capabilities: Record<string, string> | null;
  onEdytuj: (id: string) => void;
}) {
  const brakujace = capabilities === null ? [] : (skill.needs ?? []).filter((n) => !Object.hasOwn(capabilities, n));
  return (
    <article aria-label={`Skill ${skill.id}`} className="min-w-0">
      <Kafelek>
        <div className="flex flex-col gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="m-0 text-[15px] font-semibold">{skill.name}</h3>
            <span className="rounded-control border border-solid border-line px-2 py-0.5 text-[12px] text-muted">{skill.zakres}</span>
          </div>
          <p className="m-0 font-mono text-[12px] text-muted">{skill.id}</p>
          <p className="m-0 text-muted">Rola: {skill.role ?? "nieznane"}</p>
          <p className="m-0 text-muted">Konsumuje: {lista(skill.consumes)}</p>
          <p className="m-0 text-muted">Produkuje: {lista(skill.produces)}</p>
          <p className="m-0 text-muted">
            Wymaga: {lista(skill.needs)}
            {capabilities === null && (skill.needs?.length ?? 0) > 0 && " (nie sprawdzono w projekcie)"}
          </p>
          {brakujace.length > 0 && <RamkaOstrzezenia>Niedostępny: {brakujace.map((n) => `brak ${n}`).join(", ")}</RamkaOstrzezenia>}
          {skill.problem !== null && <RamkaOstrzezenia>{skill.problem}</RamkaOstrzezenia>}
          <div>
            <Przycisk wariant="drugorzedny" aria-label={`Edytuj skill ${skill.id}`} onClick={() => onEdytuj(skill.id)}>
              Edytuj
            </Przycisk>
          </div>
        </div>
      </Kafelek>
    </article>
  );
}
