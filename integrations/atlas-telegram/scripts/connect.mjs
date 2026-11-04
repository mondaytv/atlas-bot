// Interactive local setup. Credentials exist only in memory and Worker secrets.
import {readFile, writeFile} from 'node:fs/promises';
import {randomBytes} from 'node:crypto';
import {spawn} from 'node:child_process';
import {createInterface} from 'node:readline/promises';
import {pathToFileURL, fileURLToPath} from 'node:url';
import {configure} from './configure-telegram.mjs';

export async function telegram(token, method, body, transport = fetch) {
  try {
    const r = await transport(`https://api.telegram.org/bot${token}/${method}`, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
      redirect: 'error', signal: AbortSignal.timeout(25000)});
    const d = await r.json();
    if (!r.ok || !d.ok) throw Error();
    return d.result;
  } catch { throw Error('Telegram non ha confermato la richiesta. Nessuna credenziale mostrata.'); }
}

export function pairedChat(updates, code, since) {
  const matches = updates.filter(u => u.message?.chat?.type === 'private' &&
    Number.isSafeInteger(u.message.chat.id) && u.message.chat.id > 0 &&
    u.message.text === `/start ${code}` && u.message.date >= since);
  const ids = [...new Set(matches.map(u => String(u.message.chat.id)))];
  if (ids.length > 1) throw Error('Codice usato da più chat: collegamento annullato.');
  return ids[0] || null;
}

async function wrangler(cli, args, input = '') {
  const env = {...process.env, WRANGLER_SEND_METRICS: 'false'};
  delete env.ATLAS_TELEGRAM_TOKEN;
  delete env.TELEGRAM_BOT_TOKEN;
  return await new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [cli, ...args], {env, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe']});
    child.stdout.resume(); child.stderr.resume();
    child.on('error', () => reject(Error('Impossibile avviare Wrangler.')));
    child.on('close', code => code === 0 ? resolve() : reject(Error('Cloudflare non ha confermato la configurazione.')));
    child.stdin.on('error', () => {}); child.stdin.end(input);
  });
}

export async function connect(env) {
  const token = env.ATLAS_TELEGRAM_TOKEN;
  const cli = env.ATLAS_WRANGLER_PATH;
  if (!token || !cli) throw Error('Token o programma di pubblicazione non disponibili.');
  const configPath = fileURLToPath(new URL('../wrangler.local.jsonc', import.meta.url));
  const config = JSON.parse(await readFile(configPath, 'utf8'));
  if (config.name !== 'atlas-telegram-observer' || config.account_id !== 'd9505710f41d510cc38c0ca89eb4eb76' ||
      config.d1_databases?.length !== 1 || config.d1_databases[0].database_name !== 'atlas-telegram-journal' ||
      config.d1_databases[0].database_id !== '4c2da239-fb97-4c78-a279-315bf68729dd') throw Error('Configurazione diversa dal servizio Atlas dedicato.');
  const workerUrl = 'https://atlas-telegram-observer.offerte-express-qg.workers.dev/';
  const bot = await telegram(token, 'getMe', {});
  if (!bot.is_bot || !bot.username) throw Error('Token non valido per un bot.');
  const hook = await telegram(token, 'getWebhookInfo', {});
  if (hook.url) throw Error('Questo bot è già collegato a un servizio. Non è stato modificato.');
  const rl = createInterface({input: process.stdin, output: process.stdout});
  try {
    console.log(`\nBot verificato: @${bot.username}`);
    const answer = await rl.question('È il nuovo bot dedicato ad Atlas? Digita ATLAS per confermare: ');
    if (answer.trim() !== 'ATLAS') throw Error('Collegamento annullato.');
    const code = 'atlas_' + randomBytes(24).toString('base64url');
    const since = Math.floor(Date.now() / 1000) - 5;
    console.log('\nApri questo link solo sul tuo Telegram e premi AVVIA. Valido per cinque minuti:');
    console.log(`https://t.me/${bot.username}?start=${code}\n`);
    let chat = null, offset = 0;
    const deadline = Date.now() + 300000;
    while (!chat && Date.now() < deadline) {
      const updates = await telegram(token, 'getUpdates', {offset, timeout: 15, allowed_updates: ['message']});
      if (!Array.isArray(updates)) throw Error('Risposta Telegram non valida.');
      chat = pairedChat(updates, code, since);
      for (const u of updates) if (Number.isSafeInteger(u.update_id)) offset = Math.max(offset, u.update_id + 1);
    }
    if (!chat) throw Error('Codice scaduto: nessuna chat collegata.');
    console.log('Chat verificata. Salvataggio sicuro dei segreti su Cloudflare...');
    const secret = randomBytes(32).toString('base64url');
    await wrangler(cli, ['secret', 'bulk', '--config', configPath], JSON.stringify({
      TELEGRAM_BOT_TOKEN: token, TELEGRAM_CHAT_ID: chat, TELEGRAM_WEBHOOK_SECRET: secret}));
    config.vars.ENABLED = 'true';
    await writeFile(configPath, JSON.stringify(config, null, 2) + '\n');
    await wrangler(cli, ['deploy', '--config', configPath]);
    await configure({TELEGRAM_BOT_TOKEN: token, TELEGRAM_CHAT_ID: chat, TELEGRAM_WEBHOOK_SECRET: secret,
      EXPECTED_BOT_USERNAME: bot.username, ATLAS_WORKER_URL: workerUrl});
    const sent = await telegram(token, 'sendMessage', {chat_id: chat,
      text: 'ATLAS — collegamento verificato.\nSolo PAPER: nessun ordine reale.\nIl primo snapshot arriva entro circa 5 minuti.\nUsa /stato, /posizioni, /ai e /diario.\nNotifiche per eventi e riepilogo giornaliero alle 20:00, ora italiana.'});
    if (!Number.isInteger(sent.message_id)) throw Error('Invio di conferma non verificato.');
    console.log(`\nCOLLEGAMENTO COMPLETATO — @${bot.username}. Messaggio di conferma inviato al tuo Telegram.`);
  } finally { rl.close(); }
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try { await connect(process.env); }
  catch (e) { console.error('\n'+e.message); process.exitCode = 1; }
}
