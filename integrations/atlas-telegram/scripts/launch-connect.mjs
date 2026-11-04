import {createInterface} from 'node:readline/promises';
import {pathToFileURL} from 'node:url';
import {connect} from './connect.mjs';

export async function hiddenToken(input = process.stdin, output = process.stdout) {
  if (!input.isTTY || typeof input.setRawMode !== 'function') throw Error('Apri il collegamento in una finestra locale interattiva.');
  output.write('Incolla il token di BotFather e premi Invio (caratteri nascosti): ');
  const previousRaw = !!input.isRaw;
  input.setRawMode(true); input.resume();
  return await new Promise((resolve, reject) => {
    let value = '';
    const cleanup = () => {
      input.removeListener('data', onData);
      input.setRawMode(previousRaw); input.pause(); output.write('\n');
    };
    const onData = chunk => {
      for (const c of chunk.toString('utf8')) {
        if (c === '\r' || c === '\n') { cleanup(); resolve(value); return; }
        if (c === '\u0003' || c === '\u001b') { cleanup(); reject(Error('Collegamento annullato.')); return; }
        if (c === '\b' || c === '\u007f') {
          if (value.length) { value = value.slice(0, -1); output.write('\b \b'); }
        } else if (/[A-Za-z0-9_:\-]/.test(c) && value.length < 256) { value += c; output.write('*'); }
      }
    };
    input.on('data', onData);
  });
}

async function main() {
  process.stdout.write('\u001b]0;Atlas - collegamento sicuro Telegram\u0007');
  console.log('ATLAS — collega il nuovo bot Telegram. Solo PAPER.\nNessun token viene scritto in chat o salvato in file.\n');
  try {
    const token = await hiddenToken();
    if (!/^\d+:[A-Za-z0-9_-]{20,}$/.test(token)) throw Error('Formato del token non valido. Copia il token completo da BotFather.');
    await connect({ATLAS_TELEGRAM_TOKEN: token,
      ATLAS_WRANGLER_PATH: 'C:/Users/cista/Documents/Codex/2026-08-30/files-mentioned-by-the-user-prompt/work/verify-v3.3.0-20260831-170245/node_modules/wrangler/bin/wrangler.js'});
  } catch (error) { console.error('\n'+error.message); process.exitCode = 1; }
  finally {
    const rl = createInterface({input: process.stdin, output: process.stdout});
    try { await rl.question('\nPremi Invio per chiudere.'); } finally { rl.close(); }
  }
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await main();
