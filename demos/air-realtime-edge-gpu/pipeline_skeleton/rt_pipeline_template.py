#!/usr/bin/env python3
"""Abstracted Lock-Split Real-Time GPU Server + Pipelined Latency Benchmarker.

Demonstrates the two core patterns for streaming physical-AI / multi-camera vision
workloads to a remote serverless GPU (e.g. Databricks AIR RTX PRO 6000):

  1. Lock-split server:
       - Decode input JPEGs on CPU *outside* self.gpu_lock
       - Run compiled/CUDAGraph forward pass + uint16 quantization *inside* self.gpu_lock
       - Compress uint16 depth (depth_codec.py) on CPU *outside* self.gpu_lock
     This allows concurrent pipelined requests (PIPE_DEPTH=6) to saturate the GPU instead
     of sitting idle during CPU encode/decode or WAN transit.

  2. Pipelined keep-alive client + 4-bucket latency decomposition:
       - Measures empty /health tunnel RTT
       - Measures single-frame sequential RTT (interactive TTL)
       - Measures pipelined concurrent throughput (PIPE_DEPTH=6 streaming FPS)

Run synthetic server on Databricks AIR GPU:
  python3 rt_pipeline_template.py server --port 18801

Run latency benchmark locally (via SSH tunnel or quic_p2p_tunnel.py on 127.0.0.1:8801):
  python3 rt_pipeline_template.py bench --host 127.0.0.1 --port 8801 --pipe-depth 6
"""
from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import socket
import statistics
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

from depth_codec import decode_depth_u16, encode_depth_u16


class LockSplitInferenceEngine:
    """Drop your compiled/CUDAGraph PyTorch model into `_gpu_forward`."""

    def __init__(self, simulate_gpu_ms: float = 18.0):
        self.gpu_lock = threading.Lock()
        self.simulate_gpu_ms = simulate_gpu_ms

    def _gpu_forward(self, frames: list[bytes], v: int, h: int, w: int) -> tuple[np.ndarray, np.ndarray, float]:
        """Replace this stub with your CUDA-graphed model forward pass + GPU quantization."""
        t0 = time.perf_counter()
        if self.simulate_gpu_ms > 0:
            time.sleep(self.simulate_gpu_ms / 1000.0)
        # Smooth synthetic depth field matching realistic outdoor scene entropy
        yy, xx = np.meshgrid(np.linspace(0.0, 1.0, h, dtype=np.float32), np.linspace(0.0, 1.0, w, dtype=np.float32), indexing="ij")
        base = 2.0 + 3.5 * yy + 0.3 * np.sin(xx * 6.0)
        depth = np.stack([base + 0.1 * i for i in range(v)], axis=0)
        valid = np.ones_like(depth, dtype=bool)
        gpu_ms = 1e3 * (time.perf_counter() - t0)
        return depth, valid, gpu_ms

    def handle_infer_depth(self, hdr: dict, blobs: list[bytes]) -> bytes:
        v, hs, ws = int(hdr["V"]), int(hdr["hs"]), int(hdr["ws"])
        z_scale = 4000.0

        # 1) CPU input prep / JPEG decode OUTSIDE gpu_lock
        #    (in production: cv2.imdecode + resize -> pinned host tensor)
        _ = sum(len(b) for b in blobs)

        # 2) GPU forward pass ONLY inside gpu_lock
        with self.gpu_lock:
            z_m, valid, gpu_ms = self._gpu_forward(blobs, v, hs, ws)

        # 3) CPU lossless depth compression OUTSIDE gpu_lock
        z_comp = encode_depth_u16(z_m, valid, z_scale=z_scale)
        resp_hdr = {"gpu_ms": round(gpu_ms, 2), "V": v, "hs": hs, "ws": ws, "z_scale": z_scale}
        hb = json.dumps(resp_hdr).encode("utf-8")
        pad = (-len(hb)) % 4
        if pad:
            hb += b" " * pad
        return struct.pack("<I", len(hb)) + hb + z_comp


def run_server(host: str, port: int, simulate_gpu_ms: float):
    engine = LockSplitInferenceEngine(simulate_gpu_ms=simulate_gpu_ms)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            super().setup()
            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except Exception:
                pass

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            if self.path == "/health":
                body = json.dumps({"status": "ok"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            if self.path != "/infer_depth":
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            clen = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(clen)
            hlen = struct.unpack("<I", raw[:4])[0]
            hdr = json.loads(raw[4 : 4 + hlen].decode("utf-8"))
            off = 4 + hlen
            blobs = []
            for sz in hdr["sizes"]:
                blobs.append(raw[off : off + sz])
                off += sz
            pkt = engine.handle_infer_depth(hdr, blobs)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(pkt)))
            self.end_headers()
            self.wfile.write(pkt)

    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"[rt-server] Listening on http://{host}:{port}", flush=True)
    srv.serve_forever()


def run_bench(host: str, port: int, pipe_depth: int, up_kb: int):
    def make_conn() -> http.client.HTTPConnection:
        c = http.client.HTTPConnection(host, port, timeout=15.0)
        c.connect()
        if c.sock is not None:
            c.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return c

    # 1) Empty /health tunnel RTT floor
    c = make_conn()
    h_lats = []
    for i in range(25):
        t0 = time.perf_counter()
        c.request("GET", "/health", headers={"Connection": "keep-alive"})
        r = c.getresponse()
        r.read()
        dt = 1e3 * (time.perf_counter() - t0)
        if i >= 3:
            h_lats.append(dt)

    # Build a synthetic multi-view request (~43 KB up, 3 views of 112x196 depth down)
    per_view = max(1024, (up_kb * 1024) // 3)
    blobs = [bytes(np.random.default_rng(i).integers(0, 256, per_view, dtype=np.uint8)) for i in range(3)]
    req_hdr = {"V": 3, "hs": 112, "ws": 196, "sizes": [len(b) for b in blobs]}
    hb = json.dumps(req_hdr).encode("utf-8")
    payload = struct.pack("<I", len(hb)) + hb + b"".join(blobs)

    def one_call(conn: http.client.HTTPConnection):
        t0 = time.perf_counter()
        conn.request("POST", "/infer_depth", body=payload, headers={"Content-Type": "application/octet-stream", "Connection": "keep-alive"})
        resp = conn.getresponse()
        raw = resp.read()
        wall_ms = 1e3 * (time.perf_counter() - t0)
        hlen = struct.unpack("<I", raw[:4])[0]
        rh = json.loads(raw[4 : 4 + hlen].decode("utf-8"))
        _z, _m = decode_depth_u16(raw[4 + hlen :], rh["V"], rh["hs"], rh["ws"], rh["z_scale"])
        return wall_ms, float(rh["gpu_ms"]), len(raw)

    # Warmup
    for _ in range(2):
        one_call(c)

    # 2) Sequential single-frame RTT
    seq_wall, seq_gpu, dn_bytes = [], [], []
    for _ in range(10):
        w, g, nb = one_call(c)
        seq_wall.append(w)
        seq_gpu.append(g)
        dn_bytes.append(nb)
    c.close()

    # 3) Pipelined concurrent throughput (PIPE_DEPTH workers)
    n_pipe = 36

    def worker(n_iters: int):
        wc = make_conn()
        lats = [one_call(wc)[0] for _ in range(n_iters)]
        wc.close()
        return lats

    per_w = [n_pipe // pipe_depth + (1 if i < n_pipe % pipe_depth else 0) for i in range(pipe_depth)]
    t0 = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=pipe_depth) as ex:
        all_pipe = [lat for res in ex.map(worker, per_w) for lat in res]
    pipe_hz = n_pipe / (time.perf_counter() - t0)

    tunnel_p50 = statistics.median(h_lats)
    gpu_p50 = statistics.median(seq_gpu)
    wall_p50 = statistics.median(seq_wall)
    print(json.dumps({
        "tunnel_health_rtt_p50_ms": round(tunnel_p50, 1),
        "tunnel_health_rtt_min_ms": round(min(h_lats), 1),
        "gpu_p50_ms": round(gpu_p50, 1),
        "seq_rtt_p50_ms": round(wall_p50, 1),
        "seq_rtt_min_ms": round(min(seq_wall), 1),
        "codec_and_wire_overhead_ms": round(wall_p50 - tunnel_p50 - gpu_p50, 1),
        "pipe_depth": pipe_depth,
        "pipe_hz": round(pipe_hz, 1),
        "pipe_lat_p50_ms": round(statistics.median(all_pipe), 1),
        "up_kb": round(len(payload) / 1024.0, 1),
        "dn_kb": round(statistics.median(dn_bytes) / 1024.0, 1),
    }, indent=2))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp_s = sub.add_parser("server")
    sp_s.add_argument("--host", default="127.0.0.1")
    sp_s.add_argument("--port", type=int, default=18801)
    sp_s.add_argument("--simulate-gpu-ms", type=float, default=18.0)

    sp_b = sub.add_parser("bench")
    sp_b.add_argument("--host", default="127.0.0.1")
    sp_b.add_argument("--port", type=int, default=8801)
    sp_b.add_argument("--pipe-depth", type=int, default=6)
    sp_b.add_argument("--up-kb", type=int, default=43)

    args = ap.parse_args()
    if args.cmd == "server":
        run_server(args.host, args.port, args.simulate_gpu_ms)
    else:
        run_bench(args.host, args.port, args.pipe_depth, args.up_kb)


if __name__ == "__main__":
    main()
