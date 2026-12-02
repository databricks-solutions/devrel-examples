---
name: databricks-air-realtime-gpu
description: Turn a Databricks AI Runtime (AIR) serverless GPU (such as NVIDIA RTX PRO 6000 Blackwell `GPU_1xRTX6000` or `GPU_1xH100`) into a low-latency, real-time inference endpoint for robotics, physical AI, and edge vision streams. Covers provisioning (`--environment-version=6`), cross-region placement checks, loopback port selection, lean depth/tensor wire codecs, lock-split pipelining, and direct STUN-signaled QUIC/UDP hole-punching to bypass the SSH WebSocket relay.
---

# Real-Time Edge Inference on Databricks AI Runtime (AIR)

Use this recipe when connecting a local edge device, multi-camera rig, robotics stack, or interactive 3D viewer to a serverless GPU on **Databricks AI Runtime (AIR)** under a tight end-to-end latency (TTL) budget.

Numbers below are indicative measurements from a California edge machine streaming 3-view `392×224` frames to an AIR `GPU_1xRTX6000` container. Treat them as starting points and orders of magnitude, not guarantees.

---

## Architecture: keep heavy pixels local, split the GPU lock, bypass the SSH hairpin

```
Edge device (cameras + local RGB)
  │  1. Resize + JPEG encode (~43 KB up)
  │  2. Keep PIPE_DEPTH=4..6 requests in flight (keep-alive, TCP_NODELAY)
  ▼
Local HTTP->QUIC proxy (127.0.0.1:8801)
  │  STUN + Birthday-Paradox UDP hole-punch signaled once over `databricks ssh`
  │  Direct P2P QUIC (TLS 1.3), 1 stream per request (zero head-of-line blocking)
  ▼
Databricks AIR GPU container (127.0.0.1:18801)
  ├─ CPU JPEG decode          (OUTSIDE gpu_lock)
  ├─ Compiled FP8 + CUDAGraph (INSIDE  gpu_lock, ~18-21 ms on RTX PRO 6000)
  └─ uint16 zigzag-delta zlib (OUTSIDE gpu_lock, ~37 KB down vs ~570 KB raw)
  │
  ▼
Edge device unprojects uint16 depth with local RGB + surface normals (<1.5 ms)
```

Why this shape:
- **At ~20 ms GPU time, the wire dominates.** Sending raw float16 point clouds + RGB over WAN (~570 KB/frame) wastes 15× the bandwidth. Keeping RGB local and shipping delta-compressed `uint16` depth shrinks return payloads to ~37 KB.
- **Holding `gpu_lock` during CPU decode/zlib kills pipelining.** Only the CUDA forward pass and tiny GPU→CPU copy should hold the lock.
- **`databricks ssh` routes through the workspace control plane over WebSockets.** When AIR fulfills GPU capacity cross-region (e.g. a `us-west-2` workspace landing on a `us-east-1` GPU), SSH traffic hairpins through the control-plane region (~25–30 ms extra RTT plus TCP-over-TCP serialization). Punching a direct P2P QUIC/UDP socket drops tunnel RTT to the physical speed-of-light floor and eliminates head-of-line blocking across concurrent frames.

---

## 1. Prerequisites & Workspace Check

- **Databricks CLI >= `v1.23.0`** (tested on `v1.29.0`) is required for `databricks ssh connect` and `GPU_1xRTX6000`.
- Verify available serverless GPU accelerators before submitting:
  ```bash
  databricks api get /api/2.0/ai-compute-manager/compute-options -p <profile>
  ```
  Look for `GPU_1xRTX6000` (NVIDIA RTX PRO 6000 Blackwell Server Edition, 96 GB, `sm_120`), `GPU_1xH100`, or `GPU_1xA10`.

---

## 2. Provision the Serverless GPU Session

> **Gotcha — always pass `--environment-version=6` for `GPU_1xRTX6000`:** `databricks ssh connect --accelerator=...` defaults to `--environment-version=4`. Blackwell (`sm_120`) targets Environment v6 (CUDA 13 driver stack); leaving default v4 can stall indefinitely in `PENDING: Waiting for cluster`.

```bash
databricks ssh connect \
  -p <profile> \
  --name=air-rt-gpu \
  --accelerator=GPU_1xRTX6000 \
  --environment-version=6 \
  --keep-detached-processes \
  --auto-approve
```

Once connected, immediately inspect **both** the GPU and **which cloud region** AIR placed the container in:

```bash
nvidia-smi
echo "ZONE=$ZONE"
echo "LOCATION=$LOCATION"
curl -sS https://api.ipify.org; echo
```

- **Cross-region placement is documented and expected.** When local capacity is constrained, Databricks AIR automatically provisions GPUs in another region within your geography (for example, a `us-west-2` workspace landing in `us-east-1a`). Checking `LOCATION` up front prevents you from chasing "slow GPU" ghosts when the baseline is a 70 ms coast-to-coast WAN RTT.
- **Environment v6 Standard omits PyTorch by default.** Install your exact CUDA build quickly with `uv` (preinstalled at `/usr/local/bin/uv`):
  ```bash
  uv pip install --python $(which python3) torch torchvision --index-url https://download.pytorch.org/whl/cu128
  uv pip install --python $(which python3) aioquic opencv-python-headless
  ```
- **Use `/tmp` for caches and scratch** (`/workspace` may not exist or be writable; `/tmp` typically backs onto fast local NVMe). Set `TORCHINDUCTOR_CACHE_DIR=/tmp/inductor_cache` so restarts re-warm CUDA Graphs in ~25–50 s instead of ~140 s.

---

## 3. Bind an Open Loopback Port

> **Gotcha — loopback port filtering:** Inside Databricks Serverless containers, some loopback ports (including `8801` and high ranges like `45000`) return `Connection refused` even while a socket is actively `LISTEN`ing on `127.0.0.1`.

Always verify loopback connectivity before wiring up tunnels, and prefer known-open ports like **`18801`**, **`8000`**, or **`8888`**:

```bash
python3 -c "
import socket
for port in (18801, 8000, 8888):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(('127.0.0.1', port)); s.listen(5)
    c = socket.socket(); c.settimeout(1.0)
    c.connect(('127.0.0.1', port)); print(port, 'OK')
    c.close(); s.close()
"
```

---

## 4. Wire Up the Direct P2P QUIC Tunnel (Optional, Recommended for Interactive TTL)

1. Extract the active `ProxyCommand` from your running `databricks ssh connect` process (e.g. `ps aux | grep "databricks ssh connect --proxy"`) into a small SSH config file (`/tmp/air_ssh_config`) so `ssh`/`scp` can reuse the session cleanly:
   ```text
   Host air-rt-gpu
       User <spark-user-from-ps>
       IdentityFile ~/.databricks/ssh-tunnel-keys/air-rt-gpu
       IdentitiesOnly yes
       StrictHostKeyChecking yes
       UserKnownHostsFile ~/.databricks/ssh-tunnel-known-hosts/air-rt-gpu
       ConnectTimeout 360
       ServerAliveInterval 30
       ProxyCommand "/opt/homebrew/bin/databricks" ssh connect --proxy ...
   ```
2. Upload `pipeline_skeleton/quic_p2p_tunnel.py` and start it locally:
   ```bash
   scp -F /tmp/air_ssh_config pipeline_skeleton/quic_p2p_tunnel.py air-rt-gpu:/tmp/quic_p2p_tunnel.py
   python3 pipeline_skeleton/quic_p2p_tunnel.py client \
     --ssh-config /tmp/air_ssh_config \
     --ssh-host air-rt-gpu \
     --remote-script /tmp/quic_p2p_tunnel.py \
     --remote-port 18801 \
     --local-port 8801
   ```
3. **Why Birthday-Paradox punching is built in:** AWS NAT Gateways in AIR use **Symmetric NAT** (random external port per destination), while most home/office routers use **Port-Restricted Cone NAT**. Opening 1,200 pinholes on the local Cone NAT and spraying 256 UDP sockets from the AIR container collides on round 1 with ~98.3% probability (`1 - exp(-1200 * 256 / 64512)`), then hands the winning socket straight to `aioquic` with an ephemeral ECDSA P-256 TLS 1.3 certificate exchanged over SSH.

---

## 5. Always Decompose Latency Into 4 Buckets

Run `pipeline_skeleton/rt_pipeline_template.py bench` (or your app's benchmark) and separate:

1. **Physical WAN floor:** direct TCP/UDP RTT from edge to the container's `LOCATION` region.
2. **Tunnel floor:** empty `GET /health` RTT through the tunnel (over direct QUIC, should sit within ~1–2 ms of bucket 1).
3. **Pure GPU time:** `torch.cuda.synchronize()` around the compiled/CUDAGraph forward pass.
4. **Codec + transfer overhead:** `seq_rtt_p50 - tunnel_floor - gpu_p50`.

If bucket 2 >> bucket 1, fix transport (QUIC P2P / in-region workspace). If bucket 4 >> 25 ms, shrink the return payload (`depth_codec.py`), move JPEG/zlib outside `gpu_lock`, or pipeline (`PIPE_DEPTH=6`).

---

## 6. Teardown & Cost Hygiene

Always cancel the underlying serverless SSH job when finished (`--shutdown-delay` defaults to 10m after disconnect, and `--keep-detached-processes` keeps it alive up to `--server-timeout`):

```bash
databricks jobs cancel-run -p <profile> <run_id>
```

---

## Known Failure Modes

- **Stuck in `PENDING: Waiting for cluster` for >10 min:** check `--environment-version=6` for Blackwell (`GPU_1xRTX6000`), and verify you are targeting a workspace/profile where serverless GPU capacity is active.
- **`Connection refused` on remote `127.0.0.1:8801` even though `ss -tlnp` shows LISTEN:** Databricks Serverless loopback port filter — move the server to `18801` or `8000`.
- **QUIC hole-punch times out:** run a 2-STUN check (`stun.l.google.com:19302` vs `stun.cloudflare.com:3478`) on your local machine. If your local network is also Symmetric NAT (or blocks outbound UDP), fall back to `ssh -L 8801:127.0.0.1:18801` or a relay.
- **Unreferenced `asyncio.create_task` GC warning on Python 3.12:** always hold strong references to per-stream RPC tasks in a `set` with a `discard` done-callback (already handled in `quic_p2p_tunnel.py`).
