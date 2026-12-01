#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ "$(uname -s)" != "Linux" ]]; then
  echo "Error: This project requires Linux (or Windows WSL2)."
  echo "خطا: این ابزار فقط روی لینوکس (یا WSL2 در ویندوز) اجرا می‌شود."
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is not installed. Please install Python 3.10 or newer."
  exit 1
fi

if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "Error: Python 3.10+ is required (found $(python3 --version))."
  exit 1
fi

if [[ ! -d "$SCRIPT_DIR/.venv" ]]; then
  echo "Creating Python virtual environment in $SCRIPT_DIR/.venv ..."
  python3 -m venv "$SCRIPT_DIR/.venv"
fi

echo "Installing Python dependencies from requirements.txt ..."
"$SCRIPT_DIR/.venv/bin/pip" install --upgrade pip
"$SCRIPT_DIR/.venv/bin/pip" install -r "$SCRIPT_DIR/requirements.txt"

if [[ -x "$SCRIPT_DIR/bin/ngrok" ]] || command -v ngrok >/dev/null 2>&1; then
  echo "ngrok is already available."
else
  MACHINE="$(uname -m)"
  case "$MACHINE" in
    x86_64|amd64)
      NGROK_ARCH="amd64"
      ;;
    aarch64|arm64)
      NGROK_ARCH="arm64"
      ;;
    *)
      echo "Error: Unsupported CPU architecture '$MACHINE' for automatic ngrok download."
      echo "Please install ngrok manually and place it in $SCRIPT_DIR/bin/ngrok or your PATH."
      exit 1
      ;;
  esac

  NGROK_URL="https://bin.ngrok.com/c/bNyj1mQVY4c/ngrok-v3-stable-linux-${NGROK_ARCH}.tgz"
  mkdir -p "$SCRIPT_DIR/bin"
  TMP_ARCHIVE="$SCRIPT_DIR/bin/ngrok.tgz"

  echo "Downloading ngrok ($NGROK_ARCH) into $SCRIPT_DIR/bin/ngrok ..."
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$NGROK_URL" -o "$TMP_ARCHIVE"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "$TMP_ARCHIVE" "$NGROK_URL"
  else
    echo "Error: Neither curl nor wget is installed. Cannot download ngrok."
    exit 1
  fi

  tar -xzf "$TMP_ARCHIVE" -C "$SCRIPT_DIR/bin"
  rm -f "$TMP_ARCHIVE"
  chmod +x "$SCRIPT_DIR/bin/ngrok"
fi

chmod +x "$SCRIPT_DIR/run.sh" "$SCRIPT_DIR/install.sh"

echo ""
echo "نصب با موفقیت انجام شد!"
echo "برای راحتی می‌توانید این alias را به ~/.bashrc اضافه کنید (اختیاری):"
echo "  echo \"alias lss-mcp='$SCRIPT_DIR/run.sh'\" >> ~/.bashrc && source ~/.bashrc"
echo ""
echo "سپس تنظیم اولیه رایگان ngrok را انجام دهید:"
echo "  $SCRIPT_DIR/run.sh --setup"
echo "یا اگر alias را اضافه کردید:"
echo "  lss-mcp --setup"
