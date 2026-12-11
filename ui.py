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


def _term_width(default: int = 76, min_w: int = 60, max_w: int = 92) -> int:
    try:
        cols = shutil.get_terminal_size((default + 2, 24)).columns
    except Exception:
        cols = default + 2
    return max(min_w, min(cols - 2, max_w))


def _clip(text: str, max_len: int) -> str:
    if max_len <= 1 or len(text) <= max_len:
        return text
    return text[: max_len - 1] + "…"


def _box_line(inner: str, width: int, theme: Theme) -> str:
    vlen = visible_len(inner)
    pad = max(0, width - 2 - vlen)
    border_l = theme.style("│", theme.dim)
    border_r = theme.style("│", theme.dim)
    return f"{border_l} {inner}{' ' * pad} {border_r}"


def _box_top(title: str, right_badge: str, width: int, theme: Theme) -> str:
    title_str = f" {title} " if title else ""
    badge_str = f" {right_badge} " if right_badge else ""
    used = visible_len(title_str) + visible_len(badge_str) + 2
    dashes = max(2, width - used)
    left_d = theme.style("╭─", theme.dim)
    mid_d = theme.style("─" * dashes, theme.dim)
    right_d = theme.style("─╮", theme.dim)
    return f"{left_d}{title_str}{mid_d}{badge_str}{right_d}"


def _box_bottom(footer: str, width: int, theme: Theme) -> str:
    if not footer:
        return theme.style(f"╰{'─' * width}╯", theme.dim)
    foot_str = f" {_clip(footer, max(10, width - 6))} "
    dashes = max(2, width - len(foot_str) - 1)
    return (
        theme.style("╰─", theme.dim)
        + theme.style(foot_str, theme.dim)
        + theme.style(f"{'─' * dashes}╯", theme.dim)
    )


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
    w = _term_width(default=74, min_w=56, max_w=88)
    title = theme.style(f"Local Storage Sharing MCP  v{version}", theme.bold, theme.bright_cyan)
    subtitle = theme.style("Streamable-HTTP MCP Server · ChatGPT / Claude / Gemini / Local Agent", theme.dim)
    if visible_len(subtitle) > w - 4:
        subtitle = theme.style("Streamable-HTTP MCP Server (Web AI + Local Agent)", theme.dim)
    return "\n".join([
        _box_top("", "", w, theme),
        _box_line(title, w, theme),
        _box_line(subtitle, w, theme),
        _box_bottom("", w, theme),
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
    url = str(info.get("url", "-"))
    local_url = str(info.get("local_url", "-"))
    folder = str(info.get("folder") or "-")
    mounts = info.get("mounts") or []
    tunnel_label = str(info.get("tunnel_label", "-"))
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

    w = _term_width(default=76, min_w=62, max_w=92)
    val_cap = max(24, w - 18)

    if tunnel_alive:
        tunnel_pill = theme.style("● CONNECTED", theme.bold, theme.bright_green)
    else:
        tunnel_pill = theme.style("● OFFLINE", theme.bold, theme.bright_red)

    if paused:
        mode_badge = theme.style("PAUSED (HTTP 503)", theme.bold, theme.bright_magenta)
    elif any(getattr(m, "mode", "ro") == "rw" for m in mounts) or writable:
        mode_badge = theme.style("READ-WRITE (RW)", theme.bold, theme.bright_yellow)
    else:
        mode_badge = theme.style("READ-ONLY (RO)", theme.bold, theme.bright_green)

    shield_badge = theme.style("ON", theme.bright_green) if block_secrets else theme.style("OFF", theme.bright_red)
    ignore_badge = theme.style("ON", theme.bright_green) if respect_gitignore else theme.style("OFF", theme.yellow)
    bridge_badge = (
        theme.style(f"ON ({bridge_count} msgs · RAM)", theme.bright_cyan)
        if bridge_enabled
        else theme.style("OFF", theme.dim)
    )
    chat_badge = (
        theme.style(_clip(Path(str(attached_chat)).name, 22), theme.bright_green)
        if attached_chat
        else theme.style("none", theme.dim)
    )
    extras: list[str] = []
    if quiet:
        extras.append(f"Quiet: {theme.style('ON', theme.yellow)}")
    if autostop_minutes > 0:
        extras.append(f"Autostop: {theme.style(f'{autostop_minutes}m', theme.cyan)}")
    extra_str = ("  ·  " + "  ·  ".join(extras)) if extras else ""
    git_badge = theme.style("Git", theme.cyan) if is_git else theme.style("No Git", theme.dim)

    def row(label: str, value: str) -> str:
        lbl = theme.style(label.ljust(12), theme.dim)
        return _box_line(f"{lbl}  {value}", w, theme)

    # Show full Remote URL without clipping if it fits, otherwise let it be clean on its own line below
    lines = [
        "",
        _box_top(theme.style("lss-mcp", theme.bold, theme.bright_cyan), tunnel_pill, w, theme),
        row("Remote URL", theme.style(_clip(url, val_cap), theme.bold, theme.bright_cyan)),
        row("Local URL", theme.style(f"{local_url}  (local agent)", theme.bright_green)),
        row("Tunnel", theme.style(_clip(tunnel_label, val_cap), theme.dim)),
    ]

    if len(mounts) <= 1:
        if mounts:
            excl_n = len(getattr(mounts[0], "excluded", []) or [])
            mount_count_str = f"1 active  ·  {excl_n} unmounted" if excl_n else "1 active"
        else:
            mount_count_str = "none — run: mount <path>"
        lines.append(row("Mounts", theme.style(mount_count_str, theme.cyan if mounts else theme.dim)))
        if mounts:
            f_clip = _clip(folder, max(16, val_cap - 10))
            lines.append(row("Workspace", f"{f_clip}  [{git_badge}]"))
    else:
        lines.append(row("Mounts", theme.style(f"{len(mounts)} active (multi-mount)", theme.cyan)))
        for idx, m in enumerate(mounts, 1):
            k_tag = "DIR" if m.kind == "dir" else "FILE"
            m_badge = theme.style("RW", theme.bright_yellow) if m.mode == "rw" else theme.style("RO", theme.bright_green)
            excl_n = len(getattr(m, "excluded", []) or [])
            excl_tag = f"  ({excl_n} excluded)" if excl_n else ""
            p_str = _clip(str(m.path), max(10, w - 34 - len(excl_tag)))
            lines.append(_box_line(f"  {theme.style(f'[{idx}]', theme.dim)} {theme.style(_clip(m.alias, 14), theme.cyan)} [{k_tag} {m_badge}] {p_str}{theme.style(excl_tag, theme.dim)}", w, theme))

    lines.extend([
        row("Mode", f"{mode_badge}  ·  Shield: {shield_badge}  ·  .gitignore: {ignore_badge}"),
        row("Bridge", f"{bridge_badge}  ·  Chat: {chat_badge}{extra_str}"),
        _box_bottom("help · bridge · mount · allow · rw/ro · reconnect · test · exit", w, theme),
        "",
    ])
    if len(url) > val_cap:
        lines.insert(3, f"  {theme.style('Full URL:', theme.dim)} {theme.style(url, theme.bright_cyan)}")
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
            excluded = getattr(m, "excluded", []) or []
            for ex in excluded[:8]:
                lines.append(f"        {theme.style('└─ unmounted:', theme.dim)} {ex}")
            if len(excluded) > 8:
                lines.append(f"        {theme.style(f'└─ ... ({len(excluded)} total unmounted paths)', theme.dim)}")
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
            ("unmount <alias|n|path> [subpath]", "جدا کردن کل mount یا unmount یک پوشه/فایل داخل آن"),
            ("include <alias|n|path> <subpath>", "برگرداندن دسترسی به زیرمسیری که unmount شده بود"),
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
            ("exit / quit / q", "خروج کامل، جداکردن خودکار همه mountها و بستن سرور و تانل بدون فرایند پس‌زمینه"),
        ]),
    ]
    out = ["", sep, f"  {theme.style('CLI Commands (v3.11)', theme.bold, theme.bright_cyan)}"]
    for header, rows in sections:
        out.append("")
        out.append(f"  {theme.style(header, theme.bold, theme.yellow)}")
        for cmd, desc in rows:
            out.append(f"    {theme.style(cmd.ljust(28), theme.bright_cyan)} {desc}")
    tip_mount_esc = theme.style("mount /x/my\\ folder", theme.bright_cyan)
    tip_unmount_esc = theme.style("unmount project sub\\ folder", theme.bright_cyan)
    or_word = theme.style("or", theme.dim)
    out.append("")
    out.append(f"  {theme.style('Tip:', theme.bold)} {theme.style('paths with spaces work — quote them or escape the space:', theme.dim)}")
    out.append(f"    {theme.style('mount \"/x/my folder\"', theme.bright_cyan)}  {or_word}  {tip_mount_esc}")
    out.append(f"    {theme.style('unmount project \"sub folder\"', theme.bright_cyan)}  {or_word}  {tip_unmount_esc}")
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


def build_prompt(
    theme: Theme,
    writable: bool,
    paused: bool,
    for_readline: bool = True,
    mount_count: int = 0,
) -> str:
    def wrap(code: str) -> str:
        if not code:
            return ""
        return f"\001{code}\002" if for_readline else code

    mount_tag = ""
    if mount_count > 0:
        mount_label = f"{mount_count} mount" if mount_count == 1 else f"{mount_count} mounts"
        mount_tag = f"[{mount_label}]"

    if not theme.enabled:
        tag = "[PAUSED]" if paused else ("[RW]" if writable else "[RO]")
        mounts_part = f" {mount_tag}" if mount_tag else ""
        return f"lss-mcp {tag}{mounts_part} > "

    if paused:
        badge = f"{wrap(theme.bold)}{wrap(theme.bright_magenta)}[PAUSED]{wrap(theme.reset)}"
    elif writable:
        badge = f"{wrap(theme.bold)}{wrap(theme.bright_yellow)}[RW]{wrap(theme.reset)}"
    else:
        badge = f"{wrap(theme.bold)}{wrap(theme.bright_green)}[RO]{wrap(theme.reset)}"

    name = f"{wrap(theme.bold)}{wrap(theme.cyan)}lss-mcp{wrap(theme.reset)}"
    arrow = f"{wrap(theme.cyan)}❯{wrap(theme.reset)}"
    mounts_part = f"{wrap(theme.dim)}{mount_tag}{wrap(theme.reset)} " if mount_tag else ""
    return f"{name} {badge} {mounts_part}{arrow} "


class ConsoleManager:
    """Thread-safe live logger that avoids clobbering the active CLI prompt."""

    def __init__(self, theme: Theme):
        self.theme = theme
        self._lock = threading.Lock()
        self.prompt_active = False
        self.quiet = False
        self.current_prompt_fn = lambda: "lss-mcp> "
        self.current_prompt_display_fn = None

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
                prompt_fn = self.current_prompt_display_fn or self.current_prompt_fn
                prompt_text = prompt_fn()
                sys.stdout.write(f"{prompt_text}{buf}")
                sys.stdout.flush()
            else:
                print(line, flush=True)


def _escape_completion(text: str) -> str:
    """Escape backslashes/spaces so readline inserts a shell-safe single word."""
    return text.replace("\\", "\\\\").replace(" ", "\\ ")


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
            partial = partial.replace("\\ ", " ").replace("\\\\", "\\")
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
                        candidates.append(_escape_completion(joined) + ("/" if entry.is_dir() else ""))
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
