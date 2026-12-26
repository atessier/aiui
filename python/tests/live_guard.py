"""No test reaches a live rig server, or Google with this machine's credentials.

`install()` (called by conftest.py) makes every socket of the test process
refuse a live port or host. The refusal alone would go unnoticed — the app takes
a server that is down in its stride — so each one is also recorded, and
conftest.py fails the test that made it, naming the address. The same goes for
asking for the machine's Google credentials, which every Google client does
before its first call: Google services are fakes in the tests.

Which ports and addresses are live is not in the repository: it is read from
`live_guard.local`, beside this file and never committed (`live_guard.example` shows
it), or from the file that AIUI_LIVE_GUARD names. Without one, only Google and
serper.dev are refused, and conftest.py says so at the end of the run.

What a subprocess does is not seen here. Fakes listen on port 0 (assigned by the
system, far above these) or on 8603-8610.
"""
import ipaddress
import os
import socket
from pathlib import Path

import google.auth
from google.auth.exceptions import DefaultCredentialsError

ENV_FILE = "AIUI_LIVE_GUARD"
LOCAL = Path(__file__).with_name("live_guard.local")

GOOGLE = "Google, with this machine's credentials"

PAID = "serper.dev"     # each call costs money

attempts = []           # "host:port" of each refused connection, until take()


class LiveConnectionRefused(ConnectionRefusedError):
    """What a connection to a live server gets in a test."""


def read(path):
    """(ports, networks) of a list: one a line, "port 8001", "ports 8090-8099", or an
    address or network. A line that is none of these is an error: skipped, it would leave
    something unprotected without a word."""
    ports, nets = set(), []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        entry = line.split("#")[0].strip()
        if not entry:
            continue
        try:
            word, _, rest = entry.partition(" ")
            if word in ("port", "ports"):
                first, _, last = rest.partition("-")
                found = range(int(first), int(last or first) + 1)
                if not found or found[0] < 1 or found[-1] > 65535:
                    raise ValueError(rest)
                ports.update(found)
            else:
                nets.append(ipaddress.ip_network(entry))
        except ValueError as e:
            raise ValueError(f"{path}, line {n}: not a port, an address or a network") from e
    return frozenset(ports), nets


def local_list():
    """(ports, networks, whether there is a list). A file that AIUI_LIVE_GUARD names and
    that is not there is an error."""
    named = os.environ.get(ENV_FILE)
    if named or LOCAL.exists():
        return *read(named or LOCAL), True
    return frozenset(), [], False


LIVE_PORTS, LIVE_NETS, HAS_LIST = local_list()


def is_live(address):
    if not isinstance(address, tuple) or len(address) < 2:
        return False                    # a unix socket
    host, port = address[:2]
    if port in LIVE_PORTS:              # whatever name or address it goes by
        return True
    try:
        ip = ipaddress.ip_address(str(host).split("%")[0])
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip in net for net in LIVE_NETS)


def take():
    """The refused addresses since the last call, each once."""
    found = list(dict.fromkeys(attempts))
    attempts.clear()
    return found


def _guarded(real):
    def connect(self, address):
        if is_live(address):
            attempts.append(f"{address[0]}:{address[1]}")
            raise LiveConnectionRefused(
                f"a test tried the live server {address[0]}:{address[1]}")
        return real(self, address)
    connect.guarded = True
    return connect


def _no_credentials(*args, **kwargs):
    attempts.append(GOOGLE)
    raise DefaultCredentialsError("a test asked for this machine's Google credentials")


def _no_paid_service(real):
    def getaddrinfo(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else str(host or "")
        if name.lower().rstrip(".").endswith(PAID):
            attempts.append(name)
            raise socket.gaierror(f"a test tried to call {name}")
        return real(host, *args, **kwargs)
    getaddrinfo.guarded = True
    return getaddrinfo


def install():
    if not getattr(socket.getaddrinfo, "guarded", False):
        socket.getaddrinfo = _no_paid_service(socket.getaddrinfo)
    google.auth.default = _no_credentials
    for name in ("connect", "connect_ex"):
        real = getattr(socket.socket, name)
        if not getattr(real, "guarded", False):
            setattr(socket.socket, name, _guarded(real))
