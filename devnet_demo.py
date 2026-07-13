"""devnet_demo.py — real on-chain proof of the burn/close + rent reclamation.

Jupiter has no devnet liquidity, so this demo exercises the *native* path — the
part of the sweeper that genuinely works on-chain:

  1. Ensures a devnet keypair exists in .env (creates one if needed).
  2. Requires that wallet to be funded (via the web faucet — see instructions).
  3. Mints a fresh dust token to the wallet so there is something to sweep.
  4. Sweeps it with the sweeper's own `build_burn_and_close_tx` +
     `send_and_confirm_transaction` (LIVE, mock_mode=False).
  5. Prints real transaction signatures + Explorer links and shows the
     reclaimed rent as a SOL balance increase.

Run it twice: the first run creates + reports the wallet to fund; after you
fund it via the faucet, the second run does the full on-chain sweep.

    python devnet_demo.py
"""

import asyncio
import os

import base58
from dotenv import load_dotenv, set_key
from solana.rpc.async_api import AsyncClient
from solana.rpc.commitment import Confirmed
from solana.rpc.models import TxOpts
from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.pubkey import Pubkey
from solders.system_program import CreateAccountParams, create_account
from solders.transaction import VersionedTransaction
from spl.token._layouts import ACCOUNT_LAYOUT, MINT_LAYOUT
from spl.token.constants import TOKEN_PROGRAM_ID
from spl.token.instructions import initialize_account3, initialize_mint, mint_to
from spl.token.models import (
    InitializeAccount3Params,
    InitializeMintParams,
    MintToParams,
)

from solana_utils import build_burn_and_close_tx, send_and_confirm_transaction

ENV_PATH = os.path.join(os.path.dirname(__file__), ".env")

load_dotenv(ENV_PATH)

RPC_ENDPOINT = os.getenv("RPC_ENDPOINT", "https://api.devnet.solana.com")

DUST_DECIMALS = 5
DUST_BASE_UNITS = 50  # 0.00050 tokens — a genuine sub-penny crumb
MIN_SOL_TO_RUN = 0.02  # enough for rent deposits + fees


def _explorer(sig: str) -> str:
    return f"https://explorer.solana.com/tx/{sig}?cluster=devnet"


def load_or_create_keypair() -> tuple[Keypair, bool]:
    """Return (keypair, created_new).

    - A valid base58 key in .env is used as-is.
    - A present-but-invalid key is a hard error — we REFUSE to overwrite it, so
      a mistyped/partly-pasted key is never silently destroyed.
    - Only a completely absent key triggers generating + saving a throwaway one.
    """
    raw = (os.getenv("SOLANA_PRIVATE_KEY") or "").strip()
    if raw:
        try:
            return Keypair.from_base58_string(raw), False
        except Exception as exc:
            raise SystemExit(
                "[key] SOLANA_PRIVATE_KEY is set but is not a valid base58 Solana key.\n"
                "      Fix the value in .env — refusing to overwrite it.\n"
                "      Phantom: Export Private Key gives one ~88-char base58 string\n"
                "      (the PRIVATE KEY, not the 12-word seed phrase). It must be on a\n"
                "      single line: SOLANA_PRIVATE_KEY=<that string>\n"
                f"      (parse error: {exc.__class__.__name__})"
            )
    kp = Keypair()
    secret_b58 = base58.b58encode(bytes(kp)).decode()
    set_key(ENV_PATH, "SOLANA_PRIVATE_KEY", secret_b58)  # secret never printed
    return kp, True


async def _send(client: AsyncClient, payer: Keypair, ixs, signers) -> str:
    """Compile, sign, broadcast, and confirm a v0 tx. Returns the signature.

    Preflight simulates at Confirmed so freshly-created accounts from prior
    (already-confirmed) transactions are visible — avoids spurious races.
    """
    blockhash = (await client.get_latest_blockhash()).value.blockhash
    msg = MessageV0.try_compile(
        payer=payer.pubkey(),
        instructions=ixs,
        address_lookup_table_accounts=[],
        recent_blockhash=blockhash,
    )
    tx = VersionedTransaction(msg, signers)
    resp = await client.send_transaction(tx, opts=TxOpts(preflight_commitment=Confirmed))
    sig = resp.value
    await client.confirm_transaction(sig, commitment=Confirmed)
    return str(sig)


async def _wait_visible(client: AsyncClient, pubkey: Pubkey, label: str):
    """Poll until an account is visible at Confirmed commitment."""
    for _ in range(20):
        info = (await client.get_account_info(pubkey, commitment=Confirmed)).value
        if info is not None:
            return info
        await asyncio.sleep(1)
    raise RuntimeError(f"{label} {pubkey} never became visible on-chain.")


async def create_dust_token(client: AsyncClient, payer: Keypair) -> tuple[Pubkey, Pubkey]:
    """Create a new mint + token account and mint a dust balance into it.

    Returns (mint, token_account). We create a plain token account directly
    (System create_account + initialize_account3) rather than via the ATA
    program, so the account address is deterministic and version-independent.
    """
    owner = payer.pubkey()

    # 1. Create + initialize the mint (one transaction).
    mint_kp = Keypair()
    mint = mint_kp.pubkey()
    mint_rent = (await client.get_minimum_balance_for_rent_exemption(MINT_LAYOUT.sizeof())).value
    create_mint_ix = create_account(
        CreateAccountParams(
            from_pubkey=owner,
            to_pubkey=mint,
            lamports=mint_rent,
            space=MINT_LAYOUT.sizeof(),
            owner=TOKEN_PROGRAM_ID,
        )
    )
    init_mint_ix = initialize_mint(
        InitializeMintParams(
            program_id=TOKEN_PROGRAM_ID,
            mint=mint,
            decimals=DUST_DECIMALS,
            mint_authority=owner,
            freeze_authority=owner,
        )
    )
    sig = await _send(client, payer, [create_mint_ix, init_mint_ix], [payer, mint_kp])
    await _wait_visible(client, mint, "mint")
    print(f"[setup] mint created  {mint}")
    print(f"        tx {_explorer(sig)}")

    # 2. Create the token account (own tx), then initialize it (own tx).
    # These are split because same-tx create+initialize hits a preflight race.
    acct_kp = Keypair()
    token_account = acct_kp.pubkey()
    acct_rent = (await client.get_minimum_balance_for_rent_exemption(ACCOUNT_LAYOUT.sizeof())).value
    create_acct_ix = create_account(
        CreateAccountParams(
            from_pubkey=owner,
            to_pubkey=token_account,
            lamports=acct_rent,
            space=ACCOUNT_LAYOUT.sizeof(),
            owner=TOKEN_PROGRAM_ID,
        )
    )
    sig = await _send(client, payer, [create_acct_ix], [payer, acct_kp])
    await _wait_visible(client, token_account, "token account")

    init_acct_ix = initialize_account3(
        InitializeAccount3Params(
            program_id=TOKEN_PROGRAM_ID,
            account=token_account,
            mint=mint,
            owner=owner,
        )
    )
    sig = await _send(client, payer, [init_acct_ix], [payer])
    print(f"[setup] token account {token_account}  (rent {acct_rent/1e9} SOL)")
    print(f"        tx {_explorer(sig)}")

    # 3. Mint a dust balance into the account.
    mint_to_ix = mint_to(
        MintToParams(
            program_id=TOKEN_PROGRAM_ID,
            mint=mint,
            dest=token_account,
            mint_authority=owner,
            amount=DUST_BASE_UNITS,
        )
    )
    sig = await _send(client, payer, [mint_to_ix], [payer])
    print(f"[setup] minted {DUST_BASE_UNITS} base units of dust")
    print(f"        tx {_explorer(sig)}")
    return mint, token_account


async def main() -> None:
    print("=" * 64)
    print("Devnet Dust Sweeper — LIVE on-chain proof (native burn/close path)")
    print("=" * 64)

    payer, created = load_or_create_keypair()
    pubkey = payer.pubkey()
    print(f"[wallet] {pubkey}")

    client = AsyncClient(RPC_ENDPOINT)
    try:
        if "devnet" not in RPC_ENDPOINT:
            print(f"[warn] RPC_ENDPOINT is not devnet ({RPC_ENDPOINT}) — aborting for safety.")
            return

        balance = (await client.get_balance(pubkey)).value / 1e9
        print(f"[wallet] balance: {balance} SOL\n")

        if balance < MIN_SOL_TO_RUN:
            print("-" * 64)
            print("⛽ WALLET NEEDS FUNDING before the on-chain demo can run.")
            print("-" * 64)
            print("Devnet airdrops via public RPC are rate-limited, so fund it manually:")
            print(f"  1. Open the faucet:  https://faucet.solana.com")
            print(f"  2. Paste this address:  {pubkey}")
            print(f"  3. Request ~1 devnet SOL (free), then re-run:  python devnet_demo.py")
            if created:
                print("\n[key] A new devnet keypair was generated and saved to .env")
                print("      (SOLANA_PRIVATE_KEY). It is a throwaway test key — never fund it")
                print("      with real/mainnet SOL.")
            return

        # ---- Setup: create something real to sweep ----------------------- #
        print("[phase] Creating a real dust token account to sweep...")
        mint, token_account = await create_dust_token(client, payer)

        sol_before = (await client.get_balance(pubkey)).value / 1e9
        print(f"\n[balance] SOL before sweep: {sol_before}")

        # ---- Sweep: the sweeper's own burn+close, LIVE ------------------- #
        print("\n[phase] Sweeping via native burn/close (build_burn_and_close_tx)...")
        blockhash = (await client.get_latest_blockhash()).value.blockhash
        batch = [{
            "mint": str(mint),
            "amount": DUST_BASE_UNITS,
            "token_account": str(token_account),
        }]
        burn_close_tx = build_burn_and_close_tx(batch, payer, recent_blockhash=blockhash)
        sig = await send_and_confirm_transaction(burn_close_tx, client, mock_mode=False)
        print(f"[sweep] burn+close signature: {sig}")
        print(f"        tx {_explorer(sig)}")

        # ---- Verify on-chain outcome ------------------------------------- #
        acct = (await client.get_account_info(token_account)).value
        sol_after = (await client.get_balance(pubkey)).value / 1e9

        print("\n" + "=" * 64)
        print("RESULT")
        print("=" * 64)
        print(f"token account closed : {acct is None}  ({token_account})")
        print(f"SOL before / after   : {sol_before} -> {sol_after}")
        print(f"net change           : {sol_after - sol_before:+.9f} SOL "
              f"(rent reclaimed minus the burn/close fee)")
        print("\n✅ Real devnet burn + close executed. Paste the tx links above into")
        print("   your README as proof the sweeper works on-chain.")
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
