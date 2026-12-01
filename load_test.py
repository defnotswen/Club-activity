from __future__ import annotations

import argparse
import asyncio
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import websockets

from services.config_loader import load_app_config


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


async def simulate_client(
    idx: int,
    base_url: str,
    ws_base: str,
    join_latencies: list[float],
    answer_latencies: list[float],
    errors: list[str],
    q_event: asyncio.Event,
    current_qid_holder: list[str | None],
) -> None:
    name = f"Player{idx:03d}"
    async with httpx.AsyncClient(base_url=base_url, timeout=15.0) as client:
        t0 = time.perf_counter()
        resp = await client.post("/api/join", json={"name": name})
        join_latencies.append((time.perf_counter() - t0) * 1000.0)
        if resp.status_code != 200:
            errors.append(f"{name} join failed: {resp.status_code} {resp.text}")
            return

        cookie_val = client.cookies.get("quiz_session")
        if not cookie_val:
            errors.append(f"{name} missing quiz_session cookie")
            return

        headers = {"Cookie": f"quiz_session={cookie_val}"}
        try:
            async with websockets.connect(f"{ws_base}/ws", additional_headers=headers) as ws:
                # Receive initial lobby state
                await asyncio.wait_for(ws.recv(), timeout=10.0)

                # Wait until admin starts Q1
                await asyncio.wait_for(q_event.wait(), timeout=20.0)

                # Read WS broadcast for question
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
                    if '"status":"question"' in raw or '"status": "question"' in raw:
                        break

                # Stagger mobile tap delay (50ms - 600ms)
                await asyncio.sleep(random.uniform(0.05, 0.6))
                qid = current_qid_holder[0]
                if not qid:
                    errors.append(f"{name} missing qid")
                    return

                t1 = time.perf_counter()
                ans_resp = await client.post(
                    "/api/answer",
                    json={"question_id": qid, "option_index": random.randint(0, 3)},
                )
                answer_latencies.append((time.perf_counter() - t1) * 1000.0)
                if ans_resp.status_code != 200:
                    errors.append(f"{name} answer failed: {ans_resp.status_code} {ans_resp.text}")
        except Exception as exc:
            errors.append(f"{name} ws/flow error: {exc!r}")


async def run_load_test(base_url: str, admin_password: str, num_clients: int) -> int:
    cfg = load_app_config(Path("config.yaml"))
    admin_path = cfg.admin.path
    ws_base = base_url.replace("https://", "wss://").replace("http://", "ws://")

    join_latencies: list[float] = []
    answer_latencies: list[float] = []
    errors: list[str] = []
    q_event = asyncio.Event()
    current_qid_holder: list[str | None] = [None]

    async with httpx.AsyncClient(base_url=base_url, timeout=15.0) as admin:
        login_res = await admin.post(f"{admin_path}/login", json={"password": admin_password})
        if login_res.status_code != 200:
            print(f"Admin login failed: {login_res.status_code} {login_res.text}")
            return 1

        reset_res = await admin.post(f"{admin_path}/reset?keep_participants=false")
        if reset_res.status_code != 200:
            print(f"Admin reset failed: {reset_res.status_code} {reset_res.text}")
            return 1

        print(f"Spawning {num_clients} concurrent clients (HTTP + WebSocket)...")
        t_start = time.perf_counter()

        # Launch clients in gentle waves of 30 to mirror real room arrivals over a few seconds
        tasks = []
        for i in range(num_clients):
            tasks.append(
                asyncio.create_task(
                    simulate_client(
                        i + 1,
                        base_url,
                        ws_base,
                        join_latencies,
                        answer_latencies,
                        errors,
                        q_event,
                        current_qid_holder,
                    )
                )
            )
            if (i + 1) % 30 == 0:
                await asyncio.sleep(0.15)

        # Wait until all joined (or max 10s)
        for _ in range(50):
            if len(join_latencies) >= num_clients or errors:
                break
            await asyncio.sleep(0.1)

        # Admin starts Q1
        next_res = await admin.post(f"{admin_path}/next")
        if next_res.status_code != 200:
            print(f"Admin next failed: {next_res.status_code} {next_res.text}")
            return 1
        state = next_res.json()
        current_qid_holder[0] = state["question"]["id"]
        q_event.set()

        await asyncio.gather(*tasks)
        total_elapsed = time.perf_counter() - t_start

        # Reveal & check final admin counts
        await admin.post(f"{admin_path}/reveal")
        final_state = (await admin.get(f"{admin_path}/state")).json()
        await admin.post(f"{admin_path}/reset?keep_participants=false")

    print("\n=== Load Test Summary ===")
    print(f"Clients simulated : {num_clients}")
    print(f"Total elapsed     : {total_elapsed:.2f}s")
    print(f"Recorded joined   : {final_state['participant_count']}")
    print(f"Recorded answers  : {final_state['question']['answered_count']}")
    print(f"Errors            : {len(errors)}")
    if errors:
        for err in errors[:10]:
            print(f"  - {err}")

    if join_latencies:
        print(
            f"Join latency (ms) : avg={statistics.mean(join_latencies):.1f} "
            f"p50={percentile(join_latencies, 50):.1f} "
            f"p95={percentile(join_latencies, 95):.1f} "
            f"max={max(join_latencies):.1f}"
        )
    if answer_latencies:
        print(
            f"Answer lat (ms)   : avg={statistics.mean(answer_latencies):.1f} "
            f"p50={percentile(answer_latencies, 50):.1f} "
            f"p95={percentile(answer_latencies, 95):.1f} "
            f"max={max(answer_latencies):.1f}"
        )

    return 0 if not errors and final_state["question"]["answered_count"] == num_clients else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Simulate ~150 concurrent quiz participants.")
    parser.add_argument("--clients", type=int, default=150)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--password", default=os.getenv("ADMIN_PASSWORD", "test-host-pass"))
    parser.add_argument("--spawn", action="store_true", help="Spawn a temporary local uvicorn server.")
    args = parser.parse_args()

    proc = None
    temp_dir = None
    try:
        if args.spawn:
            temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
            env = os.environ.copy()
            env["ADMIN_PASSWORD"] = args.password
            env["SECRET_KEY"] = "load-test-secret-key-at-least-32-chars"
            env["QUIZ_DB_PATH"] = str(Path(temp_dir.name) / "load_test.db")
            env["PRODUCTION"] = "false"
            port = 8765
            args.url = f"http://127.0.0.1:{port}"
            proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port)],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            # Wait for server health
            deadline = time.time() + 15.0
            while time.time() < deadline:
                try:
                    r = httpx.get(f"{args.url}/api/screen/state", timeout=1.0)
                    if r.status_code == 200:
                        break
                except Exception:
                    time.sleep(0.2)

        return asyncio.run(run_load_test(args.url, args.password, args.clients))
    finally:
        if proc is not None:
            proc.terminate()
            proc.wait(timeout=5)
        if temp_dir is not None:
            temp_dir.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
