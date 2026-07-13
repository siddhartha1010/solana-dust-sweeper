"""main.py — dust sweeper loop runner.

Boots the environment configuration, opens an async Solana RPC connection, and
runs the per-token sweep pipeline:

  Branch A — normal dust: Jupiter quote -> swap -> (live) close account.
  Branch B — un-swappable crumb (NoRoutesFoundError): native burn + close.
  Branch C — generic Jupiter/network error: log and skip to the next token.

Enforces MTU packing (<= 3 tokens/tx) and an anti-throttling sleep between
iterations per the CLAUDE.md spec.
"""

import asyncio
import base64
import os

import aiohttp
from dotenv import load_dotenv
from solana.rpc.async_api import AsyncClient
from solana.rpc.commitment import Confirmed
from solders.keypair import Keypair
from solders.transaction import VersionedTransaction

from jupiter_client import JupiterClient, JupiterError, NoRoutesFoundError
from solana_utils import (
    build_burn_and_close_tx,
    build_close_account_tx,
    fetch_dust_token_accounts,
    send_and_confirm_transaction,
)

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

load_dotenv()

RPC_ENDPOINT = os.getenv("RPC_ENDPOINT", "https://api.devnet.solana.com")
SOLANA_PRIVATE_KEY = os.getenv("SOLANA_PRIVATE_KEY")
MOCK_MODE = os.getenv("MOCK_MODE", "True").lower() == "true"

# Max token actions per transaction to stay under the 1232-byte packet limit.
MAX_TOKENS_PER_TX = 3

# Anti-throttling delay between RPC iterations (CLAUDE.md rate-limit rule).
RPC_ITER_DELAY_SECONDS = 1

# Temporary hardcoded dust set so the loop has raw data to chew on.
# `base_units` is the raw on-chain amount; live runs read this from the account.
# Balances under jupiter_client.MIN_ROUTABLE_BASE_UNITS (1000) are un-swappable
# crumbs and fall through to the native burn/close batch layer.
DUMMY_DUST_TOKENS = [
    {"symbol": "BONK", "mint": "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263", "amount": 0.00042, "base_units": 42000},
    {"symbol": "WIF", "mint": "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm", "amount": 0.00311, "base_units": 3110000},
    {"symbol": "MYRO", "mint": "HhJpBhRRn4g56VsyLuT8DL5Bv31HkXqsrahTTUCZeZg4", "amount": 0.00007, "base_units": 70},
    {"symbol": "TRASH", "mint": "9XwavLi4J7m7BufUmFvgTBHpdCxWyuXibTDKh3NByhfX", "amount": 0.00001, "base_units": 5},
    {"symbol": "SCAM", "mint": "D6qHVpnRkW2FB6XBUE4XZ9vKamSzSSvJPBaNMBapCzqP", "amount": 0.00002, "base_units": 120},
    {"symbol": "RUG", "mint": "6CRbyo54Eqn9jMoGD7whBqSseAS6FDE7azGQgatnVBD7", "amount": 0.00001, "base_units": 12},
]


def _mask_secret(value: str | None) -> str:
    """Return a redacted preview of a secret so we never log key material."""
    if not value:
        return "<not set>"
    return f"set (len={len(value)}, ****{value[-4:]})"


def load_owner_keypair() -> Keypair:
    """Load the signer from SOLANA_PRIVATE_KEY.

    In mock mode a bad/placeholder key is tolerated: we fall back to an
    ephemeral keypair purely so instruction builders have a valid pubkey.
    In live mode a parse failure is fatal — we refuse to run unsigned.
    """
    try:
        return Keypair.from_base58_string(SOLANA_PRIVATE_KEY)
    except Exception as exc:  # invalid/placeholder key material
        if MOCK_MODE:
            placeholder = Keypair()
            print(
                f"[env] ⚠ SOLANA_PRIVATE_KEY not a valid base58 key ({exc.__class__.__name__}); "
                f"using ephemeral placeholder {str(placeholder.pubkey())[:8]}... (MOCK only)."
            )
            return placeholder
        raise RuntimeError("SOLANA_PRIVATE_KEY is invalid — refusing to run in live mode.") from exc


# --------------------------------------------------------------------------- #
# Per-token processing
# --------------------------------------------------------------------------- #


async def _execute_swap_live(
    client: AsyncClient,
    swap_payload: dict,
    owner_keypair: Keypair,
    mint: str,
) -> None:
    """Live-only: deserialize Jupiter's tx, sign, broadcast, then close account."""
    raw = base64.b64decode(swap_payload["swapTransaction"])
    unsigned = VersionedTransaction.from_bytes(raw)
    # Re-sign the compiled message locally with our keypair.
    signed = VersionedTransaction(unsigned.message, [owner_keypair])
    resp = await client.send_transaction(signed)
    print(f"[swap] broadcast swap for {mint[:8]}... — signature {resp.value}")

    # Reclaim the ~0.00204 SOL rent from the now-empty account.
    blockhash = (await client.get_latest_blockhash()).value.blockhash
    close_tx = build_close_account_tx(mint, owner_keypair, recent_blockhash=blockhash)
    await send_and_confirm_transaction(close_tx, client, mock_mode=False)


async def process_token(
    token: dict,
    client: AsyncClient,
    jup: JupiterClient,
    owner_keypair: Keypair,
    native_only: bool = False,
) -> dict | None:
    """Run a single dust token through the swap / fallback / error branches.

    Returns the token dict when it resolves to the native burn/close fallback
    (so the caller can aggregate it into a batch); otherwise returns None.

    `native_only` skips Jupiter entirely and routes straight to burn/close —
    used on devnet, where Jupiter has no liquidity to quote against.
    """
    symbol = token["symbol"]
    mint = token["mint"]
    amount = token["base_units"]
    owner_pubkey = str(owner_keypair.pubkey())

    print("-" * 60)
    print(f"[token] {symbol} ({mint[:8]}...) raw balance={amount}")

    if native_only:
        print(f"[route] Jupiter has no devnet liquidity — routing {symbol} to native burn/close.")
        return token

    try:
        # ---- Branch A: normal dust swap via Jupiter ---------------------- #
        quote = await jup.get_quote(mint, amount)
        swap_payload = await jup.get_swap_transaction(quote, owner_pubkey)

        if MOCK_MODE:
            print(
                f"[swap:mock] route executed {symbol}: {amount} -> "
                f"{quote['outAmount']} WSOL | tx={swap_payload['swapTransaction'][:16]}..."
            )
            print(f"[swap:mock] simulated signature MOCK_SWAP_{symbol}")
        else:
            await _execute_swap_live(client, swap_payload, owner_keypair, mint)
        return None

    except NoRoutesFoundError:
        # ---- Branch B: un-swappable micro-crumb -> queue for batch ------- #
        print(
            f"[fallback] Sub-penny crumb detected ({symbol}). Bypassing Jupiter, "
            f"queuing for native burn/close batch..."
        )
        return token

    except (JupiterError, aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
        # ---- Branch C: generic Jupiter/network failure -> skip ----------- #
        print(f"[warn] {symbol} swap failed ({exc.__class__.__name__}): {exc} — skipping token.")
        return None


def _humanize_list(names: list[str]) -> str:
    """Format ['A','B','C'] -> 'A, B, and C' for readable batch logs."""
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} and {names[1]}"
    return f"{', '.join(names[:-1])}, and {names[-1]}"


async def process_fallback_batches(
    fallback_tokens: list[dict],
    client: AsyncClient,
    owner_keypair: Keypair,
) -> None:
    """Pack queued crumbs into <=3-token atomic burn/close frames and transmit.

    Each batch compiles one transaction carrying a Burn + CloseAccount pair per
    token, sent as a single network frame. An anti-throttling sleep separates
    batch transmissions per the CLAUDE.md rate-limit rule.
    """
    if not fallback_tokens:
        print("[batch] No sub-penny crumbs queued — nothing to burn/close.")
        return

    batches = [
        fallback_tokens[i : i + MAX_TOKENS_PER_TX]
        for i in range(0, len(fallback_tokens), MAX_TOKENS_PER_TX)
    ]
    print("=" * 60)
    print(
        f"Native burn/close: {len(fallback_tokens)} crumbs -> "
        f"{len(batches)} batch(es) of up to {MAX_TOKENS_PER_TX}"
    )
    print("=" * 60)

    for idx, batch in enumerate(batches):
        names = [t["symbol"] for t in batch]
        print(
            f"[batch {idx}] Packing {_humanize_list(names)} into a single "
            f"transaction frame ({len(batch)} burns + {len(batch)} closes)..."
        )
        try:
            blockhash = None
            if not MOCK_MODE:
                blockhash = (await client.get_latest_blockhash()).value.blockhash
            items = []
            for t in batch:
                item = {"mint": t["mint"], "amount": t["base_units"]}
                if t.get("token_account"):  # explicit account from a live scan
                    item["token_account"] = t["token_account"]
                items.append(item)
            batch_tx = build_burn_and_close_tx(
                items, owner_keypair, recent_blockhash=blockhash
            )
            sig = await send_and_confirm_transaction(batch_tx, client, MOCK_MODE)
            print(f"[batch {idx}] ✓ burned & closed {len(batch)} accounts. sig={sig}")
        except Exception as exc:  # keep going even if one batch frame fails
            print(f"[batch {idx}] ✗ burn/close frame failed: {exc!r} — skipping batch.")
        finally:
            # Rate-limit shield between batch transmissions.
            await asyncio.sleep(RPC_ITER_DELAY_SECONDS)


# --------------------------------------------------------------------------- #
# Boot / main loop
# --------------------------------------------------------------------------- #


async def main() -> None:
    """Boot config, connect to the RPC node, and sweep the dust set."""
    print("=" * 60)
    print("Solana Dust Sweeper — environment boot")
    print("=" * 60)
    print(f"[env] RPC_ENDPOINT       : {RPC_ENDPOINT}")
    print(f"[env] MOCK_MODE          : {MOCK_MODE}")
    print(f"[env] SOLANA_PRIVATE_KEY : {_mask_secret(SOLANA_PRIVATE_KEY)}")
    print(f"[env] MAX_TOKENS_PER_TX  : {MAX_TOKENS_PER_TX}")
    print(f"[env] dust tokens loaded : {len(DUMMY_DUST_TOKENS)}")
    print("[env] environment variables initialized successfully.\n")

    owner_keypair = load_owner_keypair()

    print(f"[rpc] connecting to {RPC_ENDPOINT} ...")
    client = AsyncClient(RPC_ENDPOINT)
    jup = JupiterClient(mock_mode=MOCK_MODE)
    try:
        if not await client.is_connected():
            print("[rpc] ✗ node did not respond as connected.")
            return
        block_height = (await client.get_block_height()).value
        print(f"[rpc] ✓ connected — block height {block_height}\n")

        # Select the dust set: live scan of the real wallet, or mock fixtures.
        # On devnet, Jupiter has no liquidity, so route everything native.
        native_only = False
        if MOCK_MODE:
            dust_tokens = DUMMY_DUST_TOKENS
        else:
            print("[scan] reading wallet's SPL token accounts ...")
            dust_tokens = await fetch_dust_token_accounts(client, owner_keypair.pubkey())
            for t in dust_tokens:
                print(f"[scan]   found {t['symbol']} ({t['mint'][:8]}...) "
                      f"balance={t['base_units']} acct={t['token_account'][:8]}...")
            native_only = "devnet" in RPC_ENDPOINT

        print("=" * 60)
        print(f"Sweeping {len(dust_tokens)} dust tokens (MOCK_MODE={MOCK_MODE})")
        print("=" * 60)

        # Snapshot wallet SOL before the sweep so we can show the rent reclaimed.
        sol_before = None
        if not MOCK_MODE:
            sol_before = (await client.get_balance(owner_keypair.pubkey(), commitment=Confirmed)).value

        # Pass 1: swap what we can; aggregate un-swappable crumbs for batching.
        fallback_tokens: list[dict] = []
        for token in dust_tokens:
            try:
                queued = await process_token(
                    token, client, jup, owner_keypair, native_only=native_only
                )
                if queued is not None:
                    fallback_tokens.append(queued)
            finally:
                # Rate-limit shield runs even when a branch bails early.
                await asyncio.sleep(RPC_ITER_DELAY_SECONDS)

        # Pass 2: native burn/close batches for the crumbs (<=3 tokens/frame).
        await process_fallback_batches(fallback_tokens, client, owner_keypair)

        # Report the outcome: accounts remaining + rent reclaimed (live only).
        if not MOCK_MODE:
            remaining = await fetch_dust_token_accounts(client, owner_keypair.pubkey())
            sol_after = (await client.get_balance(owner_keypair.pubkey(), commitment=Confirmed)).value
            print("=" * 60)
            print("SWEEP RESULT")
            print("=" * 60)
            print(f"token accounts before : {len(dust_tokens)}")
            print(f"token accounts after  : {len(remaining)}")
            print(f"wallet SOL before     : {sol_before / 1e9:.9f}")
            print(f"wallet SOL after      : {sol_after / 1e9:.9f}")
            print(f"net SOL reclaimed     : {(sol_after - sol_before) / 1e9:+.9f} "
                  f"(rent from closed accounts minus tx fees)")

        print("-" * 60)
        print("[done] Dust sweep pass complete.")
    finally:
        await client.close()
        print("[rpc] connection closed.")


if __name__ == "__main__":
    asyncio.run(main())
