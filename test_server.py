import base64
import json
import os
import stat
import subprocess
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

from starlette.testclient import TestClient

import doc_reader
import fs_ops
import server
import ui


class MCPServerCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)

        self.root_dir = Path(self.tmp_dir.name) / "shared_proj"
        self.root_dir.mkdir(parents=True, exist_ok=True)
        (self.root_dir / "hello.txt").write_text("line1\nline2\nline3\nhello world\n", encoding="utf-8")
        (self.root_dir / "sub").mkdir()
        (self.root_dir / "sub" / "nested.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
        (self.root_dir / "bin.dat").write_bytes(b"\x00\x01\x02\x03binary")
        (self.root_dir / ".env").write_text("API_KEY=supersecret\n", encoding="utf-8")
        (self.root_dir / ".env.example").write_text("API_KEY=changeme\n", encoding="utf-8")
        (self.root_dir / "server.key").write_text("PRIVATE KEY\n", encoding="utf-8")
        (self.root_dir / ".gitignore").write_text("ignored.log\nignored_dir/\n", encoding="utf-8")
        (self.root_dir / "ignored.log").write_text("noise log\n", encoding="utf-8")
        (self.root_dir / "ignored_dir").mkdir()
        (self.root_dir / "ignored_dir" / "secret_cache.txt").write_text("cached\n", encoding="utf-8")

        self.orig_bridge = server.agent_bridge
        server.agent_bridge = fs_ops.AgentBridge()
        server.mount_manager.clear()

        with server.state_lock:
            server.state["root"] = self.root_dir
            server.state["writable"] = False
            server.state["paused"] = False
            server.state["block_secrets"] = True
            server.state["respect_gitignore"] = True
            server.state["bridge_enabled"] = True

        server.change_history.clear()
        self.secret_path = "/mcp/test-fixed-token-123"
        self.app, _ = server.build_http_app(server.mcp, self.secret_path)

    def tearDown(self):
        server.agent_bridge = self.orig_bridge
        server.mount_manager.clear()
        with server.state_lock:
            server.state["root"] = None
            server.state["paused"] = False
            server.state["writable"] = False
            server.state["block_secrets"] = True
            server.state["respect_gitignore"] = True
            server.state["bridge_enabled"] = True
        server.change_history.clear()

    def _rpc(self, client: TestClient, method: str, params: dict | None = None, req_id: int = 1, **kwargs):
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        return client.post(self.secret_path, json=payload, **kwargs)

    def _call_tool_content(self, client: TestClient, name: str, arguments: dict) -> list[dict]:
        r = self._rpc(
            client,
            "tools/call",
            {"name": name, "arguments": arguments},
            headers={"Accept": "application/json, text/event-stream"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["result"]["content"]

    def _call_tool(self, client: TestClient, name: str, arguments: dict) -> str:
        return self._call_tool_content(client, name, arguments)[0]["text"]

    def test_origins_and_cors_headers(self):
        origins = [
            "https://chatgpt.com",
            "https://claude.ai",
            "https://gemini.google.com",
        ]
        with TestClient(self.app) as client:
            for origin in origins:
                resp = self._rpc(
                    client,
                    "initialize",
                    {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "web-ai", "version": "2.0"},
                    },
                    headers={
                        "Origin": origin,
                        "Accept": "application/json, text/event-stream",
                    },
                )
                self.assertEqual(resp.status_code, 200, f"Failed for {origin}: {resp.text}")
                self.assertEqual(resp.headers.get("access-control-allow-origin"), origin)
                self.assertIn("POST", resp.headers.get("access-control-allow-methods", ""))

    def test_options_preflight(self):
        with TestClient(self.app) as client:
            resp = client.options(
                self.secret_path,
                headers={
                    "Origin": "https://chatgpt.com",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "content-type, accept",
                },
            )
            self.assertEqual(resp.status_code, 204)
            self.assertEqual(resp.headers.get("access-control-allow-origin"), "https://chatgpt.com")
            self.assertIn("POST", resp.headers.get("access-control-allow-methods", ""))
            self.assertEqual(resp.headers.get("access-control-allow-headers"), "content-type, accept")

    def test_get_returns_405_without_hanging(self):
        with TestClient(self.app) as client:
            resp = client.get(self.secret_path, headers={"Accept": "text/event-stream"})
            self.assertEqual(resp.status_code, 405)
            self.assertIn("POST", resp.headers.get("allow", ""))

    def test_non_secret_paths_return_404(self):
        with TestClient(self.app) as client:
            for path in ("/", "/mcp", "/.well-known/oauth-protected-resource"):
                resp = client.get(path)
                self.assertEqual(resp.status_code, 404, f"Expected 404 for {path}")

    def test_post_without_accept_header_succeeds(self):
        with TestClient(self.app) as client:
            resp = client.post(
                self.secret_path,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "minimal", "version": "2.0"},
                    },
                },
                headers={"Accept": ""},
            )
            self.assertEqual(resp.status_code, 200, resp.text)

    def test_trailing_slash_succeeds_without_redirect(self):
        with TestClient(self.app) as client:
            resp = client.post(
                self.secret_path + "/",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                headers={"Accept": "application/json, text/event-stream"},
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 200, resp.text)

    def test_notifications_initialized_returns_202(self):
        with TestClient(self.app) as client:
            resp = client.post(
                self.secret_path,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers={"Accept": "application/json, text/event-stream"},
            )
            self.assertEqual(resp.status_code, 202, resp.text)

    def test_tools_list_annotations_and_no_output_schema(self):
        with TestClient(self.app) as client:
            resp = self._rpc(
                client,
                "tools/list",
                {},
                headers={"Accept": "application/json, text/event-stream"},
            )
            self.assertEqual(resp.status_code, 200)
            tools = resp.json()["result"]["tools"]
            by_name = {t["name"]: t for t in tools}

            expected_ro = {
                "get_workspace_info",
                "list_files",
                "get_directory_tree",
                "search_files",
                "grep_search",
                "read_file",
                "view_file",
                "read_multiple_files",
                "get_file_info",
                "git_info",
                "read_chat_log",
                "read_agent_chat",
                "bridge_read",
                "search",
                "fetch",
            }
            expected_rw = {
                "bridge_reply",
                "bridge_post",
                "write_file",
                "edit_file",
                "create_directory",
                "move_path",
                "delete_path",
            }
            self.assertEqual(set(by_name.keys()), expected_ro | expected_rw)

            for name in expected_ro:
                tool = by_name[name]
                self.assertNotIn("outputSchema", tool, f"{name} should not expose outputSchema")
                self.assertTrue(
                    tool.get("annotations", {}).get("readOnlyHint"),
                    f"{name} missing readOnlyHint=True: {tool.get('annotations')}",
                )

            for name in expected_rw:
                self.assertFalse(by_name[name].get("annotations", {}).get("readOnlyHint"))

    def test_tool_calls_read_search_fetch_write_and_traversal(self):
        with TestClient(self.app) as client:
            info = self._call_tool(client, "get_workspace_info", {})
            self.assertIn("shared_proj", info)
            self.assertIn("read-only", info)

            listed = self._call_tool(client, "list_files", {"recursive": True})
            self.assertIn("hello.txt", listed)
            self.assertIn("sub/nested.py", listed)

            found = self._call_tool(client, "search_files", {"pattern": "*.py"})
            self.assertIn("sub/nested.py", found)

            self.assertIn("hello world", self._call_tool(client, "read_file", {"path": "hello.txt"}))
            self.assertIn("hello world", self._call_tool(client, "read_file", {"path": "/hello.txt"}))
            self.assertIn("hello world", self._call_tool(client, "read_file", {"path": "shared_proj/hello.txt"}))
            self.assertEqual(
                self._call_tool(client, "read_file", {"path": "hello.txt", "start_line": 2, "end_line": 3}),
                "line2\nline3\n",
            )

            self.assertTrue(self._call_tool(client, "read_file", {"path": "bin.dat"}).startswith("Error:"))
            traversal = self._call_tool(client, "read_file", {"path": "../../etc/passwd"})
            self.assertTrue(traversal.startswith("Error:"), traversal)
            self.assertNotIn("UnexpectedToolError", traversal)

            search_res = json.loads(self._call_tool(client, "search", {"query": "greet"}))
            self.assertTrue(any(item["id"] == "sub/nested.py" for item in search_res["results"]))

            fetch_res = json.loads(self._call_tool(client, "fetch", {"id": "sub/nested.py"}))
            self.assertEqual(fetch_res["id"], "sub/nested.py")
            self.assertIn("def greet", fetch_res["text"])

            blocked = self._call_tool(client, "write_file", {"path": "new.txt", "content": "abc"})
            self.assertIn("READ-ONLY", blocked)

            with server.state_lock:
                server.state["writable"] = True
            wrote = self._call_tool(client, "write_file", {"path": "new.txt", "content": "abc"})
            self.assertIn("Successfully wrote", wrote)
            self.assertEqual((self.root_dir / "new.txt").read_text(encoding="utf-8"), "abc")

    def test_secret_shield_blocks_sensitive_files_and_allows_templates(self):
        with TestClient(self.app) as client:
            for secret_name in (".env", "server.key"):
                res = self._call_tool(client, "read_file", {"path": secret_name})
                self.assertIn("Secret Shield", res)

            # Safe template is allowed
            tpl = self._call_tool(client, "read_file", {"path": ".env.example"})
            self.assertIn("API_KEY=changeme", tpl)

            # Hidden from listing and search
            listed = self._call_tool(client, "list_files", {"recursive": True})
            self.assertNotIn(".env\n", listed)
            self.assertNotIn("server.key", listed)
            self.assertIn(".env.example", listed)

            # Disabling Secret Shield allows reading .env
            with server.state_lock:
                server.state["block_secrets"] = False
            allowed = self._call_tool(client, "read_file", {"path": ".env"})
            self.assertIn("supersecret", allowed)

    def test_gitignore_filtering_and_toggle(self):
        with TestClient(self.app) as client:
            listed = self._call_tool(client, "list_files", {"recursive": True})
            self.assertNotIn("ignored.log", listed)
            self.assertNotIn("secret_cache.txt", listed)

            tree = self._call_tool(client, "get_directory_tree", {})
            self.assertNotIn("ignored.log", tree)
            self.assertNotIn("ignored_dir", tree)

            with server.state_lock:
                server.state["respect_gitignore"] = False
            listed_all = self._call_tool(client, "list_files", {"recursive": True})
            self.assertIn("ignored.log", listed_all)
            self.assertIn("secret_cache.txt", listed_all)

    def test_search_files_parent_venv_and_leading_slash_regression(self):
        # Bug 3 regression: shared root sits inside a parent folder named '.venv'
        parent_venv = Path(self.tmp_dir.name) / ".venv" / "my_project"
        parent_venv.mkdir(parents=True)
        (parent_venv / "app.py").write_text("print('ok')\n", encoding="utf-8")

        with server.state_lock:
            server.state["root"] = parent_venv
        with TestClient(self.app) as client:
            res = self._call_tool(client, "search_files", {"pattern": "*.py"})
            self.assertIn("app.py", res)
            res_slash = self._call_tool(client, "search_files", {"pattern": "/**/*.py"})
            self.assertIn("app.py", res_slash)

    def test_symlink_escape_blocked(self):
        outside = Path(self.tmp_dir.name) / "outside_secret.txt"
        outside.write_text("top secret outside\n", encoding="utf-8")
        link_path = self.root_dir / "escape_link.txt"
        try:
            os.symlink(outside, link_path)
        except OSError:
            self.skipTest("Symlinks not supported in this environment")

        with TestClient(self.app) as client:
            res = self._call_tool(client, "read_file", {"path": "escape_link.txt"})
            self.assertTrue(res.startswith("Error:"), res)
            listed = self._call_tool(client, "list_files", {"recursive": True})
            self.assertNotIn("escape_link.txt", listed)
            grep_res = self._call_tool(client, "grep_search", {"query": "top secret outside"})
            self.assertNotIn("escape_link.txt", grep_res)

    def test_grep_search_tree_batch_read_and_file_info(self):
        with TestClient(self.app) as client:
            grep_lit = self._call_tool(client, "grep_search", {"query": "greet", "file_glob": "*.py"})
            self.assertIn("sub/nested.py:1: def greet():", grep_lit)

            grep_re = self._call_tool(
                client,
                "grep_search",
                {"query": r"line\d", "regex": True, "context_lines": 1},
            )
            self.assertIn("hello.txt:1: line1", grep_re)

            bad_re = self._call_tool(client, "grep_search", {"query": "[unclosed", "regex": True})
            self.assertTrue(bad_re.startswith("Error:"))

            tree = self._call_tool(client, "get_directory_tree", {"max_depth": 2})
            self.assertIn("├── sub/", tree)
            self.assertIn("hello.txt", tree)

            batch = self._call_tool(
                client,
                "read_multiple_files",
                {"paths": ["hello.txt", "sub/nested.py", "missing.txt"]},
            )
            self.assertIn("=== hello.txt ===", batch)
            self.assertIn("=== sub/nested.py ===", batch)
            self.assertIn("Error: does not exist", batch)

            meta = json.loads(self._call_tool(client, "get_file_info", {"path": "hello.txt"}))
            self.assertEqual(meta["type"], "text")
            self.assertEqual(meta["line_count"], 4)
            self.assertEqual(len(meta["sha256"]), 64)

    def test_edit_mkdir_move_delete_and_undo_history(self):
        with TestClient(self.app) as client:
            # All write tools blocked in RO mode
            self.assertIn("READ-ONLY", self._call_tool(client, "edit_file", {
                "path": "hello.txt", "old_text": "line2", "new_text": "LINE_TWO",
            }))
            self.assertIn("READ-ONLY", self._call_tool(client, "create_directory", {"path": "newdir"}))
            self.assertIn("READ-ONLY", self._call_tool(client, "move_path", {"src": "hello.txt", "dst": "h2.txt"}))
            self.assertIn("READ-ONLY", self._call_tool(client, "delete_path", {"path": "hello.txt"}))

            with server.state_lock:
                server.state["writable"] = True

            # Edit with diff
            edit_out = self._call_tool(client, "edit_file", {
                "path": "hello.txt", "old_text": "line2", "new_text": "LINE_TWO",
            })
            self.assertIn("-line2", edit_out)
            self.assertIn("+LINE_TWO", edit_out)

            # Ambiguous edit rejected unless replace_all=True
            self._call_tool(client, "write_file", {"path": "dup.txt", "content": "foo\nfoo\n"})
            ambig = self._call_tool(client, "edit_file", {"path": "dup.txt", "old_text": "foo", "new_text": "bar"})
            self.assertIn("matched 2 times", ambig)
            self._call_tool(client, "edit_file", {
                "path": "dup.txt", "old_text": "foo", "new_text": "bar", "replace_all": True,
            })
            self.assertEqual((self.root_dir / "dup.txt").read_text(encoding="utf-8"), "bar\nbar\n")

            # mkdir, move, delete
            self.assertIn("Created directory", self._call_tool(client, "create_directory", {"path": "dir_a/sub_b"}))
            self.assertTrue((self.root_dir / "dir_a" / "sub_b").is_dir())

            self.assertIn("Moved", self._call_tool(client, "move_path", {"src": "dup.txt", "dst": "dir_a/dup2.txt"}))
            self.assertTrue((self.root_dir / "dir_a" / "dup2.txt").is_file())

            self.assertIn("Deleted file", self._call_tool(client, "delete_path", {"path": "dir_a/dup2.txt"}))
            self.assertFalse((self.root_dir / "dir_a" / "dup2.txt").exists())

            # Cannot delete root
            self.assertIn("Cannot delete the shared root", self._call_tool(client, "delete_path", {"path": "."}))

            # Undo sequence restores everything step by step
            ok, _ = server.change_history.undo_last(self.root_dir)
            self.assertTrue(ok)
            self.assertTrue((self.root_dir / "dir_a" / "dup2.txt").is_file())

            ok, _ = server.change_history.undo_last(self.root_dir)
            self.assertTrue(ok)
            self.assertTrue((self.root_dir / "dup.txt").is_file())

    def test_git_info_tool(self):
        with TestClient(self.app) as client:
            no_git = self._call_tool(client, "git_info", {"action": "status"})
            self.assertIn("not a git repository", no_git.lower())

            subprocess.run(["git", "init"], cwd=str(self.root_dir), capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(self.root_dir), check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(self.root_dir), check=True)
            subprocess.run(["git", "add", "hello.txt"], cwd=str(self.root_dir), check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(self.root_dir), capture_output=True, check=True)

            log_out = self._call_tool(client, "git_info", {"action": "log"})
            self.assertIn("init", log_out)
            status_out = self._call_tool(client, "git_info", {"action": "status"})
            self.assertIn("##", status_out)

    def test_pause_kill_switch_and_oversized_body(self):
        with TestClient(self.app) as client:
            with server.state_lock:
                server.state["paused"] = True
            paused_resp = self._rpc(
                client,
                "tools/list",
                {},
                headers={"Accept": "application/json, text/event-stream"},
            )
            self.assertEqual(paused_resp.status_code, 503)

            with server.state_lock:
                server.state["paused"] = False
            resumed_resp = self._rpc(
                client,
                "tools/list",
                {},
                headers={"Accept": "application/json, text/event-stream"},
            )
            self.assertEqual(resumed_resp.status_code, 200)

            oversized = b"{" + b" " * (server.MAX_REQUEST_BODY_BYTES + 10) + b"}"
            big_resp = client.post(
                self.secret_path,
                content=oversized,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
            self.assertEqual(big_resp.status_code, 413)

    def test_multi_mount_and_single_file_rw_ro(self):
        chat_dir = Path(self.tmp_dir.name) / "chat_logs"
        chat_dir.mkdir()
        (chat_dir / "session.md").write_text("User: check bug\n", encoding="utf-8")

        notes_file = Path(self.tmp_dir.name) / "notes.md"
        notes_file.write_text("initial note\n", encoding="utf-8")
        sibling_secret = Path(self.tmp_dir.name) / "other_secret.txt"
        sibling_secret.write_text("do not read\n", encoding="utf-8")

        server.mount_manager.clear()
        server.mount_manager.add(self.root_dir, alias="project", mode="ro")
        server.mount_manager.add(chat_dir, alias="chats", mode="ro")
        server.mount_manager.add(notes_file, alias="notes.md", mode="rw")

        with TestClient(self.app) as client:
            root_list = self._call_tool(client, "list_files", {"subpath": "."})
            self.assertIn("project/", root_list)
            self.assertIn("chats/", root_list)
            self.assertIn("notes.md", root_list)

            tree = self._call_tool(client, "get_directory_tree", {"subpath": "."})
            self.assertIn("project [ro]/", tree)
            self.assertIn("chats [ro]/", tree)
            self.assertIn("notes.md [FILE, rw]", tree)

            self.assertIn("hello world", self._call_tool(client, "read_file", {"path": "project/hello.txt"}))
            self.assertIn("check bug", self._call_tool(client, "read_file", {"path": "chats/session.md"}))
            self.assertIn("initial note", self._call_tool(client, "read_file", {"path": "notes.md"}))

            # Single-file traversal blocked
            trav = self._call_tool(client, "read_file", {"path": "notes.md/../other_secret.txt"})
            self.assertTrue(trav.startswith("Error:"), trav)

            # RO project folder blocks write, RW single file allows write/edit + undo
            ro_write = self._call_tool(client, "write_file", {"path": "project/blocked.txt", "content": "no"})
            self.assertIn("READ-ONLY", ro_write)

            rw_edit = self._call_tool(client, "edit_file", {
                "path": "notes.md",
                "old_text": "initial note",
                "new_text": "updated note",
            })
            self.assertIn("+updated note", rw_edit)
            self.assertEqual(notes_file.read_text(encoding="utf-8"), "updated note\n")

            ok, _ = server.change_history.undo_last()
            self.assertTrue(ok)
            self.assertEqual(notes_file.read_text(encoding="utf-8"), "initial note\n")

            # Cross-mount grep & search_files
            grep_res = self._call_tool(client, "grep_search", {"query": "check bug"})
            self.assertIn("chats/session.md:1:", grep_res)
            sf_res = self._call_tool(client, "search_files", {"pattern": "*.md"})
            self.assertIn("chats/session.md", sf_res)
            self.assertIn("notes.md", sf_res)

    def test_agent_bridge_read_post_and_disable(self):
        with TestClient(self.app) as client:
            # Even when project is strictly READ-ONLY, bridge_reply & bridge_post work in RAM
            p1 = json.loads(self._call_tool(client, "bridge_reply", {
                "message": "Please fix line 4 in hello.txt",
                "verdict": "changes_requested",
                "topic": "code-review",
            }))
            self.assertTrue(p1["ok"])
            self.assertEqual(p1["id"], 1)
            self.assertEqual(p1["verdict"], "changes_requested")

            p2 = json.loads(self._call_tool(client, "bridge_post", {
                "message": "Fixed!",
                "sender": "local-agent",
                "topic": "reply",
                "reply_to": 1,
            }))
            self.assertEqual(p2["id"], 2)

            r_all = json.loads(self._call_tool(client, "bridge_read", {}))
            self.assertEqual(r_all["storage"], "RAM (in-memory)")
            self.assertEqual(r_all["total_messages"], 2)

            # Explicit export works on demand
            export_path = Path(self.tmp_dir.name) / "exported.md"
            server.agent_bridge.export_markdown(export_path)
            md_text = export_path.read_text(encoding="utf-8")
            self.assertIn("Please fix line 4", md_text)
            self.assertIn("changes_requested", md_text)
            self.assertIn("reply to #1", md_text)

            r_since = json.loads(self._call_tool(client, "bridge_read", {"since_id": 1}))
            self.assertEqual(r_since["returned"], 1)
            self.assertEqual(r_since["messages"][0]["sender"], "local-agent")

            with server.state_lock:
                server.state["bridge_enabled"] = False
            disabled = self._call_tool(client, "bridge_reply", {"message": "test"})
            self.assertIn("disabled", disabled.lower())

    def test_local_endpoint_security_and_two_way_review_flow(self):
        # Initialize git repo in root_dir with an uncommitted change
        subprocess.run(["git", "init"], cwd=str(self.root_dir), capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(self.root_dir), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(self.root_dir), check=True)
        subprocess.run(["git", "add", "hello.txt"], cwd=str(self.root_dir), check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(self.root_dir), capture_output=True, check=True)
        (self.root_dir / "hello.txt").write_text("line1\nchanged_line2\n", encoding="utf-8")

        chat_file = Path(self.tmp_dir.name) / "agent_transcript.jsonl"
        chat_file.write_text(
            "\n".join([
                json.dumps({"type": "USER_INPUT", "created_at": "2026-12-05T10:00:00Z", "content": "Refactor hello.txt"}),
                json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-05T10:00:04Z",
                    "content": "Updated line2.",
                    "tool_calls": [{"name": "edit_file", "result": "Edited hello.txt"}],
                }),
            ]) + "\n",
            encoding="utf-8",
        )

        with TestClient(self.app) as client:
            # 1. /local exposes ONLY the 4 reviewer_* tools
            l_tools_resp = client.post(
                "/local",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                headers={"Accept": "application/json"},
            )
            self.assertEqual(l_tools_resp.status_code, 200)
            l_names = {t["name"] for t in l_tools_resp.json()["result"]["tools"]}
            self.assertEqual(l_names, {"reviewer_ask", "reviewer_attach_chat", "reviewer_read", "reviewer_wait"})

            # 2. /local blocks proxy/external requests with 404
            blk_fwd = client.post(
                "/local",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                headers={"Accept": "application/json", "X-Forwarded-For": "1.2.3.4"},
            )
            self.assertEqual(blk_fwd.status_code, 404)

            blk_host = client.post(
                "/local",
                json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                headers={"Accept": "application/json", "Host": "evil.ngrok-free.app"},
            )
            self.assertEqual(blk_host.status_code, 404)

            # 3. Local agent calls reviewer_ask with transcript_path + include_git_diff
            ask_resp = client.post(
                "/local",
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "reviewer_ask",
                        "arguments": {
                            "message": "Please review my change to hello.txt",
                            "topic": "review",
                            "include_git_diff": True,
                            "transcript_path": str(chat_file),
                        },
                    },
                },
                headers={"Accept": "application/json"},
            )
            self.assertEqual(ask_resp.status_code, 200)
            ask_data = json.loads(ask_resp.json()["result"]["content"][0]["text"])
            self.assertTrue(ask_data["ok"])
            self.assertTrue(ask_data["attached_git_diff"])

            # 4. Remote reviewer reads active agent chat (with tool names & outputs)
            chat_out = self._call_tool(client, "read_agent_chat", {
                "last_n": 10,
                "include_tools": True,
                "include_tool_outputs": True,
            })
            self.assertIn("Refactor hello.txt", chat_out)
            self.assertIn("edit_file", chat_out)
            self.assertIn("Edited hello.txt", chat_out)

            # 5. Remote reviewer reads bridge and sees git diff
            b_read = json.loads(self._call_tool(client, "bridge_read", {}))
            self.assertIn("changed_line2", b_read["messages"][0]["git_context"])

            # 6. Concurrent waiter wakes up immediately when remote reviewer replies
            wait_result = {}

            def do_wait():
                wait_result["res"] = server.agent_bridge.wait_for_reply(
                    since_id=ask_data["id"],
                    timeout_seconds=5,
                    ignore_sender="local-agent",
                )

            t = threading.Thread(target=do_wait)
            t.start()
            time.sleep(0.1)
            self._call_tool(client, "bridge_reply", {
                "message": "Looks great!",
                "verdict": "approved",
                "reply_to": ask_data["id"],
            })
            t.join(timeout=3)
            self.assertTrue(wait_result["res"]["received"])
            self.assertEqual(wait_result["res"]["messages"][0]["verdict"], "approved")

    def test_read_chat_log_antigravity_and_openai(self):
        agy_log = self.root_dir / "transcript.jsonl"
        agy_lines = [
            json.dumps({"type": "USER_INPUT", "created_at": "2026-12-01T10:00:00Z", "content": "Fix the login bug"}),
            json.dumps({
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-01T10:00:05Z",
                "content": "I inspected auth.py and fixed it.",
                "tool_calls": [{"name": "read_file"}, {"name": "edit_file"}],
            }),
            json.dumps({"role": "user", "content": "Now run tests"}),
            json.dumps({"role": "assistant", "content": "All tests pass."}),
        ]
        agy_log.write_text("\n".join(agy_lines) + "\n", encoding="utf-8")

        with TestClient(self.app) as client:
            parsed = self._call_tool(client, "read_chat_log", {
                "path": "transcript.jsonl",
                "last_n": 10,
                "include_tools": True,
            })
            self.assertIn("USER:\nFix the login bug", parsed)
            self.assertIn("ASSISTANT (tools: read_file, edit_file):", parsed)
            self.assertIn("All tests pass.", parsed)

            last_two = self._call_tool(client, "read_chat_log", {
                "path": "transcript.jsonl",
                "last_n": 2,
            })
            self.assertNotIn("Fix the login bug", last_two)
            self.assertIn("Now run tests", last_two)

    def test_workspace_profiles_persistence(self):
        mgr = fs_ops.MountManager()
        mgr.add(self.root_dir, alias="proj", mode="ro")
        note = Path(self.tmp_dir.name) / "pnote.md"
        note.write_text("hi", encoding="utf-8")
        mgr.add(note, alias="pnote.md", mode="rw")
        saved = mgr.to_profile_dicts()

        mgr2 = fs_ops.MountManager()
        warns = mgr2.load_profile_dicts(saved)
        self.assertEqual(warns, [])
        mounts2 = mgr2.list_mounts()
        self.assertEqual(len(mounts2), 2)
        self.assertEqual(mounts2[0].alias, "proj")
        self.assertEqual(mounts2[0].mode, "ro")
        self.assertEqual(mounts2[1].alias, "pnote.md")
        self.assertEqual(mounts2[1].mode, "rw")

    def test_nested_unmount_exclude_include_and_profile(self):
        server.mount_manager.clear()
        server.mount_manager.add(self.root_dir, alias="project", mode="rw")

        ok, msg = server.mount_manager.exclude("project", "sub")
        self.assertTrue(ok, msg)
        with self.assertRaises(PermissionError):
            server.mount_manager.resolve("project/sub/nested.py")
        with self.assertRaises(PermissionError):
            server.mount_manager.resolve(str(self.root_dir / "sub" / "nested.py"))

        _, sibling = server.mount_manager.resolve("project/hello.txt")
        self.assertEqual(sibling.name, "hello.txt")

        ok, msg = server.mount_manager.exclude("project", "hello.txt")
        self.assertTrue(ok, msg)
        with self.assertRaises(PermissionError):
            server.mount_manager.resolve("hello.txt")

        saved = server.mount_manager.to_profile_dicts()
        self.assertEqual(saved[0]["excluded"], ["hello.txt", "sub"])
        restored = fs_ops.MountManager()
        self.assertEqual(restored.load_profile_dicts(saved), [])
        self.assertEqual(restored.list_mounts()[0].excluded, ["hello.txt", "sub"])

        ok, msg = server.mount_manager.include("project", "sub")
        self.assertTrue(ok, msg)
        self.assertTrue(str(server.mount_manager.resolve("project/sub/nested.py")[1]).endswith("nested.py"))
        self.assertFalse(server.mount_manager.include("project", "sub")[0])

        single = Path(self.tmp_dir.name) / "single.md"
        single.write_text("x", encoding="utf-8")
        server.mount_manager.add(single, alias="single.md", mode="ro")
        self.assertFalse(server.mount_manager.exclude("single.md", "x")[0])

    def test_nested_unmount_hides_from_tools_and_blocks_write(self):
        server.mount_manager.clear()
        server.mount_manager.add(self.root_dir, alias="project", mode="rw")
        self.assertTrue(server.mount_manager.exclude("project", "sub")[0])
        self.assertTrue(server.mount_manager.exclude("project", "hello.txt")[0])

        with TestClient(self.app) as client:
            listing = self._call_tool(client, "list_files", {"subpath": ".", "recursive": True})
            self.assertNotIn("sub/nested.py", listing)
            self.assertIn("bin.dat", listing)

            nonrec = self._call_tool(client, "list_files", {"subpath": "."})
            self.assertNotIn("hello.txt", nonrec)

            tree = self._call_tool(client, "get_directory_tree", {"subpath": "."})
            self.assertNotIn("nested.py", tree)

            files = self._call_tool(client, "search_files", {"pattern": "*.py"})
            self.assertNotIn("nested.py", files)

            grep = self._call_tool(client, "grep_search", {"query": "greet"})
            self.assertNotIn("nested.py", grep)

            search = json.loads(self._call_tool(client, "search", {"query": "hello"}))
            self.assertEqual(search["results"], [])

            read = self._call_tool(client, "read_file", {"path": "hello.txt"})
            self.assertTrue(read.startswith("Error:"), read)
            read_sub = self._call_tool(client, "read_file", {"path": "sub/nested.py"})
            self.assertTrue(read_sub.startswith("Error:"), read_sub)

            write = self._call_tool(client, "write_file", {"path": "sub/new.txt", "content": "x"})
            self.assertTrue(write.startswith("Error:"), write)
            self.assertFalse((self.root_dir / "sub" / "new.txt").exists())

            self.assertTrue(server.mount_manager.include("project", "sub")[0])
            self.assertIn("nested.py", self._call_tool(client, "list_files", {"subpath": "sub"}))

    def test_paths_with_spaces_in_cli_and_exclude(self):
        space_dir = self.root_dir / "space dir"
        space_dir.mkdir()
        (space_dir / "nested file.py").write_text("def spaced():\n    return 1\n", encoding="utf-8")
        (self.root_dir / "note with space.txt").write_text("spaced content\n", encoding="utf-8")

        # Tokenizer/target resolver: quotes, escaped spaces, alias+subpath, absolute path, index.
        self.assertEqual(server._cli_path('"/tmp/my folder"'), "/tmp/my folder")
        self.assertEqual(server._cli_path("/tmp/my\\ folder"), "/tmp/my folder")
        self.assertEqual(
            server._parse_mount_command('"/tmp/my folder" as myproj rw'),
            ("/tmp/my folder", "myproj", "rw"),
        )
        # A path literally named "ro"/"rw" must not lose its last segment.
        self.assertEqual(server._parse_mount_command("/tmp/some/ro"), ("/tmp/some/ro", None, "ro"))

        server.mount_manager.clear()
        server.mount_manager.add(self.root_dir, alias="project", mode="rw")

        mount, sub, err = server._resolve_cli_target("project space dir")
        self.assertEqual((mount.alias, sub, err), ("project", "space dir", ""))
        mount, sub, err = server._resolve_cli_target('project "space dir"')
        self.assertEqual((mount.alias, sub, err), ("project", "space dir", ""))
        mount, sub, err = server._resolve_cli_target("1 space dir")
        self.assertEqual((mount.alias, sub, err), ("project", "space dir", ""))
        mount, sub, err = server._resolve_cli_target(str(space_dir))
        self.assertEqual((mount.alias, sub, err), ("project", "space dir", ""))
        mount, sub, err = server._resolve_cli_target(str(self.root_dir / "note with space.txt"))
        self.assertEqual((mount.alias, sub, err), ("project", "note with space.txt", ""))
        self.assertEqual(server._resolve_cli_target("missing thing")[2] != "", True)

        # Excluding a folder and a file whose names contain spaces.
        self.assertTrue(server.mount_manager.exclude("project", "space dir")[0])
        self.assertTrue(server.mount_manager.exclude("project", "note with space.txt")[0])
        with self.assertRaises(PermissionError):
            server.mount_manager.resolve("space dir/nested file.py")
        with self.assertRaises(PermissionError):
            server.mount_manager.resolve("note with space.txt")

        with TestClient(self.app) as client:
            listing = self._call_tool(client, "list_files", {"subpath": ".", "recursive": True})
            self.assertNotIn("space dir/nested file.py", listing)
            self.assertNotIn("note with space.txt", listing)
            read = self._call_tool(client, "read_file", {"path": "note with space.txt"})
            self.assertTrue(read.startswith("Error:"), read)

        self.assertTrue(server.mount_manager.include("project", "space dir")[0])
        self.assertTrue(server.mount_manager.include("project", "note with space.txt")[0])
        self.assertIsNotNone(server.mount_manager.resolve("space dir/nested file.py")[1])

    def test_unmount_all_mounts_on_exit(self):
        server.mount_manager.add(self.root_dir, alias="proj", mode="ro")
        note = Path(self.tmp_dir.name) / "exit-note.md"
        note.write_text("bye", encoding="utf-8")
        server.mount_manager.add(note, alias="exit-note.md", mode="rw")

        labels = server.unmount_all_mounts()

        self.assertEqual(len(labels), 2)
        self.assertIn("proj", labels[0])
        self.assertIn(str(self.root_dir), labels[0])
        self.assertEqual(server.mount_manager.list_mounts(), [])
        with server.state_lock:
            self.assertIsNone(server.state["root"])
            self.assertFalse(server.state["writable"])

    def test_mcp_sdk_logger_silenced(self):
        import logging
        self.assertGreaterEqual(logging.getLogger("mcp.server.streamable_http").level, logging.WARNING)
        self.assertGreaterEqual(logging.getLogger("mcp.server.streamable_http_manager").level, logging.WARNING)

    def test_ui_renders_cleanly_in_plain_mode(self):
        plain_theme = ui.Theme(force_no_color=True)
        self.assertIn("Local Storage Sharing MCP", ui.render_banner(plain_theme, "3.5"))
        self.assertIn("CONNECTED", ui.render_dashboard(plain_theme, {
            "url": "https://example.ngrok-free.app/mcp/abc",
            "local_url": "http://127.0.0.1:8765/local",
            "folder": self.root_dir,
            "mounts": [fs_ops.MountEntry("proj", self.root_dir, "dir", "ro")],
            "tunnel_label": "ngrok",
            "tunnel_alive": True,
            "writable": False,
            "paused": False,
            "bridge_enabled": True,
            "bridge_count": 2,
            "attached_chat": "transcript.jsonl",
            "quiet": True,
            "autostop_minutes": 30,
        }))
        self.assertIn("Active Mounts", ui.render_mounts(plain_theme, [fs_ops.MountEntry("proj", self.root_dir, "dir", "ro")]))
        self.assertIn("Mounts", ui.render_dashboard(plain_theme, {
            "url": "https://example.ngrok-free.app/mcp/abc",
            "mounts": [fs_ops.MountEntry("proj", self.root_dir, "dir", "ro")],
            "tunnel_alive": True,
        }))
        self.assertIn("1 mount", ui.build_prompt(plain_theme, False, False, mount_count=1))
        self.assertIn("2 mounts", ui.build_prompt(plain_theme, False, False, mount_count=2))
        self.assertIn("Two-Way AI Agent Bridge", ui.render_bridge(plain_theme, {"enabled": True, "count": 0}, [], full=True))
        self.assertIn("lss-reviewer-bridge", ui.render_local_config(plain_theme, 8765))
        self.assertIn("Saved Workspace Profiles", ui.render_profiles(plain_theme, {"work": {"mounts": []}}))
        self.assertIn("CLI Commands", ui.render_help(plain_theme))
        self.assertIn("Uptime:", ui.render_stats(plain_theme, server.metrics.snapshot()))
        self.assertIn("Recent Audit Log", ui.render_logs(plain_theme, server.metrics.recent_logs()))
        self.assertIn("AI File Change History", ui.render_history(plain_theme, []))
        self.assertIn("Recent Shared Folders", ui.render_recent_folders(plain_theme, [str(self.root_dir)], self.root_dir))

    def test_config_persistence_and_permissions(self):
        cfg_dir = Path(self.tmp_dir.name) / "cfg"
        cfg_dir.mkdir()
        orig_cfg = server.CONFIG_PATH
        orig_ngrok = server.NGROK_CONFIG_PATH
        try:
            server.CONFIG_PATH = cfg_dir / "config.json"
            server.NGROK_CONFIG_PATH = cfg_dir / ".ngrok.yml"

            cfg1 = server.load_or_init_config()
            cfg1["ngrok_domain"] = "my-mcp.ngrok-free.app"
            cfg1["ngrok_authtoken"] = "ngrok-secret-token"
            server.save_config(cfg1)

            cfg2 = server.load_or_init_config()
            self.assertEqual(cfg1["secret_token"], cfg2["secret_token"])
            self.assertEqual(cfg2["ngrok_domain"], "my-mcp.ngrok-free.app")

            ngrok_yml = server.NGROK_CONFIG_PATH.read_text(encoding="utf-8")
            self.assertIn("ngrok-secret-token", ngrok_yml)
            self.assertIn("web_addr: false", ngrok_yml)

            self.assertEqual(stat.S_IMODE(server.CONFIG_PATH.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(server.NGROK_CONFIG_PATH.stat().st_mode), 0o600)
        finally:
            server.CONFIG_PATH = orig_cfg
            server.NGROK_CONFIG_PATH = orig_ngrok

    def test_find_ngrok_bin(self):
        ngrok_path = server.find_ngrok_bin()
        self.assertIsNotNone(ngrok_path)
        self.assertTrue(Path(ngrok_path).is_file())
        self.assertTrue(os.access(ngrok_path, os.X_OK))

    def test_build_tunnel_env_strips_proxies(self):
        orig = os.environ.copy()
        try:
            os.environ["HTTP_PROXY"] = "http://127.0.0.1:10809"
            os.environ["https_proxy"] = "http://127.0.0.1:10809"
            os.environ["ALL_PROXY"] = "socks5://127.0.0.1:10808"
            env = server.build_tunnel_env()
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
                self.assertNotIn(key, env)
            self.assertEqual(env["NO_PROXY"], "127.0.0.1,localhost")
        finally:
            os.environ.clear()
            os.environ.update(orig)

    def test_run_sh_help_exits_cleanly(self):
        run_sh = Path(__file__).resolve().parent / "run.sh"
        res = subprocess.run(
            [str(run_sh), "--help"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("--setup", res.stdout)
        self.assertIn("--quick", res.stdout)
        self.assertIn("--writable", res.stdout)

    @staticmethod
    def _build_minimal_pdf(pages_text: list[str]) -> bytes:
        """Build a valid multi-page PDF 1.4 with readable ASCII text."""
        objs: list[bytes] = []
        # 1: Catalog, 2: Pages, 3: Font
        num_pages = len(pages_text)
        kids_refs = " ".join(f"{4 + i * 2} 0 R" for i in range(num_pages))
        objs.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
        objs.append(f"2 0 obj\n<< /Type /Pages /Kids [{kids_refs}] /Count {num_pages} >>\nendobj\n".encode("ascii"))
        objs.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")

        for i, ptext in enumerate(pages_text):
            page_obj_num = 4 + i * 2
            content_obj_num = 5 + i * 2
            safe_txt = ptext.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            stream = f"BT\n/F1 12 Tf\n72 720 Td\n({safe_txt}) Tj\nET\n".encode("ascii")
            objs.append(
                f"{page_obj_num} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_obj_num} 0 R >>\nendobj\n".encode("ascii")
            )
            objs.append(
                f"{content_obj_num} 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
                + stream
                + b"\nendstream\nendobj\n"
            )

        out = bytearray(b"%PDF-1.4\n")
        offsets = [0]
        for obj in objs:
            offsets.append(len(out))
            out.extend(obj)
        xref_pos = len(out)
        out.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
        out.extend(b"0000000000 65535 f \n")
        for off in offsets[1:]:
            out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
        out.extend(
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
        )
        return bytes(out)

    @staticmethod
    def _write_zip(path: Path, files: dict[str, str | bytes]) -> None:
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, content in files.items():
                zf.writestr(name, content.encode("utf-8") if isinstance(content, str) else content)

    def test_document_reading_search_and_info_formats(self):
        # 1. PDF (2 pages)
        (self.root_dir / "sample.pdf").write_bytes(
            self._build_minimal_pdf(["PDF Page One TokenAlpha", "PDF Page Two TokenBeta"])
        )

        # 2. DOCX (heading + Persian UTF-8 + table)
        self._write_zip(
            self.root_dir / "report.docx",
            {
                "word/document.xml": (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    "<w:body>"
                    '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Project Summary</w:t></w:r></w:p>'
                    "<w:p><w:r><w:t>سلام دنیا DocxNeedle</w:t></w:r></w:p>"
                    "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>ColA</w:t></w:r></w:p></w:tc>"
                    "<w:tc><w:p><w:r><w:t>ColB</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
                    "</w:body></w:document>"
                ),
            },
        )

        # 3. XLSX (2 sheets, sharedStrings, number, sparse column C1)
        self._write_zip(
            self.root_dir / "budget.xlsx",
            {
                "xl/workbook.xml": (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                    '<sheets><sheet name="Overview" sheetId="1" r:id="rId1"/>'
                    '<sheet name="Details" sheetId="2" r:id="rId2"/></sheets></workbook>'
                ),
                "xl/_rels/workbook.xml.rels": (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                    '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
                    '<Relationship Id="rId2" Target="worksheets/sheet2.xml"/>'
                    "</Relationships>"
                ),
                "xl/sharedStrings.xml": (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                    "<si><t>Item</t></si><si><t>SparseCol</t></si><si><t>DetailRow</t></si></sst>"
                ),
                "xl/worksheets/sheet1.xml": (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                    '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="C1" t="s"><v>1</v></c></row>'
                    '<row r="2"><c r="A2"><v>42</v></c></row>'
                    "</sheetData></worksheet>"
                ),
                "xl/worksheets/sheet2.xml": (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                    '<row r="1"><c r="A1" t="s"><v>2</v></c></row>'
                    "</sheetData></worksheet>"
                ),
            },
        )

        # 4. PPTX (2 slides + speaker notes)
        self._write_zip(
            self.root_dir / "slides.pptx",
            {
                "ppt/slides/slide1.xml": (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                    "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Slide One Title</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
                ),
                "ppt/slides/slide2.xml": (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                    "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Slide Two Body</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
                ),
                "ppt/slides/_rels/slide1.xml.rels": (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" '
                    'Target="../notesSlides/notesSlide1.xml"/>'
                    "</Relationships>"
                ),
                "ppt/notesSlides/notesSlide1.xml": (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<p:notes xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                    "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Presenter Note Alpha</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:notes>"
                ),
            },
        )

        # 5. ODT / ODS / ODP
        self._write_zip(
            self.root_dir / "notes.odt",
            {
                "content.xml": (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
                    'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
                    "<office:body><office:text>"
                    '<text:h text:outline-level="1">ODT Heading</text:h>'
                    "<text:p>ODT Paragraph Body</text:p>"
                    "</office:text></office:body></office:document-content>"
                )
            },
        )
        self._write_zip(
            self.root_dir / "sheet.ods",
            {
                "content.xml": (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
                    'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
                    'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
                    "<office:body><office:spreadsheet>"
                    '<table:table table:name="Data">'
                    "<table:table-row><table:table-cell><text:p>Key</text:p></table:table-cell>"
                    "<table:table-cell><text:p>Val</text:p></table:table-cell></table:table-row>"
                    "</table:table></office:spreadsheet></office:body></office:document-content>"
                )
            },
        )
        self._write_zip(
            self.root_dir / "deck.odp",
            {
                "content.xml": (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
                    'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
                    'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
                    "<office:body><office:presentation>"
                    '<draw:page draw:name="Intro"><draw:frame><draw:text-box><text:p>ODP Slide Text</text:p></draw:text-box></draw:frame></draw:page>'
                    "</office:presentation></office:body></office:document-content>"
                )
            },
        )

        # 6. RTF (including Persian \uN escapes)
        (self.root_dir / "memo.rtf").write_bytes(
            rb"{\rtf1\ansi\ansicpg1252{\fonttbl{\f0 Arial;}}\uc1 Hello RTF \u1587?\u1604?\u1575?\u1605?\par Second RTF Line}"
        )

        # 7. EPUB
        self._write_zip(
            self.root_dir / "book.epub",
            {
                "META-INF/container.xml": (
                    '<?xml version="1.0"?>'
                    '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
                    "</container>"
                ),
                "OEBPS/content.opf": (
                    '<?xml version="1.0"?>'
                    '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
                    '<manifest><item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
                    '<spine><itemref idref="ch1"/></spine></package>'
                ),
                "OEBPS/ch1.xhtml": "<html><body><h1>Chapter 1</h1><p>EPUB Chapter Content</p></body></html>",
            },
        )

        # 8. Corrupt docx
        (self.root_dir / "broken.docx").write_bytes(b"not a zip file")

        with TestClient(self.app) as client:
            # PDF full + pagination
            pdf_text = self._call_tool(client, "read_file", {"path": "sample.pdf"})
            self.assertIn("--- Page 1 ---", pdf_text)
            self.assertIn("TokenAlpha", pdf_text)
            self.assertIn("--- Page 2 ---", pdf_text)
            self.assertIn("TokenBeta", pdf_text)
            pdf_page1 = self._call_tool(client, "read_file", {"path": "sample.pdf", "start_line": 1, "end_line": 2})
            self.assertIn("TokenAlpha", pdf_page1)
            self.assertNotIn("TokenBeta", pdf_page1)

            # pypdf fallback directly
            pypdf_out = doc_reader._extract_pdf_pypdf(self.root_dir / "sample.pdf")
            self.assertIn("TokenAlpha", pypdf_out)
            self.assertIn("TokenBeta", pypdf_out)

            # DOCX
            docx_text = self._call_tool(client, "read_file", {"path": "report.docx"})
            self.assertIn("# Project Summary", docx_text)
            self.assertIn("سلام دنیا DocxNeedle", docx_text)
            self.assertIn("ColA | ColB", docx_text)

            # XLSX
            xlsx_text = self._call_tool(client, "read_file", {"path": "budget.xlsx"})
            self.assertIn("=== Sheet: Overview ===", xlsx_text)
            self.assertIn("Item |  | SparseCol", xlsx_text)
            self.assertIn("42", xlsx_text)
            self.assertIn("=== Sheet: Details ===", xlsx_text)
            self.assertIn("DetailRow", xlsx_text)

            # PPTX
            pptx_text = self._call_tool(client, "read_file", {"path": "slides.pptx"})
            self.assertIn("--- Slide 1 ---", pptx_text)
            self.assertIn("Slide One Title", pptx_text)
            self.assertIn("[Speaker Notes]", pptx_text)
            self.assertIn("Presenter Note Alpha", pptx_text)
            self.assertIn("--- Slide 2 ---", pptx_text)

            # ODF
            self.assertIn("# ODT Heading", self._call_tool(client, "read_file", {"path": "notes.odt"}))
            self.assertIn("Key | Val", self._call_tool(client, "read_file", {"path": "sheet.ods"}))
            self.assertIn("ODP Slide Text", self._call_tool(client, "read_file", {"path": "deck.odp"}))

            # RTF
            rtf_text = self._call_tool(client, "read_file", {"path": "memo.rtf"})
            self.assertIn("Hello RTF سلام", rtf_text)
            self.assertIn("Second RTF Line", rtf_text)

            # EPUB
            epub_text = self._call_tool(client, "read_file", {"path": "book.epub"})
            self.assertIn("Chapter 1", epub_text)
            self.assertIn("EPUB Chapter Content", epub_text)

            # read_multiple_files across text + docs
            batch = self._call_tool(client, "read_multiple_files", {"paths": ["hello.txt", "sample.pdf", "report.docx"]})
            self.assertIn("hello world", batch)
            self.assertIn("TokenAlpha", batch)
            self.assertIn("DocxNeedle", batch)

            # fetch
            fetched = json.loads(self._call_tool(client, "fetch", {"id": "report.docx"}))
            self.assertIn("DocxNeedle", fetched["text"])
            self.assertEqual(fetched["metadata"]["document_format"], "Word (.docx)")

            # get_file_info
            doc_info = json.loads(self._call_tool(client, "get_file_info", {"path": "sample.pdf"}))
            self.assertEqual(doc_info["type"], "document")
            self.assertTrue(doc_info["readable"])
            self.assertEqual(doc_info["document_format"], "PDF")

            bin_info = json.loads(self._call_tool(client, "get_file_info", {"path": "bin.dat"}))
            self.assertEqual(bin_info["type"], "binary")
            self.assertFalse(bin_info["readable"])

            # grep_search & search inside documents
            grep_pdf = self._call_tool(client, "grep_search", {"query": "TokenBeta"})
            self.assertIn("sample.pdf", grep_pdf)
            grep_docx = self._call_tool(client, "grep_search", {"query": "DocxNeedle"})
            self.assertIn("report.docx", grep_docx)

            search_res = json.loads(self._call_tool(client, "search", {"query": "DocxNeedle"}))
            self.assertTrue(any(r["id"] == "report.docx" and "DocxNeedle" in r["snippet"] for r in search_res["results"]))

            # edit_file blocked on documents
            with server.state_lock:
                server.state["writable"] = True
            edit_err = self._call_tool(client, "edit_file", {"path": "report.docx", "old_text": "DocxNeedle", "new_text": "X"})
            self.assertTrue(edit_err.startswith("Error:"))

            # Corrupt document error
            broken_err = self._call_tool(client, "read_file", {"path": "broken.docx"})
            self.assertTrue(broken_err.startswith("Error: Failed to read document"))

            # Unsupported binary error lists supported formats
            bin_err = self._call_tool(client, "read_file", {"path": "bin.dat"})
            self.assertIn("Supported document formats:", bin_err)

    def test_view_file_images_pdf_pages_and_embedded_images(self):
        # Minimal valid 1x1 PNG
        tiny_png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        (self.root_dir / "diagram.png").write_bytes(tiny_png)

        # 2-page PDF
        (self.root_dir / "scanned.pdf").write_bytes(
            self._build_minimal_pdf(["Scanned Page 1", "Scanned Page 2"])
        )

        # DOCX with embedded PNG
        self._write_zip(
            self.root_dir / "with_chart.docx",
            {
                "word/document.xml": (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    "<w:body><w:p><w:r><w:t>See chart</w:t></w:r></w:p></w:body></w:document>"
                ),
                "word/media/chart1.png": tiny_png,
            },
        )

        with TestClient(self.app) as client:
            # 1. Direct PNG via view_file
            img_blocks = self._call_tool_content(client, "view_file", {"path": "diagram.png"})
            self.assertEqual(len(img_blocks), 2)
            self.assertEqual(img_blocks[0]["type"], "text")
            self.assertEqual(img_blocks[1]["type"], "image")
            self.assertEqual(img_blocks[1]["mimeType"], "image/png")
            self.assertEqual(base64.b64decode(img_blocks[1]["data"]), tiny_png)

            # 2. PDF pages rendered via pdftoppm -> JPEG ImageContent
            pdf_blocks = self._call_tool_content(
                client, "view_file", {"path": "scanned.pdf", "start_page": 1, "end_page": 2}
            )
            self.assertEqual(len(pdf_blocks), 3)
            self.assertIn("pages 1-2 of 2", pdf_blocks[0]["text"])
            for blk in pdf_blocks[1:]:
                self.assertEqual(blk["type"], "image")
                self.assertEqual(blk["mimeType"], "image/jpeg")
                raw_jpeg = base64.b64decode(blk["data"])
                self.assertTrue(raw_jpeg.startswith(b"\xff\xd8\xff"))

            # 3. Out-of-bounds PDF page returns clean error
            oob = self._call_tool_content(client, "view_file", {"path": "scanned.pdf", "start_page": 99})
            self.assertTrue(oob[0]["text"].startswith("Error:"))

            # 4. Embedded image extraction from DOCX
            emb_blocks = self._call_tool_content(
                client, "view_file", {"path": "with_chart.docx", "mode": "embedded"}
            )
            self.assertEqual(len(emb_blocks), 2)
            self.assertEqual(emb_blocks[1]["type"], "image")
            self.assertEqual(emb_blocks[1]["mimeType"], "image/png")
            self.assertEqual(base64.b64decode(emb_blocks[1]["data"]), tiny_png)

            # 5. read_file on PNG hints view_file
            read_img_hint = self._call_tool(client, "read_file", {"path": "diagram.png"})
            self.assertIn("view_file", read_img_hint)

            # 6. get_file_info on PNG and PDF
            png_info = json.loads(self._call_tool(client, "get_file_info", {"path": "diagram.png"}))
            self.assertEqual(png_info["type"], "image")
            self.assertTrue(png_info["viewable_visually"])
            self.assertFalse(png_info["readable"])

            pdf_info = json.loads(self._call_tool(client, "get_file_info", {"path": "scanned.pdf"}))
            self.assertEqual(pdf_info["type"], "document")
            self.assertTrue(pdf_info["viewable_visually"])
            self.assertEqual(pdf_info["page_count"], 2)

            # 7. Security: traversal and Secret Shield enforced on view_file
            trav = self._call_tool(client, "view_file", {"path": "../../etc/passwd"})
            self.assertTrue(trav.startswith("Error:"))
            sec = self._call_tool(client, "view_file", {"path": ".env"})
            self.assertIn("Secret Shield", sec)


if __name__ == "__main__":
    unittest.main()
