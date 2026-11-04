// Independent observer: public snapshots in, private notifications out.
// No GitHub write credentials, market calls, strategy changes or order APIs.
const DEFAULT_SOURCE = 'https://raw.githubusercontent.com/mondaytv/atlas-dashboard/data/strategies.json';
const finite = v => typeof v === 'number' && Number.isFinite(v);
const text = v => typeof v === 'string' ? v.slice(0, 180) : 'n/d';
const money = v => finite(v) ? `${v.toLocaleString('it-IT', {minimumFractionDigits: 2, maximumFractionDigits: 2})} EUR` : 'n/d';
const price = v => finite(v) ? `${v.toLocaleString('it-IT', v !== 0 && Math.abs(v) < .01 ? {maximumSignificantDigits: 6} : {maximumFractionDigits: 6})} EUR` : 'n/d';
const stamp = v => Number.isFinite(Date.parse(v)) ? new Date(v).toLocaleString('it-IT', {timeZone: 'Europe/Rome'}) : 'n/d';
const sum = values => values.length && values.every(finite) ? values.reduce((a, b) => a + b, 0) : null;
const identity = p => [p.symbol, p.entry_ts].join('|');
const tradeIdentity = (model, t) => [model, t.symbol, t.entry_ts, t.exit_ts].join('|');
const object = value => value && typeof value === 'object' && !Array.isArray(value);
const list = value => Array.isArray(value) ? value : [];
const sql = (db, query, ...args) => db.prepare(query).bind(...args);
const help = 'ATLAS — solo PAPER\n/stato — capitale e aggiornamento\n/posizioni — posizioni simulate\n/modelli — conti diagnostici\n/ai — ultima decisione pubblicata\n/diario — ultimi 6 eventi; /diario 2 per i precedenti\n/help — comandi\nNessun comando operativo o ordine reale.';

export async function digest(value) {
  const bytes = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(value));
  return [...new Uint8Array(bytes)].map(x => x.toString(16).padStart(2, '0')).join('');
}

export function normalize(raw, now = Date.now()) {
  if (!object(raw) || raw.paper_only !== true || !Array.isArray(raw.strategies) || !raw.strategies.length ||
      !Number.isFinite(Date.parse(raw.generated_at)) || Date.parse(raw.generated_at) > now + 300000 ||
      typeof raw.test_plan_id !== 'string' || !raw.test_plan_id) throw new Error('INVALID_PAPER_SNAPSHOT');
  const ids = new Set();
  const models = raw.strategies.map(m => {
    if (!object(m) || typeof m.id !== 'string' || !m.id || ids.has(m.id) ||
        !Array.isArray(m.positions) || !Array.isArray(m.trades)) throw new Error('INCOMPLETE_MODEL');
    ids.add(m.id);
    for (const p of m.positions) {
      if (!object(p) || typeof p.symbol !== 'string' || !Number.isFinite(Date.parse(p.entry_ts)) ||
          !finite(p.qty) || p.qty <= 0 || !finite(p.entry_price) || p.entry_price <= 0) throw new Error('INVALID_POSITION');
    }
    for (const t of m.trades) {
      if (!object(t) || typeof t.symbol !== 'string' || !Number.isFinite(Date.parse(t.entry_ts)) ||
          !Number.isFinite(Date.parse(t.exit_ts))) throw new Error('INVALID_TRADE');
    }
    return {id: m.id, name: text(m.name), status: text(m.status), lane: text(m.execution_lane),
      equity: finite(m.equity) ? m.equity : null, initial: finite(m.initial_capital) ? m.initial_capital : null,
      realized: finite(m.realized_pnl) ? m.realized_pnl : null,
      closed: Number.isInteger(m.closed_trades) && m.closed_trades >= 0 ? m.closed_trades : null,
      positions: m.positions.map(p => ({symbol: p.symbol, entry_ts: p.entry_ts, entry_price: p.entry_price, qty: p.qty})),
      trades: m.trades.map(t => ({symbol: t.symbol, entry_ts: t.entry_ts, exit_ts: t.exit_ts,
        entry_price: t.entry_price, exit_price: t.exit_price, pnl: t.pnl, fees: t.fees, reason: text(t.reason)})),
      decisions: list(m.agent?.top_decisions).map(t => ({symbol: text(t.symbol), decision: text(t.decision),
        regime: text(t.regime), confidence: finite(t.confidence) ? t.confidence : null,
        threshold: finite(t.threshold) ? t.threshold : null}))};
  });
  if (raw.strategy_count != null && raw.strategy_count !== models.length) throw new Error('INCOMPLETE_COHORT');
  const risk = object(raw.global_risk) ? raw.global_risk : {};
  return {at: raw.generated_at, cohort: raw.test_plan_id, mode: text(raw.cycle_mode), models,
    staleAfter: finite(raw.stale_after_minutes) && raw.stale_after_minutes > 0 ? raw.stale_after_minutes : null,
    risk: {status: text(risk.status), locked: typeof risk.locked === 'boolean' ? risk.locked : null,
      manual: typeof risk.manual_stop === 'boolean' ? risk.manual_stop : null, reason: text(risk.lock_reason)},
    scout: {analyzed: raw.ai_pipeline?.scout?.tickers_analyzed ?? null, shortlist: raw.ai_pipeline?.scout?.shortlist_size ?? null},
    preferred: text(raw.ai_pipeline?.learning?.preferred_model?.name)};
}

export function statusMessage(s, now = Date.now()) {
  if (!s) return 'ATLAS PAPER\nNessuno snapshot acquisito. Il diario inizierà dal primo dato valido.';
  const capital = sum(s.models.map(m => m.initial));
  const equity = sum(s.models.map(m => m.equity));
  const age = Math.max(0, (now - Date.parse(s.at)) / 60000);
  const freshness = s.staleAfter == null ? 'soglia freschezza n/d' : age > s.staleAfter ? 'DATI FERMI' : 'aggiornato';
  return `ATLAS — PAPER ONLY\nSnapshot: ${stamp(s.at)}\nEtà: ${Math.floor(age)} min · ${freshness}\n` +
    `Capitale iniziale virtuale: ${money(capital)}\nEquity virtuale: ${money(equity)}\n` +
    `Variazione totale: ${money(finite(capital) && finite(equity) ? equity - capital : null)}\n` +
    `Realizzato: ${money(sum(s.models.map(m => m.realized)))}\n` +
    `Posizioni simulate: ${s.models.reduce((n, m) => n + m.positions.length, 0)}\n` +
    `${s.models.length} conti diagnostici indipendenti; non un portafoglio reale.\nUltimo ciclo: ${s.mode}`;
}

export function changes(previous, next, observedAt = Date.now()) {
  const events = [];
  const add = (key, kind, at, message, notify = true) => events.push({key, kind, at, message, notify: +notify});
  if (!previous || previous.cohort !== next.cohort) {
    add(`baseline:${next.cohort}:${next.at}`, 'BASELINE', next.at,
      `${previous ? 'Cambio coorte osservato' : 'Diario Atlas avviato'}. Stato iniziale acquisito senza reinviare operazioni precedenti.\n${statusMessage(next, observedAt)}`);
    return events;
  }
  add(`cycle:${next.cohort}:${next.at}`, 'CYCLE', next.at,
    `Ciclo ${next.mode} pubblicato. ${next.models.length} modelli. Equity virtuale ${money(sum(next.models.map(m => m.equity)))}.`, false);
  if (previous.staleAfter != null && Date.parse(next.at) - Date.parse(previous.at) > previous.staleAfter * 60000) {
    add(`resumed:${next.at}`, 'RECOVERY', next.at, `Aggiornamenti Atlas ripresi. Nuovo snapshot: ${stamp(next.at)}. Il diario può avere lacune durante l’interruzione.`);
  }
  for (const m of next.models) {
    const old = previous.models.find(p => p.id === m.id);
    if (!old) {
      add(`model-added:${m.id}:${next.at}`, 'MODEL', next.at, `Nuovo modello osservato: ${m.name}. Posizioni acquisite come baseline.`);
      continue;
    }
    for (const p of m.positions) if (!old.positions.some(v => identity(v) === identity(p))) {
      add(`open:${next.cohort}:${m.id}:${identity(p)}`, 'OPEN', p.entry_ts,
        `APERTURA PAPER\n${m.name} · ${p.symbol}/EUR\nIngresso: ${price(p.entry_price)}\nQuantità: ${p.qty}\nOra ingresso: ${stamp(p.entry_ts)}\nNessun ordine reale.`);
    }
    const added = m.trades.filter(t => !old.trades.some(v => tradeIdentity(m.id, v) === tradeIdentity(m.id, t)) &&
      Date.parse(t.exit_ts) > Date.parse(previous.at));
    for (const t of added) add(`close:${next.cohort}:${tradeIdentity(m.id, t)}`, 'CLOSE', t.exit_ts,
      `CHIUSURA PAPER\n${m.name} · ${t.symbol}/EUR\nUscita: ${price(t.exit_price)}\n` +
      `PnL netto simulato: ${money(t.pnl)}\nFee dichiarate: ${money(t.fees)} (già nel netto)\nMotivo: ${t.reason}\nOra chiusura: ${stamp(t.exit_ts)}`);
    if (m.closed != null && old.closed != null && m.closed - old.closed > added.length) {
      add(`gap:${m.id}:${next.at}`, 'GAP', next.at,
        `${m.name}: ${m.closed - old.closed} nuove chiusure dichiarate, ${added.length} dettagli disponibili. Diario parziale: nessuna ricostruzione inventata.`);
    }
    for (const p of old.positions) if (!m.positions.some(v => identity(v) === identity(p)) &&
      !added.some(t => identity(t) === identity(p))) {
      add(`missing:${m.id}:${identity(p)}:${next.at}`, 'GAP', next.at,
        `${m.name}: ${p.symbol} non è più tra le posizioni. Dettaglio chiusura non disponibile nello snapshot; risultato n/d.`);
    }
    if (old.status !== m.status) add(`status:${m.id}:${next.at}`, 'MODEL', next.at,
      `${m.name}: ${old.status} → ${m.status}. Cambio osservato dal motore; nessuna azione eseguita da Telegram.`);
  }
  if (JSON.stringify(previous.risk) !== JSON.stringify(next.risk)) add(`risk:${next.at}`, 'RISK', next.at,
    `Rischio Atlas: ${next.risk.status}. Blocco: ${next.risk.locked == null ? 'n/d' : next.risk.locked ? 'sì' : 'no'}. Motivo: ${next.risk.reason}.`);
  if (previous.preferred !== next.preferred) add(`learning:${next.at}`, 'AI', next.at,
    `Apprendimento pubblicato: modello preferito ${next.preferred}. Fonte: dati Atlas, non nuova analisi Telegram.`, false);
  return events;
}

async function readState(db) {
  const row = await sql(db, 'SELECT revision, snapshot FROM observer_state WHERE singleton = 1').first();
  return row ? {revision: row.revision, snapshot: JSON.parse(row.snapshot)} : {revision: '', snapshot: null};
}

async function insertEvents(db, events, now, guard = null) {
  const values = await Promise.all(events.map(async e => ({id: await digest(e.key), kind: e.kind, at: e.at,
    observed: new Date(now).toISOString(), message: e.message.slice(0, 3600), notify: e.notify})));
  // One statement for all events; avoid exceeding Free-plan D1 query limits.
  return sql(db, `INSERT OR IGNORE INTO journal (id,kind,occurred_at,observed_at,message,notify)
    SELECT json_extract(value,'$.id'),json_extract(value,'$.kind'),json_extract(value,'$.at'),
      json_extract(value,'$.observed'),json_extract(value,'$.message'),json_extract(value,'$.notify')
    FROM json_each(?) WHERE (? IS NULL OR EXISTS
      (SELECT 1 FROM observer_state WHERE singleton=1 AND revision=?))`, JSON.stringify(values), guard, guard);
}

export async function acceptSnapshot(db, next, now = Date.now()) {
  for (let attempt = 0; attempt < 3; attempt++) {
    const old = await readState(db);
    if (old.snapshot && Date.parse(next.at) <= Date.parse(old.snapshot.at)) return false;
    const revision = crypto.randomUUID();
    const update = sql(db, `INSERT INTO observer_state(singleton,revision,snapshot)
      SELECT 1,?,? WHERE (?='' AND NOT EXISTS(SELECT 1 FROM observer_state))
        OR EXISTS(SELECT 1 FROM observer_state WHERE singleton=1 AND revision=?)
      ON CONFLICT(singleton) DO UPDATE SET revision=excluded.revision,snapshot=excluded.snapshot`,
    revision, JSON.stringify(next), old.revision, old.revision);
    const events = await insertEvents(db, changes(old.snapshot, next, now), now, revision);
    const result = await db.batch([update, events]);
    if (result[0].meta.changes) return true;
  }
  throw new Error('SNAPSHOT_CONFLICT');
}

async function record(db, event, now) {
  await (await insertEvents(db, [event], now)).run();
}

export async function deliver(env, now = Date.now(), transport = (...args) => globalThis.fetch(...args), limit = 5) {
  if (!env.TELEGRAM_BOT_TOKEN || !/^-?\d+$/.test(String(env.TELEGRAM_CHAT_ID || ''))) return;
  for (let i = 0; i < limit; i++) {
    const lease = crypto.randomUUID();
    const row = await sql(env.DB, `UPDATE journal SET lease_token=?,lease_until=?,attempts=attempts+1
      WHERE id=(SELECT id FROM journal WHERE notify=1 AND delivered_at IS NULL
        AND next_attempt<=? AND lease_until<=? ORDER BY observed_at,id LIMIT 1)
      RETURNING id,message,attempts`, lease, now + 120000, now, now).first();
    if (!row) break;
    let retrySeconds = Math.min(3600, 30 * 2 ** Math.min(row.attempts, 7));
    let failure = 'NETWORK_OR_RUNTIME', httpStatus = null;
    try {
      const response = await transport(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, signal: AbortSignal.timeout(15000), redirect: 'manual',
        body: JSON.stringify({chat_id: String(env.TELEGRAM_CHAT_ID), text: row.message, link_preview_options: {is_disabled: true}})});
      httpStatus = response.status;
      const body = await response.json();
      if (!response.ok || body.ok !== true) {
        failure = 'TELEGRAM_' + (Number.isInteger(body.error_code) ? body.error_code : response.status);
        if (/chat not found/i.test(body.description || '')) failure = 'TELEGRAM_CHAT_NOT_FOUND';
        if (/blocked by the user/i.test(body.description || '')) failure = 'TELEGRAM_BLOCKED';
        if (Number.isFinite(body.parameters?.retry_after)) retrySeconds = Math.max(retrySeconds, body.parameters.retry_after);
        throw new Error('TELEGRAM_REJECTED');
      }
      await sql(env.DB, 'UPDATE journal SET delivered_at=?,lease_token=NULL,lease_until=0,last_error=NULL,last_http_status=200 WHERE id=? AND lease_token=?',
        new Date(now).toISOString(), row.id, lease).run();
    } catch (error) {
      // Never log a Telegram request URL: it contains the bot credential.
      if (failure === 'NETWORK_OR_RUNTIME' && ['TypeError', 'AbortError', 'TimeoutError', 'SyntaxError'].includes(error?.name)) failure = error.name.toUpperCase();
      await sql(env.DB, 'UPDATE journal SET next_attempt=?,lease_token=NULL,lease_until=0,last_error=?,last_http_status=? WHERE id=? AND lease_token=?',
        now + retrySeconds * 1000, failure, httpStatus, row.id, lease).run();
      break;
    }
  }
}

export async function poll(env, now = Date.now(), transport = (...args) => globalThis.fetch(...args)) {
  if (env.ENABLED !== 'true') return;
  try {
    const url = new URL(env.SOURCE_URL || DEFAULT_SOURCE);
    if (url.protocol !== 'https:' || url.hostname !== 'raw.githubusercontent.com' || url.pathname !== '/mondaytv/atlas-dashboard/data/strategies.json') throw new Error('INVALID_SOURCE');
    const response = await transport(url.href, {headers: {'Cache-Control': 'no-cache'}, signal: AbortSignal.timeout(15000), redirect: 'manual'});
    if (!response.ok) throw new Error('SOURCE_HTTP_ERROR');
    const raw = await response.text();
    if (raw.length > 2000000) throw new Error('SOURCE_TOO_LARGE');
    await acceptSnapshot(env.DB, normalize(JSON.parse(raw), now), now);
  } catch {
    const hour = Math.floor(now / 3600000);
    await record(env.DB, {key: `fetch-error:${hour}`, kind: 'SOURCE_ERROR', at: new Date(now).toISOString(),
      message: 'Atlas: lettura dello snapshot non riuscita. Ultimi dati validi conservati; nessuna modifica al bot. Avviso limitato a uno all’ora.', notify: 1}, now);
  }
  const {snapshot: s} = await readState(env.DB);
  if (s?.staleAfter != null && now - Date.parse(s.at) > s.staleAfter * 60000) {
    await record(env.DB, {key: `stale:${s.cohort}:${s.at}`, kind: 'STALE', at: new Date(now).toISOString(),
      message: `DATI ATLAS FERMI\nUltimo snapshot: ${stamp(s.at)}\nSoglia dichiarata dal motore: ${s.staleAfter} min. Il Worker non può stabilire da solo quale step GitHub sia in errore.`, notify: 1}, now);
  }
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-CA', {timeZone: 'Europe/Rome', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', hourCycle: 'h23'}).formatToParts(now).map(p => [p.type, p.value]));
  const dailyHour = /^([01]?\d|2[0-3])$/.test(String(env.DAILY_HOUR_ROME)) ? Number(env.DAILY_HOUR_ROME) : 20;
  if (s && Number(parts.hour) >= dailyHour) {
    await record(env.DB, {key: `daily:${parts.year}-${parts.month}-${parts.day}`, kind: 'DAILY', at: new Date(now).toISOString(),
      message: 'RIEPILOGO GIORNALIERO\n' + statusMessage(s, now) + '\nValori cumulati del test; non sono il profitto della sola giornata.', notify: 1}, now);
  }
  await deliver(env, now, transport);
}

export async function webhook(request, env, now = Date.now()) {
  if (env.ENABLED !== 'true') return new Response('disabled', {status: 503});
  const actual = request.headers.get('X-Telegram-Bot-Api-Secret-Token') || '';
  if (!env.TELEGRAM_WEBHOOK_SECRET || await digest(actual) !== await digest(env.TELEGRAM_WEBHOOK_SECRET)) return new Response('forbidden', {status: 403});
  if (Number(request.headers.get('Content-Length') || 0) > 20000) return new Response('too large', {status: 413});
  let update;
  try { const body = await request.text(); if (body.length > 20000) return new Response('too large', {status: 413}); update = JSON.parse(body); }
  catch { return new Response('invalid', {status: 400}); }
  const m = update.message;
  if (!m || m.chat?.type !== 'private' || String(m.chat.id) !== String(env.TELEGRAM_CHAT_ID) ||
      !/^-?\d+$/.test(String(env.TELEGRAM_CHAT_ID || '')) || !Number.isInteger(update.update_id)) return new Response('ok');
  if (!Number.isFinite(m.date) || Math.abs(now / 1000 - m.date) > 900) return new Response('ok');
  const command = typeof m.text === 'string' ? m.text.trim().split(/\s+/)[0].split('@')[0].toLowerCase() : '';
  const {snapshot: s} = await readState(env.DB);
  let message;
  if (command === '/stato') message = statusMessage(s, now);
  else if (command === '/posizioni' && s) message = 'POSIZIONI PAPER\n' + (s.models.flatMap(v => v.positions.map(p => `${v.name} · ${p.symbol}/EUR\nIngresso ${price(p.entry_price)} · ${stamp(p.entry_ts)}`)).join('\n\n') || 'Nessuna posizione aperta nello snapshot.');
  else if (command === '/modelli' && s) message = 'MODELLI PAPER\n' + s.models.map(v => `${v.name}\n${v.status} · Equity ${money(v.equity)} · Realizzato ${money(v.realized)} · Chiusure ${v.closed ?? 'n/d'}`).join('\n\n');
  else if (command === '/ai' && s) message = `IA — ULTIMA LETTURA PUBBLICATA\n${stamp(s.at)}\nMercati analizzati: ${s.scout.analyzed ?? 'n/d'}\nShortlist: ${s.scout.shortlist ?? 'n/d'}\nModello preferito: ${s.preferred}\n` + (s.models.flatMap(v => v.decisions.slice(0, 3).map(d => `${d.symbol}: ${d.decision} · ${d.regime} · confidenza ${d.confidence == null ? 'n/d' : (d.confidence * 100).toFixed(1) + '%'}`)).join('\n') || 'Decisioni non disponibili.') + '\nIl Worker riporta i dati del motore: non genera segnali o nuove analisi.';
  else if (command === '/diario') {
    const arg = m.text.trim().split(/\s+/)[1] || '1';
    const page = /^\d{1,4}$/.test(arg) && +arg > 0 ? +arg : 1;
    const rows = await sql(env.DB, 'SELECT occurred_at,kind,message FROM journal WHERE kind NOT IN (\'COMMAND\',\'DAILY\') ORDER BY observed_at DESC,id DESC LIMIT 6 OFFSET ?', (page - 1) * 6).all();
    message = `DIARIO OSSERVATO · pagina ${page}\n` + (rows.results.map(r => `${stamp(r.occurred_at)} · ${r.kind}\n${r.message.length > 420 ? r.message.slice(0, 420) + '…' : r.message}`).join('\n\n') || 'Nessun evento acquisito in questa pagina.') + `\n\n/diario ${page + 1} per i precedenti.`;
  } else message = help;
  await record(env.DB, {key: `command:${update.update_id}`, kind: 'COMMAND', at: new Date(now).toISOString(), message, notify: 1}, now);
  // Acknowledge only after the reply is durably queued. Cron handles retries.
  return new Response('ok');
}

export default {
  async fetch(request, env, ctx) {
    const path = new URL(request.url).pathname;
    if (request.method === 'GET' && path === '/health') return Response.json({service: 'atlas-telegram-observer', paper_only: true, enabled: env.ENABLED === 'true'});
    if (request.method !== 'POST' || path !== '/telegram') return new Response('not found', {status: 404});
    try {
      const response = await webhook(request, env);
      if (response.ok && env.ENABLED === 'true') ctx.waitUntil(deliver(env));
      return response;
    } catch { return new Response('temporarily unavailable', {status: 503}); }
  },
  async scheduled(_controller, env, ctx) { ctx.waitUntil(poll(env)); }
};
