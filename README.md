# Local Storage Sharing MCP Server v3.11

سرور MCP امن، سریع و دوطرفه برای اشتراک‌گذاری **چند پوشه و فایل هم‌زمان** با هوش مصنوعی‌های آنلاین (**ChatGPT**، **Claude**، **Gemini**) و **ارتباط مستقیم با ایجنت کدنویسی محلی** بدون ساخت هیچ فایل اضافه‌ای روی دیسک.

---

## ویژگی‌های کلیدی (v3.11)

- **خواندن و مشاهده بصری فایل‌ها و اسناد (بدون نیاز به OCR / Tesseract):**
  - **استخراج متن (`read_file`، `read_multiple_files`، `fetch`، `grep_search`، `search`):** پشتیبانی از **PDF** (`.pdf`)، **Word** (`.docx`/`.doc`)، **Excel** (`.xlsx`/`.xls`)، **PowerPoint** (`.pptx`/`.ppt`)، **LibreOffice** (`.odt`/`.ods`/`.odp`)، **RTF** (`.rtf`) و **EPUB** (`.epub`) در کنار تمام فایل‌های متنی و کد UTF-8.
  - **مشاهده مستقیم با بینایی هوش مصنوعی سایت (`view_file`):** ارسال تصویر مستقیم (`ImageContent`) از عکس‌های تکی (`.png`، `.jpg`، `.webp`، `.gif`)، **PDFهای اسکن‌شده/تصویری**، نمودارها و صفحات اسناد آفیس تا خود مدل سایت مستقیم آن‌ها را ببیند و بخواند.

- **ارتباط دوطرفه MCP (بدون شلوغی و بدون فایل اضافه):**
  - **آدرس اینترنتی (برای سایت):** `https://<domain>/mcp/<secret>` (فایل‌های پروژه در حالت `RO`، خواندن چت فعال ایجنت با `read_agent_chat` و ارسال پاسخ با `bridge_reply`).
  - **آدرس فقط-محلی (برای ایجنت محلی):** `http://127.0.0.1:8765/local` (از اینترنت/ngrok کاملاً مسدود است با `404`، و فقط ۴ ابزار تمیز `reviewer_ask`، `reviewer_attach_chat`، `reviewer_read` و `reviewer_wait` را دارد).
  - **ذخیره فقط در RAM (In-Memory):** هیچ فایل اضافه‌ای در پوشه پروژه یا ایجنت ساخته نمی‌شود و با بستن `lss-mcp` همه‌چیز پاک می‌شود (در صورت نیاز می‌توانید با `bridge export` خروجی `.md` بگیرید).
- **اشتراک‌گذاری هم‌زمان چند پوشه و فایل تکی (`Multi-Mount` + `ro`/`rw` مجزا):**
  - `mount`، `allow`، `chmod`، `unmount` یا `--ro-file` / `--rw-file`.
- **Unmount زیرمسیر داخل یک mount (v3.11):**
  - `unmount <alias|n|path> [subpath]` یک پوشه یا فایل داخل mount را از دسترس همه ابزارها خارج می‌کند: خواندن/نوشتن/ویرایش، `list_files`، `get_directory_tree`، `search_files`، `grep_search` و `search`.
  - `include <alias|n|path> <subpath>` دسترسی را برمی‌گرداند؛ تعداد مسیرهای جدا‌شده در `mounts` و داشبورد با `N excluded` نشان داده می‌شود.
  - **مسیرهای دارای فاصله:** هم با کوتیشن و هم با بک‌اسلش کار می‌کنند: `unmount project "sub folder"` یا `unmount project sub\ folder` یا `unmount "/home/me/my folder/file.txt"`. همین قاعده برای `mount`، `allow`، `dir`، `chat` و `bridge export` هم اعمال می‌شود.
- **خواندن تمیز تاریخچه چت (`read_agent_chat` و `read_chat_log`):**
  - فایل‌های `.jsonl` (Antigravity، Claude Code، OpenAI) و `.json`/`.md` را به مکالمه تمیز `USER` / `ASSISTANT` + نام ابزارها (و در صورت نیاز خروجی ابزارها) تبدیل می‌کند.
- **پروفایل‌ها (`profile`)، خاموشی خودکار (`autostop`)، `Secret Shield`، `.gitignore`، `undo`، `pause` و `quiet on|off`.**
- **تانل پایدار با اتّصال مجدد خودکار (v3.8):** اگر ngrok قطع شود، `tunnel_supervisor` خودش دوباره وصل می‌شود؛ دستور `reconnect` هم اتصال دستی فوری می‌دهد. برای اجرای موقت بدون اکانت، `lss-mcp --quick` از Cloudflare Quick Tunnel استفاده می‌کند (نیازمند `cloudflared`).
- **داشبورد و prompt تمیز (v3.9 / v3.10):** کادر width-aware بدون به‌هم‌ریختگی BiDi، نمایش همیشگی تعداد mountهای فعال در prompt (`lss-mcp [RO] [2 mounts] ❯`) و ردیف `Mounts` در داشبورد.
- **مسیرهای دارای فاصله (v3.11):** همه‌ی ورودی‌های مسیر در CLI با tokenizer شِل‌مانند (`shlex`) خوانده می‌شوند؛ کوتیشن (`"my folder"`) و بک‌اسلش (`my\ folder`) هر دو پشتیبانی می‌شوند و Tab-completion هم فاصله‌ها را escape می‌کند.
- **سازگار با VPN و بدون هیچ فعالیت پس‌زمینه:** متغیرهای پروکسی فقط در ترمینال فعلی پاک می‌شوند و با `exit`، `Ctrl+C`، `SIGTERM`/`SIGHUP`، `autostop` یا بستن پنجره ترمینال، همه mountها به‌صورت خودکار جدا (unmount) شده و سرور و تانل فوراً بسته می‌شوند (`PR_SET_PDEATHSIG`).

---

## پیش‌نیازها و نصب سریع

- **سیستم‌عامل:** **Linux** (`Ubuntu`، `Debian`، `Zorin`، `Mint`، `Fedora`، `Arch` و...) یا **Windows از طریق WSL2**
- **نرم‌افزارها:** **Python 3.10+** (به همراه `python3-venv`) و `curl` (یا `wget`)

```bash
git clone https://github.com/mmalborzi1384/local-storage-sharing-mcp-server.git ~/.local-storage-sharing-mcp
cd ~/.local-storage-sharing-mcp
chmod +x install.sh
./install.sh
```

**راه‌اندازی یک‌باره لینک ثابت رایگان ngrok (بدون کارت بانکی):**
```bash
lss-mcp --setup
```

**اتصال یک‌باره ایجنت محلی به پل (صفر مصرف در پس‌زمینه):**
دستور زیر کانفیگ آماده `http://127.0.0.1:8765/local` را چاپ می‌کند تا در تنظیمات MCP ایجنت محلی (Antigravity / Claude Code / Cursor) بگذارید:
```bash
lss-mcp --local-config
```

**اجرای موقت بدون اکانت (Cloudflare Quick Tunnel):**
```bash
lss-mcp --quick /path/to/project
```
لینک این حالت غیرثابت است و با هر اجرا عوض می‌شود؛ نیازمند نصب `cloudflared` است.

### فلگ‌های پرکاربرد
| فلگ | کاربرد |
| --- | --- |
| `--setup` | تنظیم یک‌باره authtoken و دامنه ثابت رایگان ngrok |
| `--quick` | اجرای موقت با Cloudflare Quick Tunnel (بدون اکانت) |
| `--local-config` | چاپ کانفیگ اتصال ایجنت محلی به `/local` |
| `--profile <name>` | بارگذاری پروفایل ذخیره‌شده |
| `--autostop <min>` | خاموشی خودکار پس از N دقیقه بی‌کاری |
| `--quiet` | شروع بدون نمایش زنده درخواست‌ها |
| `--port <n>` | تغییر پورت محلی |
| `--writable` | شروع در حالت Read-Write |
| `--ro-file` / `--rw-file` | افزودن فایل تکی با دسترسی RO/RW |
| `--allow-secrets` | غیرفعال‌کردن Secret Shield هنگام شروع |
| `--no-gitignore` | نادیده‌گرفتن `.gitignore` هنگام شروع |
| `--rotate-token` | تغییر توکن مسیر `/mcp/<secret>` |
| `--no-color` | غیرفعال‌کردن رنگ‌های ترمینال |

---

## سناریوی بازبینی زنده بین ایجنت محلی و سایت
1. سرور را روی پوشه پروژه اجرا کنید:
   ```bash
   lss-mcp /path/to/project
   ```
2. در ایجنت محلی، ایجنت با `reviewer_ask(message, transcript_path=...)` پیام + `git diff` + مسیر چت فعلی‌اش را می‌فرستد و روی `reviewer_wait` منتظر می‌ماند.
3. در سایت (ChatGPT / Claude / Gemini)، هوش مصنوعی با `read_agent_chat` چت ایجنت و با `read_file` کدها را می‌خواند و با `bridge_reply(message, verdict="approved"|"changes_requested")` جواب می‌دهد.
4. ایجنت محلی بلافاصله بیدار می‌شود و جواب بازبین را مستقیم می‌گیرد؛ شما هم کل مکالمه را زنده در ترمینال و با `bridge full` می‌بینید.

---

### دستورات کلیدی داخل CLI (`lss-mcp [RO] [1 mount] ❯` — تعداد mountهای فعال همیشه در prompt و داشبورد دیده می‌شود)
- `bridge [full | on | off | send <msg> | export [path] | clear]`
- `chat [<path> | off]` / `local-config`
- `mount <path> [as <name>] [ro|rw]` / `allow <file> [ro|rw]` / `mounts` / `chmod <alias|n> ro|rw`
- `unmount <alias|n|path> [subpath]` / `include <alias|n|path> <subpath>` (مسیرهای دارای فاصله: `unmount project "sub folder"` یا `unmount project sub\ folder`)
- `profile list|save <name>|load <name>|delete <name>` / `autostop <minutes|off>`
- `quiet on|off` / `rw` / `ro` / `pause` / `resume` / `secrets on|off` / `ignore on|off`
- `history` / `undo` / `stats` / `logs` / `copy` / `test` / `status` / `help` / `exit`
