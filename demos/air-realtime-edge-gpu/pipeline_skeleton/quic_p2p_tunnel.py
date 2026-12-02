#!/usr/bin/env python3
"""Zero-Account STUN-Signaled Direct P2P QUIC (TLS 1.3) Tunnel for Databricks AIR GPUs.

Bypasses the Databricks SSH WebSocket control-plane proxy by punching a direct UDP/QUIC
connection straight between your local edge device and the remote serverless GPU container
(even across Port-Restricted Cone NAT <-> AWS Symmetric NAT via Birthday-Paradox spray).

Drop-in replacement for `ssh -L <local_port>:127.0.0.1:<remote_port>`:
  - Uses existing SSH solely for ~1s STUN endpoint + ephemeral ECDSA P-256 cert signaling
  - Multiplexes each local HTTP/1.1 request onto its own independent QUIC stream
    (zero head-of-line blocking under pipelining!)
  - Zero third-party accounts, VPNs, or relay servers required

Usage:
  python3 quic_p2p_tunnel.py client \
      --ssh-config /path/to/air_ssh_config \
      --ssh-host air-rt-gpu \
      --remote-script /tmp/quic_p2p_tunnel.py \
      --remote-port 18801 \
      --local-port 8801
"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
import random
import select
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time

from aioquic.asyncio import QuicConnectionProtocol
from aioquic.asyncio.server import QuicServer
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.connection import QuicConnection
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

ALPN = "air-rt-quic"
SERVER_SNI = "air-rt-gpu.local"
STUN_SERVERS = [
    ("stun.l.google.com", 19302),
    ("stun1.l.google.com", 19302),
]
PUNCH_MAGIC = b"AIR_PUNCH_V1"
PUNCH_ACK_MAGIC = b"AIR_PNACK_V1"


def stun_discover(sock: socket.socket) -> tuple[str, int]:
    """Discover NAT-mapped public (ip, port) on an already-bound UDP socket."""
    tx_id = os.urandom(12)
    req = struct.pack("!HHI", 0x0001, 0, 0x2112A442) + tx_id
    sock.settimeout(2.0)
    last_err: Exception | None = None
    for host, port in STUN_SERVERS:
        for _ in range(3):
            try:
                sock.sendto(req, (host, port))
                data, _ = sock.recvfrom(1024)
                if len(data) < 20 or data[8:20] != tx_id:
                    continue
                i = 20
                while i + 4 <= len(data):
                    atype, alen = struct.unpack("!HH", data[i : i + 4])
                    val = data[i + 4 : i + 4 + alen]
                    if atype == 0x0020 and len(val) >= 8:  # XOR-MAPPED-ADDRESS
                        xport = struct.unpack("!H", val[2:4])[0] ^ 0x2112
                        xip = struct.unpack("!I", val[4:8])[0] ^ 0x2112A442
                        return socket.inet_ntoa(struct.pack("!I", xip)), xport
                    i += 4 + ((alen + 3) & ~3)
            except Exception as e:
                last_err = e
    raise RuntimeError(f"STUN discovery failed: {last_err}")


def make_udp_socket() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for opt in (socket.SO_RCVBUF, socket.SO_SNDBUF):
        try:
            sock.setsockopt(socket.SOL_SOCKET, opt, 4 * 1024 * 1024)
        except OSError:
            pass
    sock.bind(("0.0.0.0", 0))
    return sock


def punch_server_birthday(peer: tuple[str, int], n_socks: int = 256, max_rounds: int = 4) -> tuple[socket.socket, float, tuple[str, int]]:
    """Server-side Birthday-Paradox UDP punch for Symmetric NAT -> Cone NAT peer."""
    for rnd in range(1, max_rounds + 1):
        socks: list[socket.socket] = []
        for _ in range(n_socks):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind(("0.0.0.0", 0))
            s.setblocking(False)
            socks.append(s)
        t_send: dict[int, float] = {}
        for idx, s in enumerate(socks):
            t_send[idx] = time.perf_counter()
            try:
                s.sendto(PUNCH_MAGIC + struct.pack("!I", idx), peer)
            except OSError:
                pass
            if (idx + 1) % 32 == 0:
                time.sleep(0.005)

        t_end = time.perf_counter() + 1.8
        winner: socket.socket | None = None
        learned_peer = peer
        rtt_ms = -1.0
        while time.perf_counter() < t_end and winner is None:
            rlist, _, _ = select.select(socks, [], [], 0.05)
            for rs in rlist:
                try:
                    data, addr = rs.recvfrom(512)
                except OSError:
                    continue
                if addr[0] != peer[0]:
                    continue
                if data.startswith(PUNCH_ACK_MAGIC) and len(data) == len(PUNCH_ACK_MAGIC) + 4:
                    idx = struct.unpack("!I", data[len(PUNCH_ACK_MAGIC) :])[0]
                    winner = rs
                    learned_peer = addr
                    if idx in t_send:
                        rtt_ms = 1e3 * (time.perf_counter() - t_send[idx])
                    for _ in range(4):
                        rs.sendto(PUNCH_ACK_MAGIC + struct.pack("!I", idx), learned_peer)
                    break

        if winner is not None:
            for s in socks:
                if s is not winner:
                    s.close()
            for opt in (socket.SO_RCVBUF, socket.SO_SNDBUF):
                try:
                    winner.setsockopt(socket.SOL_SOCKET, opt, 4 * 1024 * 1024)
                except OSError:
                    pass
            t_drain = time.perf_counter() + 0.15
            winner.settimeout(0.02)
            while time.perf_counter() < t_drain:
                try:
                    d, a = winner.recvfrom(512)
                    if a == learned_peer and d.startswith(PUNCH_MAGIC):
                        winner.sendto(PUNCH_ACK_MAGIC + d[len(PUNCH_MAGIC) : len(PUNCH_MAGIC) + 4], learned_peer)
                except Exception:
                    pass
            print(f"[quic-srv] Birthday punch succeeded on round {rnd}/{max_rounds}", file=sys.stderr, flush=True)
            return winner, rtt_ms, learned_peer

        for s in socks:
            s.close()
        print(f"[quic-srv] Birthday punch round {rnd}/{max_rounds} missed, retrying...", file=sys.stderr, flush=True)
    raise RuntimeError(f"Server birthday UDP punch to {peer} failed after {max_rounds} rounds")


def punch_client_birthday(sock: socket.socket, peer_ip: str, signal_ready_cb, n_holes: int = 1200, timeout_s: float = 10.0) -> tuple[float, tuple[str, int]]:
    """Client-side Birthday-Paradox UDP punch: opens n_holes Cone NAT pinholes then catches peer packet."""
    ports = random.sample(range(1024, 65535), n_holes)
    for i, p in enumerate(ports):
        try:
            sock.sendto(b"AIR_HOLE", (peer_ip, p))
        except OSError:
            pass
        if (i + 1) % 64 == 0:
            time.sleep(0.004)
    signal_ready_cb()

    sock.settimeout(0.05)
    t_deadline = time.perf_counter() + timeout_s
    learned_peer: tuple[str, int] | None = None
    t_ack_sent = 0.0
    rtt_ms = -1.0
    while time.perf_counter() < t_deadline:
        try:
            data, addr = sock.recvfrom(512)
        except (TimeoutError, BlockingIOError):
            continue
        if addr[0] != peer_ip:
            continue
        if data.startswith(PUNCH_MAGIC) and len(data) == len(PUNCH_MAGIC) + 4:
            if learned_peer is None:
                learned_peer = addr
                t_ack_sent = time.perf_counter()
                for _ in range(4):
                    sock.sendto(PUNCH_ACK_MAGIC + data[len(PUNCH_MAGIC) :], learned_peer)
        elif data.startswith(PUNCH_ACK_MAGIC) and len(data) == len(PUNCH_ACK_MAGIC) + 4:
            if learned_peer is None:
                learned_peer = addr
            if t_ack_sent > 0 and rtt_ms < 0:
                rtt_ms = 1e3 * (time.perf_counter() - t_ack_sent)
            break

    if learned_peer is None or rtt_ms < 0:
        raise RuntimeError(f"Client birthday punch to {peer_ip} timed out after {timeout_s}s")

    t_drain = time.perf_counter() + 0.22
    sock.settimeout(0.02)
    while time.perf_counter() < t_drain:
        try:
            sock.recvfrom(512)
        except Exception:
            pass
    return rtt_ms, learned_peer


def generate_ephemeral_cert() -> tuple[str, str, bytes]:
    """Generate an ephemeral self-signed ECDSA P-256 cert pinned over SSH."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, SERVER_SNI)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(SERVER_SNI)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    tmp_dir = tempfile.mkdtemp(prefix="air_quic_")
    cert_path = os.path.join(tmp_dir, "cert.pem")
    key_path = os.path.join(tmp_dir, "key.pem")
    with open(cert_path, "wb") as f:
        f.write(cert_pem)
    with open(key_path, "wb") as f:
        f.write(key_pem)
    os.chmod(key_path, 0o600)
    return cert_path, key_path, cert_pem


async def read_http_message(reader: asyncio.StreamReader, is_request: bool):
    head = await reader.readuntil(b"\r\n\r\n")
    lines = head[:-4].split(b"\r\n")
    start_line = lines[0].decode("latin-1")
    headers: dict[str, str] = {}
    for ln in lines[1:]:
        if b":" in ln:
            k, v = ln.split(b":", 1)
            headers[k.decode("latin-1").strip().lower()] = v.decode("latin-1").strip()
    clen = int(headers.get("content-length", "0"))
    body = await reader.readexactly(clen) if clen > 0 else b""
    parts = start_line.split(" ", 2)
    return (parts[0], parts[1], headers, body) if is_request else (int(parts[1]), headers, body)


class LoopbackHttpPool:
    def __init__(self, host: str, port: int, size: int = 16):
        self.host, self.port = host, port
        self.pool: asyncio.Queue = asyncio.Queue()
        for _ in range(size):
            self.pool.put_nowait(None)

    async def forward(self, method: str, path: str, body: bytes) -> tuple[int, str, bytes]:
        conn = await self.pool.get()
        try:
            for attempt in range(2):
                try:
                    if conn is None:
                        r, w = await asyncio.open_connection(self.host, self.port)
                        s = w.get_extra_info("socket")
                        if s is not None:
                            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        conn = (r, w)
                    r, w = conn
                    req = (
                        f"{method} {path} HTTP/1.1\r\n"
                        f"Host: {self.host}:{self.port}\r\n"
                        f"Content-Type: application/octet-stream\r\n"
                        f"Content-Length: {len(body)}\r\n"
                        f"Connection: keep-alive\r\n\r\n"
                    ).encode("latin-1")
                    w.write(req)
                    if body:
                        w.write(body)
                    await w.drain()
                    status, hdrs, rbody = await read_http_message(r, is_request=False)
                    return status, hdrs.get("content-type", "application/octet-stream"), rbody
                except Exception:
                    if conn is not None:
                        try:
                            conn[1].close()
                        except Exception:
                            pass
                    conn = None
                    if attempt == 1:
                        raise
            raise RuntimeError("unreachable")
        finally:
            self.pool.put_nowait(conn)


async def _handle_quic_rpc(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, http_pool: LoopbackHttpPool):
    try:
        raw = await reader.read()
        if len(raw) < 4:
            return
        mlen, plen = struct.unpack("!HH", raw[:4])
        off = 4
        method = raw[off : off + mlen].decode("ascii")
        off += mlen
        path = raw[off : off + plen].decode("latin-1")
        body = raw[off + plen :]
        status, ct, rbody = await http_pool.forward(method, path, body)
        ct_b = ct.encode("latin-1")
        writer.write(struct.pack("!HH", status, len(ct_b)) + ct_b + rbody)
        writer.write_eof()
        await writer.drain()
    except Exception as e:
        err = json.dumps({"error": str(e)}).encode("utf-8")
        try:
            writer.write(struct.pack("!HH", 502, len(b"application/json")) + b"application/json" + err)
            writer.write_eof()
            await writer.drain()
        except Exception:
            pass


async def run_server(target_host: str, target_port: int):
    cert_path, key_path, cert_pem = generate_ephemeral_cert()
    sock = make_udp_socket()
    pub_ip, pub_port = stun_discover(sock)
    sys.stdout.write(json.dumps({"ip": pub_ip, "port": pub_port, "cert_pem": cert_pem.decode("ascii")}) + "\n")
    sys.stdout.flush()

    line = sys.stdin.readline()
    if not line:
        raise RuntimeError("EOF waiting for client STUN endpoint")
    peer_info = json.loads(line)
    peer = (str(peer_info["ip"]), int(peer_info["port"]))
    sock.close()

    sock, rtt_ms, peer = punch_server_birthday(peer, n_socks=256, max_rounds=4)
    print(f"[quic-srv] Punched to {peer} (raw_udp_rtt={rtt_ms:.1f}ms)", file=sys.stderr, flush=True)

    sock.setblocking(False)
    cfg = QuicConfiguration(
        is_client=False,
        alpn_protocols=[ALPN],
        max_data=64 * 1024 * 1024,
        max_stream_data=8 * 1024 * 1024,
        idle_timeout=600.0,
        initial_rtt=max(rtt_ms / 1000.0, 0.02) if rtt_ms > 0 else 0.07,
    )
    cfg.load_cert_chain(cert_path, key_path)

    http_pool = LoopbackHttpPool(target_host, target_port, size=16)
    bg_tasks: set[asyncio.Task] = set()

    def stream_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        t = asyncio.create_task(_handle_quic_rpc(reader, writer, http_pool))
        bg_tasks.add(t)
        t.add_done_callback(bg_tasks.discard)

    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: QuicServer(configuration=cfg, stream_handler=stream_handler),
        sock=sock,
    )
    stop_ev = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_ev.set)
        except NotImplementedError:
            pass
    try:
        await stop_ev.wait()
    finally:
        transport.close()


async def run_client(ssh_config: str, ssh_host: str, remote_script: str, remote_port: int, local_port: int):
    cmd = ["ssh", "-F", ssh_config, ssh_host, f"PYTHONUNBUFFERED=1 python3 {remote_script} server --target-port {remote_port}"]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=sys.stderr, text=True)
    assert proc.stdin is not None and proc.stdout is not None

    srv_hello = None
    while True:
        ln = proc.stdout.readline()
        if not ln:
            raise RuntimeError("Remote QUIC server exited before signaling")
        s = ln.strip()
        if s.startswith("{") and '"cert_pem"' in s:
            srv_hello = json.loads(s)
            break

    peer = (str(srv_hello["ip"]), int(srv_hello["port"]))
    cert_pem = srv_hello["cert_pem"].encode("ascii")

    sock = make_udp_socket()
    pub_ip, pub_port = stun_discover(sock)

    def _signal_ready():
        proc.stdin.write(json.dumps({"ip": pub_ip, "port": pub_port}) + "\n")
        proc.stdin.flush()

    rtt_ms, peer = punch_client_birthday(sock, peer[0], _signal_ready, n_holes=1200, timeout_s=10.0)
    print(f"[quic-cli] Direct P2P UDP punched to {peer} (raw_udp_rtt={rtt_ms:.1f}ms)", flush=True)

    sock.setblocking(False)
    cfg = QuicConfiguration(
        is_client=True,
        alpn_protocols=[ALPN],
        server_name=SERVER_SNI,
        cadata=cert_pem,
        verify_mode=ssl.CERT_REQUIRED,
        max_data=64 * 1024 * 1024,
        max_stream_data=8 * 1024 * 1024,
        idle_timeout=600.0,
        initial_rtt=max(rtt_ms / 1000.0, 0.02) if rtt_ms > 0 else 0.07,
    )
    conn = QuicConnection(configuration=cfg)
    loop = asyncio.get_running_loop()
    transport, proto = await loop.create_datagram_endpoint(lambda: QuicConnectionProtocol(conn), sock=sock)
    t_hs = time.perf_counter()
    proto.connect(peer, transmit=True)
    await proto.wait_connected()
    print(f"[quic-cli] QUIC TLS 1.3 connected in {(time.perf_counter()-t_hs)*1e3:.1f}ms", flush=True)

    async def keepalive():
        while True:
            await asyncio.sleep(15.0)
            try:
                await proto.ping()
            except Exception:
                break

    ka_task = asyncio.create_task(keepalive())

    async def handle_local_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        csock = writer.get_extra_info("socket")
        if csock is not None:
            csock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            while True:
                try:
                    method, path, _, body = await read_http_message(reader, is_request=True)
                except (asyncio.IncompleteReadError, ConnectionResetError):
                    break
                q_reader, q_writer = await proto.create_stream()
                m_b, p_b = method.encode("ascii"), path.encode("latin-1")
                q_writer.write(struct.pack("!HH", len(m_b), len(p_b)) + m_b + p_b + body)
                q_writer.write_eof()
                await q_writer.drain()

                resp_raw = await q_reader.read()
                if len(resp_raw) < 4:
                    raise RuntimeError("Empty QUIC response")
                status, ct_len = struct.unpack("!HH", resp_raw[:4])
                ct = resp_raw[4 : 4 + ct_len].decode("latin-1")
                rbody = resp_raw[4 + ct_len :]
                hdr = (
                    f"HTTP/1.1 {status} {'OK' if status == 200 else 'Error'}\r\n"
                    f"Content-Type: {ct}\r\n"
                    f"Content-Length: {len(rbody)}\r\n"
                    f"Connection: keep-alive\r\n\r\n"
                ).encode("latin-1")
                writer.write(hdr)
                if rbody:
                    writer.write(rbody)
                await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    srv = await asyncio.start_server(handle_local_client, "127.0.0.1", local_port, backlog=64)
    print(f"[quic-cli] Local HTTP->QUIC proxy listening on http://127.0.0.1:{local_port}", flush=True)

    stop_ev = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_ev.set)
        except NotImplementedError:
            pass
    try:
        async with srv:
            await stop_ev.wait()
    finally:
        ka_task.cancel()
        proto.close()
        transport.close()
        proc.terminate()


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="role", required=True)
    sp_s = sub.add_parser("server")
    sp_s.add_argument("--target-host", default="127.0.0.1")
    sp_s.add_argument("--target-port", type=int, default=18801)

    sp_c = sub.add_parser("client")
    sp_c.add_argument("--ssh-config", required=True)
    sp_c.add_argument("--ssh-host", required=True)
    sp_c.add_argument("--remote-script", default="/tmp/quic_p2p_tunnel.py")
    sp_c.add_argument("--remote-port", type=int, default=18801)
    sp_c.add_argument("--local-port", type=int, default=8801)

    args = ap.parse_args()
    if args.role == "server":
        asyncio.run(run_server(args.target_host, args.target_port))
    else:
        asyncio.run(run_client(args.ssh_config, args.ssh_host, args.remote_script, args.remote_port, args.local_port))


if __name__ == "__main__":
    main()
