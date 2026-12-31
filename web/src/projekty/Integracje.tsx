// Integracje (HAR-194): brak API konfiguracji, wiec stan jawnie niedostepny, bez pol i zapisu.
import type { WarunekGotowosci } from "../api";
import { StanNiedostepny } from "../ui/StanNiedostepny";
import { StanIPowod } from "./Gotowosc";

export function Integracje({ warunek }: { warunek: WarunekGotowosci | undefined }) {
  return (
    <section aria-label="Integracje">
      <h2 className="m-0 mb-3 text-[16px] font-semibold">Integracje</h2>
      <StanNiedostepny>
        Kokpit nie ma jeszcze API do odczytu i zapisu konfiguracji integracji (Linear: zespół i wzorzec identyfikatora,
        GitHub, brak).
      </StanNiedostepny>
      {/* Wynik z ostatniego sprawdzenia gotowosci; samo otwarcie sekcji niczego nie sprawdza. */}
      {warunek && (
        <div className="mt-3 flex flex-wrap gap-3">
          <b>Integracja ticketowa</b>
          <StanIPowod warunek={warunek} />
        </div>
      )}
    </section>
  );
}
