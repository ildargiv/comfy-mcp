# comfy-mcp

An MCP server that drives a ComfyUI instance over its HTTP API: introspect what the
install can actually run, turn UI workflows and bundled templates into runnable
graphs, queue them, wait, and pull the results back.

Standard library only — no runtime dependencies, no virtualenv, starts instantly.

Pairs with a companion skill (`skills/comfyui/`) that teaches an agent how to use it
well, and with a generated `profile.md` so the agent reads facts about the server
instead of guessing them.

## Install

```powershell
python -m pip install -e .
# or, from a checkout elsewhere
python -m pip install -e C:\path\to\comfy-mcp
```

Either install puts a `comfy-mcp` console script on PATH. Without installing, run it
from source with `python -m comfy_mcp.server` and `PYTHONPATH` pointing at the
checkout.

Requires Python 3.10+.

## Configure

Register it in OpenCode (or any MCP client) as a local stdio server:

```jsonc
"comfy": {
  "type": "local",
  "command": ["comfy-mcp"],
  "environment": {
    "PYTHONIOENCODING": "utf-8",
    "COMFY_URL": "http://127.0.0.1:8188",
    "COMFY_SERVERS": "{\"local\": \"http://127.0.0.1:8188\", \"box\": \"http://192.168.1.50:8188\"}"
  }
}
```

| Variable | Meaning |
|---|---|
| `COMFY_URL` | default target (falls back to `http://127.0.0.1:8188`) |
| `COMFY_SERVERS` | optional JSON object `name -> url`; every tool then accepts `server="name"` |
| `COMFY_OUTPUT_DIR` | where downloads land (default `out/` next to the package) |

Tools are exposed in Code Mode as `tools.comfy.*`.

## Tools

| Tool | Purpose |
|---|---|
| `comfy_profile` | one-call markdown/JSON snapshot: runtime, models, node packs, templates, servers |
| `comfy_status` | version, GPU, free VRAM, queue, which model folders have files |
| `comfy_models` | model files by folder |
| `comfy_nodes` | search the node catalogue (1100+ classes) |
| `comfy_node_schema` | inputs, defaults, ranges, enum values, outputs for one class |
| `comfy_templates` | bundled template packs + workflows saved on the server |
| `comfy_template` | one template: outline, or `full=true` for the raw UI JSON |
| `comfy_to_api` | convert UI → API prompt, with validation and optional export |
| `comfy_validate` | check a graph against the live catalogue without queueing |
| `comfy_run` | submit (prompt / file / template + patches), wait, download |
| `comfy_wait` | wait for a prompt id |
| `comfy_history` | recent finished prompts with status and file names |
| `comfy_outputs` | download a finished prompt's files |
| `comfy_queue` | inspect, cancel by id, or clear pending |
| `comfy_interrupt` | stop the running prompt |
| `comfy_free` | unload models, free VRAM |
| `comfy_upload_image` | copy a local file into ComfyUI's `input` folder |

## Typical run

```text
comfy_profile()                                    # what can this box do?
comfy_templates()                                  # which graphs already exist?
comfy_template(name="... Upscale + Restore ...")   # node ids and widgets
comfy_run(
  template="... Upscale + Restore ...",
  patches=[{"node": "2", "input": "image", "value": "photo.jpg"}],
  wait=true, inline=true,
)                                                  # queue, wait, download, look at it
```

`patches` overrides inputs after conversion: `{"node": "<id|title|class_type>",
"input": "<name>", "value": ...}`. A `node` matching a class applies to every node of
that class.

## Profile instead of hardcoded facts

`comfy_profile` returns the whole capability snapshot and can write it to disk:

```powershell
$env:COMFY_URL = "http://127.0.0.1:8188"
python tools\mcp_call.py comfy_profile "path=$env:USERPROFILE\.config\opencode\skills\comfyui\profile.md"
```

Regenerate it when the server changes (models added, new node pack, different GPU).
`skills/comfyui/profile.example.md` shows the shape; the skill reads the real one.

## Companion skill

`skills/comfyui/` contains a machine-independent core skill plus reference docs
(`rest-api`, `workflow-format`, `template-integrity`, `official-cli`). Copy it into
your client's skill directory, e.g. `~/.config/opencode/skills/comfyui/`, and
generate `profile.md` there.

Model-family recipes stay separate on purpose: they apply only when the profile
shows that model.

## Why the conversion exists

ComfyUI has two workflow formats and only one of them can be queued:

- **UI format** — `nodes`, positional `links`, `definitions.subgraphs`, muted and
  bypassed nodes, widget values as a list. What "Save" and the bundled templates
  produce. `POST /prompt` rejects it.
- **API format** — `{"<id>": {"class_type": ..., "inputs": {...}}}` with links as
  `["<source id>", slot]`. What "Export (API)" produces.

`comfy_mcp.graph.ui_to_api` bridges them:

1. **Subgraphs are flattened** recursively. Instance nodes are re-keyed
   `"<instance>:<inner>"`, inner links are re-keyed the same way (their ids are
   scoped to the subgraph, which is the bug that silently drops every inner
   connection if you forget it), the subgraph's `inputNode` (-10) links are
   replaced by the instance's outside sources, and `outputNode` (-20) links become
   the sources for consumers of the instance's outputs.
2. **Reroutes and bypassed nodes** are followed through at resolve time;
   `PrimitiveNode` values are inlined as literals.
3. **Widgets** come from `widgets_values_named` when the frontend wrote it (exact
   names), otherwise positionally from the node's own input order, with the
   extra `control_after_generate` value after seed-like widgets skipped.
   Editor-only values (`upload`, panel state) are dropped.
4. **V3 dynamic inputs** keep their dotted names, which are real API keys:
   `values.a` (autogrow), `images.image_1` (autogrow), `sampling_mode.temperature`
   (dynamic combo). The parent of an autogrow list with `min: 0` is not reported
   as missing.

Validation then checks unknown classes, missing required inputs, enum values
(including dynamic-combo options keyed by `key`), dangling links, output-slot
bounds, and whether anything is an output node at all.

## Testing

```powershell
python tools\test_convert.py          # convert + validate every template
python tools\mcp_call.py              # handshake and tool list
python tools\mcp_call.py comfy_status
python tools\mcp_call.py comfy_run tmp_run.json
```

`tools/mcp_call.py` speaks the same stdio protocol an MCP client uses, so it is the
fastest way to check a change without reloading the client. It accepts inline JSON,
a JSON file path, or bare `key=value` pairs (PowerShell strips quotes from inline
JSON).

**After editing `comfy_mcp/`, restart the client.** A long-running MCP process
imports `graph.py` once at startup, so it keeps the old converter in memory while a
fresh `mcp_call.py` process behaves differently — a confusing way to lose an hour.
Symptom: widget values read correctly in `tools/audit.py` but are shifted by one in
`comfy_run`.

`test_convert.py` is the regression gate for the converter: every template should
convert with zero unknown-node and zero dangling-link errors. Remaining errors should
only be "model not installed" and "empty image input", which are facts about the
server, not about the conversion.

## Gotchas that cost real runs

- **Dynamic inputs are dotted** (`values.a`, `images.image_1`); they are real API
  keys even when the schema does not list them that way.
- **Every node is validated, including dead ones.** A leftover `LoadImage` naming a
  file that is not on the server fails the whole prompt with
  `prompt_outputs_failed_validation`.
- **Empty `image: ""` is an error**, not "use the default".
- **Folder loaders batch.** A node reading `input/` with an empty folder takes
  *every* file in it.
- **Missing model files can pass validation and fail mid-run**; some loaders support
  `on_missing: "skip"`.
- **Some nodes need a human** (anything storing a click position); those templates
  are not headless.
- **Compare nodes** add `a_images`/`b_images` temp files; the real result has
  `type: output`.
