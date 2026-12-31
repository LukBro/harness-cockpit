// Potwierdzenie "Przywroc globalny": aktywne dopiero po odczycie obu wersji i pokazaniu roznicy.
import { useEffect, useId, useState } from "react";
import { odczytaj, type SkillSzczegoly } from "../api";
import { Przycisk } from "../ui/Przycisk";

type Linia = { znak: " " | "-" | "+"; tekst: string };

// shortcut: LCS tylko dla srodka do 4 mln komorek; wiekszy pokazujemy jako "cale usuniete, cale dodane".
export function roznica(stare: string, nowe: string): Linia[] {
  const a = stare.split("\n");
  const b = nowe.split("\n");
  let p = 0;
  while (p < a.length && p < b.length && a[p] === b[p]) p++;
  let k = 0;
  while (k < a.length - p && k < b.length - p && a[a.length - 1 - k] === b[b.length - 1 - k]) k++;
  const sa = a.slice(p, a.length - k);
  const sb = b.slice(p, b.length - k);
  const srodek: Linia[] = [];
  let i = 0;
  let j = 0;
  if (sa.length * sb.length <= 4_000_000) {
    const t = Array.from({ length: sa.length + 1 }, () => new Uint32Array(sb.length + 1));
    for (let x = sa.length - 1; x >= 0; x--) {
      for (let y = sb.length - 1; y >= 0; y--) t[x][y] = sa[x] === sb[y] ? t[x + 1][y + 1] + 1 : Math.max(t[x + 1][y], t[x][y + 1]);
    }
    while (i < sa.length && j < sb.length) {
      if (sa[i] === sb[j]) {
        srodek.push({ znak: " ", tekst: sa[i++] });
        j++;
      } else if (t[i + 1][j] >= t[i][j + 1]) srodek.push({ znak: "-", tekst: sa[i++] });
      else srodek.push({ znak: "+", tekst: sb[j++] });
    }
  }
  while (i < sa.length) srodek.push({ znak: "-", tekst: sa[i++] });
  while (j < sb.length) srodek.push({ znak: "+", tekst: sb[j++] });
  const wspolne = (tekst: string): Linia => ({ znak: " ", tekst });
  return [...a.slice(0, p).map(wspolne), ...srodek, ...a.slice(a.length - k).map(wspolne)];
}

const calosc = (s: SkillSzczegoly) => `---\n${s.frontmatter}---\n${s.brief}`;

type Stan = "ladowanie" | { blad: string } | { lokalny: string; globalny: string };

export function RozniceZakresow({
  adres,
  skillId,
  zajete,
  onAnuluj,
  onPrzywroc,
}: {
  // /api/skills/{id}?project=...
  adres: string;
  skillId: string;
  zajete: boolean;
  onAnuluj: () => void;
  onPrzywroc: () => void;
}) {
  const idTytulu = useId();
  const [stan, setStan] = useState<Stan>("ladowanie");

  // Obie wersje swiezo z dysku, nie z formularza.
  useEffect(() => {
    let anulowano = false;
    const wersja = (url: string, ktorej: string) =>
      odczytaj<SkillSzczegoly>(url).catch((e: Error) => {
        throw new Error(`Nie udało się odczytać wersji ${ktorej}: ${e.message}`);
      });
    Promise.all([wersja(adres, "lokalnej"), wersja(`${adres}&scope=global`, "globalnej")]).then(
      ([l, g]) => !anulowano && setStan({ lokalny: calosc(l), globalny: calosc(g) }),
      (e: Error) => !anulowano && setStan({ blad: e.message }),
    );
    return () => {
      anulowano = true;
    };
  }, [adres]);

  const gotowe = typeof stan === "object" && "lokalny" in stan;
  return (
    <div role="alertdialog" aria-labelledby={idTytulu} className="mt-4 rounded-card border border-solid border-warn-line bg-warn-bg p-4">
      <h3 id={idTytulu} className="m-0 mb-2 text-[15px] font-semibold">
        Przywrócić globalny skill {skillId}?
      </h3>
      <p className="m-0 mb-2">Plik lokalny zostanie usunięty i nie da się go odzyskać z kokpitu.</p>
      {stan === "ladowanie" && <p className="text-muted">Odczytuję obie wersje…</p>}
      {typeof stan === "object" && "blad" in stan && (
        <p role="alert" className="text-fail">
          {stan.blad}
        </p>
      )}
      {gotowe && stan.lokalny === stan.globalny && <p>Brak różnic między wersją lokalną i globalną.</p>}
      {gotowe && stan.lokalny !== stan.globalny && (
        <>
          <p className="m-0 text-[13px] text-muted">„-” tylko w lokalnej (zniknie), „+” tylko w globalnej (wróci).</p>
          <pre className="max-h-[320px] overflow-auto whitespace-pre-wrap rounded-control bg-panel p-3 font-mono text-[12px]">
            {roznica(stan.lokalny, stan.globalny).map((l, i) => (
              <div key={i} className={l.znak === "-" ? "text-fail" : l.znak === "+" ? "text-accent" : undefined}>
                {l.znak} {l.tekst}
              </div>
            ))}
          </pre>
        </>
      )}
      <div className="flex flex-wrap gap-2">
        <Przycisk wariant="drugorzedny" disabled={zajete} onClick={onAnuluj}>
          Anuluj
        </Przycisk>
        <Przycisk disabled={!gotowe || zajete} onClick={onPrzywroc}>
          Usuń lokalny i przywróć globalny
        </Przycisk>
      </div>
    </div>
  );
}
