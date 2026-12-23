"""Guard BaoStock's socket layer against idle-session EOF spins.

BaoStock's ``socketutil.send_msg`` loops ``recv(8192)`` until the CDATA
terminator arrives and never sets a socket timeout. When the server closes an
idle session the socket sits in CLOSE-WAIT and ``recv`` returns ``b""``
forever, so the caller spins at 100% CPU with no progress (observed as a
4200-second ``local-baostock`` stage timeout in ``attach_low_chip_hlp``).

``install_baostock_socket_guard()`` wraps the socket created by
``SocketUtil.connect`` (and re-checks it after a successful ``login``) so an
empty read raises ``ConnectionError`` — ``send_msg`` turns that into
``网络接收错误`` which callers already treat as a failed query — and a stalled
read is bounded by ``BAOSTOCK_SOCKET_TIMEOUT`` seconds.
"""
from __future__ import annotations

import os
import socket

BAOSTOCK_SOCKET_TIMEOUT_S = float(os.getenv("BAOSTOCK_SOCKET_TIMEOUT", "60"))


class _GuardedSocket:
    """Socket proxy: bounded reads and EOF that raises instead of looping."""

    def __init__(self, sock):
        self._sock = sock
        # Marker on the wrapper itself so a second copy of this module (imported
        # both as ``scripts.baostock_socket_guard`` and top-level) does not re-wrap.
        self._baostock_guarded = True
        try:
            sock.settimeout(BAOSTOCK_SOCKET_TIMEOUT_S)
        except OSError:
            pass

    def recv(self, size):
        data = self._sock.recv(size)
        if not data:
            raise ConnectionError("baostock socket closed by peer")
        return data

    def __getattr__(self, name):
        return getattr(self._sock, name)


def guard_baostock_socket() -> None:
    """Harden the active BaoStock socket (idempotent)."""
    import baostock.common.context as context  # type: ignore[import-not-found]

    sock = getattr(context, "default_socket", None)
    if sock is None or getattr(sock, "_baostock_guarded", False) or isinstance(sock, _GuardedSocket):
        return
    context.default_socket = _GuardedSocket(sock)


def install_baostock_socket_guard() -> None:
    """Patch BaoStock so every new connection is guarded before any send."""
    import baostock as bs  # type: ignore[import-not-found]
    import baostock.util.socketutil as socketutil  # type: ignore[import-not-found]

    socket.setdefaulttimeout(BAOSTOCK_SOCKET_TIMEOUT_S)
    if getattr(bs, "_socket_guard_installed", False):
        return

    original_connect = socketutil.SocketUtil.connect

    def guarded_connect(self):
        original_connect(self)
        guard_baostock_socket()

    socketutil.SocketUtil.connect = guarded_connect

    original_login = bs.login

    def guarded_login(*args, **kwargs):
        result = original_login(*args, **kwargs)
        if getattr(result, "error_code", None) == "0":
            guard_baostock_socket()
        return result

    bs.login = guarded_login
    bs._socket_guard_installed = True


try:
    install_baostock_socket_guard()
except ImportError:  # baostock is optional for tests that do not touch it
    pass
