# 🧹 Solana Terminal Dust Sweeper

An async Python pipeline that cleans up **dust** — tiny, near-worthless SPL token
balances — from a Solana wallet. It routes every balance down one of two paths,
reclaims the rent locked in each token account, and stays inside Solana's
transaction-size and rate-limit boundaries the whole way.

---

## ✅ Live Devnet Proof

This is not a simulation — the sweeper has been run end-to-end on **Solana
Devnet**. Running `python main.py` in live mode scanned a real wallet, discovered
its SPL token accounts on its own, and swept **two dust accounts in a single
atomic transaction** (2 `Burn` + 2 `CloseAccount` instructions), reclaiming the
rent. The wallet's SOL balance rose **0.489975 → 0.494049 SOL** (+0.00407 SOL, the
rent from two closed accounts) and the wallet was left with **0 token accounts**.

**On-chain sweep transaction (batched burn + close):**
[`4BRMYUds…acb3qXGcB`](https://explorer.solana.com/tx/4BRMYUdsPcqn5PxJP5BEVKxjnZBjkQtKRfF1N6FVAZfqD1ycjRhTfbgujr9gJ8ZpEeJcY581mg2gqBaacb3qXGcB?cluster=devnet)

Wallet: `JDbzW1ssZfzDH3igvAe24vKY3CzW3UgBrCg9mvfBWHxF`
([view on Explorer](https://explorer.solana.com/address/JDbzW1ssZfzDH3igvAe24vKY3CzW3UgBrCg9mvfBWHxF?cluster=devnet))

> Note: Jupiter is a mainnet-only service with no Devnet liquidity, so on Devnet
> the sweeper routes all dust through the native `Burn` + `CloseAccount`
> reclamation path. The Jupiter swap path (Path A) is exercised via `MOCK_MODE`.

---

## 1. Project Overview

The sweeper runs a **dual-path execution model**. Each dust token is tried
against the Jupiter aggregator first; anything un-swappable falls through to a
native on-chain teardown.

### Path A — Jupiter Aggregator Swap
For tokens that still have liquidity, the sweeper asks the
[Jupiter](https://jup.ag) Quote API for a route and swaps the balance into
wrapped SOL (WSOL). On a live run it then fires a standalone `CloseAccount`
instruction to reclaim the account's rent once the balance hits zero.

### Path B — Native Atomic Fallback Batching
Sub-penny **crumbs** — balances too small for any Jupiter route — bypass the
aggregator entirely. Instead of swapping, the sweeper issues a native
instruction chain per token:

1. **`Burn`** — drops the token balance to exactly `0`.
2. **`CloseAccount`** — purges the account and reclaims its rent.

These crumbs are **aggregated and packed** — up to **3 tokens per
transaction** — so a full batch executes **6 instructions (3 burns + 3 closes)
atomically in a single network frame**.

### 💰 Rent Reclamation
Every SPL token account holds **≈ 0.00204 SOL** (2,039,280 lamports) in rent to
stay alive on-chain. Closing an account returns that rent to the owner. Sweeping
dust therefore isn't just tidy — it **recovers real SOL** from every account it
closes, whether the token was swapped (Path A) or burned (Path B).

### Module Map
| File | Role |
| --- | --- |
| `main.py` | Config boot, RPC connectivity check, per-token loop, batch aggregation |
| `jupiter_client.py` | Async Jupiter Quote/Swap wrapper + `NoRoutesFoundError` signalling |
| `solana_utils.py` | Native `Burn` + `CloseAccount` transaction builders and broadcaster |

---

## 2. Local Initialization

Requires **Python 3.11+**.

```bash
# 1. Create an isolated virtual environment
python3 -m venv .venv

# 2. Activate it
source .venv/bin/activate        # Linux / macOS
# .venv\Scripts\activate         # Windows (PowerShell)

# 3. Install core dependencies
pip install -r requirements.txt
```

Dependencies pulled in: `solana`, `solders`, `fastapi`, `python-dotenv`,
`aiohttp`, `uvicorn`.

Then create your local environment file from the template:

```bash
cp .env.example .env
```

> `.env` and `.venv/` are already covered by `.gitignore` — your keys and
> virtualenv never get staged.

---

## 3. Configuration Matrix

All runtime configuration is loaded from `.env` via `python-dotenv`.

| Variable | Purpose | Example |
| --- | --- | --- |
| `RPC_ENDPOINT` | Solana JSON-RPC node the client connects to | `https://api.devnet.solana.com` |
| `SOLANA_PRIVATE_KEY` | Base58-encoded wallet secret key (the signer) | `4Nd7...` |
| `MOCK_MODE` | Toggles offline simulation vs. live on-chain execution | `True` / `False` |

### 🧪 `MOCK_MODE=True` — Offline Sanity Checks (default)
- Jupiter Quote/Swap calls are **intercepted** and return simulated JSON — no
  Mainnet liquidity or network round-trip required.
- Sub-penny crumbs deterministically trigger the `NoRoutesFoundError` fallback so
  the burn/close batch layer is exercised end-to-end.
- Transactions are compiled and signed for real, but **never broadcast** — a
  clearly-labelled `MOCK_SIG_...` signature is returned instead.
- If `SOLANA_PRIVATE_KEY` isn't a valid Base58 key, an **ephemeral placeholder
  keypair** is generated purely so instruction builders have a valid pubkey.

Use this mode to validate the full pipeline logic without spending any SOL.

### 🌐 `MOCK_MODE=False` — Live On-Chain Operations
- Jupiter calls go out over `aiohttp` to the real Quote/Swap endpoints.
- Swap transactions are deserialized, **signed locally**, and broadcast.
- Native burn/close batches are compiled with a **fresh blockhash** and
  transmitted to the configured RPC node.
- A **valid, funded** `SOLANA_PRIVATE_KEY` is **required** — an invalid key is a
  fatal error (the sweeper refuses to run unsigned).

---

## 4. Live Devnet Testing Blueprint

Follow these steps to move from mock simulation to a real on-chain run on
**Devnet** (never test against Mainnet).

### Step 1 — Provide a real Base58 test key
Set a **dedicated test-net** wallet's Base58 secret key. Prefer exporting it into
the environment over committing it anywhere:

```bash
export SOLANA_PRIVATE_KEY="<your_base58_devnet_secret_key>"
```

Or place it in `.env` (which is git-ignored). **Never reuse a Mainnet key that
holds real funds.**

### Step 2 — Point at Devnet and go live
In `.env`:

```ini
RPC_ENDPOINT=https://api.devnet.solana.com
MOCK_MODE=False
```

### Step 3 — Fund the wallet
Give the wallet some Devnet SOL to cover transaction fees:

```bash
# Using the Solana CLI
solana airdrop 2 <YOUR_WALLET_PUBKEY> --url https://api.devnet.solana.com
```

If the CLI faucet is rate-limited, use the web faucet at
<https://faucet.solana.com> instead. You'll also need one or more **dust SPL
token accounts** on this wallet for the sweeper to act on.

### Step 4 — Run the sweep
```bash
python main.py
```

Watch the terminal log for:
- `[rpc] ✓ connected` — node health check passed.
- `[swap] broadcast swap ...` — Path A swaps going out.
- `[batch N] Packing ... into a single transaction frame` — Path B crumbs.
- `[batch N] ✓ burned & closed N accounts` — rent reclaimed.

### Step 5 — Verify rent collection
Confirm the closed accounts are gone and the reclaimed SOL landed:

```bash
# Token accounts should no longer list the swept mints
spl-token accounts --url https://api.devnet.solana.com

# Wallet SOL balance should rise by ~0.00204 SOL per closed account
solana balance <YOUR_WALLET_PUBKEY> --url https://api.devnet.solana.com
```

You can also paste any returned transaction signature into
<https://explorer.solana.com/?cluster=devnet> to inspect the burn/close
instructions.

---

## 5. Operational Guardrails

These safety boundaries are **hardcoded** and enforced in code, not left to
configuration:

### 📦 MTU Batch Cap — 3 tokens / transaction
Solana packets are capped at **1232 bytes**. To stay under it, native
burn/close batches are limited to **`MAX_TOKENS_PER_TX = 3`** tokens (6
instructions) per transaction. `build_burn_and_close_tx()` raises a `ValueError`
if a batch exceeds this cap — a hard stop, not a silent truncation. *(Reference:
a full 3-token frame serializes to ~426 bytes, well within budget.)*

### ⏱️ RPC Anti-Throttling Delay — 1 second
Public RPC nodes rate-limit aggressively (HTTP 429). The pipeline enforces an
intentional **`await asyncio.sleep(1)`** (`RPC_ITER_DELAY_SECONDS`):
- between each token in the swap loop, **and**
- between each burn/close batch transmission.

Both delays live inside `finally` blocks, so the throttle shield holds even when
a token or batch bails early on an error.

### 🔒 Key Safety
- `SOLANA_PRIVATE_KEY` is loaded **only** via `os.getenv` — never hardcoded.
- It is **never logged**: stdout only ever shows a masked preview
  (`set (len=64, ****1111)`).
- `.env` is git-ignored to keep secrets out of version control.

### 🛟 Fault Isolation
Every token (Path A/B) and every batch frame is wrapped in its own
try/except. A single failed swap, un-routable crumb, or rejected batch is logged
and skipped — it never aborts the rest of the sweep.

---

> **Development default:** the project ships with `MOCK_MODE=True` and a Devnet
> endpoint. Verify a clean mock run before ever setting `MOCK_MODE=False`.
