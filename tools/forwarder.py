#!/usr/bin/env python3
"""Local TCP forwarder: listen on 127.0.0.1:<listen_port> and relay each
connection to <target_host>:<target_port> through the sandbox egress HTTP
proxy via CONNECT.

Usage: forwarder.py <listen_port> <target_host> <target_port>
The proxy URL (with auth) is read from the https_proxy env var; credentials
are never printed or written to disk.
"""
import base64
import os
import socket
import sys
import threading
import urllib.parse


def relay(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle(client, target_host, target_port):
    try:
        proxy = urllib.parse.urlparse(
            os.environ.get("https_proxy") or os.environ["HTTPS_PROXY"]
        )
        auth = base64.b64encode(
            f"{proxy.username}:{proxy.password}".encode()
        ).decode()
        upstream = socket.create_connection(
            (proxy.hostname, proxy.port or 3128), timeout=15
        )
        req = (
            f"CONNECT {target_host}:{target_port} HTTP/1.1\r\n"
            f"Host: {target_host}:{target_port}\r\n"
            f"Proxy-Authorization: Basic {auth}\r\n\r\n"
        )
        upstream.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = upstream.recv(4096)
            if not chunk:
                raise OSError("proxy closed connection")
            resp += chunk
        if b"200" not in resp.split(b"\r\n", 1)[0]:
            raise OSError(f"proxy refused: {resp[:120]!r}")
        t1 = threading.Thread(target=relay, args=(client, upstream), daemon=True)
        t2 = threading.Thread(target=relay, args=(upstream, client), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
    except Exception as exc:  # noqa: BLE001 - log and drop the connection
        print(f"forward failed: {exc}", flush=True)
    finally:
        try:
            client.close()
        except OSError:
            pass


def main():
    listen_port = int(sys.argv[1])
    target_host = sys.argv[2]
    target_port = int(sys.argv[3])
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", listen_port))
    srv.listen(16)
    print(
        f"forwarding 127.0.0.1:{listen_port} -> {target_host}:{target_port} via egress proxy",
        flush=True,
    )
    while True:
        client, _ = srv.accept()
        threading.Thread(
            target=handle, args=(client, target_host, target_port), daemon=True
        ).start()


if __name__ == "__main__":
    main()
