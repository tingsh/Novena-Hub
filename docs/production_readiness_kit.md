# Novena Production Readiness Kit

Gateway network roles and automatic route failover require site qualification.
Declare field and uplink interfaces in Gateway configuration, use reachable
site health targets, and verify NetworkManager profiles and both uplink
layouts on hardware before enabling automatic failover for a customer. The
factory CM4 replay alone does not close this gate.

Last reviewed: 2026-10-30 (product polish candidate; public acceptance still pending)

This guide documents the repo-backed production assets and checks for Novena Hub. Use it together with `docs/production_deployment_plan.md`.

The deployment plan answers: "How do I set up the VPS and public cloud/DNS environment?"

This readiness kit answers: "What files, checks, env vars, backups, and smoke tests prove the repo is ready to run there?"

## Current CTO Verdict

The physical CM4 has now completed customer-browser factory-energy, cold-room and facilities/HVAC replays with simulated field devices. Claim, signed setup, live readings, customer-created alert lifecycles, field cable/host recovery and Wi-Fi buffer/replay have evidence. The secure Gateway release, Modbus discovery and Hub confirmation fixes are merged into both `main` branches through Hub PR #30 and Gateway PR #16. The public stack, real notification delivery and actual customer equipment have not passed acceptance. This kit therefore distinguishes a controlled investor showcase from a supervised three-customer pilot.

So the core deployment model stays the same:

```text
single VPS + Docker Compose + host Nginx + Cloudflare DNS
```

But the go-live checks are stricter than the original July version.

## Current Architecture Summary

Novena Platform has two runtime parts:

- Novena Hub: Django SaaS app for onboarding, dashboards, telemetry, alerts, automations, maintenance, billing, AI, SES email, WhatsApp, Business Impact reports, and governed control.
- Novena Gateway: Python edge runtime on Raspberry Pi CM4-class hardware. It connects field devices and sends MQTT telemetry to Hub.

The first production target remains a lean VPS deployment:

- Host Nginx for HTTPS and WebSocket reverse proxy.
- Django ASGI web app through Gunicorn/Uvicorn.
- PostgreSQL with TimescaleDB for relational and time-series data.
- Redis for cache, Celery, and Channels.
- Celery worker for background jobs.
- Celery Beat for scheduled dispatch/recovery jobs.
- MQTT consumer for Gateway telemetry/logs/attributes/RPC responses.
- Mosquitto with Dynamic Security for per-Gateway credentials.
- Local filesystem media for the first VPS deployment, including private Business Impact reports and equipment-request files.

Teacher note: ASGI is the Python web interface that supports both normal HTTP requests and WebSockets. Novena uses WebSockets on device detail pages, so production must run the ASGI app through an ASGI-capable worker.

Telemetry retention has two layers. Subscription plans cap customer-visible chart/API/export history, while TimescaleDB enforces the global physical cleanup window. The current global physical telemetry retention window is 90 days. This is intentional: upgrades can reveal previously stored telemetry inside the upgraded plan window, and downgrades shrink access immediately without requiring an immediate row purge.

## Active Repo Paths

Current local development checkout:

```bash
/home/shouheng/Projects/Novena-Platform/Novena-Hub
```

Recommended production server checkout:

```bash
/opt/novena/Novena-Hub
```

Do not treat old WSL paths or `/home/shouheng/Novena-Platform/Novena-Hub` as the current Ubuntu checkout.

## Deployment Asset Map

Production assets in this repo:

| Asset | Purpose |
| --- | --- |
| `Dockerfile.prod` | Production app image. Builds Vite assets, installs Python prod dependencies, runs as non-root `django`. |
| `docker-compose.prod.yml` | Production service graph for web, worker, Beat, MQTT consumer, Postgres/TimescaleDB, Redis, and Mosquitto. |
| `deploy/env/production.env.example` | Production-safe env template with placeholders only. |
| `deploy/nginx/novena.conf.example` | Host Nginx HTTPS reverse proxy with WebSocket headers. |
| `deploy/mosquitto/mosquitto.prod.conf` | Mosquitto listeners for internal Hub traffic, private Dynamic Security control, and public TLS MQTT. |
| `deploy/mosquitto/sync_tls_cert.sh` | Copies the Let's Encrypt MQTT certificate into a restricted broker-readable directory. |
| `deploy/mosquitto/init_dynsec.py` | Initializes private broker state from the production admin credentials without printing the password. |
| `deploy/certbot/novena-deploy-hook.sh` | Refreshes the broker certificate copy and restarts Mosquitto after renewal; reloads Nginx after web-certificate renewal. |
| `deploy/mosquitto/dynamic-security.example.json` | Safe seed/example for Dynamic Security roles. Real credentials must be generated on the server. |
| `deploy/backups/backup_postgres.sh` | Compressed Postgres/TimescaleDB backup. |
| `deploy/backups/backup_private_media.sh` | Backup for confidential reports and equipment-request files. |
| `deploy/backups/backup_mqtt_dynsec.sh` | Root-only live Mosquitto client/role-state backup. |
| `deploy/backups/restore_postgres.sh` | Guarded database restore tool. |
| `deploy/backups/backup_retention.sh` | Local daily/weekly/monthly retention cleanup. |
| `deploy/systemd/*.example` | Nightly backup timer examples. |
| `apps/web/management/commands/production_readiness_check.py` | App-level production preflight. |
| `docs/production_deployment_plan.md` | VPS/cloud setup guide. |
| `docs/production_backup_restore.md` | Backup and restore guide. |

The frontend production build includes the locked `gridstack` package used by the customizable Command Center. `npm run build` must pass before deploying a new image.

## DNS Records

Use Cloudflare DNS:

| Host | Type | Target | Cloudflare mode |
| --- | --- | --- | --- |
| `novenaplatform.com` | A | VPS public IP | Proxied |
| `www.novenaplatform.com` | CNAME | `novenaplatform.com` | Proxied |
| `app.novenaplatform.com` | A | VPS public IP | Proxied |
| `mqtt.novenaplatform.com` | A | VPS public IP | DNS only |

MQTT must be DNS only because standard Cloudflare proxying is HTTP(S), not raw MQTT.

## Required Environment Variables

Start from:

```bash
cp deploy/env/production.env.example deploy/env/production.env
```

Then fill real values. Important groups:

### Django and URLs

- `DJANGO_SETTINGS_MODULE=novena_hub.settings_production`
- `NOVENA_DEPLOYMENT_MODE=production`
- `DEBUG=False`
- `SECRET_KEY`
- `ALLOWED_HOSTS=novenaplatform.com,www.novenaplatform.com,app.novenaplatform.com`
- `MARKETING_SITE_DOMAIN=www.novenaplatform.com` (canonical public host; redirect apex to `www`)
- `APP_DOMAIN=app.novenaplatform.com`
- `SESSION_COOKIE_DOMAIN=.novenaplatform.com`
- `APP_BASE_URL=https://app.novenaplatform.com`
- `FRONTEND_ADDRESS=https://app.novenaplatform.com`
- `CORS_ALLOWED_ORIGINS`
- `CSRF_TRUSTED_ORIGINS`
- `USE_HTTPS_IN_ABSOLUTE_URLS=True`
- `HEALTH_CHECK_TOKENS`
- `ACCOUNT_EMAIL_VERIFICATION=mandatory` and `ACCOUNT_EMAIL_VERIFICATION_BY_CODE_ENABLED=True` for public customer signup. The production environment example keeps the owner-only trial defaults (`optional` and `False`); set both values in the private environment after SES delivery to a real inbox passes. Otherwise new accounts cannot finish signup.

### Database and Redis

- `POSTGRES_DB`
- `POSTGRES_USER`
- `POSTGRES_PASSWORD`
- `DATABASE_URL`
- `REDIS_URL`

### MQTT and Gateway Activation

- `MQTT_BROKER_HOST=mosquitto`
- `MQTT_BROKER_PORT=1883`
- `MQTT_CONSUMER_CLIENT_ID`
- `MQTT_PUBLISHER_CLIENT_ID`
- `MQTT_DYNSEC_PORT=1884`
- `MQTT_DYNSEC_ADMIN_USER`
- `MQTT_DYNSEC_ADMIN_PASS`
- `MQTT_PROVISIONING_REQUIRED=True`
- `MQTT_ACCEPT_LEGACY_SHARED_INBOUND=False`
- `GATEWAY_CLAIM_SECRET`
- `GATEWAY_ACTIVATION_ENCRYPTION_KEY`
- `PUBLIC_MQTT_BROKER_SCHEME=mqtts`
- `PUBLIC_MQTT_BROKER_HOST=mqtt.novenaplatform.com`
- `PUBLIC_MQTT_BROKER_PORT=8883`

`MQTT_PUBLISHER_CLIENT_ID` is a base name. Hub appends a process ID and random suffix for each web/Celery publisher, so concurrent processes do not evict one another from Mosquitto. After deploying publisher changes, recreate both `web` and `celery-worker`, then check their logs for repeated publisher disconnect/reconnect messages and run a read-only Gateway command. A broker TCP health check alone does not prove command delivery.

Teacher note: `GATEWAY_CLAIM_SECRET` protects the initial sticker claim code flow. `GATEWAY_ACTIVATION_ENCRYPTION_KEY` protects activation credentials and reissued claim credentials. After a secure release, the old sticker code is invalid and Novena support must reissue and install a new credential on the physical Gateway. Follow the [support recovery runbook](gateway_support_recovery.md). Apply `devices.0040` and `devices.0041` before enabling the new support actions.

### Signed Guided Setup and Governed Control

- `REMOTE_CONTROL_ACTIVE_SIGNING_KEY_ID`
- `REMOTE_CONTROL_SIGNING_KEYS`
- `REMOTE_CONTROL_AUDIT_RETENTION_DAYS=2555`
- `REMOTE_CONTROL_OUTBOX_*`
- `GATEWAY_CONFIG_ENVELOPE_TTL_SECONDS`
- `GATEWAY_CONFIG_OUTBOX_*`
- `GATEWAY_CONFIG_INTENT_TTL_SECONDS`
- `GATEWAY_CONFIG_APPLY_TIMEOUT_SECONDS`
- `GUIDED_SETUP_FIRST_TELEMETRY_TIMEOUT_SECONDS`

Guided Setup uses the same Ed25519 signing authority as governed remote commands. The Gateway must have the matching public key installed before it advertises `guided_setup_v1`.

Do not copy a Hub private signing key to a Gateway.

### Notifications and Billing

- SES: `EMAIL_BACKEND=anymail.backends.amazon_ses.EmailBackend`, `AWS_SES_REGION_NAME`, `AWS_SES_ACCESS_KEY_ID`, `AWS_SES_SECRET_ACCESS_KEY`, and a sender under a verified SES identity. SES sandbox recipients must also be verified; request production access before public signup. A verified sending domain does not create an inbox.
- Before enabling mandatory signup verification, send a test message to an inbox you control and confirm receipt, then use a disposable real email address to sign up, enter the 15-minute verification code, and prove the app rejects access before verification. Check invalid and expired codes, and sign in again to request a new code. The `.local` trial identity cannot receive mail and must not be used for this delivery test. Keep the console backend only for local development and the owner-only trial.
- WhatsApp: `WHATSAPP_PROVIDER=meta`, Meta phone number ID, access token, verify token, approved alert template.
- Stripe: `STRIPE_LIVE_MODE=False` is acceptable for unpaid pilots; live keys and `DJSTRIPE_WEBHOOK_SECRET` are required before paid rollout.
- Sentry: strongly recommended before technical canaries.

### Business Impact Reports and Media

- Use local filesystem media first: `USE_S3_MEDIA=False`.
- Ensure Compose mounts both `./media` and `./private_media`.
- Run both database and private-media backups.
- If you later enable S3-compatible media, configure `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, and `AWS_STORAGE_BUCKET_NAME`, then revise backup/restore expectations.

### Gateway OTA

OTA settings are present but optional for unpaid canaries:

- `NOVENA_OTA_SIGNING_PRIVATE_KEY`
- `NOVENA_OTA_SIGNING_KEY_ID`
- `NOVENA_OTA_MANIFEST_TTL_DAYS`

If the signing key is blank, do not use the OTA update flow. For pilots, it is acceptable to disable OTA operationally and update Gateway software manually through a controlled field procedure. Before paid rollout, signed OTA should be tested on representative CM4 hardware.

## Required Celery Beat Tasks

The merged Hub/Gateway baseline adds secure Gateway release and requires CM4 software advertising `secure_release_v1`. Deploy the compatible pair together, and reinstall/verify the CM4 from the selected Gateway release before the public replay.
The Hub sends a signed, claim-bound reset request and waits for its matching
receipt before revoking MQTT credentials. If the Gateway is offline, release
remains pending and the serial stays unavailable for another team. Operators
must restore Gateway connectivity or perform a controlled physical reset;
never bypass the pending state by editing inventory or disabling provisioning.
The `devices.0039_gateway_release_edge_reset_at` migration records this receipt.
After broker revocation, the Gateway must erase the former claim's operational
MQTT username, password and claim ID from its active and rollback configs.
The released Gateway needs a replacement claim credential from Novena support;
the original sticker code is invalid after release. Install the replacement
credential in the physical Gateway config before a new owner claims it. Hub
creates a fresh broker bootstrap client when that claim starts. Verify no
old field connectors or historical site snapshots remain before transferring
physical hardware to another customer.

`production_readiness_check` requires these scheduled tasks to exist:

- `apps.devices.tasks.dispatch_due_gateway_config_outboxes`
- `apps.devices.tasks.dispatch_due_gateway_releases`
- `apps.devices.tasks.dispatch_due_plan_reconciliations`
- `apps.devices.tasks.dispatch_due_remote_command_outboxes`
- `apps.devices.tasks.expire_and_retry_gateway_activations`
- `apps.devices.tasks.expire_control_activations`
- `apps.devices.tasks.check_device_heartbeats`
- `apps.devices.tasks.check_gateway_heartbeats`
- `apps.telemetry.tasks.flush_telemetry_buffer_task`
- `apps.telemetry.tasks.flush_logs_buffer_task`
- `apps.maintenance.tasks.generate_preventive_tickets`
- `apps.impact.tasks.dispatch_impact_refreshes`
- `apps.impact.tasks.dispatch_daily_impact_finalization`
- `apps.impact.tasks.dispatch_monthly_impact_reports`
- `apps.impact.tasks.cleanup_impact_history`

Teacher note: Celery Beat is the scheduler. It is what keeps background recovery work happening even if a web request or worker crashes halfway through a Gateway operation.

## First Server Build

Before starting Mosquitto, run `sudo bash deploy/mosquitto/sync_tls_cert.sh` and install `deploy/certbot/novena-deploy-hook.sh` into `/etc/letsencrypt/renewal-hooks/deploy/novena` as root with mode `0755`. The broker certificate copy at `deploy/mosquitto/certs/` must remain excluded from Git. Certbot's original private key is root-only; do not relax its permissions. Run `sudo certbot renew --dry-run` after the final Nginx site is active.

From `/opt/novena/Novena-Hub` on the VPS:

```bash
docker compose -f docker-compose.prod.yml config
docker compose -f docker-compose.prod.yml build
docker compose -f docker-compose.prod.yml up -d postgres redis mosquitto
docker compose -f docker-compose.prod.yml run --rm web python manage.py migrate
docker compose -f docker-compose.prod.yml run --rm web python manage.py verify_timescale
APP_GID=$(docker compose -f docker-compose.prod.yml run --rm --no-deps web id -g)
sudo chgrp "$APP_GID" static_root media private_media
sudo chmod 2775 static_root media
sudo chmod 2770 private_media
docker compose -f docker-compose.prod.yml run --rm web python manage.py collectstatic --noinput
docker compose -f docker-compose.prod.yml up -d
```

For the public marketing site on a fresh database, run the one-time content rollout in
`docs/marketing_site_launch.md` after migrations. It imports the tracked images into
Wagtail media and fills the public pages; `collectstatic` alone does not populate
Wagtail media. Use `--refresh` only for the initial rollout, because it replaces
edited page copy and images. Check that the public page loads both versioned
`/static/css/site-tailwind-*.css` and `/static/css/marketing-*.css` assets
referenced by the rendered HTML, and that its Wagtail images resolve under
`/media/`. Vite's manifest must reference new filenames when asset contents
change; Cloudflare and Nginx cache `/static/` paths for 30 days.

Deploy migrations before bringing the final app stack up. Web, worker, Beat, and MQTT consumer should run the same Git SHA.
The site country/time-zone rollout adds `django-countries`, `django-timezone-field`, and `tzdata` to the locked production image and applies additive `devices.0042_site_country`. Take the usual database backup before migrating. Existing sites keep a blank country until edited; new Add Site and onboarding forms require a country and an explicit IANA time-zone selection. Smoke test a new site and an existing-site edit after deployment, including a site in a different time zone from the team account.
The customer support case and alert cleanup changes apply additive `support.0001_initial` and `alerts.0007_alert_archival` migrations. Include both tables in normal PostgreSQL backups. After migrating, submit a test support case and confirm the saved case number, internal notification, and customer acknowledgement; archive and restore a resolved test alert without deleting customer history. Do not use a customer incident for this smoke test.
Record the reviewed Hub and Gateway SHAs and image digests before deploying. Hub `main` includes the E2E fixes through PR #30 (`86f8e20` at this review); Gateway `main` includes the matching edge fixes through PR #16 (`f2f7f84`). Build an immutable release pair from those commits or later reviewed commits, then run the public-server and CM4 smoke tests; merging source does not itself deploy it.
For customer template sharing, apply `devices.0034_templatesharesubmission` before exposing the Hub UI. Confirm staff can see the Template share submissions admin queue and that customer submissions remain team-private. The new table is covered by PostgreSQL backup and restore; see `docs/product/customer_template_review.md` for review and rollback rules.
For template system v2, apply `devices.0035` and `0036`, then run `python manage.py migrate_template_request_files` and `python manage.py migrate_template_request_files --apply` before exposing customer pages. Verify a second dry run finds zero public manuals, Nginx denies the old public request-document path, and customer/staff downloads require authentication. Private request files are included in the `private_media` backup. The staff quote/delivery workflow and rollback procedure are in `docs/product/template_system_v2.md`.
For the Device Template Library, back up PostgreSQL and apply `devices.0037` and `0038` before exposing its navigation entry. `0038` retires unsafe public seeds from new selection without deleting assigned revisions; review those retired rows and any affected installed equipment before onboarding new devices. Smoke test pre-Gateway browsing and private drafts, exact-model search, team isolation, saved revisions, the Guided Setup handoff and live-test/deploy separation. See `docs/product/device_template_library.md` for publication rules and rollback.
For the energy catalog release, run `python manage.py import_energy_catalog --dry-run` from the new web image after migrations. Review the listed legacy templates and assigned-device counts, then run `python manage.py import_energy_catalog` from that image. The importer retires legacy energy maps from new selection but preserves every assigned device and its pinned template revision. Deploy the matching Gateway decoder before live testing ABB invalid-value sentinels and nonfinite meter values. New maps enter as documented drafts; do not promote them to field verified until representative hardware readings match the meter display or an independent reference. The source and qualification checklist are in `docs/product/energy_template_catalog.md`.
The automation notification path requires `events.0004_automation_email_type` and an active Celery worker. After deployment, exercise a disposable automation email to a designated test recipient and verify both its `EmailDelivery` status and receipt outside the Hub. A queued automation log or local console email alone does not prove delivery.
No alert rule should be created by Gateway or equipment onboarding. In a disposable pilot tenant, verify that a customer explicitly creates the first rule after deployment, that it triggers and resolves on a mapped signal, and that its approved external notification reaches a real recipient. Keep write-back, OTA and unqualified autonomous actions disabled for the first read-only pilot.

## Mosquitto Dynamic Security

Production Mosquitto expects:

```text
deploy/mosquitto/data/dynamic-security.json
```

Do not use the development file from a local broker.

Current Hub behavior:

- Hub uses Dynamic Security admin credentials on internal port `1884`.
- Hub creates per-Gateway operational clients and per-Gateway bootstrap clients during claim/provisioning.
- Provisioning retries replace the operational client's managed role list with the
  shared `gateway` role and its serial-scoped role. Do not attach custom roles to
  managed Gateway clients; retries deliberately remove unrelated grants. This
  avoids Mosquitto 2.0 rejecting duplicate `addClientRole` assignments.
- Each Gateway should publish only to serial-scoped topics such as `v1/gateway/{serial}/telemetry`.
- `MQTT_ACCEPT_LEGACY_SHARED_INBOUND=False` must stay false for production customer traffic.

The readiness command checks Dynamic Security JSON files for unsafe shared publish ACLs such as `v1/gateway/telemetry` on non-admin roles.

## Production Readiness Command

Run:

```bash
docker compose -f docker-compose.prod.yml run --rm web python manage.py production_readiness_check
```

For machine-readable output:

```bash
docker compose -f docker-compose.prod.yml run --rm web python manage.py production_readiness_check --json
```

Current blocker checks include:

- production settings module;
- `DEBUG=False`;
- custom `SECRET_KEY`;
- custom `GATEWAY_CLAIM_SECRET`;
- configured `GATEWAY_ACTIVATION_ENCRYPTION_KEY`;
- no wildcard `ALLOWED_HOSTS`;
- production domains present;
- HTTPS app base URL;
- HTTPS absolute URLs;
- production CSRF trusted origins;
- required Celery Beat tasks;
- non-default Dynamic Security credentials;
- required Gateway MQTT provisioning enabled;
- legacy shared inbound MQTT disabled;
- no unsafe shared Gateway publish ACLs in Dynamic Security files;
- SES configured;
- WhatsApp configured when provider is `meta`;
- health check token configured;
- database connection;
- TimescaleDB extension and telemetry hypertable;
- Redis connectivity;
- MQTT broker connectivity;
- managed command signing key configured;
- remote-control audit retention at least seven years;
- controlled teams have acknowledged policy bundles;
- Guided Setup TTL/retry bounds;
- private Business Impact and template-request storage separated from public media;
- WeasyPrint import works for PDF rendering.

The readiness command's Timescale check verifies only extension and hypertable existence. It does **not** verify the Community license, compression, hourly continuous aggregate or scheduled policies. Run `scripts/database/verify_timescale_policies.sql` through `psql -X -v ON_ERROR_STOP=1` after migrations; its final `PASS` line is required before customer telemetry. This closes the Ubuntu Apache-package failure mode that the basic check missed. See the exact Compose command in `docs/production_deployment_plan.md`.

Warnings include:

- Stripe test mode, which is acceptable for unpaid pilots.
- Missing Stripe webhook secret, acceptable only before paid launch.
- Missing Sentry, not ideal but not a hard blocker.

## Backup And Restore

Read `docs/production_backup_restore.md` before inviting pilots.
For the DigitalOcean trial, follow `docs/cloudflare_r2_backup_runbook.md` for the private encrypted R2 copy and a disposable restore drill.

Minimum routine:

```bash
sudo systemctl start novena-postgres-backup.service
sudo systemctl start novena-mqtt-backup.service
sudo systemctl show novena-postgres-backup.service novena-mqtt-backup.service -p Result
```

The Mosquitto Dynamic Security backup is implemented but still needs to be installed and tested on the public server. Its state at `deploy/mosquitto/data/dynamic-security.json` changes as claims and releases occur. Configure restricted off-server upload and prove a disposable broker-state restore alongside matching PostgreSQL and private-media backups before inviting customers; keep environment secrets in a separate restricted vault. Do not describe the backups as a complete disaster-recovery plan until that drill passes.

For the first restore drill, create a disposable empty TimescaleDB database and follow `docs/cloudflare_r2_backup_runbook.md`. Set `RESTORE_DATABASE_URL` to that database using a cluster administrator connection; the restore script creates the `novena` role there if it is missing. Set `BACKUP_FILE` to the downloaded dump and `RESTORE_CONFIRM=restore-now`, then run `deploy/backups/restore_postgres.sh`. Never point this drill at the live database.

Also restore private media into a disposable directory and confirm Business Impact reports and equipment-request files match restored database rows.

Teacher note: a database restore recovers rows. It does not automatically recover files stored on disk. That is why private report backup is separate.

## Go-Live Smoke Test

For a controlled investor showcase, use clearly labelled sample data and complete production preflight, HTTPS/WebSocket, MQTT TLS if a Gateway is attached, tenant/access isolation, and backup/rollback checks. Before inviting customers, complete the full list:

1. `https://www.novenaplatform.com` loads the public site, and the apex redirects there.
2. `https://app.novenaplatform.com` loads login/signup.
3. `/health/?token=<token>` returns healthy.
4. `production_readiness_check` has no `FAIL` results.
5. WebSocket live telemetry works on a device detail page.
6. Gateway connects to `mqtts://mqtt.novenaplatform.com:8883`.
7. Gateway claim creates managed MQTT credentials.
8. Serial-scoped MQTT accepts correct Gateway topics and rejects cross-Gateway/shared-topic misuse.
   Verify that a claimed Gateway publishes an operational attribute heartbeat with
   `status=online`, software version, and clock readiness. Connectivity diagnostics
   alone must leave Guided Setup blocked with a clear missing-heartbeat reason.
9. Guided Setup sends signed config and receives matching acknowledgement evidence.
10. First telemetry reaches TimescaleDB and the correct customer dashboard.
11. A customer-created alert triggers, is acknowledged and resolves, and at least one approved external notification channel reaches its designated recipient. Test WhatsApp separately before enabling that channel for customers.
12. Business Impact private report generation and authorized download works.
13. PostgreSQL, private media and Mosquitto Dynamic Security backups and restore drills pass, as do application and Gateway rollback rehearsals.
14. Stripe webhook signature validation is configured before paid rollout.
15. Two disposable tenants prove HTTP, template, telemetry and serial-scoped MQTT isolation; secure Gateway release/reclaim and offline-pending behavior work on the release pair.
16. Each first-customer exact device map is compared against a physical display or independent reference, including units and CT/PT scaling.
17. On the deployed Hub, use a site-limited disposable member to verify Site A list, detail, history, CSV and WebSocket access while direct Site B URLs and POSTs are denied. Site-limited accounts are intentionally read-only outside the audited monitoring routes; do not assign them to a pilot that requires setup or actions until those workflows have object-level site approval.
18. Confirm the Site and public Shared Link display observed kWh only with fresh, sufficiently covered import-energy counters; gaps and counter resets show unavailable. Compare a local-day boundary and two meters against physical readings. A Shared Link must be previewed before activation, then password, expiry, revocation, alert value and tenant scope must be browser checked before external use.
19. Verify alert creation begins paused with notifications off, review/enable is deliberate, and no onboarding step creates a rule. Check an unassigned work item sends nothing, a contractor token cannot close a ticket, and calendar/usage preventive schedules trigger exactly once with a valid baseline.
20. Test a seven-day chart with early and late samples and a CSV above 5,000 rows on the deployed database. Streaming CSV now returns the selected visible window; monitor export duration and memory with production-sized data.

## Hardware Replay Handoff

Hardware replay should prove this path:

```text
field device -> Novena Gateway -> mqtt.novenaplatform.com:8883 -> Mosquitto -> mqtt_consumer -> TimescaleDB -> dashboard -> alert -> email/WhatsApp -> maintenance ticket
```

Do not use `pilot_readiness_audit keepalive` during physical replay. Physical Gateways must prove heartbeat, discovery, telemetry, alerting, buffering, restart recovery, and configuration acknowledgement themselves.
Stop the Gateway attribute heartbeat worker during a replay and confirm that the
service reports failure and restarts, then resumes full heartbeats before setup advances.

## Current Release Gates

As of 2026-10-28, the local CM4 has passed the three simulator workflows plus bounded field cable/host and Wi-Fi outage replays. The reviewed Hub/Gateway source pair is merged. Remaining gates for the first **supervised, read-only** customer are deploying that exact pair, real public-server preflight and restore, external alert receipt, two-tenant isolation, and that customer's exact equipment qualification. The intermittent Laptop 2 port-502 timeout remains an open reliability risk. The deferred 24-hour cold-room soak and second-uplink automatic failover are not passed; record the pilot's monitoring/recovery boundaries honestly. Governed write-back, paid Stripe billing, inbound WhatsApp and OTA require their own acceptance before those functions are enabled. Complete the three-customer technical canary before widening to a broader cohort.

## Rollback Basics

For a normal bad deploy:

1. Revert to the previous Git SHA.
2. Rebuild the production image.
3. Restart web, worker, Beat, and MQTT consumer.
4. Run readiness and smoke tests.

For a bad database migration:

1. Stop web, worker, Beat, and MQTT consumer.
2. Take a backup of the broken current state.
3. Restore the last known-good backup only if data is corrupted.
4. Deploy the matching code version.
5. Run migrations and readiness checks.

For governed remote-control deployments, keep command workers stopped after restore and run the governed-control recovery reset from `docs/governed_remote_control_operations.md`. Restored command/outbox rows must not execute accidentally.
If reverting to a code version before the energy catalog picker filter, verify energy template selection before onboarding another meter: that older code may show legacy rows that the importer retired. Do not reverse `devices.0033_energy_template_catalog` while devices reference catalog revisions; retain the columns and rows or restore a matching database backup.
If reverting to code before customer template sharing, keep `devices.0034_templatesharesubmission` and its rows. Sharing and the review queue will be unavailable on the older code, but retaining the table preserves customer submissions for a later forward deploy.
If reverting the Device Template Library UI, retain `devices.0037`–`0038` and their rows. Saved revisions, drafts and anonymous community publication records remain in PostgreSQL; restoring a pre-migration backup would discard work created after that snapshot. Do not reactivate retired public templates without a new evidence review.

## Upgrade Path

Stay lean for unpaid canaries. Around 20 paying customers, or sooner if customers rely on Novena operationally, plan to:

- migrate Postgres/TimescaleDB to a managed database if TimescaleDB extension support fits;
- move media/private reports to object storage with versioning;
- add GitHub Actions deployment with manual approval;
- add external uptime monitoring;
- consider a separate MQTT VPS if gateway traffic grows;
- add centralized log retention and alerting.
# Six-slot onboarding release gate

Deploy Hub migrations `devices.0043`–`0049` before serving the revised onboarding UI. Import the updated energy catalog in the same release: `python manage.py import_energy_catalog --dry-run`, inspect the seven new current revisions, then run `python manage.py import_energy_catalog`. Confirm older revisions remain pinned to existing devices and are absent from new selection. Configure a private Stripe Custom product with product metadata `novena_plan=custom` only for staff-sold subscriptions; do not add a public price or checkout. Staff may add a per-device reading allowance only after the team's Custom subscription is active. Record the approval reason and reviewer in Django admin. Run the PM5340 Product ID, five-reading, optional replacement, six-reading draft, and signed Gateway active-ack tests before release. The physical CM4/public-Hub replay remains a separate acceptance gate.
