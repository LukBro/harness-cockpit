// Ustawienia powiadomien uzytkownika w aktywnym zespole (HAR-218). Zmienia je kazda rola, takze viewer.
import { useEffect, useState, type FormEvent } from "react";
import { pobierzJson, type UstawieniaPowiadomien as Ustawienia } from "./api";

const URL_USTAWIEN = "/api/powiadomienia/ustawienia";
// Record po kluczach z OpenAPI: nowe zdarzenie psuje tsc.
const ZDARZENIA: Record<keyof Ustawienia["zdarzenia"], string> = {
  approval: "Czeka na decyzję",
  do_odbioru: "Do odbioru",
  przerwany: "Przerwany",
  nieudany: "Nieudany",
};

export function SekcjaPowiadomien() {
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
    <section aria-label="Powiadomienia">
      <h2 style={{ fontSize: 16 }}>Powiadomienia</h2>
      {ustawienia === null && !bladPobrania && <p style={{ color: "var(--muted)" }}>Ładowanie…</p>}
      {bladPobrania && (
        <p role="alert" style={{ color: "var(--fail)" }}>
          Nie udało się pobrać ustawień powiadomień.{" "}
          <button type="button" onClick={() => setProba((n) => n + 1)}>
            Spróbuj ponownie
          </button>
        </p>
      )}
      {ustawienia !== null && (
        <form onSubmit={(e) => void zapisz(e)}>
          {/* Zmiana w trakcie PUT dostalaby "Zapisano.", choc nie poszla do serwera. */}
          <fieldset disabled={zapisuje} style={{ border: 0, margin: 0, padding: 0, minWidth: 0 }}>
            <fieldset>
              <legend>Zdarzenia</legend>
              {(Object.keys(ZDARZENIA) as (keyof typeof ZDARZENIA)[]).map((klucz) => (
                <label key={klucz} style={{ display: "block" }}>
                  <input
                    type="checkbox"
                    checked={ustawienia.zdarzenia[klucz]}
                    onChange={(e) => zmien({ ...ustawienia, zdarzenia: { ...ustawienia.zdarzenia, [klucz]: e.target.checked } })}
                  />{" "}
                  {ZDARZENIA[klucz]}
                </label>
              ))}
            </fieldset>
            <label style={{ display: "block", marginTop: 8 }}>
              <input type="checkbox" checked={ustawienia.email} onChange={(e) => zmien({ ...ustawienia, email: e.target.checked })} /> E-mail
            </label>
            <label style={{ display: "block", marginTop: 8 }}>
              <input
                type="checkbox"
                checked={cisza !== null}
                onChange={(e) =>
                  zmien({
                    ...ustawienia,
                    cisza: e.target.checked ? { od: "22:00", do: "07:00", strefa: Intl.DateTimeFormat().resolvedOptions().timeZone } : null,
                  })
                }
              />{" "}
              Cisza nocna
            </label>
            {cisza !== null && (
              <div>
                <label>
                  Od <input type="time" required value={cisza.od} onChange={(e) => zmien({ ...ustawienia, cisza: { ...cisza, od: e.target.value } })} />
                </label>{" "}
                <label>
                  Do <input type="time" required value={cisza.do} onChange={(e) => zmien({ ...ustawienia, cisza: { ...cisza, do: e.target.value } })} />
                </label>{" "}
                <label>
                  Strefa czasowa{" "}
                  <input type="text" required maxLength={64} value={cisza.strefa} onChange={(e) => zmien({ ...ustawienia, cisza: { ...cisza, strefa: e.target.value } })} />
                </label>
              </div>
            )}
            <button type="submit" style={{ marginTop: 8 }}>
              Zapisz powiadomienia
            </button>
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
