"""Drive the isolated fake-provider demo and capture Grafana using Playwright."""

import json
import sys
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from playwright.sync_api import expect, sync_playwright

API = "http://api:8787"
GRAFANA = "http://grafana:3000"
PROMETHEUS = "http://prometheus:9090"
TEMPO = "http://tempo:3200"


def request(url, data=None):
    body = json.dumps(data).encode() if data is not None else None
    with urlopen(
        Request(url, data=body, headers={"Content-Type": "application/json"}), timeout=5
    ) as r:
        return json.load(r)


def wait_for(check, description, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(1)
    raise RuntimeError(f"Timed out waiting for {description}")


def submit(workspace, count):
    ids = []
    for index in range(count):
        run = request(
            f"{API}/runs",
            {
                "task": f"Fake-provider demo: write hello.txt (group {index % 7})",
                "provider": "fake",
                "model": "fake-model",
                "workspace_root": workspace,
                "sandbox": "docker",
            },
        )
        ids.append(run["run_id"])
    return ids


def wait_runs(ids):
    def completed():
        for run_id in tuple(ids):
            detail = request(f"{API}/runs/{run_id}")
            status = detail["run"]["status"]
            if status == "completed":
                observations = [
                    event for event in detail["events"] if event["type"] == "Observation"
                ]
                assert len(observations) == 2 and all(
                    not event["payload"]["is_error"] for event in observations
                ), "Fake-provider demo tools did not complete successfully"
                ids.remove(run_id)
            elif status != "running":
                raise RuntimeError(f"Fake-provider demo run ended with status {status}")
        return not ids

    wait_for(completed, "fake-provider runs")


def verify_metrics(start, run_ids):
    metrics = json.loads(Path("/observe/metrics.json").read_text())

    missing = set(metrics)
    warm = set()

    def samples():
        nonlocal missing, warm
        result = request(
            f"{PROMETHEUS}/api/v1/query?" + urlencode({"query": '{__name__=~"conductor_.+"}'})
        )
        series = result["data"]["result"]
        present = {item["metric"]["__name__"] for item in series}
        missing = metrics.keys() - present
        if missing:
            return False
        for item in series:
            labels = item["metric"]
            name = labels["__name__"]
            if name not in metrics:
                continue  # Histogram sums and counts have the same dimensions as buckets.
            dimensions = labels.keys() - {"__name__", "job", "instance", "otel_scope_name"}
            assert dimensions == set(metrics[name]), (name, sorted(dimensions))
            assert not set(labels.values()) & run_ids, name
        warm = {item["metric"].get("warm") for item in series}
        return {"true", "false"} <= warm

    try:
        wait_for(samples, "every metric, including warm and cold sandbox startups", timeout=35)
    except RuntimeError as error:
        raise RuntimeError(
            f"{error}; missing metrics {sorted(missing)}; warm labels {warm}"
        ) from error
    params = urlencode(
        {
            "query": "conductor_spanmetrics_duration_seconds_bucket",
            "start": start,
            "end": time.time() + 35,
        }
    )
    exemplars = wait_for(
        lambda: request(f"{PROMETHEUS}/api/v1/query_exemplars?{params}")["data"],
        "scraped step exemplars",
        timeout=35,
    )
    trace_ids = {
        item["labels"].get("trace_id") for series in exemplars for item in series["exemplars"]
    }
    assert any(trace_ids), "Step exemplar is missing its trace id"
    print(f"Verified all {len(metrics)} metric series, labels, and step exemplars", flush=True)
    return trace_ids - {None}


def get_trace(trace_ids):
    def complete_trace():
        params = urlencode({"q": '{ name = "POST /runs" }', "limit": 20})
        recent = request(f"{TEMPO}/api/search?{params}")
        for entry in recent.get("traces") or []:
            trace_id = entry["traceID"]
            if trace_id not in trace_ids:
                continue
            try:
                data = request(f"{TEMPO}/api/traces/{trace_id}")
            except HTTPError as error:
                if error.code == 404:
                    continue
                raise
            spans = [
                span
                for batch in data["batches"]
                for scope in batch["scopeSpans"]
                for span in scope["spans"]
            ]
            root = next((span for span in spans if span["name"] == "POST /runs"), None)
            run = next((span for span in spans if span["name"] == "conductor.run"), None)
            if (
                root
                and run
                and run["parentSpanId"] == root["spanId"]
                and {
                    "conductor.step",
                    "conductor.model",
                    "conductor.tool",
                    "conductor.sandbox.acquire",
                }
                <= {span["name"] for span in spans}
            ):
                return trace_id
        return None

    return wait_for(
        complete_trace, "a complete API-to-worker trace linked from an exemplar", timeout=35
    )


def screenshot(trace_id, start):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1600, "height": 1000}, device_scale_factor=1)
        window = {"from": str(int(start * 1000)), "to": str(int(time.time() * 1000))}
        page.goto(f"{GRAFANA}/d/conductor/conductor-observability?" + urlencode(window))
        expect(page.get_by_text("Step latency", exact=True)).to_be_visible(timeout=30_000)
        expect(page.get_by_text(trace_id, exact=True)).to_be_visible(timeout=30_000)
        expect(page.get_by_text("fake / fake-model", exact=True).first).to_be_visible(
            timeout=30_000
        )
        page.screenshot(path="/screenshots/grafana-dashboard.png", animations="disabled")

        datasource = {"type": "tempo", "uid": "conductor-tempo"}
        panes = {
            "trace": {
                "datasource": datasource["uid"],
                "queries": [
                    {
                        "refId": "A",
                        "datasource": datasource,
                        "queryType": "traceql",
                        "query": trace_id,
                    }
                ],
                "range": window,
            }
        }
        page.goto(
            f"{GRAFANA}/explore?" + urlencode({"schemaVersion": 1, "panes": json.dumps(panes)})
        )
        expect(page.get_by_text("conductor.sandbox.acquire", exact=True).first).to_be_visible(
            timeout=30_000
        )
        page.screenshot(path="/screenshots/tempo-trace.png", animations="disabled")
        browser.close()


if __name__ == "__main__":
    start = time.time()
    seed = submit(sys.argv[1], 7)
    wait_runs(set(seed))
    # Give Prometheus a baseline before the repeated runs hit the cache.
    time.sleep(5)
    demo = submit(sys.argv[1], 43)
    wait_runs(set(demo))
    run_ids = set(seed + demo)
    print(f"Completed {len(run_ids)} fake-provider demo runs", flush=True)
    trace = get_trace(verify_metrics(start, run_ids))
    screenshot(trace, start)
    print("Captured docs/img/grafana-dashboard.png and docs/img/tempo-trace.png", flush=True)
