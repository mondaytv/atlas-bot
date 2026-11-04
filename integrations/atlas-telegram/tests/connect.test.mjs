import {test} from 'node:test';
import assert from 'node:assert/strict';
import {pairedChat, telegram} from '../scripts/connect.mjs';
const code = 'synthetic-pairing-code';
const message = (id, text = '/start '+code, date = 100) => ({message: {chat: {id, type: 'private'}, text, date}});
test('pairing requires private chat, exact fresh secret and never first stranger', () => {
  assert.equal(pairedChat([message(123, '/start'), message(999, '/start wrong')], code, 100), null);
  assert.equal(pairedChat([message(123, '/start '+code, 99)], code, 100), null);
  const group = message(123); group.message.chat.type = 'group';
  assert.equal(pairedChat([group], code, 100), null);
  assert.equal(pairedChat([message(123)], code, 100), '123');
});
test('pairing rejects two different recipients and accepts repeats of the same recipient', () => {
  assert.throws(() => pairedChat([message(123), message(456)], code, 100));
  assert.equal(pairedChat([message(123), message(123)], code, 100), '123');
});
test('Telegram errors never echo token or request URL', async () => {
  const token = 'synthetic-token-do-not-echo';
  await assert.rejects(telegram(token, 'getMe', {}, async () => { throw Error('https://api.telegram.org/bot'+token); }),
    error => !error.message.includes(token) && !error.message.includes('api.telegram.org'));
});
