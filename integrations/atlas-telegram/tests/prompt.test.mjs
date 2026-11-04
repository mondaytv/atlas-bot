import {test} from 'node:test';
import assert from 'node:assert/strict';
import {EventEmitter} from 'node:events';
import {hiddenToken} from '../scripts/launch-connect.mjs';
function terminal() {
  const input = new EventEmitter(); input.isTTY = true; input.isRaw = false;
  input.setRawMode = v => { input.isRaw = v; }; input.resume = () => {}; input.pause = () => {};
  let screen = ''; const output = {write: s => { screen += s; }};
  return {input, output, screen: () => screen};
}
test('interactive token prompt masks paste and restores console mode', async () => {
  const t = terminal(), token = '123456:synthetic-secret-only';
  const result = hiddenToken(t.input, t.output);
  t.input.emit('data', Buffer.from(token+'\r'));
  assert.equal(await result, token); assert.equal(t.input.isRaw, false);
  assert.equal(t.input.listenerCount('data'), 0); assert.ok(!t.screen().includes(token));
  assert.ok(t.screen().includes('*'.repeat(token.length)));
});
test('cancelled prompt restores console without echoing secret', async () => {
  const t = terminal(); const result = hiddenToken(t.input, t.output);
  t.input.emit('data', Buffer.from('synthetic\u0003'));
  await assert.rejects(result); assert.equal(t.input.isRaw, false);
  assert.ok(!t.screen().includes('synthetic')); assert.equal(t.input.listenerCount('data'), 0);
});
