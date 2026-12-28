"""TradingView order-fill webhook -> Telegram plain text. No webhook secret (requested)."""
import asyncio
import hashlib
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation, localcontext

import httpx
from fastapi import FastAPI, HTTPException, Request

logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"))
log=logging.getLogger("metal-stock-webhook")
CLOSE=re.compile(r"^/close\s+#?(XAUUSDT|XAGUSDT|TSLAUSDT|NVDAUSDT)\s*$",re.I)
SYMBOL=re.compile(r"(?m)^Symbol:\s*(XAUUSDT(?:\.P)?|XAGUSDT(?:\.P)?|TSLAUSDT(?:\.P)?|NVDAUSDT(?:\.P)?)\s*$",re.I)
ENTRY=re.compile(r"(?m)^\s*(?:🟢|🔴)?\s*(LONG|SHORT)\s+ENTRY\s*$",re.I)
META=re.compile(r"^__FB_([A-Z_]+)__=(.*)$")
sent={}
inflight=set()
guard=asyncio.Lock()
symbol_locks={s:asyncio.Lock() for s in ('XAUUSDT','XAGUSDT','TSLAUSDT','NVDAUSDT')}
client=None

@asynccontextmanager
async def lifespan(app):
    global client
    client=httpx.AsyncClient(timeout=httpx.Timeout(1.35,connect=0.65),limits=httpx.Limits(max_keepalive_connections=12,max_connections=30))
    yield
    await client.aclose()

app=FastAPI(docs_url=None,redoc_url=None,lifespan=lifespan)

@app.get("/")
async def root():
    return {"status":"online","service":"MetalStockBinance webhook","webhook":"POST /webhook"}

@app.get("/health")
async def health():
    return {"status":"ok","telegram_configured":bool(os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"))}

def decimal(s):
    try:
        d=Decimal(str(s).strip())
        if not d.is_finite(): raise ValueError("Invalid numeric field")
        return d
    except (ValueError,InvalidOperation):
        raise ValueError("Invalid numeric field")

def fmt(d): return format(d.normalize(),"f")

def field(text,key,value):
    return re.sub(r"(?m)^"+re.escape(key)+r":[^\n]*$",lambda m:key+": "+value,text)

def parse(body):
    lines=body.replace("\r\n","\n").replace("\r","\n").split("\n")
    fill={}
    content=[]
    attrs={}
    for line in lines:
        if line.startswith("__FB_META__|"):
            attrs=dict(part.split("=",1) for part in line.split("|")[1:] if "=" in part)
            continue
        m=META.match(line)
        if m:
            fill[m.group(1)]=m.group(2).strip()
            continue
        content.append(line)
    text="\n".join(content).strip()
    match=CLOSE.fullmatch(text)
    if match:
        name=match.group(1).upper()
        return name,"/close #"+name
    match=SYMBOL.search(text)
    if not match or not ENTRY.search(text):
        raise ValueError("Unsupported entry or exit message")
    name=match.group(1).upper().removesuffix(".P")
    if any(not v or "{{" in v for v in fill.values()):
        raise ValueError("Unresolved TradingView placeholder")
    price_text=fill.get("FILL_PRICE","")
    qty_text=fill.get("FILL_QTY","")
    if price_text:
        price=decimal(price_text)
        if price<=0: raise ValueError("Invalid entry fill price")
        text=field(text,"Entry",price_text)
        if qty_text:
            qty=decimal(qty_text)
            if qty<=0: raise ValueError("Invalid quantity")
            text=field(text,"Quantity",qty_text)
        if attrs.get("side") in ("LONG","SHORT") and attrs.get("sl_mode") in ("PCT","RANGE"):
            with localcontext() as ctx:
                ctx.prec=34
                is_long=attrs["side"]=="LONG"
                if attrs["sl_mode"]=="PCT":
                    ratio=decimal(attrs["sl_pct"])/Decimal(100)
                    stop=price*(1-ratio if is_long else 1+ratio)
                else:
                    stop=decimal(attrs["range_low"] if is_long else attrs["range_high"])
                text=field(text,"SL",fmt(stop))
                if attrs.get("tp_enabled","false").lower()=="true":
                    delta=abs(price-stop)*decimal(attrs["rr"])
                    tp=price+delta if is_long else price-delta
                    text=field(text,"TP",fmt(tp))
                if qty_text:
                    notional=price*decimal(qty_text)
                    text=field(text,"Notional",fmt(notional)+" USDT")
                    lev=re.search(r"(?m)^Leverage:\s*([0-9.]+)x?\s*$",text)
                    if lev and decimal(lev.group(1))>0:
                        text=field(text,"Margin",fmt(notional/decimal(lev.group(1)))+" USDT")
    if len(text)>4096: raise ValueError("Telegram message too long")
    return name,text

async def telegram(text):
    token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
    chat=os.getenv("TELEGRAM_CHAT_ID","").strip()
    if not token or not chat: raise HTTPException(503,"Telegram environment not configured")
    url="https://api.telegram.org/bot"+token+"/sendMessage"
    data={"chat_id":chat,"text":text,"disable_web_page_preview":True}
    for attempt in range(2):
        try:
            res=await client.post(url,json=data)
        except (httpx.ConnectError,httpx.ConnectTimeout) as exc:
            if attempt==0:
                await asyncio.sleep(.12)
                continue
            log.error("Telegram connection error: %s",type(exc).__name__)
            raise HTTPException(502,"Telegram connection error") from exc
        except (httpx.ReadTimeout,httpx.WriteTimeout) as exc:
            log.error("Telegram delivery ambiguous on timeout: %s",type(exc).__name__)
            raise HTTPException(504,"Telegram delivery not confirmed") from exc
        if res.status_code in (429,500,502,503,504) and attempt==0:
            await asyncio.sleep(min(float(res.headers.get("Retry-After","0.15")),0.3))
            continue
        if res.status_code!=200:
            log.error("Telegram HTTP failure %s",res.status_code)
            raise HTTPException(502,"Telegram HTTP "+str(res.status_code))
        try: answer=res.json()
        except ValueError: raise HTTPException(502,"Telegram invalid response")
        if not answer.get("ok"): raise HTTPException(502,"Telegram did not accept message")
        return
    raise HTTPException(502,"Telegram retries exhausted")

@app.post("/webhook")
async def webhook(request:Request):
    raw=await request.body()
    if len(raw)>12000: raise HTTPException(413,"Payload too large")
    try:
        message=raw.decode("utf-8")
        if message.lstrip().startswith("{"):
            body=json.loads(message)
            if not isinstance(body,dict) or not isinstance(body.get("message"),str):
                raise ValueError("JSON message missing")
            message=body["message"]
        symbol,output=parse(message)
    except (UnicodeError,ValueError) as exc:
        log.warning("Rejected invalid webhook")
        raise HTTPException(400,str(exc)) from exc
    identity=hashlib.sha256(message.encode("utf-8")).hexdigest()
    now=time.monotonic()
    async with guard:
        for k,v in list(sent.items()):
            if now-v>180: sent.pop(k,None)
        if identity in sent or identity in inflight:
            return {"status":"duplicate","symbol":symbol}
        inflight.add(identity)
    try:
        async with symbol_locks[symbol]:
            await telegram(output)
    except Exception:
        async with guard: inflight.discard(identity)
        raise
    async with guard:
        inflight.discard(identity)
        sent[identity]=time.monotonic()
    log.info("Telegram accepted %s signal for %s","close" if output.startswith("/close") else "entry",symbol)
    return {"status":"delivered","symbol":symbol}
