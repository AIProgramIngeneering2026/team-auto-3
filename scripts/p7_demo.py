"""Проверка P7 с настоящим PostgreSQL и Compose (свежая тестовая БД).

Сначала docker compose up --build -d --wait. Не использовать на рабочей БД.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.request import urlopen


def compose(*args: str, capture: bool = False) -> str:
    print("docker compose", *args, flush=True)
    res = subprocess.run(["docker", "compose", *args], check=True,
                         text=True, capture_output=capture)
    return res.stdout.strip() if capture else ""


def get(base: str, path: str) -> tuple[int, dict]:
    try:
        with urlopen(base + path, timeout=8) as response:
            return response.status, json.load(response)
    except HTTPError as exc:
        return exc.code, json.load(exc)


def wait_for(base: str, path: str, status: int, expected: str) -> None:
    end = time.monotonic() + 60
    while time.monotonic() < end:
        try:
            code, data = get(base, path)
            if code == status and data.get("status") == expected:
                print(f"{path}: HTTP {code} {json.dumps(data)}", flush=True)
                return
        except (URLError, TimeoutError):
            pass
        time.sleep(1)
    raise RuntimeError(f"{path}: did not reach HTTP {status} / {expected}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    args = parser.parse_args()
    base = args.base_url
    wait_for(base, "/health/ready", 200, "ready")
    wait_for(base, "/health/live", 200, "alive")
    before = compose("ps", "-q", "app", capture=True)
    assert before, "app container is not running"
    started_before = subprocess.check_output(
        ["docker", "inspect", "-f", "{{.State.StartedAt}}", before], text=True
    ).strip()
    try:
        compose("stop", "db")
        wait_for(base, "/health/ready", 503, "not_ready")
        wait_for(base, "/health/live", 200, "alive")
    finally:
        compose("start", "db")
    wait_for(base, "/health/ready", 200, "ready")
    after = compose("ps", "-q", "app", capture=True)
    assert before == after, "app container changed"
    # Сравниваем и StartedAt: тот же контейнер мог быть перезапущен.
    started_after = subprocess.check_output(
        ["docker", "inspect", "-f", "{{.State.StartedAt}}", after], text=True
    ).strip()
    assert started_before == started_after, "app restarted"
    print("App unchanged:", before, "StartedAt:", started_after)
    compose("exec", "-T", "app", "python", "scripts/migration_demo.py")


if __name__ == "__main__":
    main()
