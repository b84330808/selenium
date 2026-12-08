# Licensed to the Software Freedom Conservancy (SFC) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The SFC licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler
from socketserver import TCPServer
from time import monotonic

import pytest

from selenium.webdriver.common import utils

# TEST-NET-1 (RFC 5737) is never assigned, so a connection attempt there gets no answer.
UNANSWERED_ADDRESS = "192.0.2.1"


class _StatusHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"value": {"ready": self.path == "/status"}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


class _IPv6Server(TCPServer):
    address_family = socket.AF_INET6


@pytest.fixture
def status_server():
    """Start a driver-like /status server on the given loopback address and return its port."""
    servers = []

    def start(address="127.0.0.1"):
        try:
            server = (_IPv6Server if ":" in address else TCPServer)((address, 0), _StatusHandler)
        except OSError:
            pytest.skip(f"can't listen on {address}")
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        servers.append((server, thread))
        return server.server_address[1]

    yield start
    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def resolve_to(monkeypatch):
    """Make any host name resolve to the given (address, port) pairs, in that order."""

    def resolve_to(*addresses):
        addrinfos = []
        for address, port in addresses:
            if ":" in address:
                addrinfos.append((socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port, 0, 0)))
            else:
                addrinfos.append((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port)))
        monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: list(addrinfos))

    return resolve_to


def test_is_url_connectable_does_not_wait_for_an_address_that_gives_no_answer(status_server, resolve_to):
    port = status_server()
    resolve_to((UNANSWERED_ADDRESS, port), ("127.0.0.1", port))

    start = monotonic()
    assert utils.is_url_connectable(port)
    assert monotonic() - start < 0.9


def test_is_connectable_does_not_wait_for_an_address_that_gives_no_answer(status_server, resolve_to):
    port = status_server()
    resolve_to((UNANSWERED_ADDRESS, port), ("127.0.0.1", port))

    start = monotonic()
    assert utils.is_connectable(port)
    assert monotonic() - start < 0.9


def test_is_url_connectable_moves_on_from_an_address_that_refuses(status_server, resolve_to):
    port = status_server()
    resolve_to(("127.0.0.1", utils.free_port()), ("127.0.0.1", port))

    assert utils.is_url_connectable(port)


def test_is_url_connectable_reaches_a_server_that_only_listens_on_ipv6(status_server, resolve_to):
    port = status_server("::1")
    resolve_to(("127.0.0.1", utils.free_port()), ("::1", port))

    assert utils.is_url_connectable(port)


def test_is_url_connectable_is_false_when_no_address_accepts(resolve_to):
    resolve_to(("127.0.0.1", utils.free_port()), ("127.0.0.1", utils.free_port()))

    assert not utils.is_url_connectable(utils.free_port())


def test_is_url_connectable_is_false_when_the_host_does_not_resolve(monkeypatch):
    def getaddrinfo(*args, **kwargs):
        raise socket.gaierror("Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)

    assert not utils.is_url_connectable(utils.free_port())


def test_address_families_alternate_starting_with_the_first_one_resolved():
    ipv6_a, ipv6_b, ipv6_c = ((socket.AF_INET6, name) for name in "abc")
    ipv4_a, ipv4_b = ((socket.AF_INET, name) for name in "ab")

    interleaved = utils._interleave_address_families([ipv6_a, ipv6_b, ipv4_a, ipv6_c, ipv4_b])

    assert interleaved == [ipv6_a, ipv4_a, ipv6_b, ipv4_b, ipv6_c]
