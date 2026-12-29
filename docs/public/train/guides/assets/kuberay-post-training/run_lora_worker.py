"""Per-rank worker script launched by `torchrun` on each Ray GPU worker pod for LoRA/QLoRA."""

from __future__ import annotations

import argparse
import os
from typing import Any


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run training_hub.lora_sft under torchrun DDP.")
    parser.add_argument("--model-path", required=True)
    parser.add_argument("--data-path", required=True)
    parser.add_argument("--ckpt-output-dir", required=True)
    parser.add_argument("--lora-r", type=int, default=16)
    parser.add_argument("--lora-alpha", type=int, default=32)
    parser.add_argument("--lora-dropout", type=float, default=0.05)
    parser.add_argument("--target-modules", default="q_proj,k_proj,v_proj,o_proj")
    parser.add_argument("--load-in-4bit", action="store_true")
    parser.add_argument("--num-epochs", type=int, default=3)
    parser.add_argument("--effective-batch-size", type=int, default=32)
    parser.add_argument("--learning-rate", type=float, default=2e-4)
    parser.add_argument("--max-seq-len", type=int, default=4096)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    from training_hub import lora_sft

    target_modules: str | list[str] = (
        "all-linear"
        if args.target_modules.strip() == "all-linear"
        else [m.strip() for m in args.target_modules.split(",") if m.strip()]
    )

    kwargs: dict[str, Any] = {
        "model_path": args.model_path,
        "data_path": args.data_path,
        "ckpt_output_dir": args.ckpt_output_dir,
        "lora_r": args.lora_r,
        "lora_alpha": args.lora_alpha,
        "lora_dropout": args.lora_dropout,
        "target_modules": target_modules,
        "num_epochs": args.num_epochs,
        "effective_batch_size": args.effective_batch_size,
        "learning_rate": args.learning_rate,
        "max_seq_len": args.max_seq_len,
    }

    if args.load_in_4bit:
        kwargs.update(
            {
                "load_in_4bit": True,
                "bnb_4bit_quant_type": "nf4",
                "bnb_4bit_compute_dtype": "bfloat16",
                "bnb_4bit_use_double_quant": True,
            }
        )
    else:
        kwargs["load_in_4bit"] = False

    if uri := os.environ.get("MLFLOW_TRACKING_URI"):
        kwargs["mlflow_tracking_uri"] = uri
    if exp := os.environ.get("MLFLOW_EXPERIMENT_NAME"):
        kwargs["mlflow_experiment_name"] = exp
    if run := os.environ.get("MLFLOW_RUN_NAME"):
        kwargs["mlflow_run_name"] = run

    result = lora_sft(**kwargs)
    if os.environ.get("RANK", "0") == "0":
        print(f"[lora-worker rank 0] finished: {result!r}", flush=True)


if __name__ == "__main__":
    main()
