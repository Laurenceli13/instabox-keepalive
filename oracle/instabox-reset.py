#!/usr/bin/env python3
"""Reset Instabox free-plan runs before the 8-hour maximum runtime."""

from __future__ import annotations

import fcntl
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

API_BASE = "https://api.instabox.sh"
RESET_AFTER_SECONDS = 7 * 3600 + 30 * 60
KEY_DIR = Path(os.environ.get("INSTABOX_KEY_DIR", "/etc/instabox-reset/keys"))
STATE_DIR = Path(os.environ.get("INSTABOX_STATE_DIR", "/var/lib/instabox-reset"))
LOG_FILE = Path(os.environ.get("INSTABOX_LOG_FILE", "/var/log/instabox-reset.log"))
LOCK_FILE = Path(
    os.environ.get("INSTABOX_LOCK_FILE", "/run/instabox-keepalive.lock")
)

MACHINES = (
    {
        "label": "InstaBox-1",
        "name": "agent-browser-hjpf",
        "id": "m_agqyepct37dnc2lcwoswr6dt6u",
        "key_name": "hjpf",
    },
    {
        "label": "InstaBox-2",
        "name": "agent-browser-uyll",
        "id": "m_agqzafa3iaskjj4cfbtebfumu4",
        "key_name": "uyll",
    },
    {
        "label": "InstaBox-3",
        "name": "agent-browser-kjdm",
        "id": "m_agq6q5yfifognsg4emiprzlfny",
        "key_name": "kjdm",
    },
    {
        "label": "InstaBox-4",
        "name": "agent-browser-mxpl",
        "id": "m_agq6q7spn4oq6hvskulko4rq54",
        "key_name": "mxpl",
    },
)

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
DRY_RUN = os.environ.get("INSTABOX_RESET_DRYRUN") == "1"


def log(message: str) -> None:
    line = "%s %s" % (
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        message,
    )
    print(line, flush=True)
    try:
        with LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def read_key(machine: dict) -> str:
    env_name = "INSTABOX_API_KEY_" + machine["key_name"].upper()
    env_value = os.environ.get(env_name)
    if env_value:
        return env_value.strip()
    key_path = KEY_DIR / (machine["key_name"] + ".key")
    return key_path.read_text(encoding="utf-8").strip()


def api_request(
    method: str,
    path: str,
    key: str,
    body: dict | None = None,
    idempotency_key: str | None = None,
) -> dict:
    data = None
    headers = {"X-API-Key": key}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key

    last_error = None
    for attempt in range(3):
        request = urllib.request.Request(
            API_BASE + path,
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with OPENER.open(request, timeout=30) as response:
                raw = response.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            payload = exc.read().decode("utf-8", errors="replace")
            last_error = RuntimeError(
                "HTTP %s for %s: %s" % (exc.code, path, payload[:500])
            )
            if exc.code < 500 and exc.code != 429:
                raise last_error
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = RuntimeError("%s for %s: %s" % (type(exc).__name__, path, exc))
        if attempt < 2:
            time.sleep(2 ** attempt)
    raise last_error or RuntimeError("request failed")


def get_machine(machine: dict, key: str) -> dict:
    return api_request("GET", "/v1/machines/" + machine["id"], key)


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def wait_for_state(
    machine: dict,
    key: str,
    accepted_states: set[str],
    timeout_seconds: int,
) -> dict:
    deadline = time.monotonic() + timeout_seconds
    last = {}
    while time.monotonic() < deadline:
        last = get_machine(machine, key)
        if last.get("state") in accepted_states:
            return last
        time.sleep(5)
    raise RuntimeError(
        "timeout waiting for %s; last state=%s"
        % (",".join(sorted(accepted_states)), last.get("state"))
    )


def start_pending(machine: dict, key: str) -> None:
    pending = STATE_DIR / (machine["key_name"] + ".pending")
    if not pending.exists():
        return
    current = get_machine(machine, key)
    if current.get("state") == "running":
        pending.unlink(missing_ok=True)
        return
    if current.get("state") != "stopped":
        log("%s PENDING_START skipped state=%s" % (machine["label"], current.get("state")))
        return

    if DRY_RUN:
        log("%s DRY_RUN would start pending machine" % machine["label"])
        return

    log("%s PENDING_START" % machine["label"])
    api_request(
        "POST",
        "/v1/machines/%s/start" % machine["id"],
        key,
        body={},
        idempotency_key=str(uuid.uuid4()),
    )
    started = wait_for_state(machine, key, {"running"}, 300)
    if not started.get("runtime", {}).get("ready"):
        raise RuntimeError("machine running but runtime is not ready")
    pending.unlink(missing_ok=True)
    log("%s PENDING_START_OK runStartedAt=%s" % (
        machine["label"], started.get("runStartedAt")
    ))


def process_machine(machine: dict) -> None:
    key = read_key(machine)
    start_pending(machine, key)

    current = get_machine(machine, key)
    state = current.get("state")
    run_started = parse_time(current.get("runStartedAt"))
    pending = STATE_DIR / (machine["key_name"] + ".pending")

    if pending.exists() or state != "running" or run_started is None:
        log(
            "%s SKIP state=%s runStartedAt=%s cooldownUntil=%s"
            % (
                machine["label"],
                state,
                current.get("runStartedAt"),
                current.get("cooldownUntil"),
            )
        )
        return

    age_seconds = int(
        (datetime.now(timezone.utc) - run_started.astimezone(timezone.utc)).total_seconds()
    )
    remaining = RESET_AFTER_SECONDS - age_seconds
    if remaining > 0:
        log(
            "%s OK run_age=%dm remaining=%dm"
            % (machine["label"], age_seconds // 60, (remaining + 59) // 60)
        )
        return

    log("%s RESET_DUE run_age=%dm" % (machine["label"], age_seconds // 60))
    if DRY_RUN:
        log("%s DRY_RUN would stop/start" % machine["label"])
        return

    pending.write_text("stopping\n", encoding="utf-8")
    api_request(
        "POST",
        "/v1/machines/%s/stop" % machine["id"],
        key,
        body={},
        idempotency_key=str(uuid.uuid4()),
    )
    wait_for_state(machine, key, {"stopped"}, 240)
    log("%s STOPPED" % machine["label"])

    api_request(
        "POST",
        "/v1/machines/%s/start" % machine["id"],
        key,
        body={},
        idempotency_key=str(uuid.uuid4()),
    )
    started = wait_for_state(machine, key, {"running"}, 300)
    if not started.get("runtime", {}).get("ready"):
        raise RuntimeError("machine running but runtime is not ready")
    pending.unlink(missing_ok=True)
    log(
        "%s RESET_OK new_runStartedAt=%s"
        % (machine["label"], started.get("runStartedAt"))
    )


def main() -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    lock_handle = None
    try:
        lock_handle = LOCK_FILE.open("a+")
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("SKIP keepalive lock is held")
        return 0
    except OSError as exc:
        log("WARN lock unavailable: %s" % exc)

    failed = 0
    for machine in MACHINES:
        try:
            process_machine(machine)
        except Exception as exc:
            failed = 1
            log("%s ERROR %s: %s" % (machine["label"], type(exc).__name__, exc))
    return failed


if __name__ == "__main__":
    raise SystemExit(main())
