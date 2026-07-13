"""jupiter_client.py — Jupiter Quote/Swap API engine.

Wraps Jupiter's v6 routing endpoints behind a small async client. When
MOCK_MODE is active, Quote/Swap requests are intercepted and simulated so the
pipeline can be exercised on Devnet without live Mainnet liquidity.

Mock behaviour is deliberately asymmetric:
  - MYRO (HhJpBhRR...) simulates an un-swappable sub-penny crumb by raising
    NoRoutesFoundError — this exercises the native burn/close fallback path.
  - Every other mint returns a healthy quote with a valid `outAmount`.
"""

import asyncio
import os

import aiohttp

# --------------------------------------------------------------------------- #
# Endpoints & constants
# --------------------------------------------------------------------------- #

JUPITER_QUOTE_URL = "https://quote-api.jup.ag/v6/quote"
JUPITER_SWAP_URL = "https://quote-api.jup.ag/v6/swap"

# Default output mint we sweep dust into: wrapped SOL.
WSOL_MINT = "So11111111111111111111111111111111111111112"

# Mint whose swap we deliberately fail in mock mode (the un-swappable crumb).
MYRO_MINT = "HhJpBhRRn4g56VsyLuT8DL5Bv31HkXqsrahTTUCZeZg4"

# Below this raw balance a mock swap has no viable route — a sub-penny crumb.
# Anything smaller falls through to the native burn/close batch layer.
MIN_ROUTABLE_BASE_UNITS = 1_000

# Network timeout for live Jupiter calls.
REQUEST_TIMEOUT_SECONDS = 15


class JupiterError(Exception):
    """Base class for Jupiter client failures."""


class NoRoutesFoundError(JupiterError):
    """Raised when Jupiter cannot route a swap for a given mint.

    Signals the caller to fall back to the native burn + close-account chain.
    """


class JupiterClient:
    """Async wrapper around Jupiter's Quote/Swap API.

    Accepts global environment configuration so callers can flip MOCK_MODE and
    the target output mint without touching module internals.
    """

    def __init__(
        self,
        mock_mode: bool | None = None,
        output_mint: str = WSOL_MINT,
        slippage_bps: int = 50,
    ) -> None:
        # Fall back to the environment when the flag isn't passed explicitly.
        if mock_mode is None:
            mock_mode = os.getenv("MOCK_MODE", "True").lower() == "true"
        self.mock_mode = mock_mode
        self.output_mint = output_mint
        self.slippage_bps = slippage_bps

    # ----------------------------------------------------------------------- #
    # Quote
    # ----------------------------------------------------------------------- #

    async def get_quote(self, input_mint: str, amount: int) -> dict:
        """Fetch a swap quote for `amount` base units of `input_mint`.

        Returns Jupiter's quote payload (real or simulated). Raises
        NoRoutesFoundError when no route exists.
        """
        if self.mock_mode:
            return self._mock_quote(input_mint, amount)
        return await self._live_quote(input_mint, amount)

    def _mock_quote(self, input_mint: str, amount: int) -> dict:
        """Simulated quote. Sub-penny crumbs fail; everything else routes cleanly."""
        if input_mint == MYRO_MINT or amount < MIN_ROUTABLE_BASE_UNITS:
            print(f"[jupiter:mock] NO_ROUTES_FOUND for {input_mint[:8]}... (un-swappable dust)")
            raise NoRoutesFoundError(
                f"NO_ROUTES_FOUND: no route for mint {input_mint} (amount={amount})"
            )

        # A plausible healthy quote: pretend we get ~90% of value out as WSOL.
        out_amount = max(1, int(amount * 0.9))
        print(f"[jupiter:mock] quote OK {input_mint[:8]}... -> outAmount={out_amount}")
        return {
            "inputMint": input_mint,
            "inAmount": str(amount),
            "outputMint": self.output_mint,
            "outAmount": str(out_amount),
            "otherAmountThreshold": str(out_amount),
            "swapMode": "ExactIn",
            "slippageBps": self.slippage_bps,
            "priceImpactPct": "0",
            "routePlan": [],
            "_mock": True,
        }

    async def _live_quote(self, input_mint: str, amount: int) -> dict:
        """Fetch a real quote from Jupiter's Quote API via aiohttp."""
        params = {
            "inputMint": input_mint,
            "outputMint": self.output_mint,
            "amount": str(amount),
            "slippageBps": str(self.slippage_bps),
        }
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(JUPITER_QUOTE_URL, params=params) as resp:
                    body = await resp.json(content_type=None)
                    if resp.status != 200:
                        print(f"[jupiter] quote HTTP {resp.status} for {input_mint[:8]}...: {body}")
                        raise JupiterError(f"Quote HTTP {resp.status}: {body}")
                    # Jupiter signals no route either via an error field or empty routePlan.
                    if not body or body.get("error") or not body.get("outAmount"):
                        raise NoRoutesFoundError(
                            f"NO_ROUTES_FOUND: {body.get('error', 'empty quote')} for {input_mint}"
                        )
                    return body
        except NoRoutesFoundError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            print(f"[jupiter] quote network error for {input_mint[:8]}...: {exc!r}")
            raise JupiterError(f"Quote request failed: {exc}") from exc

    # ----------------------------------------------------------------------- #
    # Swap transaction
    # ----------------------------------------------------------------------- #

    async def get_swap_transaction(self, quote_response: dict, user_pubkey: str) -> dict:
        """Build a swap transaction from a quote payload.

        Returns Jupiter's swap payload containing a base64 `swapTransaction`.
        """
        if self.mock_mode:
            return self._mock_swap(quote_response, user_pubkey)
        return await self._live_swap(quote_response, user_pubkey)

    def _mock_swap(self, quote_response: dict, user_pubkey: str) -> dict:
        """Simulated swap payload with a dummy base64 transaction blob."""
        # Not a real serialized tx — just a stable base64 placeholder blob.
        dummy_tx = "AQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        print(f"[jupiter:mock] swap tx built for {user_pubkey[:8]}... (dummy blob)")
        return {
            "swapTransaction": dummy_tx,
            "lastValidBlockHeight": 0,
            "_mock": True,
        }

    async def _live_swap(self, quote_response: dict, user_pubkey: str) -> dict:
        """POST the quote to Jupiter's Swap API and return the swap payload."""
        payload = {
            "quoteResponse": quote_response,
            "userPublicKey": user_pubkey,
            "wrapAndUnwrapSol": True,
        }
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(JUPITER_SWAP_URL, json=payload) as resp:
                    body = await resp.json(content_type=None)
                    if resp.status != 200:
                        print(f"[jupiter] swap HTTP {resp.status}: {body}")
                        raise JupiterError(f"Swap HTTP {resp.status}: {body}")
                    if not body.get("swapTransaction"):
                        raise JupiterError(f"Swap response missing transaction: {body}")
                    return body
        except JupiterError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            print(f"[jupiter] swap network error: {exc!r}")
            raise JupiterError(f"Swap request failed: {exc}") from exc
