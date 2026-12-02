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
import re
import shutil
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
FORWARDER = os.path.join(HERE, "..", "tools", "forwarder.py")

# Last test-connect failure reason, for the owner alert (v1.2.1):
# a test that cannot RUN (sslocal missing) must name the cause,
# never hide behind the generic "test-connect failed" line.
LAST_ERROR = None

# v1.2.2: the classic Python shadowsocks 2.8.2 does NOT support AEAD
# ciphers (chacha20-ietf-poly1305) — the VPS log of 2026-12-03 05:42
# proved it: "method chacha20-ietf-poly1305 not supported". Every
# Marzban/3X-UI Outline key uses that cipher, so a test run with the
# classic client can never work. Only the shadowsocks-rust binary
# (which reports a 1.x version) may be used for test-connect.
CIPHER_ERROR = ("sslocal on this server does not support "
                "chacha20-ietf-poly1305 — install the "
                "shadowsocks-rust sslocal binary")

# The shadowsocks-rust binary location (install.sh puts it here).
RUST_BIN = "/usr/local/bin/sslocal"

# Set by resolve_sslocal(): True when sslocal binaries exist but
# none of them supports AEAD ciphers — so test_key can name the
# cipher problem instead of "sslocal not found".
_RESOLVE_SAW_UNUSABLE = False


def _supports_aead(path):
    """True when the sslocal at path supports AEAD ciphers.
    Runs the candidate with --version (timeout 5s): a 1.x version
    is shadowsocks-rust (AEAD-capable); a 2.x/3.x version is the
    classic Python client (no AEAD support). Any version-check
    failure, or an unparseable version, means NOT capable — a
    binary we cannot confirm must never be trusted with a test."""
    try:
        r = subprocess.run([path, "--version"], capture_output=True,
                           text=True, timeout=5)
    except Exception:
        return False
    out = (r.stdout or "") + "\n" + (r.stderr or "")
    m = re.search(r"(\d+)\.(\d+)", out)
    if not m:
        return False
    return int(m.group(1)) == 1


def _candidate_paths():
    """Ordered sslocal locations: the rust binary first (it is the
    only AEAD-capable one), then PATH, then the venv bin."""
    paths = [RUST_BIN]
    found = shutil.which("sslocal")
    if found and found not in paths:
        paths.append(found)
    venv_bin = os.path.join(os.path.dirname(sys.executable), "sslocal")
    if venv_bin not in paths:
        paths.append(venv_bin)
    return paths


def resolve_sslocal():
    """Find an AEAD-capable sslocal binary. The VPS install puts
    the classic client in the venv bin (NOT on the systemd service
    PATH), so PATH alone is not enough — and the classic client
    cannot run an AEAD test at all, so it must be skipped even
    when it is the only binary present. Returns the path, or None
    when no usable sslocal exists. Never returns a bare "sslocal"
    string that cannot spawn."""
    global _RESOLVE_SAW_UNUSABLE
    _RESOLVE_SAW_UNUSABLE = False
    for path in _candidate_paths():
        if not (os.path.isfile(path) and os.access(path, os.X_OK)):
            continue
        if _supports_aead(path):
            return path
        _RESOLVE_SAW_UNUSABLE = True
    return None


def _port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3):
            return True
    except OSError:
        return False


def test_key(link, expected_ip=None, timeout=90):
    """Returns (ok, observed_exit_ip)."""
    global LAST_ERROR, _RESOLVE_SAW_UNUSABLE
    LAST_ERROR = None
    _RESOLVE_SAW_UNUSABLE = False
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

    # Resolve sslocal BEFORE starting anything: if it cannot run,
    # fail fast with a NAMED reason (v1.2.1 — the live /ok failures
    # of 2026-12-03 05:14 were exactly this: sslocal in the venv
    # bin, not on the service PATH, so every test "failed" and the
    # bot deleted good keys; v1.2.2 — the 05:42 failures were the
    # classic client rejecting the AEAD cipher outright).
    sslocal = resolve_sslocal()
    if not sslocal:
        if _RESOLVE_SAW_UNUSABLE:
            LAST_ERROR = CIPHER_ERROR
        else:
            LAST_ERROR = ("sslocal not found on this server — "
                          "test-connect cannot run")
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
        # sslocal cannot spawn (the /ok stall of 2026-12-03 04:34):
        # a test that cannot run is a FAILED test, never an
        # exception escaping to the caller — and the reason is named.
        LAST_ERROR = ("sslocal not found on this server — "
                      "test-connect cannot run")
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
