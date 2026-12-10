import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

try:
    import readline
except ImportError:  # pragma: no cover
    readline = None

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


class Theme:
    """ANSI color palette with automatic NO_COLOR and non-TTY fallback."""

    def __init__(self, force_no_color: bool = False):
        self.enabled = (
            not force_no_color
            and not os.environ.get("NO_COLOR")
            and sys.stdout.isatty()
        )

    def _c(self, code: str) -> str:
        return code if self.enabled else ""

    @property
    def reset(self) -> str:
        return self._c("\033[0m")

    @property
    def bold(self) -> str:
        return self._c("\033[1m")

    @property
    def dim(self) -> str:
        return self._c("\033[2m")

    @property
    def cyan(self) -> str:
        return self._c("\033[36m")

    @property
    def bright_cyan(self) -> str:
        return self._c("\033[96m")

    @property
    def green(self) -> str:
        return self._c("\033[32m")

    @property
    def bright_green(self) -> str:
        return self._c("\033[92m")

    @property
    def yellow(self) -> str:
        return self._c("\033[33m")

    @property
    def bright_yellow(self) -> str:
        return self._c("\033[93m")

    @property
    def red(self) -> str:
        return self._c("\033[31m")

    @property
    def bright_red(self) -> str:
        return self._c("\033[91m")

    @property
    def magenta(self) -> str:
        return self._c("\033[35m")

    @property
    def bright_magenta(self) -> str:
        return self._c("\033[95m")

    @property
    def blue(self) -> str:
        return self._c("\033[34m")

    def style(self, text: str, *codes: str) -> str:
        if not self.enabled or not codes:
            return text
        return f"{''.join(codes)}{text}{self.reset}"


def visible_len(text: str) -> int:
    return len(ANSI_RE.sub("", text))


def format_bytes(num_bytes: int) -> str:
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{int(num_bytes)} B"


def format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def render_banner(theme: Theme, version: str = "2.0") -> str:
    title = f"Local Storage Sharing MCP  v{version}"
    subtitle = "Universal Streamable-HTTP MCP Server (ChatGPT / Claude / Gemini)"
    width = max(len(title), len(subtitle)) + 6
    top = f"╭{'─' * width}╮"
    mid1 = f"│  {theme.style(title.ljust(width - 4), theme.bold, theme.bright_cyan)}  │"
    mid2 = f"│  {theme.style(subtitle.ljust(width - 4), theme.dim)}  │"
    bot = f"╰{'─' * width}╯"
    return "\n".join([
        theme.style(top, theme.cyan),
        mid1,
        mid2,
        theme.style(bot, theme.cyan),
    ])


def step_ok(theme: Theme, label: str, detail: str = "") -> str:
    icon = theme.style("✓", theme.bold, theme.bright_green)
    suffix = f" {theme.style('— ' + detail, theme.dim)}" if detail else ""
    return f"  {icon} {label}{suffix}"


def step_warn(theme: Theme, label: str, detail: str = "") -> str:
    icon = theme.style("▲", theme.bold, theme.bright_yellow)
    suffix = f" {theme.style('— ' + detail, theme.dim)}" if detail else ""
    return f"  {icon} {label}{suffix}"


def step_fail(theme: Theme, label: str, detail: str = "") -> str:
    icon = theme.style("✗", theme.bold, theme.bright_red)
    suffix = f" {theme.style('— ' + detail, theme.dim)}" if detail else ""
    return f"  {icon} {label}{suffix}"


def step_info(theme: Theme, text: str) -> str:
    icon = theme.style("•", theme.cyan)
    return f"  {icon} {text}"


def render_dashboard(theme: Theme, info: dict) -> str:
    url = info.get("url", "-")
    local_url = info.get("local_url", "-")
    folder = str(info.get("folder") or "-")
    mounts = info.get("mounts") or []
    tunnel_label = info.get("tunnel_label", "-")
    tunnel_alive = bool(info.get("tunnel_alive", False))
    writable = bool(info.get("writable", False))
    paused = bool(info.get("paused", False))
    block_secrets = bool(info.get("block_secrets", True))
    respect_gitignore = bool(info.get("respect_gitignore", True))
    is_git = bool(info.get("is_git", False))
    bridge_enabled = bool(info.get("bridge_enabled", True))
    bridge_count = int(info.get("bridge_count", 0))
    attached_chat = info.get("attached_chat")
    quiet = bool(info.get("quiet", False))
    autostop_minutes = int(info.get("autostop_minutes", 0))

    if tunnel_alive:
        tunnel_badge = theme.style("● CONNECTED", theme.bold, theme.bright_green)
    else:
        tunnel_badge = theme.style("● STOPPED", theme.bold, theme.bright_red)

    if paused:
        mode_badge = theme.style("⏸ PAUSED (همه درخواست‌های اینترنتی مسدود)", theme.bold, theme.bright_magenta)
    elif any(getattr(m, "mode", "ro") == "rw" for m in mounts) or writable:
        mode_badge = theme.style("✎ READ-WRITE (نوشتن فعال)", theme.bold, theme.bright_yellow)
    else:
        mode_badge = theme.style("🔒 READ-ONLY (فقط‌خواندنی امن)", theme.bold, theme.bright_green)

    shield_badge = theme.style("ON", theme.bright_green) if block_secrets else theme.style("OFF", theme.bright_red)
    ignore_badge = theme.style("ON", theme.bright_green) if respect_gitignore else theme.style("OFF", theme.yellow)
    bridge_badge = (
        theme.style(f"ON ({bridge_count} msgs | RAM)", theme.bright_cyan)
        if bridge_enabled
        else theme.style("OFF", theme.dim)
    )
    chat_badge = (
        theme.style(Path(str(attached_chat)).name, theme.bright_green)
        if attached_chat
        else theme.style("Not attached", theme.dim)
    )
    quiet_badge = f"  |  Quiet: {theme.style('ON', theme.yellow)}" if quiet else ""
    auto_badge = f"  |  Autostop: {theme.style(f'{autostop_minutes}m', theme.cyan)}" if autostop_minutes > 0 else ""
    git_badge = theme.style("Git Repo", theme.cyan) if is_git else theme.style("No Git", theme.dim)

    sep = theme.style("─" * 72, theme.dim)
    lines = [
        "",
        sep,
        f"  {theme.style('Remote URL:', theme.bold)}   {theme.style(url, theme.bold, theme.bright_cyan)}  {theme.style('(سایت)', theme.dim)}",
        f"  {theme.style('Local URL:', theme.bold)}    {theme.style(local_url, theme.bright_green)}  {theme.style('(فقط ایجنت محلی)', theme.dim)}",
        f"  {theme.style('Tunnel:', theme.bold)}       {tunnel_badge}  {theme.style('(' + tunnel_label + ')', theme.dim)}",
    ]

    if len(mounts) <= 1:
        lines.append(
            f"  {theme.style('Folder:', theme.bold)}       {folder}  {theme.style('[', theme.dim)}{git_badge}{theme.style(']', theme.dim)}"
        )
    else:
        lines.append(f"  {theme.style('Mounts:', theme.bold)}       {len(mounts)} active mounts (multi-mount mode):")
        for idx, m in enumerate(mounts, 1):
            k_tag = "DIR " if m.kind == "dir" else "FILE"
            m_badge = theme.style("RW", theme.bright_yellow) if m.mode == "rw" else theme.style("RO", theme.bright_green)
            lines.append(f"    {theme.style(f'[{idx}]', theme.dim)} {theme.style(m.alias, theme.cyan)}  [{k_tag} {m_badge}]  {m.path}")

    lines.extend([
        f"  {theme.style('Mode:', theme.bold)}         {mode_badge}",
        f"  {theme.style('Agent Chat:', theme.bold)}   {chat_badge}  |  {theme.style('Bridge:', theme.bold)} {bridge_badge}",
        f"  {theme.style('Protections:', theme.bold)}  Secret Shield: {shield_badge}  |  .gitignore: {ignore_badge}{quiet_badge}{auto_badge}",
        sep,
        f"  {theme.style('Quick:', theme.dim)}  help | bridge [full] | chat <path> | mount | allow | rw/ro | quiet on/off | exit",
        "",
    ])
    return "\n".join(lines)


def render_mounts(theme: Theme, mounts: list) -> str:
    sep = theme.style("─" * 70, theme.dim)
    lines = ["", sep, f"  {theme.style('Active Mounts (Folders & Single Files)', theme.bold, theme.bright_cyan)}"]
    if not mounts:
        lines.append(f"  {theme.style('(هیچ پوشه یا فایلی متصل نیست)', theme.dim)}")
    else:
        lines.append(f"  {theme.style('#   ALIAS               TYPE   MODE   PATH', theme.dim)}")
        for idx, m in enumerate(mounts, 1):
            k_str = ("DIR" if m.kind == "dir" else "FILE").ljust(5)
            m_str = theme.style("RW  ", theme.bright_yellow) if m.mode == "rw" else theme.style("RO  ", theme.bright_green)
            lines.append(f"  {str(idx).ljust(3)} {theme.style(m.alias[:18].ljust(18), theme.cyan)}  {k_str}  {m_str}   {m.path}")
    lines.extend([sep, ""])
    return "\n".join(lines)


def render_bridge(theme: Theme, bridge_info: dict, recent_msgs: list[dict], full: bool = False) -> str:
    sep = theme.style("─" * 72, theme.dim)
    enabled = bridge_info.get("enabled", True)
    badge = theme.style("ON", theme.bright_green) if enabled else theme.style("OFF", theme.red)
    attached = bridge_info.get("attached_chat") or "(none — auto-set by local agent or 'chat <path>')"
    lines = [
        "",
        sep,
        f"  {theme.style('Two-Way AI Agent Bridge', theme.bold, theme.bright_cyan)}  [{badge}]  {theme.style('RAM-only (zero files)', theme.dim)}",
        f"  Attached Chat: {attached}",
        f"  Messages:      {bridge_info.get('count', 0)}",
    ]
    if recent_msgs:
        display_msgs = recent_msgs if full else recent_msgs[-5:]
        lines.append(f"  {theme.style('Messages:' if full else 'Latest Messages:', theme.bold)}")
        for m in display_msgs:
            mid = m.get("id", "?")
            sender = m.get("sender", "?")
            topic = m.get("topic", "review")
            verdict = m.get("verdict")
            ts = m.get("timestamp", "")
            verdict_str = f" | {theme.style(verdict.upper(), theme.bright_magenta)}" if verdict else ""
            git_note = theme.style(" [+git diff]", theme.dim) if m.get("git_context") else ""
            lines.append(f"    {theme.style(f'#{mid}', theme.cyan)} [{sender} | {topic}{verdict_str}] {theme.style(ts, theme.dim)}{git_note}")
            msg_text = str(m.get("message", ""))
            if full:
                for msg_line in msg_text.splitlines():
                    lines.append(f"       {msg_line}")
            else:
                preview = msg_text.replace("\n", " ").strip()[:100]
                lines.append(f"       {preview}")
    else:
        lines.append(f"  {theme.style('(هنوز پیامی بین ایجنت محلی و سایت ردوبدل نشده است)', theme.dim)}")
    lines.extend([sep, ""])
    return "\n".join(lines)


def render_local_config(theme: Theme, port: int = 8765) -> str:
    local_url = f"http://127.0.0.1:{port}/local"
    snippet = (
        '{\n'
        '  "mcpServers": {\n'
        '    "lss-reviewer-bridge": {\n'
        f'      "url": "{local_url}"\n'
        '    }\n'
        '  }\n'
        '}'
    )
    sep = theme.style("─" * 72, theme.dim)
    return "\n".join([
        "",
        sep,
        f"  {theme.style('Local Agent MCP Config (localhost-only, zero background usage)', theme.bold, theme.bright_cyan)}",
        f"  Local Endpoint: {theme.style(local_url, theme.bright_green)}",
        "",
        snippet,
        "",
        f"  {theme.style('این بلوک را یک‌بار در تنظیمات MCP ایجنت محلی (Antigravity / Claude Code / Cursor) قرار دهید.', theme.dim)}",
        sep,
        "",
    ])


def render_profiles(theme: Theme, profiles: dict) -> str:
    sep = theme.style("─" * 70, theme.dim)
    lines = ["", sep, f"  {theme.style('Saved Workspace Profiles', theme.bold, theme.bright_cyan)}"]
    if not profiles:
        lines.append(f"  {theme.style('(پروفایلی ذخیره نشده است — مثال: profile save work)', theme.dim)}")
    else:
        for name, pdata in sorted(profiles.items()):
            mounts = pdata.get("mounts") or []
            lines.append(f"  {theme.style(name.ljust(18), theme.cyan)} ({len(mounts)} mounts)")
            for m in mounts[:4]:
                lines.append(f"    - {m.get('alias', '?')} [{str(m.get('mode', 'ro')).upper()}] -> {m.get('path', '?')}")
    lines.extend([sep, ""])
    return "\n".join(lines)


def render_help(theme: Theme) -> str:
    sep = theme.style("─" * 70, theme.dim)
    sections = [
        ("پوشه‌ها و دسترسی تکی فایل (Multi-Mount & Permissions)", [
            ("mount <path> [as X] [rw|ro]", "اضافه‌کردن پوشه یا فایل جدید هم‌زمان با بقیه"),
            ("allow <file> [ro|rw]", "دسترسی تکی به یک فایل خاص (پیش‌فرض ro یا rw)"),
            ("mounts", "نمایش لیست کامل پوشه‌ها و فایل‌های متصل"),
            ("chmod <alias|n> ro|rw", "تغییر مجوز فقط یک mount خاص"),
            ("unmount <alias|n>", "جدا کردن یک پوشه یا فایل از سرور"),
            ("dir <path|n>", "تغییر پوشه اصلی با مسیر یا شماره از لیست recent"),
            ("recent", "نمایش ۱۰ پوشه اخیر برای جابه‌جایی سریع"),
            ("rw [alias|all] / ro [alias]", "تغییر حالت به Read-Write یا Read-Only"),
        ]),
        ("پل ارتباطی دوطرفه ایجنت‌ها (Two-Way AI Bridge — RAM-only)", [
            ("bridge [full]", "نمایش وضعیت و پیام‌های ردوبدل‌شده (full = متن کامل)"),
            ("bridge on|off", "فعال/غیرفعال کردن پل ارتباطی"),
            ("bridge send <msg>", "ارسال پیام از طرف شما به پل (برای مطالعه سایت)"),
            ("bridge export [path]", "ذخیره خروجی مکالمات پل در یک فایل Markdown (اختیاری)"),
            ("bridge clear", "پاک‌کردن پیام‌های پل از حافظه رم"),
            ("chat [<path>|off]", "معرفی/حذف فایل چت فعلی ایجنت محلی برای مطالعه سایت"),
            ("local-config", "نمایش کانفیگ آماده اتصال ایجنت محلی به /local"),
        ]),
        ("امنیت، پروفایل و مانیتورینگ (Security, Profiles & Monitoring)", [
            ("pause / resume", "توقف موقت (503) یا ازسرگیری دسترسی هوش مصنوعی"),
            ("secrets on|off", "محافظ فایل‌های حساس (.env، کلیدهای SSH، ...)"),
            ("ignore on|off", "فیلتر خودکار فایل‌های .gitignore"),
            ("profile list|save|load|del", "ذخیره و بازیابی ترکیب mountها و مجوزها"),
            ("autostop <min|off>", "خاموش‌شدن خودکار سرور پس از N دقیقه بی‌کاری"),
            ("quiet [on|off]", "خاموش/روشن کردن نمایش زنده درخواست‌ها در ترمینال"),
            ("stats / logs [n]", "آمار لحظه‌ای ابزارها و لاگ درخواست‌های اخیر"),
            ("history / undo", "تاریخچه تغییرات فایل و بازگردانی آخرین تغییر"),
        ]),
        ("تانل و ابزارهای کمکی (Tunnel & Utility)", [
            ("reconnect", "اتصال مجدد تانل در صورت قطع شدن"),
            ("status / clear", "نمایش داشبورد وضعیت یا پاک‌کردن صفحه"),
            ("url / copy / test", "نمایش لینک، کپی در کلیپ‌بورد و تست دسترسی اینترنتی"),
            ("help / ?", "نمایش همین راهنما"),
            ("exit / quit / q", "خروج کامل و بستن سرور و تانل بدون فرایند پس‌زمینه"),
        ]),
    ]
    out = ["", sep, f"  {theme.style('CLI Commands (v3.0)', theme.bold, theme.bright_cyan)}"]
    for header, rows in sections:
        out.append("")
        out.append(f"  {theme.style(header, theme.bold, theme.yellow)}")
        for cmd, desc in rows:
            out.append(f"    {theme.style(cmd.ljust(28), theme.bright_cyan)} {desc}")
    out.extend([sep, ""])
    return "\n".join(out)


def render_stats(theme: Theme, metrics: dict) -> str:
    sep = theme.style("─" * 68, theme.dim)
    uptime = format_duration(metrics.get("uptime_seconds", 0))
    total = metrics.get("total_requests", 0)
    errors = metrics.get("error_count", 0)
    bytes_sent = format_bytes(metrics.get("bytes_sent", 0))
    last_origin = metrics.get("last_origin") or "-"
    tool_counts = metrics.get("tool_counts") or {}

    err_str = theme.style(str(errors), theme.bright_red if errors else theme.bright_green)
    lines = [
        "",
        sep,
        f"  {theme.style('Live Traffic & Tool Statistics', theme.bold, theme.bright_cyan)}",
        f"  Uptime:        {uptime}    |  Requests: {total}    |  Errors: {err_str}",
        f"  Data Served:   {bytes_sent}    |  Last Origin: {last_origin}",
    ]
    if tool_counts:
        lines.append(f"  {theme.style('Top Tool Calls:', theme.bold)}")
        for name, count in sorted(tool_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]:
            bar = theme.style("█" * min(count, 20), theme.cyan)
            lines.append(f"    {name.ljust(24)} {str(count).rjust(4)}  {bar}")
    else:
        lines.append(f"  {theme.style('هنوز هیچ ابزاری توسط کلاینت صدا زده نشده است.', theme.dim)}")
    lines.extend([sep, ""])
    return "\n".join(lines)


def render_logs(theme: Theme, entries: list[dict], limit: int = 20) -> str:
    sep = theme.style("─" * 68, theme.dim)
    recent = entries[-max(1, limit):]
    lines = ["", sep, f"  {theme.style(f'Recent Audit Log (last {len(recent)})', theme.bold, theme.bright_cyan)}"]
    if not recent:
        lines.append(f"  {theme.style('(هنوز درخواستی ثبت نشده است)', theme.dim)}")
    else:
        lines.append(f"  {theme.style('TIME      METHOD   ACTION                       STATUS   LATENCY', theme.dim)}")
        for e in recent:
            ts = e.get("time", "--:--:--")
            method = str(e.get("method", "?"))[:7].ljust(7)
            action = str(e.get("action", "?"))[:28].ljust(28)
            status = e.get("status", "?")
            ms = e.get("duration_ms", 0)
            if isinstance(status, int) and status >= 400:
                st_str = theme.style(str(status).ljust(6), theme.bright_red)
            elif status == 202:
                st_str = theme.style(str(status).ljust(6), theme.cyan)
            else:
                st_str = theme.style(str(status).ljust(6), theme.bright_green)
            lines.append(f"  {theme.style(ts, theme.dim)}  {method}  {action}  {st_str}  {ms}ms")
    lines.extend([sep, ""])
    return "\n".join(lines)


def render_history(theme: Theme, records: list[dict]) -> str:
    sep = theme.style("─" * 68, theme.dim)
    lines = ["", sep, f"  {theme.style('AI File Change History (newest last)', theme.bold, theme.bright_cyan)}"]
    if not records:
        lines.append(f"  {theme.style('(هیچ تغییری توسط هوش مصنوعی ثبت نشده است)', theme.dim)}")
    else:
        for idx, rec in enumerate(records, 1):
            ts = rec.get("timestamp", "--:--:--")
            op = str(rec.get("op", "?")).upper().ljust(6)
            path = rec.get("rel_path", "?")
            dst = rec.get("dst_rel_path")
            arrow = f" -> {dst}" if dst else ""
            lines.append(f"  {theme.style(f'#{idx}', theme.dim)}  {ts}  {theme.style(op, theme.yellow)}  {path}{arrow}")
        lines.append(f"\n  {theme.style('برای برگرداندن آخرین تغییر دستور undo را بزنید.', theme.dim)}")
    lines.extend([sep, ""])
    return "\n".join(lines)


def render_recent_folders(theme: Theme, folders: list[str], current: Path | None) -> str:
    sep = theme.style("─" * 68, theme.dim)
    cur_str = str(current.resolve()) if current else ""
    lines = ["", sep, f"  {theme.style('Recent Shared Folders', theme.bold, theme.bright_cyan)}"]
    if not folders:
        lines.append(f"  {theme.style('(لیست پوشه‌های اخیر خالی است)', theme.dim)}")
    else:
        for idx, folder in enumerate(folders, 1):
            mark = theme.style(" (active)", theme.bright_green) if folder == cur_str else ""
            lines.append(f"  {theme.style(f'[{idx}]', theme.cyan)} {folder}{mark}")
        lines.append(f"\n  {theme.style('مثال: dir 1  برای سوییچ سریع به پوشه شماره ۱', theme.dim)}")
    lines.extend([sep, ""])
    return "\n".join(lines)


def build_prompt(theme: Theme, writable: bool, paused: bool, for_readline: bool = True) -> str:
    def wrap(code: str) -> str:
        if not code:
            return ""
        return f"\001{code}\002" if for_readline else code

    if not theme.enabled:
        tag = "[PAUSED]" if paused else ("[RW]" if writable else "[RO]")
        return f"lss-mcp {tag} > "

    if paused:
        badge = f"{wrap(theme.bold)}{wrap(theme.bright_magenta)}[PAUSED]{wrap(theme.reset)}"
    elif writable:
        badge = f"{wrap(theme.bold)}{wrap(theme.bright_yellow)}[RW]{wrap(theme.reset)}"
    else:
        badge = f"{wrap(theme.bold)}{wrap(theme.bright_green)}[RO]{wrap(theme.reset)}"

    name = f"{wrap(theme.bold)}{wrap(theme.cyan)}lss-mcp{wrap(theme.reset)}"
    arrow = f"{wrap(theme.cyan)}❯{wrap(theme.reset)}"
    return f"{name} {badge} {arrow} "


class ConsoleManager:
    """Thread-safe live logger that avoids clobbering the active CLI prompt."""

    def __init__(self, theme: Theme):
        self.theme = theme
        self._lock = threading.Lock()
        self.prompt_active = False
        self.quiet = False
        self.current_prompt_fn = lambda: "lss-mcp> "

    def print_block(self, text: str) -> None:
        with self._lock:
            print(text, flush=True)

    def log_event(
        self,
        method: str,
        action: str,
        status: int | str,
        duration_ms: int | None = None,
        note: str = "",
    ) -> None:
        is_error = isinstance(status, int) and status >= 400
        if self.quiet and not is_error:
            return

        ts = datetime.now().strftime("%H:%M:%S")
        if isinstance(status, int) and status >= 500:
            st = self.theme.style(str(status), self.theme.bold, self.theme.bright_red)
        elif isinstance(status, int) and status >= 400:
            st = self.theme.style(str(status), self.theme.bright_yellow)
        elif status == 202:
            st = self.theme.style(str(status), self.theme.cyan)
        else:
            st = self.theme.style(str(status), self.theme.bright_green)

        ms_part = self.theme.style(f" {duration_ms}ms", self.theme.dim) if duration_ms is not None else ""
        note_part = f" {self.theme.style(note, self.theme.dim)}" if note else ""
        line = (
            f"{self.theme.style(ts, self.theme.dim)} "
            f"{self.theme.style(method.ljust(4), self.theme.cyan)} "
            f"{action} -> {st}{ms_part}{note_part}"
        )

        with self._lock:
            if self.prompt_active and sys.stdout.isatty():
                buf = ""
                if readline is not None:
                    try:
                        buf = readline.get_line_buffer()
                    except Exception:
                        buf = ""
                sys.stdout.write(f"\r\033[K{line}\n")
                prompt_text = self.current_prompt_fn()
                sys.stdout.write(f"{prompt_text}{buf}")
                sys.stdout.flush()
            else:
                print(line, flush=True)


def setup_readline(commands: list[str], history_file: Path) -> None:
    if readline is None or not sys.stdin.isatty():
        return

    try:
        if history_file.exists():
            readline.read_history_file(str(history_file))
    except OSError:
        pass
    readline.set_history_length(200)

    def completer(text: str, state_idx: int):
        buf = readline.get_line_buffer()
        stripped = buf.lstrip()

        if any(stripped.startswith(p) for p in ("dir ", "mount ", "allow ", "chat ")):
            cmd_prefix, _, partial = stripped.partition(" ")
            expanded = os.path.expanduser(partial)
            parent = os.path.dirname(expanded) or "."
            prefix = os.path.basename(expanded)
            raw_parent = os.path.dirname(partial)
            try:
                candidates = []
                for entry in os.scandir(parent):
                    if entry.name.startswith(prefix):
                        if cmd_prefix == "dir" and not entry.is_dir():
                            continue
                        joined = os.path.join(raw_parent, entry.name) if raw_parent else entry.name
                        candidates.append(joined + ("/" if entry.is_dir() else ""))
                candidates.sort()
                return candidates[state_idx] if state_idx < len(candidates) else None
            except OSError:
                return None

        if any(stripped.startswith(p) for p in ("secrets ", "ignore ", "quiet ")):
            opts = [o for o in ("on", "off") if o.startswith(text)]
            return opts[state_idx] if state_idx < len(opts) else None

        if stripped.startswith("bridge "):
            opts = [o for o in ("full", "on", "off", "send", "export", "clear") if o.startswith(text)]
            return opts[state_idx] if state_idx < len(opts) else None

        if stripped.startswith("profile "):
            opts = [o for o in ("list", "save", "load", "delete") if o.startswith(text)]
            return opts[state_idx] if state_idx < len(opts) else None

        if " " not in stripped:
            opts = [c for c in commands if c.startswith(text)]
            return opts[state_idx] if state_idx < len(opts) else None

        return None

    readline.set_completer_delims(" \t\n")
    readline.set_completer(completer)
    readline.parse_and_bind("tab: complete")


def save_readline_history(history_file: Path) -> None:
    if readline is None or not sys.stdin.isatty():
        return
    try:
        readline.write_history_file(str(history_file))
    except OSError:
        pass


def copy_to_clipboard(text: str) -> tuple[bool, str]:
    candidates = [
        (["wl-copy"], "wl-copy"),
        (["xclip", "-selection", "clipboard"], "xclip"),
        (["xsel", "--clipboard", "--input"], "xsel"),
    ]
    for cmd, name in candidates:
        if shutil.which(cmd[0]):
            try:
                res = subprocess.run(
                    cmd,
                    input=text,
                    text=True,
                    capture_output=True,
                    timeout=3,
                )
                if res.returncode == 0:
                    return True, name
            except Exception:
                pass
    return False, "ابزار کلیپ‌بورد (wl-copy / xclip / xsel) روی سیستم نصب نیست."
