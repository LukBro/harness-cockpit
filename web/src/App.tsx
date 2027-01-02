import { useEffect, useRef, useState, type RefObject } from "react";
import { Builder } from "./Builder";
import { EkranGoscia, fetchZSesja, Konto, odswiezSesje, PanelKonta, poZmianieZespolu, przeladujPoZgodzie, zgodaNaPrzeladowanie, ustawPoUtracieCzlonkostwa, ustawOsobe, ustawPoZmianieZespolu, ustawPowrotDoLogowania, ustawToken, ustawZespol, wytnijTokenResetu, wytnijWynikGoogle, type Ja } from "./Konto";
import { Ustawienia } from "./Ustawienia";
import { Skille } from "./Skille";
import { PrzyjecieZaproszenia, zaproszenieZAdresu } from "./Zespol";
import { PrzelacznikZespolu, przejdzNaPierwszyZespol } from "./powloka/PrzelacznikZespolu";
import { Projekty } from "./Projekty";
import { ListaRunow } from "./runy/ListaRunow";
import { Powloka, useTrasa } from "./powloka/Powloka";
import { useProjekt, WyborProjektu } from "./powloka/Projekt";
import { NaglowekSekcji } from "./ui/NaglowekSekcji";
import { odczytaj, pobierzJson, type Katalog, type ListaPowiadomien, type Powiadomienie, type RunnerZespolu } from "./api";
import { Workflowy } from "./Workflowy";
import { KOMUNIKAT_SIEC, opisOffline, PODPOWIEDZ_OFFLINE_ID, PODPOWIEDZ_OFFLINE, runZAdresu, WidokRunu, type StanRunnera } from "./WidokRunu";
import { PanelUruchomienia } from "./PanelUruchomienia";

// Raz przy ladowaniu modulu: efekty StrictMode odpalaja sie dwa razy, a hash znika po pierwszym odczycie.
const TOKEN_RESETU_Z_ADRESU = wytnijTokenResetu();
const WYNIK_GOOGLE_Z_ADRESU = wytnijWynikGoogle();
const ODSWIEZANIE_RUNNEROW_MS = 5000;
const ODSWIEZANIE_POWIADOMIEN_MS = 5000;
const KOMUNIKAT_TRYB_ODCZYTU = "Runner offline — tryb tylko do odczytu";
const KOMUNIKAT_KATALOG_PUSTY = "Katalog jeszcze nie odświeżony";
const KOMUNIKAT_BLAD_KATALOGU = "Nie udało się pobrać katalogu.";
const KOMUNIKAT_BLAD_ODSWIEZENIA_KATALOGU = "Nie udało się odświeżyć katalogu.";
const KOMUNIKAT_BRAK_RUNNEROW = "Brak runnerów. Zainstaluj i uruchom cockpit-runner z tokenem zespołu.";
const KOMUNIKAT_BLAD_RUNNEROW = "Nie udało się odświeżyć listy runnerów. Ponawiam; pokazana lista może być nieaktualna.";

const KOMUNIKAT_SESJA_WYGASLA = "Sesja wygasła, zaloguj się";
const KOMUNIKAT_POLACZONO =
  "Konto połączone z Google. Poprzednie hasło zostało usunięte, a wcześniejsze sesje wylogowane. " +
  "Nowe hasło możesz ustawić w kokpicie. Sprawdź też członków zespołu, zaproszenia i runnery.";
const KOMUNIKAT_BEZ_ZESPOLU = "Twoje konto nie należy do żadnego zespołu.";
const KOMUNIKAT_ZAPROSZENIE = "Zaloguj się albo załóż konto na adres, na który przyszło zaproszenie.";
// UTC zamiast strefy przegladarki: ten sam stan katalogu pokazuje ten sam napis wszystkim.
function dataStanu(iso: string): string {
  const d = new Date(iso);
  const dwie = (n: number) => String(n).padStart(2, "0");
  return `${d.getUTCFullYear()}-${dwie(d.getUTCMonth() + 1)}-${dwie(d.getUTCDate())} ${dwie(d.getUTCHours())}:${dwie(d.getUTCMinutes())} UTC`;
}

// Wlasny polling, niezalezny od PanelRunnerow: ten panel zostaje nietkniety.
// runnery: null = przed odpowiedzia albo blad. Stany puste odrozniaja "brak runnera" od "offline".
function useStanRunnera(): { stan: StanRunnera; runnery: RunnerZespolu[] | null } {
  const [runnery, setRunnery] = useState<RunnerZespolu[] | null>(null);

  useEffect(() => {
    let anulowano = false;

    async function pobierz() {
      try {
        const r = await fetchZSesja("/api/runners");
        if (anulowano) return;
        if (!r.ok) {
          setRunnery(null);
          return;
        }
        const lista: RunnerZespolu[] = await r.json();
        if (anulowano) return;
        setRunnery(Array.isArray(lista) ? lista : null);
      } catch {
        if (!anulowano) setRunnery(null);
      }
    }

    void pobierz();
    const timer = setInterval(() => void pobierz(), ODSWIEZANIE_RUNNEROW_MS);
    return () => {
      anulowano = true;
      clearInterval(timer);
    };
  }, []);

  const stan: StanRunnera = runnery === null ? "nieznany" : runnery.some((x) => x.online) ? "online" : "offline";
  return { stan, runnery };
}

// Jedno odpytywanie dla licznika i listy. Blad zostawia ostatnie znane dane.
function usePowiadomienia() {
  const [dane, setDane] = useState<ListaPowiadomien | null>(null);
  const [blad, setBlad] = useState(false);
  const [wersja, setWersja] = useState(0);

  useEffect(() => {
    let anulowano = false;
    async function pobierz() {
      try {
        const d = await pobierzJson<ListaPowiadomien>("/api/powiadomienia");
        if (!Array.isArray(d.powiadomienia) || typeof d.nieprzeczytane !== "number") throw new Error("zły kształt");
        if (anulowano) return;
        setDane(d);
        setBlad(false);
      } catch {
        if (!anulowano) setBlad(true);
      }
    }
    void pobierz();
    const timer = setInterval(() => void pobierz(), ODSWIEZANIE_POWIADOMIEN_MS);
    return () => {
      anulowano = true;
      clearInterval(timer);
    };
  }, [wersja]);

  // Tu, nie w liscie: klik w pozycje odmontowuje liste. Po porazce pozycja zostaje nieprzeczytana.
  function oznaczPrzeczytane(id: string) {
    odczytaj(`/api/powiadomienia/${encodeURIComponent(id)}/przeczytane`, { method: "POST" }).then(
      () => setWersja((w) => w + 1),
      () => {},
    );
  }

  return { dane, blad, oznaczPrzeczytane };
}

// Bramka: bez sesji ekran logowania, z sesja dotychczasowy widok runu.
// Stan "ladowanie" nie pokazuje nic, zeby nie mignal zly ekran przed odpowiedzia "ja".
export function App() {
  const [stan, setStan] = useState<"ladowanie" | "gosc" | "blad" | "bezZespolu" | { email: string; rola: string; maHaslo: boolean }>("ladowanie");
  const [zaproszenie, setZaproszenie] = useState(zaproszenieZAdresu);
  const [tokenResetu, setTokenResetu] = useState<string | null>(TOKEN_RESETU_Z_ADRESU);
  const [komunikatLogowania, setKomunikatLogowania] = useState<string | null>(WYNIK_GOOGLE_Z_ADRESU.blad);
  const [polaczonoZGoogle, setPolaczonoZGoogle] = useState(WYNIK_GOOGLE_Z_ADRESU.polaczono);
  // Tu, nie w WidokZalogowany: link z zaproszeniem odmontowalby Builder przed pytaniem.
  const niezapisaneWBuilderze = useRef(false);
  const moznaPorzucic = () => !niezapisaneWBuilderze.current || window.confirm("Porzucić niezapisane zmiany?");

  // Link wklejony przy otwartym /builder to pelne przeladowanie, bez hashchange.
  useEffect(() => {
    const przedOpuszczeniem = (e: BeforeUnloadEvent) => {
      if (niezapisaneWBuilderze.current && !zgodaNaPrzeladowanie) e.preventDefault();
    };
    window.addEventListener("beforeunload", przedOpuszczeniem);
    return () => window.removeEventListener("beforeunload", przedOpuszczeniem);
  }, []);

  useEffect(() => {
    ustawPowrotDoLogowania(() => setStan("gosc"));
    ustawPoUtracieCzlonkostwa(poBrakuCzlonkostwa);
    let anulowano = false;
    // Wspolne odswiezenie: podwojny efekt StrictMode dostaje ten sam token i ta sama odpowiedz.
    odswiezSesje().then(
      (ja) => {
        if (!anulowano && ja) pokazZalogowanego(ja);
      },
      (e) => {
        if (!anulowano) poBledzieSesji(e);
      },
    );
    return () => {
      anulowano = true;
    };
  }, []);

  // Link wklejony w otwarta karte zmienia tylko fragment (bez przeladowania modulu).
  useEffect(() => {
    const poZmianieFragmentu = () => {
      const token = wytnijTokenResetu();
      if (token !== null) setTokenResetu(token);
      const nowe = zaproszenieZAdresu();
      // Po odmowie fragment znika, inaczej przeladowanie pokazaloby zaproszenie.
      if (nowe !== null && !moznaPorzucic()) return history.replaceState(history.state, "", window.location.pathname + window.location.search);
      setZaproszenie(nowe);
    };
    window.addEventListener("hashchange", poZmianieFragmentu);
    return () => window.removeEventListener("hashchange", poZmianieFragmentu);
  }, []);

  // Jedyne miejsce (start i logowanie), w ktorym karta przyjmuje osobe i zespol z "ja".
  function pokazZalogowanego(ja: Ja) {
    ustawOsobe(ja.email);
    ustawZespol(ja.zespol_id);
    // Blad z Google przy zywej sesji nie moze wrocic na ekran po wylogowaniu.
    setKomunikatLogowania(null);
    setStan({ email: ja.email, rola: ja.rola, maHaslo: ja.ma_haslo });
  }

  // Serwer zamknal strumien runu: wygasla sesja, utrata czlonkostwa albo zmiana zespolu - rozstrzyga "ja".
  function poWygasnieciuSesji() {
    odswiezSesje().then((ja) => {
      // Sesja zyje, wiec zmienil sie zespol: przeladowanie pokaze aktualny.
      if (ja) return poZmianieZespolu();
      ustawToken(null);
      setKomunikatLogowania(KOMUNIKAT_SESJA_WYGASLA);
      setStan("gosc");
    }, poBledzieSesji);
  }

  function poZalogowaniu() {
    setKomunikatLogowania(null);
    setPolaczonoZGoogle(false);
    setStan("ladowanie");
    // Osoba i zespol poprzedniego konta nie moga przezyc logowania, takze gdy "ja" da 403.
    ustawOsobe(null);
    ustawZespol(null);
    odswiezSesje().then((ja) => (ja ? pokazZalogowanego(ja) : setStan("gosc")), poBledzieSesji);
  }

  // "ja: 403" (z odswiezSesje) to sesja bez czlonkostwa w aktywnym zespole, nie awaria.
  function poBledzieSesji(e: unknown) {
    if (!(e instanceof Error && e.message === "ja: 403")) return setStan("blad");
    poBrakuCzlonkostwa();
  }

  function poBrakuCzlonkostwa() {
    // Zaproszenie ma pierwszenstwo: przeladowanie po przelaczeniu zgubiloby fragment.
    if (zaproszenieZAdresu()) return setStan("bezZespolu");
    // Od razu: dane dawnego zespolu znikaja i jego polling staje.
    setStan("ladowanie");
    przejdzNaPierwszyZespol().then(
      (jest) => {
        if (jest) return;
        ustawToken(null);
        setKomunikatLogowania(KOMUNIKAT_BEZ_ZESPOLU);
        setStan("gosc");
      },
      () => setStan("blad"),
    );
  }

  // Po potwierdzonym wylogowaniu (204) z ekranu zaproszenia.
  function zalogujNaInneKonto() {
    ustawToken(null);
    setStan("gosc");
  }

  // Link z listu dziala takze przy aktywnej sesji: przed bramka sesji.
  if (tokenResetu) return <Konto key={tokenResetu} onZalogowano={poZalogowaniu} tokenResetu={tokenResetu} poResecie={() => setTokenResetu(null)} />;
  if (stan === "ladowanie") return <main />;
  if (stan === "blad") {
    return (
      <EkranGoscia>
        <p className="m-0 text-fail">{KOMUNIKAT_SIEC}</p>
      </EkranGoscia>
    );
  }
  if (stan === "gosc") {
    return (
      <Konto
        onZalogowano={poZalogowaniu}
        komunikaty={
          <>
            {komunikatLogowania && (
              <p role="alert" className="mt-0 mb-4 text-center text-[14px] text-fail">
                {komunikatLogowania}
              </p>
            )}
            {zaproszenie && (
              <p role="status" className="mt-0 mb-4 text-center text-[14px]">
                {KOMUNIKAT_ZAPROSZENIE}
              </p>
            )}
          </>
        }
      />
    );
  }
  if (zaproszenie) return <PrzyjecieZaproszenia key={zaproszenie} token={zaproszenie} inneKonto={zalogujNaInneKonto} />;
  // Fragment zaproszenia skasowany recznie w sesji bez czlonkostwa: F5 przelaczy zespol.
  if (stan === "bezZespolu") return <main />;
  return <WidokZalogowany email={stan.email} rola={stan.rola} maHaslo={stan.maHaslo} poUstawieniuHasla={() => setStan({ ...stan, maHaslo: true })} polaczonoZGoogle={polaczonoZGoogle} poWygasnieciuSesji={poWygasnieciuSesji} niezapisaneWBuilderze={niezapisaneWBuilderze} moznaPorzucic={moznaPorzucic} />;
}

// Osobny komponent, bo hook stanu runnera nie moze stac za wczesnymi return w App.
function WidokZalogowany({ email, rola, maHaslo, poUstawieniuHasla, polaczonoZGoogle, poWygasnieciuSesji, niezapisaneWBuilderze, moznaPorzucic }: { email: string; rola: string; maHaslo: boolean; poUstawieniuHasla: () => void; polaczonoZGoogle: boolean; poWygasnieciuSesji: () => void; niezapisaneWBuilderze: RefObject<boolean>; moznaPorzucic: () => boolean }) {
  const { stan: stanRunnera, runnery } = useStanRunnera();
  const projekt = useProjekt(stanRunnera === "offline");
  const { adres, idz, otworzRun, zapomnijRun, ja, pokazJa } = useTrasa();
  const powiadomienia = usePowiadomienia();
  // Obiekt, nie napis: ponowny wybor tego samego runu tez ma go otworzyc.
  const [wybrany, setWybrany] = useState<{ id: string; stepId?: string | null }>();
  // Wspolny dla panelu uruchomienia (start) i widoku runu.
  const [runId, setRunId] = useState<string | null>(runZAdresu);
  // Obiekt z tego samego powodu: ponowny klik tego samego kafelka.
  const [zKafelka, setZKafelka] = useState<{ nazwa: string }>();
  // Workflow otwarty w Builderze; nalezy do projektu, w ktorym go otwarto.
  const [wBuilderze, setWBuilderze] = useState<{ projekt: string; nazwa: string | null }>();
  // Licznik udanych odswiezen katalogu: Builder pobiera po nim skille i waliduje od nowa.
  const [katalog, setKatalog] = useState(0);
  // Licznik zmian z kafelkow: okno uruchomienia pobiera po nim liste workflow.
  const [zmianyWorkflow, setZmianyWorkflow] = useState(0);
  // Z niezapisanymi zmianami nie przeladowujemy i nie pytamy (ponawiana walidacja otwieralaby okno w kolko).
  // Ref, nie stan: wolajacy trzymaja stare domkniecia. Po odmontowaniu ref jest false, wiec znowu przeladowanie.
  const [zmienionyZespol, setZmienionyZespol] = useState(false);
  useEffect(() => {
    ustawPoZmianieZespolu(() => {
      if (niezapisaneWBuilderze.current) setZmienionyZespol(true);
      else window.location.assign("/");
    });
  }, [niezapisaneWBuilderze]);
  // Zmiana projektu montuje Builder od nowa, wiec pyta tak jak kafelek.
  const projektWBelce = {
    ...projekt,
    wybierz: (id: string) => {
      if (moznaPorzucic()) projekt.wybierz(id);
    },
  };
  function otworzWBuilderze(nazwa: string) {
    const otwarty = wBuilderze?.projekt === projekt.projektId ? wBuilderze.nazwa : null;
    if (otwarty !== nazwa) {
      if (!moznaPorzucic()) return;
      setWBuilderze({ projekt: projekt.projektId, nazwa });
    }
    idz("/builder");
  }
  // Ekran wyboru w Builderze: porzucamy otwarty workflow.
  function nowyWorkflow() {
    if (!moznaPorzucic()) return;
    setWBuilderze(undefined);
    idz("/builder");
  }
  function otworz(id: string, stepId?: string | null) {
    otworzRun(id, stepId);
    setWybrany({ id, stepId });
  }
  function otworzPowiadomienie(p: Powiadomienie) {
    powiadomienia.oznaczPrzeczytane(p.id);
    otworz(p.run_id, p.step_id);
  }
  const alertZespolu = zmienionyZespol && (
    <div role="alert" className="bg-ground px-4 pt-4 text-fail md:px-7">
      W innej karcie zmieniono zespół lub konto. Zapis z tej karty jest niemożliwy.{" "}
      <button type="button" onClick={() => przeladujPoZgodzie("/")}>
        Przeładuj i porzuć niezapisane zmiany
      </button>
    </div>
  );
  return (
    <Powloka adres={adres} idz={idz} ja={ja} pokazJa={pokazJa} email={email} belka={<><PrzelacznikZespolu moznaPorzucic={moznaPorzucic} /><WyborProjektu projekt={projektWBelce} /></>} konto={<PanelKonta email={email} maHaslo={maHaslo} poUstawieniuHasla={poUstawieniuHasla} />} licznik={powiadomienia.dane?.nieprzeczytane ?? 0} alert={alertZespolu}>
      {polaczonoZGoogle && (
        <p role="status" className="mb-4">
          {KOMUNIKAT_POLACZONO}
        </p>
      )}
      {/* Run zostaje zamontowany (strumien zdarzen, formularz): ukrywamy stylem. */}
      <div className="lg:-mr-7 lg:-mb-7 lg:flex lg:min-h-[calc(100vh-60px)] lg:first:-mt-7" style={{ display: adres === "/" ? undefined : "none" }}>
        {/* Pierwszy w DOM: na telefonie to widok "Uruchom", od lg panel po prawej. */}
        <NaglowekSekcji tytul="Uruchom" className="md:hidden" />
        {/* idz tylko na ekranie: ukryty widok nie renderuje stanow pustych. */}
        <PanelUruchomienia zmianyWorkflow={zmianyWorkflow} katalog={katalog} idz={adres === "/" ? idz : undefined} zKafelka={zKafelka} stanRunnera={stanRunnera} projekt={projekt} naUstawienia={() => idz("/ustawienia")} wybranyRun={wybrany} zapomnijRun={zapomnijRun} setRunId={setRunId} />
        <div className="min-w-0 flex-1 md:pt-7 lg:pr-7 lg:pb-7">
          <NaglowekSekcji tytul="Workflowy" zdanie="Automaty dla poszczególnych czynności. Każdy złożony ze skilli." className="max-md:hidden" />
          {stanRunnera === "offline" && <PasekTrybuOdczytu />}
          <Workflowy projektId={projekt.projektId} offline={stanRunnera === "offline"} uruchom={(nazwa) => setZKafelka({ nazwa })} otworzBuilder={otworzWBuilderze} nowyWorkflow={nowyWorkflow} runnery={runnery} projekty={projekt.projekty} idz={adres === "/" ? idz : undefined} naZmiane={() => setZmianyWorkflow((n) => n + 1)} />
          <WidokRunu poWygasnieciuSesji={poWygasnieciuSesji} stanRunnera={stanRunnera} wybranyRun={wybrany} runId={runId} setRunId={setRunId} />
          <details>
            <summary>Definicje</summary>
            <Definicje stanRunnera={stanRunnera} naOdswiezenie={() => setKatalog((n) => n + 1)} />
          </details>
          <PanelRunnerow />
        </div>
      </div>
      {adres === "/projekty" && (
        <>
          <NaglowekSekcji tytul="Projekty" />
          <Projekty projektId={projekt.projektId} runnery={runnery} idz={idz} naPodlaczeniu={projekt.odswiez} />
        </>
      )}
      {adres === "/skille" && (
        <>
          <NaglowekSekcji tytul="Skille" />
          {/* key: zmiana projektu zamyka edytor, zeby zapis nie trafil do innego projektu. */}
          <Skille key={projekt.projektId} projektId={projekt.projektId} runnerOnline={stanRunnera === "online"} runnery={runnery} projekty={projekt.projekty} idz={idz} />
        </>
      )}
      {adres === "/statystyki" && <NaglowekSekcji tytul="Statystyki" />}
      {adres === "/builder" && (
        <>
          <NaglowekSekcji tytul="Builder" className="max-md:hidden" />
          <p className="md:hidden">Ten ekran działa na komputerze</p>
        </>
      )}
      {/* Po otwarciu workflow Builder zostaje zamontowany: zmiana sekcji nie gubi niezapisanych zmian. */}
      {(adres === "/builder" || wBuilderze?.nazwa) && (
        <div style={{ display: adres === "/builder" ? "block" : "none" }}>
          <div className="max-md:hidden">
            <Builder
              key={projekt.projektId}
              widoczny={adres === "/builder" && !ja}
              runnery={runnery}
              projekty={projekt.projekty}
              idz={idz}
              katalog={katalog}
              niezapisaneRef={niezapisaneWBuilderze}
              projekt={Array.isArray(projekt.projekty) ? (projekt.projekty.find((p) => p.id === projekt.projektId)?.name ?? "") : ""}
              projektId={projekt.projektId}
              offline={stanRunnera === "offline"}
              nazwa={wBuilderze?.projekt === projekt.projektId ? wBuilderze.nazwa : null}
              otworz={(nazwa) => setWBuilderze({ projekt: projekt.projektId, nazwa })}
            />
          </div>
        </div>
      )}
      {adres === "/runy" && <ListaRunow onOtworz={otworz} powiadomienia={powiadomienia} onPowiadomienie={otworzPowiadomienie} runnery={runnery} projektyPowloki={projekt.projekty} idz={idz} />}
      {adres === "/ustawienia" && <Ustawienia rola={rola} email={email} moznaPorzucic={moznaPorzucic} />}
    </Powloka>
  );
}

// Informacja, nie awaria: neutralny kolor i role="status", nigdy alert.
function PasekTrybuOdczytu() {
  return (
    <div style={{ maxWidth: 720, margin: "0 0 24px" }}>
      <p role="status" style={{ color: "var(--muted)", background: "var(--offline-bg)", padding: "8px 12px", margin: 0 }}>
        {KOMUNIKAT_TRYB_ODCZYTU}
      </p>
      <p id={PODPOWIEDZ_OFFLINE_ID} style={{ color: "var(--muted)", margin: "8px 0 0" }}>
        {PODPOWIEDZ_OFFLINE}
      </p>
    </div>
  );
}

// Katalog z cache w bazie: czytelny bez runnera. Odswiezenie wymaga runnera, bo dysk jest po jego stronie.
function Definicje({ stanRunnera, naOdswiezenie }: { stanRunnera: StanRunnera; naOdswiezenie: () => void }) {
  const offline = stanRunnera === "offline";
  const [katalog, setKatalog] = useState<Katalog | null>(null);
  const [blad, setBlad] = useState(false);
  const [bladOdswiezenia, setBladOdswiezenia] = useState(false);
  const [odswiezam, setOdswiezam] = useState(false);

  useEffect(() => {
    let anulowano = false;
    fetchZSesja("/api/katalog")
      .then(async (r) => {
        if (!r.ok) throw new Error(String(r.status));
        const k: Katalog = await r.json();
        if (!anulowano) setKatalog(k);
      })
      .catch(() => {
        if (!anulowano) setBlad(true);
      });
    return () => {
      anulowano = true;
    };
  }, []);

  async function odswiez() {
    setOdswiezam(true);
    setBladOdswiezenia(false);
    try {
      const r = await fetchZSesja("/api/katalog/odswiez", { method: "POST" });
      if (!r.ok) {
        setBladOdswiezenia(true);
        return;
      }
      const k: Katalog = await r.json();
      setKatalog(k);
      naOdswiezenie();
    } catch {
      setBladOdswiezenia(true);
    } finally {
      setOdswiezam(false);
    }
  }

  return (
    <section aria-label="Definicje" style={{ maxWidth: 720, margin: "16px 0" }}>
      <button onClick={() => void odswiez()} disabled={odswiezam || offline} {...opisOffline(offline)}>
        {odswiezam ? "Odświeżam…" : "Odśwież"}
      </button>
      {bladOdswiezenia && (
        <p role="status" style={{ color: "var(--muted)" }}>
          {KOMUNIKAT_BLAD_ODSWIEZENIA_KATALOGU}
        </p>
      )}
      {blad && <p style={{ color: "var(--fail)" }}>{KOMUNIKAT_BLAD_KATALOGU}</p>}
      {!blad && katalog === null && <p style={{ color: "var(--muted)" }}>Ładowanie…</p>}
      {katalog !== null && katalog.odswiezono_at === null && <p style={{ color: "var(--muted)" }}>{KOMUNIKAT_KATALOG_PUSTY}</p>}
      {katalog !== null && katalog.odswiezono_at !== null && (
        <>
          <p style={{ color: "var(--muted)" }}>stan z {dataStanu(katalog.odswiezono_at)}</p>
          <table style={{ borderCollapse: "collapse", width: "100%", textAlign: "left" }}>
            <thead>
              <tr>
                <th>Rodzaj</th>
                <th>Nazwa</th>
                <th>Rola</th>
              </tr>
            </thead>
            <tbody>
              {katalog.definicje.map((d) => (
                <tr key={`${d.runner_id}:${d.projekt}:${d.rodzaj}:${d.klucz}`}>
                  <td>{d.rodzaj}</td>
                  <td>{d.nazwa}</td>
                  <td>{d.rola ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </section>
  );
}

// Lista runnerow zespolu. Przy chwilowym bledzie zostaje ostatnia znana lista
// (z komunikatem), bo znikajaca lista wygladalaby jak "wszystkie runnery padly".
function PanelRunnerow() {
  const [runnery, setRunnery] = useState<RunnerZespolu[] | null>(null);
  const [blad, setBlad] = useState<string | null>(null);

  useEffect(() => {
    let anulowano = false;

    async function pobierz() {
      try {
        const r = await fetchZSesja("/api/runners");
        if (anulowano) return;
        if (!r.ok) {
          setBlad(KOMUNIKAT_BLAD_RUNNEROW);
          return;
        }
        const lista: RunnerZespolu[] = await r.json();
        if (anulowano) return;
        setRunnery(lista);
        setBlad(null);
      } catch {
        if (!anulowano) setBlad(KOMUNIKAT_BLAD_RUNNEROW);
      }
    }

    void pobierz();
    const timer = setInterval(() => void pobierz(), ODSWIEZANIE_RUNNEROW_MS);
    return () => {
      anulowano = true;
      clearInterval(timer);
    };
  }, []);

  return (
    <section aria-label="Runnery" style={{ maxWidth: 720, margin: "40px 0" }}>
      <h2 style={{ fontSize: 16 }}>Runnery</h2>
      {blad && <p style={{ color: "var(--fail)" }}>{blad}</p>}
      {runnery === null && !blad && <p style={{ color: "var(--muted)" }}>Ładowanie…</p>}
      {runnery !== null && runnery.length === 0 && <p style={{ color: "var(--muted)" }}>{KOMUNIKAT_BRAK_RUNNEROW}</p>}
      {runnery !== null && runnery.length > 0 && (
        <table style={{ borderCollapse: "collapse", width: "100%", textAlign: "left" }}>
          <thead>
            <tr>
              <th>Nazwa</th>
              <th>Wersja</th>
              <th>Backendy</th>
              <th>Stan</th>
            </tr>
          </thead>
          <tbody>
            {runnery.map((r) => (
              <tr key={r.id}>
                <td>{r.name}</td>
                <td>{r.version}</td>
                <td>{r.backends.length === 0 ? "brak" : r.backends.map((b) => `${b.nazwa} (${b.auth})`).join(", ")}</td>
                <td>
                  <span style={{ color: r.online ? "var(--online)" : "var(--muted)" }}>{r.online ? "online" : "offline"}</span>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
