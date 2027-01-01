// Ustawienia powiadomien uzytkownika w aktywnym zespole (HAR-218). Zmienia je kazda rola, takze viewer.
import { useEffect, useId, useState, type FormEvent } from "react";
import { pobierzJson, type UstawieniaPowiadomien as Ustawienia } from "./api";
import { cn, Przycisk } from "./ui/Przycisk";
import { KARTA, Naglowek, POLE, SEKCJA } from "./Zespol";

const KARTA_OPCJI = "overflow-hidden rounded-[12px] border border-solid border-line bg-panel md:rounded-card";
const NAGLOWEK_GRUPY = "mt-0 mb-2.5 text-[15px] font-semibold max-md:mb-3.5";
const URL_USTAWIEN = "/api/powiadomienia/ustawienia";
// Record po kluczach z OpenAPI: nowe zdarzenie psuje tsc.
const ZDARZENIA: Record<keyof Ustawienia["zdarzenia"], [tytul: string, opis: string]> = {
  approval: ["Czeka na decyzję", "run stoi, dopóki nie zdecydujesz"],
  do_odbioru: ["Do odbioru", "zmiany czekają na Twoje sprawdzenie"],
  przerwany: ["Przerwany", "runner zniknął albo ktoś przerwał"],
  nieudany: ["Nieudany", "krok skończył się błędem"],
};

// Nazwa pola to sam tytul; opis jest osobno, zeby czytnik nie sklejal go z nazwa.
function Opcja({ tytul, opis, zaznaczone, zmien }: { tytul: string; opis: string; zaznaczone: boolean; zmien: (v: boolean) => void }) {
  const id = useId();
  return (
    <label className="box-border flex min-h-[58px] items-center gap-3 border-0 border-b border-solid border-line px-4 py-2 last:border-b-0">
      <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">
        <span id={`${id}t`} className="block text-[15px] font-medium">{tytul}</span>
        <span id={`${id}o`} className="block text-muted">{opis}</span>
      </span>
      <input
        type="checkbox"
        className="m-0 size-6 shrink-0"
        aria-labelledby={`${id}t`}
        aria-describedby={`${id}o`}
        checked={zaznaczone}
        onChange={(e) => zmien(e.target.checked)}
      />
    </label>
  );
}

export function SekcjaPowiadomien({ email }: { email: string }) {
  const [ustawienia, setUstawienia] = useState<Ustawienia | null>(null);
  const [bladPobrania, setBladPobrania] = useState(false);
  const [proba, setProba] = useState(0);
  const [blad, setBlad] = useState<string | null>(null);
  const [zapisano, setZapisano] = useState(false);
  const [zapisuje, setZapisuje] = useState(false);

  useEffect(() => {
    let anulowano = false;
    setBladPobrania(false);
    pobierzJson<Ustawienia>(URL_USTAWIEN).then(
      (u) => {
        if (anulowano) return;
        if (typeof u.zdarzenia !== "object") return setBladPobrania(true);
        setUstawienia(u);
      },
      () => {
        if (!anulowano) setBladPobrania(true);
      },
    );
    return () => {
      anulowano = true;
    };
  }, [proba]);

  function zmien(nowe: Ustawienia) {
    setUstawienia(nowe);
    setZapisano(false);
  }

  async function zapisz(e: FormEvent) {
    e.preventDefault();
    if (!ustawienia) return;
    setZapisuje(true);
    setBlad(null);
    setZapisano(false);
    try {
      await pobierzJson<Ustawienia>(URL_USTAWIEN, "PUT", ustawienia);
      setZapisano(true);
    } catch (err) {
      const komunikat = (err as Error).message;
      // 422 z walidacji pol ma `detail` jako tablice, wiec zostaje sam kod.
      setBlad(komunikat === "błąd 422" ? "Sprawdź godziny ciszy i strefę czasową." : komunikat);
    } finally {
      setZapisuje(false);
    }
  }

  const cisza = ustawienia?.cisza ?? null;
  return (
    <section aria-label="Powiadomienia" className={SEKCJA}>
      <Naglowek tytul="Powiadomienia" zdanie="O czym kokpit ma Cię informować w tym zespole." />
      {ustawienia === null && (
        <div className={KARTA}>
          {!bladPobrania && <p style={{ color: "var(--muted)" }}>Ładowanie…</p>}
          {bladPobrania && (
            <p role="alert" style={{ color: "var(--fail)" }}>
              Nie udało się pobrać ustawień powiadomień.{" "}
              <button type="button" onClick={() => setProba((n) => n + 1)}>
                Spróbuj ponownie
              </button>
            </p>
          )}
        </div>
      )}
      {ustawienia !== null && (
        <form onSubmit={(e) => void zapisz(e)}>
          {/* Zmiana w trakcie PUT dostalaby "Zapisano.", choc nie poszla do serwera. */}
          <fieldset disabled={zapisuje} style={{ border: 0, margin: 0, padding: 0, minWidth: 0 }}>
            <div role="group" aria-labelledby="powiadomienia-kiedy">
              <h3 id="powiadomienia-kiedy" className={NAGLOWEK_GRUPY}>Kiedy powiadamiać</h3>
              <div className={KARTA_OPCJI}>
                {(Object.keys(ZDARZENIA) as (keyof typeof ZDARZENIA)[]).map((klucz) => (
                  <Opcja
                    key={klucz}
                    tytul={ZDARZENIA[klucz][0]}
                    opis={ZDARZENIA[klucz][1]}
                    zaznaczone={ustawienia.zdarzenia[klucz]}
                    zmien={(v) => zmien({ ...ustawienia, zdarzenia: { ...ustawienia.zdarzenia, [klucz]: v } })}
                  />
                ))}
              </div>
            </div>
            <div role="group" aria-labelledby="powiadomienia-jak" className="mt-5">
              <h3 id="powiadomienia-jak" className={NAGLOWEK_GRUPY}>Jak</h3>
              <div className={KARTA_OPCJI}>
                <Opcja tytul="E-mail" opis={`na ${email}`} zaznaczone={ustawienia.email} zmien={(v) => zmien({ ...ustawienia, email: v })} />
                <Opcja
                  tytul="Cisza nocna"
                  opis="jedna zbiorcza wiadomość rano"
                  zaznaczone={cisza !== null}
                  zmien={(v) =>
                    zmien({
                      ...ustawienia,
                      cisza: v ? { od: "22:00", do: "07:00", strefa: Intl.DateTimeFormat().resolvedOptions().timeZone } : null,
                    })
                  }
                />
              </div>
            </div>
            {cisza !== null && (
              <div className="grid grid-cols-2 gap-3 pt-3 max-md:pt-3.5 md:flex md:flex-wrap md:items-center md:[&_input]:h-9">
                <label className={POLE}>
                  Od <input type="time" required value={cisza.od} onChange={(e) => zmien({ ...ustawienia, cisza: { ...cisza, od: e.target.value } })} />
                </label>
                <label className={POLE}>
                  Do <input type="time" required value={cisza.do} onChange={(e) => zmien({ ...ustawienia, cisza: { ...cisza, do: e.target.value } })} />
                </label>
                <label className={cn(POLE, "col-span-2")}>
                  Strefa czasowa{" "}
                  <input type="text" required maxLength={64} value={cisza.strefa} onChange={(e) => zmien({ ...ustawienia, cisza: { ...cisza, strefa: e.target.value } })} />
                </label>
              </div>
            )}
            <Przycisk type="submit" className="mt-3 max-md:w-full">
              Zapisz powiadomienia
            </Przycisk>
          </fieldset>
          {zapisano && <p role="status">Zapisano.</p>}
          {blad && (
            <p role="alert" style={{ color: "var(--fail)" }}>
              {blad}
            </p>
          )}
        </form>
      )}
    </section>
  );
}
