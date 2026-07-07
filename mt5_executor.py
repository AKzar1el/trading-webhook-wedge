import sys

# Safe import of MetaTrader5 since it is Windows-only
MT5_AVAILABLE = False
try:
    if sys.platform == "win32":
        import MetaTrader5 as mt5
        MT5_AVAILABLE = True
except ImportError:
    pass

def execute_mt5_order(symbol: str, action: str, volume: float, magic: int = 123456):
    """
    Connects to the MT5 terminal and places a market order.
    """
    if not MT5_AVAILABLE:
        # Mock fallback for development / non-Windows environments
        print(f"[Mock MT5] Executing: {action.upper()} {volume} lots of {symbol}")
        return {
            "mock": True,
            "symbol": symbol,
            "action": action,
            "volume": volume,
            "ticket": 999999,
            "comment": "Mock trade executed successfully."
        }

    # Initialize MT5 connection
    if not mt5.initialize():
        raise Exception(f"initialize() failed, error code: {mt5.last_error()}")

    # Prepare order request
    order_type = mt5.ORDER_TYPE_BUY if action.lower() == "buy" else mt5.ORDER_TYPE_SELL
    price = mt5.symbol_info_tick(symbol).ask if action.lower() == "buy" else mt5.symbol_info_tick(symbol).bid
    
    deviation = 20
    request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": volume,
        "type": order_type,
        "price": price,
        "deviation": deviation,
        "magic": magic,
        "comment": "Wedge Webhook Execution",
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }

    # Send transaction
    result = mt5.order_send(request)
    mt5.shutdown()

    if result.retcode != mt5.TRADE_RETCODE_DONE:
        raise Exception(f"order_send failed: {result.comment} (code: {result.retcode})")

    return {
        "ticket": result.order,
        "volume": result.volume,
        "price": result.price,
        "retcode": result.retcode,
        "comment": result.comment
    }
