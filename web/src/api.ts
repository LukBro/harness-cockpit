// Jedyne miejsce importu z wygenerowanego api-types.ts (HAR-84): rozjazd kontraktu = blad tsc.
import type { components } from "./api-types";
import { fetchZSesja } from "./Konto";
import { KOMUNIKAT_SIEC } from "./WidokRunu";

type Schemat = components["schemas"];

export type RunSzczegoly = Schemat["RunSzczegoly"];
export type ZdarzenieRunu = Schemat["ZdarzenieRunu"];
export type RunUtworzony = Schemat["RunUtworzony"];
export type RunnerZespolu = Schemat["RunnerZespolu"];
export type Katalog = Schemat["Katalog"];
export type DefinicjaKatalogu = Schemat["DefinicjaKatalogu"];
export type KrokRunu = Schemat["KrokRunu"];
export type PokrycieRunu = Schemat["PokrycieRunu"];
export type SumaZuzycia = Schemat["SumaZuzycia"];
export type RunStatus = Schemat["RunStatus"];
export type Profil = Schemat["Profil"];
export type DecyzjaIn = Schemat["DecyzjaIn"];
export type DecyzjaPrzyjeta = Schemat["DecyzjaPrzyjeta"];
export type DiffRunu = Schemat["DiffRunu"];
export type DowodyRunu = Schemat["DowodyRunu"];
export type DecyzjaOdbioru = Schemat["DecyzjaOdbioru"];
export type DecyzjaOdbioruIn = Schemat["DecyzjaOdbioruIn"];
export type BrakOdbioru = Schemat["BrakOdbioru"];
export type KonfiguracjaKonta = Schemat["KonfiguracjaKonta"];
export type DodanieHasla = Schemat["DodanieHasla"];
export type UstawieniaGoogle = Schemat["UstawieniaGoogle"];
export type ResetPrzyjety = Schemat["ResetPrzyjety"];
export type UstawieniaPoczty = Schemat["UstawieniaPoczty"];
export type PocztaTestowaWyslana = Schemat["PocztaTestowaWyslana"];
export type PominiecieIn = Schemat["PominiecieIn"];
export type Projekt = Schemat["Projekt"];
export type SkrotTicketu = Schemat["SkrotTicketu"];
export type WorkflowNaLiscie = Schemat["WorkflowNaLiscie"];
export type OdpowiedzWalidacji = Schemat["OdpowiedzWalidacji"];
export type TicketPobrany = Schemat["TicketPobrany"];
export type TicketRunuZProjektu = Schemat["TicketRunuZProjektu"];
export type TicketRunuWklejony = Schemat["TicketRunuWklejony"];
export type NowyTokenRunnera = Schemat["NowyTokenRunnera"];
export type TokenRunnera = Schemat["TokenRunnera"];
export type TokenRunneraWydany = Schemat["TokenRunneraWydany"];
export type RunNaLiscie = Schemat["RunNaLiscie"];
export type KrokGrafu = Schemat["KrokGrafu"];
export type Artefakt = Schemat["Artefakt"];
export type KonsensusKroku = Schemat["KonsensusKroku"];
export type WariantKonsensusu = Schemat["WariantKonsensusu"];
export type RunAnulowany = Schemat["RunAnulowany"];
export type ListaSkilli = Schemat["ListaSkilli"];
export type TokenCsrf = Schemat["TokenCsrf"];
export type ZespolUzytkownika = Schemat["ZespolUzytkownika"];
export type CzlonekZespolu = Schemat["CzlonekZespolu"];
export type RolaNazwa = CzlonekZespolu["rola"];
export type ZaproszenieIn = Schemat["ZaproszenieIn"];
export type ZaproszenieOczekujace = Schemat["ZaproszenieOczekujace"];
export type ZaproszenieWystawione = Schemat["ZaproszenieWystawione"];
export type PrzyjmijZaproszenieIn = Schemat["PrzyjmijZaproszenieIn"];
export type Pozycja = Schemat["Pozycja"];
export type ProblemKroku = Schemat["ProblemKroku"];
export type OdpowiedzZapisuStruktury = Schemat["OdpowiedzZapisuStruktury"];
export type SkillNaLiscie = Schemat["SkillNaLiscie"];
export type SkillSzczegoly = Schemat["SkillSzczegoly"];
export type RolaZProfilem = Schemat["RolaZProfilem"];
export type ListaRol = Schemat["ListaRol"];
export type ZapisSkilla = Schemat["ZapisSkilla"];
export type NowySkill = Schemat["NowySkill"];
export type CapabilitiesProjektu = Schemat["CapabilitiesProjektu"];
export type StrukturaWorkflowu = Schemat["StrukturaWorkflowu"];
export type KrokStruktury = Schemat["KrokStruktury"];
export type ListaPowiadomien = Schemat["ListaPowiadomien"];
export type Powiadomienie = Schemat["Powiadomienie"];
export type UstawieniaPowiadomien = Schemat["UstawieniaPowiadomien"];
export type PodsumowaniePresetow = Schemat["PodsumowaniePresetow"];
export type PodsumowaniePresetu = Schemat["PodsumowaniePresetu"];
export type Preset = Schemat["Preset"];

// Odpowiedz albo Error z komunikatem kokpitu (`detail` przy 422 bywa tablica).
export async function odczytaj<T>(url: string, init?: RequestInit): Promise<T> {
  let r: Response;
  try {
    r = await fetchZSesja(url, init);
  } catch {
    throw new Error("brak połączenia z kokpitem");
  }
  if (r.status === 204) return undefined as T;
  const dane = await r.json().catch(() => null);
  if (r.ok && dane !== null) return dane as T;
  throw new Error(typeof dane?.detail === "string" ? dane.detail : `błąd ${r.status}`);
}
export type DuplikatIn = Schemat["DuplikatIn"];
export type ImportWorkflowuIn = Schemat["ImportWorkflowuIn"];
export type EksportWorkflowu = Schemat["EksportWorkflowu"];
export type BrakiImportu = Schemat["BrakiImportu"];
export type ZmianaProjektu = Schemat["ZmianaProjektu"];
export type WynikSprawdzenia = Schemat["WynikSprawdzenia"];
export type Gotowosc = Schemat["Gotowosc"];
export type WarunekGotowosci = Schemat["WarunekGotowosci"];
export type WyborKatalogu = Schemat["WyborKatalogu"];
export type ProsbaOWyborKatalogu = Schemat["ProsbaOWyborKatalogu"];
export type NowyProjekt = Schemat["NowyProjekt"];

// JSON z kokpitu. Kazda porazka to Error z komunikatem do pokazania (`detail` doslownie).
export async function pobierzJson<T>(url: string, metoda = "GET", cialo?: object): Promise<T> {
  let r: Response;
  try {
    r = await fetchZSesja(url, {
      method: metoda,
      ...(cialo && { headers: { "Content-Type": "application/json" }, body: JSON.stringify(cialo) }),
    });
  } catch {
    throw new Error(KOMUNIKAT_SIEC);
  }
  const dane = await r.json().catch(() => null);
  if (!r.ok) throw new Error(typeof dane?.detail === "string" ? dane.detail : `błąd ${r.status}`);
  if (dane === null || typeof dane !== "object") throw new Error("Nieczytelna odpowiedź kokpitu.");
  return dane as T;
}
