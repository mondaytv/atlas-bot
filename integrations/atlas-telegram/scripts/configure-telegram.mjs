// Run locally with credentials supplied as environment variables, never args.
// No credentials or Telegram URLs are printed, including on errors.
import {pathToFileURL} from 'node:url';
export async function configure(env, transport = fetch) {
  const token = env.TELEGRAM_BOT_TOKEN;
  const secret = env.TELEGRAM_WEBHOOK_SECRET;
  const expected = String(env.EXPECTED_BOT_USERNAME || '').replace(/^@/, '').toLowerCase();
  if (!token || !/^[A-Za-z0-9_-]{32,256}$/.test(secret || '') || !/^-?\d+$/.test(env.TELEGRAM_CHAT_ID || '') ||
      !/^[a-z0-9_]{2,29}bot$/.test(expected)) throw Error('Missing or invalid configuration');
  const url = new URL(env.ATLAS_WORKER_URL);
  if (url.protocol !== 'https:' || url.username || url.password || url.search || url.hash || url.pathname !== '/' ||
      !url.hostname.endsWith('.workers.dev')) throw Error('Invalid dedicated Worker URL');
  const target = new URL('/telegram', url).href;
  async function api(method, body = {}) {
    const response = await transport(`https://api.telegram.org/bot${token}/${method}`, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, redirect: 'error',
      signal: AbortSignal.timeout(15000), body: JSON.stringify(body)});
    const data = await response.json();
    if (!response.ok || !data.ok) throw Error('Telegram configuration request rejected');
    return data.result;
  }
  const bot = await api('getMe');
  if (!bot.is_bot || bot.username?.toLowerCase() !== expected) throw Error('The token belongs to a different bot');
  const before = await api('getWebhookInfo');
  if (before.url && before.url !== target) throw Error('Bot already connected elsewhere; review before replacing its webhook');
  const health = await transport(new URL('/health', url).href, {redirect: 'error', signal: AbortSignal.timeout(15000)});
  const state = await health.json();
  if (!health.ok || state.service !== 'atlas-telegram-observer' || state.enabled !== true) throw Error('Worker is not ready');
  await api('setWebhook', {url: target, secret_token: secret, allowed_updates: ['message'], max_connections: 1, drop_pending_updates: false});
  await api('setMyCommands', {commands: [
    {command: 'stato', description: 'Capitale virtuale e freschezza dati'},
    {command: 'posizioni', description: 'Posizioni PAPER aperte'},
    {command: 'modelli', description: 'Stato dei conti diagnostici'},
    {command: 'ai', description: 'Ultime decisioni pubblicate dall’IA'},
    {command: 'diario', description: 'Diario di bordo osservato'},
    {command: 'help', description: 'Comandi disponibili'}]});
  const after = await api('getWebhookInfo');
  if (after.url !== target) throw Error('Webhook verification failed');
  return {username: bot.username, webhook_verified: true, pending_updates: after.pending_update_count};
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try { console.log(JSON.stringify(await configure(process.env))); }
  catch { console.error('Telegram setup not completed. Check the bot identity, Worker, secrets and existing webhook. No credential was printed.'); process.exitCode = 1; }
}
