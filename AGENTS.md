# AGENTS.md — Project Guide & Engineering Rules

This file is the canonical onboarding guide for AI coding agents working on **Local Storage Sharing MCP Server** (currently **v3.11**).

---

## 1. Project Purpose

A lightweight, manual-start **Streamable-HTTP MCP server** on Linux / WSL2 that lets the user:
1. Share one or more local folders and individual files (`ro` / `rw` per mount) with **online AI web apps** (**ChatGPT**, **Claude.ai**, **Gemini**, etc.) over a permanent **ngrok Free Static Domain** (`https://<domain>/mcp/<secret>`), with Cloudflare Quick Tunnel (`--quick`) as a temporary fallback.
2. Connect a **local coding agent** (Antigravity, Claude Code, Cursor, etc.) to a strict localhost-only endpoint (`http://127.0.0.1:8765/local`) for **live two-way AI-to-AI code review** via a pure **In-Memory (RAM-only) Agent Bridge**, plus optional reading of the active agent chat transcript.

---

## 2. Architecture & File Map

| File | Responsibility |
| :--- | :--- |
| `server.py` | Entrypoint, CLI parser & interactive REPL, dual `MCPServer` Starlette ASGI app (`/mcp/<secret>` with 22 remote tools + `/local` with 4 local-agent tools), `MCPHttpMiddleware` (CORS, `OPTIONS 204`, `GET 405`, strict-localhost guard on `/local`, `5MB` body cap, `pause` `503`), `tunnel_supervisor` auto-reconnect, `unmount_all_mounts` on every exit path, `termios` restore, `PR_SET_PDEATHSIG` cleanup. |
| `fs_ops.py` | `MountManager` (multi-folder + single-file `ro`/`rw`, per-mount `excluded` subpaths via `exclude`/`include`), `resolve_safe` (symlink/traversal guard), `rel_is_excluded`, `is_secret_path` (Secret Shield), `GitIgnoreMatcher`, `AgentBridge` (RAM-only + `threading.Condition` long-poll), `parse_chat_transcript` (`.jsonl`/`.json`/`.md`), `ChangeHistory` (in-memory undo stack), `build_directory_tree`, `grep_in_workspace`, `run_git_info`, `build_compact_git_context`. |
| `doc_reader.py` | Document text extraction & visual rendering: `.pdf` (`pdftotext` + `pypdf` fallback), `.docx`/`.xlsx`/`.pptx`/`.odt`/`.ods`/`.odp`/`.epub` (pure Python `zipfile` + XML/HTML), `.rtf` (pure Python + `soffice` fallback), legacy `.doc`/`.xls`/`.ppt` (`soffice`), plus `view_file_visually` (`pdftoppm` / embedded images -> MCP `ImageContent` with **zero OCR/Tesseract**). |
| `ui.py` | Zero-dependency ANSI/Unicode terminal UI: width-aware rounded dashboard (`render_dashboard`) with live `Mounts` indicator, banner, mounts, bridge, help, stats, logs, history, recent folders, mount-count prompt badge, `ConsoleManager` (non-clobbering live event logger), `readline` completion & history, clipboard helper. |
| `run.sh` | Launcher script (`lss-mcp` alias target): strips system proxy env vars and `exec`s `.venv/bin/python server.py "$@"`. |
| `install.sh` | Linux / WSL2 installer: creates `.venv`, installs `requirements.txt`, downloads `ngrok` into `bin/ngrok` if missing. |
| `requirements.txt` | Python dependencies (`mcp>=2.3.0`, `uvicorn>=0.30.0`, `pypdf>=5.0.0`). |
| `test_server.py` | End-to-end `unittest` suite using Starlette `TestClient` (34 tests covering MCP protocol, CORS, `/local` security, multi-mount, nested unmount/exclude, space-safe CLI path handling, Secret Shield, `.gitignore`, undo, bridge, auto-unmount on exit, document parsing, `view_file` `ImageContent`, UI, config/ngrok helpers). |

---

## 3. Non-Negotiable Rules & Invariants

1. **NEVER Touch or Expose User Secrets:**
   - NEVER read, print, modify, overwrite, or commit `config.json`, `.ngrok.yml`, `.cli_history`, `bin/`, or `.venv/` (or any API/ngrok/git tokens).
   - Keep `0o600` permissions on private config files via `write_private_file`.
2. **Zero Background Daemons / Services:**
   - The server must ONLY run manually in the user's foreground terminal (`lss-mcp`).
   - Do NOT install systemd services, cron jobs, `cloudflared service install`, or persistent stdio MCP servers.
   - Child tunnel processes (`ngrok` / `cloudflared`) must use `set_pdeathsig` (`PR_SET_PDEATHSIG`). **Important Linux caveat:** `PR_SET_PDEATHSIG` is bound to the calling OS thread; any long-lived auto-reconnecting tunnel process MUST be spawned from a persistent thread that stays alive until shutdown (like `tunnel_supervisor`), never from a short-lived thread.
3. **Clean Terminal Exit (`Ctrl+C` / `exit`):**
   - Never call `os._exit(0)` from a `SIGINT` handler while GNU `readline` is inside `input()`. Let `SIGINT` raise `KeyboardInterrupt`, restore `orig_termios` (`termios.tcsetattr`), reset ANSI (`\033[0m\033[?25h`), and exit cleanly.
   - Every exit path (`exit`/`quit`, `Ctrl+C`, `SIGTERM`/`SIGHUP`, autostop, `atexit`) must detach **all** mounts via `unmount_all_mounts()` and print the detached list; RAM-only mounts must never look "still shared" after shutdown.
   - Keep `ConsoleManager.log_event` using `for_readline=False` prompt rendering so `\x01`/`\x02` markers are never printed.
4. **Pure RAM Agent Bridge (Zero Clutter):**
   - Never auto-create `bridge/`, `.md` files, or config files inside the user's shared project or agent directories. Disk export happens ONLY when the user explicitly runs `bridge export`.
5. **Dual Endpoint Security:**
   - `/mcp/<secret>`: remote endpoint for online AI websites (`enable_dns_rebinding_protection=False`, CORS enabled, `GET` returns `405` for stateless Streamable-HTTP, `structured_output=False` on all tools, proper `ToolAnnotations`).
   - `/local`: strict localhost-only endpoint (`_is_strict_localhost` requires `127.0.0.1`/`::1`/`testclient`, NO `X-Forwarded-For`/`CF-Connecting-IP`/`Forwarded` headers, and localhost `Host` header — otherwise returns `404`). Keep `/local` limited to the 4 bridge tools (`reviewer_ask`, `reviewer_attach_chat`, `reviewer_read`, `reviewer_wait`).
6. **VPN TUN Mode Compatibility:**
   - The host uses VPN TUN mode + system proxy. `run.sh`, `build_tunnel_env()`, and `public_self_test()` must strip `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` so local/tunnel traffic routes directly through TUN.
7. **No Local OCR (Use Native Vision via `ImageContent`):**
   - Do not add Tesseract or local OCR dependencies. Visual/scanned PDFs, standalone images, and rendered Office pages are served via `view_file` as MCP `ImageContent` for the online AI's vision model.
8. **Terminal UI / BiDi Safety:**
   - Do not mix RTL (Persian) text and emojis inside fixed-width LTR box borders (`render_dashboard`, `render_banner`) — it breaks GNOME Terminal BiDi alignment and wrapping. Keep boxes clean English/ASCII and width-aware (`_term_width`).
9. **Syncing to the Public GitHub Repo:**
   - Public repo path: `/home/coding/Codes/Projects/local-storage-sharing-mcp-server` (`origin main`).
   - Only copy public files (`server.py`, `fs_ops.py`, `doc_reader.py`, `ui.py`, `run.sh`, `install.sh`, `requirements.txt`, `README.md`, `AGENTS.md`, `test_server.py`, `.gitignore`). Verify `git status` before committing so no secret or local runtime file ever enters git.
10. **Nested Unmount (`unmount <alias|n> <subpath>`) Must Stay Consistent:**
    - Per-mount `excluded` paths are enforced in `MountManager.resolve` (via `_assert_visible`) **and** pruned in every directory walker: `list_files`, `get_directory_tree`, `search_files`, `grep_search`, and `search`.
    - Never hide an excluded path in listings only, or block it only in `resolve`; a path is either fully inaccessible (read/write/list/search/tree) or not excluded at all. Keep `to_profile_dicts`/`load_profile_dicts` round-tripping `excluded`.
11. **CLI Path Arguments Must Never Be Split on Raw Whitespace:**
    - All REPL path inputs go through `_split_cli_tokens` / `_cli_path` / `_parse_mount_command` / `_resolve_cli_target` in `server.py` (shlex-based), so spaces, quotes (`"a b"`), and backslash escapes (`a\ b`) work everywhere.
    - `unmount`/`include` accept an alias, a numeric index, `alias/sub`, or any absolute/relative path; do not regress to `arg.split(maxsplit=1)`.
    - `ui.setup_readline` escapes spaces/backslashes in completions to match this tokenizer.

---

## 4. Verification Commands

Always run these from `/home/coding/.local-storage-sharing-mcp` after any change:

```bash
cd /home/coding/.local-storage-sharing-mcp
./.venv/bin/python -m unittest test_server.py -v
./run.sh --help >/dev/null && echo "OK"
```

When changing `VERSION` in `server.py`, keep `README.md`, `ui.py` (`render_help`), and `test_server.py` aligned.
