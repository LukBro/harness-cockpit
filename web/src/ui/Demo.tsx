// Strona demonstracyjna (/demo): wszystkie stany komponentow, bez logowania i bez API.
import { useState } from "react";
import { Kafelek } from "./Kafelek";
import { NaglowekSekcji } from "./NaglowekSekcji";
import { PanelBoczny } from "./PanelBoczny";
import { Przycisk } from "./Przycisk";
import { RamkaOstrzezenia } from "./RamkaOstrzezenia";
import { Siatka } from "./Siatka";
import { StanBledu } from "./StanBledu";
import { StanNiedostepny } from "./StanNiedostepny";
import { WierszTabeli } from "./WierszTabeli";
import { ZnacznikStatusu } from "./ZnacznikStatusu";

export function Demo() {
  const [wybrany, setWybrany] = useState("pierwszy");
  const [panel, setPanel] = useState(false);
  return (
    <main className="p-7">
      <NaglowekSekcji tytul="Komponenty" zdanie="Wszystkie stany wspólnych komponentów." />
      <Siatka>
        {["pierwszy", "drugi"].map((n) => (
          <Kafelek key={n} wybrany={wybrany === n} onWybierz={() => setWybrany(n)}>
            Kafelek {n}
          </Kafelek>
        ))}
        <Kafelek>
          <div className="flex flex-col items-start gap-2">
            <ZnacznikStatusu status="ok" etykieta="udany" />
            <ZnacznikStatusu status="fail" etykieta="nieudany" />
            <ZnacznikStatusu status="wait" etykieta="czeka" />
            <ZnacznikStatusu status="skipped" etykieta="pominięty" />
            <ZnacznikStatusu status="nigdy" etykieta="nigdy nie uruchamiany" />
          </div>
        </Kafelek>
        <Kafelek>
          <div className="flex flex-wrap gap-2">
            <Przycisk>Główny</Przycisk>
            <Przycisk wariant="drugorzedny">Drugorzędny</Przycisk>
            <Przycisk wariant="tekstowy">Tekstowy</Przycisk>
            <Przycisk disabled>Wyłączony</Przycisk>
          </div>
        </Kafelek>
        <StanBledu onPonow={() => {}}>Nie udało się pobrać danych.</StanBledu>
        <StanNiedostepny>Runner jest offline.</StanNiedostepny>
        <RamkaOstrzezenia>Krok konsumuje plik, którego nikt nie produkuje.</RamkaOstrzezenia>
        <div>
          <WierszTabeli identyfikator="HAR-1">Eksport faktur do CSV</WierszTabeli>
          <WierszTabeli identyfikator="HAR-2">Poprawka walidacji NIP</WierszTabeli>
        </div>
      </Siatka>
      <Przycisk wariant="drugorzedny" className="mt-4" onClick={() => setPanel(true)}>
        Otwórz panel boczny
      </Przycisk>
      <PanelBoczny otwarty={panel} tytul="Panel boczny" onZamknij={() => setPanel(false)}>
        <p className="text-[13px] text-muted">Escape zamyka panel.</p>
      </PanelBoczny>
    </main>
  );
}
