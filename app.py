import os
import httpx
from fastapi import FastAPI, HTTPException, Security, Depends
from fastapi.security.api_key import APIKeyHeader
from pydantic import BaseModel
from typing import Optional

# Import executors
from mt5_executor import execute_mt5_order
from solana_executor import execute_solana_swap

app = FastAPI(
    title="Trading Webhook Wedge",
    description="A secure webhook-to-execution bridge connecting TradingView alerts to MT5 and Solana DEX.",
    version="1.0.0"
)

API_KEY = os.getenv("WEDGE_API_KEY", "default-secure-wedge-key")
API_KEY_NAME = "X-Wedge-Key"
api_key_header = APIKeyHeader(name=API_KEY_NAME, auto_error=False)

DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

async def get_api_key(header_key: str = Depends(api_key_header)):
    if header_key == API_KEY:
        return header_key
    raise HTTPException(status_code=403, detail="Invalid X-Wedge-Key signature.")

async def send_notification(title: str, message: str, success: bool = True):
    # 1. Discord Alerts
    if DISCORD_WEBHOOK_URL:
        color = 3066993 if success else 15158332
        payload = {
            "embeds": [{
                "title": title,
                "description": message,
                "color": color
            }]
        }
        try:
            async with httpx.AsyncClient() as client:
                await client.post(DISCORD_WEBHOOK_URL, json=payload)
        except Exception as e:
            print(f"Failed to send Discord alert: {e}")

    # 2. Telegram Alerts
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        emoji = "✅" if success else "❌"
        text = f"{emoji} *{title}*\n\n{message}"
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        try:
            async with httpx.AsyncClient() as client:
                await client.post(url, json={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "text": text,
                    "parse_mode": "Markdown"
                })
        except Exception as e:
            print(f"Failed to send Telegram alert: {e}")

class AlertPayload(BaseModel):
    engine: str  # "mt5" or "solana"
    symbol: str  # e.g., "EURUSD" or token mint address
    action: str  # "buy" or "sell"
    volume: float  # e.g., 0.1 lots or swap amount
    slippage: Optional[float] = 1.0  # Optional slippage percentage
    magic_number: Optional[int] = 123456  # Trade identifier

@app.post("/webhook", dependencies=[Depends(get_api_key)])
async def handle_alert(payload: AlertPayload):
    print(f"Received alert signal: {payload}")
    
    if payload.engine == "mt5":
        try:
            result = execute_mt5_order(
                symbol=payload.symbol,
                action=payload.action,
                volume=payload.volume,
                magic=payload.magic_number
            )
            msg = f"**Platform**: MetaTrader 5\n**Symbol**: {payload.symbol}\n**Action**: {payload.action.upper()}\n**Volume**: {payload.volume}\n**Ticket**: {result.get('ticket', 'N/A')}"
            await send_notification("Trade Executed Successfully", msg, success=True)
            return {"status": "success", "platform": "MT5", "details": result}
        except Exception as e:
            msg = f"**Platform**: MetaTrader 5\n**Symbol**: {payload.symbol}\n**Action**: {payload.action.upper()}\n**Volume**: {payload.volume}\n**Error**: {str(e)}"
            await send_notification("Trade Execution Failed", msg, success=False)
            raise HTTPException(status_code=500, detail=f"MT5 execution failed: {str(e)}")
            
    elif payload.engine == "solana":
        try:
            result = await execute_solana_swap(
                token_address=payload.symbol,
                action=payload.action,
                amount=payload.volume,
                slippage=payload.slippage
            )
            msg = f"**Platform**: Solana DEX\n**Token**: {payload.symbol}\n**Action**: {payload.action.upper()}\n**Amount**: {payload.volume}\n**Tx Signature**: {result.get('tx_signature', 'N/A')}"
            await send_notification("Trade Executed Successfully", msg, success=True)
            return {"status": "success", "platform": "Solana", "details": result}
        except Exception as e:
            msg = f"**Platform**: Solana DEX\n**Token**: {payload.symbol}\n**Action**: {payload.action.upper()}\n**Amount**: {payload.volume}\n**Error**: {str(e)}"
            await send_notification("Trade Execution Failed", msg, success=False)
            raise HTTPException(status_code=500, detail=f"Solana execution failed: {str(e)}")
            
    else:
        raise HTTPException(status_code=400, detail="Invalid engine specified. Choose 'mt5' or 'solana'.")

@app.get("/health")
def health_check():
    return {"status": "online"}
