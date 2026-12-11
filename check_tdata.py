#!/usr/bin/env python3
"""
Telegram tdata Bulk Scanner & Auditor
Recursively auto-detects all tdata folders across any nested directory structure,
verifies sessions via Telegram MTProto API with strict timeouts and robust error handling,
and outputs structured summary reports.
"""

import argparse
import asyncio
import csv
import json
import logging
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from telegram_cli.ui import (
    BOLD,
    DIM,
    RESET,
    TG_GREEN,
    TG_MUTED,
    TG_PRIMARY,
    TG_RED,
    TG_SKY,
    TG_YELLOW,
    WHITE_BOLD,
    AsyncSpinner,
    dots12_loader,
    draw_box,
    format_kv_line,
    get_box_width,
    truncate_plain,
)

try:
    from tdesktop_decrypter.decrypter import (
        TdataReader,
        NoKeyFileException,
        TdataReaderException,
    )
    from telethon import TelegramClient
    from telethon.sessions import MemorySession
    from telethon.crypto import AuthKey
    from telethon.errors import (
        AuthKeyDuplicatedError,
        AuthKeyInvalidError,
        AuthKeyNotFound,
        AuthKeyPermEmptyError,
        AuthKeyUnregisteredError,
        FloodWaitError,
        PhoneNumberBannedError,
        SessionExpiredError,
        SessionPasswordNeededError,
        SessionRevokedError,
        UserDeactivatedBanError,
        UserDeactivatedError,
    )
    from telethon.tl.functions.account import (
        GetAuthorizationsRequest,
        GetPasswordRequest,
    )
    logging.getLogger("telethon").setLevel(logging.CRITICAL)
except ImportError:
    print("❌ Missing required dependencies!")
    print("Please install them with:")
    print("  pip install -r requirements.txt")
    print("Or directly:")
    print("  pip install git+https://github.com/ntqbit/tdesktop-decrypter.git telethon tgcrypto")
    sys.exit(1)


# Official Telegram production Datacenter IPs
TELEGRAM_DCS = {
    1: "149.154.175.53",
    2: "149.154.167.51",
    3: "149.154.175.100",
    4: "149.154.167.91",
    5: "91.108.56.130",
}

# Telegram Desktop Official API credentials
TG_DESKTOP_API_ID = 2040
TG_DESKTOP_API_HASH = "b18441a1ff607e10a989891a5462e627"

SKIP_DIRS = {".venv", ".git", "node_modules", "__pycache__", ".cache", ".local"}


def discover_tdata_folders(root_dir: str) -> List[str]:
    """
    Recursively scans root_dir and discovers all tdata folders,
    regardless of how deeply nested they are (e.g. hello/session1/telegram/tdata).
    """
    discovered: List[str] = []
    root_dir = os.path.abspath(root_dir)

    # If the provided path itself is directly a tdata folder
    if is_tdata_dir(root_dir):
        return [root_dir]

    for dirpath, dirnames, filenames in os.walk(root_dir):
        # Prevent traversing into dependency / system folders
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]

        if is_tdata_dir(dirpath):
            discovered.append(os.path.abspath(dirpath))
            # Don't recurse into subdirectories of a discovered tdata
            dirnames.clear()

    return sorted(discovered)


def is_tdata_dir(path: str) -> bool:
    """Checks if a directory has key Telegram tdata files."""
    if not os.path.isdir(path):
        return False
    try:
        files = os.listdir(path)
    except PermissionError:
        return False

    has_key = any(f.startswith("key_data") for f in files)
    has_hash = any(f.startswith("D877F783D5D3EF8C") for f in files)
    return has_key or has_hash


def _classify_spambot_reply(text: str) -> str:
    """Classify @SpamBot reply text into a concise spam status label."""
    low = (text or "").lower()
    if any(k in low for k in ("good news", "no limits", "free as a bird", "свободен от каких-либо ограничений")):
        return "Clean"
    if any(k in low for k in ("temporarily", "until", "automatically removed", "ограничения будут сняты")):
        return "Temp Limit"
    if any(k in low for k in ("cannot send", "harsh", "violated", "blocked", "spam", "ограничен")):
        return "Spammed"
    return "Unknown"


async def check_spam_status(client: TelegramClient, me, timeout: float = 3.0) -> tuple[str, str]:
    """Check Telegram account restriction/spam status via user flags and @SpamBot."""
    if getattr(me, "restricted", False):
        return "Restricted", "Account flagged as restricted by Telegram"

    try:
        async with client.conversation("SpamBot", timeout=timeout, total_timeout=timeout + 1.5) as conv:
            await conv.send_message("/start")
            reply = await conv.get_response()
            reply_text = (getattr(reply, "text", None) or "").strip()
            return _classify_spambot_reply(reply_text), reply_text[:160]
    except Exception:
        return "Unknown", ""


def _truncate(text: str, width: int) -> str:
    """Truncate text cleanly to fit fixed column width."""
    if len(text) <= width:
        return text
    if width <= 3:
        return text[:width]
    return text[: width - 3] + "..."


def _account_display_fields(acc: Dict[str, Any]) -> Dict[str, str]:
    """Normalize account fields into consistent table display strings."""
    status = acc.get("status", "UNKNOWN")
    full_name = f"{acc.get('first_name') or ''} {acc.get('last_name') or ''}".strip()

    if status == "2FA_LOCKED":
        two_fa_str = "Locked"
    elif acc.get("two_fa") is True:
        two_fa_str = "Yes"
    elif acc.get("two_fa") is False:
        two_fa_str = "No"
    else:
        two_fa_str = "-"

    if acc.get("premium") is True:
        premium_str = "Yes"
    elif status == "ACTIVE":
        premium_str = "No"
    else:
        premium_str = "-"

    return {
        "phone": f"+{acc['phone']}" if acc.get("phone") else "-",
        "username": f"@{acc['username']}" if acc.get("username") else "-",
        "name": full_name or "-",
        "two_fa": two_fa_str,
        "premium": premium_str,
        "spam": acc.get("spam") or "-",
    }


def _extract_account_key(account) -> Tuple[Optional[int], Optional[bytes], Optional[str], Optional[str]]:
    """Extract (dc_id, auth_key_bytes, err_status, err_details) for a tdata account."""
    main_dc_id = account.mtp_data.current_dc_id
    keys = getattr(account.mtp_data, "keys", {}) or {}
    auth_key_bytes = keys.get(main_dc_id)

    if auth_key_bytes and len(auth_key_bytes) == 256:
        return main_dc_id, auth_key_bytes, None, None

    for dc_id, candidate_key in keys.items():
        if candidate_key and len(candidate_key) == 256:
            return dc_id, candidate_key, None, None

    if auth_key_bytes:
        return None, None, "INVALID_KEY", f"Invalid key length ({len(auth_key_bytes)}B) for DC {main_dc_id}"
    return None, None, "NO_KEY", f"No key for main DC {main_dc_id}"


def build_account_client(account, timeout: float = 4.0) -> Tuple[Optional[TelegramClient], Optional[str], Optional[str]]:
    """Create a MemorySession TelegramClient from a decrypted tdata account."""
    user_id = account.mtp_data.user_id
    if user_id == 0:
        return None, "UNAUTHENTICATED", "User ID 0 (Logged out or unauthenticated session)"

    dc_id, auth_key_bytes, err_status, err_details = _extract_account_key(account)
    if err_status or not auth_key_bytes or dc_id is None:
        return None, err_status or "NO_KEY", err_details or "Missing auth key"

    ip = TELEGRAM_DCS.get(dc_id, "149.154.167.51")
    session = MemorySession()
    session.set_dc(dc_id, ip, 443)
    session.auth_key = AuthKey(data=auth_key_bytes)

    client = TelegramClient(
        session,
        TG_DESKTOP_API_ID,
        TG_DESKTOP_API_HASH,
        timeout=int(timeout),
        connection_retries=1,
        retry_delay=0,
        auto_reconnect=False,
    )
    return client, None, None


def read_tdata_folder(path: str, passcode: Optional[str] = None) -> Tuple[Optional[Any], Optional[str]]:
    """Read and decrypt a tdata folder, returning (parsed_tdata, error_message)."""
    try:
        reader = TdataReader(path)
        parsed = reader.read(passcode=passcode)
    except NoKeyFileException:
        return None, "No key_data file found"
    except TdataReaderException as e:
        return None, f"Decryption failed (Passcode required?): {e}"
    except Exception as e:
        return None, f"Parser failure: {e}"

    if not parsed.accounts:
        return None, "No accounts found inside tdata"
    return parsed, None


async def _verify_client_once(
    client: TelegramClient,
    result: Dict[str, Any],
    dc_id: int,
    auth_key_bytes: bytes,
    timeout: float,
    export_session_dir: Optional[str],
    session_label: str,
) -> Optional[float]:
    """Run one verification pass; returns retry delay in seconds if transient retry is needed."""
    ip = TELEGRAM_DCS.get(dc_id, "149.154.167.51")
    try:
        await asyncio.wait_for(client.connect(), timeout=timeout)

        is_auth = await asyncio.wait_for(client.is_user_authorized(), timeout=timeout)
        if not is_auth:
            result["status"] = "UNAUTHORIZED"
            result["details"] = "Session expired or logged out"
            return None

        me = await asyncio.wait_for(client.get_me(), timeout=timeout)

        result["status"] = "ACTIVE"
        result["user_id"] = me.id
        result["first_name"] = me.first_name or ""
        result["last_name"] = me.last_name or ""
        result["username"] = me.username or ""
        result["phone"] = me.phone or ""
        result["premium"] = bool(getattr(me, "premium", False))
        result["details"] = "Active"

        pw_res, spam_res, auth_res = await asyncio.gather(
            asyncio.wait_for(client(GetPasswordRequest()), timeout=min(2.5, timeout)),
            check_spam_status(client, me, timeout=min(3.0, timeout)),
            asyncio.wait_for(client(GetAuthorizationsRequest()), timeout=min(2.5, timeout)),
            return_exceptions=True,
        )

        if not isinstance(pw_res, BaseException):
            result["two_fa"] = bool(getattr(pw_res, "has_password", False))
        if not isinstance(spam_res, BaseException):
            result["spam"], result["spam_details"] = spam_res
        if not isinstance(auth_res, BaseException):
            result["active_devices"] = len(auth_res.authorizations)

        if export_session_dir:
            os.makedirs(export_session_dir, exist_ok=True)
            export_file = os.path.join(export_session_dir, f"{session_label}_{me.id}.session")
            export_client = TelegramClient(export_file, TG_DESKTOP_API_ID, TG_DESKTOP_API_HASH)
            export_client.session.set_dc(dc_id, ip, 443)
            export_client.session.auth_key = AuthKey(data=auth_key_bytes)
            export_client.session.save()
            result["details"] += f" | Exported: {os.path.basename(export_file)}"

        return None

    except FloodWaitError as e:
        if e.seconds <= 3:
            return float(e.seconds) + 0.2
        result["status"] = "FLOOD_WAIT"
        result["details"] = f"Rate limited by Telegram ({e.seconds}s)"
    except (asyncio.TimeoutError, TimeoutError):
        result["status"] = "TIMEOUT"
        result["details"] = "Server dropped connection (Dead or revoked key)"
        return 0.25
    except AuthKeyDuplicatedError:
        result["status"] = "DUPLICATED"
        result["details"] = "Auth key duplicated (used on two IPs simultaneously)"
    except (AuthKeyInvalidError, AuthKeyNotFound, AuthKeyPermEmptyError) as e:
        result["status"] = "INVALID_KEY"
        result["details"] = f"Invalid or empty auth key ({type(e).__name__})"
    except (AuthKeyUnregisteredError, SessionRevokedError, SessionExpiredError):
        result["status"] = "REVOKED"
        result["details"] = "Session revoked/terminated"
    except (UserDeactivatedError, UserDeactivatedBanError, PhoneNumberBannedError):
        result["status"] = "BANNED"
        result["details"] = "Account deleted or banned by Telegram"
    except SessionPasswordNeededError:
        result["status"] = "2FA_LOCKED"
        result["two_fa"] = True
        result["details"] = "Two-Step Verification password required"
    except OSError as e:
        result["status"] = "NETWORK_ERROR"
        result["details"] = f"Network connection failed: {e}"
        return 0.25
    except Exception as e:
        result["status"] = "ERROR"
        result["details"] = f"API error: {e}"
    finally:
        try:
            if client.is_connected():
                await client.disconnect()
        except Exception:
            pass

    return None


async def verify_single_account(
    index: int,
    account,
    timeout: float = 4.0,
    export_session_dir: Optional[str] = None,
    session_label: str = "session",
    auth_key_locks: Optional[Dict[bytes, asyncio.Lock]] = None,
) -> Dict[str, Any]:
    """Verifies an individual account extracted from tdata against Telegram API with strict timeout."""
    user_id = account.mtp_data.user_id
    dc_id, auth_key_bytes, err_status, err_details = _extract_account_key(account)
    main_dc_id = dc_id if dc_id is not None else account.mtp_data.current_dc_id

    result: Dict[str, Any] = {
        "account_index": index,
        "dc_id": main_dc_id,
        "stored_user_id": user_id,
        "status": "UNKNOWN",
        "user_id": None,
        "first_name": None,
        "last_name": None,
        "username": None,
        "phone": None,
        "two_fa": None,
        "premium": False,
        "spam": None,
        "spam_details": "",
        "active_devices": None,
        "details": "",
    }

    if user_id == 0:
        result["status"] = "UNAUTHENTICATED"
        result["details"] = "User ID 0 (Logged out or unauthenticated session)"
        return result

    if err_status or not auth_key_bytes or dc_id is None:
        result["status"] = err_status or "NO_KEY"
        result["details"] = err_details or "Missing auth key"
        return result

    key_lock = None
    if auth_key_locks is not None:
        key_lock = auth_key_locks.setdefault(auth_key_bytes, asyncio.Lock())

    async def _run_with_retries() -> None:
        max_attempts = 2
        for attempt in range(max_attempts):
            client, c_err_status, c_err_details = build_account_client(account, timeout=timeout)
            if client is None:
                result["status"] = c_err_status or "ERROR"
                result["details"] = c_err_details or "Invalid session"
                return

            retry_delay = await _verify_client_once(
                client=client,
                result=result,
                dc_id=dc_id,
                auth_key_bytes=auth_key_bytes,
                timeout=timeout,
                export_session_dir=export_session_dir,
                session_label=session_label,
            )
            if retry_delay is None or attempt + 1 >= max_attempts:
                return
            await asyncio.sleep(retry_delay)

    if key_lock is not None:
        async with key_lock:
            await _run_with_retries()
    else:
        await _run_with_retries()

    return result


async def process_tdata_folder(
    path: str,
    timeout: float = 4.0,
    passcode: Optional[str] = None,
    export_session_dir: Optional[str] = None,
    auth_key_locks: Optional[Dict[bytes, asyncio.Lock]] = None,
) -> Dict[str, Any]:
    """Reads and audits a single tdata directory."""
    folder_result = {
        "path": path,
        "success": False,
        "error": None,
        "accounts": [],
    }

    parsed, err = read_tdata_folder(path, passcode=passcode)
    if parsed is None:
        folder_result["error"] = err
        return folder_result

    folder_result["success"] = True
    session_label = os.path.basename(os.path.dirname(path)) or "session"

    accounts = list(parsed.accounts.items())
    if len(accounts) == 1:
        idx, account = accounts[0]
        acc_res = await verify_single_account(
            idx,
            account,
            timeout=timeout,
            export_session_dir=export_session_dir,
            session_label=session_label,
            auth_key_locks=auth_key_locks,
        )
        folder_result["accounts"].append(acc_res)
    elif accounts:
        tasks = [
            verify_single_account(
                idx,
                account,
                timeout=timeout,
                export_session_dir=export_session_dir,
                session_label=session_label,
                auth_key_locks=auth_key_locks,
            )
            for idx, account in accounts
        ]
        folder_result["accounts"] = list(await asyncio.gather(*tasks))

    return folder_result


TABLE_WIDTH = 126


def _print_table_header() -> None:
    """Print the live summary table header."""
    print("=" * TABLE_WIDTH)
    print(
        f"{'#':<3} | {'STATUS':<14} | {'PHONE NO':<15} | {'USERNAME':<17} | "
        f"{'NAME':<18} | {'2FA':<6} | {'PREMIUM':<7} | {'SPAM':<10} | PATH"
    )
    print("-" * TABLE_WIDTH, flush=True)


DEAD_STATUSES = {
    "TIMEOUT",
    "UNAUTHENTICATED",
    "UNAUTHORIZED",
    "REVOKED",
    "2FA_LOCKED",
    "DUPLICATED",
    "INVALID_KEY",
    "NO_KEY",
    "FLOOD_WAIT",
}


def _format_folder_table_rows(
    r: Dict[str, Any],
    start_idx: int,
    search_root: Optional[str] = None,
) -> Tuple[int, int, int, int]:
    """Print formatted table rows for a single folder result and return updated counts."""
    active_inc = 0
    dead_inc = 0
    error_inc = 0

    path_display = r["path"]
    if search_root:
        try:
            path_display = os.path.relpath(path_display, search_root)
        except ValueError:
            pass
    if len(path_display) > 28:
        path_display = "..." + path_display[-25:]

    idx = start_idx
    if not r["success"]:
        error_inc += 1
        status = "FAILED"
        print(
            f"{idx:<3} | \033[91m{status:<14}\033[0m | {'-':<15} | {'-':<17} | "
            f"{'-':<18} | {'-':<6} | {'-':<7} | {'-':<10} | {path_display} ({r['error']})",
            flush=True,
        )
        return idx + 1, active_inc, dead_inc, error_inc

    for acc in r["accounts"]:
        status = acc["status"]
        row_path = path_display
        if status == "ACTIVE":
            active_inc += 1
            status_color = "\033[92m"
        elif status in DEAD_STATUSES:
            dead_inc += 1
            status_color = "\033[93m"
        elif status == "BANNED":
            dead_inc += 1
            status_color = "\033[91m"
        else:
            error_inc += 1
            status_color = "\033[91m"
            if acc.get("details"):
                row_path = f"{path_display} ({_truncate(acc['details'], 40)})"

        fields = _account_display_fields(acc)
        phone_str = _truncate(fields["phone"], 15)
        username_str = _truncate(fields["username"], 17)
        name_str = _truncate(fields["name"], 18)
        two_fa_raw = f"{fields['two_fa']:<6}"
        prem_raw = f"{fields['premium']:<7}"
        spam_raw = f"{_truncate(fields['spam'], 10):<10}"

        two_fa_col = (
            f"\033[92m{two_fa_raw}\033[0m"
            if fields["two_fa"] == "Yes"
            else (f"\033[93m{two_fa_raw}\033[0m" if fields["two_fa"] in ("No", "Locked") else two_fa_raw)
        )
        prem_col = f"\033[96m{prem_raw}\033[0m" if fields["premium"] == "Yes" else prem_raw
        if fields["spam"] == "Clean":
            spam_col = f"\033[92m{spam_raw}\033[0m"
        elif fields["spam"] == "Temp Limit":
            spam_col = f"\033[93m{spam_raw}\033[0m"
        elif fields["spam"] in ("Spammed", "Restricted"):
            spam_col = f"\033[91m{spam_raw}\033[0m"
        else:
            spam_col = spam_raw

        status_str = f"{status_color}{status:<14}\033[0m"
        print(
            f"{idx:<3} | {status_str} | {phone_str:<15} | {username_str:<17} | "
            f"{name_str:<18} | {two_fa_col} | {prem_col} | {spam_col} | {row_path}",
            flush=True,
        )
        idx += 1

    return idx, active_inc, dead_inc, error_inc


def _print_table_footer(total_scanned: int, active_count: int, dead_count: int, error_count: int) -> None:
    """Print the summary table footer."""
    print("=" * TABLE_WIDTH)
    print(
        f"📊 SUMMARY: Scanned: {total_scanned} | \033[92mActive: {active_count}\033[0m | "
        f"\033[93mDead/Unauth/Timeout: {dead_count}\033[0m | \033[91mErrors/Failed: {error_count}\033[0m"
    )
    print("=" * TABLE_WIDTH + "\n", flush=True)


def print_summary_table(results: List[Dict[str, Any]], search_root: Optional[str] = None):
    """Prints a structured summary table of all scanned sessions."""
    print()
    _print_table_header()

    active_count = 0
    dead_count = 0
    error_count = 0
    idx = 1

    for r in results:
        idx, a_inc, d_inc, e_inc = _format_folder_table_rows(r, idx, search_root=search_root)
        active_count += a_inc
        dead_count += d_inc
        error_count += e_inc

    _print_table_footer(len(results), active_count, dead_count, error_count)


def format_txt_report(results: List[Dict[str, Any]], search_root: Optional[str] = None) -> str:
    """Formats scan results into a clean, structured plain-text audit report."""
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    root_display = os.path.abspath(search_root) if search_root else os.getcwd()

    total_folders = len(results)
    active_items = []
    inactive_items = []
    failed_folders = []
    summary_rows = []

    row_num = 1
    for r in results:
        folder_full = r["path"]
        try:
            folder_rel = os.path.relpath(folder_full, root_display)
        except ValueError:
            folder_rel = folder_full

        if not r["success"]:
            failed_folders.append({"folder": folder_full, "rel": folder_rel, "error": r["error"] or "Unknown error"})
            summary_rows.append({
                "num": str(row_num),
                "status": "FAILED",
                "phone": "-",
                "username": "-",
                "name": "-",
                "two_fa": "-",
                "premium": "-",
                "spam": "-",
                "folder": folder_rel,
            })
            row_num += 1
            continue

        for acc in r["accounts"]:
            status = acc["status"]
            uid = str(acc["user_id"] or acc["stored_user_id"] or "-")
            dc = str(acc["dc_id"] if acc["dc_id"] is not None else "-")
            fields = _account_display_fields(acc)

            summary_rows.append({
                "num": str(row_num),
                "status": status,
                "phone": _truncate(fields["phone"], 15),
                "username": _truncate(fields["username"], 17),
                "name": _truncate(fields["name"], 18),
                "two_fa": fields["two_fa"],
                "premium": fields["premium"],
                "spam": _truncate(fields["spam"], 10),
                "folder": folder_rel,
            })
            entry = {**acc, **fields, "folder": folder_full, "rel": folder_rel, "uid": uid, "dc": dc}
            if status == "ACTIVE":
                active_items.append(entry)
            else:
                inactive_items.append(entry)
            row_num += 1

    total_accounts = len(active_items) + len(inactive_items)
    report_width = 126
    sep_heavy = "=" * report_width
    sep_light = "-" * report_width

    lines = [
        sep_heavy,
        "TELEGRAM TDATA AUDIT REPORT".center(report_width),
        sep_heavy,
        f"Generated At    : {now_str}",
        f"Scanned Root    : {root_display}",
        f"Folders Scanned : {total_folders}",
        f"Accounts Found  : {total_accounts}",
        f"Active          : {len(active_items)}",
        f"Dead / Inactive : {len(inactive_items)}",
        f"Failed Folders  : {len(failed_folders)}",
        sep_heavy,
        "",
        "[1] SUMMARY TABLE",
        sep_light,
        f"{'#':<3} | {'STATUS':<14} | {'PHONE NO':<15} | {'USERNAME':<17} | {'NAME':<18} | {'2FA':<6} | {'PREMIUM':<7} | {'SPAM':<10} | FOLDER",
        sep_light,
    ]

    for row in summary_rows:
        lines.append(
            f"{row['num']:<3} | {row['status']:<14} | {row['phone']:<15} | {row['username']:<17} | "
            f"{row['name']:<18} | {row['two_fa']:<6} | {row['premium']:<7} | {row['spam']:<10} | {row['folder']}"
        )

    lines.append(sep_light)
    lines.append("")
    lines.append(f"[2] ACTIVE ACCOUNTS ({len(active_items)})")
    lines.append(sep_light)
    if not active_items:
        lines.extend(["  None", ""])
    else:
        for i, acc in enumerate(active_items, 1):
            devices = acc["active_devices"] if acc.get("active_devices") is not None else "-"
            lines.extend([
                f"  {i}. Phone No  : {acc['phone']}",
                f"     Username  : {acc['username']}",
                f"     Name      : {acc['name']}",
                f"     2FA       : {acc['two_fa']}",
                f"     Premium   : {acc['premium']}",
                f"     Spam      : {acc['spam']}" + (f" ({acc['spam_details']})" if acc.get("spam_details") else ""),
                f"     User ID   : {acc['uid']}",
                f"     Devices   : {devices}",
                f"     DC ID     : {acc['dc']}",
                f"     Folder    : {acc['folder']}",
                "",
            ])

    lines.append(f"[3] INACTIVE / DEAD / TIMEOUT ACCOUNTS ({len(inactive_items)})")
    lines.append(sep_light)
    if not inactive_items:
        lines.extend(["  None", ""])
    else:
        for i, acc in enumerate(inactive_items, 1):
            lines.extend([
                f"  {i}. Status    : {acc['status']}",
                f"     User ID   : {acc['uid']}",
                f"     2FA       : {acc['two_fa']}",
                f"     DC ID     : {acc['dc']}",
                f"     Details   : {acc.get('details') or '-'}",
                f"     Folder    : {acc['folder']}",
                "",
            ])

    lines.append(f"[4] FAILED / UNREADABLE FOLDERS ({len(failed_folders)})")
    lines.append(sep_light)
    if not failed_folders:
        lines.extend(["  None", ""])
    else:
        for i, fail in enumerate(failed_folders, 1):
            lines.extend([
                f"  {i}. Folder    : {fail['folder']}",
                f"     Error     : {fail['error']}",
                "",
            ])

    lines.extend([sep_heavy, "END OF REPORT".center(report_width), sep_heavy, ""])
    return "\n".join(lines)


def export_reports(
    results: List[Dict[str, Any]],
    json_path: Optional[str] = None,
    csv_path: Optional[str] = None,
    txt_path: Optional[str] = None,
    search_root: Optional[str] = None,
):
    """Exports findings to JSON, CSV, or structured TXT."""
    flattened = []
    for r in results:
        base = {"folder_path": r["path"], "read_success": r["success"], "error": r["error"]}
        if r["accounts"]:
            for acc in r["accounts"]:
                row = {**base, **acc}
                flattened.append(row)
        else:
            flattened.append(base)

    if json_path:
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2, ensure_ascii=False)
        print(f"📁 JSON report saved to: {json_path}")

    if csv_path:
        fieldnames = [
            "folder_path", "read_success", "error", "account_index", "status",
            "user_id", "phone", "username", "first_name", "last_name",
            "two_fa", "premium", "spam", "spam_details", "active_devices", "dc_id", "details"
        ]
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(flattened)
        print(f"📁 CSV report saved to: {csv_path}")

    if txt_path:
        report_text = format_txt_report(results, search_root=search_root)
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(report_text)
        print(f"📄 Structured TXT report saved to: {os.path.abspath(txt_path)}")


def _print_folder_box(
    r: Dict[str, Any],
    folder_idx: int,
    total_folders: int,
    search_root: Optional[str] = None,
) -> Tuple[int, int, int, int, int]:
    """Render a styled result box for a single scanned tdata folder and return count deltas."""
    active_inc = 0
    twofa_on_inc = 0
    twofa_off_inc = 0
    dead_inc = 0
    error_inc = 0

    path_display = r["path"]
    if search_root:
        try:
            path_display = os.path.relpath(path_display, search_root)
        except ValueError:
            pass

    inner_w = get_box_width() - 4
    short_path = truncate_plain(path_display, 44)

    if not r["success"]:
        error_inc += 1
        draw_box(
            f"[{folder_idx}/{total_folders}] {short_path} — FAILED",
            [
                format_kv_line("Status", "FAILED", inner_w, value_color=TG_RED),
                format_kv_line("Error", str(r.get("error") or "Unknown error"), inner_w, value_color=TG_RED),
                format_kv_line("Path", path_display, inner_w, value_color=TG_MUTED),
            ],
            border_color=TG_RED,
            title_color=f"{BOLD}{TG_RED}",
        )
        return active_inc, twofa_on_inc, twofa_off_inc, dead_inc, error_inc

    for acc in r["accounts"]:
        status = acc["status"]
        if status == "ACTIVE":
            active_inc += 1
            if acc.get("two_fa") is True:
                twofa_on_inc += 1
            elif acc.get("two_fa") is False:
                twofa_off_inc += 1
            border_col = TG_GREEN
            status_col = TG_GREEN
        elif status in DEAD_STATUSES:
            dead_inc += 1
            border_col = TG_YELLOW
            status_col = TG_YELLOW
        elif status == "BANNED":
            dead_inc += 1
            border_col = TG_RED
            status_col = TG_RED
        else:
            error_inc += 1
            border_col = TG_RED
            status_col = TG_RED

        fields = _account_display_fields(acc)
        status_val = f"{status} — {acc['details']}" if acc.get("details") and status != "ACTIVE" else status
        uid = acc.get("user_id")
        dc_id = acc.get("dc_id")
        id_dc = f"{uid if uid is not None else '-'} (DC {dc_id if dc_id is not None else '-'})"
        security_line = f"2FA: {fields['two_fa']}  |  Premium: {fields['premium']}  |  Spam: {fields['spam']}"

        rows: List[str] = [
            format_kv_line("Status", status_val, inner_w, value_color=status_col),
            format_kv_line("Phone", fields["phone"], inner_w, value_color=WHITE_BOLD),
            format_kv_line("Username", fields["username"], inner_w, value_color=TG_SKY),
            format_kv_line("Name", fields["name"], inner_w, value_color=WHITE_BOLD),
            format_kv_line("ID / DC", id_dc, inner_w, value_color=WHITE_BOLD),
            format_kv_line("Security", security_line, inner_w, value_color=WHITE_BOLD),
        ]
        if acc.get("active_devices") is not None:
            rows.append(
                format_kv_line("Devices", f"{acc['active_devices']} active session(s)", inner_w, value_color=WHITE_BOLD)
            )
        rows.append(format_kv_line("Path", path_display, inner_w, value_color=TG_MUTED))

        if status == "ACTIVE":
            if fields["two_fa"] == "Yes":
                title_badge = "2FA ON"
            elif fields["two_fa"] == "No":
                title_badge = "2FA OFF"
            else:
                title_badge = "2FA ?"
        else:
            title_badge = status

        draw_box(
            f"[{folder_idx}/{total_folders}] {short_path} — {title_badge}",
            rows,
            border_color=border_col,
            title_color=f"{BOLD}{status_col}",
        )

    return active_inc, twofa_on_inc, twofa_off_inc, dead_inc, error_inc


def _print_summary_box(
    total_scanned: int,
    active_count: int,
    twofa_on_count: int,
    twofa_off_count: int,
    dead_count: int,
    error_count: int,
    elapsed_s: float,
) -> None:
    """Render the final scan summary inside a styled Telegram-blue box."""
    inner_w = get_box_width() - 4
    rows = [
        format_kv_line("Scanned", f"{total_scanned} tdata folder(s)", inner_w, label_width=18, value_color=WHITE_BOLD),
        format_kv_line("Active", str(active_count), inner_w, label_width=18, value_color=TG_GREEN),
        format_kv_line("2FA ON", str(twofa_on_count), inner_w, label_width=18, value_color=TG_YELLOW),
        format_kv_line("2FA OFF", str(twofa_off_count), inner_w, label_width=18, value_color=TG_GREEN),
        format_kv_line("Dead / Unauth", str(dead_count), inner_w, label_width=18, value_color=TG_YELLOW),
        format_kv_line("Errors / Failed", str(error_count), inner_w, label_width=18, value_color=TG_RED),
        format_kv_line("Elapsed", f"{elapsed_s:.2f}s", inner_w, label_width=18, value_color=TG_SKY),
    ]
    draw_box("SCAN SUMMARY", rows, border_color=TG_PRIMARY, title_color=f"{BOLD}{TG_SKY}")
    print()


async def run_scan(
    target: str = ".",
    timeout: float = 4.0,
    passcode: Optional[str] = None,
    json_file: Optional[str] = None,
    csv_file: Optional[str] = None,
    txt_file: Optional[str] = None,
    export_dir: Optional[str] = None,
    concurrency: int = 10,
) -> Optional[List[Dict[str, Any]]]:
    """Discovers tdata folders under target, verifies all accounts, prints boxed results, and exports reports."""
    search_root = os.path.abspath(target)
    inner_w = get_box_width() - 4
    if not os.path.exists(search_root):
        draw_box(
            "INVALID TARGET",
            [format_kv_line("Error", f"Target path does not exist: {search_root}", inner_w, value_color=TG_RED)],
            border_color=TG_RED,
            title_color=f"{BOLD}{TG_RED}",
        )
        print()
        return None

    print()
    with dots12_loader("Scanning workspace for tdata folders..."):
        tdata_folders = discover_tdata_folders(search_root)

    if not tdata_folders:
        print(f"  {TG_YELLOW}{BOLD}!{RESET} {TG_YELLOW}0 tdata folder(s) found{RESET} {DIM}({search_root}){RESET}\n")
        draw_box(
            "NO TDATA FOLDERS FOUND",
            [
                format_kv_line("Location", search_root, inner_w, value_color=WHITE_BOLD),
                format_kv_line("Hint", "Ensure target directory contains valid key_data / key_datas.", inner_w, value_color=TG_MUTED),
            ],
            border_color=TG_YELLOW,
            title_color=f"{BOLD}{TG_YELLOW}",
        )
        print()
        return []

    worker_count = max(1, min(concurrency, len(tdata_folders)))
    print(f"  {TG_GREEN}{BOLD}✓{RESET} {BOLD}{len(tdata_folders)} tdata folder(s) found{RESET} {DIM}({search_root}){RESET}\n")
    draw_box(
        "SCAN INITIALIZED",
        [
            format_kv_line("Location", search_root, inner_w, value_color=WHITE_BOLD),
            format_kv_line("Queue", f"{len(tdata_folders)} tdata folder(s) ready", inner_w, value_color=TG_GREEN),
            format_kv_line("Timeout", f"{timeout}s per session", inner_w, value_color=WHITE_BOLD),
            format_kv_line("Concurrency", f"{worker_count} worker(s)", inner_w, value_color=TG_SKY),
        ],
        border_color=TG_PRIMARY,
        title_color=f"{BOLD}{TG_SKY}",
    )
    print()

    all_results: List[Optional[Dict[str, Any]]] = [None] * len(tdata_folders)
    completed = 0
    active_count = 0
    twofa_on_count = 0
    twofa_off_count = 0
    dead_count = 0
    error_count = 0
    started_at = time.monotonic()

    sem = asyncio.Semaphore(worker_count)
    auth_key_locks: Dict[bytes, asyncio.Lock] = {}

    async def _scan_one(pos: int, folder_path: str) -> Tuple[int, Dict[str, Any]]:
        async with sem:
            res = await process_tdata_folder(
                folder_path,
                timeout=timeout,
                passcode=passcode,
                export_session_dir=export_dir,
                auth_key_locks=auth_key_locks,
            )
            return pos, res

    spinner = AsyncSpinner(
        lambda: (
            f"[{completed}/{len(tdata_folders)}] Verifying tdata sessions... "
            f"(Active: {active_count} | Dead: {dead_count} | Failed: {error_count})"
        )
    )
    spinner.start()
    try:
        tasks = [asyncio.create_task(_scan_one(i, path)) for i, path in enumerate(tdata_folders)]
        for fut in asyncio.as_completed(tasks):
            pos, res = await fut
            all_results[pos] = res
            completed += 1
            spinner.pause()
            a_inc, on_inc, off_inc, d_inc, e_inc = _print_folder_box(
                res, completed, len(tdata_folders), search_root=search_root
            )
            print()
            active_count += a_inc
            twofa_on_count += on_inc
            twofa_off_count += off_inc
            dead_count += d_inc
            error_count += e_inc
            spinner.resume()
    finally:
        spinner.stop()

    final_results: List[Dict[str, Any]] = [r for r in all_results if r is not None]
    _print_summary_box(
        len(tdata_folders),
        active_count,
        twofa_on_count,
        twofa_off_count,
        dead_count,
        error_count,
        time.monotonic() - started_at,
    )

    if json_file or csv_file or txt_file:
        export_reports(
            final_results,
            json_path=json_file,
            csv_path=csv_file,
            txt_path=txt_file,
            search_root=search_root,
        )

    return final_results


def get_non_active_tdata_paths(results: List[Dict[str, Any]]) -> List[str]:
    """Return folder paths from scan results that have no ACTIVE account."""
    non_active: List[str] = []
    for r in results:
        if not r.get("success"):
            non_active.append(r["path"])
            continue
        has_active = any(acc.get("status") == "ACTIVE" for acc in r.get("accounts", []))
        if not has_active:
            non_active.append(r["path"])
    return non_active


def delete_tdata_folders(paths: List[str], search_root: Optional[str] = None) -> Tuple[int, int]:
    """Delete the given tdata folders (and empty wrapper parents) and return (deleted, failed)."""
    abs_root = os.path.abspath(search_root) if search_root else None
    deleted = 0
    failed = 0
    for path in paths:
        try:
            if os.path.isdir(path):
                shutil.rmtree(path)
                deleted += 1
                parent = os.path.dirname(os.path.abspath(path))
                if abs_root and parent != abs_root and os.path.isdir(parent) and not os.listdir(parent):
                    os.rmdir(parent)
        except OSError:
            failed += 1
    return deleted, failed


async def main():
    parser = argparse.ArgumentParser(
        description="Telegram tdata Bulk Scanner & Auditor",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  ./check_tdata.py /workspaces/vps/telegram-tdata         # Scans all 162 sessions with 4s timeout
  ./check_tdata.py /workspaces/vps/telegram-tdata --timeout 2.5   # Faster scanning
  ./check_tdata.py /workspaces/vps/telegram-tdata --csv report.csv
        """
    )
    parser.add_argument(
        "target",
        nargs="?",
        default=".",
        help="Root directory to scan recursively, or path to a specific tdata folder."
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=4.0,
        help="Connection timeout in seconds per session (default: 4.0s) to prevent hanging on dead sessions."
    )
    parser.add_argument(
        "--passcode",
        default=None,
        help="Local Telegram passcode if accounts are passcode-locked."
    )
    parser.add_argument(
        "--json",
        dest="json_file",
        default=None,
        help="File path to save full results as JSON."
    )
    parser.add_argument(
        "--csv",
        dest="csv_file",
        default=None,
        help="File path to save results as CSV."
    )
    parser.add_argument(
        "--txt",
        dest="txt_file",
        default=None,
        help="File path to save structured TXT report."
    )
    parser.add_argument(
        "--export-sessions",
        dest="export_dir",
        default=None,
        help="Directory to save converted Telethon .session files for active accounts."
    )
    parser.add_argument(
        "-c", "--concurrency",
        type=int,
        default=10,
        help="Maximum number of tdata folders to verify concurrently (default: 10)."
    )

    args = parser.parse_args()

    results = await run_scan(
        target=args.target,
        timeout=args.timeout,
        passcode=args.passcode,
        json_file=args.json_file,
        csv_file=args.csv_file,
        txt_file=args.txt_file,
        export_dir=args.export_dir,
        concurrency=args.concurrency,
    )
    if results is None:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
