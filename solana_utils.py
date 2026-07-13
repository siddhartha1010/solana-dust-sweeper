"""solana_utils.py — native burn/close on-chain actions.

Fallback path for un-swappable dust: build a Token Program `Burn` instruction
(drops the balance to exactly 0) followed by a `CloseAccount` instruction
(purges account state and reclaims the ~0.00204 SOL rent).

The builders compile real `solders` instructions and a `VersionedTransaction`
even in mock runs — only the *broadcast* is stubbed out, so the instruction
layout is genuinely exercised offline.
"""

import base64

from solana.rpc.commitment import Confirmed
from solana.rpc.core import TokenAccountOpts
from solana.rpc.models import TxOpts
from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.pubkey import Pubkey
from solders.transaction import VersionedTransaction
from spl.token._layouts import ACCOUNT_LAYOUT
from spl.token.constants import TOKEN_PROGRAM_ID
from spl.token.instructions import (
    burn,
    close_account,
    get_associated_token_address,
)
from spl.token.models import BurnParams, CloseAccountParams

# Rent (lamports) reclaimed when a token account is closed (~0.00204 SOL).
RENT_LAMPORTS = 2_039_280

# Max token actions per tx to stay under the 1232-byte packet (MTU) limit.
# Each token contributes a Burn + CloseAccount pair, so a full batch is 6 ixs.
MAX_TOKENS_PER_TX = 3


def _compile_tx(
    payer: Pubkey,
    instructions: list,
    owner_keypair: Keypair,
    recent_blockhash: Hash | None,
) -> VersionedTransaction:
    """Compile + sign a v0 transaction.

    In mock/offline use, `recent_blockhash` is None and a zero hash is used so
    the message compiles without a network round-trip. Live callers MUST pass a
    fresh blockhash from `get_latest_blockhash`, or the tx will be rejected.
    """
    blockhash = recent_blockhash if recent_blockhash is not None else Hash.default()
    message = MessageV0.try_compile(
        payer=payer,
        instructions=instructions,
        address_lookup_table_accounts=[],
        recent_blockhash=blockhash,
    )
    return VersionedTransaction(message, [owner_keypair])


def build_burn_and_close_tx(
    tokens: list[dict],
    owner_keypair: Keypair,
    recent_blockhash: Hash | None = None,
) -> VersionedTransaction:
    """Pack a batch of up to 3 tokens into one atomic burn+close transaction.

    `tokens` is a list of dicts, each with:
      - "mint"          (str): the token mint address
      - "amount"        (int): raw base-unit balance to burn (drops account to 0)
      - "token_account" (str, optional): the SPL account holding the balance.
        Defaults to the owner's canonical ATA for the mint when omitted — real
        dust isn't always at the ATA, so live scans should pass it explicitly.

    For every token a Burn then a CloseAccount instruction is appended in order,
    so a full batch of 3 compiles to 6 instructions executed atomically in a
    single network frame. Enforces the MTU cap of MAX_TOKENS_PER_TX.

    Live callers should pass each account's exact on-chain raw balance so every
    Burn zeroes its account before the paired CloseAccount can succeed.
    """
    if not tokens:
        raise ValueError("build_burn_and_close_tx requires at least one token.")
    if len(tokens) > MAX_TOKENS_PER_TX:
        raise ValueError(
            f"Batch of {len(tokens)} exceeds MAX_TOKENS_PER_TX={MAX_TOKENS_PER_TX} "
            f"(1232-byte MTU limit)."
        )

    owner = owner_keypair.pubkey()
    instructions = []
    for token in tokens:
        mint = Pubkey.from_string(token["mint"])
        if token.get("token_account"):
            token_account = Pubkey.from_string(token["token_account"])
        else:
            token_account = get_associated_token_address(owner, mint)
        instructions.append(
            burn(
                BurnParams(
                    program_id=TOKEN_PROGRAM_ID,
                    account=token_account,
                    mint=mint,
                    owner=owner,
                    amount=token["amount"],
                )
            )
        )
        instructions.append(
            close_account(
                CloseAccountParams(
                    program_id=TOKEN_PROGRAM_ID,
                    account=token_account,
                    dest=owner,  # rent lamports flow back to the owner
                    owner=owner,
                )
            )
        )
    return _compile_tx(owner, instructions, owner_keypair, recent_blockhash)


def build_close_account_tx(
    mint_address: str,
    owner_keypair: Keypair,
    recent_blockhash: Hash | None = None,
) -> VersionedTransaction:
    """Build a standalone CloseAccount tx to reclaim rent after a swap.

    Used on the normal-swap path: once Jupiter has drained the balance to 0,
    the now-empty account can be closed to recover the ~0.00204 SOL rent.
    """
    owner = owner_keypair.pubkey()
    mint = Pubkey.from_string(mint_address)
    token_account = get_associated_token_address(owner, mint)

    close_ix = close_account(
        CloseAccountParams(
            program_id=TOKEN_PROGRAM_ID,
            account=token_account,
            dest=owner,
            owner=owner,
        )
    )
    return _compile_tx(owner, [close_ix], owner_keypair, recent_blockhash)


async def fetch_dust_token_accounts(rpc_client, owner_pubkey: Pubkey) -> list[dict]:
    """Scan a wallet's real SPL token accounts and return them as sweep targets.

    Reads every account owned by `owner_pubkey` under the Token Program via
    `getTokenAccountsByOwner`, parses each account's mint and raw balance, and
    returns dicts shaped for build_burn_and_close_tx / the main loop:
      {"symbol", "mint", "token_account", "base_units"}

    This is what turns the sweeper into a real tool: instead of a hardcoded
    list, it acts on whatever dust actually lives in the wallet.
    """
    resp = await rpc_client.get_token_accounts_by_owner(
        owner_pubkey,
        TokenAccountOpts(program_id=TOKEN_PROGRAM_ID, encoding="base64"),
        commitment=Confirmed,
    )
    dust = []
    for keyed in resp.value:
        parsed = ACCOUNT_LAYOUT.parse(keyed.account.data)
        if parsed.state == 0:  # uninitialized account — nothing to sweep
            continue
        mint = Pubkey.from_bytes(bytes(parsed.mint))
        dust.append(
            {
                "symbol": str(mint)[:4].upper(),
                "mint": str(mint),
                "token_account": str(keyed.pubkey),
                "base_units": int(parsed.amount),
            }
        )
    return dust


async def send_and_confirm_transaction(tx, rpc_client, mock_mode: bool) -> str:
    """Broadcast a signed tx and wait for confirmation.

    Mock mode bypasses the RPC node entirely (the test keypair owns no real
    on-chain accounts) and returns a clearly-labelled simulated signature.
    """
    if mock_mode:
        # Derive a stable, obviously-fake signature from the tx bytes.
        raw = bytes(tx)
        pseudo = base64.b64encode(raw[:12]).decode().rstrip("=")
        sig = f"MOCK_SIG_{pseudo}"
        print(f"[solana:mock] Mocked Burn & Close executed — signature {sig}")
        return sig

    # Live path: broadcast the already-signed transaction and confirm it.
    # Preflight at Confirmed so accounts confirmed (but not yet finalized) by
    # earlier steps — e.g. a freshly initialized token account — are visible to
    # the simulator; the default finalized preflight races and fails spuriously.
    resp = await _with_429_retry(
        lambda: rpc_client.send_transaction(
            tx, opts=TxOpts(preflight_commitment=Confirmed)
        )
    )
    signature = resp.value
    await _with_429_retry(
        lambda: rpc_client.confirm_transaction(signature, commitment=Confirmed)
    )
    print(f"[solana] broadcast + confirmed — signature {signature}")
    return str(signature)


async def _with_429_retry(call, max_attempts: int = 5, base_delay: float = 2.0):
    """Retry an RPC call with backoff when the public node rate-limits us.

    Public devnet endpoints return HTTP 429 under load; this is a transient
    throttle, not a code error, so a short backoff-and-retry resolves it —
    consistent with the anti-throttling posture used elsewhere in the pipeline.
    """
    import asyncio as _asyncio

    from solana.exceptions import SolanaRpcException

    for attempt in range(1, max_attempts + 1):
        try:
            return await call()
        except SolanaRpcException as exc:
            is_429 = "429" in str(exc)
            if not is_429 or attempt == max_attempts:
                raise
            delay = base_delay * (2 ** (attempt - 1))
            print(f"[rpc] 429 rate-limited — retrying in {delay:.0f}s "
                  f"(attempt {attempt}/{max_attempts})...")
            await _asyncio.sleep(delay)
