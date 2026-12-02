"""Test-connect one ss:// Outline key before sending it.

Runs a temp sslocal (shadowsocks) against the key's server and checks
the exit IP through it. On the VPS the connection is DIRECT (the VPS
has real internet). If an egress proxy is configured (https_proxy env),
traffic goes through the bundled forwarder.py instead — that path is
only for sandboxed machines.

The key password is used transiently only; never stored or logged.
"""
import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
FORWARDER = os.path.join(HERE, "..", "tools", "forwarder.py")


def _port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3):
            return True
    except OSError:
        return False


def test_key(link, expected_ip=None, timeout=90):
    """Returns (ok, observed_exit_ip)."""
    link = (link or "").strip()
    if not link.startswith("ss://"):
        return False, ""
    try:
        rest = link[len("ss://"):]
        cred_b64, _, tail = rest.partition("@")
        cred = base64.urlsafe_b64decode(
            cred_b64 + "=" * (-len(cred_b64) % 4)).decode()
        method, password = cred.split(":", 1)
        hostport = tail.split("?")[0].split("#")[0]
        host, port = hostport.rsplit(":", 1)
        port = int(port)
    except Exception:
        return False, ""

    pid = os.getpid()
    fwd_port, local_port = 11100 + (pid % 80), 11200 + (pid % 80)
    tmp_cfg = "/tmp/khp_bot_testkey_%d.json" % pid
    log_path = "/tmp/khp_bot_testkey_%d.log" % pid
    fwd = None
    server_host, server_port = host, port
    use_proxy = bool(os.environ.get("https_proxy")
                     or os.environ.get("HTTPS_PROXY"))
    if use_proxy:
        # Sandboxed machine: sslocal talks to the local forwarder,
        # the forwarder relays to the real server via the proxy.
        fwd = subprocess.Popen(
            ["python3", FORWARDER, str(fwd_port), host, str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        server_host, server_port = "127.0.0.1", fwd_port
    sslocal = shutil.which("sslocal") or "sslocal"
    cfg = {"server": server_host, "server_port": server_port,
           "local_address": "127.0.0.1", "local_port": local_port,
           "password": password, "method": method,
           "timeout": 30, "mode": "tcp_only"}
    with open(tmp_cfg, "w") as fh:
        json.dump(cfg, fh)
    log_fh = open(log_path, "w")
    try:
        proc = subprocess.Popen([sslocal, "-c", tmp_cfg],
                                stdout=log_fh, stderr=subprocess.STDOUT)
    except Exception:
        # sslocal missing / cannot spawn (the /ok stall of 2026-12-03
        # 04:34): a test that cannot run is a FAILED test, never an
        # exception escaping to the caller.
        log_fh.close()
        try:
            os.remove(tmp_cfg)
        except OSError:
            pass
        return False, ""
    ip = ""
    try:
        opened = False
        for _ in range(20):
            if _port_open(local_port):
                opened = True
                break
            time.sleep(0.5)
        if opened:
            r = subprocess.run(
                ["curl", "-s", "--max-time", "25", "--connect-timeout", "5",
                 "--socks5-hostname", "127.0.0.1:%d" % local_port,
                 "https://api.ipify.org"],
                capture_output=True, text=True, timeout=40)
            ip = r.stdout.strip()
    except Exception:
        ip = ""
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        log_fh.close()
        if fwd is not None:
            fwd.terminate()
            try:
                fwd.wait(timeout=5)
            except Exception:
                fwd.kill()
        try:
            os.remove(tmp_cfg)
        except OSError:
            pass
    if expected_ip:
        return (ip == expected_ip), ip
    return bool(ip), ip


if __name__ == "__main__":
    link = sys.stdin.read().strip()
    expected = sys.argv[1] if len(sys.argv) > 1 else None
    ok, ip = test_key(link, expected)
    print("exit_ip:", ip if ip else "(no traffic)")
    if expected:
        print("MATCH" if ok else f"MISMATCH (expected {expected})")
    sys.exit(0 if ok else 1)
