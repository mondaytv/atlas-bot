"""Read-only chart, news, entry and conditional scenario observers. Deterministic analytics, not an LLM."""
import argparse
import html
import json
import math
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlencode,urlparse
from urllib.request import Request,urlopen

import atlas_research as atlas
import scenario_lab

VERSION="atlas-observers-v1"
TIMEFRAMES=(15,60,240,1440)
CHART_BUDGET=12
FEEDS=(
    ("Kraken Blog","https://blog.kraken.com/feed"),
    ("CoinDesk","https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("Cointelegraph","https://cointelegraph.com/rss"),
    ("Federal Reserve","https://www.federalreserve.gov/feeds/press_all.xml"),
)
PROTOCOL={"version":VERSION,"paper_only":True,"advisory_only":True,"auto_entry_enabled":False,
          "llm_enabled":False,"check_interval_minutes":5,"timeframes":list(TIMEFRAMES),"chart_budget_per_check":CHART_BUDGET,
          "news_window_minutes":60,"scenario_paths":scenario_lab.PATHS,"signal_interval_minutes":240}


def initial_state(p,now):
    return {"version":VERSION,"protocol_hash":atlas.digest(PROTOCOL),"policy_hash":atlas.digest(p),"created_at":now,
            "last_slot":None,"cycles":0,"cursor":0,"universe":{},"charts":{},"histories":{},"errors":{}}


def market_get(endpoint,params):
    if endpoint not in {"AssetPairs","Ticker","OHLC","Depth"}:
        raise ValueError("Only public market-data GET endpoints")
    request=Request("https://api.kraken.com/0/public/"+endpoint+"?"+urlencode(params),headers={"User-Agent":"ATLAS-PAPER-Observers/1"},method="GET")
    with urlopen(request,timeout=5) as response:
        data=json.load(response)
    if data.get("error"):
        raise ValueError("Market data error")
    return data["result"]


def normalize_universe(pairs):
    result={}
    excluded={"USD","GBP","CHF","JPY","AUD","CAD","EUR"}
    for key,row in pairs.items():
        name=row.get("wsname","")
        if row.get("quote") not in {"ZEUR","EUR"} or row.get("status","online")!="online" or "/" not in name or key.endswith(".d"):
            continue
        symbol,quote=name.split("/",1)
        if quote!="EUR" or symbol in excluded:
            continue
        pair=row.get("altname",key)
        result[pair]={"pair":pair,"ticker_key":key,"symbol":symbol,"market":name}
    return result


def ticker_rows(universe,raw,now):
    result={}
    for pair,item in universe.items():
        row=raw.get(item["ticker_key"],raw.get(pair))
        if not row:
            continue
        try:
            bid,ask,price=float(row["b"][0]),float(row["a"][0]),float(row["c"][0])
            volume=float(row["v"][1])*float(row["p"][1])
            if not all(math.isfinite(x) and x>0 for x in (bid,ask,price,volume)) or bid>=ask:
                continue
            spread=(ask-bid)/((ask+bid)/2)*100
            result[pair]=dict(item,price=price,volume_eur_24h=volume,spread_pct=spread,observed_at=now)
        except (KeyError,TypeError,ValueError,IndexError):
            continue
    return result


def pair_result(result,pair,metadata):
    for key in (metadata.get("ticker_key"),pair):
        if key and key in result:
            return result[key]
    raise ValueError("Returned data belongs to another market")


def recipes():
    base={"volume_filter":False,"trend_filter":False,"stop_atr":2.,"target_atr":5.,"max_hold_bars":24}
    return [dict(base,family="breakout",lookback=20),dict(base,family="trend",fast=20,slow=50,momentum=3),
            dict(base,family="pullback",fast=10,slow=50,rsi=40),dict(base,family="reversion",rsi=30)]


def select_jobs(state,universe,now,p):
    pairs=sorted(universe)
    if not pairs:
        return []
    all_jobs=[(pair,tf) for pair in pairs for tf in TIMEFRAMES]
    primary=[(pair,240) for pair in pairs if universe[pair]["symbol"] in {"BTC","XBT","ETH","XRP","SOL","LINK"}]
    jobs=[];seen=set()
    def add(job):
        pair,tf=job;key=f"{pair}:{tf}";row=state["charts"].get(key)
        expected=int(now//(tf*60))*tf*60-tf*60
        if key not in seen and (not row or row.get("candle_t")!=expected):
            jobs.append(job);seen.add(key)
    for job in primary:
        add(job)
    inspected=0
    while len(jobs)<CHART_BUDGET and inspected<len(all_jobs):
        index=state["cursor"]%len(all_jobs);state["cursor"]+=1;inspected+=1
        add(all_jobs[index])
    return jobs[:CHART_BUDGET]


def scan(state,p,now):
    errors={};tickers={}
    if not state["universe"] or now-state.get("universe_at",0)>=86400:
        try:
            state["universe"]=normalize_universe(market_get("AssetPairs",{}));state["universe_at"]=now
        except (OSError,ValueError,KeyError,TypeError):
            errors["universe"]="UNAVAILABLE"
    try:
        tickers=ticker_rows(state["universe"],market_get("Ticker",{}),int(time.time()))
    except (OSError,ValueError,KeyError,TypeError):
        errors["tickers"]="UNAVAILABLE"
    selected=select_jobs(state,state["universe"],now,p);done=0
    for pair,tf in selected:
        try:
            result=market_get("OHLC",{"pair":pair,"interval":tf})
            rows=pair_result(result,pair,state["universe"][pair])
            rows=atlas.contiguous_tail(atlas.normalize_candles(rows,int(time.time()),tf*60),tf*60)
            if len(rows)<p["warmup_bars"]:
                raise ValueError("Insufficient indicators")
            f=atlas.features(rows)[-1]
            if "atr" not in f:
                raise ValueError("Indicators unavailable")
            found=[r for r in recipes() if atlas.signal(r,f)]
            key=f"{pair}:{tf}";item=state["universe"][pair]
            state["charts"][key]=dict(item,interval_minutes=tf,candle_t=f["t"],checked_at=int(time.time()),
                feature=f,setups=found,history_bars=len(rows))
            if tf==240:
                state["histories"][pair]={"candles":rows[-360:],"checked_at":int(time.time())}
            done+=1
        except (OSError,ValueError,KeyError,TypeError,StopIteration,IndexError):
            errors[f"{pair}:{tf}"]="CHART_UNAVAILABLE"
        time.sleep(.25)
    primary={pair for pair,item in state["universe"].items() if item["symbol"] in {"BTC","XBT","ETH","XRP","SOL","LINK"}}
    state["histories"]=dict(sorted(state["histories"].items(),key=lambda item:(item[0] not in primary,-item[1]["checked_at"]))[:12])
    current=int(time.time());rows=[]
    for row in state["charts"].values():
        tf=row["interval_minutes"]
        expected=int(current//(tf*60))*tf*60-tf*60
        if row["candle_t"]==expected:
            rows.append(row)
    charts=[{k:v for k,v in r.items() if k!="feature"} for r in rows]
    setup_charts=[r for r in charts if r["setups"]]
    return {"checked_at":atlas.iso(current),"status":"COMPLETE" if tickers else "TICKER_UNAVAILABLE",
            "markets_in_universe":len(state["universe"]),"tickers_observed":len(tickers),
            "chart_universe":len(state["universe"])*len(TIMEFRAMES),"charts_this_check":done,
            "unique_charts_ever_observed":len(state["charts"]),"fresh_charts":len(rows),"fresh_setup_charts":len(setup_charts),
            "timeframes":list(TIMEFRAMES),"chart_budget_per_check":CHART_BUDGET,
            "recent_charts":sorted(charts,key=lambda r:(-r["checked_at"],r["pair"]))[:12],
            "errors":errors,"count_note":"Chart = actual asset/timeframe series inspected; universe size is not processed count."},tickers,rows


def text(node,name):
    value=node.findtext(name) or ""
    return html.unescape(re.sub(r"<[^>]+>","",value)).strip()


def parse_feed(data,source,now):
    if len(data)>2000000 or b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise ValueError("Unsupported XML")
    root=ET.fromstring(data);items=[]
    for node in root.findall(".//item")[:80]:
        title,link,published=text(node,"title"),text(node,"link"),text(node,"pubDate")
        if not title or urlparse(link).scheme!="https":
            continue
        try:
            stamp=parsedate_to_datetime(published)
            if stamp.tzinfo is None:
                continue
            timestamp=stamp.timestamp()
        except (ValueError,TypeError,OverflowError):
            continue
        if timestamp>now or timestamp<now-3600:
            continue
        words=title.split();title=" ".join(words[:25])+("…" if len(words)>25 else "")
        items.append({"source":source,"title":title,"url":link,"published_at":atlas.iso(timestamp),
                      "published_epoch":timestamp,"untrusted_source_text":True})
    return sorted(items,key=lambda r:r["published_epoch"],reverse=True)[:1]


def collect_news(now):
    def one(source_url):
        source,url=source_url
        try:
            req=Request(url,headers={"User-Agent":"ATLAS-PAPER-News-Reader/1"},method="GET")
            with urlopen(req,timeout=6) as response:
                data=response.read(2000001)
            return {"source":source,"url":url,"status":"OK"},parse_feed(data,source,now)
        except (OSError,ValueError,ET.ParseError):
            return {"source":source,"url":url,"status":"UNAVAILABLE"},[]
    with ThreadPoolExecutor(max_workers=len(FEEDS)) as pool:
        result=list(pool.map(one,FEEDS))
    items=sorted([item for _,rows in result for item in rows],key=lambda r:r["published_epoch"],reverse=True)
    okay=sum(source["status"]=="OK" for source,_ in result)
    return {"checked_at":atlas.iso(now),"window_minutes":60,"sources": [source for source,_ in result],
        "sources_available":okay,"status":"COMPLETE" if okay==len(FEEDS) else "PARTIAL" if okay else "UNAVAILABLE",
        "items":items,"recent_items_shown":len(items),"scope":"Latest item per available feed within the last hour, not all world news.",
        "sentiment_model":"NONE","orders_affected":False}


def entry_reviews(state,p,tickers,charts,now):
    # Inspect real closed-candle setups first. An absent setup remains WAIT, not a forced signal.
    candidates=[r for r in charts if r["interval_minutes"]==240 and r["pair"] in state["histories"] and r["pair"] in tickers]
    candidates.sort(key=lambda r:(not bool(r["setups"]),-tickers[r["pair"]]["volume_eur_24h"],r["pair"]))
    result=[]
    for row in candidates[:3]:
        item=tickers[row["pair"]];recipe=(row["setups"] or [recipes()[1]])[0];f=row["feature"]
        review={"symbol":row["symbol"],"pair":row["pair"],"market":row["market"],"recipe":recipe,
                "has_setup":bool(row["setups"]),"status":"DATA_UNAVAILABLE","checked_at":atlas.iso(now),
                "candle_at":atlas.iso(row["candle_t"]),"interval_minutes":240,
                "perfect_timing_claim":False,"order_authorized":False,"hypothesis_only":not bool(row["setups"])}
        try:
            raw=pair_result(market_get("Depth",{"pair":row["pair"],"count":100}),row["pair"],row)
            observed=int(time.time());book={"bids":raw["bids"],"asks":raw["asks"],"observed_at":observed,"volume_eur_24h":item["volume_eur_24h"]}
            quote=atlas.execution(book,p,observed)
            qty=p["trade_eur"]/quote["buy"]
            exit_price=atlas.walk_book(book["bids"],qty,False)*(1-p["book_latency_buffer"])
            reasons=quote["reasons"]
            review["status"]="SETUP_AND_EXECUTION_CHECKS_PASS" if row["setups"] and not reasons else "EXECUTION_FILTERS_FAILED" if row["setups"] else "WAIT_FOR_SETUP"
            review["observed_execution_filters"]=reasons
            review["quote_at"]=atlas.iso(observed)
            plan={"symbol":row["symbol"],"interval_minutes":240,"mid":quote["mid"],"entry_price":quote["buy"],
                  "exit_ratio":exit_price/quote["mid"],"stop":quote["buy"]-recipe["stop_atr"]*f["atr"],
                  "target":quote["buy"]+recipe["target_atr"]*f["atr"],"horizon_bars":recipe["max_hold_bars"],
                  "hypothesis_only":not bool(row["setups"])}
            review["entry_plan"]=plan
            if plan["stop"]>0:
                review["scenarios"]=scenario_lab.simulate(state["histories"][row["pair"]]["candles"],plan,p)
            else:
                review["scenarios"]={"status":"INVALID_HYPOTHESIS"}
        except (OSError,ValueError,KeyError,TypeError,StopIteration,IndexError):
            review["status"]="DATA_UNAVAILABLE"
        result.append(review)
    return result


def cycle(state,p,now):
    atlas.validate_policy(p)
    if state.get("version")!=VERSION or state.get("policy_hash")!=atlas.digest(p) or state.get("protocol_hash")!=atlas.digest(PROTOCOL):
        raise ValueError("Observer contract changed; preserve state")
    if state["last_slot"] is not None and now//300<=state["last_slot"]:
        return state["last_report"]
    scanner,tickers,charts=scan(state,p,now)
    news=collect_news(int(time.time()))
    entries=entry_reviews(state,p,tickers,charts,int(time.time()))
    generated=int(time.time());state["last_slot"]=now//300;state["cycles"]+=1
    report={"schema":1,"version":VERSION,"paper_only":True,"advisory_only":True,"auto_entry_enabled":False,
            "llm_enabled":False,"generated_at":atlas.iso(generated),"stale_after_minutes":12,"check_interval_minutes":5,
            "protocol":PROTOCOL,"protocol_registered_at":atlas.iso(state["created_at"]),"cycles":state["cycles"],
            "scanner":scanner,"news":news,"entry_reviews":entries,
            "events":[{"at":scanner["checked_at"],"agent":"SCANNER","count":scanner["charts_this_check"]},
                      {"at":news["checked_at"],"agent":"NEWS","count":len(news["items"])},
                      {"at":atlas.iso(generated),"agent":"ENTRY","count":len(entries)},
                      {"at":atlas.iso(generated),"agent":"SCENARIOS","count":sum(r.get("scenarios",{}).get("paths",0) for r in entries)}],
            "notice":"Automated deterministic analyses. No perfect entries, exhaustive futures or precise real-world probabilities. Frozen tests and orders are unaffected."}
    state["last_report"]=report
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state",type=Path,required=True);parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    if args.state.resolve()==args.output.resolve():
        raise SystemExit("Observer state/report must be separate")
    p=json.loads(Path(__file__).with_name("policy.json").read_text(encoding="utf-8"));now=int(time.time())
    state=json.loads(args.state.read_text(encoding="utf-8")) if args.state.exists() else initial_state(p,now)
    report=cycle(state,p,now)
    atlas.atomic_json(args.state,state);atlas.atomic_json(args.output,report)


if __name__=="__main__":
    main()
