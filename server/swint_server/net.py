"""Where a call comes from, and how many one address may make."""

import hashlib
import hmac
import ipaddress
import os
import secrets
import threading
import time
from collections import OrderedDict


SALT = secrets.token_bytes(32)  # new with each start, and kept nowhere


def _ip(text):
    try:
        ip = ipaddress.ip_address(text.strip())
        return getattr(ip, "ipv4_mapped", None) or ip
    except ValueError:
        return None


def caller(request):
    """The caller's address. SWINT_IP_HEADER is believed only from an address in SWINT_PROXY: anybody else could write
    what they like there."""
    peer = _ip(request.client.host if request.client else "")
    ranges = [ipaddress.ip_network(x.strip()) for x in os.environ.get("SWINT_PROXY", "").split(",") if x.strip()]
    if peer is None or not any(peer in r for r in ranges):
        return peer
    said = request.headers.getlist(os.environ.get("SWINT_IP_HEADER", "X-Real-IP"))
    return (_ip(said[0]) if len(said) == 1 else None) or peer


class Limiter:
    """`burst` at once for one key, refilled over `per` seconds. Remembers at most `size` keys, so that a flood cannot
    use up memory."""

    def __init__(self, burst, per, size=10_000):
        self.burst, self.rate, self.size = burst, burst / per, size
        self.seen, self.lock = OrderedDict(), threading.Lock()

    def take(self, key):
        now = time.monotonic()
        with self.lock:
            left, last = self.seen.pop(key, (self.burst, now))
            left = min(self.burst, left + (now - last) * self.rate)
            ok = left >= 1
            self.seen[key] = (left - ok, now)
            while len(self.seen) > self.size:
                self.seen.popitem(last=False)
        return ok


def of_address(ip):
    """One home or server has a whole /64 of IPv6."""
    return str(ipaddress.ip_network((ip, 64), strict=False)) if getattr(ip, "version", 4) == 6 else str(ip)


def of_site(ip):
    """The same for one customer of a provider: they often get a /48 of IPv6, which has 65,536 of the above."""
    return str(ipaddress.ip_network((ip, 48), strict=False)) if getattr(ip, "version", 4) == 6 else str(ip)


def unnamed(place):
    """A number for a place, to count what came from it without writing the address down. It means nothing after a
    restart."""
    return hmac.new(SALT, place.encode(), hashlib.sha256).hexdigest()
