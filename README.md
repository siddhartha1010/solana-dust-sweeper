# 🧹 Solana Terminal Dust Sweeper

A command-line tool that reclaims SOL locked in **dust** — the tiny, worthless
leftover token balances that pile up in a Solana wallet from airdrops, failed
swaps, and abandoned tokens.

## What it does & why

Every SPL token account locks **~0.00204 SOL** as a rent deposit just to exist
on-chain. A busy wallet ends up with that SOL stranded across dozens of forgotten
dust accounts. The sweeper scans a wallet and clears each dust token down one of
two paths — returning the locked SOL either way:

- **Still tradeable?** → swaps it to SOL via the **Jupiter aggregator API**, then closes the emptied account.
- **Worthless / no market?** → **burns** the balance to zero and **closes** the account natively.

Un-swappable crumbs are **batched up to 3 per transaction** (3 burns + 3 closes)
to stay under Solana's 1232-byte limit. Sweeping 20 junk accounts reclaims
roughly **20 × 0.00204 ≈ 0.04 SOL** in a handful of transactions.

## ✅ Live Devnet Proof

Not a simulation — run end-to-end on **Solana Devnet**. `python main.py` scanned a
real wallet, found its token accounts, and swept **2 dust accounts in one atomic
transaction** (2 `Burn` + 2 `CloseAccount`). The wallet's balance rose
**0.489975 → 0.494049 SOL** (+0.00407, the reclaimed rent) and was left with **0
token accounts**.

**On-chain transaction:**
[`4BRMYUds…acb3qXGcB`](https://explorer.solana.com/tx/4BRMYUdsPcqn5PxJP5BEVKxjnZBjkQtKRfF1N6FVAZfqD1ycjRhTfbgujr9gJ8ZpEeJcY581mg2gqBaacb3qXGcB?cluster=devnet)
· wallet [`JDbzW1ss…`](https://explorer.solana.com/address/JDbzW1ssZfzDH3igvAe24vKY3CzW3UgBrCg9mvfBWHxF?cluster=devnet)

> Jupiter has no Devnet liquidity, so on Devnet all dust routes through the native
> burn/close path; the Jupiter swap path is exercised via `MOCK_MODE`.

## How to run

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # then set your values
python main.py
```

Configure via `.env`:

| Variable | Purpose |
| --- | --- |
| `RPC_ENDPOINT` | Solana RPC node (default: Devnet) |
| `MOCK_MODE` | `True` = offline simulation (safe default); `False` = live on-chain |
| `SOLANA_PRIVATE_KEY` | Base58 devnet wallet key (only needed when `MOCK_MODE=False`) |

Leave `MOCK_MODE=True` to see the full pipeline run offline with no wallet. Set it
to `False` with a funded **devnet** key to sweep for real. **Never use a mainnet
key with real funds** — `Burn` is irreversible.

## Layout

| File | Role |
| --- | --- |
| `main.py` | Wallet scan, per-token routing, batch aggregation, run loop |
| `jupiter_client.py` | Jupiter Quote/Swap API wrapper |
| `solana_utils.py` | Native `Burn` + `CloseAccount` builders, account scanner, broadcaster |

Built with Python + `solders`/`solana-py` for the Solana Workshop 101 Mini-Hack.
