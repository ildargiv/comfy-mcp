"""Convert every bundled template and validate it, without queueing anything.

    python tools/test_convert.py            # all templates
    python tools/test_convert.py "Qwen"     # only names containing "Qwen"

Prints one line per template plus any error details, so a conversion regression
shows up immediately.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from comfy_mcp import graph  # noqa: E402
from comfy_mcp.client import ComfyClient  # noqa: E402


def main() -> int:
    needle = sys.argv[1].lower() if len(sys.argv) > 1 else ""
    client = ComfyClient()
    info = client.object_info()
    catalog = client.template_catalog()

    total = failures = 0
    for module, names in catalog.items():
        for name in names:
            if needle and needle not in name.lower():
                continue
            total += 1
            workflow = client.template(name, module)
            prompt, warnings = graph.ui_to_api(workflow, info)
            report = graph.validate(prompt, info)
            status = "ok" if report["ok"] else "FAIL"
            if not report["ok"]:
                failures += 1
            print(f"{status:4} {name[:44]:44} nodes={len(prompt):3} "
                  f"subgraphs={len((workflow.get('definitions') or {}).get('subgraphs') or []):2} "
                  f"warn={len(warnings)}")
            for line in report["errors"][:6]:
                print(f"       error: {line}")
            for line in warnings[:4]:
                print(f"       warn:  {line}")
            for line in report["warnings"][:4]:
                print(f"       note:  {line}")
    print(f"\n{total - failures}/{total} converted cleanly")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
