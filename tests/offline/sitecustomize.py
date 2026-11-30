"""Keep pytest and its Python workers on loopback, including DNS lookups."""

import ipaddress
import os
import sys


def loopback_only(event, args):
    if event == "socket.connect" or event == "socket.sendto":
        address = args[1]
        if not isinstance(address, tuple):
            return  # Unix domain sockets and local pipes.
        host = address[0]
    elif event in {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"}:
        host = args[0]
    else:
        return
    if host is None or host in {"", "localhost", b"localhost"}:
        return
    if isinstance(host, bytes):
        host = host.decode("ascii")
    try:
        if ipaddress.ip_address(host).is_loopback:
            return
    except ValueError:
        pass
    if os.getenv("BILLGUARD_PYTEST_OFFLINE") == "1":
        raise OSError("External network access is disabled during BillGate tests")


if os.getenv("BILLGUARD_PYTEST_OFFLINE") == "1":
    sys.addaudithook(loopback_only)
