import {test} from 'node:test';
import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {readFileSync} from 'node:fs';
import worker, {normalize, changes, acceptSnapshot, deliver, poll, webhook, statusMessage} from '../src/worker.mjs';

// Exercise the exact SQL using SQLite, not a hand-written SQL-result mock.
class D1 {
  constructor() { this.db = new DatabaseSync(':memory:'); this.db.exec(readFileSync(new URL('../schema.sql', import.meta.url), 'utf8')); }
  prepare(query) {
    const db = this.db;
    const create = args => ({
      bind: (...args) => create(args),
      async first() { return db.prepare(query).get(...args) || null; },
      async all() { return {results: db.prepare(query).all(...args)}; },
      async run() { const rows = db.prepare(query).all(...args); return {results: rows, meta: {changes: db.prepare('SELECT changes() AS n').get().n}}; }
    });
    return create([]);
  }
  async batch(statements) {
    this.db.exec('BEGIN');
    try { const result = []; for (const s of statements) result.push(await s.run()); this.db.exec('COMMIT'); return result; }
    catch (e) { this.db.exec('ROLLBACK'); throw e; }
  }
  rows() { return this.db.prepare('SELECT * FROM journal ORDER BY rowid').all(); }
}
const now = Date.parse('2026-11-05T10:00:00Z');
function raw(at = '2026-11-05T10:00:00Z') {
  return {paper_only: true, generated_at: at, test_plan_id: 'synthetic-test', strategy_count: 1, stale_after_minutes: 75,
    cycle_mode: 'SIGNAL', global_risk: {status: 'ARMED', locked: false, manual_stop: false},
    strategies: [{id: 'test', name: 'Synthetic model', status: 'PAPER_EXPERIMENTAL', execution_lane: 'PAPER_EXPERIMENTAL',
      initial_capital: 1000, equity: 1000, realized_pnl: 0, closed_trades: 0, positions: [], trades: []}]};
}
const position = {symbol: 'TEST', entry_ts: '2026-11-05T10:10:00Z', qty: 10, entry_price: 1};
function nextWithPosition() { const v = raw('2026-11-05T10:30:00Z'); v.strategies[0].positions = [position]; return normalize(v, now + 1800000); }
function env(db) { return {DB: db, ENABLED: 'true', TELEGRAM_BOT_TOKEN: 'synthetic-not-a-secret', TELEGRAM_CHAT_ID: '123', TELEGRAM_WEBHOOK_SECRET: 'test-webhook'}; }
function request(message = '/stato', id = 1, chat = 123, secret = 'test-webhook') {
  return new Request('https://example.test/telegram', {method: 'POST', headers: {'X-Telegram-Bot-Api-Secret-Token': secret},
    body: JSON.stringify({update_id: id, message: {text: message, date: now / 1000, chat: {type: 'private', id: chat}}})});
}
test('first snapshot is baseline; never announces historical trades as new', async () => {
  const db = new D1(); await acceptSnapshot(db, nextWithPosition(), now + 1800000);
  assert.deepEqual(db.rows().map(v => v.kind), ['BASELINE']);
});
test('baseline freshness uses observation time instead of forcing a zero-minute age', () => {
  const events = changes(null, normalize(raw(), now), now + 1800000);
  assert.match(events[0].message, /Età: 30 min/);
});
test('same/older snapshot cannot regress state or duplicate journal', async () => {
  const db = new D1(); const s = normalize(raw(), now); await acceptSnapshot(db, s, now);
  assert.equal(await acceptSnapshot(db, s, now), false);
  assert.equal(await acceptSnapshot(db, normalize(raw('2026-11-05T09:00:00Z'), now), now), false);
  assert.equal(db.rows().length, 1);
});
test('atomic batch rollback prevents snapshot advance without journal', async () => {
  const db = new D1(); const first = normalize(raw(), now); await acceptSnapshot(db, first, now);
  db.db.exec("CREATE TRIGGER journal_failure BEFORE INSERT ON journal BEGIN SELECT RAISE(ABORT,'simulated failure'); END");
  await assert.rejects(acceptSnapshot(db, nextWithPosition(), now + 1800000));
  const saved = JSON.parse(db.db.prepare('SELECT snapshot FROM observer_state').get().snapshot);
  assert.equal(saved.at, first.at); assert.equal(db.rows().length, 1);
});
test('position open/close uses backend net PnL without charging fees twice', async () => {
  const db = new D1(); await acceptSnapshot(db, normalize(raw(), now), now);
  const opened = nextWithPosition(); await acceptSnapshot(db, opened, now + 1800000);
  const v = raw('2026-11-05T11:00:00Z'); v.strategies[0].closed_trades = 1;
  v.strategies[0].trades = [{...position, exit_ts: '2026-11-05T10:45:00Z', exit_price: 1.2, pnl: .4, fees: 1.6, reason: 'TEST'}];
  await acceptSnapshot(db, normalize(v, now + 3600000), now + 3600000);
  assert.equal(db.rows().filter(v => v.kind === 'OPEN').length, 1);
  const closed = db.rows().filter(v => v.kind === 'CLOSE'); assert.equal(closed.length, 1);
  assert.match(closed[0].message, /0,40 EUR/); assert.match(closed[0].message, /già nel netto/);
  assert.equal(db.rows().filter(v => v.kind === 'GAP').length, 0);
});
test('missing public trade history produces explicit gap, never invented PnL', () => {
  const v = raw('2026-11-05T11:00:00Z'); v.strategies[0].closed_trades = 15;
  const found = changes(nextWithPosition(), normalize(v, now + 3600000));
  assert.ok(found.some(v => v.kind === 'GAP' && v.message.includes('15 nuove')));
  assert.ok(found.some(v => v.kind === 'GAP' && v.message.includes('risultato n/d')));
  assert.ok(!found.some(v => v.kind === 'CLOSE'));
});
test('invalid/cohort-incomplete/real-mode payload is rejected', () => {
  for (const mutate of [v => v.paper_only = false, v => v.strategy_count = 7, v => v.strategies[0].positions = null,
    v => v.generated_at = 'broken', v => v.strategies.push(v.strategies[0])]) {
    const v = raw(); mutate(v); assert.throws(() => normalize(v, now));
  }
});
test('absent optional values show n/d; no fabricated zero capital', () => {
  const v = raw(); delete v.strategies[0].equity; delete v.strategies[0].realized_pnl;
  assert.match(statusMessage(normalize(v, now), now), /Equity virtuale: n\/d/);
  assert.match(statusMessage(normalize(v, now), now), /Realizzato: n\/d/);
});
test('webhook authentication and recipient allowlist fail closed', async () => {
  const db = new D1(), e = env(db);
  assert.equal((await webhook(request('/stato', 1, 123, 'wrong'), e, now)).status, 403);
  assert.equal((await webhook(request('/stato', 1, 456), e, now)).status, 200);
  delete e.TELEGRAM_CHAT_ID; await webhook(request(), e, now);
  assert.equal(db.rows().length, 0);
});
test('command reply queued durably and repeated Telegram update deduplicated', async () => {
  const db = new D1(), e = env(db); await acceptSnapshot(db, normalize(raw(), now), now);
  await webhook(request(), e, now); await webhook(request(), e, now);
  assert.equal(db.rows().filter(v => v.kind === 'COMMAND').length, 1);
});
test('send failure survives restart; 429 retry_after honored and success acknowledged', async () => {
  const db = new D1(), e = env(db); await acceptSnapshot(db, normalize(raw(), now), now);
  await deliver(e, now, async () => Response.json({ok: false, parameters: {retry_after: 600}}, {status: 429}));
  let r = db.rows()[0]; assert.equal(r.delivered_at, null); assert.equal(r.next_attempt, now + 600000);
  assert.equal(r.last_error, 'TELEGRAM_429'); assert.equal(r.last_http_status, 429);
  let count = 0; const send = async () => { count++; return Response.json({ok: true}); };
  await deliver({...e}, now + 599000, send); assert.equal(count, 0);
  await deliver({...e}, now + 600001, send); assert.equal(count, 1);
  await deliver({...e}, now + 700000, send); assert.equal(count, 1); assert.ok(db.rows()[0].delivered_at);
  assert.equal(db.rows()[0].last_error, null);
});
test('runtime failures persist only a safe error category, never credential text', async () => {
  const db = new D1(), e = env(db); await acceptSnapshot(db, normalize(raw(), now), now);
  await deliver(e, now, async () => { throw new TypeError('https://api.telegram.org/bot'+e.TELEGRAM_BOT_TOKEN); });
  assert.equal(db.rows()[0].last_error, 'TYPEERROR');
  assert.ok(!JSON.stringify(db.rows()).includes(e.TELEGRAM_BOT_TOKEN));
});
test('active delivery lease prevents a second sender claiming the same event', async () => {
  const db = new D1(), e = env(db); await acceptSnapshot(db, normalize(raw(), now), now);
  db.db.exec(`UPDATE journal SET lease_until=${now + 120000},lease_token='other'`);
  let sent = 0; await deliver(e, now, async () => { sent++; return Response.json({ok: true}); }); assert.equal(sent, 0);
  await deliver(e, now + 120001, async () => { sent++; return Response.json({ok: true}); }); assert.equal(sent, 1);
});
test('disabled integration makes no network call or state mutation', async () => {
  const db = new D1(); await poll({...env(db), ENABLED: 'false'}, now, () => assert.fail('network'));
  assert.equal(db.rows().length, 0);
  const response = await worker.fetch(new Request('https://x.test/health'), {ENABLED: 'false'}, {});
  assert.equal((await response.json()).enabled, false);
});
test('Cloudflare fetch dialect uses manual redirects for both source and Telegram', async () => {
  const db = new D1(), e = env(db); let sent = 0, source = 0;
  const cloudflare = async (url, options) => {
    if (options.redirect === 'error') throw new TypeError('Unsupported redirect mode');
    assert.equal(options.redirect, 'manual');
    if (url.startsWith('https://api.telegram.org/')) { sent++; return Response.json({ok: true}); }
    source++; return Response.json(raw());
  };
  await poll(e, now, cloudflare);
  assert.equal(source, 1); assert.equal(sent, 1);
  assert.ok(db.rows().find(v => v.kind === 'BASELINE').delivered_at);
});
test('source outage keeps valid state and limits warning to one per hour', async () => {
  const db = new D1(); await acceptSnapshot(db, normalize(raw(), now), now);
  const fail = async () => { throw Error('synthetic network failure'); };
  await poll({...env(db), TELEGRAM_BOT_TOKEN: ''}, now + 1000, fail);
  await poll({...env(db), TELEGRAM_BOT_TOKEN: ''}, now + 2000, fail);
  assert.equal(db.rows().filter(v => v.kind === 'SOURCE_ERROR').length, 1);
  assert.equal(JSON.parse(db.db.prepare('SELECT snapshot FROM observer_state').get().snapshot).at, raw().generated_at);
});
test('stale warning once per stale snapshot; daily summary once per Rome date', async () => {
  const db = new D1(), e = {...env(db), TELEGRAM_BOT_TOKEN: ''};
  const fetchSource = async () => Response.json(raw());
  const evening = Date.parse('2026-11-05T19:05:00Z');
  await poll(e, evening, fetchSource); await poll(e, evening + 300000, fetchSource);
  assert.equal(db.rows().filter(v => v.kind === 'STALE').length, 1);
  const daily = db.rows().filter(v => v.kind === 'DAILY'); assert.equal(daily.length, 1);
  assert.match(daily[0].message, /non sono il profitto della sola giornata/);
});
test('diary pagination and all read-only commands work without additional writes to Atlas', async () => {
  const db = new D1(), e = env(db); await acceptSnapshot(db, normalize(raw(), now), now);
  for (const [i, command] of ['/start', '/ai', '/posizioni', '/modelli', '/diario 2', '/stop'].entries()) {
    const r = await webhook(request(command, i + 10), e, now); assert.equal(r.status, 200);
  }
  const replies = db.rows().filter(v => v.kind === 'COMMAND'); assert.equal(replies.length, 6);
  assert.ok(replies.every(r => r.message.length < 4096 && !r.message.includes('undefined')));
  assert.match(replies.at(-1).message, /Nessun comando operativo/);
});
