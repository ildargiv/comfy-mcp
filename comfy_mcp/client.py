"""HTTP client for one ComfyUI server. Standard library only.

Every ComfyUI endpoint used here is part of the stock server (0.3x and newer),
so the same client works against any reachable instance:

    GET  /system_stats                 version, GPU, VRAM, RAM
    GET  /queue                        running and pending prompts
    GET  /history/{prompt_id}          finished prompts and their outputs
    POST /prompt                       submit an API-format graph
    POST /interrupt                    stop execution
    POST /queue                        delete pending prompts / clear
    POST /free                         unload models, free VRAM
    GET  /object_info[/{class}]        node catalogue (2-20 MB, so it is cached)
    GET  /models[/{folder}]            files on the server's disk
    GET  /view                         download an output file
    POST /upload/image                 put a local file into ComfyUI's input dir
    GET  /api/workflow_templates       bundled template catalogue
    GET  /userdata?dir=workflows       workflows saved on the server
"""

from __future__ import annotations

import json
import mimetypes
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

DEFAULT_URL = "http://127.0.0.1:8188"


class ComfyError(RuntimeError):
    """A failed request, carrying whatever the server said about it."""

    def __init__(self, message: str, status: int | None = None, body: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": str(self)}
        if self.status is not None:
            out["status"] = self.status
        if self.body is not None:
            out["server_response"] = self.body
        return out


class ComfyClient:
    """Thin wrapper over the ComfyUI HTTP API."""

    def __init__(self, base_url: str | None = None, timeout: float = 30.0) -> None:
        url = base_url or os.environ.get("COMFY_URL") or DEFAULT_URL
        self.base_url = url.rstrip("/")
        self.timeout = timeout
        self._object_info: dict[str, Any] | None = None
        self._object_info_at = 0.0

    # -- plumbing ---------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: Any = None,
        data: bytes | None = None,
        content_type: str | None = None,
        timeout: float | None = None,
        raw: bool = False,
    ) -> Any:
        url = self.base_url + path
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            url += "?" + urllib.parse.urlencode(clean)

        payload = data
        headers = {"Accept": "application/json"}
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if content_type:
            headers["Content-Type"] = content_type

        request = urllib.request.Request(url, data=payload, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                blob = response.read()
        except urllib.error.HTTPError as exc:
            blob = exc.read()
            detail: Any = blob.decode("utf-8", "replace")[:4000]
            try:
                detail = json.loads(blob)
            except Exception:  # noqa: BLE001 - body may be plain text or HTML
                pass
            raise ComfyError(
                f"{method} {path} -> HTTP {exc.code}", status=exc.code, body=detail
            ) from exc
        except urllib.error.URLError as exc:
            raise ComfyError(
                f"{method} {path} -> cannot reach {self.base_url}: {exc.reason}"
            ) from exc
        except TimeoutError as exc:
            raise ComfyError(f"{method} {path} -> timed out after {timeout or self.timeout}s") from exc

        if raw:
            return blob
        if not blob:
            return {}
        try:
            return json.loads(blob)
        except json.JSONDecodeError:
            return blob.decode("utf-8", "replace")

    # -- server state -----------------------------------------------------

    def system_stats(self) -> dict[str, Any]:
        return self._request("GET", "/system_stats")

    def queue(self) -> dict[str, Any]:
        return self._request("GET", "/queue")

    def history(self, prompt_id: str | None = None, limit: int = 20) -> dict[str, Any]:
        if prompt_id:
            return self._request("GET", f"/history/{urllib.parse.quote(prompt_id)}")
        return self._request("GET", "/history", params={"max_items": limit})

    def object_info(self, node_class: str | None = None, max_age: float = 300.0) -> dict[str, Any]:
        """Node catalogue. Cached in-process; `max_age` is seconds."""
        if node_class:
            return self._request("GET", f"/object_info/{urllib.parse.quote(node_class)}", timeout=60)
        now = _now()
        if self._object_info is None or (now - self._object_info_at) > max_age:
            self._object_info = self._request("GET", "/object_info", timeout=180)
            self._object_info_at = now
        return self._object_info

    def models(self, folder: str | None = None) -> Any:
        if folder:
            return self._request("GET", f"/models/{urllib.parse.quote(folder)}")
        return self._request("GET", "/models")

    # -- work -------------------------------------------------------------

    def submit(self, prompt: dict[str, Any], client_id: str | None = None, priority: int = 0) -> dict[str, Any]:
        body: dict[str, Any] = {"prompt": prompt, "client_id": client_id or uuid.uuid4().hex}
        if priority:
            body["priority"] = priority
        return self._request("POST", "/prompt", body=body, timeout=120)

    def interrupt(self, prompt_id: str | None = None) -> Any:
        body = {"prompt_id": prompt_id} if prompt_id else {}
        return self._request("POST", "/interrupt", body=body)

    def delete_pending(self, prompt_ids: list[str] | None = None, clear: bool = False) -> Any:
        body: dict[str, Any] = {}
        if clear:
            body["clear"] = True
        elif prompt_ids:
            body["delete"] = prompt_ids
        return self._request("POST", "/queue", body=body)

    def free(self, unload_models: bool = True, free_memory: bool = True) -> Any:
        return self._request(
            "POST", "/free", body={"unload_models": unload_models, "free_memory": free_memory}
        )

    # -- files ------------------------------------------------------------

    def view_bytes(self, filename: str, subfolder: str = "", kind: str = "output", timeout: float = 120) -> bytes:
        return self._request(
            "GET",
            "/view",
            params={"filename": filename, "subfolder": subfolder, "type": kind},
            timeout=timeout,
            raw=True,
        )

    def upload_image(self, path: str, name: str | None = None, overwrite: bool = True,
                     subfolder: str = "", kind: str = "input") -> dict[str, Any]:
        local = Path(path)
        if not local.is_file():
            raise ComfyError(f"upload_image: no such file {local}")
        blob = local.read_bytes()
        ctype = mimetypes.guess_type(local.name)[0] or "application/octet-stream"
        fields = {
            "overwrite": "true" if overwrite else "false",
            "type": kind,
            "subfolder": subfolder,
        }
        files = {"image": (name or local.name, blob, ctype)}
        data, content_type = _multipart(fields, files)
        return self._request(
            "POST", "/upload/image", data=data, content_type=content_type, timeout=180
        )

    # -- templates and saved workflows ------------------------------------

    def template_catalog(self) -> dict[str, list[str]]:
        catalog = self._request("GET", "/api/workflow_templates", timeout=60)
        return catalog if isinstance(catalog, dict) else {}

    def template(self, name: str, module: str | None = None) -> dict[str, Any]:
        """Fetch one bundled template as a UI-format workflow."""
        catalog = self.template_catalog()
        modules = [module] if module else list(catalog)
        tried: list[str] = []
        for mod in modules:
            if name not in catalog.get(mod, []):
                continue
            quoted = urllib.parse.quote(name, safe="")
            for path in (
                f"/api/workflow_templates/{urllib.parse.quote(mod, safe='')}/{quoted}.json",
                f"/api/workflow_templates/{quoted}.json",
            ):
                try:
                    data = self._request("GET", path, timeout=120)
                except ComfyError:
                    tried.append(path)
                    continue
                if isinstance(data, dict):
                    return data
        available = ", ".join(f"{m}: {len(v)}" for m, v in catalog.items()) or "none"
        raise ComfyError(
            f"template {name!r} not found (modules: {available})"
            + (f"; tried {', '.join(tried)}" if tried else "")
        )

    def userdata_files(self, directory: str = "workflows") -> list[str]:
        try:
            data = self._request("GET", "/userdata", params={"dir": directory})
        except ComfyError:
            return []
        if isinstance(data, list):
            return [str(x) for x in data]
        return []

    def userdata_read(self, filename: str, directory: str = "workflows") -> Any:
        quoted = urllib.parse.quote(filename, safe="")
        return self._request("GET", f"/userdata/{quoted}", params={"dir": directory}, timeout=60)

    def userdata_write(self, filename: str, payload: Any, directory: str = "workflows") -> Any:
        quoted = urllib.parse.quote(filename, safe="")
        return self._request(
            "POST",
            f"/userdata/{quoted}",
            params={"dir": directory, "overwrite": "true"},
            body=payload,
            timeout=60,
        )


def _now() -> float:
    import time

    return time.monotonic()


def _multipart(fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]) -> tuple[bytes, str]:
    """Encode a small multipart/form-data body without external libraries."""
    boundary = "----comfymcp" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for key, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode())
        chunks.append(str(value).encode("utf-8") + b"\r\n")
    for key, (filename, blob, ctype) in files.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{key}"; filename="{filename}"\r\n'.encode("utf-8")
        )
        chunks.append(f"Content-Type: {ctype}\r\n\r\n".encode())
        chunks.append(blob + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"
