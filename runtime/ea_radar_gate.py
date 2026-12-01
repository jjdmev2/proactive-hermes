#!/usr/bin/env python3
"""Pre-run gate for the desk mail radar.

Wraps ea_mail_gate.py (header-only scan, per-folder cursors) and adds the desk's
pending queue (items from health or other desk-internal producers that need
the owner). Prints ONE last JSON line:

  {"wakeAgent": false}                                    nothing new: no LLM run
  {"wakeAgent": true, "context": {"mail": {...}, "pending": N, "items_file": PATH}}

Each new message in the context carries headers, ids, `sent` (answered, none or unreadable: the deterministic Sent
check, see radar_context.py) and `candidates` (keys of related desk matters). No body and no preview ever goes into
the agent's prompt. `items_file` is a new path for this run, so the agent never writes over an earlier items file.

Fails closed: a broken mail gate, an empty answer or any exception is logged to run_log.jsonl and does NOT wake the
agent; ea_health raises a fault when the last gate run ended in an error or an account's mail cursor goes stale. A pending count above 0 still wakes it.
Always exits 0 (a non-zero exit would wake the agent anyway).
"""
from __future__ import annotations

import json
import secrets
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # python -P / PYTHONSAFEPATH: the script folder is not on sys.path
import phconf

try:
    import radar_context
except Exception:  # a broken helper must not crash the gate: a crash would wake the agent
    radar_context = None

HERE = Path(__file__).resolve().parent
ITEMS_KEEP_DAYS = 3


def run_log(**row) -> None:
    try:
        stamp = datetime.now(phconf.tz()).isoformat(timespec="seconds")
        with (phconf.state_dir() / "run_log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": stamp, "job": "radar-gate", **row}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def pending_count() -> int:
    try:
        pending = phconf.state_dir() / "pending_queue.jsonl"
        return sum(1 for line in pending.read_text().splitlines() if line.strip())
    except FileNotFoundError:
        return 0
    except (OSError, UnicodeError) as exc:
        run_log(gate_error=f"pending queue unreadable: {type(exc).__name__}")
        return 0


def read_mail_gate() -> dict:
    proc = subprocess.run([sys.executable, str(HERE / "ea_mail_gate.py")], capture_output=True,
                          text=True, timeout=240)
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError("empty gate output")
    gate = json.loads(lines[-1])
    if not isinstance(gate, dict):
        raise RuntimeError("gate output is not an object")
    if not isinstance(gate.get("wakeAgent"), bool):
        raise RuntimeError("gate output has no wakeAgent")
    return gate


def items_file() -> str:
    """A path nobody wrote before: the agent's write_file refuses to overwrite a file, and an items file from an
    earlier run must never be mistaken for this run's. Older ones are removed."""
    tmp = phconf.state_dir() / "tmp"
    try:
        tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
        cutoff = time.time() - ITEMS_KEEP_DAYS * 86400
        for old in tmp.glob("items_radar_*.json"):
            if old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
    except OSError:
        pass
    stamp = datetime.now(phconf.tz()).strftime("%Y%m%d-%H%M%S")
    return str(tmp / f"items_radar_{stamp}-{secrets.token_hex(2)}.json")


def with_facts(mail: dict) -> dict:
    """The mail context with the Sent check and candidates added to each message. Never raises, never wakes less."""
    messages = mail.get("messages") if isinstance(mail, dict) else None
    if radar_context is None or not isinstance(messages, list) or not messages:
        return mail   # the mail gate's messages are headers only already
    try:
        return {**mail, "messages": radar_context.enrich(messages)}
    except Exception as exc:
        run_log(gate_error=f"radar context: {type(exc).__name__}: {exc}"[:200])
        return {**mail, "messages": [radar_context.headers_only(m) for m in messages if isinstance(m, dict)]}


def main() -> int:
    try:
        gate = read_mail_gate()
    except Exception as exc:  # fail closed: log it, do not wake the agent
        gate = {"wakeAgent": False}
        run_log(gate_error=f"{type(exc).__name__}: {exc}"[:200])
    pending = pending_count()
    if gate["wakeAgent"] is False and not pending:
        print(json.dumps({"wakeAgent": False}))
        return 0
    raw = gate.get("context")
    mail = with_facts(raw if isinstance(raw, dict) else {}) if gate["wakeAgent"] else {"new_mail": 0}
    context = {"mail": mail, "pending": pending, "items_file": items_file()}
    print(json.dumps({"wakeAgent": True, "context": context}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # never fail: a non-zero exit wakes the agent
        run_log(gate_error=f"{type(exc).__name__}: {exc}"[:200])
        print(json.dumps({"wakeAgent": False}))
        sys.exit(0)
