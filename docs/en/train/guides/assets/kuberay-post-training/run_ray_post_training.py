"""Unified KubeRay RayJob driver for distributed SFT, OSFT, LoRA/QLoRA, and GRPO.

Runs on the Ray head pod as the RayJob entrypoint:
- `sft` / `osft`: discovers alive GPU worker nodes in the RayCluster, pins one Ray task
  per worker node, and launches `training_hub.sft` / `training_hub.osft` with a shared
  torchrun rendezvous endpoint on worker node 0.
- `lora`: pins one Ray task per GPU worker node and invokes `torchrun` across nodes to
  execute `run_lora_worker.py` (`training_hub.lora_sft`, supporting 16-bit LoRA and
  4-bit QLoRA).
- `grpo`: invokes `training_hub.lora_grpo(..., backend="verl", nnodes=..., n_gpus=...)`
  directly from the head pod; `verl` attaches to the existing RayCluster via
  `RAY_ADDRESS=auto` and schedules vLLM rollout workers and FSDP actor workers across
  all GPU worker pods.

Note: `training_hub` and the `verl` vLLM/FSDP stack require NVIDIA CUDA GPUs.
"""

from __future__ import annotations

import argparse
import importlib
import os
import subprocess
import sys
import time
from typing import Any


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run distributed SFT, OSFT, LoRA/QLoRA, or GRPO on a KubeRay RayJob."
    )
    parser.add_argument(
        "--method",
        required=True,
        choices=("sft", "osft", "lora", "grpo"),
        help="Post-training algorithm to run.",
    )
    parser.add_argument("--model-path", required=True, help="HF model ID or local PVC path.")
    parser.add_argument("--data-path", required=True, help="Input JSONL dataset path on PVC.")
    parser.add_argument("--ckpt-output-dir", required=True, help="Output directory on RWX PVC.")

    # Cluster topology
    parser.add_argument("--nnodes", type=int, default=2, help="Number of Ray GPU worker pods.")
    parser.add_argument(
        "--gpus-per-node", type=int, default=2, help="Number of GPUs per worker pod."
    )
    parser.add_argument("--rdzv-id", default="ray-post-train", help="Torchrun rendezvous ID.")
    parser.add_argument("--rdzv-port", type=int, default=29500, help="Torchrun rendezvous port.")
    parser.add_argument(
        "--node-wait-timeout",
        type=int,
        default=600,
        help="Seconds to wait for GPU worker pods to register with Ray.",
    )

    # Common hyperparameters (SFT / OSFT / LoRA)
    parser.add_argument("--num-epochs", type=int, default=1)
    parser.add_argument("--effective-batch-size", type=int, default=64)
    parser.add_argument("--max-tokens-per-gpu", type=int, default=8192)
    parser.add_argument("--max-seq-len", type=int, default=4096)
    parser.add_argument("--learning-rate", type=float, default=1e-5)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--resumable",
        action="store_true",
        help="Save full optimizer/scheduler state at each epoch for SFT resumption.",
    )

    # OSFT-specific
    parser.add_argument("--unfreeze-rank-ratio", type=float, default=0.25)
    parser.add_argument("--unmask-messages", action="store_true")

    # LoRA / QLoRA-specific (also used for LoRA GRPO when lora-r > 0)
    parser.add_argument("--lora-r", type=int, default=16)
    parser.add_argument("--lora-alpha", type=int, default=32)
    parser.add_argument("--lora-dropout", type=float, default=0.05)
    parser.add_argument(
        "--target-modules",
        default="q_proj,k_proj,v_proj,o_proj",
        help="Comma-separated target modules for LoRA (or 'all-linear').",
    )
    parser.add_argument(
        "--load-in-4bit",
        action="store_true",
        help="Enable 4-bit NF4 base quantization (QLoRA) for --method lora.",
    )

    # GRPO / RLVR-specific (verl backend)
    parser.add_argument("--reward-type", default="math", choices=("math", "tool_call", "custom"))
    parser.add_argument(
        "--reward-module",
        default="",
        help="Importable Python module containing the custom reward function (e.g. reward).",
    )
    parser.add_argument(
        "--reward-fn-name",
        default="compute_score",
        help="Function name inside --reward-module.",
    )
    parser.add_argument("--data-source", default="custom-rlvr")
    parser.add_argument("--n-train", type=int, default=256)
    parser.add_argument("--n-val", type=int, default=64)
    parser.add_argument("--num-iterations", type=int, default=3)
    parser.add_argument("--prompt-batch-size", type=int, default=8)
    parser.add_argument("--group-size", type=int, default=4)
    parser.add_argument("--max-tokens", type=int, default=256)
    parser.add_argument("--gpu-memory-utilization", type=float, default=0.35)
    parser.add_argument("--param-offload", action="store_true")

    return parser.parse_args()


def _mlflow_kwargs() -> dict[str, str]:
    kwargs: dict[str, str] = {}
    if uri := os.environ.get("MLFLOW_TRACKING_URI"):
        kwargs["mlflow_tracking_uri"] = uri
    if exp := os.environ.get("MLFLOW_EXPERIMENT_NAME"):
        kwargs["mlflow_experiment_name"] = exp
    if run := os.environ.get("MLFLOW_RUN_NAME"):
        kwargs["mlflow_run_name"] = run
    return kwargs


def wait_for_gpu_nodes(
    expected_nodes: int, gpus_per_node: int, timeout_s: int
) -> list[tuple[str, str]]:
    """Return [(node_id, node_ip), ...] for `expected_nodes` alive Ray GPU workers."""
    import ray

    deadline = time.monotonic() + timeout_s
    while True:
        eligible = [
            (n["NodeID"], n["NodeManagerAddress"])
            for n in ray.nodes()
            if n.get("Alive") and n.get("Resources", {}).get("GPU", 0) >= gpus_per_node
        ]
        if len(eligible) >= expected_nodes:
            eligible.sort(key=lambda item: (item[1], item[0]))
            return eligible[:expected_nodes]
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout_s}s waiting for {expected_nodes} Ray worker "
                f"nodes with >= {gpus_per_node} GPUs (found {len(eligible)})."
            )
        print(
            f"[ray-driver] waiting for GPU workers: {len(eligible)}/{expected_nodes} ready",
            flush=True,
        )
        time.sleep(5)


def run_sft_or_osft(args: argparse.Namespace) -> None:
    import ray
    from ray.util.scheduling_strategies import NodeAffinitySchedulingStrategy

    ray.init(address="auto")
    try:
        nodes = wait_for_gpu_nodes(args.nnodes, args.gpus_per_node, args.node_wait_timeout)
        master_ip = nodes[0][1]
        rdzv_endpoint = f"{master_ip}:{args.rdzv_port}"
        print(
            f"[ray-driver] launching {args.method.upper()} on {args.nnodes} nodes x "
            f"{args.gpus_per_node} GPUs (rdzv_endpoint={rdzv_endpoint})",
            flush=True,
        )

        mlflow_cfg = _mlflow_kwargs()

        @ray.remote(num_gpus=args.gpus_per_node)
        def _worker(node_rank: int, cfg: dict[str, Any]) -> Any:
            from training_hub import osft, sft

            common = {
                "model_path": cfg["model_path"],
                "data_path": cfg["data_path"],
                "ckpt_output_dir": cfg["ckpt_output_dir"],
                "effective_batch_size": cfg["effective_batch_size"],
                "max_tokens_per_gpu": cfg["max_tokens_per_gpu"],
                "max_seq_len": cfg["max_seq_len"],
                "learning_rate": cfg["learning_rate"],
                "num_epochs": cfg["num_epochs"],
                "seed": cfg["seed"],
                # Node-local RAM disk avoids multi-node tokenization races on the RWX PVC.
                "data_output_dir": f"/dev/shm/{cfg['method']}_data_{cfg['rdzv_id']}",
                "checkpoint_at_epoch": True,
                "nproc_per_node": cfg["gpus_per_node"],
                "nnodes": cfg["nnodes"],
                "node_rank": node_rank,
                "rdzv_id": cfg["rdzv_id"],
                "rdzv_endpoint": cfg["rdzv_endpoint"],
                **cfg["mlflow"],
            }
            if cfg["method"] == "sft":
                if cfg["resumable"]:
                    common["accelerate_full_state_at_epoch"] = True
                return sft(**common)

            return osft(
                unfreeze_rank_ratio=cfg["unfreeze_rank_ratio"],
                unmask_messages=cfg["unmask_messages"],
                save_final_checkpoint=True,
                **common,
            )

        cfg = {
            "method": args.method,
            "model_path": args.model_path,
            "data_path": args.data_path,
            "ckpt_output_dir": args.ckpt_output_dir,
            "effective_batch_size": args.effective_batch_size,
            "max_tokens_per_gpu": args.max_tokens_per_gpu,
            "max_seq_len": args.max_seq_len,
            "learning_rate": args.learning_rate,
            "num_epochs": args.num_epochs,
            "seed": args.seed,
            "resumable": args.resumable,
            "unfreeze_rank_ratio": args.unfreeze_rank_ratio,
            "unmask_messages": args.unmask_messages,
            "gpus_per_node": args.gpus_per_node,
            "nnodes": args.nnodes,
            "rdzv_id": args.rdzv_id,
            "rdzv_endpoint": rdzv_endpoint,
            "mlflow": mlflow_cfg,
        }

        refs = [
            _worker.options(
                scheduling_strategy=NodeAffinitySchedulingStrategy(
                    node_id=node_id, soft=False
                )
            ).remote(rank, cfg)
            for rank, (node_id, _ip) in enumerate(nodes)
        ]
        results = ray.get(refs)
        print(f"[ray-driver] {args.method.upper()} completed: {results}", flush=True)
    finally:
        ray.shutdown()


def run_lora(args: argparse.Namespace) -> None:
    import ray
    from ray.util.scheduling_strategies import NodeAffinitySchedulingStrategy

    ray.init(address="auto")
    try:
        nodes = wait_for_gpu_nodes(args.nnodes, args.gpus_per_node, args.node_wait_timeout)
        master_ip = nodes[0][1]
        rdzv_endpoint = f"{master_ip}:{args.rdzv_port}"
        print(
            f"[ray-driver] launching LoRA ({'4-bit QLoRA' if args.load_in_4bit else '16-bit'}) "
            f"on {args.nnodes} nodes x {args.gpus_per_node} GPUs (rdzv_endpoint={rdzv_endpoint})",
            flush=True,
        )

        worker_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "run_lora_worker.py")

        @ray.remote(num_gpus=args.gpus_per_node)
        def _lora_node(node_rank: int, cfg: dict[str, Any]) -> None:
            cmd = [
                sys.executable,
                "-m",
                "torch.distributed.run",
                f"--nproc_per_node={cfg['gpus_per_node']}",
                f"--nnodes={cfg['nnodes']}",
                f"--node_rank={node_rank}",
                "--rdzv_backend=c10d",
                f"--rdzv_id={cfg['rdzv_id']}",
                f"--rdzv_endpoint={cfg['rdzv_endpoint']}",
                cfg["worker_script"],
                "--model-path",
                cfg["model_path"],
                "--data-path",
                cfg["data_path"],
                "--ckpt-output-dir",
                cfg["ckpt_output_dir"],
                "--lora-r",
                str(cfg["lora_r"]),
                "--lora-alpha",
                str(cfg["lora_alpha"]),
                "--lora-dropout",
                str(cfg["lora_dropout"]),
                "--target-modules",
                cfg["target_modules"],
                "--num-epochs",
                str(cfg["num_epochs"]),
                "--effective-batch-size",
                str(cfg["effective_batch_size"]),
                "--learning-rate",
                str(cfg["learning_rate"]),
                "--max-seq-len",
                str(cfg["max_seq_len"]),
            ]
            if cfg["load_in_4bit"]:
                cmd.append("--load-in-4bit")
            subprocess.run(cmd, check=True)

        cfg = {
            "worker_script": worker_script,
            "model_path": args.model_path,
            "data_path": args.data_path,
            "ckpt_output_dir": args.ckpt_output_dir,
            "lora_r": args.lora_r,
            "lora_alpha": args.lora_alpha,
            "lora_dropout": args.lora_dropout,
            "target_modules": args.target_modules,
            "load_in_4bit": args.load_in_4bit,
            "num_epochs": args.num_epochs,
            "effective_batch_size": args.effective_batch_size,
            "learning_rate": args.learning_rate,
            "max_seq_len": args.max_seq_len,
            "gpus_per_node": args.gpus_per_node,
            "nnodes": args.nnodes,
            "rdzv_id": args.rdzv_id,
            "rdzv_endpoint": rdzv_endpoint,
        }

        refs = [
            _lora_node.options(
                scheduling_strategy=NodeAffinitySchedulingStrategy(
                    node_id=node_id, soft=False
                )
            ).remote(rank, cfg)
            for rank, (node_id, _ip) in enumerate(nodes)
        ]
        ray.get(refs)
        print("[ray-driver] LoRA training completed.", flush=True)
    finally:
        ray.shutdown()


def run_grpo(args: argparse.Namespace) -> None:
    import ray
    from training_hub import lora_grpo

    # Confirm all GPU worker pods have joined before starting verl.
    os.environ.setdefault("RAY_ADDRESS", "auto")
    ray.init(address="auto")
    try:
        wait_for_gpu_nodes(args.nnodes, args.gpus_per_node, args.node_wait_timeout)
    finally:
        ray.shutdown()

    world_size = args.nnodes * args.gpus_per_node
    if (args.prompt_batch_size * args.group_size) % (args.gpus_per_node * 4) != 0:
        raise ValueError(
            "prompt_batch_size * group_size must be divisible by gpus_per_node * 4 "
            f"(got {args.prompt_batch_size} * {args.group_size} vs {args.gpus_per_node * 4})."
        )
    if args.prompt_batch_size % world_size != 0:
        raise ValueError(
            "prompt_batch_size should be divisible by nnodes * gpus_per_node "
            f"(got {args.prompt_batch_size} vs {world_size})."
        )

    grpo_kwargs: dict[str, Any] = {
        "model_path": args.model_path,
        "data_path": args.data_path,
        "ckpt_output_dir": args.ckpt_output_dir,
        "backend": "verl",
        "reward_type": args.reward_type,
        "n_train": args.n_train,
        "n_val": args.n_val,
        "num_iterations": args.num_iterations,
        "prompt_batch_size": args.prompt_batch_size,
        "group_size": args.group_size,
        "max_tokens": args.max_tokens,
        "learning_rate": args.learning_rate,
        "lora_r": args.lora_r,
        "lora_alpha": args.lora_alpha,
        "n_gpus": args.gpus_per_node,
        "nnodes": args.nnodes,
        "gpu_memory_utilization": args.gpu_memory_utilization,
        "param_offload": args.param_offload,
        **_mlflow_kwargs(),
    }

    if args.reward_type == "custom":
        if not args.reward_module:
            raise ValueError("--reward-module is required when --reward-type=custom.")
        mod = importlib.import_module(args.reward_module)
        grpo_kwargs["reward_fn"] = getattr(mod, args.reward_fn_name)
        grpo_kwargs["data_source"] = args.data_source

    print(
        f"[ray-driver] launching GRPO (verl) on {args.nnodes} nodes x "
        f"{args.gpus_per_node} GPUs (lora_r={args.lora_r}, reward_type={args.reward_type})",
        flush=True,
    )
    result = lora_grpo(**grpo_kwargs)
    print(f"[ray-driver] GRPO completed: {result}", flush=True)


def main() -> None:
    args = parse_args()
    if args.method in ("sft", "osft"):
        run_sft_or_osft(args)
    elif args.method == "lora":
        run_lora(args)
    elif args.method == "grpo":
        run_grpo(args)


if __name__ == "__main__":
    main()
