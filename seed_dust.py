"""seed_dust.py — create dust in the wallet WITHOUT sweeping it.

A testing helper: mints a few throwaway dust token accounts into the configured
wallet so you can then watch `main.py` scan the wallet, discover them, and sweep
them. This is the "before" half of an observable end-to-end devnet test:

    python seed_dust.py               # create 3 dust accounts (default)
    python seed_dust.py 5             # create 5
    MOCK_MODE=False python main.py    # scan + sweep them, watch SOL come back

Unlike devnet_demo.py (which creates AND sweeps in one shot), this only creates,
leaving the dust in place for the real sweeper to find.
"""

import asyncio
import os
import sys

from dotenv import load_dotenv
from solana.rpc.async_api import AsyncClient
from solana.rpc.commitment import Confirmed
from solders.keypair import Keypair

from devnet_demo import ENV_PATH, create_dust_token, load_or_create_keypair

load_dotenv(ENV_PATH)

RPC_ENDPOINT = os.getenv("RPC_ENDPOINT", "https://api.devnet.solana.com")
MIN_SOL_TO_RUN = 0.02


async def main() -> None:
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 3

    print("=" * 60)
    print(f"Seeding {count} dust token account(s) into the wallet (no sweep)")
    print("=" * 60)

    payer, created = load_or_create_keypair()
    print(f"[wallet] {payer.pubkey()}")

    client = AsyncClient(RPC_ENDPOINT)
    try:
        balance = (await client.get_balance(payer.pubkey(), commitment=Confirmed)).value / 1e9
        print(f"[wallet] balance: {balance} SOL\n")
        if balance < MIN_SOL_TO_RUN:
            print("⛽ Wallet needs devnet SOL first. Fund it at https://faucet.solana.com")
            print(f"   address: {payer.pubkey()}")
            return

        for i in range(count):
            print(f"--- seeding dust #{i + 1}/{count} ---")
            await create_dust_token(client, payer)
            print()

        print(f"✅ Seeded {count} dust account(s). Now run:  MOCK_MODE=False python main.py")
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
