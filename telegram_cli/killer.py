"""Kill (log out) Telegram sessions from decrypted tdata folders."""

import asyncio
import os
import shutil
from typing import Any, Dict, List, Optional, Tuple

from telethon.errors import (
    AuthKeyUnregisteredError,
    FloodWaitError,
    SessionPasswordNeededError,
    SessionRevokedError,
    UserDeactivatedError,
)
from telethon.tl.functions.account import GetPasswordRequest

from check_tdata import (
    _truncate,
    build_account_client,
    discover_tdata_folders,
    read_tdata_folder,
)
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

VALID_2FA_FILTERS = ("2fa-on", "2fa-off", "all")


def find_tdata_folders_by_root(workspace_root: str) -> List[Tuple[str, int]]:
    """
    Group discovered tdata folders by top-level directory under workspace_root.
    Returns a sorted list of (relative_folder, tdata_count) pairs.
    """
    root = os.path.abspath(workspace_root)
    tdata_folders = discover_tdata_folders(root)
    if not tdata_folders:
        return []

    counts: Dict[str, int] = {}
    for path in tdata_folders:
        rel = os.path.relpath(path, root)
        if rel == ".":
            top = "."
        else:
            top = rel.split(os.sep)[0]
        counts[top] = counts.get(top, 0) + 1

    items = sorted(counts.items(), key=lambda kv: (kv[0] == ".", kv[0]))
    if len(items) > 1 and "." not in counts:
        items.append((".", len(tdata_folders)))
    return items


async def kill_single_account(
    index: int,
    account: Any,
    timeout: float = 6.0,
    twofa_filter: str = "2fa-on",
) -> Dict[str, Any]:
    """Connect an account from tdata, optionally check 2FA, and terminate its session via log_out()."""
    if twofa_filter not in VALID_2FA_FILTERS:
        raise ValueError(f"Invalid 2FA filter '{twofa_filter}'. Choose from {VALID_2FA_FILTERS}.")

    res: Dict[str, Any] = {
        "account_index": index,
        "status": "UNKNOWN",
        "phone": "-",
        "username": "-",
        "details": "",
    }

    client, err_status, err_details = build_account_client(account, timeout=timeout)
    if client is None:
        res["status"] = err_status or "ERROR"
        res["details"] = err_details or "Invalid session"
        return res

    try:
        await asyncio.wait_for(client.connect(), timeout=timeout)
        is_auth = await asyncio.wait_for(client.is_user_authorized(), timeout=timeout)
        if not is_auth:
            res["status"] = "ALREADY_DEAD"
            res["details"] = "Already logged out or unauthorized"
            return res

        me = await asyncio.wait_for(client.get_me(), timeout=timeout)
        if me is not None:
            res["phone"] = f"+{me.phone}" if getattr(me, "phone", None) else f"ID:{me.id}"
            res["username"] = f"@{me.username}" if getattr(me, "username", None) else "-"

        if twofa_filter != "all":
            pw = await asyncio.wait_for(client(GetPasswordRequest()), timeout=timeout)
            has_2fa = bool(getattr(pw, "has_password", False))
            if twofa_filter == "2fa-on" and not has_2fa:
                res["status"] = "SKIPPED"
                res["details"] = "2FA is OFF (skipped)"
                return res
            if twofa_filter == "2fa-off" and has_2fa:
                res["status"] = "SKIPPED"
                res["details"] = "2FA is ON (skipped)"
                return res

        logged_out = await asyncio.wait_for(client.log_out(), timeout=timeout)
        if logged_out:
            res["status"] = "KILLED"
            res["details"] = "Session terminated (logged out)"
        else:
            res["status"] = "FAILED"
            res["details"] = "LogOut request failed"

    except FloodWaitError as e:
        res["status"] = "FLOOD_WAIT"
        res["details"] = f"Wait {e.seconds}s"
    except (asyncio.TimeoutError, TimeoutError):
        res["status"] = "TIMEOUT"
        res["details"] = "Connection timed out"
    except UserDeactivatedError:
        res["status"] = "BANNED"
        res["details"] = "Account banned/deleted"
    except (AuthKeyUnregisteredError, SessionRevokedError):
        res["status"] = "ALREADY_DEAD"
        res["details"] = "Session already revoked"
    except SessionPasswordNeededError:
        res["status"] = "2FA_LOCKED"
        res["details"] = "2FA password required"
    except OSError as e:
        res["status"] = "NETWORK_ERROR"
        res["details"] = f"Network failed: {e}"
    except Exception as e:
        res["status"] = "ERROR"
        res["details"] = str(e)
    finally:
        try:
            if client.is_connected():
                await client.disconnect()
        except Exception:
            pass

    return res


async def run_kill(
    target_dir: str = ".",
    timeout: float = 6.0,
    passcode: Optional[str] = None,
    delete_local: bool = False,
    twofa_filter: str = "2fa-on",
    limit: Optional[int] = None,
) -> int:
    """Discover all tdata accounts inside target_dir, filter by 2FA, log them out, and render boxed results."""
    inner_w = get_box_width() - 4
    if twofa_filter not in VALID_2FA_FILTERS:
        draw_box(
            "INVALID 2FA FILTER",
            [format_kv_line("Error", f"Invalid 2FA filter '{twofa_filter}'. Choose: {', '.join(VALID_2FA_FILTERS)}", inner_w, value_color=TG_RED)],
            border_color=TG_RED,
            title_color=f"{BOLD}{TG_RED}",
        )
        print()
        return 1
    if limit is not None and limit < 1:
        draw_box(
            "INVALID LIMIT",
            [format_kv_line("Error", f"Invalid limit '{limit}'. Must be >= 1 or None (all).", inner_w, value_color=TG_RED)],
            border_color=TG_RED,
            title_color=f"{BOLD}{TG_RED}",
        )
        print()
        return 1

    search_root = os.path.abspath(target_dir)
    if not os.path.isdir(search_root):
        draw_box(
            "INVALID FOLDER",
            [format_kv_line("Error", f"Folder does not exist: {search_root}", inner_w, value_color=TG_RED)],
            border_color=TG_RED,
            title_color=f"{BOLD}{TG_RED}",
        )
        print()
        return 1

    print()
    with dots12_loader("Scanning workspace for tdata folders..."):
        tdata_folders = discover_tdata_folders(search_root)

    if not tdata_folders:
        print(f"  {TG_YELLOW}{BOLD}!{RESET} {TG_YELLOW}0 tdata folder(s) found{RESET} {DIM}({search_root}){RESET}\n")
        draw_box(
            "NO TDATA FOLDERS FOUND",
            [format_kv_line("Location", search_root, inner_w, value_color=WHITE_BOLD)],
            border_color=TG_YELLOW,
            title_color=f"{BOLD}{TG_YELLOW}",
        )
        print()
        return 1

    filter_label = {"2fa-on": "2FA ON only", "2fa-off": "2FA OFF only", "all": "All sessions"}[twofa_filter]
    limit_label = f"max {limit}" if limit is not None else "all"
    print(f"  {TG_GREEN}{BOLD}✓{RESET} {BOLD}{len(tdata_folders)} tdata folder(s) found{RESET} {DIM}({search_root}){RESET}\n")
    draw_box(
        "KILL INITIALIZED",
        [
            format_kv_line("Location", search_root, inner_w, value_color=WHITE_BOLD),
            format_kv_line("Filter", f"{filter_label}  |  Limit: {limit_label}", inner_w, value_color=TG_SKY),
            format_kv_line("Delete Local", "Yes" if delete_local else "No", inner_w, value_color=TG_YELLOW if delete_local else TG_MUTED),
            format_kv_line("Queue", f"{len(tdata_folders)} tdata folder(s)", inner_w, value_color=TG_GREEN),
        ],
        border_color=TG_PRIMARY,
        title_color=f"{BOLD}{TG_SKY}",
    )
    print()

    completed = 0
    killed_count = 0
    skipped_count = 0
    dead_count = 0
    failed_count = 0

    spinner = AsyncSpinner(
        lambda: (
            f"[{completed}/{len(tdata_folders)}] Killing sessions... "
            f"(Killed: {killed_count} | Skipped: {skipped_count} | Dead: {dead_count} | Failed: {failed_count})"
        )
    )
    spinner.start()
    try:
        for path in tdata_folders:
            if limit is not None and killed_count >= limit:
                break

            rel_path = os.path.relpath(path, search_root)
            short_path = truncate_plain(rel_path, 42)
            parsed, err = read_tdata_folder(path, passcode=passcode)
            completed += 1

            if parsed is None:
                failed_count += 1
                spinner.pause()
                draw_box(
                    f"[{completed}/{len(tdata_folders)}] {short_path} — FAILED",
                    [
                        format_kv_line("Status", "FAILED", inner_w, value_color=TG_RED),
                        format_kv_line("Details", err or "Read error", inner_w, value_color=TG_RED),
                        format_kv_line("Path", rel_path, inner_w, value_color=TG_MUTED),
                    ],
                    border_color=TG_RED,
                    title_color=f"{BOLD}{TG_RED}",
                )
                print()
                spinner.resume()
                continue

            keep_local_folder = False
            for acc_idx, account in parsed.accounts.items():
                if limit is not None and killed_count >= limit:
                    keep_local_folder = True
                    break

                res = await kill_single_account(
                    acc_idx,
                    account,
                    timeout=timeout,
                    twofa_filter=twofa_filter,
                )
                status = res["status"]

                if status == "KILLED":
                    killed_count += 1
                    border_col, status_col = TG_GREEN, TG_GREEN
                elif status == "SKIPPED":
                    skipped_count += 1
                    keep_local_folder = True
                    border_col, status_col = TG_YELLOW, TG_YELLOW
                elif status in ("ALREADY_DEAD", "BANNED", "UNAUTHENTICATED"):
                    dead_count += 1
                    border_col, status_col = TG_SKY, TG_SKY
                elif status in ("TIMEOUT", "FLOOD_WAIT"):
                    failed_count += 1
                    keep_local_folder = True
                    border_col, status_col = TG_YELLOW, TG_YELLOW
                else:
                    failed_count += 1
                    keep_local_folder = True
                    border_col, status_col = TG_RED, TG_RED

                spinner.pause()
                draw_box(
                    f"[{completed}/{len(tdata_folders)}] {short_path} — {status}",
                    [
                        format_kv_line("Status", status, inner_w, value_color=status_col),
                        format_kv_line("Phone", res["phone"], inner_w, value_color=WHITE_BOLD),
                        format_kv_line("Username", res["username"], inner_w, value_color=TG_SKY),
                        format_kv_line("Details", res["details"], inner_w, value_color=WHITE_BOLD),
                        format_kv_line("Path", rel_path, inner_w, value_color=TG_MUTED),
                    ],
                    border_color=border_col,
                    title_color=f"{BOLD}{status_col}",
                )
                print()
                spinner.resume()
                await asyncio.sleep(0.05)

            if delete_local and not keep_local_folder:
                shutil.rmtree(path, ignore_errors=True)
    finally:
        spinner.stop()

    total_accounts = killed_count + skipped_count + dead_count + failed_count
    draw_box(
        "KILL SUMMARY",
        [
            format_kv_line("Total", str(total_accounts), inner_w, value_color=WHITE_BOLD),
            format_kv_line("Killed", str(killed_count), inner_w, value_color=TG_GREEN),
            format_kv_line("Skipped", str(skipped_count), inner_w, value_color=TG_YELLOW),
            format_kv_line("Already Dead", str(dead_count), inner_w, value_color=TG_SKY),
            format_kv_line("Failed", str(failed_count), inner_w, value_color=TG_RED if failed_count else TG_MUTED),
        ],
        border_color=TG_PRIMARY,
        title_color=f"{BOLD}{TG_SKY}",
    )
    print()
    return 0
