"""ComfyUI MCP server: stdio JSON-RPC 2.0.

Hand-rolled rather than built on the `mcp` package so the server has no install
step: it imports only the standard library. Protocol surface: initialize,
tools/list, tools/call, resources/list, resources/read, ping.

The intended flow, and why each piece exists:

* `comfy_status` says whether the box is up, what GPU it has, and what is queued.
* `comfy_templates` / `comfy_template` expose the workflows bundled with that
  ComfyUI install - these are UI-format files that the server itself refuses.
* `comfy_to_api` converts one (subgraphs and all) into the API prompt shape,
  and `comfy_run` submits it with `patches` applied, waits, and pulls the files
  back. That is the shortest path from "make this picture" to a local PNG.
* `comfy_nodes` / `comfy_node_schema` are for when a graph has to be built from
  scratch instead of adapted from a template.
"""

from __future__ import annotations

import base64
import contextvars
import json
import mimetypes
import os
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import graph
from .client import ComfyClient, ComfyError

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "comfy-mcp"
SERVER_VERSION = "1.1.0"

INSTRUCTIONS = (
    "ComfyUI over its HTTP API. Start with comfy_profile (or comfy_status) to learn what "
    "this install can actually run, then prefer an existing template "
    "(comfy_templates -> comfy_run with template=... and patches=[...]) over authoring a "
    "graph from scratch; use comfy_node_schema when you must build one. "
    "comfy_run(wait=true) returns the prompt id, status and locally downloaded output "
    "paths; pass inline=true to also get the image back as an attachment."
)

ToolFn = Callable[[dict[str, Any]], Any]
TOOLS: dict[str, ToolFn] = {}
TOOL_META: dict[str, dict[str, Any]] = {}

_clients: dict[str, ComfyClient] = {}
_active_server: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "comfy_server", default=None
)


def server_registry() -> dict[str, str]:
    """Named servers from COMFY_SERVERS (JSON object name -> url), plus COMFY_URL."""
    registry: dict[str, str] = {}
    raw = os.environ.get("COMFY_SERVERS", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"COMFY_SERVERS is not valid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("COMFY_SERVERS must be a JSON object of name -> url")
        registry = {str(name): str(url) for name, url in parsed.items()}
    default_url = os.environ.get("COMFY_URL")
    if default_url and default_url.rstrip("/") not in {url.rstrip("/") for url in registry.values()}:
        registry.setdefault(os.environ.get("COMFY_NAME", "default"), default_url)
    return registry


def client(name: str | None = None) -> ComfyClient:
    requested = name or _active_server.get()
    registry = server_registry()
    if requested and requested not in registry:
        known = ", ".join(sorted(registry)) or "none configured"
        raise ValueError(f"unknown server {requested!r} (available: {known})")
    key = requested or ""
    if key not in _clients:
        _clients[key] = ComfyClient(registry.get(key))
    return _clients[key]


def output_dir() -> Path:
    root = os.environ.get("COMFY_OUTPUT_DIR")
    path = Path(root) if root else Path(__file__).resolve().parent.parent / "out"
    path.mkdir(parents=True, exist_ok=True)
    return path


# -- registry -------------------------------------------------------------


def tool(name: str, description: str, schema: dict[str, Any]) -> Callable[[ToolFn], ToolFn]:
    def decorate(fn: ToolFn) -> ToolFn:
        TOOLS[name] = fn
        TOOL_META[name] = {"name": name, "description": description, "inputSchema": schema}
        return fn

    return decorate


def schema(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or []}


def s_str(desc: str, **kw: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **kw}


def s_int(desc: str, **kw: Any) -> dict[str, Any]:
    return {"type": "integer", "description": desc, **kw}


def s_num(desc: str, **kw: Any) -> dict[str, Any]:
    return {"type": "number", "description": desc, **kw}


def s_bool(desc: str, default: bool | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "boolean", "description": desc}
    if default is not None:
        out["default"] = default
    return out


def s_list(desc: str, items: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"type": "array", "description": desc, "items": items or {"type": "string"}}


def s_obj(desc: str) -> dict[str, Any]:
    return {"type": "object", "description": desc, "additionalProperties": True}


PATCHES_SCHEMA = s_list(
    "Input overrides applied after conversion, e.g. "
    '[{"node": "27", "input": "text", "value": "a red fox"}]. `node` matches a node id, '
    "a node title, or a class_type (all nodes of that class).",
    s_obj("One patch: node, input, value."),
)


# -- output handling ------------------------------------------------------


def _collect_files(prompt_id: str, entry: dict[str, Any], download: bool, inline: bool,
                   max_inline: int = 6) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Download a history entry's outputs. Returns (files, image_blocks)."""
    files: list[dict[str, Any]] = []
    blocks: list[dict[str, Any]] = []
    folder = output_dir()
    for node_id, payload in (entry.get("outputs") or {}).items():
        if not isinstance(payload, dict):
            continue
        for kind, items in payload.items():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict) or "filename" not in item:
                    continue
                record = {
                    "node": node_id,
                    "kind": kind,
                    "filename": item["filename"],
                    "subfolder": item.get("subfolder") or "",
                    "type": item.get("type") or "output",
                }
                if not download:
                    files.append(record)
                    continue
                try:
                    blob = client().view_bytes(
                        item["filename"], item.get("subfolder") or "", item.get("type") or "output"
                    )
                except ComfyError as exc:
                    record["error"] = str(exc)
                    files.append(record)
                    continue
                target = folder / f"{prompt_id[:8]}_{item['filename']}"
                target.write_bytes(blob)
                record["path"] = str(target)
                record["bytes"] = len(blob)
                mime = mimetypes.guess_type(item["filename"])[0] or "application/octet-stream"
                record["mimeType"] = mime
                files.append(record)
                if inline and mime.startswith("image/") and len(blocks) < max_inline and len(blob) <= 6_000_000:
                    blocks.append({
                        "type": "image",
                        "data": base64.b64encode(blob).decode("ascii"),
                        "mimeType": mime,
                    })
    return files, blocks


def _entry_status(entry: dict[str, Any]) -> dict[str, Any]:
    status = entry.get("status") or {}
    out: dict[str, Any] = {
        "status": status.get("status_str") or ("success" if status.get("completed") else "unknown"),
        "completed": status.get("completed"),
    }
    messages = status.get("messages") or []
    started = finished = None
    for message in messages:
        if not isinstance(message, (list, tuple)) or len(message) < 2:
            continue
        name, payload = message[0], message[1] or {}
        stamp = payload.get("timestamp") if isinstance(payload, dict) else None
        if name == "execution_start":
            started = stamp
        elif name in ("execution_success", "execution_error", "execution_interrupted"):
            finished = stamp
        elif name == "execution_error" and isinstance(payload, dict):
            out["error"] = {
                "node": payload.get("node_id"),
                "type": payload.get("exception_type"),
                "message": payload.get("exception_message"),
            }
    if started and finished:
        out["duration_s"] = round((finished - started) / 1000.0, 2)
    return out


# -- shared workflow resolution -------------------------------------------


def _workflow_from_args(args: dict[str, Any]) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    """Build an API prompt from `prompt`, `prompt_path` or `template`."""
    warnings: list[str] = []
    info: dict[str, Any] = {}

    if isinstance(args.get("prompt"), dict):
        raw = args["prompt"]
        info["source"] = "prompt"
    elif args.get("prompt_path"):
        raw = graph.load_workflow(args["prompt_path"])
        info["source"] = args["prompt_path"]
    elif args.get("template"):
        name = args["template"]
        module = args.get("template_module")
        raw = client().template(name, module)
        info["source"] = f"template:{name}"
        info["module"] = module
    else:
        raise ValueError("provide one of: prompt (object), prompt_path (file), template (name)")

    if graph.looks_like_api(raw):
        prompt = raw
        info["format"] = "api"
    else:
        prompt, convert_warnings = graph.ui_to_api(raw, client().object_info())
        warnings.extend(convert_warnings)
        info["format"] = "ui->api"

    applied, missed = graph.apply_patches(prompt, args.get("patches") or [])
    if applied:
        info["patches"] = applied
    if missed:
        warnings.append(f"patches that matched no node: {json.dumps(missed, ensure_ascii=False)}")
    return prompt, warnings, info


def _wait_for(prompt_id: str, timeout: float, poll: float = 1.0) -> tuple[dict[str, Any] | None, str]:
    """Poll until the prompt leaves the queue. Returns (history entry or None, state)."""
    deadline = time.monotonic() + timeout
    last_state = "unknown"
    while True:
        entry = client().history(prompt_id).get(prompt_id)
        if entry:
            return entry, "done"
        queue = client().queue()
        running = [item[1] for item in queue.get("queue_running") or [] if len(item) > 1]
        pending = [item[1] for item in queue.get("queue_pending") or [] if len(item) > 1]
        if prompt_id in running:
            last_state = "running"
        elif prompt_id in pending:
            last_state = f"pending (position {pending.index(prompt_id) + 1})"
        else:
            last_state = "not queued"
            entry = client().history(prompt_id).get(prompt_id)
            return entry, "done" if entry else last_state
        if time.monotonic() >= deadline:
            return None, last_state
        time.sleep(poll)


# -- tools: server state --------------------------------------------------


@tool(
    "comfy_status",
    "Is the ComfyUI server reachable, which version, GPU and free VRAM, and what is "
    "queued. Also reports how many files each model folder holds, so you can tell "
    "whether a checkpoint-based graph is even runnable here.",
    schema({
        "include_models": s_bool("Count files in the main model folders (a few extra requests).", True),
    }),
)
def comfy_status(args: dict[str, Any]) -> Any:
    stats = client().system_stats()
    queue = client().queue()
    system = stats.get("system") or {}
    out: dict[str, Any] = {
        "url": client().base_url,
        "reachable": True,
        "comfyui_version": system.get("comfyui_version"),
        "python": system.get("python_version"),
        "pytorch": system.get("pytorch_version"),
        "argv": system.get("argv"),
        "ram_total_gb": round((system.get("ram_total") or 0) / 1e9, 1),
        "ram_free_gb": round((system.get("ram_free") or 0) / 1e9, 1),
        "devices": [
            {
                "name": device.get("name"),
                "type": device.get("type"),
                "vram_total_gb": round((device.get("vram_total") or 0) / 1e9, 1),
                "vram_free_gb": round((device.get("vram_free") or 0) / 1e9, 1),
            }
            for device in stats.get("devices") or []
        ],
        "queue": {
            "running": len(queue.get("queue_running") or []),
            "pending": len(queue.get("queue_pending") or []),
        },
    }
    if args.get("include_models", True):
        counts: dict[str, Any] = {}
        for folder in ("checkpoints", "diffusion_models", "text_encoders", "vae", "loras",
                       "upscale_models", "controlnet"):
            try:
                files = client().models(folder)
            except ComfyError:
                continue
            if isinstance(files, list):
                counts[folder] = len(files)
        out["model_counts"] = counts
        if counts.get("checkpoints") == 0:
            out["note"] = (
                "no checkpoints installed: checkpoint-based graphs (CheckpointLoaderSimple) "
                "will fail. Use diffusion_models + text_encoders + vae graphs or a template."
            )
    return out


@tool(
    "comfy_models",
    "Model files on the server, grouped by folder (checkpoints, diffusion_models, "
    "text_encoders, vae, loras, ...). Use a name from here in a loader node's input.",
    schema({
        "folder": s_str("Limit to one folder, e.g. 'loras'. Omit for all folders."),
    }),
)
def comfy_models(args: dict[str, Any]) -> Any:
    folder = args.get("folder")
    if folder:
        files = client().models(folder)
        return {"folder": folder, "count": len(files) if isinstance(files, list) else None, "files": files}
    folders = client().models()
    result: dict[str, Any] = {}
    for name in folders if isinstance(folders, list) else []:
        try:
            files = client().models(name)
        except ComfyError as exc:
            result[name] = {"error": str(exc)}
            continue
        if isinstance(files, list) and files:
            result[name] = files
    return {"folders": result}


@tool(
    "comfy_profile",
    "One-call snapshot of what this install can actually do: version, GPU/VRAM/RAM, queue, "
    "model files by folder, custom node packs, bundled template packs and saved workflows. "
    "Markdown by default, format='json' for the raw structure. Use path=... to write it where "
    "a skill can read it, so the docs never drift from the server.",
    schema({
        "format": s_str("Output shape.", enum=["markdown", "json"]),
        "path": s_str("Also write the profile to this local file (parents are created)."),
        "include_nodes": s_bool("Include custom node packs and class counts (one extra request).", True),
    }),
)
def comfy_profile(args: dict[str, Any]) -> Any:
    status = comfy_status({"include_models": False})
    folders: dict[str, list[str]] = {}
    # `/models` also exposes trees that are not model folders (custom_nodes holds
    # every source file in every pack, thousands of entries).
    skip_folders = {"custom_nodes", "datasets"}
    for folder in client().models() or []:
        if not isinstance(folder, str) or folder in skip_folders:
            continue
        try:
            files = client().models(folder)
        except ComfyError:
            continue
        if isinstance(files, list) and files:
            folders[folder] = files

    packs: dict[str, int] = {}
    core_classes = 0
    if args.get("include_nodes", True):
        for info in (client().object_info() or {}).values():
            module = info.get("python_module") or "nodes"
            if module.startswith("custom_nodes."):
                name = module.split(".", 1)[1].split(".")[0]
                packs[name] = packs.get(name, 0) + 1
            else:
                core_classes += 1

    catalog = client().template_catalog() or {}
    workflows = client().userdata_files("workflows")
    devices = status.get("devices") or []
    gpu = devices[0] if devices else {}

    names = {name.lower() for files in folders.values() for name in files}
    has_video = any(
        token in name for name in names for token in ("minimax", "ltx", "wan", "hunyuan", "svd")
    )
    checkpoints = folders.get("checkpoints") or []

    lines = [
        f"# ComfyUI profile: {status.get('url')}",
        "",
        f"Generated {datetime.now().astimezone().isoformat(timespec='seconds')} by "
        "`comfy_profile`. **Regenerate, do not edit** — this file records facts about the "
        "server, not intentions.",
        "",
        "## Runtime",
        "",
        f"- ComfyUI `{status.get('comfyui_version')}`, Python {status.get('python')}, "
        f"PyTorch {status.get('pytorch')}",
        f"- GPU: {gpu.get('name')} — {gpu.get('vram_total_gb')} GB VRAM "
        f"({gpu.get('vram_free_gb')} free)",
        f"- RAM: {status.get('ram_total_gb')} GB total ({status.get('ram_free_gb')} free)",
        f"- Queue: {status['queue']['running']} running / {status['queue']['pending']} pending",
        "",
        "## What can run here",
        "",
    ]
    if checkpoints:
        lines.append(f"- Checkpoints: {len(checkpoints)} — checkpoint-based graphs are runnable.")
    else:
        lines.append(
            "- **No checkpoints**: anything built on `CheckpointLoaderSimple` (SD1.5/XL/SD3, "
            "most civitai workflows) fails. Use `diffusion_models` + `text_encoders` + `vae`."
        )
    lines.append(f"- Video models: {'yes' if has_video else 'no'}")
    for folder, files in folders.items():
        lines.append(f"- {folder}: {len(files)}")

    lines += ["", "## Models", ""]
    for folder, files in folders.items():
        lines += [f"### {folder} ({len(files)})", ""]
        lines += [f"- `{name}`" for name in files]
        lines.append("")

    if packs:
        lines += ["## Node packs", ""]
        for module, count in sorted(packs.items(), key=lambda kv: -kv[1]):
            lines.append(f"- `{module}` — {count} class{'es' if count != 1 else ''}")
        lines.append("")
    elif core_classes:
        lines += ["## Node packs", "", f"- Core only ({core_classes} classes); no custom packs."]
        lines.append("")

    lines += ["## Templates", ""]
    for pack, items in catalog.items():
        lines.append(f"### {pack} ({len(items)})")
        lines += [f"- {name}" for name in items]
        lines.append("")
    if workflows:
        lines += ["### Workflows saved on the server", ""]
        lines += [f"- {name}" for name in workflows]
        lines.append("")

    registry = server_registry()
    if registry:
        lines += ["## Configured servers", ""]
        lines += [f"- `{name}` → {url}" for name, url in registry.items()]
        lines.append("")

    md = "\n".join(lines).rstrip() + "\n"
    dest: Path | None = None
    if args.get("path"):
        dest = Path(args["path"]).expanduser()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(md, encoding="utf-8")

    if (args.get("format") or "markdown") == "json":
        payload: dict[str, Any] = {
            "status": status,
            "models": folders,
            "node_packs": packs,
            "core_node_classes": core_classes,
            "templates": catalog,
            "saved_workflows": workflows,
            "servers": registry,
        }
        if dest:
            payload["path"] = str(dest)
        return payload

    return f"{md}\nWritten to: {dest}" if dest else md


# -- tools: introspection -------------------------------------------------

@tool(
    "comfy_nodes",
    "Search the server's node catalogue by name, class or category. Returns class_type "
    "strings that a prompt must use, plus output types. Narrow the query: there are "
    "over a thousand nodes.",
    schema({
        "query": s_str("Case-insensitive substring, e.g. 'upscale', 'qwen', 'SaveImage'."),
        "category": s_str("Only nodes whose category starts with this, e.g. 'image' or 'advanced'."),
        "limit": s_int("Max results (default 40).", minimum=1, maximum=200),
    }),
)
def comfy_nodes(args: dict[str, Any]) -> Any:
    info = client().object_info()
    query = (args.get("query") or "").lower()
    category = (args.get("category") or "").lower()
    limit = int(args.get("limit") or 40)
    hits: list[dict[str, Any]] = []
    for ctype, node in info.items():
        display = node.get("display_name") or ctype
        node_category = node.get("category") or ""
        haystack = f"{ctype} {display} {node_category}".lower()
        if query and query not in haystack:
            continue
        if category and not node_category.lower().startswith(category):
            continue
        hits.append({
            "class_type": ctype,
            "display_name": display,
            "category": node_category,
            "outputs": node.get("output") or [],
            "output_node": bool(node.get("output_node")),
        })
    hits.sort(key=lambda row: (not row["class_type"].lower().startswith(query), row["class_type"]))
    return {"total": len(hits), "shown": len(hits[:limit]), "nodes": hits[:limit]}


@tool(
    "comfy_node_schema",
    "Full input schema for one node class: required and optional inputs, their types, "
    "defaults, ranges and allowed values, plus the node's outputs. Read this before "
    "writing a graph by hand - widget order and enum values come from here.",
    schema({
        "node_class": s_str("Exact class_type, e.g. 'KSampler'."),
    }, ["node_class"]),
)
def comfy_node_schema(args: dict[str, Any]) -> Any:
    ctype = args["node_class"]
    info = client().object_info(ctype)
    node = info.get(ctype)
    if not node:
        similar = [name for name in client().object_info() if ctype.lower() in name.lower()][:10]
        return {"error": f"unknown node class {ctype!r}", "similar": similar}

    def describe(spec: Any) -> dict[str, Any]:
        kind, opts = graph._split_spec(spec)
        out: dict[str, Any] = {"type": kind if not isinstance(kind, list) else "COMBO"}
        if isinstance(kind, list):
            out["options"] = list(kind)[:40]
            if len(kind) > 40:
                out["options_truncated"] = len(kind)
        options = opts.get("options")
        if isinstance(options, (list, tuple)):
            out["options"] = list(options)[:40]
            if len(options) > 40:
                out["options_truncated"] = len(options)
        for key in ("default", "min", "max", "step", "multiline", "tooltip", "control_after_generate"):
            if key in opts:
                out[key] = opts[key]
        return out

    inputs = node.get("input") or {}
    return {
        "class_type": ctype,
        "display_name": node.get("display_name"),
        "category": node.get("category"),
        "description": node.get("description"),
        "output_node": bool(node.get("output_node")),
        "outputs": node.get("output") or [],
        "output_names": node.get("output_name") or [],
        "required": {name: describe(spec) for name, spec in (inputs.get("required") or {}).items()},
        "optional": {name: describe(spec) for name, spec in (inputs.get("optional") or {}).items()},
    }


# -- tools: templates -----------------------------------------------------


@tool(
    "comfy_templates",
    "Workflow templates bundled with this ComfyUI install, grouped by pack, plus any "
    "workflows saved on the server. These are UI-format files; comfy_run converts them.",
    schema({}),
)
def comfy_templates(_args: dict[str, Any]) -> Any:
    catalog = client().template_catalog()
    return {
        "templates": catalog,
        "saved_workflows": client().userdata_files("workflows"),
        "hint": "comfy_run(template='<name>', template_module='<pack>', patches=[...], wait=true)",
    }


@tool(
    "comfy_template",
    "One template's contents. Default returns a readable outline (nodes, titles, which "
    "inputs are widgets vs links, subgraph names). full=true returns the raw UI workflow, "
    "which is large - only ask for it when you need to inspect details.",
    schema({
        "name": s_str("Exact template name, e.g. 'Qwen Image 2.1 Upscale + Restore (AusBoss)'."),
        "module": s_str("Pack name; omit to search all packs."),
        "full": s_bool("Return the raw UI workflow instead of an outline.", False),
    }, ["name"]),
)
def comfy_template(args: dict[str, Any]) -> Any:
    name = args["name"]
    workflow = client().template(name, args.get("module"))
    if args.get("full"):
        return workflow
    nodes = []
    for node in workflow.get("nodes") or []:
        entries = node.get("inputs") or []
        widgets = [
            entry.get("name") for entry in entries
            if entry.get("widget") and entry.get("link") is None
        ]
        linked = [entry.get("name") for entry in entries if entry.get("link") is not None]
        nodes.append({
            "id": node.get("id"),
            "type": node.get("type"),
            "title": node.get("title"),
            "mode": node.get("mode"),
            "widgets": widgets,
            "linked_inputs": linked,
            "widget_values": node.get("widgets_values_named") or node.get("widgets_values"),
        })
    subgraphs = [
        {"id": sg.get("id"), "name": sg.get("name"), "nodes": len(sg.get("nodes") or [])}
        for sg in (workflow.get("definitions") or {}).get("subgraphs") or []
    ]
    return {"name": name, "nodes": nodes, "subgraphs": subgraphs,
            "hint": "Run it with comfy_run(template=..., patches=[{node, input, value}])."}


# -- tools: conversion and validation -------------------------------------


@tool(
    "comfy_to_api",
    "Convert a UI-format workflow (template, saved file or object) into the API prompt "
    "that POST /prompt accepts, flattening subgraphs and resolving reroutes. Use it to "
    "inspect what will actually run, or to export a runnable JSON file.",
    schema({
        "template": s_str("Template name to convert."),
        "template_module": s_str("Pack name for the template."),
        "prompt_path": s_str("Path to a UI-format workflow JSON file."),
        "patches": PATCHES_SCHEMA,
        "save_path": s_str("Also write the API prompt to this local file."),
        "summary": s_bool("Include a compact per-node view (default true).", True),
    }),
)
def comfy_to_api(args: dict[str, Any]) -> Any:
    prompt, warnings, info = _workflow_from_args(args)
    result: dict[str, Any] = {"info": info, "warnings": warnings,
                              "node_count": len(prompt)}
    if args.get("save_path"):
        target = Path(args["save_path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(prompt, indent=2, ensure_ascii=False), encoding="utf-8")
        result["saved_to"] = str(target)
    if args.get("summary", True):
        result["nodes"] = graph.summarize(prompt)
    result["validation"] = graph.validate(prompt, client().object_info())
    return result


@tool(
    "comfy_validate",
    "Check a graph against the server's catalogue without running it: unknown node "
    "classes, missing required inputs, bad enum values, dangling links, no output node.",
    schema({
        "prompt": s_obj("API-format prompt object."),
        "prompt_path": s_str("Path to an API-format prompt (or UI workflow) JSON."),
        "template": s_str("Template name to validate."),
        "template_module": s_str("Pack name for the template."),
    }),
)
def comfy_validate(args: dict[str, Any]) -> Any:
    prompt, warnings, info = _workflow_from_args(args)
    return {"info": info, "warnings": warnings, **graph.validate(prompt, client().object_info())}


# -- tools: execution -----------------------------------------------------


@tool(
    "comfy_run",
    "Queue a graph and, by default, wait for it and download the results. Accepts an "
    "API prompt, a UI workflow file, or a bundled template, with optional input patches. "
    "This is the main entry point: comfy_run(template='...', patches=[{node, input, value}], "
    "wait=true) returns the prompt id, status, duration and local file paths.",
    schema({
        "prompt": s_obj("API-format prompt object."),
        "prompt_path": s_str("Path to a workflow JSON (UI or API format)."),
        "template": s_str("Bundled template name."),
        "template_module": s_str("Pack name for the template."),
        "patches": PATCHES_SCHEMA,
        "wait": s_bool("Wait for completion and fetch outputs (default true).", True),
        "timeout": s_num("Seconds to wait when wait=true (default 300).", default=300),
        "validate_only": s_bool("Convert and validate, do not queue.", False),
        "force": s_bool("Queue even if validation reports errors.", False),
        "download": s_bool("Download output files locally (default true).", True),
        "inline": s_bool("Also return images as attachments (default false).", False),
        "client_id": s_str("Optional client id, for matching websocket events."),
        "priority": s_int("Queue priority, higher runs sooner.", default=0),
    }),
)
def comfy_run(args: dict[str, Any]) -> Any:
    prompt, warnings, info = _workflow_from_args(args)
    # max_age=0: a file uploaded moments ago must be visible to validation, or
    # every run right after an upload fails with a bogus "unknown image" error.
    validation = graph.validate(prompt, client().object_info(max_age=0))
    result: dict[str, Any] = {
        "info": info,
        "warnings": warnings + validation["warnings"],
        "validation": {"ok": validation["ok"], "errors": validation["errors"]},
        "submitted": False,
    }
    if args.get("validate_only"):
        result["nodes"] = graph.summarize(prompt)
        return result
    if not validation["ok"] and not args.get("force"):
        result["error"] = "validation failed; nothing was queued (pass force=true to override)"
        result["nodes"] = graph.summarize(prompt)
        return result

    submitted = client().submit(prompt, args.get("client_id"), int(args.get("priority") or 0))
    prompt_id = submitted.get("prompt_id")
    result["submitted"] = True
    result["prompt_id"] = prompt_id
    result["number"] = submitted.get("number")
    if submitted.get("node_errors"):
        result["node_errors"] = submitted["node_errors"]

    if args.get("wait", True) and prompt_id:
        entry, state = _wait_for(prompt_id, float(args.get("timeout") or 300))
        result["state"] = state
        if entry:
            result["status"] = _entry_status(entry)
            files, blocks = _collect_files(
                prompt_id, entry, bool(args.get("download", True)), bool(args.get("inline", False))
            )
            result["outputs"] = files
            if blocks:
                result["attachments"] = blocks
        else:
            result["hint"] = "still queued or running; call comfy_wait with this prompt_id"
    else:
        result["hint"] = "queued; call comfy_wait with this prompt_id"
    return result


@tool(
    "comfy_wait",
    "Wait for a queued prompt to finish and return its outputs. Omit prompt_id to wait "
    "for the newest entry in the queue.",
    schema({
        "prompt_id": s_str("Prompt id from comfy_run. Omit for the newest queued prompt."),
        "timeout": s_num("Seconds to wait (default 300).", default=300),
        "download": s_bool("Download output files (default true).", True),
        "inline": s_bool("Also return images as attachments (default false).", False),
    }),
)
def comfy_wait(args: dict[str, Any]) -> Any:
    prompt_id = args.get("prompt_id")
    if not prompt_id:
        queue = client().queue()
        running = queue.get("queue_running") or []
        pending = queue.get("queue_pending") or []
        if running:
            prompt_id = running[0][1]
        elif pending:
            prompt_id = pending[0][1]
        else:
            return {"state": "idle", "error": "nothing is running or pending"}
    entry, state = _wait_for(prompt_id, float(args.get("timeout") or 300))
    result: dict[str, Any] = {"prompt_id": prompt_id, "state": state}
    if entry:
        result["status"] = _entry_status(entry)
        files, blocks = _collect_files(
            prompt_id, entry, bool(args.get("download", True)), bool(args.get("inline", False))
        )
        result["outputs"] = files
        if blocks:
            result["attachments"] = blocks
    return result


@tool(
    "comfy_history",
    "Recent finished prompts: id, status, duration, output file names. Use it to find "
    "work that already ran, then comfy_outputs to fetch the files.",
    schema({
        "prompt_id": s_str("One prompt id instead of the recent list."),
        "limit": s_int("How many entries (default 10).", minimum=1, maximum=100),
    }),
)
def comfy_history(args: dict[str, Any]) -> Any:
    if args.get("prompt_id"):
        prompt_id = args["prompt_id"]
        entry = client().history(prompt_id).get(prompt_id)
        if not entry:
            return {"prompt_id": prompt_id, "found": False}
        files, _ = _collect_files(prompt_id, entry, False, False)
        return {"prompt_id": prompt_id, "found": True, "status": _entry_status(entry),
                "outputs": files}
    data = client().history(limit=int(args.get("limit") or 10))
    rows = []
    for prompt_id, entry in list(data.items())[: int(args.get("limit") or 10)]:
        status = _entry_status(entry)
        names = [
            item.get("filename")
            for payload in (entry.get("outputs") or {}).values() if isinstance(payload, dict)
            for items in payload.values() if isinstance(items, list)
            for item in items if isinstance(item, dict)
        ]
        rows.append({
            "prompt_id": prompt_id,
            "status": status.get("status"),
            "duration_s": status.get("duration_s"),
            "files": names[:10],
            "error": status.get("error"),
        })
    return {"count": len(rows), "entries": rows}


@tool(
    "comfy_outputs",
    "Download the files a finished prompt produced. Returns local paths under the "
    "server's output folder (COMFY_OUTPUT_DIR, default comfy-mcp/out).",
    schema({
        "prompt_id": s_str("Prompt id. Omit to use the newest history entry."),
        "download": s_bool("Actually download (default true).", True),
        "inline": s_bool("Also return images as attachments.", False),
    }),
)
def comfy_outputs(args: dict[str, Any]) -> Any:
    prompt_id = args.get("prompt_id")
    if not prompt_id:
        data = client().history(limit=1)
        if not data:
            return {"error": "history is empty"}
        prompt_id = next(iter(data))
    entry = client().history(prompt_id).get(prompt_id)
    if not entry:
        return {"prompt_id": prompt_id, "found": False,
                "error": "no history entry yet (still running, or the id is wrong)"}
    files, blocks = _collect_files(
        prompt_id, entry, bool(args.get("download", True)), bool(args.get("inline", False))
    )
    result: dict[str, Any] = {"prompt_id": prompt_id, "status": _entry_status(entry), "outputs": files}
    if blocks:
        result["attachments"] = blocks
    return result


@tool(
    "comfy_queue",
    "What is running and pending, or clear the queue. Pass delete=[ids] to cancel "
    "specific prompts, or clear=true to drop everything pending.",
    schema({
        "delete": s_list("Prompt ids to cancel."),
        "clear": s_bool("Drop every pending prompt.", False),
    }),
)
def comfy_queue(args: dict[str, Any]) -> Any:
    if args.get("clear") or args.get("delete"):
        client().delete_pending(args.get("delete") or [], bool(args.get("clear")))
    queue = client().queue()
    running = queue.get("queue_running") or []
    pending = queue.get("queue_pending") or []
    return {
        "running": [{"prompt_id": item[1], "number": item[0]} for item in running if len(item) > 1],
        "pending": [{"prompt_id": item[1], "number": item[0]} for item in pending if len(item) > 1],
        "deleted": args.get("delete") or [],
        "cleared": bool(args.get("clear")),
    }


@tool(
    "comfy_interrupt",
    "Stop the prompt that is currently executing. With prompt_id, only that prompt is "
    "interrupted (newer servers); without it, whatever is running stops.",
    schema({
        "prompt_id": s_str("Only interrupt if this prompt is the one running."),
    }),
)
def comfy_interrupt(args: dict[str, Any]) -> Any:
    client().interrupt(args.get("prompt_id"))
    return {"interrupted": True, "prompt_id": args.get("prompt_id")}


@tool(
    "comfy_free",
    "Unload models and free VRAM/RAM on the server. Useful before a large job, or when "
    "the GPU is holding memory between runs.",
    schema({
        "unload_models": s_bool("Unload cached models (default true).", True),
        "free_memory": s_bool("Ask torch to release cached memory (default true).", True),
    }),
)
def comfy_free(args: dict[str, Any]) -> Any:
    client().free(bool(args.get("unload_models", True)), bool(args.get("free_memory", True)))
    stats = client().system_stats()
    devices = stats.get("devices") or [{}]
    return {
        "freed": True,
        "vram_free_gb": round((devices[0].get("vram_free") or 0) / 1e9, 2),
    }


@tool(
    "comfy_upload_image",
    "Copy a local image into the server's input folder and return the name a LoadImage "
    "node expects. This is how img2img, inpaint and upscale graphs get their source.",
    schema({
        "path": s_str("Local file path on this machine."),
        "name": s_str("Name to store it under on the server (default: the file's own name)."),
        "overwrite": s_bool("Replace a file with the same name (default true).", True),
        "subfolder": s_str("Store under this subfolder of ComfyUI's input directory."),
    }, ["path"]),
)
def comfy_upload_image(args: dict[str, Any]) -> Any:
    uploaded = client().upload_image(
        args["path"], args.get("name"), bool(args.get("overwrite", True)), args.get("subfolder") or ""
    )
    name = uploaded.get("name")
    subfolder = uploaded.get("subfolder") or ""
    return {
        "uploaded": True,
        "name": name,
        "subfolder": subfolder,
        "type": uploaded.get("type"),
        "load_image_value": f"{subfolder}/{name}" if subfolder else name,
        "hint": "set this as the LoadImage node's 'image' input via patches",
    }


# -- protocol -------------------------------------------------------------


def _tool_list() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for name in TOOLS:
        meta = TOOL_META[name]
        props = dict(meta["inputSchema"].get("properties") or {})
        props.setdefault(
            "server",
            s_str("Named ComfyUI server from COMFY_SERVERS; omit for the default one."),
        )
        out.append({**meta, "inputSchema": {**meta["inputSchema"], "properties": props}})
    return out


def _call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    fn = TOOLS.get(name)
    if fn is None:
        return {"content": [{"type": "text", "text": f"unknown tool {name!r}"}], "isError": True}
    arguments = dict(arguments or {})
    token = _active_server.set(arguments.pop("server", None))
    try:
        result = fn(arguments)
    except ComfyError as exc:
        body = exc.as_dict()
        return {"content": [{"type": "text", "text": json.dumps(body, indent=2, ensure_ascii=False)}],
                "structuredContent": body, "isError": True}
    except (FileNotFoundError, ValueError, KeyError) as exc:
        body = {"error": f"{type(exc).__name__}: {exc}"}
        return {"content": [{"type": "text", "text": body["error"]}], "isError": True}
    except Exception as exc:  # noqa: BLE001 - the protocol has no other channel
        text = f"{type(exc).__name__}: {exc}\n\n{traceback.format_exc()}"
        return {"content": [{"type": "text", "text": text}], "isError": True}
    finally:
        _active_server.reset(token)

    attachments = []
    if isinstance(result, dict) and result.get("attachments"):
        attachments = result.pop("attachments")
    text = result if isinstance(result, str) else json.dumps(result, indent=2, ensure_ascii=False, default=str)
    content: list[dict[str, Any]] = [{"type": "text", "text": text}] + attachments
    return {
        "content": content,
        "structuredContent": result if isinstance(result, dict) else {"result": result},
        "isError": False,
    }


def handle(request: dict[str, Any]) -> dict[str, Any] | None:
    method = request.get("method")
    req_id = request.get("id")

    if method == "initialize":
        result: Any = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": INSTRUCTIONS,
        }
    elif method == "tools/list":
        result = {"tools": _tool_list()}
    elif method == "tools/call":
        params = request.get("params") or {}
        result = _call_tool(params.get("name", ""), params.get("arguments") or {})
    elif method == "ping":
        result = {}
    elif method and method.startswith("notifications/"):
        return None
    else:
        if req_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    if req_id is None:
        return None
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def main() -> int:
    # stdio carries protocol frames, so stdout stays clean UTF-8 and nothing else prints.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    stdin = getattr(sys.stdin, "buffer", sys.stdin)
    for raw in stdin:
        line = raw.decode("utf-8", "replace").strip() if isinstance(raw, bytes) else str(raw).strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(request, dict):
            continue
        try:
            response = handle(request)
        except Exception as exc:  # noqa: BLE001
            response = {
                "jsonrpc": "2.0",
                "id": request.get("id"),
                "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"},
            }
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
