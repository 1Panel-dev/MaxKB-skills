#!/usr/bin/env python3
"""Maintain MaxKB knowledge through its user-key API; Python standard library only."""

import argparse
from dataclasses import dataclass, field
from http.client import HTTPException
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid


SKILL_DIR = Path(__file__).resolve().parents[1]
ENV_KEYS = {"MAXKB_API_BASE", "MAXKB_USER_API_KEY", "MAXKB_WORKSPACE_ID", "MAXKB_KNOWLEDGE_ID"}
FILE_ROUTES = {
    ("document", "split"): ("POST", "/document/split_by_file_ids"),
    ("document", "import"): ("POST", "/document/import"),
    ("image", "preview"): ("POST", "/document/image/preview"),
    ("image", "import"): ("PUT", "/document/image/batch_create"),
}
IMAGE_HELP = (
    "Use image import --file-id FILE_ID for standalone images. "
    "Check image list first. Preview with image preview --file-id FILE_ID."
)
FIELDS = {
    ("knowledge", "create"): (
        {"name", "folder_id", "embedding_model_id", "desc"},
        {"name", "folder_id", "embedding_model_id"},
    ),
    ("knowledge", "update"): ({"name", "desc"}, set()),
    ("document", "create"): ({"name", "paragraphs", "doc_strategy"}, {"name"}),
    ("document", "update"): ({"name", "is_active", "hit_handling_method", "directly_return_similarity"}, set()),
    ("document", "import"): ({"file_id_list", "doc_strategy"}, {"file_id_list"}),
    ("document", "split"): ({"file_id_list", "doc_strategy", "limit", "patterns", "with_filter"}, {"file_id_list"}),
    ("image", "preview"): ({"file_id_list", "doc_strategy"}, {"file_id_list"}),
    ("image", "import"): ({"file_id_list", "doc_strategy", "preview_list"}, {"file_id_list"}),
    ("paragraph", "create"): ({"title", "content", "problem_list", "is_active"}, {"content"}),
    ("paragraph", "update"): ({"title", "content", "problem_list", "is_active"}, set()),
}


class SkillError(Exception):
    """An actionable configuration, input, transport, or API error."""


@dataclass
class Config:
    api_base: str
    api_key: str = field(repr=False)
    workspace_id: str = ""
    knowledge_id: str = ""
    timeout: float = 60


@dataclass
class Plan:
    method: str
    path: str
    payload: dict | None = None
    query: dict = field(default_factory=dict)
    upload: Path | None = None


def load_config(args, env_path=None):
    values = {}
    path = env_path if env_path is not None else SKILL_DIR / ".env"
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, separator, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if separator and key in ENV_KEYS:
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                values[key] = value
    values.update({key: os.environ[key] for key in ENV_KEYS if key in os.environ})
    base = values.get("MAXKB_API_BASE", "").rstrip("/")
    try:
        parts = urlsplit(base)
        parts.port
        valid_url = (
            parts.scheme in {"https", "http"}
            and parts.hostname
            and not parts.username
            and not parts.password
            and not parts.query
            and not parts.fragment
            and not re.search(r"[\s\\\x00-\x1f\x7f]", base)
        )
    except ValueError:
        valid_url = False
    if not valid_url:
        raise SkillError("Set MAXKB_API_BASE to the admin API URL, e.g. https://maxkb.example/admin/api")
    key = values.get("MAXKB_USER_API_KEY", "")
    if (key or not args.dry_run) and not re.fullmatch(r"user-[A-Za-z0-9._-]+", key):
        raise SkillError("Set MAXKB_USER_API_KEY to a user- key; chat/application keys cannot maintain knowledge")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        raise SkillError("--timeout must be a finite positive number of seconds")
    return Config(
        base,
        key,
        args.workspace_id or values.get("MAXKB_WORKSPACE_ID", ""),
        args.knowledge_id or values.get("MAXKB_KNOWLEDGE_ID", ""),
        args.timeout,
    )


def resource_id(value, label):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value or ""):
        raise SkillError(f"Provide {label} as an ID, not a name or URL")
    return value


def uploaded_file_ids(ids):
    if not isinstance(ids, list) or not ids:
        raise SkillError("file_id_list must be a nonempty list of uploaded file UUIDs")
    try:
        normalized = [str(uuid.UUID(value)) for value in ids]
    except (ValueError, TypeError, AttributeError) as exc:
        raise SkillError("file_id_list must contain uploaded file UUIDs") from exc
    if len(set(normalized)) != len(normalized):
        raise SkillError("file_id_list must not contain duplicates")
    return normalized


def read_payload(args):
    if (args.resource, args.action) not in FIELDS:
        return None
    if getattr(args, "file_id", None):
        data = {"file_id_list": args.file_id}
    else:
        try:
            raw = sys.stdin.read() if args.input == "-" else Path(args.input).expanduser().read_text(encoding="utf-8")
            data = json.loads(raw)
        except (ValueError, OSError) as exc:
            raise SkillError("--input must be a readable UTF-8 JSON object file, or - for stdin") from exc
    if not isinstance(data, dict) or not data:
        raise SkillError("--input must contain a nonempty JSON object")
    allowed, required = FIELDS[(args.resource, args.action)]
    if data.keys() - allowed:
        raise SkillError(f"Unsupported fields: {', '.join(sorted(data.keys() - allowed))}")
    if any(name not in data or data[name] is None for name in required):
        raise SkillError(f"Required fields: {', '.join(sorted(required))}")
    if "file_id_list" in data:
        data["file_id_list"] = uploaded_file_ids(data["file_id_list"])
    # Reject NaN/Infinity before sending requests (the JSON decoder otherwise accepts them).
    try:
        json.dumps(data, allow_nan=False)
    except ValueError as exc:
        raise SkillError("JSON numbers must be finite") from exc
    return data


def make_plan(args, config):
    if args.resource == "file":
        path = Path(args.path).expanduser().resolve()
        if not path.is_file():
            raise SkillError("Upload path must be a readable file")
        return Plan("POST", "/oss/file", upload=path)
    workspace = f"/workspace/{resource_id(config.workspace_id, '--workspace-id or MAXKB_WORKSPACE_ID')}"
    root = workspace + "/knowledge"
    payload = read_payload(args)
    if args.resource == "knowledge":
        if args.action == "list":
            query = {"name": args.name} if args.name is not None else {}
            if args.folder_id:
                query["folder_id"] = resource_id(args.folder_id, "--folder-id")
            return Plan("GET", root, query=query)
        if args.action == "models":
            return Plan("GET", workspace + "/model_list", query={"model_type": "EMBEDDING"})
        if args.action == "create":
            return Plan("POST", root + "/base", payload)
    root += "/" + resource_id(config.knowledge_id, "--knowledge-id or MAXKB_KNOWLEDGE_ID")
    if (args.resource, args.action) in FILE_ROUTES:
        method, suffix = FILE_ROUTES[args.resource, args.action]
        return Plan(method, root + suffix, payload)
    if args.resource == "knowledge" and args.action == "hit-test":
        if not args.query.strip() and not args.image_file_id:
            raise SkillError("Provide --query or --image-file-id")
        if not 1 <= args.top_number <= 10000 or not 0 <= args.similarity <= 2:
            raise SkillError("Provide top-number in 1..10000 and similarity in 0..2")
        body = {
            "query_text": args.query,
            "top_number": args.top_number,
            "similarity": args.similarity,
            "search_mode": args.mode,
        }
        if args.image_file_id:
            if args.mode == "keywords" or len(args.image_file_id) > 10:
                raise SkillError("Image queries support up to 10 images with embedding or blend mode")
            body["image_list"] = [{"file_id": item} for item in uploaded_file_ids(args.image_file_id)]
        return Plan("POST", root + "/hit_test", body)
    if args.resource in {"document", "image", "paragraph"}:
        root += "/document"
        if args.resource == "paragraph":
            root += f"/{resource_id(args.document_id, '--document-id')}/paragraph"
        if args.action == "list":
            if args.page < 1 or args.page_size < 1:
                raise SkillError("--page and --page-size must be positive")
            query = {"resource_type": "image"} if args.resource == "image" else {}
            if args.resource in {"document", "image"} and args.name is not None:
                query["name"] = args.name
            return Plan("GET", f"{root}/{args.page}/{args.page_size}", query=query)
        if args.action in {"get", "update", "delete", "refresh"}:
            root += "/" + resource_id(args.id, "--id")
        if args.action == "refresh":
            return Plan("PUT", root + "/refresh", {"state_list": args.state or list("012345n")})
    method = {"get": "GET", "create": "POST", "update": "PUT", "delete": "DELETE"}[args.action]
    return Plan(method, root, payload)


def model_summaries(data):
    # Keep the CLI's flat list and never expose credentials or provider settings.
    fields = ("id", "name", "model_name", "model_type", "provider", "status")
    result = []
    for group, source in (("shared_model", "shared"), ("model", "workspace")):
        models = data.get(group) if isinstance(data, dict) else None
        if not isinstance(models, list) or not all(isinstance(model, dict) for model in models):
            raise SkillError("Expected model and shared_model lists from the workspace model API")
        for model in models:
            summary = {key: model[key] for key in fields if key in model}
            result.append({**summary, "source": source})
    return result


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirected request must never forward a user key or silently change a write's method.
        return None


def multipart(path):
    boundary = "maxkb-" + uuid.uuid4().hex
    filename = path.name.replace('"', "_").replace("\\", "_").replace("\r", "_").replace("\n", "_")
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    prefix = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8")
    return prefix + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


class Client:
    def __init__(self, config):
        self.config = config
        self.opener = build_opener(NoRedirect())

    def url(self, plan):
        url = self.config.api_base + plan.path
        return url + ("?" + urlencode(plan.query) if plan.query else "")

    def execute(self, plan):
        # Hand-built plans can otherwise send the same uploaded files to guessed endpoints.
        route = re.fullmatch(r"/workspace/[^/]+/knowledge/[^/]+(/.*)", plan.path)
        if route:
            suffix = route[1].rstrip("/")
            if suffix in {"/image", "/document/image"} or suffix.startswith("/image/"):
                raise SkillError(IMAGE_HELP)
            if isinstance(plan.payload, dict) and "file_id_list" in plan.payload:
                if (plan.method, suffix) not in FILE_ROUTES.values():
                    raise SkillError(f"Unsupported file import request. {IMAGE_HELP}")
        headers = {"Authorization": f"Bearer {self.config.api_key}", "Accept": "application/json"}
        body = None
        if plan.upload is not None:
            body, headers["Content-Type"] = multipart(plan.upload)
        elif plan.payload is not None:
            body = json.dumps(plan.payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(self.url(plan), data=body, headers=headers, method=plan.method)
        try:
            with self.opener.open(request, timeout=self.config.timeout) as response:
                raw = response.read()
        except HTTPError as exc:
            with exc:
                try:
                    error_body = exc.read()
                except (HTTPException, OSError):
                    error_body = b""
            message = ""
            try:
                error = json.loads(error_body)
                if isinstance(error, dict):
                    message = str(error.get("message", ""))[:1500]
            except (ValueError, UnicodeError):
                pass
            if 300 <= exc.code < 400:
                message = "Redirect refused; set MAXKB_API_BASE to the final admin API address"
            raise SkillError(
                f"HTTP {exc.code}: {message or 'Request failed'}; verify state before retrying writes"
            ) from exc
        except (URLError, OSError, HTTPException) as exc:
            raise SkillError(
                "Network request failed; no automatic retry. A write may have completed; query its state first"
            ) from exc
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise SkillError(
                "Expected JSON from the admin API; verify API address and write state before retrying"
            ) from exc
        if not isinstance(result, dict) or "code" not in result:
            raise SkillError("Unexpected API envelope; expected code/message/data. Verify write state before retrying")
        if result["code"] != 200:
            raise SkillError(f"MaxKB code {result['code']}: {str(result.get('message', 'Request failed'))[:1500]}")
        if "data" not in result:
            raise SkillError("API returned no data field; verify write state before retrying")
        data = result["data"]
        if plan.upload is not None:
            match = re.fullmatch(r"\./oss/file/([0-9a-fA-F-]{36})", data or "") if isinstance(data, str) else None
            try:
                file_id = str(uuid.UUID(match[1])) if match else None
            except ValueError:
                file_id = None
            if not file_id:
                raise SkillError(
                    "Upload succeeded but its file ID could not be parsed; do not automatically upload again"
                )
            data = {"file_id": file_id, "file_url": data}
            if plan.upload.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".bmp"}:
                data["image_commands"] = {
                    "preview": f"image preview --file-id {file_id}",
                    "import": f"image import --file-id {file_id}",
                }
        return data


def parser():
    root = argparse.ArgumentParser(description=__doc__, epilog=IMAGE_HELP)
    root.add_argument("--workspace-id", help="Overrides MAXKB_WORKSPACE_ID")
    root.add_argument("--knowledge-id", help="Overrides MAXKB_KNOWLEDGE_ID")
    root.add_argument("--timeout", type=float, default=60, help="Request timeout in seconds (default: 60)")
    root.add_argument("--dry-run", action="store_true", help="Print request plan without making network calls")
    groups = root.add_subparsers(dest="resource", required=True)
    actions = {
        "knowledge": ["list", "get", "create", "update", "delete", "models", "hit-test"],
        "document": ["list", "get", "create", "update", "delete", "split", "import", "refresh"],
        "image": ["list", "preview", "import"],
        "paragraph": ["list", "get", "create", "update", "delete"],
        "file": ["upload"],
    }
    for resource, names in actions.items():
        group = groups.add_parser(resource, description=IMAGE_HELP if resource == "image" else None)
        verbs = group.add_subparsers(dest="action", required=True)
        for name in names:
            command = verbs.add_parser(name)
            if resource == "image" and name in {"preview", "import"}:
                source = command.add_mutually_exclusive_group(required=True)
                source.add_argument("--file-id", action="append", help="Uploaded image UUID (repeat for a batch)")
                source.add_argument("--input", help="JSON object file, or - for stdin")
            elif (resource, name) in FIELDS:
                command.add_argument("--input", required=True, help="JSON object file, or - for stdin")
            if resource == "paragraph":
                command.add_argument("--document-id", required=True)
            if resource in {"document", "paragraph"} and name in {"get", "update", "delete", "refresh"}:
                command.add_argument("--id", required=True)
            if name == "list":
                if resource in {"knowledge", "document", "image"}:
                    command.add_argument("--name")
                if resource == "knowledge":
                    command.add_argument("--folder-id")
                else:
                    command.add_argument("--page", type=int, default=1)
                    command.add_argument("--page-size", type=int, default=50)
            if name == "hit-test":
                command.add_argument("--query", default="")
                command.add_argument("--image-file-id", action="append", help="Query image UUID (repeat up to 10)")
                command.add_argument("--top-number", type=int, default=5)
                command.add_argument("--similarity", type=float, default=0)
                command.add_argument("--mode", choices=["embedding", "keywords", "blend"], default="embedding")
            if name == "refresh":
                command.add_argument(
                    "--state", action="append", choices=list("012345n"), help="Repeat to filter task states"
                )
            if name == "upload":
                command.add_argument("path")
    return root


def emit(value, key="", stream=None):
    output = json.dumps(value, ensure_ascii=False, indent=2)
    if key:
        output = output.replace(key, "[REDACTED]")
    print(output, file=stream or sys.stdout)


def main(argv=None):
    args = parser().parse_args(argv)
    config = None
    try:
        config = load_config(args)
        plan = make_plan(args, config)
        client = Client(config)
        if args.dry_run:
            result = {"dry_run": True, "method": plan.method, "url": client.url(plan), "body": plan.payload}
            if plan.upload:
                result["upload"] = {"path": str(plan.upload), "size": plan.upload.stat().st_size}
        else:
            data = client.execute(plan)
            if args.resource == "knowledge" and args.action == "models":
                data = model_summaries(data)
            result = {"ok": True, "data": data}
        emit(result, config.api_key)
        return 0
    except (SkillError, OSError, UnicodeError) as exc:
        key = config.api_key if config else os.environ.get("MAXKB_USER_API_KEY", "")
        emit({"ok": False, "error": str(exc)}, key, sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
