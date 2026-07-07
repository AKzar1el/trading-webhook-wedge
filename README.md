# Trading Webhook Wedge 🔗

[![Release](https://img.shields.io/github/v/release/AKzar1el/trading-webhook-wedge)](https://github.com/AKzar1el/trading-webhook-wedge/releases)
[![License](https://img.shields.io/github/license/AKzar1el/trading-webhook-wedge)](https://github.com/AKzar1el/trading-webhook-wedge/blob/main/LICENSE)
[![Stars](https://img.shields.io/github/stars/AKzar1el/trading-webhook-wedge?style=social)](https://github.com/AKzar1el/trading-webhook-wedge/stargazers)

A secure, lightweight webhook-to-execution bridge ("wedge") designed to link external charting platforms (like TradingView alerts or custom scripts) directly to execution engines:
*   **MetaTrader 5 (MT5)** (via official Python API)
*   **Solana DEX** (via Jupiter Aggregator API)

This tool fills a key gap for retail traders: it lets you automate trades directly from TradingView charts/indicators without paying monthly subscriptions to closed-source middleman SaaS platforms.

## 🛡️ Features
*   **High-Security Authentication**: Webhooks are verified using a secure token signature (`X-Wedge-Key`) to prevent unauthorized deal injections.
*   **Decoupled Architecture**: Easily extendable to other platforms (e.g. Binance, Bybit, dYdX).
*   **Windows & Linux Friendly**: Provides safe import mock fallbacks for Windows-dependent libraries (like MetaTrader5) when running in local development or cloud environments.

## 🚀 Setup Instructions

### 1. Installation
Clone the repository and install the dependencies:
```bash
pip install -r requirements.txt
```

### 2. Configure Environment Variables
Set your secure API key and platform keys:
```bash
export WEDGE_API_KEY="your-super-secure-webhook-key"
export SOLANA_PRIVATE_KEY="your-solana-wallet-private-key"

# Optional Discord/Telegram notifications (leave empty to disable)
export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."
export TELEGRAM_BOT_TOKEN="your-telegram-bot-token"
export TELEGRAM_CHAT_ID="your-chat-id"
```

### 3. Run the Webhook Server
Start the FastAPI server:
```bash
uvicorn app:app --host 0.0.0.0 --port 8000
```

---

## 🎯 Connecting to TradingView
In your TradingView Alert settings, configure the alert:
1.  **Webhook URL**: `http://your-server-ip:8000/webhook`
2.  **Message Body (JSON)**:
    ```json
    {
      "engine": "solana",
      "symbol": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", // USDC Mint
      "action": "buy",
      "volume": 100000000 // 100 USDC (in decimals)
    }
    ```
    Or for MetaTrader 5:
    ```json
    {
      "engine": "mt5",
      "symbol": "EURUSD",
      "action": "buy",
      "volume": 0.1
    }
    ```
3.  **HTTP Headers**: Ensure your alert includes the header `X-Wedge-Key: your-super-secure-webhook-key`.

## Disclaimer
This software is for educational purposes only. Automated trading involves significant risk. Always test configurations on demo/paper accounts before exposing live capital.

---

*If you find this project helpful, please consider leaving a ⭐ to support open-source algorithmic trading!*
