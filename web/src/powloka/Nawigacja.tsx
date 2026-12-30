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

export function Nawigacja({ adres, idz }: { adres: Adres; idz: (a: Adres) => void }) {
  return (
    <nav aria-label="Sekcje">
      {SEKCJE.map((s) => (
        <button
          key={s.adres}
          type="button"
          aria-current={s.adres === adres ? "page" : undefined}
          onClick={() => idz(s.adres)}
          className={cn(
            "box-border block w-full cursor-pointer border-0 border-l-[3px] border-solid py-[11px] pr-5 pl-[17px] text-left font-sans text-[14px] focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-nav-active-bar",
            s.adres === adres
              ? "border-nav-active-bar bg-nav-active-bg font-medium text-nav-strong"
              : "border-transparent bg-transparent text-nav-text",
          )}
        >
          {s.nazwa}
        </button>
      ))}
    </nav>
  );
}

// Telefon: trzy pozycje zamiast paska bocznego.
export function DolnyPasek({ adres, ja, idz, pokazJa }: { adres: Adres; ja: boolean; idz: (a: Adres) => void; pokazJa: () => void }) {
  const pozycja = (nazwa: string, aktywna: boolean, onClick: () => void) => (
    <button
      type="button"
      aria-current={aktywna ? "page" : undefined}
      onClick={onClick}
      className={cn(
        "flex-1 cursor-pointer border-0 bg-transparent py-4 font-sans text-[14px]",
        aktywna ? "font-medium text-nav-strong" : "text-nav-text",
      )}
    >
      {nazwa}
    </button>
  );
  return (
    <div data-testid="pasek-dolny" className="fixed inset-x-0 bottom-0 z-10 flex bg-nav md:hidden">
      {pozycja("Runy", !ja && adres === "/runy", () => idz("/runy"))}
      {pozycja("Uruchom", !ja && adres === "/", () => idz("/"))}
      {pozycja("Ja", ja, pokazJa)}
    </div>
  );
}
