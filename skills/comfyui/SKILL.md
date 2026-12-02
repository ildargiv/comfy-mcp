---
name: ComfyUI
description: Drive any ComfyUI instance through the comfy MCP server - check what the install can actually run, adapt bundled templates with patches, convert UI workflows to API prompts, queue jobs and fetch results. Use for ComfyUI image or video generation, upscale and restore, instruction edits, inpaint and outpaint, or when a workflow must be built, converted or debugged.
---

ComfyUI over the `comfy` MCP server. This file is the machine-independent core:
the workflow-format rules, the template path, and the traps that hold on any
install. Facts about the particular box — GPU, VRAM, models, node packs,
templates — live in `profile.md`, next to this file.

## First move

1. `comfy_profile` — one call: version, GPU/VRAM, queue, every model file by
   folder, installed node packs, template packs, saved workflows.
2. Regenerate the profile instead of trusting memory or an older chat:
   `comfy_profile(path="~/.config/opencode/skills/comfyui/profile.md")`.
3. Low free VRAM with an empty queue means a previous model is still cached:
   `comfy_free`, re-check, then queue.

Do not assume a model exists because a template names it. Template validation
checks graph shape, not that every referenced file is on disk.

## Several servers

`COMFY_SERVERS` is a JSON object of `name -> url`, and every tool takes
`server="name"`:

```json
{"box": "http://192.168.1.50:8188", "local": "http://127.0.0.1:8188"}
```

Cache is per process and per server, so switching is cheap. `comfy_profile`
lists the configured names.

## Preferred path: adapt a bundled template

Templates ship with the ComfyUI install and already wire the whole graph,
subgraphs included. Adapting one beats authoring a graph.

```text
comfy_templates                                  # packs, names, saved workflows
comfy_template(name=..., full=false)             # node ids, titles, widgets
comfy_run(template=..., patches=[...], wait=true)
```

`patches` overrides inputs after conversion:
`{"node": "<id|title|class_type>", "input": "<name>", "value": ...}`.
`node` matching a class applies to all nodes of that class.

Before committing the GPU, `comfy_to_api` shows exactly what will be queued and
`comfy_validate` checks it against the live catalogue.

## Two workflow formats, one queueable

- **UI format** — `nodes`, positional `links`, `definitions.subgraphs`, muted and
  bypassed nodes, widget values as arrays. What Save and the bundled templates
  produce. `POST /prompt` rejects it.
- **API format** — `{"<id>": {"class_type": ..., "inputs": {...}}}`, links as
  `["<source id>", slot]`. What Export (API) produces.

`comfy_to_api` / `comfy_run` convert, including subgraph flattening, reroute and
bypass resolution, and `PrimitiveNode` inlining. Details and edge cases:
`references/workflow-format.md` and `references/template-integrity.md`.

## Building a graph from scratch

Only when no template fits. Read `comfy_node_schema(node_class=...)` for exact
input names, defaults, ranges and enums — never guess them.

```json
{
  "3": {"class_type": "KSampler", "inputs": {
          "seed": 1, "steps": 20, "cfg": 7.0,
          "sampler_name": "euler", "scheduler": "normal", "denoise": 1.0,
          "model": ["10", 0], "positive": ["6", 0], "negative": ["7", 0],
          "latent_image": ["5", 0]}}
}
```

A linked input is `["<node id>", <slot>]`; anything else is a literal.

## Traps that cost real runs

- **Dynamic inputs are dotted.** `values.a` (autogrow), `images.image_1`,
  `sampling_mode.temperature` (dynamic combo). They are real API keys even when
  the schema does not list them that way.
- **Every node is validated, including dead ones.** A leftover `LoadImage` with
  a filename that is not on the server fails the whole prompt with
  `prompt_outputs_failed_validation`, even though that node would never run.
  Patch it or delete it.
- **Empty `image: ""` is an error**, not "use the default".
- **`seed` widgets are not links** unless a dedicated seed node feeds them.
- **Folder loaders batch.** A node that reads `input/` with an empty folder
  takes *every* file in it. Always check where an `IMAGE` comes from before
  queueing, and point the folder at a subfolder holding only the intended files
  (upload with `subfolder=`).
- **Missing LoRA/model files can pass validation and fail mid-run.** Check
  `comfy_models(folder='loras')` yourself, or set the loader's
  `on_missing: "skip"` where the node supports it.
- **Some nodes need a human.** Anything storing a click position (touch-mask
  style nodes) cannot be driven headlessly; use an instruction-based edit or a
  text-prompted mask instead.
- **Leftover temp files.** A compare/preview node adds `a_images`/`b_images`
  entries; the real result is the one with `type: output`.

## Resolution is a choice, not a side effect

Most restore/edit pipelines resize before sampling, so the result is often
**smaller** than the input (an 8 MP phone photo comes back ~2 MP, which at
300 dpi prints about 10×15 cm). If the output is for print, say so and plan a
different pass — higher megapixels, tiling, or a dedicated upscale model, if the
profile lists one.

## Failure handling

`comfy_run` validates before queueing, so most mistakes never touch the GPU.
When the server itself rejects a prompt, the tool returns its `node_errors`
verbatim — read it, it names the node, the input and usually the fix.

- `prompt_outputs_failed_validation` → fix the listed nodes, re-run.
- Queued but never finishes → `comfy_queue`, then `comfy_wait(prompt_id)`.
- GPU memory pressure or a stuck model → `comfy_free`, re-check, re-queue once.
- Wrong thing running → `comfy_interrupt(prompt_id)`; pending work →
  `comfy_queue(delete=[...])`.

## Reporting back

Give the prompt id, wall time and the local path of each output. If a
comparison ran, say which file is the result. Look at the image
(`comfy_run(inline=true)`) instead of trusting the exit status.

## Model-family skills

Generic ComfyUI knowledge is here; model-specific recipes belong in their own
skill and apply only when the profile shows the model. For Qwen Image 2.1 that
is `qwen-image-2-1`: LoRA choices and strengths, verified patches, prompt
recipes.

## References

| File | Contents |
|---|---|
| `references/rest-api.md` | REST and WebSocket endpoints, payload schemas |
| `references/workflow-format.md` | API format, common nodes, parameter mapping |
| `references/template-integrity.md` | template → API conversion, subgraphs, cloud quirks |
| `references/official-cli.md` | `comfy` CLI: install, launch, models, nodes |
| `profile.md` | generated snapshot of *this* server — not hand-edited |

A fuller portable toolkit (install/lifecycle scripts, hardware check, batch
runners, cloud support) exists in the Hermes skill set as `creative/comfyui`.
