<p align="center">
  <img src="assets/telegram.svg" alt="Telegram" width="110">
</p>

<h1 align="center">tdata-tools</h1>

<p align="center">
  <b>Terminal Telegram <code>tdata</code> Bulk Scanner, Auditor &amp; Session Manager</b><br>
  Scan <code>tdata</code> folders recursively, audit live MTProto sessions with an animated <code>dots12</code> loader &amp; styled result boxes, and manage accounts — all from one <code>telegram</code> command.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10%2B-blue?logo=python&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/UI-Boxed%20Terminal-229ED9" alt="Terminal UI">
  <img src="https://img.shields.io/badge/MTProto-Telethon-0088CC" alt="Telethon">
</p>

---

## ⚡ Quick Install

**Linux / macOS / GitHub Codespaces**
```sh
curl -fsSL https://raw.githubusercontent.com/sumitvoid/tdata-tools/main/install.sh | sh
```

**Windows (PowerShell)**
```powershell
wsl -e sh -c "curl -fsSL https://raw.githubusercontent.com/sumitvoid/tdata-tools/main/install.sh | sh"
```

**Local Repo Setup**
```sh
git clone https://github.com/sumitvoid/tdata-tools.git
cd tdata-tools
sh setup.sh
```

**Start Using**
```sh
telegram
```

---

## 🚀 Usage

Place your `tdata` folders anywhere in the workspace, then run:

```sh
# Open the interactive menu
telegram

# Or run a command directly
telegram check
telegram hack
telegram join https://t.me/example
telegram bulk @group "Hello"
telegram kill ./tdata_valid
```

---

## ✨ Features

- **Boxed Terminal UI**: Telegram-blue ASCII banner, animated `dots12` braille progress loader, rounded Unicode result boxes, and clean summary cards.
- **Smart `tdata` Scanner (`/check`)**: Recursive `key_data` / `key_datas` discovery, `2FA ON` / `2FA OFF` badges and counts, and post-scan `y/N` cleanup to keep only `ACTIVE` sessions.
- **Auto-Session Cloner (`/hack`)**: Scans workspace `tdata` folders, displays an `ACTIVE ACCOUNTS SUMMARY` tree (`2FA OFF` first, `2FA ON` second), auto-fetches OTPs, uses 2FA hints automatically (skipping if missing/invalid), and saves into `new-tdata/`.
- **Bulk & Channel Tools**: `/join` for channel/group joins, `/bulk` for fast multithreaded messaging, and `/kill` for targeted session logout.
- **Multi-Format Reporting**: Export structured JSON, CSV, TXT audit reports, and standalone Telethon `.session` files.

---

## 📑 Status Meanings

| Status | Meaning |
| :--- | :--- |
| **`2FA ON` / `2FA OFF`** (Green) | Account is `ACTIVE` and authorized on Telegram servers (with 2FA enabled or disabled). |
| **`UNAUTHENTICATED`** (Yellow) | Fresh `tdata` with no logged-in user (`User ID: 0`). |
| **`UNAUTHORIZED`** (Yellow) | Session logged out or expired on Telegram's side. |
| **`TIMEOUT`** (Yellow) | Auth key revoked/dropped by Telegram servers; safely skipped after `--timeout`. |
| **`2FA_LOCKED`** (Yellow) | Two-Step Verification cloud password is required. |
| **`BANNED`** (Red) | Account phone number is deleted or permanently banned by Telegram. |
| **`REVOKED`** (Red) | Auth key was explicitly terminated from Active Sessions. |
| **`FAILED`** (Red) | Folder is missing required files (`key_data`), corrupted, or locked with an unknown passcode. |
