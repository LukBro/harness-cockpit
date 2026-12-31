// Podmiana wybranych kluczy frontmattera bez biblioteki YAML (HAR-195): reszta zostaje bajt w bajt.
// PUT nadpisuje plik bez kopii, wiec ksztalt, ktorego nie umiemy bezpiecznie podmienic, to odmowa.
export type Zmiany = Record<string, string | string[]>;

// JSON.stringify to poprawny napis YAML; bez cudzyslowow tylko to, czego YAML nie przeczyta inaczej.
function napis(v: string): string {
  const prosty = /^\p{L}(?:[\p{L}\p{N} _./-]*[\p{L}\p{N}_./-])?$/u.test(v) && !/^(true|false|null|yes|no|on|off)$/i.test(v);
  return prosty ? v : JSON.stringify(v);
}

const zapis = (v: string | string[]) => (Array.isArray(v) ? `[${v.map(napis).join(", ")}]` : napis(v));

const bezKonca = (linia: string) => linia.replace(/\r?\n$/, "");
const pusta = (linia: string) => /^\s*(#.*)?$/.test(bezKonca(linia));

/** Nowy tekst frontmattera albo nazwa klucza, ktorego nie da sie bezpiecznie podmienic. */
export function zmienFrontmatter(fm: string, zmiany: Zmiany): { tekst: string } | { klucz: string } {
  const linie: string[] = fm.match(/[^\n]*\n|[^\n]+$/g) ?? [];
  const eol = fm.includes("\r\n") ? "\r\n" : "\n";
  for (const [klucz, wartosc] of Object.entries(zmiany)) {
    const wzor = new RegExp(`^(["']?)${klucz}\\1[ \\t]*:(?=\\s|$)`);
    const i = linie.findIndex((l) => wzor.test(l));
    if (i < 0) {
      linie.push(`${klucz}: ${zapis(wartosc)}${eol}`);
      continue;
    }
    const glowa = linie[i].match(wzor)![0];
    const reszta = bezKonca(linie[i].slice(glowa.length));
    // Blok klucza: linie wciete, pozycje listy `- ` z kolumny 0 i puste miedzy nimi.
    const dalszy = (l: string) => /^([ \t]+\S|-(\s|$))/.test(bezKonca(l));
    let koniec = i + 1;
    for (let j = i + 1; j < linie.length; j++) {
      if (dalszy(linie[j])) koniec = j + 1;
      else if (bezKonca(linie[j]).trim() !== "") break;
    }
    const nastepna = linie.slice(koniec).find((l) => !pusta(l));
    const blok = linie.slice(i + 1, koniec);
    const kolekcja = /^\s*(#.*)?$/.test(reszta);
    // Komentarz w bloku albo domkniecie poza nim: podmiana by je zgubila lub osierocila.
    const zKomentarzem = (l: string) => /(^|\s)#/.test(l);
    const skalarBlokowy = /^\s*[|>]/.test(reszta); // tam `#` w bloku to tresc
    // W skalarze blokowym komentarzem jest linia z `#` plytsza niz pierwsza niepusta linia bloku.
    const wciecie = (l: string) => l.length - l.trimStart().length;
    const tresc = wciecie(blok.find((l) => l.trim() !== "") ?? "");
    const komentarzWBloku = blok.some(skalarBlokowy ? (l) => /^\s*#/.test(l) && wciecie(l) < tresc : zKomentarzem);
    const zgubiKomentarz = blok.length > 0 && ((!kolekcja && zKomentarzem(reszta)) || komentarzWBloku);
    if (zgubiKomentarz || (nastepna !== undefined && (dalszy(nastepna) || /^[\]}]/.test(nastepna)))) {
      return { klucz };
    }
    const cytat = reszta.match(/^\s*("(?:\\.|[^"\\])*"|'(?:''|[^'])*'|\[[^\]]*\])/);
    const komentarz = blok.length === 0 || kolekcja ? ((cytat ? reszta.slice(cytat[0].length) : reszta).match(/\s+#.*$/)?.[0] ?? "") : "";
    linie.splice(i, koniec - i, `${glowa} ${zapis(wartosc)}${komentarz}${eol}`);
  }
  return { tekst: linie.join("") };
}
