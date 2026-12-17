"""Run REST-to-MQTT-to-node ACK checks for a configurable soak-test duration."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def request_json(url: str, payload: dict | None = None, timeout: float = 5.0) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def percentile(values: list[float], percentile_value: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, int((len(ordered) - 1) * percentile_value))
    return round(ordered[index], 2)


def run_soak(base_url: str, lab_id: str, duration: float, interval: float) -> dict:
    base_url = base_url.rstrip("/")
    health = request_json(f"{base_url}/api/health")
    if not health.get("mqtt_connected"):
        raise RuntimeError("API reports that the MQTT broker is disconnected.")

    started_at = datetime.now(timezone.utc).isoformat()
    started = time.monotonic()
    next_run = started
    latencies = []
    failures = []
    samples = 0

    while time.monotonic() - started < duration:
        try:
            result = request_json(
                f"{base_url}/api/command",
                {"lab_id": lab_id, "action": "RESET_SENSORS", "timeout_sec": 2.0},
                timeout=5.0,
            )
            latency = float(result["latency_ms"])
            latencies.append(latency)
            samples += 1
            if not result.get("within_400ms_sla") or latency > 400.0:
                failures.append({"sample": samples, "error": f"ACK SLA exceeded: {latency} ms"})
        except (HTTPError, URLError, TimeoutError, ValueError, KeyError) as error:
            samples += 1
            failures.append({"sample": samples, "error": str(error)})

        next_run += interval
        delay = next_run - time.monotonic()
        if delay > 0:
            time.sleep(delay)

    return {
        "started_at": started_at,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "duration_seconds": round(time.monotonic() - started, 2),
        "lab_id": lab_id,
        "samples": samples,
        "successful_acks": len(latencies),
        "failed_or_slow_acks": len(failures),
        "latency_ms": {
            "min": round(min(latencies), 2) if latencies else None,
            "p95": percentile(latencies, 0.95),
            "max": round(max(latencies), 2) if latencies else None,
        },
        "within_400ms_sla": bool(latencies) and not failures,
        "failures": failures,
    }


def main():
    parser = argparse.ArgumentParser(description="REST/MQTT ACK soak test for LabSentinel.")
    parser.add_argument("--url", default="http://localhost:8000", help="Base URL of the running API.")
    parser.add_argument("--lab-id", default="lab_01")
    parser.add_argument("--duration-seconds", type=float, default=7200.0)
    parser.add_argument("--interval-seconds", type=float, default=2.0)
    parser.add_argument("--report", type=Path, help="Optional path for the JSON result report.")
    args = parser.parse_args()
    if args.duration_seconds <= 0 or args.interval_seconds <= 0:
        parser.error("duration-seconds and interval-seconds must be greater than zero")

    try:
        report = run_soak(args.url, args.lab_id, args.duration_seconds, args.interval_seconds)
    except (HTTPError, URLError, TimeoutError, RuntimeError) as error:
        parser.exit(1, f"Soak test could not start: {error}\n")

    rendered = json.dumps(report, indent=2, ensure_ascii=False)
    print(rendered)
    if args.report:
        args.report.write_text(rendered + "\n", encoding="utf-8")
    if not report["within_400ms_sla"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()