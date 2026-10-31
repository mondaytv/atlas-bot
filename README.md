# ATLAS BOT — Cloud Paper

Versione serverless/schedulata di ATLAS per funzionare anche con il PC spento.

## Modalità

**Solo paper trading.** Non contiene API private e non può inviare ordini reali.

- Capitale virtuale: €200
- Mercati: universo dinamico delle coppie crypto spot/EUR disponibili su Kraken\n- Scanner: top 25 coppie per volume 24h, minimo €100.000 di volume nozionale\n- Esclusi fiat/stablecoin principali e coppie dark
- Candele chiuse: 4h
- Ciclo cloud: ogni ora
- Trade size: €20
- Max posizioni: 2
- Fee simulata: 0,26%
- Slippage simulato: 0,05%
- Risk stop capitale: 10%

## Strategia candidata

- Breakout Donchian 40
- Exit Donchian 10
- trailing stop ATR 2x
- ADX >= 18
- ATR% >= 1%
- prezzo sopra SMA200
- slope SMA200 >= 0%

## File

- `atlas_runner.py`: motore paper serverless
- `state.json`: wallet, posizioni e trade persistenti
- `STATUS.md`: stato leggibile da telefono
- `events.jsonl`: log append-only
- `.github/workflows/atlas.yml`: scheduler cloud

## Avvio

Il workflow parte automaticamente ogni ora. È possibile lanciarlo manualmente da:

**Actions → ATLAS hourly paper cycle → Run workflow**

Lo stato viene salvato nel repository dopo ogni ciclo.

> I workflow schedulati di GitHub non sono un servizio real-time: possono subire ritardi. Per una strategia basata su candele 4h questo è accettabile per il paper test, ma non è adatto a execution ad alta frequenza.
