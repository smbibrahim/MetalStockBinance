"""TradingView order-fill webhook -> Telegram plain text. No webhook secret (requested)."""
import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation, localcontext

import httpx
from fastapi import FastAPI, HTTPException, Request

logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"))
log=logging.getLogger("metal-stock-webhook")
CLOSE=re.compile(r"^/close\\s+#?(XAU/?USDT|XAG/?USDT|TSLA/?USDT|NVDA/?USDT)(?:\\.P)?\\s*$",re.I)
SYMBOL=re.compile(r"(?m)^Symbol:\\s*(XAU/?USDT(?:\\.P)?|XAG/?USDT(?:\\.P)?|TSLA/?USDT(?:\\.P)?|NVDA/?USDT(?:\\.P)?)\\s*$",re.I)
ENTRY=re.compile(r"(?m)^\s*(?:🟢|🔴)?\s*(LONG|SHORT)\s+ENTRY\s*$",re.I)
META=re.compile(r"^__FB_([A-Z_]+)__=(.*)$")
# Each market has one sender so its alerts leave in arrival order.
SYMBOLS = ("XAUUSDT", "XAGUSDT", "TSLAUSDT", "NVDAUSDT")
DEDUP_SECONDS = 180
MAX_QUEUE_AGE = 30
queues = {}
receipts = {}
test_message_sent = False
test_message_in_progress = False
accepting = False
client = None
logging.getLogger("httpx").setLevel(logging.WARNING)  # Bot URLs contain credentials.

@asynccontextmanager
async def lifespan(app):
    global client, accepting
    timeout = httpx.Timeout(10.0, connect=2.0, write=3.0, pool=1.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        queues.update({symbol: asyncio.Queue(maxsize=32) for symbol in SYMBOLS})
        workers = [asyncio.create_task(sender(symbol)) for symbol in SYMBOLS]
        accepting = True
        try:
            yield
        finally:
            accepting = False
            try:
                await asyncio.wait_for(asyncio.gather(*(q.join() for q in queues.values())), 25)
            except asyncio.TimeoutError:
                log.error("Shutdown drain timed out; check outstanding delivery receipts")
            finally:
                for worker in workers:
                    worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
                queues.clear()

app=FastAPI(docs_url=None,redoc_url=None,lifespan=lifespan)

@app.get("/")
async def root():
    return {"status":"online","service":"MetalStockBinance webhook","webhook":"POST /webhook"}

@app.get("/health")
async def health():
    return {"status":"ok","relay_version":"async-v2","telegram_configured":bool(os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"))}

@app.get("/test-telegram/{token}", include_in_schema=False)
async def test_telegram(token: str):
    """Send one fixed, harmless channel test; never sends a trading/Cornix command."""
    global test_message_sent, test_message_in_progress
    expected = os.getenv("TEST_ENDPOINT_TOKEN", "").strip()
    if not expected or not secrets.compare_digest(token, expected):
        raise HTTPException(404, "Not found")
    if test_message_sent:
        return {"status": "already_sent"}
    if test_message_in_progress:
        raise HTTPException(409, "Test message already in progress")
    if not accepting or not all(os.getenv(k, "").strip() for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")):
        raise HTTPException(503, "Relay unavailable")
    test_message_in_progress = True
    message = (
        "✅ FalconBull Telegram Test\n\n"
        "✅ Bot API accepted the channel message\n"
        "✅ Channel posting permission verified\n"
        "✅ Render-to-Telegram delivery successful\n\n"
        "No trading command was sent."
    )
    try:
        message_id = await telegram(message, time.monotonic() + 20)
    except DeliveryError as exc:
        log.error("Telegram test failed reason=%s", exc)
        raise HTTPException(502, f"Telegram test failed: {exc}") from exc
    finally:
        test_message_in_progress = False
    test_message_sent = True
    log.info("Telegram test accepted message_id=%s", message_id)
    return {"status": "sent", "message_id": message_id}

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
        pair=match.group(1).upper().replace("/", "").removesuffix(".P")
        return pair,"/close #"+pair.replace("USDT","/USDT")
    match=SYMBOL.search(text)
    if not match or not ENTRY.search(text):
        raise ValueError("Unsupported entry or exit message")
    name=match.group(1).upper().replace("/", "").removesuffix(".P")
    # Send a Cornix-normalized pair in the entry itself; retain the raw
    # normalized contract symbol internally for per-market queue ordering.
    text=field(text,"Symbol",name.replace("USDT","/USDT"))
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

class DeliveryError(Exception):
    def __init__(self, state, reason):
        self.state = state
        super().__init__(reason)

async def telegram(text, deadline):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    url = "https://api.telegram.org/bot" + token + "/sendMessage"
    for attempt in range(3):
        if time.monotonic() >= deadline:
            raise DeliveryError("failed", "delivery window expired before send")
        try:
            response = await client.post(url, json={"chat_id": chat, "text": text,
                                                    "disable_web_page_preview": True})
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            delay = 0.25 * (attempt + 1)
        except httpx.RequestError as exc:
            raise DeliveryError("unconfirmed", type(exc).__name__) from None
        else:
            try:
                info = response.json()
            except ValueError:
                raise DeliveryError("unconfirmed", "invalid Telegram response") from None
            if response.status_code == 200 and info.get("ok"):
                return info["result"]["message_id"]
            if response.status_code != 429 or info.get("ok") is not False:
                state = "failed" if 400 <= response.status_code < 500 else "unconfirmed"
                description = re.sub(r"[\r\n]+", " ", str(info.get("description", "")))[:240]
                reason = f"Telegram HTTP {response.status_code}"
                if description:
                    reason += f": {description}"
                raise DeliveryError(state, reason)
            delay = max(1.0, float(info.get("parameters", {}).get("retry_after", 1)))
        if attempt == 2 or time.monotonic() + delay >= deadline:
            raise DeliveryError("failed", "connection or rate-limit retry budget exhausted")
        await asyncio.sleep(delay)

async def sender(symbol):
    queue = queues[symbol]
    while True:
        key, output, created = await queue.get()
        kind = "close" if output.startswith("/close") else "entry"
        try:
            message_id = await telegram(output, created + MAX_QUEUE_AGE)
            state = "delivered"
            log.info("Telegram accepted %s signal for %s event=%s message_id=%s",
                     kind, symbol, key[:16], message_id)
        except DeliveryError as exc:
            state = exc.state
            log.error("Telegram %s %s %s event=%s reason=%s", state, symbol, kind, key[:16], exc)
        except asyncio.CancelledError:
            log.error("Telegram unconfirmed %s %s event=%s shutdown", symbol, kind, key[:16])
            raise
        except Exception as exc:
            state = "unconfirmed"
            log.error("Telegram unconfirmed %s %s event=%s reason=%s",
                      symbol, kind, key[:16], type(exc).__name__)
        finally:
            queue.task_done()
        receipts[key] = (state, time.monotonic())

@app.post("/webhook", status_code=202)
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
    if not accepting or not all(os.getenv(k, "").strip() for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")):
        raise HTTPException(503, "Relay unavailable")
    key = hashlib.sha256(message.encode("utf-8")).hexdigest()
    now = time.monotonic()
    for previous, (state, updated) in list(receipts.items()):
        if state != "queued" and now - updated > DEDUP_SECONDS:
            del receipts[previous]
    if key in receipts:
        return {"status": "duplicate", "delivery": receipts[key][0], "symbol": symbol}
    # No await between the lookup and insertion: atomic on the single Uvicorn event loop.
    try:
        queues[symbol].put_nowait((key, output, now))
    except asyncio.QueueFull:
        raise HTTPException(503, "Relay queue full") from None
    receipts[key] = ("queued", now)
    log.info("Queued %s signal for %s event=%s",
             "close" if output.startswith("/close") else "entry", symbol, key[:16])
    return {"status": "queued", "symbol": symbol}
