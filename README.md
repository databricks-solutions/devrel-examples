# DevRel Examples

This repository contains examples from the Developer Relations team @ Databricks

## Repository Structure

- **[`notebooks/`](notebooks/)** — Example notebooks covering Foundation Model APIs, Vector Search, AI Playground, MLflow, and more. See the [notebook catalog](notebooks/README.md) for details.
- **[`demos/`](demos/)** — Self-contained demo projects:
  - [Arxiv Paper Analysis](demos/arxiv)
  - [Bee Pollinator Health Analysis](demos/bee-pollinator)
  - [Spatial Reconstruction from Any Video](demos/spatial-recon-any-video) — video to camera poses, point cloud and Gaussian splat on serverless GPU
  - [Real-Time Edge Inference on Databricks AIR](demos/air-realtime-edge-gpu) — low-latency GPU streaming, depth compression, and direct QUIC P2P tunneling on serverless RTX PRO 6000
  - [Quadcopter Flight Telemetry](demos/quadcopter-flight-telemetry) — real drone flights as Delta tables, with a Genie space that answers questions from the raw telemetry
  - [2026 H2 Conference Demos](demos/2026%20H2%20conference%20demos) — Omnigent and Unity AI Gateway

## How to use

To use notebooks in the `./notebooks` directory of this repo, import them into Databricks. You can also create a [Databricks Github Folder](https://docs.databricks.com/en/repos/index.html) to clone the entire repository into your Databricks workspace in one step.

## How to get help

Databricks support doesn't cover this content. For questions or bugs, please open a github issue and the team will help on a best effort basis.
