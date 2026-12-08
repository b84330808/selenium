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

"""Utility functions."""

import http.client
import json
import selectors
import socket
import urllib.request
from collections.abc import Iterable
from itertools import chain, zip_longest
from math import inf
from time import monotonic
from typing import Any

from selenium.webdriver.common.keys import Keys

_is_connectable_exceptions = (socket.error, ConnectionResetError)

# Time to wait for a connection attempt before starting the next one (RFC 8305, section 5)
_CONNECTION_ATTEMPT_DELAY = 0.25


def free_port() -> int:
    """Determines a free port using sockets.

    First try IPv4, but use IPv6 if it can't bind (IPv6-only system).
    """
    free_socket = None
    try:
        # IPv4
        free_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        free_socket.bind(("127.0.0.1", 0))
    except OSError:
        if free_socket:
            free_socket.close()
        # IPv6
        try:
            free_socket = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            free_socket.bind(("::1", 0))
        except OSError as err:
            if free_socket:
                free_socket.close()
            raise RuntimeError("Can't find free port (Unable to bind to IPv4 or IPv6)") from err
    try:
        port: int = free_socket.getsockname()[1]
    except Exception as e:
        raise RuntimeError(f"Can't find free port: ({e})") from e
    finally:
        free_socket.close()
    return port


def find_connectable_ip(host: str | bytes | None, port: int | None = None) -> str | None:
    """Resolve a hostname to an IP, preferring IPv4 addresses.

    We prefer IPv4 so that we don't change behavior from previous IPv4-only
    implementations, and because some drivers (e.g., FirefoxDriver) do not
    support IPv6 connections.

    If the optional port number is provided, only IPs that listen on the given
    port are considered.

    Args:
        host: hostname
        port: port number

    Returns:
        A single IP address, as a string. If any IPv4 address is found, one is
        returned. Otherwise, if any IPv6 address is found, one is returned. If
        neither, then None is returned.
    """
    try:
        addrinfos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return None

    ip = None
    for family, _, _, _, sockaddr in addrinfos:
        connectable = True
        if port:
            connectable = is_connectable(port, str(sockaddr[0]))

        if connectable and family == socket.AF_INET:
            return str(sockaddr[0])
        if connectable and not ip and family == socket.AF_INET6:
            ip = str(sockaddr[0])
    return ip


def join_host_port(host: str, port: int) -> str:
    """Joins a hostname and port together.

    This is a minimal implementation intended to cope with IPv6 literals. For
    example, _join_host_port('::1', 80) == '[::1]:80'.

    Args:
        host: hostname or IP
        port: port number
    """
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def _interleave_address_families(addrinfos: list[Any]) -> list[Any]:
    """Order resolved addresses so that their families alternate (RFC 8305, section 4).

    The resolver's order is kept within a family, and the family of its first
    address goes first.
    """
    by_family: dict[int, list[Any]] = {}
    for addrinfo in addrinfos:
        by_family.setdefault(addrinfo[0], []).append(addrinfo)
    interleaved = chain.from_iterable(zip_longest(*by_family.values()))
    return [addrinfo for addrinfo in interleaved if addrinfo is not None]


def _create_connection(
    address: tuple[str | None, int],
    timeout: float | None = None,
    source_address: tuple[str, int] | None = None,
) -> socket.socket:
    """Connect to a TCP port, trying the addresses of the host concurrently.

    Takes the same arguments as `socket.create_connection`, but an address
    that does not answer no longer holds up the next one. Following "Happy
    Eyeballs" (RFC 8305), the next address is tried when the previous attempt
    fails, or after a short delay while it is still pending, and the first
    connection to be established is used. For example, `localhost` resolves
    to `::1` and `127.0.0.1`, and a driver that only listens on `127.0.0.1`
    is reached without waiting for the attempt on `::1` to time out.

    Args:
        address: (host, port) to connect to
        timeout: seconds to wait for a connection, or None to wait without a
            limit; also set on the returned socket
        source_address: (host, port) to bind each socket to before connecting

    Returns:
        A connected socket.

    Raises:
        OSError: If the host can't be resolved, or no address accepts the
            connection within the timeout.
    """
    host, port = address
    addrinfos = _interleave_address_families(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
    deadline = inf if timeout is None else monotonic() + timeout
    next_attempt = monotonic()
    error: OSError = TimeoutError("timed out")
    connected = None
    with selectors.DefaultSelector() as pending:
        try:
            while connected is None and (addrinfos or pending.get_map()):
                now = monotonic()
                if now >= deadline:
                    break
                if addrinfos and (now >= next_attempt or not pending.get_map()):
                    family, type_, proto, _, sockaddr = addrinfos.pop(0)
                    next_attempt = now + _CONNECTION_ATTEMPT_DELAY
                    try:
                        socket_ = socket.socket(family, type_, proto)
                    except OSError as e:
                        error = e
                        continue
                    try:
                        if source_address:
                            socket_.bind(source_address)
                        socket_.setblocking(False)
                        socket_.connect(sockaddr)
                        connected = socket_
                    except BlockingIOError:
                        pending.register(socket_, selectors.EVENT_WRITE, socket_)
                    except OSError as e:
                        error = e
                        socket_.close()
                    continue
                wait_until = min(deadline, next_attempt) if addrinfos else deadline
                for key, _ in pending.select(None if wait_until == inf else wait_until - now):
                    socket_ = key.data
                    pending.unregister(socket_)
                    error_number = socket_.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if error_number == 0 and connected is None:
                        connected = socket_
                    else:
                        if error_number:
                            error = OSError(error_number, f"Can't connect to {host}:{port}")
                        socket_.close()
        finally:
            for key in list(pending.get_map().values()):
                key.data.close()
    if connected is None:
        raise error
    connected.settimeout(timeout)
    return connected


class _HTTPConnection(http.client.HTTPConnection):
    """An HTTP connection that tries the addresses of its host concurrently."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _create_connection


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_HTTPConnection, req)


def is_connectable(port: int, host: str | None = "localhost") -> bool:
    """Tries to connect to the server at port to see if it is running.

    Args:
        port: port number
        host: hostname or IP
    """
    socket_ = None
    try:
        socket_ = _create_connection((host, port), 1)
        result = True
    except _is_connectable_exceptions:
        result = False
    finally:
        if socket_:
            try:
                socket_.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            socket_.close()
    return result


def is_url_connectable(
    port: int | str,
    host: str = "localhost",
    scheme: str = "http",
) -> bool:
    """Send a request to the HTTP server at the /status endpoint to verify connectivity.

    Args:
        port: port number
        host: hostname or IP
        scheme: URL scheme

    Returns:
        True if the service is ready to accept new sessions, False otherwise.
    """
    try:
        # Disable proxy for localhost connections
        proxy_handler = urllib.request.ProxyHandler({})
        opener = urllib.request.build_opener(proxy_handler, _HTTPHandler)

        request = urllib.request.Request(f"{scheme}://{host}:{port}/status")
        with opener.open(request, timeout=1) as res:
            if res.getcode() != 200:
                return False

            body = res.read().decode("utf-8")
            data = json.loads(body)

            # Check top-level and value.ready, some browsers wrap it under 'value', e.g., ChromeDriver
            ready = data.get("ready")
            if ready is None:
                ready = data.get("value", {}).get("ready")
            return ready is True
    except Exception:
        return False


def keys_to_typing(value: Iterable[str | int | float]) -> list[str]:
    """Processes the values that will be typed in the element."""
    characters: list[str] = []
    for val in value:
        if isinstance(val, Keys):
            # Todo: Does this even work?
            characters.append(str(val))
        elif isinstance(val, (int, float)):
            characters.extend(str(val))
        else:
            characters.extend(val)
    return characters
