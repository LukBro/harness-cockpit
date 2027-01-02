import { cn } from "../ui/Przycisk";

export const SEKCJE = [
  { nazwa: "Projekty", adres: "/projekty" },
  { nazwa: "Skille", adres: "/skille" },
  { nazwa: "Workflowy", adres: "/" },
  { nazwa: "Builder", adres: "/builder" },
  { nazwa: "Runy", adres: "/runy" },
  { nazwa: "Statystyki", adres: "/statystyki" },
  { nazwa: "Ustawienia", adres: "/ustawienia" },
] as const;

export type Adres = (typeof SEKCJE)[number]["adres"];

// Liczba jest poza nazwa dostepna przycisku (zostaje "Runy"), czytnik dostaje ja jako opis z title.
function opisLicznika(licznik: number) {
  return licznik > 0 ? { title: `Nieprzeczytane powiadomienia: ${licznik}` } : {};
}

function Licznik({ licznik }: { licznik: number }) {
  if (licznik <= 0) return null;
  return (
    <span aria-hidden="true" data-licznik-powiadomien className="ml-2 inline-block min-w-[18px] rounded-full bg-nav-active-bar px-1 text-center text-[12px] font-semibold text-nav">
      {licznik}
    </span>
  );
}

export function Nawigacja({ adres, idz, licznik }: { adres: Adres | null; idz: (a: Adres) => void; licznik: number }) {
  return (
    <nav aria-label="Sekcje">
      {SEKCJE.map((s) => (
        <button
          key={s.adres}
          type="button"
          aria-current={s.adres === adres ? "page" : undefined}
          onClick={() => idz(s.adres)}
          {...(s.adres === "/runy" && opisLicznika(licznik))}
          className={cn(
            "box-border block w-full cursor-pointer border-0 border-l-[3px] border-solid py-[11px] pr-5 pl-[17px] text-left font-sans text-[14px] focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-nav-active-bar",
            s.adres === adres
              ? "border-nav-active-bar bg-nav-active-bg font-medium text-nav-strong"
              : "border-transparent bg-transparent text-nav-text",
          )}
        >
          {s.nazwa}
          {s.adres === "/runy" && <Licznik licznik={licznik} />}
        </button>
      ))}
    </nav>
  );
}

// Telefon: trzy pozycje zamiast paska bocznego.
export function DolnyPasek({ adres, ja, idz, pokazJa, licznik }: { adres: Adres; ja: boolean; idz: (a: Adres) => void; pokazJa: () => void; licznik: number }) {
  const pozycja = (nazwa: string, aktywna: boolean, onClick: () => void, nieprzeczytane = 0) => (
    <button
      type="button"
      aria-current={aktywna ? "page" : undefined}
      onClick={onClick}
      {...opisLicznika(nieprzeczytane)}
      className={cn(
        "flex-1 cursor-pointer border-0 bg-transparent py-4 font-sans text-[14px]",
        aktywna ? "font-medium text-nav-strong" : "text-nav-text",
      )}
    >
      {nazwa}
      <Licznik licznik={nieprzeczytane} />
    </button>
  );
  return (
    <div data-testid="pasek-dolny" className="fixed inset-x-0 bottom-0 z-10 flex bg-nav md:hidden">
      {pozycja("Runy", !ja && adres === "/runy", () => idz("/runy"), licznik)}
      {pozycja("Uruchom", !ja && adres === "/", () => idz("/"))}
      {pozycja("Ja", ja, pokazJa)}
    </div>
  );
}
