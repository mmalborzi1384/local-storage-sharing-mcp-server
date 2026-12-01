# Local Storage Sharing MCP Server v3.0

سرور MCP امن، سریع و همه‌کاره برای اشتراک‌گذاری **چند پوشه و فایل هم‌زمان** با هوش مصنوعی‌های آنلاین (**ChatGPT**، **Claude**، **Gemini** و هر کلاینت سازگار با **Streamable HTTP**).

---

## ویژگی‌های کلیدی (v3.0)

- **دسترسی هم‌زمان به چند پوشه و فایل تکی (`Multi-Mount` + `ro`/`rw` مجزا):**
  - می‌توانید هم‌زمان مثلاً پوشه پروژه را با دسترسی `ro`، پوشه لاگ‌های چت را با دسترسی `ro` و یک فایل خاص را با دسترسی `rw` یا `ro` به اشتراک بگذارید (`mount`، `allow`، `chmod`، `unmount` یا `--ro-file` / `--rw-file`).
- **پل ارتباطی استاندارد بین ایجنت‌ها (`Agent Bridge` — `bridge_read` و `bridge_post`):**
  - حتی وقتی کل پروژه روی **Read-Only** است، هوش مصنوعی سایت می‌تواند کدها و چت ایجنت شما را بخواند و پیام بررسی/بازبینی خود را در صندوق استاندارد `bridge/bridge.md` (و `messages.jsonl`) ثبت کند تا ایجنت کدنویسی محلی شما آن را بخواند و پاسخ دهد.
- **خواندن هوشمند تاریخچه چت (`read_chat_log`):**
  - فایل‌های `.jsonl` (مثل Antigravity، Claude Code، OpenAI) و `.json`/`.md` را به مکالمه تمیز `USER` / `ASSISTANT` تبدیل می‌کند تا هوش مصنوعی سایت با حجم عظیم متادیتا گیج نشود.
- **پروفایل‌های آماده (`profile save|load|list|delete` و `--profile`):**
  - ترکیب پوشه‌ها، فایل‌های تکی و مجوزهای `ro`/`rw` را یک‌بار ذخیره کنید و با یک دستور بالا بیاورید.
- **خاموشی خودکار در زمان بی‌کاری (`autostop <minutes|off>`):**
  - اگر ترمینال یادتان رفت بسته شود، پس از N دقیقه بی‌کاری سرور و تانل خودکار بسته می‌شوند.
- **لینک ثابت و رایگان (ngrok Free Static Domain):** بدون نیاز به کارت بانکی و خرید دامنه، همیشه همان یک URL ثابت را دارید.
- **محافظ فایل‌های حساس (Secret File Shield) + فیلتر `.gitignore`:** مسدودسازی `.env`، کلیدهای SSH، `*.pem` و... و نادیده‌گرفتن `node_modules`، `.venv` و `dist`.
- **بکاپ خودکار و `undo` / `pause` / `quiet on|off`:** بازگردانی تغییرات فایل، توقف اضطراری (`HTTP 503`) و کنترل کامل لاگ‌های ترمینال.
- **سازگار با VPN و بدون هیچ فعالیت پس‌زمینه:** متغیرهای پروکسی فقط در ترمینال فعلی پاک می‌شوند و با `exit`، `Ctrl+C` یا بستن پنجره ترمینال، سرور و تانل فوراً بسته می‌شوند (`PR_SET_PDEATHSIG`).

---

## پیش‌نیازها (Prerequisites)

- **سیستم‌عامل:** **Linux** (`Ubuntu`، `Debian`، `Zorin`، `Mint`، `Fedora`، `Arch` و...) یا **Windows از طریق WSL2**
- **نرم‌افزارها:** **Python 3.10+** (به همراه `python3-venv`) و `curl` (یا `wget`)

---

## نصب سریع (Installation)

```bash
git clone https://github.com/mmalborzi1384/local-storage-sharing-mcp-server.git ~/.local-storage-sharing-mcp
cd ~/.local-storage-sharing-mcp
chmod +x install.sh
./install.sh
```

**اختیاری — ساخت دستور کوتاه `lss-mcp` در ترمینال:**
```bash
echo "alias lss-mcp='~/.local-storage-sharing-mcp/run.sh'" >> ~/.bashrc
source ~/.bashrc
```

---

## راه‌اندازی یک‌باره برای لینک ثابت (رایگان و بدون کارت بانکی)

1. در [https://dashboard.ngrok.com/signup](https://dashboard.ngrok.com/signup) رایگان ثبت‌نام کنید و **Authtoken** و یک دامنه رایگان از بخش **Domains** بسازید.
2. دستور زیر را بزنید:
```bash
lss-mcp --setup
```

---

## روش استفاده روزانه

```bash
# اشتراک‌گذاری یک پوشه:
lss-mcp /path/to/project

# اشتراک‌گذاری هم‌زمان چند پوشه + یک فایل تکی rw:
lss-mcp /path/to/project /path/to/chat-logs --rw-file /path/to/notes.md

# اجرا با پروفایل ذخیره‌شده و خاموشی خودکار بعد از ۳۰ دقیقه بی‌کاری:
lss-mcp --profile review --autostop 30
```

### دستورات کلیدی داخل CLI (`lss-mcp [RO] ❯`)
- `mount <path> [as <name>] [ro|rw]` — افزودن پوشه یا فایل جدید
- `allow <file> [ro|rw]` — دسترسی تکی به یک فایل خاص
- `mounts` / `chmod <alias|n> ro|rw` / `unmount <alias|n>` — مدیریت mountها
- `bridge` / `bridge on|off` / `bridge send <msg>` / `bridge file <path>` / `bridge clear`
- `profile list|save <name>|load <name>|delete <name>`
- `autostop <minutes|off>` — تنظیم تایمر خاموشی خودکار
- `quiet on|off` — روشن یا خاموش کردن نمایش زنده درخواست‌ها
- `rw` / `ro` / `pause` / `resume` / `secrets on|off` / `ignore on|off`
- `history` / `undo` / `stats` / `logs` / `copy` / `test` / `status` / `help` / `exit`

---

## سناریوی بازبینی کد با هوش مصنوعی سایت (AI Reviewer Workflow)
1. پوشه پروژه و پوشه چت ایجنت محلی را با هم mount کنید:
   `lss-mcp /path/to/project /path/to/transcripts`
2. همه چیز در حالت امن **Read-Only** می‌ماند؛ فقط **Agent Bridge** روشن است.
3. به ChatGPT / Claude / Gemini بگویید:
   - فایل‌های پروژه را با `get_directory_tree` و `read_file` بررسی کند،
   - تاریخچه چت ایجنت را با `read_chat_log` بخواند،
   - نظر و پیشنهادش را با `bridge_post` ثبت کند (شما بلافاصله در ترمینال پیام `BRDG #1` را می‌بینید و فایل `bridge/bridge.md` آپدیت می‌شود تا ایجنت محلی شما آن را بخواند).
