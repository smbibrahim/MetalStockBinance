# MetalStockBinance — TradingView to Telegram/Cornix

Dedicated webhook bridge for **XAUUSDT.P, XAGUSDT.P, TSLAUSDT.P and NVDAUSDT.P**.

## Render
Python; Build: `pip install -r requirements.txt`; Start: `uvicorn app:app --host 0.0.0.0 --port $PORT`.
Health check: `/health`. Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in Render Environment after deployment.

## TradingView alert settings
Use **Order fills only**. Webhook URL: `https://<render-host>.onrender.com/webhook`.
Alert **Message**:

```
{{strategy.order.alert_message}}
__FB_FILL_PRICE__={{strategy.order.price}}
__FB_FILL_QTY__={{strategy.order.contracts}}
__FB_ORDER_ID__={{strategy.order.id}}
__FB_ORDER_TIME__={{timenow}}
```

An entry sends the configured Pine plain-text template with entry and quantity replaced by TradingView order-fill values, and percentage SL/TP calculated using arbitrary-precision decimal arithmetic. TP, SL, time, overnight and equity guard exits send **only** `/close #XAUUSDT` (or the corresponding symbol).

**Security warning:** No webhook secret by request. The endpoint is public, and anybody learning its URL can try to inject commands. It restricts supported symbols and message patterns but cannot authenticate the sender.

The service starts without Telegram credentials. `GET /health` reports whether configured; `POST /webhook` returns 503 until both secrets are supplied. Successful delivery means Telegram's Bot API accepted the message, not that Cornix actually closed an exchange position.

No disk. In-memory duplicate suppression across retries within a process. Telegram timeouts can have unknown delivery status, and TradingView-to-Cornix execution timing is not guaranteed.

A separately downloadable updated Pine script accompanies this deployment. Recreate each TradingView alert after replacing the strategy, as TradingView captures a strategy snapshot when the alert is created.
