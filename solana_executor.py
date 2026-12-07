import os
from decimal import Decimal
import httpx

BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
MAX_SAFE_RAW_AMOUNT = 2**53 - 1


def is_valid_raw_amount(amount: object) -> bool:
    """Accept only positive integer-valued numbers in the safe JSON integer range."""
    return (
        isinstance(amount, (int, float))
        and not isinstance(amount, bool)
        and 0 < amount <= MAX_SAFE_RAW_AMOUNT
        and int(amount) == amount
    )


def is_valid_mint_address(address: str) -> bool:
    """Check that a base58 address decodes to exactly 32 bytes."""
    if not isinstance(address, str) or not 32 <= len(address) <= 44:
        return False

    value = 0
    for char in address:
        digit = BASE58_ALPHABET.find(char)
        if digit < 0:
            return False
        value = value * 58 + digit

    # Each leading '1' encodes a zero byte, not part of the numeric value.
    leading_zeroes = len(address) - len(address.lstrip("1"))
    return leading_zeroes + (value.bit_length() + 7) // 8 == 32


async def execute_solana_swap(token_address: str, action: str, amount: float, slippage: int | float | Decimal = 1.0):
    """
    Simulates a swap or retrieves a quote. Never signs or sends transactions.
    """
    if action not in ("buy", "sell") or not is_valid_raw_amount(amount):
        raise ValueError("Invalid Solana action or raw input amount.")
    amount = int(amount)
    if (type(slippage) not in (int, float, Decimal)
            or (isinstance(slippage, Decimal) and not slippage.is_finite())
            or not 0 <= slippage <= 100):
        raise ValueError("Invalid slippage percentage.")
    if not is_valid_mint_address(token_address):
        raise ValueError("Solana mint must be a base58-encoded 32-byte address.")
    # WSOL address (wrapped SOL)
    WSOL_MINT = "So11111111111111111111111111111111111111112"
    
    input_mint = WSOL_MINT if action.lower() == "buy" else token_address
    output_mint = token_address if action.lower() == "buy" else WSOL_MINT
    
    # Quotes are public data; a wallet private key is neither needed nor accepted.
    if os.getenv("WEDGE_ENABLE_SOLANA_QUOTES", "") != "1":
        return {
            "mock": True,
            "input_mint": input_mint,
            "output_mint": output_mint,
            "amount": amount,
            "comment": "Simulation only; no transaction sent."
        }

    # 1. Fetch quote from Jupiter API
    # Jupiter API expects amounts in raw decimals. We assume amount is pre-formatted, or we can fetch decimals.
    # For SOL, decimals is 9. For USDC, it is 6.
    # This is a basic illustration.
    quote_url = "https://quote-api.jup.ag/v6/quote"
    
    async with httpx.AsyncClient() as client:
        quote_response = await client.get(quote_url, params={
            "inputMint": input_mint,
            "outputMint": output_mint,
            "amount": amount,
            # Integer division avoids rounding a long decimal up before truncation.
            "slippageBps": int(Decimal(str(slippage)) // Decimal("0.01")),
        })
        quote_response.raise_for_status()
            
        quote_data = quote_response.json()
        
        return {
            "quote": quote_data,
            "status": "quote_only",
            "info": "No transaction was built, signed or submitted."
        }
