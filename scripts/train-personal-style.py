"""用本机已认可的闲聊范例训练个人表达适配器。"""

import argparse
import hashlib
import json
from pathlib import Path
import re


SYSTEM = "你是用户的 Jarvis。用自然简短的口语闲聊，按本轮要求回答。"


def load_examples(path):
    rows = []
    ids = set()
    questions = set()
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if (not isinstance(row, dict) or row.get("approved") is not True or row.get("scene") != "闲聊"
                or not all(isinstance(row.get(key), str) and row[key].strip()
                           for key in ("id", "question", "answer"))):
            raise ValueError(f"第 {number} 行需要 id、闲聊场景、问题、认可的回答和 approved=true")
        normalized = "".join(ch for ch in row["question"].casefold() if ch.isalnum())
        if row["id"] in ids or not normalized or normalized in questions:
            raise ValueError(f"第 {number} 行的编号或问题重复")
        ids.add(row["id"])
        questions.add(normalized)
        rows.append(row)
    return rows


def training_tokens(tokenizer, row, *, deepseek=False):
    prompt = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": row["question"]}]
    prefix = tokenizer.apply_chat_template(prompt, tokenize=False, add_generation_prompt=True)
    if deepseek:
        thinking_start = "<think>\n"
        if not prefix.endswith(thinking_start):
            raise ValueError("DeepSeek 官方聊天模板的回答边界未匹配")
        # 监督目标是直接答复，与官方模板存储历史回答的格式一致。
        prefix = prefix.removesuffix(thinking_start)
    full = tokenizer.apply_chat_template(
        [*prompt, {"role": "assistant", "content": row["answer"]}], tokenize=False)
    if not full.startswith(prefix):
        raise ValueError("模型聊天模板的回答边界未匹配")
    encoded = tokenizer(full, add_special_tokens=False, return_offsets_mapping=True)
    ids = encoded["input_ids"]
    labels = [token if start >= len(prefix) else -100
              for token, (start, _) in zip(ids, encoded["offset_mapping"])]
    if len(ids) > 256 or all(label == -100 for label in labels):
        raise ValueError(f"样本 {row['id']} 超出 256 token 或没有可训练的回答")
    return ids, labels


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, type=Path, help="DeepSeek R1 蒸馏版或 Phi-4-mini 的本地 Safetensors 快照")
    parser.add_argument("--examples", type=Path, help="已认可的闲聊 JSONL")
    parser.add_argument("--out", type=Path, help="适配器的新目录")
    parser.add_argument("--smoke", action="store_true", help="只用合成范例跑一个训练步")
    args = parser.parse_args()
    if args.smoke and (args.examples or args.out):
        parser.error("显存试跑使用内置合成范例")
    if not args.smoke and (args.examples is None or args.out is None):
        parser.error("训练需要 --examples 和 --out")
    if args.out and args.out.exists():
        parser.error("请选择新的适配器目录")
    if args.smoke:
        rows = [{"id": "synthetic", "question": "今天忙完了，想聊一会儿。",
                 "answer": "好啊，今天哪件事最让你放松？"}]
    else:
        rows = load_examples(args.examples)
        if not rows:
            parser.error("请提供已认可的闲聊范例")

    config = json.loads((args.base / "config.json").read_text(encoding="utf-8"))
    weights = sorted(args.base.glob("*.safetensors"))
    architecture = config.get("model_type"), config.get("hidden_size"), config.get("num_hidden_layers")
    if architecture == ("qwen2", 3584, 28):
        base_id = "deepseek-ai/DeepSeek-R1-Distill-Qwen-7B"
    elif architecture == ("qwen2", 1536, 28):
        base_id = "deepseek-ai/DeepSeek-R1-Distill-Qwen-1.5B"
    elif architecture == ("phi3", 3072, 32):
        base_id = "microsoft/Phi-4-mini-instruct"
    else:
        parser.error("请选择受支持模型的官方 Safetensors 快照")
    if not weights:
        parser.error("快照缺少 Safetensors 权重")
    deepseek = base_id.startswith("deepseek-ai/")

    import torch
    from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

    if not torch.cuda.is_available():
        parser.error("独立训练环境需要支持 CUDA 的 PyTorch")
    free, total = torch.cuda.mem_get_info()
    print(f"显存可用 {free / 2**20:.0f} / {total / 2**20:.0f} MiB", flush=True)
    if free < 4 * 2**30:
        parser.error("当前可用显存低于 4 GiB，请在电脑空闲时重试")
    torch.manual_seed(41)
    print(f"torch={torch.__version__} CUDA={torch.version.cuda}", flush=True)
    tokenizer = AutoTokenizer.from_pretrained(args.base, local_files_only=True, use_fast=True)
    batches = [training_tokens(tokenizer, row, deepseek=deepseek) for row in rows]
    quantization = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                     bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=torch.bfloat16)
    model = AutoModelForCausalLM.from_pretrained(
        args.base, local_files_only=True, device_map={"": 0}, dtype=torch.bfloat16,
        attn_implementation="sdpa", quantization_config=quantization)
    model.config.use_cache = False
    model = get_peft_model(prepare_model_for_kbit_training(model), LoraConfig(
        r=8, lora_alpha=16, task_type="CAUSAL_LM",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj"] if deepseek else ["qkv_proj", "o_proj"]))
    model.train()
    optimizer = torch.optim.AdamW((p for p in model.parameters() if p.requires_grad), lr=1e-4)
    for step, (ids, labels) in enumerate(batches, 1):
        optimizer.zero_grad(set_to_none=True)
        inputs = torch.tensor([ids], device="cuda")
        target = torch.tensor([labels], device="cuda")
        loss = model(input_ids=inputs, labels=target).loss
        if not torch.isfinite(loss).item():
            raise RuntimeError(f"第 {step} 步损失无效")
        loss.backward()
        optimizer.step()
    print(f"完成 {len(batches)} 步，PyTorch 峰值显存 {torch.cuda.max_memory_reserved() / 2**20:.0f} MiB")
    if args.out:
        base_hashes = {}
        for path in weights:
            with path.open("rb") as stream:
                base_hashes[path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
        args.out.mkdir(parents=True)
        model.save_pretrained(args.out)
        revision = args.base.name if re.fullmatch(r"[a-f0-9]{40}", args.base.name) else None
        (args.out / "jarvis-training.json").write_text(json.dumps({
            "base": base_id, "base_revision": revision,
            "base_weights_sha256": base_hashes,
            "sample_ids": [row["id"] for row in rows], "status": "待盲测", "steps": len(batches),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print("已保存适配器，等待盲测")


if __name__ == "__main__":
    main()
