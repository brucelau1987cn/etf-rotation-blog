import pytest


class _FakeSocket:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.timeouts = []

    def settimeout(self, value):
        self.timeouts.append(value)

    def recv(self, size):
        return self.chunks.pop(0)

    def connect(self, address):
        self.address = address


def test_guarded_socket_turns_eof_into_connection_error(monkeypatch):
    import baostock.common.context as context

    from scripts import baostock_socket_guard as guard

    fake = _FakeSocket([b"payload", b""])
    monkeypatch.setattr(context, "default_socket", fake, raising=False)
    guard.guard_baostock_socket()
    guarded = context.default_socket
    assert type(guarded).__name__ == "_GuardedSocket"
    assert guarded.recv(8192) == b"payload"
    with pytest.raises(ConnectionError):
        guarded.recv(8192)
    assert fake.timeouts == [guard.BAOSTOCK_SOCKET_TIMEOUT_S]
    guard.guard_baostock_socket()
    assert context.default_socket is guarded


def test_socket_guard_wraps_socket_during_connect(monkeypatch):
    import baostock.common.context as context
    import baostock.util.socketutil as socketutil

    from scripts import baostock_socket_guard as guard

    created = _FakeSocket([b"login-response"])
    monkeypatch.setattr(socketutil.socket, "socket", lambda *a, **k: created)
    monkeypatch.setattr(context, "default_socket", None, raising=False)
    assert socketutil.SocketUtil.connect.__name__ == "guarded_connect"
    socketutil.SocketUtil().connect()
    assert type(context.default_socket).__name__ == "_GuardedSocket"
    assert context.default_socket.recv(8192) == b"login-response"
