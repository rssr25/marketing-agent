# Operations

## Running

- **One process:** `marketing-agent serve` runs the dashboard and the scheduler. Behind a reverse proxy,
  bind to `127.0.0.1` and let the proxy terminate TLS.
- **On your own computer:** the team works while the program runs and the computer is awake. What it missed, such
  as the nightly planning, it makes up for when the computer is back. A message can only go out while the program
  runs; one whose day passed meanwhile waits for a new time. For posts that must be punctual, use a machine that
  is always on.
- **Separate scheduling:** `marketing-agent serve --no-scheduler` plus cron, systemd timers or Kubernetes
  CronJobs calling `marketing-agent run <job>`. Lease locks prevent overlapping runs.
- **Docker:** `docker compose up -d --build` with your project in `./project`. Add `--profile postgres` and
  set `MA_DATABASE_URL` for PostgreSQL.

Example systemd unit:

```ini
[Unit]
Description=marketing-agent
After=network-online.target

[Service]
User=marketing
WorkingDirectory=/srv/marketing
Environment=MA_CONFIG=/srv/marketing/config.yaml
ExecStart=/srv/marketing/.venv/bin/marketing-agent serve --host 127.0.0.1 --port 8000
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

## Database

SQLite (default) suits a single instance. Use PostgreSQL (`pip install "marketing-agent[postgres]"`,
`database.url: postgresql+psycopg://...`) for several instances or larger teams. `serve` applies migrations on
start; `marketing-agent db upgrade` does it explicitly.

Back up the database daily. It holds the audit log, consent records and the publishing history.

## Monitoring

- `GET /healthz` returns status, version and whether publishing is paused.
- The dashboard's Team page shows each job's last run, its next one and any error; the `job_runs` table keeps
  every run.
- Set `MA_LOG_JSON=1` for JSON logs.
- Route `failed` and `needs_attention` events to a notifier someone watches.

## Going live, channel by channel

1. Fill the knowledge base, especially `organization.imprint_url` and `address`.
2. Keep every channel on `type: console` and run a few cycles; read what lands in `data/outbox`.
3. Switch one channel to its provider, add credentials, run `marketing-agent doctor --online`.
4. Send yourself a test from an email item ("Send me a test").
5. Repeat for the next channel. Consider `auto_with_veto` for low-risk social posts only after a clean season.

## Upgrading

```bash
pip install --upgrade git+https://github.com/rssr25/marketing-agent
marketing-agent db upgrade
marketing-agent doctor
```

## Emergencies

`marketing-agent pause` (or "Pause everything" in the dashboard) stops the Publisher immediately. Scheduled
items stay scheduled; nothing is lost. An admin resumes with `marketing-agent resume`.

A message goes out on the day it was written and approved for, or not at all. When that day passes because
sending was paused, or the computer was off, the message comes back to Today and waits for a new time and a new
OK. So neither a pause nor a closed laptop ends in a Christmas greeting in January.
