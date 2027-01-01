// Kafelek szablonu z katalogu na ekranie wyboru Buildera (HAR-197).
import { useId } from "react";
import { Kafelek } from "../ui/Kafelek";
import { Przycisk } from "../ui/Przycisk";

export function KafelekSzablonu({
  nazwa,
  projekt,
  liczbaKrokow,
  wylaczony,
  uzyj,
}: {
  nazwa: string;
  projekt: string;
  // null = brak danych, nie zero.
  liczbaKrokow: number | null;
  wylaczony: boolean;
  uzyj: () => void;
}) {
  // Ta sama nazwa moze byc w dwoch projektach, wiec id nie z nazwy.
  const id = useId();
  return (
    <article aria-labelledby={id} className="min-w-0">
      <Kafelek>
        <div className="flex flex-col gap-2.5">
          <h3 id={id} className="m-0 text-[15px] font-semibold">{nazwa}</h3>
          <p className="m-0 text-muted">{liczbaKrokow === null ? "liczba kroków nieznana" : `Kroki: ${liczbaKrokow}`}</p>
          <p className="m-0 text-muted">{projekt}</p>
          <div>
            <Przycisk disabled={wylaczony} onClick={uzyj}>
              Użyj szablonu
            </Przycisk>
          </div>
        </div>
      </Kafelek>
    </article>
  );
}
