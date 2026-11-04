import {test} from 'node:test';
import assert from 'node:assert/strict';
import {configure} from '../scripts/configure-telegram.mjs';
const e = {TELEGRAM_BOT_TOKEN: 'synthetic-token', TELEGRAM_WEBHOOK_SECRET: 'x'.repeat(40), TELEGRAM_CHAT_ID: '123',
  EXPECTED_BOT_USERNAME: 'tlsbot', ATLAS_WORKER_URL: 'https://atlas-example.workers.dev/'};
function transport({username = 'tlsbot', existing = '', enabled = true} = {}) {
  const writes = []; let registered = existing;
  const fetch = async (url, request = {}) => {
    if (url.endsWith('/health')) return Response.json({service: 'atlas-telegram-observer', enabled});
    const method = url.split('/').at(-1);
    if (method === 'getMe') return Response.json({ok: true, result: {username, is_bot: true}});
    if (method === 'getWebhookInfo') return Response.json({ok: true, result: {url: registered, pending_update_count: 0}});
    const body = JSON.parse(request.body); writes.push({method, body});
    if (method === 'setWebhook') registered = body.url;
    return Response.json({ok: true, result: true});
  };
  return {fetch, writes};
}
test('verifies actual bot identity and registers protected webhook and commands', async () => {
  const t = transport(); const result = await configure(e, t.fetch);
  assert.equal(result.webhook_verified, true); assert.equal(t.writes.length, 2);
  assert.equal(t.writes[0].body.secret_token, e.TELEGRAM_WEBHOOK_SECRET);
  assert.equal(t.writes[0].body.drop_pending_updates, false);
  assert.ok(!JSON.stringify(result).includes(e.TELEGRAM_BOT_TOKEN));
});
test('wrong bot token cannot reconfigure unrelated bot', async () => {
  const t = transport({username: 'unrelatedbot'}); await assert.rejects(configure(e, t.fetch)); assert.equal(t.writes.length, 0);
});
test('existing unrelated webhook and disabled Worker block activation', async () => {
  for (const options of [{existing: 'https://other.test/hook'}, {enabled: false}]) {
    const t = transport(options); await assert.rejects(configure(e, t.fetch)); assert.equal(t.writes.length, 0);
  }
});
test('secrets, recipient and Worker origin must be explicitly configured', async () => {
  for (const changes of [{TELEGRAM_CHAT_ID: ''}, {TELEGRAM_WEBHOOK_SECRET: ''}, {EXPECTED_BOT_USERNAME: ''}, {ATLAS_WORKER_URL: 'http://bad.test/'}]) {
    const t = transport(); await assert.rejects(configure({...e, ...changes}, t.fetch)); assert.equal(t.writes.length, 0);
  }
});
