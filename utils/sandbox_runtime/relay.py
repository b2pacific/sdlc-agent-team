"""Runs INSIDE the Windows sandbox: local TCP port -> named pipe -> egress proxy.

Windows forbids a sandboxed process from connecting to the host's localhost, so
commands can't reach utils/egress_proxy directly. They connect to this relay,
which forwards bytes over the one pipe their sandbox may open. It has no say in
what is allowed: the filtering happens on the host side of the pipe.

Pipe messages are raw chunks; an empty message means "closed".
"""
import socket
import sys
import threading
from multiprocessing.connection import Client


def pump(sock, pipe):
    """Copy both ways between a socket and a pipe until either side closes."""
    def to_pipe():
        try:
            while True:
                data = sock.recv(65536)
                pipe.send_bytes(data)
                if not data:
                    return
        except (OSError, EOFError):
            pass

    t = threading.Thread(target=to_pipe, daemon=True)
    t.start()
    try:
        while True:
            data = pipe.recv_bytes()
            if not data:
                break
            sock.sendall(data)
    except (OSError, EOFError):
        pass
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    t.join(5)
    sock.close()
    pipe.close()


def _serve(sock, name):
    try:
        pipe = Client(name, family="AF_PIPE")
    except OSError:
        sock.close()
        return
    pump(sock, pipe)


def main(name):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(64)
    print(srv.getsockname()[1], flush=True)
    while True:
        sock, _ = srv.accept()
        threading.Thread(target=_serve, args=(sock, name), daemon=True).start()


if __name__ == "__main__":
    main(sys.argv[1])
