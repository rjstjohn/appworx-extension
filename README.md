# AppWorx Extension 2.0

Python-based Dynatrace Extension 2.0 that polls the AppWorx REST API and ingests
metrics, business events, and (optionally) logs into a Dynatrace tenant.

Replaces ad-hoc AppWorx polling workflows with per-instance monitoring
configurations and per-runId bizevent deduplication.

## Endpoints called per AppWorx instance

| Method | Path                                                | Purpose                          |
|--------|-----------------------------------------------------|----------------------------------|
| POST   | `/auth`                                             | Basic auth → bearer token (body) |
| GET    | `/api/jobs`                                         | Inventory of jobs                |
| GET    | `/api/process-flows`                                | Inventory of process flows       |
| GET    | `/api/tasks/history?size=N&taskStatus=Finished`     | Successful task history          |
| GET    | `/api/tasks/history?size=N&taskStatus=INACTIVE`     | Failed task history              |
| GET    | `/api/tasks/backlog?size=N`                         | Backlog tasks                    |
| GET    | `/api/summary/agents/master`                        | Master-agent summary             |

The history and backlog paths are configurable per-instance because the
Stg workflow uses `/api/tasks/backlog` while the Prod workflow uses
`/api/backlog-tasks`. Pick whichever works for the instance.

## What is ingested

### Metrics (timeseries)
- `appworx.endpoint.up` — 1 = reachable, 0 = error in this poll
- `appworx.jobs.count` (dim: `active=true|false`)
- `appworx.process_flows.count` (dim: `active=true|false`)
- `appworx.tasks.history.completed` — count of finished tasks in the response window
- `appworx.tasks.history.failed` — count of failed tasks in the response window
- `appworx.tasks.backlog.count` — current backlog size
- `appworx.agent.*` — cpu_load, backlog_count, running_count, scheduled_count,
  aborted_count, waiting_count, on_hold_count

Every metric carries dimensions `appworx.instance` (display name) and
`appworx.host` (server hostname). Agent metrics also carry `appworx.agent`.

### Business events (bizevents)
One event per finished / failed / backlog task, deduplicated by `runId`
within the extension process lifetime:
- `appworx.task.success` — finished tasks
- `appworx.task.error` — failed tasks
- `appworx.task.backlog` — currently-queued tasks
- `appworx.agent.status` — master agent snapshot each poll

Query example:
```dql
fetch bizevents
| filter event.type == "appworx.task.error"
| summarize errors = count(), by: {`appworx.instance`, applicationName}
| sort errors desc
```

### Logs (optional, off by default)
If `emit_task_logs` is enabled per-config, each task is also forwarded as a log
event. Disabled by default to avoid duplicating the bizevent stream.

## Multi-instance support

Each AppWorx server is a separate **monitoring configuration** in the
Extensions UI. The Prod workflow had 11 base URLs (`get_bearer_token` through
`get_bearer_token10`); add one configuration per URL. The dedup state is
per-process so configurations don't interfere with each other.

## Project layout

```
appworx-extension/
├── extension/
│   ├── extension.yaml         # manifest: name, metrics, vars, activation ref
│   └── activationSchema.json  # per-config UI: URL, creds, toggles
├── appworx_extension/
│   ├── __init__.py
│   ├── __main__.py            # AppWorxExtension class
│   └── client.py              # bearer-token HTTP client
├── setup.py
└── README.md
```

## Build & deploy

You need [`dt-cli`](https://github.com/dynatrace-oss/dt-cli) (install via
`pip install dt-cli`) and a developer certificate registered with the
tenant's Credential Vault.

```bash
# 1. Generate developer cert + key (one-time)
dt extension genca --ca-cert ca.pem --ca-key ca.key
dt extension gendevcert \
    --ca-cert ca.pem --ca-key ca.key \
    --dev-cert dev.pem --dev-key dev.key

# 2. Upload the CA cert to Dynatrace → Settings → Credential Vault
#    as a "Public certificate" so the tenant trusts your signing key.

# 3. Build (signs + zips into a .zip then wraps as a .zip-of-zip)
dt extension build \
    --extension-directory ./extension \
    --target-directory ./dist \
    --dev-cert dev.pem --dev-key dev.key \
    --extra-files-path ./

# 4. Upload to the tenant
dt extension upload \
    --tenant-url https://ipr61564.live.dynatrace.com \
    --api-token <token-with-extensions.write> \
    ./dist/custom_appworx-0.0.1.zip
```

The token needs scope `extensions.write` plus `extensionConfigurations.write`
to also create monitoring configurations from CLI; otherwise create them in the
UI under **Hub → Installed Extensions → AppWorx → Add monitoring configuration**.

## Known limitations

- **Dedup is in-memory.** On extension restart (config change, ActiveGate
  restart) the most recent `history_page_size` records are re-ingested once.
  If that's a problem in practice, persist `_seen_run_ids` to a file under
  `self.user_config_path()`.
- **The history endpoint returns the most recent N records.** If tasks are
  produced faster than `N / poll_interval`, some will be missed. Either raise
  `history_page_size` (max 1000) or shorten the poll interval.
- **`/auth/api/summary/agents/master` returns one master agent.** Other agents
  are not enumerated; if you have a list-agents endpoint, raise it and we'll
  add a collector.

## Security note

The original workflow JSON contained a Dynatrace API token in plaintext
inside the `run_javascript_*` task source. That token should be rotated —
it is exposed wherever those workflow exports have been stored. The
extension uses the Extension Framework's built-in ingestion path and does
not need a tenant-side API token.
