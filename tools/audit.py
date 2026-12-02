"""Audit a folder of ComfyUI workflows against a live server.

    python tools/audit.py "D:\\path\\to\\folder"

For every *.json that is not already an *.api.json export, it converts the UI
workflow, validates it against the server catalogue, and prints the models,
LoRAs, prompts, sampler settings and output prefix it found. Errors that mean
"this would fail on the server" are separated from warnings.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from comfy_mcp import graph  # noqa: E402
from comfy_mcp.client import ComfyClient  # noqa: E402

MODEL_KEYS = {"ckpt_name", "unet_name", "clip_name", "clip_name1", "clip_name2", "clip_name3",
              "vae_name", "lora_name", "control_net_name", "upscale_model", "model_name"}
TEXT_KEYS = {"text", "prompt", "negative_prompt", "f_string"}
SIZE_KEYS = {"width", "height", "megapixels", "resolution", "batch_size", "length"}


def summarize(prompt: dict) -> dict:
    models: dict[str, list[str]] = {}
    texts: list[str] = []
    sizes: dict[str, object] = {}
    samplers: list[str] = []
    prefixes: list[str] = []
    lora_rows: list[str] = []

    for node in prompt.values():
        ctype = node.get("class_type") or ""
        inputs = node.get("inputs") or {}
        for key, value in inputs.items():
            if key in MODEL_KEYS and isinstance(value, str) and value:
                models.setdefault(key, []).append(value)
            if key == "loras" and isinstance(value, str):
                try:
                    for row in json.loads(value):
                        state = "on " if row.get("enabled", True) else "off"
                        lora_rows.append(f"{state} {row.get('name')} @{row.get('strength')}")
                except Exception:
                    lora_rows.append(value[:80])
            if key in TEXT_KEYS and isinstance(value, str) and value.strip():
                texts.append(value.strip())
            if key in SIZE_KEYS and isinstance(value, (int, float)):
                sizes[key] = value
            if key == "filename_prefix" and isinstance(value, str):
                prefixes.append(value)
        if ctype == "KSampler" or ctype.startswith("KSampler"):
            parts = []
            for key in ("steps", "cfg", "denoise", "sampler_name", "scheduler", "seed"):
                if key in inputs:
                    parts.append(f"{key}={inputs[key]}")
            samplers.append(f"{ctype}: " + " ".join(parts))
    return {"models": models, "texts": texts, "sizes": sizes, "samplers": samplers,
            "prefixes": prefixes, "loras": lora_rows}


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    folder = Path(sys.argv[1])
    files = sorted(folder.rglob("*.json"))
    files = [f for f in files if not f.name.endswith(".api.json")]
    if not files:
        print(f"no workflows in {folder}")
        return 1

    client = ComfyClient()
    info = client.object_info()
    total = failures = 0

    for path in files:
        total += 1
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(f"SKIP {path.name}: {exc}")
            continue
        if graph.looks_like_api(raw):
            prompt, warnings = raw, []
        else:
            prompt, warnings = graph.ui_to_api(raw, info)
        report = graph.validate(prompt, info)
        if not report["ok"]:
            failures += 1
        detail = summarize(prompt)

        rel = path.relative_to(folder)
        print(f"\n{'OK  ' if report['ok'] else 'FAIL'} {rel}  ({len(prompt)} nodes)")
        if detail["models"]:
            for key, values in detail["models"].items():
                print(f"     {key}: {', '.join(dict.fromkeys(values))}")
        if detail["loras"]:
            for row in dict.fromkeys(detail["loras"]):
                print(f"     lora {row}")
        if detail["samplers"]:
            for row in dict.fromkeys(detail["samplers"]):
                print(f"     {row}")
        if detail["sizes"]:
            print(f"     size {detail['sizes']}")
        if detail["prefixes"]:
            print(f"     save as {', '.join(dict.fromkeys(detail['prefixes']))}")
        for text in dict.fromkeys(detail["texts"]):
            print(f"     text: {text[:110]}{'...' if len(text) > 110 else ''}")
        for line in report["errors"][:8]:
            print(f"     ERROR {line}")
        for line in warnings[:3]:
            print(f"     warn  {line}")

    print(f"\n{total - failures}/{total} workflows valid")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
