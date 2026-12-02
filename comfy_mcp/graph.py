"""Workflow plumbing: UI -> API conversion, validation, and patching.

ComfyUI has two workflow shapes:

* **UI format** - what "Save" and the bundled templates produce. It has `nodes`
  with positions, `links` as tuples, optional `definitions.subgraphs`, muted and
  bypassed nodes, and widget values in a positional list. The server cannot
  execute it.
* **API format** - what "Export (API)" produces and `POST /prompt` accepts:
  `{"<id>": {"class_type": ..., "inputs": {...}}}`, where a linked input is
  `["<source id>", <source slot>]`.

`ui_to_api` does that conversion, including flattening subgraphs, resolving
reroutes and bypassed nodes, and inlining `PrimitiveNode` values. ComfyUI's
frontend writes `widgets_values_named`, which makes the widget half exact; for
older files the positional fallback uses the node's own input order.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

MUTED = 2
BYPASS = 4

#: Nodes that exist only in the editor, never in an API prompt.
EDITOR_ONLY = {"Note", "MarkdownNote", "PrimitiveNode", "Reroute"}

#: Types the frontend renders as a widget (and therefore stores in widgets_values).
WIDGET_TYPES = {"INT", "FLOAT", "STRING", "BOOLEAN", "COMBO"}

# -- small helpers --------------------------------------------------------


def looks_like_api(obj: Any) -> bool:
    """True when `obj` is already in the `POST /prompt` shape."""
    if not isinstance(obj, dict) or not obj:
        return False
    if "nodes" in obj and isinstance(obj.get("nodes"), list):
        return False
    return all(
        isinstance(v, dict) and "class_type" in v for v in obj.values()
    )


def load_workflow(source: str) -> dict[str, Any]:
    path = Path(source)
    if not path.is_file():
        raise FileNotFoundError(f"workflow file not found: {source}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{source}: expected a JSON object")
    return data


def _link_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    # UI format stores links as [id, origin_id, origin_slot, target_id, target_slot, type]
    return {
        "id": raw[0],
        "origin_id": raw[1],
        "origin_slot": raw[2],
        "target_id": raw[3],
        "target_slot": raw[4],
        "type": raw[5] if len(raw) > 5 else None,
    }


def _input_specs(schema: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Flatten a node's required/optional inputs into {name: {type, opts, required, dynamic}}."""
    if not schema:
        return {}
    out: dict[str, dict[str, Any]] = {}
    block = schema.get("input") or {}
    for section, required in (("required", True), ("optional", False)):
        for name, spec in (block.get(section) or {}).items():
            kind, opts = _split_spec(spec)
            dynamic = None
            if kind == "COMFY_AUTOGROW_V3":
                dynamic = "autogrow"
            elif kind == "COMFY_DYNAMICCOMBO_V3":
                dynamic = "combo"
            out[name] = {"type": kind, "opts": opts, "required": required, "dynamic": dynamic}
    return out


def _split_spec(spec: Any) -> tuple[Any, dict[str, Any]]:
    """`["INT", {"default": 20}]` -> ("INT", {"default": 20}); a bare list -> (list, {})."""
    if isinstance(spec, (list, tuple)):
        if not spec:
            return "STRING", {}
        head = spec[0]
        opts = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
        return head, opts
    return spec, {}


def _is_widget(spec: dict[str, Any]) -> bool:
    kind = spec["type"]
    if isinstance(kind, (list, tuple)):
        return True
    if kind == "COMBO":
        return True
    if kind in WIDGET_TYPES:
        return True
    opts = spec.get("opts") or {}
    if opts.get("forceInput"):
        return False
    return False


def _enum_options(spec: dict[str, Any]) -> list[Any] | None:
    kind = spec["type"]
    if isinstance(kind, (list, tuple)):
        return list(kind)
    opts = spec.get("opts") or {}
    if kind == "COMBO" or "options" in opts:
        options = opts.get("options")
        return list(options) if isinstance(options, (list, tuple)) else None
    return None


def _option_key(option: Any) -> Any:
    """A dynamic combo lists options as {"key": ..., "inputs": {...}}."""
    return option.get("key") if isinstance(option, dict) else option


def _dynamic_info(specs: dict[str, dict[str, Any]]) -> tuple[set[str], dict[str, dict[str, Any]]]:
    """V3 dynamic inputs: autogrow lists and mode-dependent combos.

    `StringFormat.values` is a COMFY_AUTOGROW_V3 list, serialized by the frontend
    as `values.a`, `values.b`, ...; `TextGenerate.sampling_mode` is a
    COMFY_DYNAMICCOMBO_V3 whose extra inputs arrive as `sampling_mode.temperature`.
    The server accepts those dotted names, so they must not be filtered out as
    unknown, and the parent must not be reported as a missing required input.
    """
    parents: set[str] = set()
    children: dict[str, dict[str, Any]] = {}
    for name, spec in specs.items():
        kind = spec["type"]
        opts = spec.get("opts") or {}
        if kind == "COMFY_AUTOGROW_V3":
            parents.add(name)
            template = ((opts.get("template") or {}).get("input") or {}).get("required") or {}
            raw = next(iter(template.values()), ["*", {}])
            child_type, child_opts = _split_spec(raw)
            for child in opts.get("names") or []:
                children[f"{name}.{child}"] = {"type": child_type, "opts": child_opts,
                                               "required": False, "dynamic": None}
        elif kind == "COMFY_DYNAMICCOMBO_V3":
            parents.add(name)
            for option in opts.get("options") or []:
                if not isinstance(option, dict):
                    continue
                for section in ("required", "optional"):
                    for child, raw in ((option.get("inputs") or {}).get(section) or {}).items():
                        child_type, child_opts = _split_spec(raw)
                        children[f"{name}.{child}"] = {"type": child_type, "opts": child_opts,
                                                       "required": section == "required",
                                                       "dynamic": None}
    return parents, children


#: Widget values the frontend writes that no node ever receives.
UI_ONLY_WIDGETS = {
    "control_after_generate", "control_before_generate", "upload",
    "ausboss_widget_card", "ausboss_workflow_note_panel", "ausboss_load_video_viewer",
}


# -- UI -> API ------------------------------------------------------------


def _resolve(nodes: dict[str, dict], links: dict[str, dict], uid: str, slot: int, depth: int = 0) -> Any:
    """Follow links back to a real source: (uid, slot), ("literal", value), or None."""
    if depth > 32:
        return None
    node = nodes.get(uid)
    if node is None:
        return None
    if node.get("type") == "Reroute":
        inputs = node.get("inputs") or []
        link_id = inputs[0].get("link") if inputs else None
        link = links.get(str(link_id)) if link_id is not None else None
        if not link:
            return None
        return _resolve(nodes, links, str(link["origin_id"]), link["origin_slot"], depth + 1)
    if node.get("mode") == MUTED:
        return None
    if node.get("type") == "PrimitiveNode":
        values = node.get("widgets_values") or []
        return ("literal", values[0] if values else None)
    if node.get("mode") == BYPASS:
        outputs = node.get("outputs") or []
        out_type = outputs[slot].get("type") if slot < len(outputs) else None
        for entry in node.get("inputs") or []:
            if out_type is not None and entry.get("type") != out_type:
                continue
            link_id = entry.get("link")
            link = links.get(str(link_id)) if link_id is not None else None
            if not link:
                continue
            return _resolve(nodes, links, str(link["origin_id"]), link["origin_slot"], depth + 1)
        return None
    return (uid, slot)


def _flatten(workflow: dict[str, Any]) -> tuple[dict[str, dict], dict[str, dict], list[str]]:
    """Expand subgraph instances in place, returning flat node and link maps."""
    defs = {sg.get("id"): sg for sg in (workflow.get("definitions") or {}).get("subgraphs") or []}
    nodes: dict[str, dict] = {str(n["id"]): dict(n) for n in workflow.get("nodes") or []}
    links: dict[str, dict] = {}
    for raw in workflow.get("links") or []:
        link = _link_dict(raw)
        links[str(link["id"])] = link

    warnings: list[str] = []
    for _ in range(24):
        instances = [uid for uid, node in nodes.items() if node.get("type") in defs]
        if not instances:
            break
        for uid in instances:
            instance = nodes.pop(uid)
            sub = defs[instance["type"]]
            in_id = str((sub.get("inputNode") or {}).get("id", -10))
            out_id = str((sub.get("outputNode") or {}).get("id", -20))
            sub_inputs = sub.get("inputs") or []
            prefix = f"{uid}:"

            # Which outside source feeds each subgraph input slot?
            by_name = {str(entry.get("name")): entry for entry in instance.get("inputs") or []}
            slot_source: dict[int, Any] = {}
            for slot, sub_input in enumerate(sub_inputs):
                entry = by_name.get(str(sub_input.get("name")))
                link = links.get(str(entry.get("link"))) if entry and entry.get("link") is not None else None
                if link:
                    slot_source[slot] = (str(link["origin_id"]), link["origin_slot"])
                else:
                    slot_source[slot] = None

            out_source: dict[int, Any] = {}
            for inner in sub.get("nodes") or []:
                copy = dict(inner)
                entries = []
                for entry in inner.get("inputs") or []:
                    item = dict(entry)
                    if item.get("link") is not None:
                        # inner nodes reference the subgraph's own link ids
                        item["link"] = prefix + str(item["link"])
                    entries.append(item)
                copy["inputs"] = entries
                nodes[prefix + str(inner["id"])] = copy

            for raw in sub.get("links") or []:
                link = _link_dict(raw)
                origin_id = str(link["origin_id"])
                target_id = str(link["target_id"])
                key = prefix + str(link["id"])
                if target_id == out_id:
                    out_source[int(link["target_slot"])] = (prefix + origin_id, link["origin_slot"])
                    continue
                if origin_id == in_id:
                    source = slot_source.get(int(link["origin_slot"]))
                    if source is None:
                        continue
                    origin_id, origin_slot = source[0], source[1]
                else:
                    origin_id, origin_slot = prefix + origin_id, link["origin_slot"]
                links[key] = {
                    "id": key,
                    "origin_id": origin_id,
                    "origin_slot": origin_slot,
                    "target_id": prefix + target_id,
                    "target_slot": link["target_slot"],
                    "type": link.get("type"),
                }

            for key, link in list(links.items()):
                if str(link["target_id"]) == uid:
                    del links[key]  # its source already replaced the subgraph's input links
                elif str(link["origin_id"]) == uid:
                    source = out_source.get(int(link["origin_slot"]))
                    if source is None:
                        warnings.append(
                            f"subgraph {instance.get('title') or instance['type']!r}: output "
                            f"{link['origin_slot']} has no inner source; link dropped"
                        )
                        del links[key]
                    else:
                        link["origin_id"], link["origin_slot"] = source
    return nodes, links, warnings


CONTROL_VALUES = {"fixed", "increment", "decrement", "randomize"}


def _is_seed_like(name: str, spec: dict[str, Any]) -> bool:
    opts = spec.get("opts") or {}
    return name in ("seed", "noise_seed") or bool(opts.get("control_after_generate"))


def _type_ok(value: Any, spec: dict[str, Any]) -> bool | None:
    """Does `value` look like this input's type? None means "no opinion"."""
    kind = spec["type"]
    if isinstance(kind, (list, tuple)) or kind == "COMBO":
        options = _enum_options(spec) or []
        keys = [_option_key(option) for option in options]
        return (value in keys) if keys else isinstance(value, str)
    if kind == "INT":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "FLOAT":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "BOOLEAN":
        return isinstance(value, bool)
    if kind == "STRING":
        return isinstance(value, str)
    return None


def _mismatches(raw: list[Any], items: list[tuple[str, dict[str, Any]]], legacy: bool) -> int:
    score = 0
    index = 0
    for name, spec in items:
        if not _is_widget(spec):
            if legacy:
                index += 1  # placeholder standing in for a link input
            continue
        if index >= len(raw):
            break
        value = raw[index]
        if _type_ok(value, spec) is False and value not in CONTROL_VALUES:
            score += 1
        index += 1
        if _is_seed_like(name, spec) and index < len(raw) and raw[index] in CONTROL_VALUES:
            index += 1
    return score


def _positional_values(raw: list[Any], specs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Map a positional widgets_values list onto input names.

    Two layouts exist in the wild:

    * **modern** - only widget inputs, in schema order, with an extra
      `control_after_generate` string after seed-like widgets;
    * **legacy** - every input in schema order, with "" placeholders where a
      link-only input sits. Files from some exporters look like this, and reading
      them as modern shifts every value by one: `steps` becomes the seed,
      `sampler_name` becomes the cfg, and the run is nonsense.

    The layout is chosen by counting type mismatches under both readings; a tie
    goes to modern, which is what the current frontend writes.
    """
    if not specs:
        return {}
    items = list(specs.items())
    modern = _mismatches(raw, items, legacy=False)
    legacy = _mismatches(raw, items, legacy=True)
    has_placeholders = any(
        not _is_widget(spec) and i < len(raw) and raw[i] in ("", None)
        for i, (_, spec) in enumerate(items)
    )
    use_legacy = has_placeholders and legacy < modern

    values: dict[str, Any] = {}
    index = 0
    for name, spec in items:
        if not _is_widget(spec):
            if use_legacy:
                index += 1
            continue
        if index >= len(raw):
            break
        values[name] = raw[index]
        index += 1
        if _is_seed_like(name, spec) and index < len(raw) and raw[index] in CONTROL_VALUES:
            index += 1
    return values


def _widget_values(node: dict[str, Any], specs: dict[str, dict[str, Any]],
                   allowed: set[str] | None = None,
                   dynamic_parents: set[str] | None = None) -> tuple[dict[str, Any], list[str]]:
    """Widget values by input name, plus the names that had to be dropped."""
    named = node.get("widgets_values_named")
    if isinstance(named, dict):
        values = dict(named)
    else:
        raw = node.get("widgets_values")
        if isinstance(raw, dict):
            values = dict(raw)
        elif isinstance(raw, list):
            values = _positional_values(raw, specs)
        else:
            values = {}

    allowed_names = set(specs) | set(allowed or ())
    parents = dynamic_parents or set()

    def keep(name: str) -> bool:
        if not specs:
            return True
        if name in allowed_names:
            return True
        return name.split(".", 1)[0] in parents

    dropped = [name for name in values if not keep(name)]
    if specs:
        values = {name: value for name, value in values.items() if keep(name)}
    noisy = [
        name for name in dropped
        if name not in UI_ONLY_WIDGETS and not name.startswith("ausboss_")
        and "." not in name
    ]
    return values, noisy


def ui_to_api(workflow: dict[str, Any], object_info: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[str]]:
    """Convert a UI workflow into the API prompt shape. Returns (prompt, warnings)."""
    nodes, links, warnings = _flatten(workflow)
    prompt: dict[str, Any] = {}
    skipped: list[str] = []

    for uid, node in nodes.items():
        ctype = node.get("type")
        if not ctype or ctype in EDITOR_ONLY:
            continue
        if node.get("mode") in (MUTED, BYPASS):
            continue

        schema = (object_info or {}).get(ctype)
        specs = _input_specs(schema)
        parents, children = _dynamic_info(specs)
        values, dropped = _widget_values(node, specs, set(children), parents)
        if dropped:
            warnings.append(
                f"{ctype} (node {uid}): ignored widget values not in the node schema: {', '.join(dropped)}"
            )

        inputs: dict[str, Any] = dict(values)
        for entry in node.get("inputs") or []:
            link_id = entry.get("link")
            if link_id is None:
                continue
            link = links.get(str(link_id))
            name = entry.get("name")
            if not link or not name:
                continue
            source = _resolve(nodes, links, str(link["origin_id"]), link["origin_slot"])
            if source is None:
                warnings.append(f"{ctype} (node {uid}): input {name!r} comes from a muted or empty node")
                continue
            if isinstance(source, tuple) and source[0] == "literal":
                inputs[name] = source[1]
            else:
                inputs[name] = [source[0], source[1]]

        prompt[uid] = {
            "class_type": ctype,
            "inputs": inputs,
            "_meta": {"title": node.get("title") or ctype},
        }

    if not prompt:
        warnings.append("no executable nodes found in the workflow")
    if skipped:
        warnings.append("skipped: " + ", ".join(skipped))
    return prompt, warnings


# -- validation -----------------------------------------------------------


def validate(prompt: dict[str, Any], object_info: dict[str, Any]) -> dict[str, Any]:
    """Check a prompt against the server's node catalogue."""
    errors: list[str] = []
    warnings: list[str] = []
    producers: set[str] = set()
    has_output = False
    terminal: set[str] = set()

    for uid, node in prompt.items():
        ctype = node.get("class_type")
        schema = object_info.get(ctype) if isinstance(ctype, str) else None
        if schema is None:
            errors.append(f"node {uid}: unknown class_type {ctype!r} (not installed on the server)")
            continue

        specs = _input_specs(schema)
        parents, children = _dynamic_info(specs)
        inputs = node.get("inputs") or {}

        for name, spec in specs.items():
            if not spec["required"] or name in inputs:
                continue
            if spec.get("dynamic") == "autogrow" and not (spec.get("opts") or {}).get("min"):
                continue  # an autogrow list with min 0 may legitimately be empty
            errors.append(f"node {uid} ({ctype}): missing required input {name!r}")

        for name, value in inputs.items():
            spec = specs.get(name) or children.get(name)
            if spec is None:
                if name.split(".", 1)[0] in parents:
                    continue  # a dynamic input this node declares but with no fixed child list
                warnings.append(f"node {uid} ({ctype}): input {name!r} is not in the node schema")
                continue
            options = _enum_options(spec)
            if options and isinstance(value, (str, int, float)) and not isinstance(value, bool):
                keys = [_option_key(option) for option in options]
                if value not in keys:
                    preview = ", ".join(str(key) for key in keys[:8])
                    errors.append(
                        f"node {uid} ({ctype}): {name}={value!r} is not one of [{preview}"
                        f"{', ...' if len(keys) > 8 else ''}]"
                    )
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str):
                source, slot = value
                producers.add(source)
                if source not in prompt:
                    errors.append(f"node {uid} ({ctype}): input {name!r} links to missing node {source}")
                    continue
                outputs = object_info.get(prompt[source].get("class_type"), {}).get("output") or []
                if not isinstance(slot, int) or slot < 0 or slot >= len(outputs):
                    errors.append(
                        f"node {uid} ({ctype}): input {name!r} links to output {slot} of "
                        f"{prompt[source].get('class_type')} which has {len(outputs)} output(s)"
                    )

        if schema.get("output_node"):
            has_output = True
            terminal.add(uid)
        elif not (schema.get("output") or []):
            terminal.add(uid)

    if not has_output:
        warnings.append("graph has no output node (SaveImage/PreviewImage/...) - nothing will be saved")

    unused = sorted(set(prompt) - producers - terminal)
    if len(unused) > 1:
        warnings.append(f"nodes not feeding any other node: {', '.join(unused[:12])}")

    return {"ok": not errors, "errors": errors, "warnings": warnings}


# -- patching -------------------------------------------------------------


def apply_patches(prompt: dict[str, Any], patches: list[dict[str, Any]]) -> tuple[list[dict], list[dict]]:
    """Set inputs on converted nodes by id, title or class_type."""
    applied: list[dict] = []
    missed: list[dict] = []
    for patch in patches or []:
        target = str(patch.get("node", ""))
        name = patch.get("input")
        if not target or not name:
            missed.append(patch)
            continue
        matched: list[str] = []
        if target in prompt:
            matched = [target]
        else:
            for uid, node in prompt.items():
                if node.get("class_type") == target or (node.get("_meta") or {}).get("title") == target:
                    matched.append(uid)
        if not matched:
            missed.append(patch)
            continue
        for uid in matched:
            prompt[uid].setdefault("inputs", {})[name] = patch.get("value")
            applied.append({"node": uid, "class_type": prompt[uid].get("class_type"), "input": name,
                            "value": patch.get("value")})
    return applied, missed


def summarize(prompt: dict[str, Any], limit: int = 40) -> list[dict[str, Any]]:
    """Compact view of a prompt for reporting what is about to run."""
    rows: list[dict[str, Any]] = []
    for uid, node in list(prompt.items())[:limit]:
        inputs = node.get("inputs") or {}
        shown = {}
        for name, value in inputs.items():
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str):
                shown[name] = f"<- {value[0]}[{value[1]}]"
            else:
                text = value if isinstance(value, (int, float, bool)) else str(value)
                shown[name] = text if not isinstance(text, str) or len(text) <= 80 else text[:77] + "..."
        rows.append({
            "node": uid,
            "class_type": node.get("class_type"),
            "title": (node.get("_meta") or {}).get("title"),
            "inputs": shown,
        })
    return rows


def find_nodes(prompt: dict[str, Any], query: str) -> list[dict[str, Any]]:
    needle = query.lower()
    hits = []
    for uid, node in prompt.items():
        ctype = str(node.get("class_type") or "")
        title = str((node.get("_meta") or {}).get("title") or "")
        if needle in ctype.lower() or needle in title.lower():
            hits.append({"node": uid, "class_type": ctype, "title": title})
    return hits
