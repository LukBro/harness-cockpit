"""Logowanie przez Google, OIDC authorization code z PKCE (HAR-216).

Modul rozmawia z dostawca i zwraca potwierdzony adres; kontem zajmuje sie services/konta.py.
Kod, state, sekret i tokeny nie trafiaja do logow ani do komunikatow wyjatkow.
"""
from __future__ import annotations

import secrets
from urllib.parse import urlencode

import httpx
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

from cockpit.services import reset_hasla
from cockpit.services.errors import BladLogowaniaGoogle
from cockpit.settings import settings

SCIEZKA_ZWROTNA = "/api/auth/google/callback"
_TIMEOUT_S = 10
_LUZ_ZEGARA_S = 60
_MAX_ADRES = 320   # User.email: String(320)


def sekret_ustawiony() -> bool:
    return bool(settings.google_client_secret)   # pusty SecretStr to tez brak


def wlaczone() -> bool:
    return bool(settings.google_client_id) and sekret_ustawiony()


def adres_zwrotny() -> str:
    # z ustawien, nigdy z naglowka Host
    baza = reset_hasla._adres_publiczny() or f"http://localhost:{settings.port}"
    return baza + SCIEZKA_ZWROTNA


def _wymagaj_wlaczonego() -> None:
    if not wlaczone():
        raise BladLogowaniaGoogle("wylaczone")


def _klient() -> httpx.AsyncClient:
    try:
        return httpx.AsyncClient(timeout=_TIMEOUT_S)
    # konstruktor czyta certyfikaty i zmienne proxy: zly SSL_CERT_FILE to OSError,
    # zly HTTPS_PROXY to ImportError (socks bez socksio), ValueError (schemat) lub InvalidURL
    except (OSError, ImportError, ValueError, httpx.InvalidURL) as blad:
        raise BladLogowaniaGoogle("dostawca") from blad


async def _json(klient: httpx.AsyncClient, metoda: str, url: str, **kw) -> dict:
    try:
        odp = await klient.request(metoda, url, **kw)
        odp.raise_for_status()
        dane = odp.json()
    # InvalidURL nie dziedziczy z HTTPError; ValueError i RecursionError to zepsuty JSON
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError) as blad:
        raise BladLogowaniaGoogle("dostawca") from blad
    # port spoza zakresu: na petli asyncio laczenie rzuca OverflowError w grupie (uvloop: ConnectError);
    # bez `except*`, zeby obca i mieszana grupa wyszla jako ten sam obiekt
    except ExceptionGroup as grupa:
        if grupa.split(OverflowError)[1] is not None:
            raise
        raise BladLogowaniaGoogle("dostawca") from grupa
    if not isinstance(dane, dict):
        raise BladLogowaniaGoogle("dostawca")
    return dane


async def _konfiguracja_dostawcy(klient: httpx.AsyncClient) -> dict:
    baza = settings.google_issuer.rstrip("/")
    dane = await _json(klient, "GET", f"{baza}/.well-known/openid-configuration")
    for pole in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        # isprintable odrzuca samotne surogaty, ktorych przekierowanie nie zakoduje
        if not isinstance(dane.get(pole), str) or not dane[pole] or not dane[pole].isprintable():
            raise BladLogowaniaGoogle("dostawca")
    return dane


async def rozpocznij() -> tuple[str, str]:
    """Zwraca (adres zgody u dostawcy, pamiec do ciasteczka przegladarki)."""
    _wymagaj_wlaczonego()
    async with _klient() as klient:
        dostawca = await _konfiguracja_dostawcy(klient)
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    parametry = urlencode({
        "client_id": settings.google_client_id,
        "redirect_uri": adres_zwrotny(),
        "response_type": "code",
        "scope": "openid email",
        "state": state,
        "nonce": nonce,
        "code_challenge": create_s256_code_challenge(verifier),
        "code_challenge_method": "S256",
    })
    adres = dostawca["authorization_endpoint"]
    lacznik = "&" if "?" in adres else "?"
    return f"{adres}{lacznik}{parametry}", f"{state}.{nonce}.{verifier}"


def sprawdz_powrot(
    pamiec: str | None, state: str | None, blad: str | None, code: str | None
) -> tuple[str, str, str]:
    """State musi zgadzac sie z ta przegladarka, ktora zaczela; zwraca (code, verifier, nonce)."""
    _wymagaj_wlaczonego()
    czesci = (pamiec or "").split(".")
    # bajty, nie napisy: compare_digest na napisie spoza ASCII rzuca TypeError
    if len(czesci) != 3 or not all(czesci) or not secrets.compare_digest(
        czesci[0].encode(), (state or "").encode()
    ):
        raise BladLogowaniaGoogle("stan")
    if blad is not None:
        raise BladLogowaniaGoogle("anulowano" if blad == "access_denied" else "dostawca")
    if not code:
        raise BladLogowaniaGoogle("dostawca")
    return code, czesci[2], czesci[1]


async def zakoncz(code: str, verifier: str, nonce: str) -> str:
    """Wymienia kod na ID token, weryfikuje go i zwraca potwierdzony adres."""
    _wymagaj_wlaczonego()
    async with _klient() as klient:
        dostawca = await _konfiguracja_dostawcy(klient)
        odp = await _json(klient, "POST", dostawca["token_endpoint"], data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": adres_zwrotny(),
            "code_verifier": verifier,
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret.get_secret_value(),
        })
        id_token = odp.get("id_token")
        if not isinstance(id_token, str):
            raise BladLogowaniaGoogle("dostawca")
        jwks = await _json(klient, "GET", dostawca["jwks_uri"])
    try:
        klucze = KeySet.import_key_set(jwks)
    except (JoseError, KeyError, TypeError, ValueError) as blad:
        raise BladLogowaniaGoogle("dostawca") from blad
    try:
        dane = jwt.decode(id_token, klucze, algorithms=["RS256"]).claims
        jwt.JWTClaimsRegistry(
            leeway=_LUZ_ZEGARA_S,
            iss={"essential": True, "value": settings.google_issuer},
            aud={"essential": True, "value": settings.google_client_id},
            exp={"essential": True},
            nonce={"essential": True, "value": nonce},
        ).validate(dane)
    except (JoseError, TypeError, ValueError) as blad:
        raise BladLogowaniaGoogle("token") from blad
    # tylko prawdziwe true: napis "true", 1 i brak to odmowa
    if dane.get("email_verified") is not True:
        raise BladLogowaniaGoogle("niezweryfikowany")
    email = dane.get("email")
    adres = email.strip().lower() if isinstance(email, str) else ""
    # isprintable odrzuca NUL i samotne surogaty, ktorych baza nie przyjmie
    if not adres or len(adres) > _MAX_ADRES or not adres.isprintable():
        raise BladLogowaniaGoogle("token")
    return adres
