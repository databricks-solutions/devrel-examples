# Real-Time Edge Inference on Databricks AI Runtime (AIR)

Stream live multi-camera frames from a robotics or physical-AI edge device to a serverless GPU on **Databricks AI Runtime (AIR)** — including the **NVIDIA RTX PRO 6000 Blackwell (`GPU_1xRTX6000`)** — and get metric 3D geometry back at 40+ FPS.

The underlying thesis: a large fraction of sensor and onboard-compute limitations in physical AI ("this edge device needs LiDAR or a heavier onboard GPU") can be solved or augmented by cloud foundation models, **as long as end-to-end latency (TTL) stays tight enough**. Once compiled Blackwell inference runs in ~18–21 ms (~50 Hz), the GPU is no longer the bottleneck — wire payloads, server lock contention, and tunnel hops are.

The example has two parts:

- **[`SKILL.md`](SKILL.md)**: the recipe. Step-by-step instructions for provisioning `GPU_1xRTX6000` interactively on Databricks AIR, detecting cross-region placement, picking open loopback ports, shrinking wire payloads, lock-splitting the inference server, and punching a direct P2P QUIC/UDP tunnel to drop control-plane WebSocket hairpin latency. Written so that a person or an AI coding agent can follow it.
- **[`pipeline_skeleton/`](pipeline_skeleton/)**: three minimal, generic, model-agnostic scripts implementing the core transport and pipelining patterns (`depth_codec.py`, `rt_pipeline_template.py`, `quic_p2p_tunnel.py`).

## Who it's for

Developers and robotics / physical-AI teams experimenting with offloading real-time perception (multi-view depth, 3D reconstruction, segmentation, tracking) from lightweight edge hardware to serverless GPUs on Databricks AIR instead of provisioning dedicated GPU boxes.

## Prerequisites

- A Databricks workspace with **serverless GPU compute (AI Runtime)** enabled (`GPU_1xRTX6000`, `GPU_1xH100`, or `GPU_1xA10`)
- **Databricks CLI >= `v1.23.0`** (tested on `v1.29.0`) authenticated with a profile in `~/.databrickscfg`
- Python 3.10+ locally (with `numpy`, plus `aioquic` and `cryptography` if using `quic_p2p_tunnel.py`)
- Outbound UDP from your edge machine and the AIR container if using the direct P2P QUIC tunnel (falls back cleanly to standard `ssh -L` port forwarding otherwise)

## Folder contents

| Path | What it is |
|---|---|
| `SKILL.md` | Full recipe, CLI flags, gotchas, 4-bucket latency breakdown, and failure modes |
| `pipeline_skeleton/depth_codec.py` | Keep RGB local; quantize metric depth to `uint16`, zigzag-delta + byte-plane split + zlib (~15× smaller than raw point clouds), and unproject locally |
| `pipeline_skeleton/rt_pipeline_template.py` | Lock-split GPU server template (CPU decode/compress outside `gpu_lock`) + pipelined `PIPE_DEPTH=6` keep-alive client & latency benchmarker |
| `pipeline_skeleton/quic_p2p_tunnel.py` | Zero-account STUN + Birthday-Paradox QUIC (TLS 1.3) hole-puncher signaled once over `databricks ssh connect`, drop-in replacement for `ssh -L` |

## Quickstart

### 1. Local loopback smoke test (no GPU needed)

```bash
cd demos/air-realtime-edge-gpu/pipeline_skeleton
python3 rt_pipeline_template.py server --port 18801 --simulate-gpu-ms 18 &
python3 rt_pipeline_template.py bench --host 127.0.0.1 --port 18801 --pipe-depth 6
```

### 2. Run on a Databricks AIR RTX PRO 6000

1. Verify `GPU_1xRTX6000` is listed in your workspace:

   ```bash
   databricks api get /api/2.0/ai-compute-manager/compute-options -p <profile>
   ```

2. Open an interactive serverless GPU session (**pass `--environment-version=6` for Blackwell**):

   ```bash
   databricks ssh connect \
     -p <profile> \
     --name=air-rt-gpu \
     --accelerator=GPU_1xRTX6000 \
     --environment-version=6 \
     --keep-detached-processes \
     --auto-approve
   ```

3. Inside the remote session, check GPU + region (`LOCATION` / `ZONE`), install deps (`uv pip install aioquic numpy`), and start your server on an open loopback port such as **`18801`** (avoid `8801`, which is filtered inside serverless containers):

   ```bash
   python3 /tmp/rt_pipeline_template.py server --port 18801
   ```

4. Locally, either forward over stock SSH (`ssh -L 8801:127.0.0.1:18801 ...`) or launch the direct QUIC P2P tunnel (see `SKILL.md` §4 for generating the SSH config):

   ```bash
   python3 pipeline_skeleton/quic_p2p_tunnel.py client \
     --ssh-config /tmp/air_ssh_config \
     --ssh-host air-rt-gpu \
     --remote-script /tmp/quic_p2p_tunnel.py \
     --remote-port 18801 \
     --local-port 8801
   ```

5. Benchmark the live link:

   ```bash
   python3 pipeline_skeleton/rt_pipeline_template.py bench --host 127.0.0.1 --port 8801 --pipe-depth 6
   ```

6. Cancel the serverless SSH job when finished so the GPU does not stay allocated:

   ```bash
   databricks jobs cancel-run -p <profile> <run_id>
   ```

## Using `SKILL.md` with an AI coding agent

`SKILL.md` includes standard skill front matter (`name`, `description`), so it works directly as an agent skill:

- **Claude Code / Antigravity / Codex**: copy `demos/air-realtime-edge-gpu/` into your project's skills directory (e.g. `.claude/skills/databricks-air-realtime-gpu/` or `~/.claude/skills/`).
- **Other agents**: attach `SKILL.md` as instructions or context.

Then ask, for example: *"Spin up a `GPU_1xRTX6000` on Databricks AIR, deploy my PyTorch inference server behind `quic_p2p_tunnel.py`, and run the 4-bucket latency breakdown."*

## Indicative latency numbers

Measured from a California edge client to a **Databricks AIR `GPU_1xRTX6000` (Blackwell, `sm_120`, `torch 2.11.0+cu128`, FP8 + CUDA Graphs)** running a 3-view 3D foundation model (`392×224`). The workspace control plane was in AWS `us-west-2` (Oregon), and AIR automatically routed GPU capacity cross-region to AWS `us-east-1` (Virginia):

| Transport | Empty `/health` RTT (p50) | GPU forward pass (p50) | Single-frame RTT (p50) | Pipelined throughput (`PIPE_DEPTH=6`) |
|---|---:|---:|---:|---:|
| Stock `databricks ssh` WebSocket tunnel | `96.5 ms` | `18.3–20.9 ms` | `151–157 ms` | `24–33 FPS` |
| **Direct QUIC/UDP P2P (`quic_p2p_tunnel.py`)** | **`68.3 ms`** | **`18.3–20.8 ms`** | **`128–129 ms`** | **`40–42 FPS`** |

- **Wire payload (`depth_codec.py`):** `571 KB` raw float16 point cloud → `37 KB` compressed `uint16` depth (`~15×` smaller, `0.125 mm` quantization step, `<1.5 ms` local unprojection).
- **Physical floor:** direct CA ↔ AWS `us-east-1` TCP/UDP RTT is `~68–74 ms`; when `GPU_1xRTX6000` allocates in-region (`us-west-2`), empty RTT drops toward `~37–40 ms` and single-frame TTL toward `~75–85 ms`.

Numbers are indicative single-session measurements; your latency will vary with workspace region, cross-region placement, ISP routing, NAT topology, and model size.

## Limitations

- **Direct UDP hole-punching (`quic_p2p_tunnel.py`)** handles Cone ↔ Cone and Port-Restricted Cone ↔ AWS Symmetric NAT via Birthday-Paradox spray, but will not punch through **Symmetric ↔ Symmetric NAT** or networks that block outbound UDP entirely (corporate firewalls). In those environments, fall back to `ssh -L` or a managed relay.
- **Cross-region placement** is controlled by Databricks AIR capacity scheduling and cannot be pinned per SSH session without a regional GPU pool.
- **Interactive SSH sessions are for prototyping and live demos**, not production multi-tenant serving. For production endpoints with autoscaling and governance, use Databricks Model Serving.
- `rt_pipeline_template.py` ships a synthetic GPU stub (`_gpu_forward`) so it runs without downloading third-party model weights; drop your own compiled PyTorch model into `_gpu_forward`.

## Third-party tools and licences

- [aioquic](https://github.com/aiortc/aioquic) ([BSD-3-Clause](https://github.com/aiortc/aioquic/blob/main/LICENSE))
- [cryptography](https://github.com/pyca/cryptography) ([Apache-2.0 / BSD-3-Clause](https://github.com/pyca/cryptography/blob/main/LICENSE))
- [NumPy](https://numpy.org/) ([BSD-3-Clause](https://numpy.org/doc/stable/license.html))

## How to get help

Databricks support doesn't cover this content. For questions or bugs, please open a GitHub issue and the team will help on a best effort basis.
