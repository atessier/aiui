"""The guard that keeps tests off the live rig servers (live_guard.py)."""
import shutil
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import requests

import live_guard

pytest_plugins = "pytester"
HERE = Path(__file__).resolve().parent


@pytest.fixture
def listed(monkeypatch):
    """The example list, in place of this machine's own."""
    ports, nets = live_guard.read(HERE / "live_guard.example")
    monkeypatch.setattr(live_guard, "LIVE_PORTS", ports)
    monkeypatch.setattr(live_guard, "LIVE_NETS", nets)


@pytest.mark.parametrize("address", [
    ("127.0.0.1", 8080), ("localhost", 8080), ("::1", 8080, 0, 0), ("127.0.0.1", 9000),
    ("127.0.0.1", 9001), ("203.0.113.1", 9001), ("192.0.2.10", 22), ("198.51.100.0", 80),
    ("198.51.100.255", 443), ("::ffff:198.51.100.7", 80, 0, 0)])
def test_live_addresses(listed, address):
    assert live_guard.is_live(address)


@pytest.mark.parametrize("address", [
    ("127.0.0.1", 9), ("127.0.0.1", 8999), ("127.0.0.1", 9002), ("127.0.0.1", 41234),
    ("192.0.2.11", 80), ("198.51.99.255", 80), ("198.51.101.0", 80), "/tmp/a.sock"])
def test_other_addresses(listed, address):
    assert not live_guard.is_live(address)


@pytest.mark.parametrize("line", ["port", "port x", "ports 9001-9000", "port 0", "port 70000",
                                  "rig.example", "192.0.2.10:80", "192.0.2.1/24"])
def test_a_line_that_says_nothing_is_an_error(tmp_path, line):
    path = tmp_path / "list"
    path.write_text(f"port 1  # fine\n\n{line}\n")
    with pytest.raises(ValueError, match="line 3"):
        live_guard.read(path)


def test_where_the_list_comes_from(tmp_path, monkeypatch):
    monkeypatch.delenv(live_guard.ENV_FILE, raising=False)
    monkeypatch.setattr(live_guard, "LOCAL", tmp_path / "live_guard.local")
    assert live_guard.local_list() == (frozenset(), [], False)
    live_guard.LOCAL.write_text("port 7001")
    assert live_guard.local_list() == (frozenset([7001]), [], True)
    monkeypatch.setenv(live_guard.ENV_FILE, str(tmp_path / "other"))
    with pytest.raises(FileNotFoundError):
        live_guard.local_list()
    (tmp_path / "other").write_text("ports 7002-7003")
    assert live_guard.local_list()[0] == {7002, 7003}


@pytest.mark.parametrize("how", ["connect", "connect_ex"])
def test_a_live_port_is_refused_and_recorded(listed, how):
    with socket.socket() as s, pytest.raises(ConnectionRefusedError, match="127.0.0.1:8080"):
        getattr(s, how)(("127.0.0.1", 8080))
    assert live_guard.take() == ["127.0.0.1:8080"]      # taken, so this test passes


def test_google_credentials_are_refused_and_recorded():
    from google.auth.exceptions import DefaultCredentialsError
    from google.cloud import firestore, secretmanager, storage
    for client in (secretmanager.SecretManagerServiceClient,
                   lambda: storage.Client(project="p"), lambda: firestore.Client(project="p")):
        with pytest.raises(DefaultCredentialsError, match="a test asked"):
            client()
        assert live_guard.take() == [live_guard.GOOGLE]


def test_a_fake_on_a_system_port_still_answers():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/"
        assert requests.get(url, timeout=5).status_code == 204
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_test_that_tries_a_live_port_fails_and_names_it(pytester, monkeypatch):
    """Even when the code under test swallows the error."""
    for name in ("conftest.py", "live_guard.py"):
        shutil.copy(HERE / name, pytester.path / name)
    monkeypatch.setenv(live_guard.ENV_FILE, str(HERE / "live_guard.example"))
    pytester.makepyfile("""
        import socket
        import pytest

        def knock(port):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1)
            except OSError:
                pass

        def test_in_the_test():
            knock(8080)

        @pytest.fixture
        def late():
            yield
            knock(9000)

        def test_in_a_fixture(late):
            pass

        def test_innocent():
            pass
    """)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=2, failed=1, errors=1)
    result.stdout.fnmatch_lines_random(["*live server: 127.0.0.1:8080*",
                                        "*live server: 127.0.0.1:9000*"])


def test_serper_is_refused_and_recorded():
    """Through shopping_search itself: it costs money, so no test may reach it."""
    import shopping
    with pytest.raises(shopping.Failed, match="connection failed"):
        shopping.search("not-a-key", "x")
    assert live_guard.take() == ["google.serper.dev"]
