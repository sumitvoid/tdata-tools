"""Fast multithreaded bulk messenger for group chats and user DMs using tdata sessions."""

import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from telethon.errors import (
    AuthKeyUnregisteredError,
    ChannelPrivateError,
    ChatAdminRequiredError,
    ChatWriteForbiddenError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    PeerFloodError,
    SessionPasswordNeededError,
    SessionRevokedError,
    SlowModeWaitError,
    UserAlreadyParticipantError,
    UserDeactivatedError,
    UserIsBlockedError,
    UserNotParticipantError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
    UserPrivacyRestrictedError,
)
from telethon.tl import types
from telethon.tl.functions.channels import GetFullChannelRequest, JoinChannelRequest
from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest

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
from telegram_cli.joiner import parse_join_target

TARGET_SPLIT_RE = re.compile(r"[,\s]+")
MAX_REPEAT_COUNT = 10_000
FATAL_ACCOUNT_STATUSES = {"PEER_FLOOD", "BANNED", "REVOKED", "2FA_LOCKED", "UNAUTHORIZED"}


def parse_bulk_targets(raw_targets: str) -> List[Tuple[str, str]]:
    """
    Parse one or more comma/whitespace-separated Telegram links or @usernames.
    Returns a deduplicated list of ('invite'|'public', value) tuples.
    """
    text = (raw_targets or "").strip()
    if not text:
        raise ValueError("Target link or @username cannot be empty.")

    tokens = [tok for tok in TARGET_SPLIT_RE.split(text) if tok]
    if not tokens:
        raise ValueError("Target link or @username cannot be empty.")

    parsed: List[Tuple[str, str]] = []
    seen = set()
    for tok in tokens:
        item = parse_join_target(tok)
        if item not in seen:
            seen.add(item)
            parsed.append(item)
    return parsed


def format_target_label(target_type: str, target_value: str) -> str:
    """Format a parsed target for human-readable table output."""
    if target_type == "invite":
        return f"+{target_value}"
    return f"@{target_value}"


async def resolve_send_entity(
    client,
    target_type: str,
    target_value: str,
    timeout: float,
) -> Tuple[Any, Optional[str]]:
    """
    Resolve a target (public @username/link or private invite) to a sendable entity.
    If the resolved entity is a broadcast channel with a linked discussion group (GC),
    automatically switch to that linked group chat and return its display label.
    """
    if target_type == "invite":
        try:
            updates = await asyncio.wait_for(
                client(ImportChatInviteRequest(target_value)),
                timeout=timeout,
            )
            entity = updates.chats[0]
        except UserAlreadyParticipantError:
            invite_info = await asyncio.wait_for(
                client(CheckChatInviteRequest(target_value)),
                timeout=timeout,
            )
            entity = invite_info.chat
    else:
        entity = await asyncio.wait_for(client.get_entity(target_value), timeout=timeout)

    linked_label: Optional[str] = None
    if isinstance(entity, types.Channel) and getattr(entity, "broadcast", False):
        full = await asyncio.wait_for(client(GetFullChannelRequest(entity)), timeout=timeout)
        linked_chat_id = getattr(getattr(full, "full_chat", None), "linked_chat_id", None)
        if linked_chat_id:
            linked_chat = next(
                (c for c in getattr(full, "chats", []) if getattr(c, "id", None) == linked_chat_id),
                None,
            )
            if linked_chat is None:
                linked_chat = await asyncio.wait_for(client.get_entity(linked_chat_id), timeout=timeout)
            entity = linked_chat
            uname = getattr(linked_chat, "username", None)
            linked_label = f"@{uname}" if uname else (getattr(linked_chat, "title", None) or str(linked_chat_id))

    return entity, linked_label


async def _send_to_entity(
    client,
    entity: Any,
    message: str,
    timeout: float,
) -> None:
    """Send a message to a resolved entity, auto-joining public groups if required."""
    try:
        await asyncio.wait_for(client.send_message(entity, message), timeout=timeout)
    except (ChatWriteForbiddenError, UserNotParticipantError):
        if isinstance(entity, types.Channel):
            await asyncio.wait_for(client(JoinChannelRequest(entity)), timeout=timeout)
            await asyncio.wait_for(client.send_message(entity, message), timeout=timeout)
        else:
            raise


def _classify_send_error(exc: Exception) -> Tuple[str, str]:
    """Map Telethon/network exceptions to a concise (status, details) pair."""
    if isinstance(exc, FloodWaitError):
        return "FLOOD_WAIT", f"Wait {exc.seconds}s"
    if isinstance(exc, SlowModeWaitError):
        return "SLOW_MODE", f"Slow mode {exc.seconds}s"
    if isinstance(exc, PeerFloodError):
        return "PEER_FLOOD", "Account limited (PeerFlood)"
    if isinstance(exc, UserPrivacyRestrictedError):
        return "PRIVACY", "User privacy restricts DMs"
    if isinstance(exc, UserIsBlockedError):
        return "BLOCKED", "Blocked by target user"
    if isinstance(exc, ChatWriteForbiddenError):
        return "FORBIDDEN", "Cannot write in this chat"
    if isinstance(exc, ChatAdminRequiredError):
        return "ADMIN_ONLY", "Admin rights required"
    if isinstance(
        exc,
        (
            InviteHashExpiredError,
            InviteHashInvalidError,
            UsernameInvalidError,
            UsernameNotOccupiedError,
            ValueError,
        ),
    ):
        return "INVALID_TARGET", "Invalid or nonexistent target"
    if isinstance(exc, ChannelPrivateError):
        return "PRIVATE", "Private chat or banned"
    if isinstance(exc, UserDeactivatedError):
        return "BANNED", "Account banned/deleted"
    if isinstance(exc, (AuthKeyUnregisteredError, SessionRevokedError)):
        return "REVOKED", "Session revoked"
    if isinstance(exc, SessionPasswordNeededError):
        return "2FA_LOCKED", "2FA password required"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "TIMEOUT", "Connection/send timed out"
    if isinstance(exc, OSError):
        return "NETWORK_ERROR", f"Network failed: {exc}"
    return "ERROR", str(exc)


async def bulk_send_single_account(
    index: int,
    account,
    targets: List[Tuple[str, str]],
    message: str,
    timeout: float = 8.0,
    repeat: int = 1,
    client_factory: Optional[Callable[..., Tuple[Any, Optional[str], Optional[str]]]] = None,
) -> List[Dict[str, Any]]:
    """Connect one tdata account and send `message` to each target `repeat` times."""
    factory = client_factory or build_account_client
    client, err_status, err_details = factory(account, timeout=timeout)
    if client is None:
        return [
            {
                "account_index": index,
                "target": format_target_label(t_type, t_val),
                "status": err_status or "ERROR",
                "phone": "-",
                "username": "-",
                "details": err_details or "Invalid session",
                "sent_count": 0,
                "failed_count": repeat,
            }
            for t_type, t_val in targets
        ]

    phone = "-"
    username = "-"
    stats: Dict[Tuple[str, str], Dict[str, Any]] = {
        (t_type, t_val): {"sent": 0, "failed": 0, "last_status": "", "last_details": ""}
        for t_type, t_val in targets
    }

    try:
        await asyncio.wait_for(client.connect(), timeout=timeout)
        is_auth = await asyncio.wait_for(client.is_user_authorized(), timeout=timeout)
        if not is_auth:
            return [
                {
                    "account_index": index,
                    "target": format_target_label(t_type, t_val),
                    "status": "UNAUTHORIZED",
                    "phone": "-",
                    "username": "-",
                    "details": "Session expired or logged out",
                    "sent_count": 0,
                    "failed_count": repeat,
                }
                for t_type, t_val in targets
            ]

        me = await asyncio.wait_for(client.get_me(), timeout=timeout)
        phone = f"+{me.phone}" if getattr(me, "phone", None) else f"ID:{me.id}"
        username = f"@{me.username}" if getattr(me, "username", None) else "-"

        resolved_entities: Dict[Tuple[str, str], Any] = {}
        target_labels: Dict[Tuple[str, str], str] = {}
        for t_type, t_val in targets:
            base_label = format_target_label(t_type, t_val)
            try:
                entity, linked_label = await resolve_send_entity(client, t_type, t_val, timeout=timeout)
                resolved_entities[(t_type, t_val)] = entity
                target_labels[(t_type, t_val)] = f"{base_label}->{linked_label}" if linked_label else base_label
            except Exception as exc:
                status, details = _classify_send_error(exc)
                entry = stats[(t_type, t_val)]
                entry["failed"] = repeat
                entry["last_status"] = status
                entry["last_details"] = details
                target_labels[(t_type, t_val)] = base_label

        active_targets = [t for t in targets if t in resolved_entities]
        account_halted = False
        for round_idx in range(repeat):
            if account_halted or not active_targets:
                break
            for t_key in active_targets:
                entry = stats[t_key]
                try:
                    await _send_to_entity(client, resolved_entities[t_key], message, timeout=timeout)
                    entry["sent"] += 1
                except Exception as exc:
                    status, details = _classify_send_error(exc)
                    entry["failed"] += 1
                    entry["last_status"] = status
                    entry["last_details"] = details
                    if status in FATAL_ACCOUNT_STATUSES:
                        remaining = repeat - round_idx - 1
                        if remaining > 0:
                            entry["failed"] += remaining
                        account_halted = True
                        break
    except Exception as exc:
        status, details = _classify_send_error(exc)
        return [
            {
                "account_index": index,
                "target": format_target_label(t_type, t_val),
                "status": status,
                "phone": phone,
                "username": username,
                "details": details,
                "sent_count": 0,
                "failed_count": repeat,
            }
            for t_type, t_val in targets
        ]
    finally:
        try:
            if client.is_connected():
                await client.disconnect()
        except Exception:
            pass

    results: List[Dict[str, Any]] = []
    for target_idx, (t_type, t_val) in enumerate(targets):
        entry = stats[(t_type, t_val)]
        sent = entry["sent"]
        failed = entry["failed"]
        if sent == repeat:
            status = "SENT"
            details = "Message delivered" if repeat == 1 else f"Sent {sent}/{repeat}"
        elif sent > 0:
            status = "PARTIAL"
            details = f"{sent}/{repeat} ({entry['last_details']})"
        else:
            status = entry["last_status"] or "ERROR"
            details = entry["last_details"] or "Send failed"

        results.append(
            {
                "account_index": index,
                "target_index": target_idx,
                "target": target_labels.get((t_type, t_val), format_target_label(t_type, t_val)),
                "status": status,
                "phone": phone,
                "username": username,
                "details": details,
                "sent_count": sent,
                "failed_count": failed,
            }
        )

    return results


async def _run_folder_accounts(
    parsed,
    targets: List[Tuple[str, str]],
    message: str,
    timeout: float,
    repeat: int = 1,
) -> List[Dict[str, Any]]:
    """Run all accounts inside a single parsed tdata folder concurrently."""
    tasks = [
        bulk_send_single_account(
            acc_idx,
            account,
            targets,
            message,
            timeout=timeout,
            repeat=repeat,
        )
        for acc_idx, account in parsed.accounts.items()
    ]
    nested = await asyncio.gather(*tasks)
    return [row for group in nested for row in group]


def _probe_tdata_folder_sync(
    path: str,
    targets: List[Tuple[str, str]],
    message: str,
    timeout: float = 8.0,
    passcode: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], List[Tuple[str, int, Any, List[Tuple[str, str]]]]]:
    """
    Phase 1 worker: decrypt one tdata folder, send 1 probe message per account/target,
    and return (result_rows, selected_accounts_with_working_targets).
    """
    parsed, err = read_tdata_folder(path, passcode=passcode)
    if parsed is None:
        return (
            [
                {
                    "path": path,
                    "account_index": 0,
                    "target": format_target_label(targets[0][0], targets[0][1]),
                    "status": "FAILED",
                    "phone": "-",
                    "username": "-",
                    "details": err or "Read error",
                    "sent_count": 0,
                    "failed_count": 1,
                }
            ],
            [],
        )

    rows = asyncio.run(_run_folder_accounts(parsed, targets, message, timeout, repeat=1))
    selected: List[Tuple[str, int, Any, List[Tuple[str, str]]]] = []

    by_acc: Dict[int, List[Tuple[str, str]]] = {}
    for row in rows:
        row["path"] = path
        if row.get("sent_count", 0) > 0:
            acc_idx = row["account_index"]
            target_idx = row.get("target_index")
            if target_idx is not None:
                by_acc.setdefault(acc_idx, []).append(targets[target_idx])

    for acc_idx, ok_targets in by_acc.items():
        if acc_idx in parsed.accounts and ok_targets:
            selected.append((path, acc_idx, parsed.accounts[acc_idx], ok_targets))

    return rows, selected


def _run_selected_account_sync(
    path: str,
    acc_idx: int,
    account: Any,
    targets: List[Tuple[str, str]],
    message: str,
    timeout: float,
    repeat: int,
) -> List[Dict[str, Any]]:
    """Phase 2 worker: run remaining `repeat` sends for a single auto-selected account."""
    rows = asyncio.run(
        bulk_send_single_account(
            acc_idx,
            account,
            targets,
            message,
            timeout=timeout,
            repeat=repeat,
        )
    )
    for row in rows:
        row["path"] = path
    return rows


def _tally_bulk_rows(rows: List[Dict[str, Any]], default_fail_count: int = 1) -> Tuple[int, int]:
    """Return (sent_delta, failed_delta) for a batch of bulk send result rows."""
    sent_delta = 0
    failed_delta = 0
    for res in rows:
        status = res["status"]
        sent_delta += res.get("sent_count", 1 if status == "SENT" else 0)
        failed_delta += res.get("failed_count", 0 if status == "SENT" else default_fail_count)
    return sent_delta, failed_delta


def run_bulk(
    raw_targets: str,
    message: str,
    target_dir: str = ".",
    workers: int = 10,
    timeout: float = 8.0,
    passcode: Optional[str] = None,
    repeat: int = 1,
) -> int:
    """Discover workspace tdata accounts and send `message` in parallel across worker threads."""
    inner_w = get_box_width() - 4
    try:
        targets = parse_bulk_targets(raw_targets)
    except ValueError as exc:
        draw_box(
            "INVALID BULK TARGETS",
            [format_kv_line("Error", str(exc), inner_w, value_color=TG_RED)],
            border_color=TG_RED,
            title_color=f"{BOLD}{TG_RED}",
        )
        print()
        return 1

    msg_text = (message or "").strip()
    if not msg_text:
        draw_box(
            "INVALID MESSAGE",
            [format_kv_line("Error", "Message cannot be empty.", inner_w, value_color=TG_RED)],
            border_color=TG_RED,
            title_color=f"{BOLD}{TG_RED}",
        )
        print()
        return 1

    if workers < 1:
        draw_box(
            "INVALID WORKERS",
            [format_kv_line("Error", "Workers must be at least 1.", inner_w, value_color=TG_RED)],
            border_color=TG_RED,
            title_color=f"{BOLD}{TG_RED}",
        )
        print()
        return 1

    if not (1 <= repeat <= MAX_REPEAT_COUNT):
        draw_box(
            "INVALID REPEAT",
            [format_kv_line("Error", f"Repeat count must be between 1 and {MAX_REPEAT_COUNT}.", inner_w, value_color=TG_RED)],
            border_color=TG_RED,
            title_color=f"{BOLD}{TG_RED}",
        )
        print()
        return 1

    search_root = os.path.abspath(target_dir)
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

    effective_workers = min(workers, len(tdata_folders))
    target_summary = ", ".join(format_target_label(t, v) for t, v in targets)
    print(f"  {TG_GREEN}{BOLD}✓{RESET} {BOLD}{len(tdata_folders)} tdata folder(s) found{RESET} {DIM}({search_root}){RESET}\n")
    draw_box(
        "BULK INITIALIZED",
        [
            format_kv_line("Targets", target_summary, inner_w, value_color=TG_SKY),
            format_kv_line("Queue", f"{len(tdata_folders)} tdata folder(s)", inner_w, value_color=TG_GREEN),
            format_kv_line("Repeat", f"{repeat}x per target", inner_w, value_color=WHITE_BOLD),
            format_kv_line("Workers", f"{effective_workers} thread(s)", inner_w, value_color=TG_SKY),
        ],
        border_color=TG_PRIMARY,
        title_color=f"{BOLD}{TG_SKY}",
    )
    print()

    started_at = time.perf_counter()
    completed_p1 = 0
    sent_count = 0
    failed_count = 0
    selected_accounts: List[Tuple[str, int, Any, List[Tuple[str, str]]]] = []

    spinner = AsyncSpinner(
        lambda: (
            f"[{completed_p1}/{len(tdata_folders)}] Sending bulk messages... "
            f"(Sent: {sent_count} | Failed: {failed_count})"
        )
    )
    spinner.start()
    try:
        with ThreadPoolExecutor(max_workers=effective_workers) as pool:
            futures = [
                pool.submit(
                    _probe_tdata_folder_sync,
                    path,
                    targets,
                    msg_text,
                    timeout,
                    passcode,
                )
                for path in tdata_folders
            ]

            for future in as_completed(futures):
                try:
                    rows, folder_selected = future.result()
                except Exception:
                    rows = [{"status": "ERROR", "sent_count": 0, "failed_count": 1}]
                    folder_selected = []

                completed_p1 += 1
                selected_accounts.extend(folder_selected)
                s_delta, f_delta = _tally_bulk_rows(rows, default_fail_count=1)
                sent_count += s_delta
                failed_count += f_delta
    finally:
        spinner.stop()

    if repeat > 1 and selected_accounts:
        remaining_runs = repeat - 1
        phase2_workers = min(workers, len(selected_accounts))
        completed_p2 = 0
        p2_spinner = AsyncSpinner(
            lambda: (
                f"[{completed_p2}/{len(selected_accounts)}] Running remaining {remaining_runs}x... "
                f"(Sent: {sent_count} | Failed: {failed_count})"
            )
        )
        p2_spinner.start()
        try:
            with ThreadPoolExecutor(max_workers=phase2_workers) as pool:
                phase2_futures = [
                    pool.submit(
                        _run_selected_account_sync,
                        path,
                        acc_idx,
                        account,
                        ok_targets,
                        msg_text,
                        timeout,
                        remaining_runs,
                    )
                    for path, acc_idx, account, ok_targets in selected_accounts
                ]

                for future in as_completed(phase2_futures):
                    try:
                        rows = future.result()
                    except Exception:
                        rows = [{"status": "ERROR", "sent_count": 0, "failed_count": remaining_runs}]

                    completed_p2 += 1
                    s_delta, f_delta = _tally_bulk_rows(rows, default_fail_count=remaining_runs)
                    sent_count += s_delta
                    failed_count += f_delta
        finally:
            p2_spinner.stop()

    elapsed = time.perf_counter() - started_at
    total = sent_count + failed_count
    draw_box(
        "BULK SUMMARY",
        [
            format_kv_line("Total", str(total), inner_w, value_color=WHITE_BOLD),
            format_kv_line("Sent", str(sent_count), inner_w, value_color=TG_GREEN),
            format_kv_line("Failed", str(failed_count), inner_w, value_color=TG_RED if failed_count else TG_MUTED),
            format_kv_line("Selected IDs", str(len(selected_accounts)), inner_w, value_color=TG_SKY),
            format_kv_line("Repeat", f"{repeat}x  |  {effective_workers} worker(s)", inner_w, value_color=WHITE_BOLD),
            format_kv_line("Elapsed", f"{elapsed:.2f}s", inner_w, value_color=TG_SKY),
        ],
        border_color=TG_PRIMARY,
        title_color=f"{BOLD}{TG_SKY}",
    )
    print()
    return 0
