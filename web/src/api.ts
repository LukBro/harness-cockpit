// Jedyne miejsce importu z wygenerowanego api-types.ts (HAR-84): rozjazd kontraktu = blad tsc.
import type { components } from "./api-types";

type Schemat = components["schemas"];

export type RunSzczegoly = Schemat["RunSzczegoly"];
export type ZdarzenieRunu = Schemat["ZdarzenieRunu"];
export type RunUtworzony = Schemat["RunUtworzony"];
export type RunnerZespolu = Schemat["RunnerZespolu"];
export type Katalog = Schemat["Katalog"];
export type DefinicjaKatalogu = Schemat["DefinicjaKatalogu"];
export type KrokRunu = Schemat["KrokRunu"];
export type PokrycieRunu = Schemat["PokrycieRunu"];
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
export type ResetPrzyjety = Schemat["ResetPrzyjety"];
export type UstawieniaPoczty = Schemat["UstawieniaPoczty"];
export type PocztaTestowaWyslana = Schemat["PocztaTestowaWyslana"];
export type PominiecieIn = Schemat["PominiecieIn"];
export type Projekt = Schemat["Projekt"];
export type SkrotTicketu = Schemat["SkrotTicketu"];
export type WorkflowNaLiscie = Schemat["WorkflowNaLiscie"];
export type TicketPobrany = Schemat["TicketPobrany"];
export type TicketRunuZProjektu = Schemat["TicketRunuZProjektu"];
export type TicketRunuWklejony = Schemat["TicketRunuWklejony"];
export type NowyTokenRunnera = Schemat["NowyTokenRunnera"];
export type TokenRunnera = Schemat["TokenRunnera"];
export type TokenRunneraWydany = Schemat["TokenRunneraWydany"];
