# Local observability

The `observe` Compose profile runs the OpenTelemetry Collector, Tempo,
Prometheus, and Grafana. Grafana serves the provisioned Conductor dashboard
at [localhost:3001](http://127.0.0.1:3001/d/conductor/conductor-observability).
Anonymous access is read-only and the published socket binds to localhost.

~~~zsh
docker compose --profile observe up -d --wait
OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318 docker compose --profile observe --profile api up -d --wait
~~~

For a one-terminal local run, start the same persistent profile and give the
process the loopback OTLP endpoint.

~~~zsh
docker compose --profile observe up -d --wait
OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318 uv run conductor run --direct --provider fake --model fake-model "Create hello.txt"
open http://127.0.0.1:3001/d/conductor/conductor-observability
~~~

For that direct run, search Tempo in Grafana Explore with
`{ name = "conductor.run" }`. The dashboard's recent traces panel searches
for API-submitted runs.

For an API-submitted run, start a worker in a separate terminal. Host workers use the Collector's published
HTTP port. Port 4317 also accepts OTLP gRPC from other clients.

~~~zsh
OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318 uv run conductor worker --id observe-local
~~~

Submit a fake-provider run through the API.

~~~zsh
uv run conductor run --provider fake --model fake-model "Create hello.txt"
~~~

In Grafana, open **Recent run traces** to follow the submit span into the
worker's run, model turns, model calls, tools, and sandbox acquisitions. Use an
exemplar on a duration chart to open its trace. A step includes a model turn
and the tools it requested. A resumed worker traces the remaining work from
that turn. Runtime and warm/cold status describe guest startup through its
ready signal, before tool execution. Run latency includes queue time from
`RunStarted` through the terminal event.

Telemetry is off by default. Set `OTEL_SDK_DISABLED=true` to force it off.
Workers send a single warning if the enabled Collector is unreachable and
drop buffered telemetry. Metrics use billed tokens and estimated cost, so
cache hits contribute zero to both. The retries counter counts additional
provider attempts, including fallback and structured-output repair. The
cache-hit denominator counts logical model calls. Custom model and tool names
are grouped as `other`. Prometheus uses a local volume and Tempo's local
traces last until the Tempo container stops.

## Fake-provider demo

~~~zsh
scripts/grafana-screenshot.sh
~~~

The script uses a separate Compose project and database. It starts two host
workers with different warm-pool settings, submits fake-provider runs, checks
metrics and the API-to-worker trace, and captures both images with the
Playwright image. The temporary demo stack is removed after capture.

![Grafana dashboard showing fake-provider demo data](img/grafana-dashboard.png)

*Fake-provider demo data.*

![Tempo trace showing fake-provider demo data](img/tempo-trace.png)

*Fake-provider demo data.*

## Compare two runs

The viewer reads both logs from Postgres. On a run page, select **Compare
with…**, then enter the second run UUID. The same comparison is available via
the CLI.

~~~zsh
open "http://127.0.0.1:3000/diff?a=RUN_A&b=RUN_B"
uv run conductor diff RUN_A RUN_B
~~~

The first divergent step is based on recorded model output and routing,
tool names and arguments, and observations. The display summarizes observation
text, and comparison uses the full recorded output. The totals are B minus A.
For an active run, elapsed wall time ends at the latest recorded event.
