# ATLAS Telegram observer

Status: implemented and tested locally; not deployed or connected to Telegram yet.
User chose a dedicated bot and supplied `tlsbot` as its name. Verify the actual
BotFather username with `getMe` before activation; do not assume a display name
identifies the bot.

## Boundaries

- Independent Cloudflare Worker + private D1 journal. Polls the existing public
  `atlas-dashboard/data/strategies.json` every five minutes.
- No changes to Atlas, its workflows, private checkpointed files, dashboard or
  `DASHBOARD_TOKEN`. No GitHub credentials, exchange credentials, orders or
  strategy controls. No additional AI/LLM calls or token costs.
- All seven crypto models are observed from the JSON; counts and balances are
  derived, never hardcoded. The optional S&P demo is not included in this first
  observer version; adding a second source is separate observability work.
- Read-only commands: `/stato`, `/posizioni`, `/modelli`, `/ai`, `/diario`,
  `/diario 2`, `/help`. There is no `/stop`, `/trade` or parameter-edit command.
- Automatic alerts: newly observed PAPER openings/closings, model status changes,
  risk changes, stale snapshots and read failures. Journal includes published
  cycles and changes to the preferred AI model. Daily cumulative test summary
  after 20:00 Europe/Rome; summer/winter time handled by the time zone.
- AI text reports actual published fields; it does not manufacture live thought
  processes or new recommendations.

## Security and delivery

- Three required secrets: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`,
  `TELEGRAM_WEBHOOK_SECRET`. Never put these in Git, URLs, chat or console output.
- Telegram webhook requires its secret header, a recent private-chat message and
  the configured recipient ID. No open registration or public journal endpoint.
- D1 atomically commits normalized latest snapshot and journal/outbox events;
  optimistic concurrency rejects stale writers. Source failures preserve last
  valid data. Delivery acknowledgement is separate from observation.
- Stable event IDs deduplicate repeated snapshots and incoming Telegram updates.
  An outbox lease avoids concurrent senders. Failed sends persist with backoff;
  Telegram `retry_after` is respected. The cron retries without a PC running.
- At-least-once delivery: if Telegram accepts a message but acknowledgement is
  lost before D1 records success, a retry can duplicate that message. No claim of
  exactly-once external delivery.
- First snapshot establishes a baseline: historical trades are not sent as new.
  The public JSON contains limited recent trade details. Outages can leave gaps;
  count mismatches and disappearing positions without a closing detail are
  explicitly reported, without invented fills/PnL. This is an observed diary,
  not a replacement for the private complete ledger or checkpoint.
- Every published snapshot gets one journal entry; unchanged snapshots are not
  repeatedly recorded. Alerts follow actual publication, normally within the
  five-minute observer interval plus GitHub/raw-cache and scheduling latency.
  Polling does not make Atlas trade or scan more frequently.
- Stale threshold comes from `stale_after_minutes`; if absent, no arbitrary
  threshold is invented. Optional missing numeric fields render as `n/d`.

## Deployment checklist

1. Confirm BotFather's exact bot username; start a private chat with that bot.
2. Authenticate Wrangler to the intended Cloudflare account. The local CLI's
   previous OAuth session was expired during preparation. Browser console access
   was verified; no Worker or D1 has been created by this integration yet.
3. Create a NEW D1 database named `atlas-telegram-journal`; record its ID in a
   local deployment config. Do not reuse another app's D1 or Telegram bot.
4. Apply `schema.sql` to that new database; bind it as `DB`.
5. Deploy the actual `src/worker.mjs` with `ENABLED=false`. The checked-in
   `wrangler.jsonc` deliberately has a placeholder DB ID and is disabled.
6. Add the three secrets securely. Use a random webhook secret of at least 32
   URL-safe characters. Obtain and verify the recipient's private Telegram chat
   ID; never auto-enroll the first stranger who contacts the bot.
7. Set `ENABLED=true` and verify `/health` identifies the Atlas observer.
8. Register the webhook with `scripts/configure-telegram.mjs`. Supply secrets
   through environment variables; also supply `EXPECTED_BOT_USERNAME` and
   `ATLAS_WORKER_URL` (dedicated `https://...workers.dev/` origin).
   The script verifies bot identity, refuses to replace another webhook, checks
   the actual Worker health, registers commands, then re-reads webhook status.
9. Send `/stato` yourself; verify its reply on your phone and the durable journal
   delivery acknowledgement. Verify a scheduled snapshot acquisition, then the
   next genuine PAPER event. Do not manufacture a trade to test alerts.
10. Monitor Free-plan CPU time, request/D1 quotas and journal storage. Keep this
    service on Free; a paid plan is not authorized. No retention deletion is
    enabled: preserve the test diary, then export/archive by an explicit policy.

## Commands

```text
node --check src/worker.mjs
node --check scripts/configure-telegram.mjs
node --test tests/*.test.mjs
wrangler d1 create atlas-telegram-journal
wrangler d1 execute atlas-telegram-journal --remote --file schema.sql
wrangler deploy --config wrangler.local.jsonc
node scripts/configure-telegram.mjs
```

Tests use Node 24's built-in SQLite against the actual SQL. No runtime package
dependency. Wrangler is deployment tooling only.

## Costs and sources

- Five-minute cron: about 288 observer invocations/day, plus Telegram commands;
  no additional GitHub Actions minutes. Actual usage must be checked after deploy.
- Workers Free: 100,000 requests/day, 10 ms CPU/invocation. D1 Free: 5 million
  rows read/day, 100,000 rows written/day, 5 GB account storage; limits shared
  with other services on the account. Request volume is small; Free suitability
  still requires measuring CPU time in the real runtime.
- https://developers.cloudflare.com/workers/platform/pricing/
- https://developers.cloudflare.com/d1/platform/pricing/
- https://developers.cloudflare.com/d1/worker-api/d1-database/
- https://core.telegram.org/bots/api#setwebhook

## Current verification

- 19 tests passed locally: 15 observer tests cover baseline, stale snapshots, rollback,
  openings/closings, missing history, malformed/non-paper payload rejection,
  missing fields, owner-only webhook, deduplication, Telegram 429 recovery,
  leases, disabled mode, fetch failures, daily summary and diary commands.
  Four setup tests cover exact bot identity, webhook ownership, disabled Worker,
  configuration validation and credential-free result output.
- A pinned real public snapshot normalized successfully with all seven models.
- JavaScript syntax checks and Wrangler deployment dry-run passed (20.11 KiB
  source upload, 6.96 KiB gzip). This did not deploy or modify any cloud resource.
- The dashboard Hello World creation path was rejected by automatic approval
  review because it would publish unrelated placeholder code; no placeholder was
  deployed. Use direct deployment of the tested Atlas source instead.
- Live deployment, Free-plan CPU usage,
  webhook identity and phone receipt are pending credentials/activation.
