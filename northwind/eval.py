"""Grade the agent on seeded tickets with a scripted customer.

    python3 -m northwind.eval
    python3 -m northwind.eval --times 3
    python3 -m northwind.eval TKT-5001

Each trial gets a fresh seed in a temporary database and a mock API on a free
port. ServiceNow and northwind.db are not written. The scenario JSON files are
not loaded.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

from northwind.customer_actions import process_customer_action
from northwind.db import ROOT, connect
from northwind.eval_cases import CASES, EvalCase, case_by_id, requested_phrase
from northwind.scenarios import check_end_state
from northwind.seed import seed
from northwind.trace import connect as trace_connect

_PATCH_OK = {
    "Airplane mode modified",
    "Data modified",
    "Data roaming modified",
    "Device restarted",
    "SIM reseated",
}


class ScriptedCustomer:
    """Answers from the agent's words. It does not know the root cause.

    The greeting is "yes". A request to change the phone becomes that exact
    action, then the agent hears "Done". Anything else is left unchanged.
    """

    def __init__(self, line_id: str):
        self.line_id = line_id
        self.actions: list[str] = []
        self._greeted = False

    def __call__(self, message: str) -> str:
        if not self._greeted:
            self._greeted = True
            return "yes"
        phrase = requested_phrase(message)
        if phrase is None:
            return "I have not changed anything on the phone."
        result = process_customer_action(phrase, self.line_id)
        self.actions.append(phrase)
        if result not in _PATCH_OK:
            return result or "I have not changed anything on the phone."
        print(result, flush=True)
        return "Done"


def ticket_text(conn, ticket_id: str) -> tuple[str, str]:
    """The same shape dispatch prints, using the seed correlation id."""
    row = conn.execute(
        """SELECT t.id, t.subject, t.description, t.line_id,
                  c.id AS customer_id, c.full_name, c.email, l.msisdn
           FROM tickets t
           JOIN customers c ON c.id = t.customer_id
           JOIN lines l ON l.id = t.line_id
           WHERE t.id = ?""",
        (ticket_id,),
    ).fetchone()
    if row is None:
        raise SystemExit(f"ticket {ticket_id} is not in the seed")
    text = (
        f"Incident {row['id']} (northwind-seed-{row['id']})\n"
        f"{row['subject']}\n\n"
        f"{row['description']}\n\n"
        f"Customer: {row['full_name']} <{row['email']}> ({row['customer_id']})\n"
        f"Line: {row['msisdn']} ({row['line_id']})"
    )
    return text, row["line_id"]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _start_api(db_path: str, port: int) -> subprocess.Popen:
    env = os.environ.copy()
    env["NORTHWIND_DB"] = db_path
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "mock_network.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


def _wait_health(base: str, proc: subprocess.Popen) -> None:
    deadline = time.time() + 20
    last = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            err = ""
            if proc.stderr is not None:
                err = proc.stderr.read().decode("utf-8", errors="replace")[-500:]
            raise SystemExit(f"mock API exited ({proc.returncode}): {err}")
        try:
            response = requests.get(f"{base}/health", timeout=1)
            if response.status_code == 200:
                return
            last = response.text[:200]
        except requests.RequestException as exc:
            last = str(exc)
        time.sleep(0.2)
    raise SystemExit(f"mock API did not start: {last}")


def _latest_run_id(correlation_id: str) -> str:
    conn = trace_connect()
    try:
        row = conn.execute(
            "SELECT id FROM runs WHERE correlation_id = ? ORDER BY started_at DESC LIMIT 1",
            (correlation_id,),
        ).fetchone()
    finally:
        conn.close()
    return row["id"] if row else ""


def run_trial(case: EvalCase, db_path: str) -> bool:
    """Reseed, run one conversation, and grade the database."""
    from northwind.agent import load_ticket

    conn = seed(db_path)
    try:
        text, line_id = ticket_text(conn, case.ticket_id)
    finally:
        conn.close()
    customer = ScriptedCustomer(line_id)
    stop_reason = asyncio.run(load_ticket(text, reply=customer))
    conn = connect(db_path)
    try:
        result = check_end_state(conn, {"id": case.ticket_id, "expected_end_state": case.expected})
    finally:
        conn.close()
    if case.forbid_device_changes and customer.actions:
        result.failures.append("customer changed the phone: " + ", ".join(customer.actions))
        result.passed = False
    run_id = _latest_run_id(f"northwind-seed-{case.ticket_id}")
    label = "PASS" if result.passed else "FAIL"
    print(f"{case.ticket_id} {label}  stop={stop_reason}  run={run_id}")
    for failure in result.failures:
        print(f"  - {failure}")
    return result.passed


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Grade seeded tickets with a scripted customer.")
    parser.add_argument("ticket_id", nargs="?", help="One ticket, for example TKT-5001")
    parser.add_argument("--times", type=int, default=1, help="Repeats of each graded ticket")
    args = parser.parse_args(argv)
    if args.times < 1:
        raise SystemExit("--times must be at least 1")
    if args.ticket_id:
        case = case_by_id(args.ticket_id)
        if case is None:
            known = ", ".join(item.ticket_id for item in CASES)
            raise SystemExit(f"Unknown ticket {args.ticket_id}. Known: {known}")
        selected = [case]
    else:
        selected = list(CASES)

    fd, db_path = tempfile.mkstemp(prefix="northwind-eval-", suffix=".db")
    os.close(fd)
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    os.environ["NORTHWIND_DB"] = db_path
    os.environ["NETWORK_API_URL"] = base
    os.environ["NORTHWIND_LOCAL_TICKETS"] = "1"
    proc = _start_api(db_path, port)
    graded: list[bool] = []
    try:
        _wait_health(base, proc)
        for case in selected:
            if case.skipped:
                print(f"SKIP {case.ticket_id}  {case.skip_reason}")
                continue
            for _ in range(args.times):
                graded.append(run_trial(case, db_path))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        for suffix in ("", "-wal", "-shm"):
            Path(db_path + suffix).unlink(missing_ok=True)
    if not graded:
        print("pass rate 0/0")
        return
    passed = sum(graded)
    print(f"pass rate {passed}/{len(graded)}")
    if passed != len(graded):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
