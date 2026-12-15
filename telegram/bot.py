"""Private Telegram transport with durable incoming messages and outgoing reports."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from telegram.api import Telegram, TelegramError
from telegram.storage import connect, setting, put, queue_report
from database.errors import StorageError
from gateway.commands import dispatch
from telegram.commands import menu
from gateway import access
from telegram.updates import handle_update
from telegram.storage import private_destination
from telegram.delivery import deliver_one


STATUS = "Telegram is connected. The AI worker is not connected yet."


def engine_ready(db, now=None):
    return (setting(db, "engine_state") in ("chat", "gateway")
            and (time.time() if now is None else now) - float(setting(db, "engine_heartbeat", "0")) < 180)


def status_text(db):
    if engine_ready(db):
        return "Developer gateway connected. Use /help for tasks and stand diagnostics. Use /status for coding availability."
    return STATUS


def refresh_typing(db, api, next_refresh=None, now=None):
    from telegram.groups import request_target
    rows = db.execute("""SELECT chat_id, requested_by, update_id FROM inbox
                         WHERE status IN ('queued','running') AND cancel_requested=0
                         ORDER BY created_at, update_id""").fetchall()
    if not rows or not engine_ready(db):
        return {}
    now = time.monotonic() if now is None else now
    previous = next_refresh or {}
    deadlines = {}
    for chat, actor, uid in rows:
        chat = int(chat or setting(db, 'owner'))
        if chat in deadlines:
            continue
        if chat < 0:
            if not request_target(db, chat, actor, uid):
                continue
        elif not private_destination(db, chat):
            continue
        if previous.get(chat, 0) > now:
            deadlines[chat] = previous[chat]
            continue
        try:
            api.call('sendChatAction', chat_id=chat, action='typing', _timeout=2)
            deadlines[chat] = now + 3
        except TelegramError as error:
            deadlines[chat] = now + error.retry_after
    return deadlines


def sync_menu(db, api):
    row = db.execute("SELECT key FROM settings WHERE key LIKE 'menu-pending:%' ORDER BY key LIMIT 1").fetchone()
    if not row:
        return
    actor = int(row[0].split(':')[1])
    scope = {'type': 'chat', 'chat_id': actor}
    role = access.role(db, actor)
    try:
        if role:
            api.call('setMyCommands', scope=scope, commands=menu(role))
        else:
            api.call('deleteMyCommands', scope=scope)
    except TelegramError as error:
        if error.code not in (400, 403):
            raise
        # Telegram may not know the private chat until its first /start.
    with db:
        db.execute('DELETE FROM settings WHERE key=?', row)


def serve(state, secret):
    Path("/tmp/telegram-ready").unlink(missing_ok=True)
    api = Telegram((secret / "token").read_text().strip())
    admin_id = (secret / "admin-id").read_text().strip()
    db = connect(state / "telegram.sqlite3")
    me = api.call("getMe")
    if not me.get("is_bot"):
        raise ValueError("Telegram account is not a bot")
    previous = setting(db, "bot_id")
    if previous is not None and previous != str(me["id"]):
        raise ValueError("This state belongs to a different bot")
    if api.call("getWebhookInfo").get("url"):
        raise ValueError("Bot already has a webhook; refusing to take it over")
    with db:
        access.configure_admin(db, admin_id)
        put(db, "bot_id", me["id"])
        put(db, "bot_username", me['username'])
        from telegram.peer import queue_pending
        queue_pending(db)
    Path("/tmp/bot-identity.json").write_text(json.dumps({"username": me["username"]}))
    api.call("setMyCommands", commands=menu(None))
    Path("/tmp/telegram-ready").touch()
    print("Telegram connected", flush=True)
    next_typing = {}
    while True:
        try:
            from telegram.media import process_one as transfer_one
            sync_menu(db, api)
            transfer_one(db, api)
            delivered = deliver_one(db, api)
            next_typing = refresh_typing(db, api, next_typing)
            updates = api.call("getUpdates", offset=int(setting(db, "offset", "0")),
                               timeout=0 if delivered else (1 if next_typing else 2), limit=20,
                               allowed_updates=["message", "edited_message", "callback_query"])
            for update in updates:
                notice = handle_update(db, update)
                if notice and 'callback_query_id' in notice:
                    try:
                        api.call('answerCallbackQuery', **notice)
                    except TelegramError:
                        pass
                    continue
            next_typing = refresh_typing(db, api, next_typing)
            Path("/tmp/telegram-ready").touch()
        except TelegramError as error:
            if error.code in (401, 403, 409):
                raise
            print("Telegram temporarily unavailable; retrying", flush=True)
            time.sleep(error.retry_after)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["serve", "report"])
    parser.add_argument("--state-dir", type=Path, default=Path("/state"))
    parser.add_argument("--secret-dir", type=Path, default=Path("/run/secrets/telegram"))
    options = parser.parse_args()
    try:
        options.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if options.action == "report":
            text = sys.stdin.read(128 * 1024 + 1)
            if len(text) > 128 * 1024:
                raise ValueError("Report exceeds the input limit")
            with connect(options.state_dir / "telegram.sqlite3") as db:
                if setting(db, "owner") is None:
                    raise ValueError("Telegram owner is not paired")
                queue_report(db, text)
            print("Report queued")
        else:
            with (options.state_dir / "telegram.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                serve(options.state_dir, options.secret_dir)
    except (OSError, ValueError, sqlite3.Error, StorageError, TelegramError) as error:
        # Never include exception URLs, tokens, or message text in pod logs.
        print("Telegram service failed ("+type(error).__name__+"); check configuration and bot availability", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
