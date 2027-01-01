"""Atrapa dostawcy OIDC (HAR-216): prawdziwy serwer HTTP na 127.0.0.1 w watku testu.

Discovery, authorize (przekierowanie z kodem), token i JWKS. Kod produkcyjny zna ja wylacznie
przez `settings.google_issuer`. Test steruje kontem (`email`, `email_verified`), wada tokenu
(`wada`), awaria punktu (`awaria`) i odmowa zgody (`odmowa`). Punkt `token` sprawdza to, co
sprawdza Google: jednorazowy kod, `redirect_uri`, klienta, sekret i PKCE S256.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey

CLIENT_ID = "klient-kokpitu.apps.example.invalid"
CLIENT_SECRET = "bardzo-tajny-sekret-klienta-google"
BRAK = object()   # `email_verified` albo `email` w ogole nie trafia do tokenu
_KID = "klucz-atrapy"
_KLUCZ = RSAKey.generate_key(2048, parameters={"kid": _KID})
# ten sam `kid`, inny klucz: dokladnie "podpis sie nie zgadza", nie "nieznany klucz"
_OBCY_KLUCZ = RSAKey.generate_key(2048, parameters={"kid": _KID})
LIMIT_S = 10


class AtrapaOidc:
    def __init__(self) -> None:
        self.email: object = "jan@przyklad.pl"
        self.email_verified: object = True
        self.wada: str | None = None      # podpis, iss, aud, exp, nonce, bez_iss, bez_aud, bez_exp, bez_nonce
        # punkt -> "500" | "nie_json" | "pusty_json" | "zerwij"; lista albo slownik = tresc JSON 200
        self.awaria: dict[str, str | list | dict] = {}
        self.odmowa = False
        # e2e: adres kokpitu znany dopiero po starcie; przegladarka wraca tutaj zamiast na redirect_uri
        self.adres_dla_przegladarki: str | None = None
        self.wywolania: list[str] = []
        self.zgody: list[dict[str, str]] = []
        self._kody: dict[str, dict[str, str]] = {}
        self._serwer = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self._serwer.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._serwer.server_address[1]}"
        self._watek = threading.Thread(
            target=self._serwer.serve_forever, kwargs={"poll_interval": 0.05},
            name="atrapa-oidc", daemon=True,
        )
        self._watek.start()

    def zamknij(self) -> None:
        self._serwer.shutdown()
        self._serwer.server_close()
        self._watek.join(timeout=LIMIT_S)
        assert not self._watek.is_alive(), "atrapa OIDC nie zakonczyla pracy"

    def _discovery(self) -> dict:
        return {
            "issuer": self.url,
            "authorization_endpoint": f"{self.url}/authorize",
            "token_endpoint": f"{self.url}/token",
            "jwks_uri": f"{self.url}/jwks",
            "response_types_supported": ["code"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["RS256"],
            "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
            "code_challenge_methods_supported": ["S256"],
        }

    def _id_token(self, nonce: str) -> str:
        teraz = int(time.time())
        dane = {
            "iss": self.url, "aud": CLIENT_ID, "sub": "sub-123",
            "iat": teraz, "exp": teraz + 3600, "nonce": nonce,
        }
        if self.email is not BRAK:
            dane["email"] = self.email
        if self.email_verified is not BRAK:
            dane["email_verified"] = self.email_verified
        if self.wada == "iss":
            dane["iss"] = "https://inny-dostawca.example.invalid"
        elif self.wada == "aud":
            dane["aud"] = "inny-klient"
        elif self.wada == "exp":
            dane["iat"], dane["exp"] = teraz - 7200, teraz - 3600   # daleko poza luzem zegara
        elif self.wada == "nonce":
            dane["nonce"] = "nonce-z-innego-logowania"
        elif self.wada in ("bez_iss", "bez_aud"):
            del dane[self.wada.removeprefix("bez_")]
        elif self.wada == "bez_exp":
            del dane["exp"]
        elif self.wada == "bez_nonce":
            del dane["nonce"]
        klucz = _OBCY_KLUCZ if self.wada == "podpis" else _KLUCZ
        return jwt.encode({"alg": "RS256", "kid": _KID}, dane, klucz)


def _handler(atrapa: AtrapaOidc) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        timeout = LIMIT_S

        def log_message(self, *args) -> None:
            pass

        def _odpowiedz(self, status: int, tresc: bytes = b"", typ: str = "application/json",
                       naglowki: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", typ)
            self.send_header("Content-Length", str(len(tresc)))
            for nazwa, wartosc in (naglowki or {}).items():
                self.send_header(nazwa, wartosc)
            self.end_headers()
            self.wfile.write(tresc)

        def _json(self, dane: dict | list, status: int = 200) -> None:
            self._odpowiedz(status, json.dumps(dane).encode())

        def _zepsuty(self, punkt: str) -> bool:
            tryb = atrapa.awaria.get(punkt)
            if tryb is None:
                return False
            if isinstance(tryb, (list, dict)):
                self._json(tryb)
            elif tryb == "500":
                self._json({"error": "server_error"}, 500)
            elif tryb == "nie_json":
                self._odpowiedz(200, b"<html>przerwa techniczna</html>", "text/html")
            elif tryb == "pusty_json":
                self._json({})
            elif tryb == "zerwij":
                self.close_connection = True   # polaczenie zamkniete bez odpowiedzi
            else:
                raise AssertionError(f"nieznany tryb awarii: {tryb}")
            return True

        def do_GET(self) -> None:
            adres = urlsplit(self.path)
            punkt = {
                "/.well-known/openid-configuration": "discovery",
                "/authorize": "authorize",
                "/jwks": "jwks",
            }.get(adres.path)
            if punkt is None:
                return self._json({"error": "not_found"}, 404)
            atrapa.wywolania.append(punkt)
            if self._zepsuty(punkt):
                return None
            if punkt == "discovery":
                return self._json(atrapa._discovery())
            if punkt == "jwks":
                return self._json(KeySet([_KLUCZ]).as_dict(private=False))
            return self._zgoda({k: v[0] for k, v in parse_qs(adres.query).items()})

        def _zgoda(self, p: dict[str, str]) -> None:
            wymagane = {"client_id", "redirect_uri", "response_type", "scope", "state", "nonce",
                        "code_challenge", "code_challenge_method"}
            if (not wymagane <= set(p) or p["client_id"] != CLIENT_ID
                    or p["response_type"] != "code" or p["code_challenge_method"] != "S256"
                    or not {"openid", "email"} <= set(p["scope"].split())):
                return self._json({"error": "invalid_request", "parametry": sorted(p)}, 400)
            atrapa.zgody.append(p)
            cel = p["redirect_uri"]
            if atrapa.adres_dla_przegladarki is not None:
                cel = atrapa.adres_dla_przegladarki + urlsplit(cel).path
            if atrapa.odmowa:
                wynik = {"error": "access_denied", "state": p["state"]}
            else:
                kod = secrets.token_urlsafe(16)
                atrapa._kody[kod] = p
                wynik = {"code": kod, "state": p["state"]}
            return self._odpowiedz(302, naglowki={"Location": f"{cel}?{urlencode(wynik)}"})

        def do_POST(self) -> None:
            surowe = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
            if urlsplit(self.path).path != "/token":
                return self._json({"error": "not_found"}, 404)
            atrapa.wywolania.append("token")
            if self._zepsuty("token"):
                return None
            f = {k: v[0] for k, v in parse_qs(surowe).items()}
            klient, sekret = f.get("client_id"), f.get("client_secret")
            autoryzacja = self.headers.get("Authorization", "")
            if autoryzacja.startswith("Basic "):
                klient, _, sekret = base64.b64decode(autoryzacja[6:]).decode().partition(":")
            if klient != CLIENT_ID or sekret != CLIENT_SECRET:
                return self._json({"error": "invalid_client"}, 401)
            zgoda = atrapa._kody.pop(f.get("code", ""), None)
            wyzwanie = base64.urlsafe_b64encode(
                hashlib.sha256(f.get("code_verifier", "").encode()).digest()).rstrip(b"=").decode()
            if (zgoda is None or f.get("grant_type") != "authorization_code"
                    or f.get("redirect_uri") != zgoda["redirect_uri"]
                    or wyzwanie != zgoda["code_challenge"]):
                return self._json({"error": "invalid_grant"}, 400)
            return self._json({
                "access_token": secrets.token_urlsafe(16), "token_type": "Bearer",
                "expires_in": 3600, "id_token": atrapa._id_token(zgoda["nonce"]),
            })

    return Handler
