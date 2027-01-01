// Siedem stanow pustych (HAR-193). Kontrakt tekstow: tests/e2e/test_stany_puste.py.
import type { RunnerZespolu } from "./api";
import type { Adres } from "./powloka/Nawigacja";

export const STANY_PUSTE = {
  "brak-runnera": {
    nazwa: "Zainstaluj runnera",
    zdanie: "Runner uruchamia agentów na Twojej maszynie, Twoimi poświadczeniami, a bez niego kokpit nie ma czym pracować.",
    przycisk: "Pobierz runnera",
    cel: "/ustawienia",
  },
  "runner-offline": {
    nazwa: "Runner jest offline",
    zdanie: "Widzisz historię i definicje, a uruchamianie i edycja wrócą, gdy {runner} znów się połączy.",
    przycisk: "Sprawdź runnery",
    cel: "/ustawienia",
  },
  "zero-projektow": {
    nazwa: "Podłącz pierwsze repozytorium",
    zdanie: "Wskażesz katalog na swoim dysku, a my zaproponujemy komendy testów i lintera do poprawienia.",
    przycisk: "Wybierz katalog",
    cel: "/projekty",
  },
  "zero-workflow": {
    nazwa: "Zacznij od szablonu",
    zdanie: "Puste płótno też jest dostępne, ale rzadko jest dobrym początkiem.",
    przycisk: "Zobacz szablony",
    cel: "/builder",
  },
  "zero-runow": {
    nazwa: "Nic jeszcze nie uruchomione",
    zdanie: "Po pierwszym uruchomieniu zobaczysz tu przebieg kroków, subagentów i moment, w którym run czeka na Twoją decyzję.",
    przycisk: "Uruchom workflow",
    cel: "/",
  },
  "zero-kandydatow": {
    nazwa: "Brak nowych ticketów",
    zdanie: "Lista ticketów tego projektu jest pusta, więc treść ticketu możesz też wkleić ręcznie, bez czekania.",
    przycisk: "Zmień filtr",
    cel: "/projekty",
  },
  "zero-skilli": {
    nazwa: "Korzystasz z rejestru globalnego",
    zdanie: "Ten projekt nie ma własnych skilli, więc workflow na skillach globalnych nie zadziała u kolegi, dopóki nie skopiujesz ich do repozytorium.",
    przycisk: "Skopiuj do repo",
    // Ekran bez zmiany: przycisk otwiera edytor globalnego skilla.
    cel: "/skille",
  },
} satisfies Record<string, { nazwa: string; zdanie: string; przycisk: string; cel: Adres }>;

export type IdStanuPustego = keyof typeof STANY_PUSTE;

// Kolejnosc: runner, potem projekt. undefined = nie wiadomo (ladowanie albo blad), null = nic nie stoi na przeszkodzie.
export function przeszkoda(
  runnery: RunnerZespolu[] | null,
  projekty: unknown,
): "brak-runnera" | "runner-offline" | "zero-projektow" | null | undefined {
  if (runnery === null) return undefined;
  if (runnery.length === 0) return "brak-runnera";
  if (!runnery.some((r) => r.online)) return "runner-offline";
  if (!Array.isArray(projekty)) return undefined;
  return projekty.length === 0 ? "zero-projektow" : null;
}

// Ekran bez wybranego projektu: krok zamiast "Wybierz projekt", gdy nie ma z czego wybierac (albo nie ma runnera).
export function krokBezProjektu(runnery: RunnerZespolu[] | null, projekty: unknown) {
  const stoi = przeszkoda(runnery, projekty);
  return stoi === "brak-runnera" || (Array.isArray(projekty) && projekty.length === 0) ? stoi : null;
}
