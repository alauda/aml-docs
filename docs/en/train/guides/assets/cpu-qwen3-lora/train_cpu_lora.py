"""Run a few CPU LoRA steps on a randomly initialized Qwen3-shaped model.

The model is created locally with Transformers and is not a pretrained Qwen3
checkpoint. It demonstrates the LLaMA-Factory training loop without downloading
model weights.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import torch
from transformers import PreTrainedTokenizerFast, Qwen3Config, Qwen3ForCausalLM


MODEL_DIR = Path(os.environ.get("MODEL_DIR", "/tmp/fake-qwen3-0.6b"))
DATA_DIR = Path(os.environ.get("DATA_DIR", "/tmp/qwen3-cpu-lora-data"))
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "/tmp/qwen3-cpu-lora-output"))
MAX_STEPS = os.environ.get("MAX_STEPS", "2")


def write_fake_model() -> None:
    config = Qwen3Config(
        hidden_size=64,
        intermediate_size=128,
        num_hidden_layers=2,
        num_attention_heads=4,
        num_key_value_heads=2,
        head_dim=16,
        vocab_size=1024,
        max_position_embeddings=128,
        tie_word_embeddings=True,
    )
    Qwen3ForCausalLM(config).save_pretrained(MODEL_DIR)
    tokenizer = PreTrainedTokenizerFast(tokenizer_object=_tokenizer())
    tokenizer.eos_token = "<|endoftext|>"
    tokenizer.pad_token = tokenizer.eos_token
    tokenizer.save_pretrained(MODEL_DIR)


def _tokenizer():
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace

    # Keep the Qwen3 chat template's reserved special-token IDs inside the embedding table.
    vocab = {"[UNK]": 0, "<|endoftext|>": 1}
    vocab.update({f"token{index}": index for index in range(2, 1024)})
    tokenizer = Tokenizer(WordLevel(vocab=vocab, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = Whitespace()
    return tokenizer


def write_sample_data() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "dataset_info.json").write_text(
        json.dumps({"cpu_demo": {"file_name": "cpu_demo.json"}}) + "\n",
        encoding="utf-8",
    )
    (DATA_DIR / "cpu_demo.json").write_text(
        json.dumps(
            [
                {"instruction": "Say hello", "input": "", "output": "Hello"},
                {"instruction": "Name the platform", "input": "", "output": "Alauda AI"},
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def main() -> None:
    print(f"torch={torch.__version__} cuda={torch.cuda.is_available()}", flush=True)
    write_fake_model()
    write_sample_data()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    config = OUTPUT_DIR / "cpu-lora.yaml"
    config.write_text(
        "\n".join(
            [
                "stage: sft",
                "do_train: true",
                f"model_name_or_path: {MODEL_DIR}",
                "dataset: cpu_demo",
                f"dataset_dir: {DATA_DIR}",
                "template: qwen3_nothink",
                "resize_vocab: true",
                "finetuning_type: lora",
                "lora_rank: 4",
                "lora_alpha: 8",
                "lora_target: q_proj,v_proj",
                f"output_dir: {OUTPUT_DIR / 'adapter'}",
                "overwrite_output_dir: true",
                "per_device_train_batch_size: 1",
                "gradient_accumulation_steps: 1",
                "learning_rate: 1.0e-4",
                f"max_steps: {MAX_STEPS}",
                "cutoff_len: 32",
                "logging_steps: 1",
                f"save_steps: {MAX_STEPS}",
                "bf16: false",
                "fp16: false",
                "report_to: none",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    import subprocess

    cli = os.environ.get("LLAMAFACTORY_CLI", "llamafactory-cli")
    subprocess.run([cli, "train", str(config)], check=True)
    print(f"CPU LoRA demo finished: {OUTPUT_DIR}", flush=True)


if __name__ == "__main__":
    main()
