import argparse
import atexit
import base64
import contextlib
import ctypes
import difflib
import hashlib
import inspect
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
try:
    import termios
except ImportError:  # pragma: no cover
    termios = None
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

# Silence noisy MCP SDK session termination INFO logs ("Terminating session: None")
for _logger_name in (
    "mcp",
    "mcp.server.streamable_http",
    "mcp.server.streamable_http_manager",
    "uvicorn.access",
):
    logging.getLogger(_logger_name).setLevel(logging.WARNING)

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ImageContent, TextContent, ToolAnnotations
from starlette.applications import Starlette

import fs_ops
import ui

VERSION = "3.11"
BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
NGROK_CONFIG_PATH = BASE_DIR / ".ngrok.yml"
NGROK_BIN_PATH = BASE_DIR / "bin" / "ngrok"
HISTORY_FILE = BASE_DIR / ".cli_history"
DEFAULT_PORT = 8765

MAX_READ_CHARS = 200_000
MAX_BATCH_READ_CHARS = 200_000
MAX_SEARCH_FILE_BYTES = 500_000
MAX_SEARCH_RESULTS = 30
MAX_LIST_ENTRIES = 200
MAX_BODY_INSPECT_BYTES = 262_144
MAX_REQUEST_BODY_BYTES = 5 * 1024 * 1024

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
BRIDGE_WRITE_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
WRITE_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)

state_lock = threading.RLock()
state = {
    "root": None,
    "writable": False,
    "paused": False,
    "block_secrets": True,
    "respect_gitignore": True,
    "bridge_enabled": True,
    "autostop_minutes": 0,
    "last_activity": time.time(),
    "tunnel_url": None,
    "tunnel_ready": False,
    "started_at": time.time(),
}

mount_manager = fs_ops.MountManager()
agent_bridge = fs_ops.AgentBridge()
change_history = fs_ops.ChangeHistory()
theme = ui.Theme()
console = ui.ConsoleManager(theme)


class MetricsTracker:
    """Thread-safe request, tool-usage, and audit-log tracker."""

    def __init__(self, max_logs: int = 100):
        self._lock = threading.Lock()
        self.started_at = time.time()
        self.total_requests = 0
        self.error_count = 0
        self.bytes_sent = 0
        self.last_origin: str | None = None
        self.tool_counts: dict[str, int] = {}
        self.logs: deque[dict] = deque(maxlen=max_logs)

    def record(
        self,
        method: str,
        action: str,
        status: int | str,
        duration_ms: int,
        bytes_sent: int = 0,
        origin: str | None = None,
    ) -> None:
        with self._lock:
            self.total_requests += 1
            if isinstance(status, int) and status >= 400:
                self.error_count += 1
            self.bytes_sent += max(0, bytes_sent)
            if origin:
                self.last_origin = origin
            if action.startswith("tools/call:"):
                tool_name = action.split(":", 1)[1]
                self.tool_counts[tool_name] = self.tool_counts.get(tool_name, 0) + 1
            self.logs.append({
                "time": datetime.now().strftime("%H:%M:%S"),
                "method": method,
                "action": action,
                "status": status,
                "duration_ms": duration_ms,
            })

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "uptime_seconds": time.time() - self.started_at,
                "total_requests": self.total_requests,
                "error_count": self.error_count,
                "bytes_sent": self.bytes_sent,
                "last_origin": self.last_origin,
                "tool_counts": dict(self.tool_counts),
            }

    def recent_logs(self) -> list[dict]:
        with self._lock:
            return list(self.logs)


metrics = MetricsTracker()


def touch_activity() -> None:
    with state_lock:
        state["last_activity"] = time.time()


def write_private_file(path: Path, content: str) -> None:
    """Write text to a file and restrict permissions to owner read/write (0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
    finally:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def normalize_hostname(raw: str) -> str:
    host = raw.strip()
    host = re.sub(r"^https?://", "", host, flags=re.IGNORECASE)
    host = host.split("/", 1)[0].strip()
    return host


def find_ngrok_bin() -> str | None:
    if NGROK_BIN_PATH.is_file() and os.access(NGROK_BIN_PATH, os.X_OK):
        return str(NGROK_BIN_PATH)
    return shutil.which("ngrok")


def save_config(cfg: dict) -> None:
    write_private_file(CONFIG_PATH, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    token = str(cfg.get("ngrok_authtoken", "")).strip()
    if token:
        yaml_content = f'version: "2"\nauthtoken: {json.dumps(token)}\nweb_addr: false\n'
        write_private_file(NGROK_CONFIG_PATH, yaml_content)


def load_or_init_config() -> dict:
    defaults = {
        "secret_token": secrets.token_urlsafe(24),
        "port": DEFAULT_PORT,
        "ngrok_domain": "",
        "ngrok_authtoken": "",
        "recent_folders": [],
        "block_secrets": True,
        "respect_gitignore": True,
        "profiles": {},
        "bridge_enabled": True,
        "autostop_minutes": 0,
    }

    if CONFIG_PATH.exists():
        try:
            loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                changed = False
                for k, v in defaults.items():
                    if k not in loaded or (k == "secret_token" and not loaded[k]):
                        loaded[k] = v
                        changed = True
                if changed:
                    save_config(loaded)
                else:
                    token = str(loaded.get("ngrok_authtoken", "")).strip()
                    if token and not NGROK_CONFIG_PATH.exists():
                        yaml_content = f'version: "2"\nauthtoken: {json.dumps(token)}\nweb_addr: false\n'
                        write_private_file(NGROK_CONFIG_PATH, yaml_content)
                return loaded
        except (OSError, json.JSONDecodeError):
            pass

    save_config(defaults)
    return defaults


def record_recent_folder(cfg: dict, folder: Path) -> None:
    resolved = str(folder.resolve())
    recents = [str(p) for p in cfg.get("recent_folders", []) if isinstance(p, str)]
    recents = [p for p in recents if p != resolved]
    recents.insert(0, resolved)
    cfg["recent_folders"] = recents[:10]
    save_config(cfg)


def run_setup_wizard(cfg: dict) -> dict:
    print("\n" + "=" * 64)
    print("راه‌اندازی لینک ثابت و رایگان با ngrok (بدون نیاز به کارت بانکی یا خرید دامنه)")
    print("=" * 64)
    print("مراحل داخل سایت ngrok:")
    print("  1. ثبت‌نام رایگان (مثلاً با اکانت Google یا GitHub) در:")
    print("     https://dashboard.ngrok.com/signup")
    print("  2. در منوی سمت چپ بخش Your Authtoken، توکن خود را کپی کنید.")
    print("  3. در بخش Domains، دکمه New Domain (یا Create Domain) را بزنید")
    print("     تا یک دامنه ثابت رایگان (مثل xxx.ngrok-free.app یا .dev) بسازد.\n")

    current_token = cfg.get("ngrok_authtoken", "")
    token_hint = "تنظیم شده (برای حفظ Enter بزنید)" if current_token else "خالی"
    raw_token = input(f"ngrok Authtoken [{token_hint}]: ").strip()
    if raw_token:
        parts = raw_token.split()
        cfg["ngrok_authtoken"] = parts[-1] if parts else raw_token

    current_host = cfg.get("ngrok_domain", "")
    host_prompt = f"دامنه ثابت ngrok (مثلاً my-mcp.ngrok-free.app) [{current_host or 'خالی'}]: "
    raw_host = input(host_prompt).strip()
    if raw_host:
        cfg["ngrok_domain"] = normalize_hostname(raw_host)

    raw_port = input(f"پورت محلی [{cfg.get('port', DEFAULT_PORT)}]: ").strip()
    if raw_port.isdigit():
        cfg["port"] = int(raw_port)

    save_config(cfg)
    print(f"\nتنظیمات با امنیت بالا (0600) در {CONFIG_PATH} ذخیره شد.")
    if cfg.get("ngrok_domain"):
        print(f"لینک دائمی MCP شما: https://{cfg['ngrok_domain']}/mcp/{cfg['secret_token']}")
    print("=" * 64 + "\n")
    return cfg


def create_mcp_server() -> MCPServer:
    return MCPServer(
        "local-storage-sharing-mcp",
        instructions=(
            "Provides secure access to one or more mounted folders and single files. "
            "Start with get_workspace_info, get_directory_tree, or list_files to explore mounted paths. "
            "Use read_agent_chat to inspect the active local coding agent conversation, or read_chat_log for a specific file. "
            "Use bridge_read and bridge_reply to exchange review messages with the local coding agent even when project files are read-only."
        ),
    )


def create_local_mcp_server() -> MCPServer:
    return MCPServer(
        "local-storage-sharing-bridge-local",
        instructions=(
            "Localhost-only two-way review bridge to your online AI reviewer (ChatGPT / Claude / Gemini). "
            "Use reviewer_attach_chat to share your active chat transcript, reviewer_ask to send a review request + git diff, "
            "reviewer_read to check existing replies, and reviewer_wait to block until the reviewer replies."
        ),
    )


mcp = create_mcp_server()
local_mcp = create_local_mcp_server()


def detect_mcp_route(app, secret_path: str) -> str:
    paths = [
        getattr(r, "path", None)
        for r in getattr(app, "routes", [])
        if isinstance(getattr(r, "path", None), str)
    ]
    if secret_path in paths:
        return secret_path
    if "/mcp" in paths:
        return "/mcp"
    for p in paths:
        if "mcp" in p:
            return p
    return paths[0] if paths else "/mcp"


class MCPHttpMiddleware:
    """Universal HTTP/CORS/Stateless-MCP middleware with Pause kill-switch, size cap & live metrics."""

    DEFAULT_ALLOW_HEADERS = (
        "Content-Type, Accept, Authorization, Mcp-Session-Id, Mcp-Protocol-Version, Last-Event-ID"
    )
    EXPOSE_HEADERS = "Mcp-Session-Id, Mcp-Protocol-Version"

    PROXY_HEADERS = {
        b"x-forwarded-for",
        b"x-forwarded-host",
        b"x-forwarded-proto",
        b"cf-connecting-ip",
        b"cf-ray",
        b"forwarded",
    }
    LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "[::1]", "::1", "testserver"}
    LOCAL_CLIENT_IPS = {"127.0.0.1", "::1", "testclient"}

    def __init__(self, app, secret_path: str, target_path: str, local_path: str = "/local"):
        self.app = app
        self.secret_path = secret_path.rstrip("/")
        self.target_path = target_path
        self.local_path = local_path.rstrip("/")

    @staticmethod
    def _get_header(headers: list[tuple[bytes, bytes]], name: bytes) -> str | None:
        target = name.lower()
        for k, v in headers:
            if k.lower() == target:
                return v.decode("latin-1", errors="ignore")
        return None

    @classmethod
    def _is_strict_localhost(cls, scope: dict, req_headers: list[tuple[bytes, bytes]]) -> bool:
        client = scope.get("client")
        client_ip = str(client[0]) if isinstance(client, (list, tuple)) and client else ""
        if client_ip not in cls.LOCAL_CLIENT_IPS:
            return False
        for k, _ in req_headers:
            if k.lower() in cls.PROXY_HEADERS:
                return False
        host_val = (cls._get_header(req_headers, b"host") or "").strip().lower()
        if not host_val:
            return False
        if host_val.startswith("["):
            host_only = host_val.split("]", 1)[0] + "]"
        else:
            host_only = host_val.split(":", 1)[0]
        return host_only in cls.LOCAL_HOSTNAMES

    def _cors_headers(self, req_headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
        origin = self._get_header(req_headers, b"origin")
        req_allow_headers = self._get_header(req_headers, b"access-control-request-headers")
        allow_origin = origin if origin else "*"
        allow_headers = req_allow_headers if req_allow_headers else self.DEFAULT_ALLOW_HEADERS
        return [
            (b"access-control-allow-origin", allow_origin.encode("latin-1")),
            (b"access-control-allow-methods", b"POST, GET, DELETE, OPTIONS"),
            (b"access-control-allow-headers", allow_headers.encode("latin-1")),
            (b"access-control-expose-headers", self.EXPOSE_HEADERS.encode("latin-1")),
            (b"access-control-max-age", b"86400"),
            (b"vary", b"Origin"),
        ]

    @staticmethod
    async def _send_simple(send, status: int, body: bytes, content_type: str, extra_headers=None):
        headers = [
            (b"content-type", content_type.encode("latin-1")),
            (b"content-length", str(len(body)).encode("latin-1")),
        ]
        if extra_headers:
            headers.extend(extra_headers)
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    def _extract_rpc_label(body: bytes) -> str:
        if not body or len(body) > MAX_BODY_INSPECT_BYTES:
            return "POST"
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return "POST"
        if isinstance(data, list) and data:
            data = data[0]
        if not isinstance(data, dict):
            return "POST"
        rpc_method = data.get("method", "?")
        params = data.get("params")
        if rpc_method == "tools/call" and isinstance(params, dict) and params.get("name"):
            return f"tools/call:{params['name']}"
        return str(rpc_method)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        touch_activity()
        t_start = time.perf_counter()
        method = scope.get("method", "?").upper()
        raw_req_path = scope.get("path", "")
        req_path = raw_req_path.rstrip("/")
        req_headers = list(scope.get("headers", []))
        origin = self._get_header(req_headers, b"origin")
        cors = self._cors_headers(req_headers)

        is_local_req = req_path == self.local_path
        is_remote_req = req_path == self.secret_path

        if is_local_req and not self._is_strict_localhost(scope, req_headers):
            await self._send_simple(send, 404, b"Not Found", "text/plain", cors)
            ms = int((time.perf_counter() - t_start) * 1000)
            metrics.record(method, "/local(blocked-nonlocal)", 404, ms, 9, origin)
            console.log_event(method, "/local (blocked external)", 404, ms)
            return

        if not is_local_req and not is_remote_req:
            await self._send_simple(send, 404, b"Not Found", "text/plain", cors)
            ms = int((time.perf_counter() - t_start) * 1000)
            if raw_req_path != "/favicon.ico":
                note = "(OAuth discovery probe)" if raw_req_path.startswith("/.well-known") else ""
                metrics.record(method, raw_req_path, 404, ms, 9, origin)
                console.log_event(method, raw_req_path, 404, ms, note)
            return

        if method == "OPTIONS":
            await self._send_simple(send, 204, b"", "text/plain", cors)
            return

        if method == "GET":
            body = json.dumps({
                "error": "Method Not Allowed: Server operates in stateless mode; use HTTP POST."
            }).encode("utf-8")
            await self._send_simple(
                send,
                405,
                body,
                "application/json",
                cors + [(b"allow", b"POST, OPTIONS")],
            )
            ms = int((time.perf_counter() - t_start) * 1000)
            metrics.record("GET", "GET(SSE-probe)", 405, ms, len(body), origin)
            console.log_event("GET", "stateless-probe", 405, ms)
            return

        if is_remote_req:
            with state_lock:
                is_paused = bool(state.get("paused", False))

            if is_paused:
                body = json.dumps({
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32000,
                        "message": "Server is temporarily paused by the user. Resume in CLI to continue.",
                    },
                }).encode("utf-8")
                await self._send_simple(send, 503, body, "application/json", cors)
                ms = int((time.perf_counter() - t_start) * 1000)
                metrics.record(method, "paused", 503, ms, len(body), origin)
                console.log_event(method, "PAUSED", 503, ms)
                return

        new_scope = dict(scope)
        desired_target = self.local_path if is_local_req else self.target_path
        if raw_req_path != desired_target:
            new_scope["path"] = desired_target
            new_scope["raw_path"] = desired_target.encode("utf-8")

        accept_val = (self._get_header(req_headers, b"accept") or "").lower()
        needs_accept_fix = method == "POST" and (
            not accept_val
            or ("application/json" not in accept_val and "*/*" not in accept_val and "application/*" not in accept_val)
        )
        updated_headers = []
        for k, v in req_headers:
            if k.lower() == b"accept" and needs_accept_fix:
                continue
            updated_headers.append((k, v))
        if needs_accept_fix:
            updated_headers.append((b"accept", b"application/json, text/event-stream"))
        new_scope["headers"] = updated_headers

        rpc_label = method
        downstream_receive = receive
        if method == "POST":
            chunks = []
            total_bytes = 0
            while True:
                msg = await receive()
                if msg["type"] == "http.request":
                    chunk = msg.get("body", b"")
                    total_bytes += len(chunk)
                    if total_bytes > MAX_REQUEST_BODY_BYTES:
                        err_body = json.dumps({
                            "error": f"Payload Too Large: exceeds {MAX_REQUEST_BODY_BYTES} bytes."
                        }).encode("utf-8")
                        await self._send_simple(send, 413, err_body, "application/json", cors)
                        ms = int((time.perf_counter() - t_start) * 1000)
                        metrics.record(method, "oversized-body", 413, ms, len(err_body), origin)
                        console.log_event(method, "oversized-body", 413, ms)
                        return
                    chunks.append(chunk)
                    if not msg.get("more_body", False):
                        break
                elif msg["type"] == "http.disconnect":
                    break

            full_body = b"".join(chunks)
            rpc_label = self._extract_rpc_label(full_body)
            sent_body = False

            async def replay_receive():
                nonlocal sent_body
                if not sent_body:
                    sent_body = True
                    return {"type": "http.request", "body": full_body, "more_body": False}
                return await receive()

            downstream_receive = replay_receive

        status_holder = {"code": "?"}
        bytes_holder = {"count": 0}
        cors_names = {k.lower() for k, _ in cors}

        async def cors_logging_send(message):
            if message["type"] == "http.response.start":
                status_holder["code"] = message["status"]
                existing = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() not in cors_names
                ]
                message = {**message, "headers": existing + cors}
            elif message["type"] == "http.response.body":
                bytes_holder["count"] += len(message.get("body", b""))
            await send(message)

        try:
            await self.app(new_scope, downstream_receive, cors_logging_send)
        finally:
            ms = int((time.perf_counter() - t_start) * 1000)
            code = status_holder["code"]
            log_label = f"[LOCAL] {rpc_label}" if is_local_req else rpc_label
            metrics.record(method, log_label, code, ms, bytes_holder["count"], origin)
            note = f"(Origin: {origin})" if isinstance(code, int) and code >= 400 and origin else ""
            console.log_event(method, log_label, code, ms, note)


def build_http_app(
    server: MCPServer,
    secret_path: str,
    local_server: MCPServer | None = None,
    local_path: str = "/local",
):
    if local_server is None:
        local_server = local_mcp

    def _make_sub_app(srv: MCPServer, route_path: str):
        app_fn = srv.streamable_http_app
        app_params = inspect.signature(app_fn).parameters
        kwargs = {}
        for key, val in {
            "stateless_http": True,
            "json_response": True,
            "transport_security": TransportSecuritySettings(enable_dns_rebinding_protection=False),
        }.items():
            if key in app_params:
                kwargs[key] = val
        if "streamable_http_path" in app_params:
            kwargs["streamable_http_path"] = route_path
        elif "path" in app_params:
            kwargs["path"] = route_path
        return app_fn(**kwargs)

    remote_app = _make_sub_app(server, secret_path)
    target_route = detect_mcp_route(remote_app, secret_path)
    local_app = _make_sub_app(local_server, local_path)

    @contextlib.asynccontextmanager
    async def combined_lifespan(app):
        async with remote_app.router.lifespan_context(remote_app), local_app.router.lifespan_context(local_app):
            yield

    combined_app = Starlette(
        routes=[*remote_app.routes, *local_app.routes],
        lifespan=combined_lifespan,
    )
    return (
        MCPHttpMiddleware(combined_app, secret_path=secret_path, target_path=target_route, local_path=local_path),
        target_route,
    )


def build_tunnel_env() -> dict:
    env = os.environ.copy()
    for var in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "ftp_proxy",
    ):
        env.pop(var, None)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    return env


def _sync_legacy_state_to_mounts() -> None:
    """Keep MountManager synced if external code/tests set state['root'] directly."""
    with state_lock:
        root = state.get("root")
        mounts = mount_manager.list_mounts()
        if root is not None:
            resolved = Path(root).resolve()
            if not mounts:
                mount_manager.add(resolved, mode="rw" if state.get("writable") else "ro")
            elif len(mounts) == 1 and mounts[0].path != resolved:
                mount_manager.set_primary(resolved, mode="rw" if state.get("writable") else "ro")


def _get_flags() -> tuple[bool, bool, bool]:
    _sync_legacy_state_to_mounts()
    with state_lock:
        writable = bool(state.get("writable", False))
        block_secrets = bool(state.get("block_secrets", True))
        respect_gitignore = bool(state.get("respect_gitignore", True))
    return writable, block_secrets, respect_gitignore


def _is_mount_writable(mount: fs_ops.MountEntry) -> bool:
    mounts = mount_manager.list_mounts()
    if mount.mode == "rw":
        return True
    if len(mounts) <= 1:
        with state_lock:
            return bool(state.get("writable", False))
    return False


def unmount_all_mounts() -> list[str]:
    """Detach every active mount so nothing stays shared after the server stops."""
    mounts = mount_manager.list_mounts()
    labels = [f"{m.alias} ({m.kind}, {m.mode.upper()}) -> {m.path}" for m in mounts]
    mount_manager.clear()
    with state_lock:
        state["root"] = None
        state["writable"] = False
    return labels


def resolve_safe(rel_path: str = ".", *, block_secrets: bool | None = None) -> Path:
    _, default_secrets, _ = _get_flags()
    if block_secrets is None:
        block_secrets = default_secrets
    _mount, target = mount_manager.resolve(rel_path, block_secrets=block_secrets)
    if target is None:
        raise ValueError("Path '.' refers to the multi-mount virtual root.")
    return target


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def get_workspace_info() -> str:
    """Get active shared folders/files, per-mount modes (ro/rw), protections, and Agent Bridge status."""
    try:
        writable, block_secrets, respect_gitignore = _get_flags()
        mounts = mount_manager.list_mounts()
        if not mounts:
            return "No folder or file is currently shared."

        b_info = agent_bridge.info()
        if len(mounts) == 1 and mounts[0].kind == "dir":
            m = mounts[0]
            count = 0
            for entry in m.path.iterdir():
                try:
                    resolved = entry.resolve()
                except OSError:
                    continue
                if not resolved.is_relative_to(m.path):
                    continue
                rel = resolved.relative_to(m.path).as_posix()
                if fs_ops.rel_is_excluded(rel, m.excluded):
                    continue
                if fs_ops.gitignore_matcher.is_ignored(m.path, rel, resolved.is_dir(), respect_gitignore):
                    continue
                if block_secrets and fs_ops.is_secret_path(rel):
                    continue
                count += 1
            mode = "read-write" if _is_mount_writable(m) else "read-only"
            is_git = (m.path / ".git").exists()
            excl_note = f" | Unmounted paths: {len(m.excluded)}" if m.excluded else ""
            return (
                f"Shared folder: {m.path.name} | Mode: {mode} | Top-level items: {count} | "
                f"Secret Shield: {'on' if block_secrets else 'off'} | "
                f".gitignore filter: {'on' if respect_gitignore else 'off'} | "
                f"Git repo: {'yes' if is_git else 'no'} | "
                f"Agent Bridge: {'on' if b_info['enabled'] else 'off'} ({b_info['count']} msgs)"
                f"{excl_note}"
            )

        lines = [
            f"Multi-Mount Workspace ({len(mounts)} mounts) | "
            f"Secret Shield: {'on' if block_secrets else 'off'} | "
            f".gitignore: {'on' if respect_gitignore else 'off'} | "
            f"Agent Bridge: {'on' if b_info['enabled'] else 'off'} ({b_info['count']} msgs)"
        ]
        for m in mounts:
            m_mode = "read-write" if _is_mount_writable(m) else "read-only"
            excl_note = f" ({len(m.excluded)} excluded)" if m.excluded else ""
            lines.append(f"- {m.alias}/ [{m.kind}, {m_mode}] -> {m.path.name}{excl_note}")
        return "\n".join(lines)
    except (ValueError, PermissionError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def list_files(subpath: str = ".", recursive: bool = False, max_entries: int = MAX_LIST_ENTRIES) -> str:
    """List files and subdirectories across mounted folders/files, respecting .gitignore and Secret Shield."""
    try:
        _, block_secrets, respect_gitignore = _get_flags()
        mounts = mount_manager.list_mounts()
        if not mounts:
            return "Error: No folder or file is currently shared."

        mount, target = mount_manager.resolve(subpath, block_secrets=block_secrets)
        limit = max(1, min(int(max_entries), 500))
        items: list[str] = []

        # Virtual multi-mount root
        if mount is None or target is None:
            if not recursive:
                for m in mounts:
                    tag = "[DIR] " if m.kind == "dir" else "[FILE]"
                    mode_tag = "rw" if _is_mount_writable(m) else "ro"
                    if m.kind == "file":
                        try:
                            size = m.path.stat().st_size
                            items.append(f"{tag} {m.alias} ({size} bytes, {mode_tag})")
                        except OSError:
                            items.append(f"{tag} {m.alias} ({mode_tag})")
                    else:
                        items.append(f"{tag} {m.alias}/ ({mode_tag})")
                return "\n".join(items)

            for m in mounts:
                if len(items) >= limit:
                    break
                if m.kind == "file":
                    try:
                        size = m.path.stat().st_size
                        items.append(f"[FILE] {m.alias} ({size} bytes)")
                    except OSError:
                        items.append(f"[FILE] {m.alias}")
                    continue
                for dirpath, dirnames, filenames in os.walk(m.path):
                    cur = Path(dirpath)
                    kept_dirs = []
                    for d in sorted(dirnames):
                        dp = cur / d
                        try:
                            rdp = dp.resolve()
                        except OSError:
                            continue
                        if not rdp.is_relative_to(m.path):
                            continue
                        rel = rdp.relative_to(m.path).as_posix()
                        if fs_ops.rel_is_excluded(rel, m.excluded):
                            continue
                        if fs_ops.gitignore_matcher.is_ignored(m.path, rel, True, respect_gitignore):
                            continue
                        if block_secrets and fs_ops.is_secret_path(rel):
                            continue
                        kept_dirs.append(d)
                        items.append(f"[DIR]  {m.alias}/{rel}")
                        if len(items) >= limit:
                            break
                    dirnames[:] = kept_dirs
                    if len(items) >= limit:
                        break
                    for f in sorted(filenames):
                        fp = cur / f
                        try:
                            rfp = fp.resolve()
                        except OSError:
                            continue
                        if not rfp.is_relative_to(m.path):
                            continue
                        rel = rfp.relative_to(m.path).as_posix()
                        if fs_ops.rel_is_excluded(rel, m.excluded):
                            continue
                        if fs_ops.gitignore_matcher.is_ignored(m.path, rel, False, respect_gitignore):
                            continue
                        if block_secrets and fs_ops.is_secret_path(rel):
                            continue
                        try:
                            size = rfp.stat().st_size
                            items.append(f"[FILE] {m.alias}/{rel} ({size} bytes)")
                        except OSError:
                            items.append(f"[FILE] {m.alias}/{rel}")
                        if len(items) >= limit:
                            break
                    if len(items) >= limit:
                        break
            if len(items) >= limit:
                items.append(f"... (truncated at {limit} entries)")
            return "\n".join(items) if items else "(empty)"

        if mount.kind == "file" or target.is_file():
            size = target.stat().st_size
            return f"[FILE] {mount.alias} ({size} bytes)"

        if not target.is_dir():
            return f"Error: '{subpath}' is not a directory."

        prefix_root = f"{mount.alias}/" if len(mounts) > 1 else ""
        if recursive:
            for dirpath, dirnames, filenames in os.walk(target):
                cur = Path(dirpath)
                kept_dirs = []
                for d in sorted(dirnames):
                    dp = cur / d
                    try:
                        rdp = dp.resolve()
                    except OSError:
                        continue
                    if not rdp.is_relative_to(mount.path):
                        continue
                    rel = rdp.relative_to(mount.path).as_posix()
                    if fs_ops.rel_is_excluded(rel, mount.excluded):
                        continue
                    if fs_ops.gitignore_matcher.is_ignored(mount.path, rel, True, respect_gitignore):
                        continue
                    if block_secrets and fs_ops.is_secret_path(rel):
                        continue
                    kept_dirs.append(d)
                    items.append(f"[DIR]  {prefix_root}{rel}")
                    if len(items) >= limit:
                        break
                dirnames[:] = kept_dirs
                if len(items) >= limit:
                    break
                for f in sorted(filenames):
                    fp = cur / f
                    try:
                        rfp = fp.resolve()
                    except OSError:
                        continue
                    if not rfp.is_relative_to(mount.path):
                        continue
                    rel = rfp.relative_to(mount.path).as_posix()
                    if fs_ops.rel_is_excluded(rel, mount.excluded):
                        continue
                    if fs_ops.gitignore_matcher.is_ignored(mount.path, rel, False, respect_gitignore):
                        continue
                    if block_secrets and fs_ops.is_secret_path(rel):
                        continue
                    try:
                        size = rfp.stat().st_size
                        items.append(f"[FILE] {prefix_root}{rel} ({size} bytes)")
                    except OSError:
                        items.append(f"[FILE] {prefix_root}{rel}")
                    if len(items) >= limit:
                        break
                if len(items) >= limit:
                    break
        else:
            for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
                try:
                    resolved = entry.resolve()
                except OSError:
                    continue
                if not resolved.is_relative_to(mount.path):
                    continue
                rel = resolved.relative_to(mount.path).as_posix()
                is_dir = resolved.is_dir()
                if fs_ops.rel_is_excluded(rel, mount.excluded):
                    continue
                if fs_ops.gitignore_matcher.is_ignored(mount.path, rel, is_dir, respect_gitignore):
                    continue
                if block_secrets and fs_ops.is_secret_path(rel):
                    continue
                if is_dir:
                    items.append(f"[DIR]  {entry.name}")
                else:
                    try:
                        size = resolved.stat().st_size
                        items.append(f"[FILE] {entry.name} ({size} bytes)")
                    except OSError:
                        items.append(f"[FILE] {entry.name}")
                if len(items) >= limit:
                    break

        if len(items) >= limit:
            items.append(f"... (truncated at {limit} entries)")
        return "\n".join(items) if items else "(empty directory)"
    except (ValueError, PermissionError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def get_directory_tree(subpath: str = ".", max_depth: int = 3, max_entries: int = 150) -> str:
    """Return a visual ASCII tree of mounted folders/files (respects .gitignore and Secret Shield)."""
    try:
        _, block_secrets, respect_gitignore = _get_flags()
        mounts = mount_manager.list_mounts()
        if not mounts:
            return "Error: No folder or file is currently shared."

        mount, target = mount_manager.resolve(subpath, block_secrets=block_secrets)
        if mount is None or target is None:
            sections = []
            per_cap = max(20, int(max_entries) // max(1, len(mounts)))
            for m in mounts:
                mode_tag = "rw" if _is_mount_writable(m) else "ro"
                if m.kind == "file":
                    sections.append(f"{m.alias} [FILE, {mode_tag}]")
                else:
                    sections.append(
                        fs_ops.build_directory_tree(
                            m.path,
                            m.path,
                            max_depth=max_depth,
                            max_entries=per_cap,
                            respect_gitignore=respect_gitignore,
                            block_secrets=block_secrets,
                            label_prefix=f"{m.alias} [{mode_tag}]",
                            excluded=m.excluded,
                        )
                    )
            return "\n\n".join(sections)

        if mount.kind == "file" or target.is_file():
            return f"{mount.alias} [FILE]"
        if not target.is_dir():
            return f"Error: '{subpath}' is not a directory."

        prefix = mount.alias if len(mounts) > 1 and target == mount.path else ""
        return fs_ops.build_directory_tree(
            mount.path,
            target,
            max_depth=max_depth,
            max_entries=max_entries,
            respect_gitignore=respect_gitignore,
            block_secrets=block_secrets,
            label_prefix=prefix,
            excluded=mount.excluded,
        )
    except (ValueError, PermissionError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def search_files(pattern: str = "*") -> str:
    """Recursively search for files matching a glob pattern (e.g. '*.py' or '**/*.md') across all mounts."""
    try:
        import fnmatch

        _, block_secrets, respect_gitignore = _get_flags()
        mounts = mount_manager.list_mounts()
        if not mounts:
            return "Error: No folder or file is currently shared."

        clean_pat = (pattern or "*").strip().replace("\\", "/").lstrip("/") or "*"
        if clean_pat.startswith("**/"):
            clean_pat = clean_pat[3:] or "*"

        multi = len(mounts) > 1
        matches: list[str] = []

        for m in mounts:
            if len(matches) >= MAX_LIST_ENTRIES:
                break
            if m.kind == "file":
                if fnmatch.fnmatch(m.alias, clean_pat) or fnmatch.fnmatch(m.path.name, clean_pat):
                    matches.append(m.alias)
                continue

            for p in m.path.rglob(clean_pat):
                try:
                    rp = p.resolve()
                except OSError:
                    continue
                if not rp.is_relative_to(m.path):
                    continue
                rel = rp.relative_to(m.path).as_posix()
                if rel in ("", "."):
                    continue
                if fs_ops.rel_is_excluded(rel, m.excluded):
                    continue
                if fs_ops.gitignore_matcher.is_ignored(m.path, rel, rp.is_dir(), respect_gitignore):
                    continue
                if block_secrets and fs_ops.is_secret_path(rel):
                    continue
                matches.append(f"{m.alias}/{rel}" if multi else rel)
                if len(matches) >= MAX_LIST_ENTRIES:
                    matches.append(f"... (truncated at {MAX_LIST_ENTRIES} results)")
                    break

        return "\n".join(matches) if matches else "No matching files found."
    except (ValueError, PermissionError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def grep_search(
    query: str,
    regex: bool = False,
    case_sensitive: bool = False,
    file_glob: str = "*",
    context_lines: int = 0,
    max_matches: int = 100,
) -> str:
    """Search for text or a regex pattern inside text files and documents (.pdf, .docx, .xlsx, .pptx, .odt, .ods, .odp, .rtf, .epub) across all mounts."""
    try:
        _, block_secrets, respect_gitignore = _get_flags()
        mounts = mount_manager.list_mounts()
        if not mounts:
            return "Error: No folder or file is currently shared."

        multi = len(mounts) > 1
        all_outputs: list[str] = []
        for m in mounts:
            prefix = m.alias if multi else ""
            res = fs_ops.grep_in_workspace(
                m.path,
                query,
                regex=regex,
                case_sensitive=case_sensitive,
                file_glob=file_glob,
                context_lines=context_lines,
                max_matches=max_matches,
                respect_gitignore=respect_gitignore,
                block_secrets=False if m.kind == "file" else block_secrets,
                rel_prefix=prefix,
                excluded=m.excluded,
            )
            if res.startswith("Error:"):
                return res
            if not res.startswith("No matches found"):
                all_outputs.append(res)

        return "\n".join(all_outputs) if all_outputs else f"No matches found for '{query}'."
    except (ValueError, PermissionError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def read_file(path: str, start_line: int | None = None, end_line: int | None = None) -> str:
    """Read a UTF-8 text/code file or extract text from documents (.pdf, .docx, .xlsx, .pptx, .odt, .ods, .odp, .rtf, .epub, .doc, .xls, .ppt)."""
    try:
        _, block_secrets, _ = _get_flags()
        _mount, target = mount_manager.resolve(path, block_secrets=block_secrets)
        if target is None or not target.is_file():
            return f"Error: '{path}' does not exist or is not a file."
        text, _ = fs_ops.read_file_content(
            target, start_line=start_line, end_line=end_line, max_chars=MAX_READ_CHARS
        )
        return text
    except (ValueError, PermissionError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def view_file(
    path: str,
    start_page: int = 1,
    end_page: int | None = None,
    dpi: int = 140,
    mode: str = "auto",
) -> list[TextContent | ImageContent]:
    """Visually inspect an image (.png, .jpg, .webp, .gif), scanned/image-only PDF, charts/diagrams in PDFs, or rendered pages / embedded images of Office documents (.docx, .pptx, .odt, .odp, .xlsx, .ods, .doc, .ppt, .rtf, .epub) using native MCP ImageContent (no local OCR)."""
    try:
        _, block_secrets, _ = _get_flags()
        _mount, target = mount_manager.resolve(path, block_secrets=block_secrets)
        if target is None or not target.is_file():
            return [TextContent(type="text", text=f"Error: '{path}' does not exist or is not a file.")]

        summary, images = fs_ops.view_file_visually(
            target,
            start_page=start_page,
            end_page=end_page,
            dpi=dpi,
            mode=mode,
        )
        blocks: list[TextContent | ImageContent] = [TextContent(type="text", text=summary)]
        for _label, raw_bytes, mime_type in images:
            blocks.append(
                ImageContent(
                    type="image",
                    data=base64.b64encode(raw_bytes).decode("ascii"),
                    mime_type=mime_type,
                )
            )
        return blocks
    except (ValueError, PermissionError, OSError) as exc:
        return [TextContent(type="text", text=f"Error: {exc}")]


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def read_multiple_files(paths: list[str]) -> str:
    """Read up to 10 text files or supported documents (.pdf, .docx, .xlsx, .pptx, .odt, .ods, .odp, .rtf, .epub, .doc, .xls, .ppt) in a single call."""
    try:
        _, block_secrets, _ = _get_flags()
        if not paths:
            return "Error: 'paths' list cannot be empty."

        multi = len(mount_manager.list_mounts()) > 1
        chunks: list[str] = []
        remaining = MAX_BATCH_READ_CHARS

        for raw_path in paths[:10]:
            try:
                mount, target = mount_manager.resolve(raw_path, block_secrets=block_secrets)
                if mount is None or target is None or not target.is_file():
                    chunks.append(f"=== {raw_path} ===\nError: does not exist or is not a file.")
                    continue
                per_file_cap = min(remaining, MAX_READ_CHARS)
                if per_file_cap <= 0:
                    chunks.append(f"=== {raw_path} ===\n... [skipped: batch output limit reached]")
                    break
                text, meta = fs_ops.read_file_content(target, max_chars=per_file_cap)
                if meta.get("error"):
                    chunks.append(f"=== {raw_path} ===\n{text}")
                    continue
                remaining -= len(text)
                if mount.kind == "file":
                    label = mount.alias
                else:
                    rel = target.relative_to(mount.path).as_posix()
                    label = f"{mount.alias}/{rel}" if multi else rel
                chunks.append(f"=== {label} ===\n{text}")
            except (ValueError, PermissionError, OSError) as exc:
                chunks.append(f"=== {raw_path} ===\nError: {exc}")

        if len(paths) > 10:
            chunks.append(f"... (only first 10 of {len(paths)} paths were read)")
        return "\n\n".join(chunks)
    except (ValueError, PermissionError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def get_file_info(path: str) -> str:
    """Get metadata for a mounted file or directory (size, line count, SHA-256, modified time, type)."""
    try:
        _, block_secrets, _ = _get_flags()
        mount, target = mount_manager.resolve(path, block_secrets=block_secrets)
        if mount is None or target is None or not target.exists():
            return f"Error: '{path}' does not exist."

        st = target.stat()
        mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat()
        rel = mount.alias if mount.kind == "file" else ("." if target == mount.path else target.relative_to(mount.path).as_posix())

        if target.is_dir():
            return json.dumps({"path": rel, "type": "directory", "modified_utc": mtime}, ensure_ascii=False)

        is_doc = fs_ops.is_extractable_document(target)
        is_img = fs_ops.is_image_file(target)
        doc_fmt = fs_ops.get_document_format(target) if is_doc else None
        binary = False if (is_doc or is_img) else fs_ops.is_binary_file(target)
        file_type = "document" if is_doc else ("image" if is_img else ("binary" if binary else "text"))
        line_count = None
        if not is_doc and not is_img and not binary and st.st_size <= 10 * 1024 * 1024:
            with target.open("rb") as f:
                line_count = sum(1 for _ in f)

        sha256_hash = None
        if st.st_size <= 50 * 1024 * 1024:
            h = hashlib.sha256()
            with target.open("rb") as f:
                for block in iter(lambda: f.read(65536), b""):
                    h.update(block)
            sha256_hash = h.hexdigest()

        info_payload = {
            "path": rel,
            "type": file_type,
            "readable": is_doc or (not is_img and not binary),
            "viewable_visually": is_doc or is_img,
            "mode": "read-write" if _is_mount_writable(mount) else "read-only",
            "size_bytes": st.st_size,
            "size_human": ui.format_bytes(st.st_size),
            "line_count": line_count,
            "sha256": sha256_hash,
            "modified_utc": mtime,
        }
        if doc_fmt:
            info_payload["document_format"] = doc_fmt
        if target.suffix.lower() == ".pdf":
            page_count = fs_ops.get_pdf_page_count(target)
            if page_count is not None:
                info_payload["page_count"] = page_count
        return json.dumps(info_payload, ensure_ascii=False)
    except (ValueError, PermissionError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def git_info(action: str = "status", subpath: str = ".") -> str:
    """Run a read-only git inspection ('status', 'diff', 'diff_full', 'log', or 'branch')."""
    try:
        _, _, _ = _get_flags()
        mount, target = mount_manager.resolve(subpath, block_secrets=False)
        if mount is None or target is None:
            primary = mount_manager.primary()
            if not primary or primary.kind != "dir":
                return "Error: Specify a mounted git folder alias (e.g. subpath='project')."
            return fs_ops.run_git_info(primary.path, action=action, subpath=".")
        if mount.kind == "file":
            return "Error: git_info requires a directory mount."
        rel = "." if target == mount.path else target.relative_to(mount.path).as_posix()
        return fs_ops.run_git_info(mount.path, action=action, subpath=rel)
    except (ValueError, PermissionError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def read_chat_log(
    path: str,
    last_n: int = 25,
    include_tools: bool = True,
    include_tool_outputs: bool = False,
    max_chars_per_msg: int = 3000,
) -> str:
    """Parse an agent chat transcript (.jsonl, .json, or .md) into clean, compact USER/ASSISTANT turns."""
    try:
        _, block_secrets, _ = _get_flags()
        _mount, target = mount_manager.resolve(path, block_secrets=block_secrets)
        if target is None or not target.is_file():
            return f"Error: '{path}' does not exist or is not a file."
        return fs_ops.parse_chat_transcript(
            target,
            last_n=last_n,
            include_tools=include_tools,
            include_tool_outputs=include_tool_outputs,
            max_chars_per_msg=max_chars_per_msg,
        )
    except (ValueError, PermissionError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def read_agent_chat(
    last_n: int = 25,
    include_tools: bool = True,
    include_tool_outputs: bool = False,
    max_chars_per_msg: int = 3000,
) -> str:
    """Read the active local coding agent's conversation transcript attached to this session."""
    try:
        chat_path = agent_bridge.get_attached_chat()
        if chat_path is None:
            return (
                "No active agent chat transcript is attached yet. "
                "The local agent can call reviewer_attach_chat(transcript_path), "
                "or the user can run 'chat <path>' in the CLI."
            )
        if not chat_path.is_file():
            return f"Error: Attached chat file '{chat_path}' no longer exists."
        return fs_ops.parse_chat_transcript(
            chat_path,
            last_n=last_n,
            include_tools=include_tools,
            include_tool_outputs=include_tool_outputs,
            max_chars_per_msg=max_chars_per_msg,
        )
    except (ValueError, PermissionError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def bridge_read(since_id: int = 0, limit: int = 20) -> str:
    """Read standardized AI-to-AI review messages from the in-memory Agent Bridge."""
    try:
        with state_lock:
            enabled = bool(state.get("bridge_enabled", True))
        if not enabled:
            return json.dumps({"error": "Agent Bridge is currently disabled in CLI.", "messages": []})
        data = agent_bridge.read(since_id=since_id, limit=limit)
        return json.dumps(data, ensure_ascii=False)
    except (ValueError, OSError) as exc:
        return json.dumps({"error": str(exc), "messages": []}, ensure_ascii=False)


@mcp.tool(annotations=BRIDGE_WRITE_ANNOTATIONS, structured_output=False)
def bridge_reply(
    message: str,
    verdict: str = "comment",
    topic: str = "review",
    reply_to: int | None = None,
) -> str:
    """Reply to the local coding agent with review feedback and a verdict ('approved', 'changes_requested', or 'comment')."""
    try:
        with state_lock:
            enabled = bool(state.get("bridge_enabled", True))
        if not enabled:
            return "Error: Agent Bridge is disabled. User must run 'bridge on' in CLI."
        entry = agent_bridge.post(
            message,
            sender="web-reviewer",
            topic=topic,
            verdict=verdict,
            reply_to=reply_to,
        )
        preview = entry["message"].replace("\n", " ").strip()[:60]
        v_tag = f" {entry['verdict'].upper()}" if entry.get("verdict") else ""
        console.log_event(
            "BRDG",
            f"#{entry['id']} web-reviewer{v_tag}: {preview}",
            200,
        )
        return json.dumps({
            "ok": True,
            "id": entry["id"],
            "verdict": entry.get("verdict"),
            "timestamp": entry["timestamp"],
        }, ensure_ascii=False)
    except (ValueError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=BRIDGE_WRITE_ANNOTATIONS, structured_output=False)
def bridge_post(
    message: str,
    sender: str = "web-reviewer",
    topic: str = "review",
    reply_to: int | None = None,
) -> str:
    """Post a review message to the in-memory Agent Bridge (works even when project files are READ-ONLY)."""
    try:
        with state_lock:
            enabled = bool(state.get("bridge_enabled", True))
        if not enabled:
            return "Error: Agent Bridge is disabled. User must run 'bridge on' in CLI."
        entry = agent_bridge.post(message, sender=sender, topic=topic, reply_to=reply_to)
        preview = entry["message"].replace("\n", " ").strip()[:60]
        console.log_event(
            "BRDG",
            f"#{entry['id']} {entry['sender']}: {preview}",
            200,
        )
        return json.dumps({
            "ok": True,
            "id": entry["id"],
            "timestamp": entry["timestamp"],
        }, ensure_ascii=False)
    except (ValueError, OSError) as exc:
        return f"Error: {exc}"


@local_mcp.tool(annotations=BRIDGE_WRITE_ANNOTATIONS, structured_output=False)
def reviewer_attach_chat(transcript_path: str) -> str:
    """Attach your active chat transcript file (.jsonl/.json/.md) so the online reviewer can read it via read_agent_chat."""
    try:
        resolved = agent_bridge.attach_chat(Path(transcript_path))
        console.log_event("CHAT", f"attached {resolved.name}", 200)
        return json.dumps({"ok": True, "attached_chat": str(resolved)}, ensure_ascii=False)
    except (ValueError, OSError) as exc:
        return f"Error: {exc}"


@local_mcp.tool(annotations=BRIDGE_WRITE_ANNOTATIONS, structured_output=False)
def reviewer_ask(
    message: str,
    topic: str = "review",
    include_git_diff: bool = True,
    transcript_path: str | None = None,
) -> str:
    """Send a question or review request to the online AI reviewer, optionally attaching git diff and your chat transcript."""
    try:
        with state_lock:
            enabled = bool(state.get("bridge_enabled", True))
        if not enabled:
            return "Error: Agent Bridge is disabled in CLI."

        if transcript_path:
            agent_bridge.attach_chat(Path(transcript_path))

        git_ctx = None
        if include_git_diff:
            _sync_legacy_state_to_mounts()
            primary = mount_manager.primary()
            if primary and primary.kind == "dir":
                git_ctx = fs_ops.build_compact_git_context(primary.path)

        entry = agent_bridge.post(
            message,
            sender="local-agent",
            topic=topic,
            git_context=git_ctx,
        )
        preview = entry["message"].replace("\n", " ").strip()[:60]
        console.log_event(
            "BRDG",
            f"#{entry['id']} local-agent [{entry['topic']}]: {preview}",
            200,
        )
        return json.dumps({
            "ok": True,
            "id": entry["id"],
            "timestamp": entry["timestamp"],
            "attached_git_diff": bool(git_ctx),
            "attached_chat": str(agent_bridge.get_attached_chat()) if agent_bridge.get_attached_chat() else None,
        }, ensure_ascii=False)
    except (ValueError, OSError) as exc:
        return f"Error: {exc}"


@local_mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def reviewer_read(since_id: int = 0, limit: int = 20) -> str:
    """Read messages and reviewer replies from the in-memory Agent Bridge."""
    try:
        with state_lock:
            enabled = bool(state.get("bridge_enabled", True))
        if not enabled:
            return json.dumps({"error": "Agent Bridge is disabled.", "messages": []})
        return json.dumps(agent_bridge.read(since_id=since_id, limit=limit), ensure_ascii=False)
    except (ValueError, OSError) as exc:
        return json.dumps({"error": str(exc), "messages": []}, ensure_ascii=False)


@local_mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def reviewer_wait(since_id: int, timeout_seconds: int = 180) -> str:
    """Wait until the online AI reviewer posts a reply with id > since_id (up to 300s)."""
    try:
        with state_lock:
            enabled = bool(state.get("bridge_enabled", True))
        if not enabled:
            return json.dumps({"received": False, "error": "Agent Bridge is disabled."})
        res = agent_bridge.wait_for_reply(
            since_id=since_id,
            timeout_seconds=timeout_seconds,
            ignore_sender="local-agent",
        )
        return json.dumps(res, ensure_ascii=False)
    except (ValueError, OSError) as exc:
        return json.dumps({"received": False, "error": str(exc)}, ensure_ascii=False)


@mcp.tool(annotations=WRITE_ANNOTATIONS, structured_output=False)
def write_file(path: str, content: str) -> str:
    """Write or overwrite a text file inside a writable mount (auto-backed up for undo)."""
    try:
        _, block_secrets, _ = _get_flags()
        mount, target = mount_manager.resolve(path, block_secrets=block_secrets)
        if mount is None or target is None:
            return "Error: Specify a file path inside a mounted folder (e.g. 'project/file.txt')."
        if not _is_mount_writable(mount):
            return f"Error: '{mount.alias}' is in READ-ONLY mode. User must run 'rw' or 'chmod {mount.alias} rw' in CLI."
        if mount.kind == "dir" and (target == mount.path or target.is_dir()):
            return f"Error: '{path}' is a directory."
        change_history.record_write(mount.path, target, op="write")
        fs_ops.atomic_write_text(target, content)
        rel = mount.alias if mount.kind == "file" else target.relative_to(mount.path).as_posix()
        return f"Successfully wrote {len(content)} characters to '{rel}'."
    except (ValueError, PermissionError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=WRITE_ANNOTATIONS, structured_output=False)
def edit_file(path: str, old_text: str, new_text: str, replace_all: bool = False) -> str:
    """Surgically replace exact text in a file and return a unified diff (auto-backed up for undo)."""
    try:
        _, block_secrets, _ = _get_flags()
        if not old_text:
            return "Error: 'old_text' cannot be empty."

        mount, target = mount_manager.resolve(path, block_secrets=block_secrets)
        if mount is None or target is None or not target.is_file():
            return f"Error: '{path}' does not exist or is not a file."
        if not _is_mount_writable(mount):
            return f"Error: '{mount.alias}' is in READ-ONLY mode. User must run 'rw' or 'chmod {mount.alias} rw' in CLI."
        if fs_ops.is_extractable_document(target) or fs_ops.is_binary_file(target):
            return f"Error: '{path}' is a binary/document file and cannot be edited as plain text."

        original = target.read_text(encoding="utf-8", errors="replace")
        occurrences = original.count(old_text)
        if occurrences == 0:
            return f"Error: 'old_text' was not found in '{path}'."
        if occurrences > 1 and not replace_all:
            return (
                f"Error: 'old_text' matched {occurrences} times in '{path}'. "
                "Provide more surrounding context or set replace_all=True."
            )

        updated = original.replace(old_text, new_text) if replace_all else original.replace(old_text, new_text, 1)
        change_history.record_write(mount.path, target, op="edit")
        fs_ops.atomic_write_text(target, updated)

        rel = mount.alias if mount.kind == "file" else target.relative_to(mount.path).as_posix()
        diff_lines = list(
            difflib.unified_diff(
                original.splitlines(),
                updated.splitlines(),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
                lineterm="",
                n=2,
            )
        )
        diff_text = "\n".join(diff_lines[:120])
        if len(diff_lines) > 120:
            diff_text += "\n... (diff truncated)"
        return f"Edited '{rel}' ({occurrences if replace_all else 1} replacement).\n{diff_text}"
    except (ValueError, PermissionError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=WRITE_ANNOTATIONS, structured_output=False)
def create_directory(path: str) -> str:
    """Create a directory inside a writable folder mount."""
    try:
        _, block_secrets, _ = _get_flags()
        mount, target = mount_manager.resolve(path, block_secrets=block_secrets)
        if mount is None or target is None or mount.kind == "file":
            return "Error: Specify a directory path inside a writable folder mount."
        if not _is_mount_writable(mount):
            return f"Error: '{mount.alias}' is in READ-ONLY mode."
        if target == mount.path:
            return "Error: Root directory already exists."
        if target.exists():
            return f"Directory '{target.relative_to(mount.path).as_posix()}' already exists."
        change_history.record_mkdir(mount.path, target)
        target.mkdir(parents=True, exist_ok=True)
        return f"Created directory '{target.relative_to(mount.path).as_posix()}'."
    except (ValueError, PermissionError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=WRITE_ANNOTATIONS, structured_output=False)
def move_path(src: str, dst: str) -> str:
    """Move or rename a file or directory inside a writable folder mount (auto-backed up)."""
    try:
        _, block_secrets, _ = _get_flags()
        src_mount, src_path = mount_manager.resolve(src, block_secrets=block_secrets)
        dst_mount, dst_path = mount_manager.resolve(dst, block_secrets=block_secrets)
        if src_mount is None or src_path is None or dst_mount is None or dst_path is None:
            return "Error: Specify valid source and destination paths."
        if src_mount.alias != dst_mount.alias or src_mount.kind == "file":
            return "Error: Moving across different mounts or moving a single-file mount is not allowed."
        if not _is_mount_writable(src_mount):
            return f"Error: '{src_mount.alias}' is in READ-ONLY mode."
        if src_path == src_mount.path:
            return "Error: Cannot move the shared root folder."
        if not src_path.exists():
            return f"Error: Source '{src}' does not exist."
        change_history.record_move(src_mount.path, src_path, dst_path)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src_path), str(dst_path))
        return f"Moved '{src_path.relative_to(src_mount.path).as_posix()}' -> '{dst_path.relative_to(src_mount.path).as_posix()}'."
    except (ValueError, PermissionError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=WRITE_ANNOTATIONS, structured_output=False)
def delete_path(path: str) -> str:
    """Delete a file or empty directory inside a writable folder mount (auto-backed up)."""
    try:
        _, block_secrets, _ = _get_flags()
        mount, target = mount_manager.resolve(path, block_secrets=block_secrets)
        if mount is None or target is None:
            return "Error: Cannot delete the shared root folder."
        if not _is_mount_writable(mount):
            return f"Error: '{mount.alias}' is in READ-ONLY mode."
        if mount.kind == "file":
            return "Error: Cannot delete a single-file mount root."
        if target == mount.path:
            return "Error: Cannot delete the shared root folder."
        if not target.exists():
            return f"Error: '{path}' does not exist."
        rel = target.relative_to(mount.path).as_posix()
        change_history.record_delete(mount.path, target)
        if target.is_dir():
            target.rmdir()
            return f"Deleted empty directory '{rel}'."
        target.unlink()
        return f"Deleted file '{rel}'."
    except (ValueError, PermissionError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def search(query: str) -> str:
    """Search file names and text contents (including PDF, Word, Excel, PowerPoint, ODF, RTF, EPUB) across all mounts. Returns JSON results."""
    try:
        _, block_secrets, respect_gitignore = _get_flags()
        mounts = mount_manager.list_mounts()
        if not mounts:
            return json.dumps({"error": "No folder or file is currently shared.", "results": []})

        q = (query or "").strip().lower()
        multi = len(mounts) > 1
        results = []

        def check_file(rfp: Path, rel_id: str) -> None:
            name_match = not q or (q in rel_id.lower())
            snippet = ""
            try:
                size = rfp.stat().st_size
            except OSError:
                return
            is_fast_doc = fs_ops.is_fast_extractable_document(rfp)
            max_sz = fs_ops.MAX_GREP_DOC_BYTES if is_fast_doc else MAX_SEARCH_FILE_BYTES
            if size <= max_sz:
                try:
                    text: str | None = None
                    if is_fast_doc:
                        text = fs_ops.doc_reader.extract_document_text(rfp)
                    elif not fs_ops.is_binary_file(rfp):
                        text = rfp.read_text(encoding="utf-8", errors="replace")

                    if text is not None:
                        idx = text.lower().find(q) if q else 0
                        if idx != -1:
                            line_no = text[:idx].count("\n") + 1
                            start = max(0, idx - 60)
                            end = min(len(text), idx + len(q) + 140)
                            excerpt = text[start:end].replace("\n", " ").strip()
                            snippet = f"L{line_no}: {excerpt}" if q else excerpt
                        elif not name_match:
                            return
                    elif not name_match:
                        return
                except Exception:
                    if not name_match:
                        return
            elif not name_match:
                return

            results.append({
                "id": rel_id,
                "title": rfp.name,
                "url": f"file:///{rel_id}",
                "snippet": snippet or f"File: {rel_id} ({size} bytes)",
            })

        for m in mounts:
            if len(results) >= MAX_SEARCH_RESULTS:
                break
            if m.kind == "file":
                check_file(m.path, m.alias)
                continue

            for dirpath, dirnames, filenames in os.walk(m.path):
                cur = Path(dirpath)
                kept_dirs = []
                for d in sorted(dirnames):
                    dp = cur / d
                    try:
                        rdp = dp.resolve()
                    except OSError:
                        continue
                    if not rdp.is_relative_to(m.path):
                        continue
                    rel_d = rdp.relative_to(m.path).as_posix()
                    if fs_ops.rel_is_excluded(rel_d, m.excluded):
                        continue
                    if fs_ops.gitignore_matcher.is_ignored(m.path, rel_d, True, respect_gitignore):
                        continue
                    if block_secrets and fs_ops.is_secret_path(rel_d):
                        continue
                    kept_dirs.append(d)
                dirnames[:] = kept_dirs

                for fname in sorted(filenames):
                    fp = cur / fname
                    try:
                        rfp = fp.resolve()
                    except OSError:
                        continue
                    if not rfp.is_relative_to(m.path):
                        continue
                    rel = rfp.relative_to(m.path).as_posix()
                    if fs_ops.rel_is_excluded(rel, m.excluded):
                        continue
                    if fs_ops.gitignore_matcher.is_ignored(m.path, rel, False, respect_gitignore):
                        continue
                    if block_secrets and fs_ops.is_secret_path(rel):
                        continue
                    rel_id = f"{m.alias}/{rel}" if multi else rel
                    check_file(rfp, rel_id)
                    if len(results) >= MAX_SEARCH_RESULTS:
                        break
                if len(results) >= MAX_SEARCH_RESULTS:
                    break

        return json.dumps({"results": results}, ensure_ascii=False)
    except (ValueError, PermissionError, OSError) as exc:
        return json.dumps({"error": str(exc), "results": []}, ensure_ascii=False)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS, structured_output=False)
def fetch(id: str) -> str:
    """Fetch the full text content of a text file or document (.pdf, .docx, .xlsx, .pptx, .odt, .ods, .odp, .rtf, .epub, .doc, .xls, .ppt) by its relative id/path."""
    try:
        _, block_secrets, _ = _get_flags()
        mount, target = mount_manager.resolve(id, block_secrets=block_secrets)
        if mount is None or target is None or not target.is_file():
            return json.dumps({"error": f"'{id}' does not exist or is not a file."}, ensure_ascii=False)

        size_bytes = target.stat().st_size
        text, meta = fs_ops.read_file_content(target, max_chars=MAX_READ_CHARS)
        if meta.get("error"):
            return json.dumps({"error": text}, ensure_ascii=False)

        multi = len(mount_manager.list_mounts()) > 1
        if mount.kind == "file":
            rel = mount.alias
        else:
            sub = target.relative_to(mount.path).as_posix()
            rel = f"{mount.alias}/{sub}" if multi else sub

        metadata = {
            "size_bytes": size_bytes,
            "total_lines": meta.get("total_lines"),
            "truncated": meta.get("truncated", False),
        }
        if meta.get("is_document") and meta.get("document_format"):
            metadata["document_format"] = meta["document_format"]

        return json.dumps({
            "id": rel,
            "title": target.name,
            "text": text,
            "url": f"file:///{rel}",
            "metadata": metadata,
        }, ensure_ascii=False)
    except (ValueError, PermissionError, OSError) as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)


def _post_json(url: str, payload: dict, origin: str | None = None, timeout: int = 5) -> tuple[int, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": "MCP-Client/1.0",
    }
    if origin:
        headers["Origin"] = origin
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")


def local_self_test(port: int, secret_path: str) -> tuple[bool, str]:
    url = f"http://127.0.0.1:{port}{secret_path}"
    local_url = f"http://127.0.0.1:{port}/local"
    try:
        status, body = _post_json(
            url,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "self-test", "version": VERSION},
                },
            },
            origin="https://chatgpt.com",
        )
        if status != 200:
            return False, f"initialize returned HTTP {status}"

        status2, body2 = _post_json(
            url,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            origin="https://chatgpt.com",
        )
        for required in ('"read_file"', '"grep_search"', '"read_agent_chat"', '"bridge_reply"'):
            if status2 != 200 or required not in body2:
                return False, f"remote tools/list failed: HTTP {status2}"

        status_l, body_l = _post_json(
            local_url,
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
        )
        if status_l != 200 or '"reviewer_ask"' not in body_l or '"reviewer_wait"' not in body_l:
            return False, f"local /local tools/list failed: HTTP {status_l}"

        # Ensure /local rejects forwarded/proxy headers with 404
        fwd_req = urllib.request.Request(
            local_url,
            data=json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Forwarded-For": "1.2.3.4",
            },
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(fwd_req, timeout=5) as resp:
                return False, f"/local accepted X-Forwarded-For ({resp.status})"
        except urllib.error.HTTPError as e:
            if e.code != 404:
                return False, f"/local returned {e.code} instead of 404 on X-Forwarded-For"

        get_req = urllib.request.Request(url, method="GET")
        try:
            with opener.open(get_req, timeout=5) as resp:
                return False, f"GET returned {resp.status} instead of 405"
        except urllib.error.HTTPError as e:
            if e.code != 405:
                return False, f"GET returned {e.code} instead of 405"

        return True, f"remote (22 tools) + /local (4 tools, external blocked) + GET 405 ({len(body)} bytes)"
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")[:200]
        return False, f"HTTP {e.code}: {err_body}"
    except Exception as e:
        return False, str(e)


def public_self_test(full_url: str) -> tuple[bool, str]:
    try:
        status, body = _post_json(
            full_url,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "public-self-test", "version": VERSION},
                },
            },
            origin="https://chatgpt.com",
            timeout=10,
        )
        return True, f"HTTP {status} ({len(body)} bytes)"
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")[:200]
        hint = ""
        if e.code in (403, 404):
            hint = " | راهنما: دامنه و authtoken ngrok یا دسترسی تانل را بررسی کنید."
        elif e.code in (502, 530):
            hint = " | راهنما: مطمئن شوید سرور محلی روی پورت درست در حال اجراست."
        return False, f"HTTP {e.code}: {err_body}{hint}"
    except Exception as e:
        return False, f"{e} | راهنما: وضعیت اتصال VPN و دسترسی به اینترنت را بررسی کنید."


def check_port_available(port: int) -> tuple[bool, str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
        return True, ""
    except OSError as exc:
        return False, str(exc)
    finally:
        sock.close()


def set_pdeathsig() -> None:
    libc = ctypes.CDLL("libc.so.6")
    PR_SET_PDEATHSIG = 1
    libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM)


def set_shared_folder(raw_path: str, cfg: dict | None = None) -> bool:
    p = Path(os.path.expanduser(raw_path.strip().strip("'\""))).resolve()
    if not p.exists():
        print(ui.step_fail(theme, f"مسیر '{p}' وجود ندارد."))
        return False
    mode = "rw" if state.get("writable") else "ro"
    entry = mount_manager.set_primary(p, mode=mode)
    with state_lock:
        state["root"] = entry.path
    change_history.clear()
    if cfg is not None and entry.kind == "dir":
        record_recent_folder(cfg, entry.path)
    print(ui.step_ok(theme, "مسیر اصلی تنظیم شد", f"{entry.alias} [{entry.mode.upper()}] -> {entry.path}"))
    return True


def _add_mount_from_spec(raw_path: str, *, alias: str | None = None, mode: str = "ro", cfg: dict | None = None) -> bool:
    p = Path(os.path.expanduser(raw_path.strip().strip("'\""))).resolve()
    if not p.exists():
        print(ui.step_fail(theme, f"مسیر '{p}' وجود ندارد."))
        return False
    entry = mount_manager.add(p, alias=alias, mode=mode)
    primary = mount_manager.primary()
    with state_lock:
        state["root"] = primary.path if primary else entry.path
    if cfg is not None and entry.kind == "dir":
        record_recent_folder(cfg, entry.path)
    print(ui.step_ok(theme, f"Mount اضافه شد: {entry.alias}", f"[{entry.kind.upper()} {entry.mode.upper()}] {entry.path}"))
    return True


def start_tunnel(cfg: dict, port: int, use_quick: bool):
    if use_quick:
        if not shutil.which("cloudflared"):
            print(ui.step_fail(theme, "cloudflared نصب نیست."))
            sys.exit(1)
        cmd = [
            "cloudflared", "tunnel",
            "--no-autoupdate",
            "--protocol", "http2",
            "--edge-ip-version", "4",
            "--url", f"http://127.0.0.1:{port}",
        ]
        label = "Cloudflare Quick Tunnel (موقت، بدون اکانت)"
    else:
        ngrok_bin = find_ngrok_bin()
        if not ngrok_bin:
            print(ui.step_fail(theme, f"باینری ngrok در {NGROK_BIN_PATH} یا PATH یافت نشد."))
            sys.exit(1)
        token = str(cfg.get("ngrok_authtoken", "")).strip()
        domain = normalize_hostname(str(cfg.get("ngrok_domain", "")))
        if not token or not domain:
            print(ui.step_fail(theme, "ngrok Authtoken یا دامنه ثابت تنظیم نشده است. دستور lss-mcp --setup را اجرا کنید."))
            sys.exit(1)

        yaml_content = f'version: "2"\nauthtoken: {json.dumps(token)}\nweb_addr: false\n'
        write_private_file(NGROK_CONFIG_PATH, yaml_content)
        cmd = [
            ngrok_bin, "http", f"http://127.0.0.1:{port}",
            "--url", f"https://{domain}",
            "--config", str(NGROK_CONFIG_PATH),
            "--log", "stdout",
            "--log-format", "json",
        ]
        label = f"ngrok Static Domain ({domain})"

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=build_tunnel_env(),
        preexec_fn=set_pdeathsig,
    )
    return proc, label


def _print_dashboard(full_url: str, local_url: str, tunnel_label: str, tunnel_alive: bool) -> None:
    mounts = mount_manager.list_mounts()
    primary = mount_manager.primary()
    b_info = agent_bridge.info()
    with state_lock:
        writable = state["writable"]
        paused = state["paused"]
        block_secrets = state["block_secrets"]
        respect_gitignore = state["respect_gitignore"]
        bridge_enabled = state["bridge_enabled"]
        autostop_minutes = state["autostop_minutes"]
    is_git = bool(primary and primary.kind == "dir" and (primary.path / ".git").exists())
    console.print_block(
        ui.render_dashboard(
            theme,
            {
                "url": full_url,
                "local_url": local_url,
                "folder": primary.path if primary else None,
                "mounts": mounts,
                "tunnel_label": tunnel_label,
                "tunnel_alive": tunnel_alive,
                "writable": writable,
                "paused": paused,
                "block_secrets": block_secrets,
                "respect_gitignore": respect_gitignore,
                "is_git": is_git,
                "bridge_enabled": bridge_enabled,
                "bridge_count": b_info["count"],
                "attached_chat": b_info["attached_chat"],
                "quiet": console.quiet,
                "autostop_minutes": autostop_minutes,
            },
        )
    )


def _split_cli_tokens(arg: str) -> list[str]:
    """Quote/escape-aware tokenizer for CLI path arguments (spaces, 'as', ro/rw)."""
    try:
        return shlex.split(arg or "", posix=True)
    except ValueError:
        return (arg or "").split()


def _cli_path(arg: str) -> str:
    """Normalize a CLI path argument, supporting quotes and backslash-escaped spaces."""
    return " ".join(_split_cli_tokens(arg))


def _parse_mount_command(arg: str) -> tuple[str, str | None, str]:
    tokens = _split_cli_tokens(arg)
    if not tokens:
        return "", None, "ro"
    mode = "ro"
    if len(tokens) > 1 and tokens[-1].lower() in ("ro", "rw"):
        mode = tokens.pop().lower()
    alias = None
    if len(tokens) >= 3 and tokens[-2].lower() == "as":
        alias = tokens.pop()
        tokens.pop()  # remove 'as'
    return " ".join(tokens), alias, mode


def _resolve_cli_target(arg: str) -> tuple[fs_ops.MountEntry | None, str | None, str]:
    """Resolve a CLI target into (mount, subpath, error).

    Accepts an alias, an alias + subpath (spaces allowed), a mount-relative path,
    or an absolute/relative filesystem path inside a mount. subpath=None means the
    mount root itself.
    """
    tokens = _split_cli_tokens(arg)
    if not tokens:
        return None, None, "هدف خالی است."
    mounts = mount_manager.list_mounts()

    def _find_mount(token: str) -> fs_ops.MountEntry | None:
        if token.isdigit():
            idx = int(token) - 1
            return mounts[idx] if 0 <= idx < len(mounts) else None
        for m in mounts:
            if m.alias == token:
                return m
        return None

    first_mount = _find_mount(tokens[0])
    if first_mount is not None:
        return first_mount, (" ".join(tokens[1:]) or None), ""

    text = " ".join(tokens)
    if "/" in text:
        first, _, rest = text.partition("/")
        slash_mount = _find_mount(first)
        if slash_mount is not None and rest:
            return slash_mount, rest, ""

    expanded = Path(os.path.expanduser(text))
    looks_path = text.startswith(("/", "~", "./", "../")) or expanded.exists()
    if looks_path:
        try:
            resolved = expanded.resolve()
        except OSError:
            return None, None, f"مسیر '{text}' قابل خواندن نیست."
        for m in mounts:
            if resolved == m.path:
                return m, None, ""
            if m.kind == "dir" and resolved.is_relative_to(m.path):
                return m, resolved.relative_to(m.path).as_posix(), ""
        return None, None, f"'{text}' داخل هیچ mount فعالی نیست."

    return None, None, f"mount یا مسیر '{text}' پیدا نشد."


def main():
    global theme, console
    parser = argparse.ArgumentParser(description=f"Local Storage Sharing MCP Server v{VERSION}")
    parser.add_argument("folders", nargs="*", help="یک یا چند پوشه/فایل برای اشتراک‌گذاری")
    parser.add_argument("--rw-file", action="append", default=[], help="افزودن فایل تکی با دسترسی Read-Write")
    parser.add_argument("--ro-file", action="append", default=[], help="افزودن فایل تکی با دسترسی Read-Only")
    parser.add_argument("--chat", default=None, help="معرفی فایل چت ایجنت محلی (.jsonl/.json/.md) برای مطالعه سایت")
    parser.add_argument("--local-config", action="store_true", help="نمایش کانفیگ آماده اتصال ایجنت محلی به /local و خروج")
    parser.add_argument("--profile", default=None, help="بارگذاری پروفایل ذخیره‌شده")
    parser.add_argument("--autostop", type=int, default=None, help="خاموش‌شدن خودکار پس از N دقیقه بی‌کاری")
    parser.add_argument("--quiet", action="store_true", help="شروع در حالت Quiet (عدم چاپ لاگ عادی درخواست‌ها)")
    parser.add_argument("--setup", action="store_true", help="تنظیم اولیه رایگان دامنه ثابت و Authtoken برای ngrok")
    parser.add_argument("--quick", action="store_true", help="اجرای موقت با Cloudflare Quick Tunnel (لینک غیرثابت، بدون اکانت)")
    parser.add_argument("--rotate-token", action="store_true", help="تغییر توکن امنیتی مسیر /mcp/<token>")
    parser.add_argument("--port", type=int, default=None, help="پورت محلی موقت (پیش‌فرض از config.json)")
    parser.add_argument("--writable", action="store_true", help="شروع سرور در حالت Read-Write")
    parser.add_argument("--allow-secrets", action="store_true", help="غیرفعال‌کردن محافظ فایل‌های حساس هنگام شروع")
    parser.add_argument("--no-gitignore", action="store_true", help="نادیده‌گرفتن فایل .gitignore هنگام شروع")
    parser.add_argument("--no-color", action="store_true", help="غیرفعال‌کردن رنگ‌های ترمینال")
    args = parser.parse_args()

    theme = ui.Theme(force_no_color=args.no_color)
    console = ui.ConsoleManager(theme)
    console.quiet = bool(args.quiet)

    cfg = load_or_init_config()

    if args.local_config:
        p = int(args.port if args.port is not None else cfg.get("port", DEFAULT_PORT))
        print(ui.render_local_config(theme, p))
        return

    if args.rotate_token:
        cfg["secret_token"] = secrets.token_urlsafe(24)
        save_config(cfg)
        print(ui.step_ok(theme, "توکن مسیر جدید ذخیره شد", f"/mcp/{cfg['secret_token']}"))
        if cfg.get("ngrok_domain"):
            print(ui.step_info(theme, f"لینک دائمی جدید: https://{cfg['ngrok_domain']}/mcp/{cfg['secret_token']}"))
        if not args.folders and not args.setup and not args.profile:
            return

    if args.setup:
        cfg = run_setup_wizard(cfg)
        if not args.folders and not args.profile:
            return

    print(ui.render_banner(theme, VERSION))

    has_ngrok = bool(cfg.get("ngrok_domain") and cfg.get("ngrok_authtoken"))
    use_quick = args.quick

    if not use_quick and not has_ngrok:
        print(ui.step_warn(theme, "هنوز دامنه ثابت ngrok تنظیم نشده است."))
        choice = input("آیا الان می‌خواهید تنظیمش کنید؟ (y = بله / q = اجرای موقت Quick Tunnel / n = خروج): ").strip().lower()
        if choice == "y":
            cfg = run_setup_wizard(cfg)
            has_ngrok = bool(cfg.get("ngrok_domain") and cfg.get("ngrok_authtoken"))
            if not has_ngrok:
                print(ui.step_fail(theme, "تنظیمات کامل نشد. خروج."))
                sys.exit(1)
        elif choice == "q":
            use_quick = True
        else:
            sys.exit(0)

    with state_lock:
        state["writable"] = bool(args.writable)
        state["block_secrets"] = False if args.allow_secrets else bool(cfg.get("block_secrets", True))
        state["respect_gitignore"] = False if args.no_gitignore else bool(cfg.get("respect_gitignore", True))
        state["bridge_enabled"] = bool(cfg.get("bridge_enabled", True))
        state["autostop_minutes"] = int(args.autostop if args.autostop is not None else cfg.get("autostop_minutes", 0))
        state["started_at"] = time.time()
        state["last_activity"] = time.time()

    agent_bridge.enabled = state["bridge_enabled"]

    if args.profile:
        profiles = cfg.get("profiles", {})
        pdata = profiles.get(args.profile)
        if not pdata:
            print(ui.step_fail(theme, f"پروفایل '{args.profile}' یافت نشد."))
            sys.exit(1)
        warnings = mount_manager.load_profile_dicts(pdata.get("mounts", []))
        for w in warnings:
            print(ui.step_warn(theme, "هشدار پروفایل", w))
        primary = mount_manager.primary()
        with state_lock:
            state["root"] = primary.path if primary else None
        print(ui.step_ok(theme, f"پروفایل '{args.profile}' بارگذاری شد", f"{len(mount_manager.list_mounts())} mounts"))

    default_mode = "rw" if args.writable else "ro"
    for fpath in args.folders:
        if not _add_mount_from_spec(fpath, mode=default_mode, cfg=cfg):
            sys.exit(1)
    for fpath in args.ro_file:
        if not _add_mount_from_spec(fpath, mode="ro", cfg=cfg):
            sys.exit(1)
    for fpath in args.rw_file:
        if not _add_mount_from_spec(fpath, mode="rw", cfg=cfg):
            sys.exit(1)

    if args.chat:
        try:
            chat_p = agent_bridge.attach_chat(Path(args.chat))
            print(ui.step_ok(theme, "چت ایجنت محلی متصل شد", str(chat_p)))
        except OSError as exc:
            print(ui.step_fail(theme, "خطا در اتصال فایل چت", str(exc)))
            sys.exit(1)

    while not mount_manager.list_mounts():
        user_path = input("مسیر پوشه یا فایل موردنظر را وارد کنید (مثلاً . برای پوشه فعلی): ").strip()
        if user_path:
            _add_mount_from_spec(_cli_path(user_path), mode=default_mode, cfg=cfg)

    port = int(args.port if args.port is not None else cfg.get("port", DEFAULT_PORT))
    port_ok, port_err = check_port_available(port)
    if not port_ok:
        print(ui.step_fail(theme, f"پورت محلی {port} در دسترس نیست", port_err))
        print(ui.step_info(theme, f"می‌توانید با فلگ --port {port + 1} یا بستن برنامه قبلی دوباره امتحان کنید."))
        sys.exit(1)

    secret_path = f"/mcp/{cfg['secret_token']}"
    app, detected_route = build_http_app(mcp, secret_path)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    uv_server = uvicorn.Server(config)
    uv_server.install_signal_handlers = lambda: None

    server_error: list[str] = []

    def run_uvicorn():
        try:
            uv_server.run()
        except Exception as exc:
            server_error.append(str(exc))

    threading.Thread(target=run_uvicorn, daemon=True).start()

    for _ in range(30):
        if uv_server.started or server_error:
            break
        time.sleep(0.2)

    if server_error or not uv_server.started:
        print(ui.step_fail(theme, "خطا در اجرای سرور محلی Uvicorn", str(server_error or f"Port {port}")))
        sys.exit(1)

    ok, detail = local_self_test(port, secret_path)
    if not ok:
        print(ui.step_fail(theme, f"تست سرور محلی ({detected_route})", detail))
        sys.exit(1)
    print(ui.step_ok(theme, "سرور محلی آماده است", detail))

    tunnel_logs: list[str] = []
    tunnel_errors: list[str] = []
    tunnel_lock = threading.Lock()
    tunnel_proc, tunnel_label = start_tunnel(cfg, port, use_quick)
    tunnel_state: dict[str, object] = {"proc": tunnel_proc, "label": tunnel_label}
    manual_reconnect_ev = threading.Event()

    def _parse_tunnel_line(clean: str, *, log_reconnect: bool = False) -> None:
        if not clean:
            return
        tunnel_logs.append(clean)
        if len(tunnel_logs) > 20:
            tunnel_logs.pop(0)

        if use_quick:
            if state["tunnel_url"] is None:
                m = re.search(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com", clean)
                if m:
                    state["tunnel_url"] = m.group(0).rstrip("/")
            if "Registered tunnel connection" in clean:
                state["tunnel_ready"] = True
        else:
            try:
                data = json.loads(clean)
                if data.get("err"):
                    tunnel_errors.append(str(data["err"]))
                    if len(tunnel_errors) > 10:
                        tunnel_errors.pop(0)
                if data.get("msg") == "started tunnel" and str(data.get("url", "")).startswith("https://"):
                    state["tunnel_url"] = data["url"].rstrip("/")
                    state["tunnel_ready"] = True
                    if log_reconnect:
                        console.log_event("TNNL", f"reconnected -> {state['tunnel_url']}", 200)
            except json.JSONDecodeError:
                m = re.search(r"https://[a-zA-Z0-9.-]+\.ngrok[^\s\"']+", clean)
                if m:
                    if state["tunnel_url"] is None:
                        state["tunnel_url"] = m.group(0).rstrip("/")
                    state["tunnel_ready"] = True
                    if log_reconnect:
                        console.log_event("TNNL", f"reconnected -> {state['tunnel_url']}", 200)

    def _get_tunnel_proc():
        with tunnel_lock:
            return tunnel_state["proc"]

    def _is_tunnel_alive() -> bool:
        proc = _get_tunnel_proc()
        return proc is not None and proc.poll() is None and bool(state.get("tunnel_ready"))

    shutdown_lock = threading.Lock()
    shutting_down = {"done": False}

    def tunnel_supervisor():
        backoff = 2
        first_run = True
        while not shutting_down["done"]:
            proc = _get_tunnel_proc()
            if proc is not None and proc.stdout is not None:
                for line in proc.stdout:
                    _parse_tunnel_line(line.strip(), log_reconnect=not first_run)
                rc = proc.wait()
            else:
                rc = -1

            if shutting_down["done"]:
                break

            with state_lock:
                state["tunnel_ready"] = False
            was_manual = manual_reconnect_ev.is_set()
            manual_reconnect_ev.clear()

            last_err = tunnel_errors[-1] if tunnel_errors else (tunnel_logs[-1] if tunnel_logs else f"exit code {rc}")
            if not was_manual:
                console.log_event("TNNL", f"tunnel disconnected (rc={rc}): {last_err[:100]}", 503)

            if use_quick and not was_manual:
                console.log_event("TNNL", "quick tunnel stopped; run 'reconnect' or restart lss-mcp", 503)
                break

            wait_sec = 0.5 if was_manual else backoff
            time.sleep(wait_sec)
            if shutting_down["done"]:
                break

            try:
                new_proc, new_label = start_tunnel(cfg, port, use_quick)
                with tunnel_lock:
                    tunnel_state["proc"] = new_proc
                    tunnel_state["label"] = new_label
                backoff = 2
                first_run = False
            except Exception as exc:
                console.log_event("TNNL", f"reconnect failed: {exc}", 503)
                backoff = min(backoff * 2, 15)

    threading.Thread(target=tunnel_supervisor, daemon=True).start()

    orig_termios = None
    if termios is not None and sys.stdin.isatty():
        try:
            orig_termios = termios.tcgetattr(sys.stdin.fileno())
        except Exception:
            orig_termios = None

    def restore_terminal() -> None:
        if termios is not None and orig_termios is not None and sys.stdin.isatty():
            try:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, orig_termios)
            except Exception:
                pass
        try:
            sys.stdout.write("\r\033[K\033[0m\033[?25h")
            sys.stdout.flush()
        except Exception:
            pass

    def cleanup_processes():
        with shutdown_lock:
            if shutting_down["done"]:
                return
            shutting_down["done"] = True
        ui.save_readline_history(HISTORY_FILE)
        unmounted = unmount_all_mounts()
        if unmounted:
            count_label = "1 mount" if len(unmounted) == 1 else f"{len(unmounted)} mounts"
            print(ui.step_ok(theme, f"{count_label} unmounted on exit"), flush=True)
            for label in unmounted:
                print(f"      {theme.style('-', theme.dim)} {label}", flush=True)
        uv_server.should_exit = True
        proc = _get_tunnel_proc()
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        restore_terminal()

    def shutdown(reason: str | None = None, *_args):
        console.prompt_active = False
        cleanup_processes()
        msg = reason or "Server & tunnel stopped cleanly (zero background processes)."
        print(ui.step_ok(theme, msg), flush=True)
        sys.exit(0)

    def idle_watchdog():
        while not shutting_down["done"]:
            time.sleep(15)
            with state_lock:
                mins = int(state.get("autostop_minutes", 0))
                idle_sec = time.time() - float(state.get("last_activity", time.time()))
            if mins > 0 and idle_sec >= mins * 60:
                console.prompt_active = False
                cleanup_processes()
                print("\n" + ui.step_info(theme, f"Autostop ({mins}m idle): server & tunnel stopped."), flush=True)
                os._exit(0)

    threading.Thread(target=idle_watchdog, daemon=True).start()

    atexit.register(cleanup_processes)
    signal.signal(signal.SIGHUP, lambda *a: shutdown())
    signal.signal(signal.SIGTERM, lambda *a: shutdown())

    print(ui.step_info(theme, f"در حال برقراری تانل HTTPS ({tunnel_label})..."))
    for _ in range(50):
        if state["tunnel_url"] and state["tunnel_ready"]:
            break
        cur_tp = _get_tunnel_proc()
        if cur_tp is not None and cur_tp.poll() is not None:
            break
        time.sleep(0.5)

    if not state["tunnel_url"] or not state["tunnel_ready"]:
        print("\n" + ui.step_fail(theme, f"تانل {tunnel_label} متصل نشد."))
        if tunnel_errors:
            print(ui.step_warn(theme, "خطای تانل", tunnel_errors[-1]))
        else:
            for l in tunnel_logs[-6:]:
                print("   ", l)
        cleanup_processes()
        sys.exit(1)

    full_url = f"{state['tunnel_url']}{secret_path}"
    local_url = f"http://127.0.0.1:{port}/local"
    pub_ok, pub_detail = public_self_test(full_url)
    if pub_ok:
        print(ui.step_ok(theme, "تست دسترسی عمومی اینترنت", pub_detail))
    else:
        print(ui.step_warn(theme, "هشدار تست عمومی اینترنت", pub_detail))

    _print_dashboard(full_url, local_url, tunnel_label, _is_tunnel_alive())

    cli_commands = [
        "mount", "allow", "unmount", "mounts", "chmod", "include", "restore",
        "dir", "recent", "rw", "ro", "pause", "resume",
        "bridge", "chat", "local-config", "profile", "autostop", "secrets", "ignore",
        "history", "undo", "stats", "logs", "quiet",
        "reconnect", "status", "url", "copy", "test", "clear", "help", "exit", "quit",
    ]
    ui.setup_readline(cli_commands, HISTORY_FILE)

    def current_prompt(for_readline: bool = True) -> str:
        mounts = mount_manager.list_mounts()
        with state_lock:
            any_rw = bool(state["writable"]) or any(m.mode == "rw" for m in mounts)
            return ui.build_prompt(
                theme,
                any_rw,
                state["paused"],
                for_readline=for_readline,
                mount_count=len(mounts),
            )

    console.current_prompt_fn = lambda: current_prompt(for_readline=True)
    console.current_prompt_display_fn = lambda: current_prompt(for_readline=False)

    while True:
        try:
            console.prompt_active = True
            cmd = input(current_prompt(for_readline=True)).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            shutdown()
        finally:
            console.prompt_active = False

        touch_activity()
        if not cmd:
            continue

        parts = cmd.split(maxsplit=1)
        verb = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if verb in ("exit", "quit", "q"):
            shutdown()
        elif verb in ("help", "?"):
            console.print_block(ui.render_help(theme))
        elif verb == "mounts":
            console.print_block(ui.render_mounts(theme, mount_manager.list_mounts()))
        elif verb == "mount":
            if not arg:
                print(ui.step_info(theme, "استفاده: mount <path> [as <alias>] [ro|rw]"))
            else:
                m_path, m_alias, m_mode = _parse_mount_command(arg)
                _add_mount_from_spec(m_path, alias=m_alias, mode=m_mode, cfg=cfg)
        elif verb == "allow":
            if not arg:
                print(ui.step_info(theme, "استفاده: allow <file_path> [ro|rw]"))
            else:
                m_path, m_alias, m_mode = _parse_mount_command(arg)
                _add_mount_from_spec(m_path, alias=m_alias, mode=m_mode, cfg=cfg)
        elif verb == "unmount":
            if not arg:
                print(ui.step_info(theme, "استفاده: unmount <alias|شماره|مسیر> [subpath]"))
            else:
                target_mount, target_sub, target_err = _resolve_cli_target(arg)
                if target_mount is None:
                    print(ui.step_warn(theme, target_err or "هدف پیدا نشد."))
                elif target_sub is None:
                    ok_rm, msg_rm = mount_manager.remove(target_mount.alias)
                    primary = mount_manager.primary()
                    with state_lock:
                        state["root"] = primary.path if primary else None
                    print(ui.step_ok(theme, msg_rm) if ok_rm else ui.step_warn(theme, msg_rm))
                else:
                    ok_ex, msg_ex = mount_manager.exclude(target_mount.alias, target_sub)
                    print(ui.step_ok(theme, msg_ex) if ok_ex else ui.step_warn(theme, msg_ex))
        elif verb in ("include", "restore"):
            if not arg:
                print(ui.step_info(theme, "استفاده: include <alias|شماره|مسیر>/<subpath>"))
            else:
                target_mount, target_sub, target_err = _resolve_cli_target(arg)
                if target_mount is None:
                    print(ui.step_warn(theme, target_err or "هدف پیدا نشد."))
                elif target_sub is None:
                    print(ui.step_warn(theme, "برای include باید یک زیرمسیر مشخص کنید (مثلاً include project src)."))
                else:
                    ok_inc, msg_inc = mount_manager.include(target_mount.alias, target_sub)
                    print(ui.step_ok(theme, msg_inc) if ok_inc else ui.step_warn(theme, msg_inc))
        elif verb == "chmod":
            c_parts = _split_cli_tokens(arg)
            if len(c_parts) != 2 or c_parts[1].lower() not in ("ro", "rw"):
                print(ui.step_info(theme, "استفاده: chmod <alias|شماره> <ro|rw>"))
            else:
                ok_cm, msg_cm = mount_manager.set_mode(c_parts[0], c_parts[1].lower())
                print(ui.step_ok(theme, msg_cm) if ok_cm else ui.step_warn(theme, msg_cm))
        elif verb == "rw":
            target_alias = arg if arg else None
            ok_rw, msg_rw = mount_manager.set_mode(target_alias, "rw")
            with state_lock:
                state["writable"] = True
            print(ui.step_warn(theme, msg_rw, "تغییرات بکاپ خودکار دارند (undo).") if ok_rw else ui.step_warn(theme, msg_rw))
        elif verb == "ro":
            target_alias = arg if arg else None
            ok_ro, msg_ro = mount_manager.set_mode(target_alias, "ro")
            if target_alias is None or target_alias == "all":
                with state_lock:
                    state["writable"] = False
            print(ui.step_ok(theme, msg_ro) if ok_ro else ui.step_warn(theme, msg_ro))
        elif verb == "pause":
            with state_lock:
                state["paused"] = True
            print(ui.step_warn(theme, "دسترسی هوش مصنوعی موقتاً متوقف شد (Paused / HTTP 503)"))
        elif verb == "resume":
            with state_lock:
                state["paused"] = False
            print(ui.step_ok(theme, "دسترسی هوش مصنوعی از سر گرفته شد"))
        elif verb == "bridge":
            if not arg or arg == "full":
                is_full = arg == "full"
                b_data = agent_bridge.read(limit=50 if is_full else 5)
                console.print_block(ui.render_bridge(theme, agent_bridge.info(), b_data.get("messages", []), full=is_full))
            elif arg in ("on", "off"):
                val = arg == "on"
                with state_lock:
                    state["bridge_enabled"] = val
                agent_bridge.enabled = val
                cfg["bridge_enabled"] = val
                save_config(cfg)
                print(ui.step_ok(theme, f"Agent Bridge {'فعال' if val else 'غیرفعال'} شد"))
            elif arg == "clear":
                agent_bridge.clear()
                print(ui.step_ok(theme, "پیام‌های Agent Bridge از حافظه رم پاک شدند."))
            elif arg.startswith("send "):
                msg_text = arg[5:].strip()
                if msg_text:
                    entry = agent_bridge.post(msg_text, sender="user", topic="note")
                    print(ui.step_ok(theme, f"پیام #{entry['id']} در پل ثبت شد (RAM)"))
            elif arg == "export" or arg.startswith("export "):
                dest_raw = _cli_path(arg[6:]) if arg.startswith("export ") else ""
                dest = Path(os.path.expanduser(dest_raw)) if dest_raw else (BASE_DIR / "bridge-export.md")
                out_p = agent_bridge.export_markdown(dest)
                print(ui.step_ok(theme, "خروجی پل ذخیره شد", str(out_p)))
            else:
                print(ui.step_info(theme, "استفاده: bridge [full | on | off | send <msg> | export [path] | clear]"))
        elif verb == "chat":
            if not arg:
                cur_chat = agent_bridge.get_attached_chat()
                print(ui.step_info(theme, f"Attached Chat: {cur_chat or '(هیچ فایلی متصل نیست)'}"))
            elif arg == "off":
                agent_bridge.detach_chat()
                print(ui.step_ok(theme, "اتصال فایل چت ایجنت محلی قطع شد."))
            else:
                try:
                    cp = agent_bridge.attach_chat(Path(_cli_path(arg)))
                    print(ui.step_ok(theme, "چت ایجنت محلی متصل شد", str(cp)))
                except OSError as exc:
                    print(ui.step_fail(theme, "خطا در اتصال فایل چت", str(exc)))
        elif verb == "local-config":
            console.print_block(ui.render_local_config(theme, port))
        elif verb == "profile":
            p_parts = arg.split(maxsplit=1)
            sub = p_parts[0].lower() if p_parts else "list"
            pname = p_parts[1].strip() if len(p_parts) > 1 else ""
            profiles = cfg.setdefault("profiles", {})
            if sub == "list":
                console.print_block(ui.render_profiles(theme, profiles))
            elif sub == "save" and pname:
                profiles[pname] = {"mounts": mount_manager.to_profile_dicts()}
                save_config(cfg)
                print(ui.step_ok(theme, f"پروفایل '{pname}' ذخیره شد", f"{len(profiles[pname]['mounts'])} mounts"))
            elif sub == "load" and pname:
                if pname not in profiles:
                    print(ui.step_fail(theme, f"پروفایل '{pname}' یافت نشد."))
                else:
                    warns = mount_manager.load_profile_dicts(profiles[pname].get("mounts", []))
                    primary = mount_manager.primary()
                    with state_lock:
                        state["root"] = primary.path if primary else None
                    for w in warns:
                        print(ui.step_warn(theme, "هشدار", w))
                    print(ui.step_ok(theme, f"پروفایل '{pname}' بارگذاری شد"))
            elif sub in ("delete", "del") and pname:
                if pname in profiles:
                    profiles.pop(pname)
                    save_config(cfg)
                    print(ui.step_ok(theme, f"پروفایل '{pname}' حذف شد."))
                else:
                    print(ui.step_warn(theme, f"پروفایل '{pname}' وجود ندارد."))
            else:
                print(ui.step_info(theme, "استفاده: profile [list | save <name> | load <name> | delete <name>]"))
        elif verb == "autostop":
            if not arg:
                with state_lock:
                    cur_m = state["autostop_minutes"]
                print(ui.step_info(theme, f"Autostop: {f'{cur_m} دقیقه' if cur_m > 0 else 'خاموش'} (استفاده: autostop 30 | autostop off)"))
            elif arg == "off" or arg == "0":
                with state_lock:
                    state["autostop_minutes"] = 0
                cfg["autostop_minutes"] = 0
                save_config(cfg)
                print(ui.step_ok(theme, "تایمر خاموشی خودکار (Autostop) خاموش شد."))
            elif arg.isdigit() and int(arg) > 0:
                mins = int(arg)
                with state_lock:
                    state["autostop_minutes"] = mins
                cfg["autostop_minutes"] = mins
                save_config(cfg)
                print(ui.step_ok(theme, f"خاموشی خودکار روی {mins} دقیقه بی‌کاری تنظیم شد."))
            else:
                print(ui.step_warn(theme, "مقدار نامعتبر؛ عدد دقیقه یا off وارد کنید."))
        elif verb == "secrets":
            if arg in ("on", "off"):
                val = arg == "on"
                with state_lock:
                    state["block_secrets"] = val
                cfg["block_secrets"] = val
                save_config(cfg)
                print(ui.step_ok(theme, f"Secret Shield {'فعال' if val else 'غیرفعال'} شد"))
            else:
                with state_lock:
                    cur = state["block_secrets"]
                print(ui.step_info(theme, f"Secret Shield: {'ON' if cur else 'OFF'} (استفاده: secrets on | secrets off)"))
        elif verb == "ignore":
            if arg in ("on", "off"):
                val = arg == "on"
                with state_lock:
                    state["respect_gitignore"] = val
                cfg["respect_gitignore"] = val
                save_config(cfg)
                print(ui.step_ok(theme, f"فیلتر .gitignore {'فعال' if val else 'غیرفعال'} شد"))
            else:
                with state_lock:
                    cur = state["respect_gitignore"]
                print(ui.step_info(theme, f".gitignore filter: {'ON' if cur else 'OFF'} (استفاده: ignore on | ignore off)"))
        elif verb == "recent":
            primary = mount_manager.primary()
            console.print_block(ui.render_recent_folders(theme, cfg.get("recent_folders", []), primary.path if primary else None))
        elif verb == "dir":
            if not arg:
                print(ui.step_info(theme, "استفاده: dir <مسیر> یا dir <شماره از recent>"))
            elif arg.isdigit():
                recents = cfg.get("recent_folders", [])
                idx = int(arg) - 1
                if 0 <= idx < len(recents):
                    set_shared_folder(recents[idx], cfg)
                else:
                    print(ui.step_fail(theme, f"شماره {arg} در لیست پوشه‌های اخیر نیست."))
            else:
                set_shared_folder(_cli_path(arg), cfg)
        elif verb == "history":
            console.print_block(ui.render_history(theme, change_history.list_entries()))
        elif verb == "undo":
            primary = mount_manager.primary()
            u_ok, u_msg = change_history.undo_last(primary.path if primary else None)
            print(ui.step_ok(theme, u_msg) if u_ok else ui.step_warn(theme, u_msg))
        elif verb == "stats":
            console.print_block(ui.render_stats(theme, metrics.snapshot()))
        elif verb == "logs":
            limit = int(arg) if arg.isdigit() else 20
            console.print_block(ui.render_logs(theme, metrics.recent_logs(), limit=limit))
        elif verb == "quiet":
            if arg == "on":
                console.quiet = True
            elif arg == "off":
                console.quiet = False
            else:
                console.quiet = not console.quiet
            status_lbl = "روشن (فقط خطاها چاپ می‌شوند)" if console.quiet else "خاموش (همه درخواست‌ها زنده چاپ می‌شوند)"
            print(ui.step_info(theme, f"حالت Quiet {status_lbl}."))
        elif verb == "url":
            print(ui.step_info(theme, f"MCP URL: {theme.style(full_url, theme.bold, theme.bright_cyan)}"))
        elif verb == "copy":
            c_ok, c_info = ui.copy_to_clipboard(full_url)
            if c_ok:
                print(ui.step_ok(theme, "لینک MCP در کلیپ‌بورد کپی شد", c_info))
            else:
                print(ui.step_warn(theme, c_info))
        elif verb == "test":
            ok_now, detail_now = public_self_test(full_url)
            if ok_now:
                print(ui.step_ok(theme, "تست عمومی موفق", detail_now))
            else:
                print(ui.step_fail(theme, "تست عمومی ناموفق", detail_now))
        elif verb == "reconnect":
            print(ui.step_info(theme, "در حال اتصال مجدد تانل..."))
            manual_reconnect_ev.set()
            cur_tp = _get_tunnel_proc()
            if cur_tp is not None and cur_tp.poll() is None:
                cur_tp.terminate()
            for _ in range(30):
                if state.get("tunnel_ready"):
                    break
                time.sleep(0.5)
            if state.get("tunnel_ready"):
                full_url = f"{state['tunnel_url']}{secret_path}"
                print(ui.step_ok(theme, "تانل دوباره متصل شد", full_url))
            else:
                print(ui.step_warn(theme, "اتصال مجدد هنوز برقرار نشده؛ لاگ‌ها را بررسی کنید."))
        elif verb == "status":
            _print_dashboard(full_url, local_url, tunnel_label, _is_tunnel_alive())
        elif verb == "clear":
            sys.stdout.write("\033[2J\033[H")
            sys.stdout.flush()
            _print_dashboard(full_url, local_url, tunnel_label, _is_tunnel_alive())
        else:
            print(ui.step_warn(theme, f"دستور نامعتبر: '{verb}'", "برای لیست کامل دستورات help را بزنید."))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        # Ctrl+C outside the prompt (e.g. during a tunnel wait or self-test): exit cleanly.
        # atexit -> cleanup_processes() detaches all mounts and restores the terminal.
        sys.stdout.write("\n")
        sys.stdout.flush()
        sys.exit(0)
