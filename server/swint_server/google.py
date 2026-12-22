"""Checks Google's identity tokens: the proof, signed by Google, that somebody signed in to this console just now."""

import base64
import json
import logging
import re
import threading
import time
import urllib.request

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.padding import PKCS1v15
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers
from cryptography.hazmat.primitives.hashes import SHA256

log = logging.getLogger("uvicorn.error")
KEYS = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
SKEW = 60  # seconds that our clock and Google's may differ
AGAIN = 60  # at most one look in so many seconds for a key we don't know


class Unreachable(Exception):
    """Google's keys could not be fetched, so nothing can be said about a token."""


class Invalid(Exception):
    """Not a token for a sign-in to this console. Says why, without quoting it."""


def from_base64url(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def fetch():
    """(Google's public keys by id, seconds they may be kept)"""
    with urllib.request.urlopen(KEYS, timeout=10) as r:
        age = re.search(r"max-age=(\d{1,6})", r.headers.get("Cache-Control", ""))
        listed = json.loads(r.read(100_000))["keys"]
    keys = {}
    for k in listed:
        if k["kty"] == "RSA":
            e, n = (int.from_bytes(from_base64url(k[x]), "big") for x in "en")
            keys[k["kid"]] = RSAPublicNumbers(e, n).public_key()
    return keys, min(int(age[1]) if age else 3600, 24 * 3600)


class Keys:
    def __init__(self):
        self.keys, self.until, self.asked, self.lock = {}, 0, -AGAIN, threading.Lock()

    def get(self, kid):
        with self.lock:
            now = time.monotonic()
            if (kid not in self.keys or now > self.until) and now - self.asked >= AGAIN:
                self.asked = now
                try:
                    self.keys, age = fetch()
                    self.until = time.monotonic() + age
                except Exception as e:  # whatever it was, we have no fresh keys
                    log.warning("Google's keys could not be fetched: %s", type(e).__name__)
                    self.asked = now - AGAIN + 5  # soon again
            if time.monotonic() > self.until:
                raise Unreachable
            return self.keys.get(kid)


known = Keys()


def check(token, client, nonce):
    """The claims of a token that Google signed for `client` and for the sign-in that `nonce` began."""
    claims = signed(token)
    why = wrong_with(claims, client, nonce)
    if why:
        raise Invalid(why)
    return claims


def signed(token):
    """What the token says, once Google's signature over it is checked."""
    try:
        head, body, sig = token.split(".")
        h = json.loads(from_base64url(head))
        if h["alg"] != "RS256":
            raise Invalid("not signed as Google does")
        kid, sig = str(h["kid"]), from_base64url(sig)
    except (ValueError, KeyError, TypeError):
        raise Invalid("not a token") from None
    key = known.get(kid)
    if not key:
        raise Invalid("signed with an unknown key")
    try:
        key.verify(sig, f"{head}.{body}".encode(), PKCS1v15(), SHA256())
        return json.loads(from_base64url(body))
    except InvalidSignature:
        raise Invalid("not signed by Google") from None
    except ValueError:
        raise Invalid("not a token for a sign-in") from None


def wrong_with(c, client, nonce):
    """Why these claims don't prove a sign-in to this console just now, or None."""
    try:
        if c["iss"] not in ISSUERS:
            return "another issuer"
        if not client or c["aud"] != client:
            return "for another client"
        if not nonce or c["nonce"] != nonce:
            return "for another sign-in"
        if not c["iat"] - SKEW <= time.time() < c["exp"]:
            return "expired"
        if c["email_verified"] is not True:
            return "address not verified"
        if not isinstance(c["sub"], str) or not 1 <= len(c["sub"]) <= 255:
            return "no account"
        if not isinstance(c["email"], str) or not 3 <= len(c["email"]) <= 320:
            return "no account"
    except (KeyError, TypeError):
        return "not a token for a sign-in"
    return None
