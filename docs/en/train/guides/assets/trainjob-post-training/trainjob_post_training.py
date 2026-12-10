"""Minimal TrainingHub TrainJob entrypoint used by the post-training notebooks.

This file is mounted from a ConfigMap by submit_trainjob.py. The base model and
JSONL data must already be on the shared PVC at the paths supplied by env vars.
A local/cpu mode only validates paths and prints the selected runtime; it does
not pretend to run accelerator-only training on CPU.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


algorithm = required("TRAINING_ALGORITHM")
mode = os.environ.get("TRAINING_MODE", "gpu")
model_path = Path(required("MODEL_PATH"))
data_path = Path(required("DATA_PATH"))
output_path = Path(required("OUTPUT_PATH"))

if not model_path.exists():
    raise FileNotFoundError(f"MODEL_PATH does not exist on the mounted PVC: {model_path}")
if not data_path.is_file():
    raise FileNotFoundError(f"DATA_PATH does not exist on the mounted PVC: {data_path}")

print(json.dumps({
    "algorithm": algorithm,
    "mode": mode,
    "model_path": str(model_path),
    "data_path": str(data_path),
    "output_path": str(output_path),
    "runtime": os.environ.get("TRAINING_BACKEND", ""),
}, sort_keys=True), flush=True)

if mode == "cpu":
    output_path.mkdir(parents=True, exist_ok=True)
    (output_path / "cpu-validation.json").write_text(
        json.dumps({"algorithm": algorithm, "status": "inputs-validated"}) + "\n",
        encoding="utf-8",
    )
    print("CPU mode validated the TrainJob inputs; no accelerator training was run.", flush=True)
    raise SystemExit(0)

if mode not in {"gpu", "npu"}:
    raise ValueError("TRAINING_MODE must be cpu, gpu, or npu")

if mode == "npu" and algorithm == "osft":
    raise RuntimeError(
        "OSFT has no validated Ascend NPU TrainingRuntime in this documentation. "
        "Use TRAINING_MODE=gpu with TrainingHub, or a separately validated custom MindSpeed implementation."
    )
if mode == "npu" and algorithm == "qlora":
    # Plain LoRA through LLaMA-Factory is the NPU equivalent.
    algorithm = "lora"
if mode == "npu" and algorithm == "cpt":
    raise RuntimeError(
        "Use the dedicated MindSpeed-LLM Ascend pretraining notebook for CPT. "
        "This generic TrainJob helper does not implement the Megatron/MCore conversion pipeline."
    )

if mode == "npu" or algorithm == "dpo":
    # LLaMA-Factory is the documented non-TrainingHub path for DPO and NPU
    # SFT/LoRA. It reads a local dataset_info.json beside the JSONL file.
    import subprocess

    config_dir = data_path.parent
    dataset_name = "trainjob_dataset"
    info_path = config_dir / "dataset_info.json"
    if algorithm == "dpo":
        columns = {"prompt": "prompt", "query": "query", "chosen": "chosen", "rejected": "rejected"}
        formatting = "alpaca"
        extra = {"stage": "dpo", "pref_beta": 0.1, "pref_loss": "sigmoid"}
    else:
        columns = {"messages": "messages"}
        formatting = "sharegpt"
        extra = {"stage": "sft"}
    info_path.write_text(json.dumps({dataset_name: {"file_name": data_path.name, "formatting": formatting, "ranking": algorithm == "dpo", "columns": columns}}) + "\n", encoding="utf-8")
    config_path = output_path.parent / f"{algorithm}-trainjob.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"model_name_or_path: {json.dumps(str(model_path))}",
        f"dataset: {dataset_name}", f"dataset_dir: {json.dumps(str(config_dir))}",
        "template: qwen", "do_train: true", "finetuning_type: lora",
        f"lora_rank: {os.environ.get('LORA_R', '16')}", f"lora_alpha: {os.environ.get('LORA_ALPHA', '32')}",
        f"output_dir: {json.dumps(str(output_path))}", "overwrite_output_dir: false",
        f"num_train_epochs: {os.environ.get('NUM_EPOCHS', '1')}",
        f"learning_rate: {os.environ.get('LEARNING_RATE', '1e-5')}",
        f"cutoff_len: {os.environ.get('MODEL_MAX_LENGTH', '1024')}",
        "per_device_train_batch_size: 1", "gradient_accumulation_steps: 1", "logging_steps: 1",
        "save_steps: 100", "report_to: none", *[f"{key}: {json.dumps(value) if isinstance(value, str) else str(value).lower() if isinstance(value, bool) else value}" for key, value in extra.items()],
    ]
    config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    cli = os.environ.get("LLAMAFACTORY_CLI", "llamafactory-cli")
    subprocess.run([cli, "train", str(config_path)], check=True)
    raise SystemExit(0)

from training_hub import lora_sft, osft, sft  # noqa: E402

common = {
    "model_path": str(model_path),
    "data_path": str(data_path),
    "ckpt_output_dir": str(output_path),
    "num_epochs": int(os.environ.get("NUM_EPOCHS", "1")),
    "learning_rate": float(os.environ.get("LEARNING_RATE", "1e-5")),
    "max_seq_len": int(os.environ.get("MODEL_MAX_LENGTH", "1024")),
    "effective_batch_size": int(os.environ.get("EFFECTIVE_BATCH_SIZE", "1")),
    "max_tokens_per_gpu": int(os.environ.get("MAX_TOKENS_PER_GPU", "4096")),
    "nproc_per_node": os.environ.get("NPROC_PER_NODE", "1"),
    "checkpoint_at_epoch": True,
}

if algorithm == "sft":
    result = sft(**common)
elif algorithm == "osft":
    result = osft(
        unfreeze_rank_ratio=float(os.environ.get("UNFREEZE_RANK_RATIO", "0.25")),
        save_final_checkpoint=True,
        **common,
    )
elif algorithm in {"lora", "qlora"}:
    result = lora_sft(
        lora_r=int(os.environ.get("LORA_R", "16")),
        lora_alpha=int(os.environ.get("LORA_ALPHA", "32")),
        load_in_4bit=algorithm == "qlora",
        **common,
    )
elif algorithm == "cpt":
    result = sft(
        is_pretraining=True,
        block_size=int(os.environ.get("BLOCK_SIZE", "1024")),
        document_column_name="text",
        **common,
    )
else:
    raise ValueError(f"Unsupported TrainingHub algorithm: {algorithm}")

print(f"{algorithm} result: {result!r}", flush=True)
