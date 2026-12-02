"""Talk to the server over stdio exactly as OpenCode does.

    python tools/mcp_call.py comfy_status '{}'
    python tools/mcp_call.py comfy_to_api '{"template": "..."}'

With no tool name it runs a handshake and lists the tools.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"}


def call(messages: list[dict]) -> list[dict]:
    payload = "".join(json.dumps(message, ensure_ascii=False) + "\n" for message in messages)
    proc = subprocess.run(
        [sys.executable, "-m", "comfy_mcp.server"],
        input=payload.encode("utf-8"),
        capture_output=True,
        cwd=str(ROOT),
        env=ENV,
        timeout=3600,
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr.decode("utf-8", "replace"))
    out = []
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def _parse_args(raw: str) -> dict:
    """Accept inline JSON, a path to a JSON file, or bare `key=value` pairs.

    PowerShell strips the double quotes out of an inline JSON argument, so for
    anything with strings in it use a file or `key=value`.
    """
    text = raw.strip()
    if text.startswith("{"):
        return json.loads(text)
    path = Path(text)
    if path.suffix == ".json" and path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    args: dict = {}
    for pair in text.split():
        if "=" not in pair:
            continue
        key, value = pair.split("=", 1)
        try:
            args[key] = json.loads(value)
        except json.JSONDecodeError:
            args[key] = value
    return args


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if len(sys.argv) < 2:
        responses = call([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ])
        for response in responses:
            result = response.get("result") or {}
            if "tools" in result:
                for entry in result["tools"]:
                    print(f"{entry['name']:22} {entry['description'].splitlines()[0][:90]}")
            elif "serverInfo" in result:
                print(json.dumps(result["serverInfo"], ensure_ascii=False),
                      "| instructions:", bool(result.get("instructions")))
        return 0

    tool = sys.argv[1]
    args = _parse_args(sys.argv[2] if len(sys.argv) > 2 else "{}")
    responses = call([
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": tool, "arguments": args}},
    ])
    response = responses[-1]
    if "error" in response:
        print(json.dumps(response["error"], ensure_ascii=False, indent=2))
        return 1
    result = response["result"]
    for block in result.get("content") or []:
        if block.get("type") == "text":
            print(block["text"])
        else:
            print(f"[{block.get('type')} attachment, {len(block.get('data') or '')} base64 chars]")
    return 0 if not result.get("isError") else 2


if __name__ == "__main__":
    raise SystemExit(main())

