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

## Modulo azioni blue chip (demo €200, solo paper)

`atlas_bluechip_runner.py` — conto virtuale separato, non tocca crypto ed ETF.

- Universo: 18 grandi aziende in utile (NVIDIA, Broadcom, TSMC, ASML, Apple, Microsoft, Alphabet, Amazon, Meta, JPMorgan, Visa, Mastercard, Berkshire, Eli Lilly, J&J, Costco, Walmart, ExxonMobil)
- Filtro utili: escluso chi ha utile netto TTM negativo (Yahoo fundamentals, aggiornato ogni 7 giorni)
- Idoneo: sopra la media a 150 giorni (200 fino al 25/11/2026; 150 ha reso di più con un calo peggiore minore nel test 2003-2026) e momentum 6 mesi (escluso l'ultimo mese) positivo
- Revisione il primo giorno di borsa del mese: 3 posizioni, max 2 per settore, si tiene finché resta nei primi 6
- Nessuno stop dal 24/11/2026: nel test storico 2003-2026 ogni livello di stop (15/20/25%) abbassava il rendimento senza ridurre il calo peggiore (`research/bluechip_history.py`)
- Frazioni di azione, conto in EUR; costi simulati: €1/ordine, cambio 0,25% per conversione, spread 0,06%
- Output: `bluechip_demo/state.json`, `dashboard/bluechip.json` (menu **Azioni** della dashboard)
- Replay storico ottimista: universo scelto oggi e filtro utili con bilanci attuali
