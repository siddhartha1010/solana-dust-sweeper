# Solana Terminal Dust Sweeper Specification

## 🚀 Environment Stack
- Runtime: Python 3.11+ using core asynchronous patterns (`asyncio`, `aiohttp`)
- Core SDKs: `solana`, `solders` (Versioned Transactions), `fastapi`, `python-dotenv`

## 🔒 Crucial Security Safeguards
- **Zero Key Leakage:** Private keys must never be hardcoded, logged to stdout, or exposed in error streams. Load them strictly through `os.getenv("SOLANA_PRIVATE_KEY")`.
- **Git Compliance:** Verify that `.env` is fully listed inside the `.gitignore` asset file before running any git staging or automated commits.

## ⚙️ Network & Execution Rules
- **Network Default:** Target Solana Devnet for development testing. Mainnet operations are strictly reserved for production demos.
- **Mocking Strategy:** Maintain a `MOCK_MODE=True` config setting. When active, intercept requests to Jupiter's Quote/Swap endpoints and return simulated JSON structures. This allows seamless pipeline testing on Devnet without requiring live Mainnet liquidity.

## 🛠️ On-Chain Handling Logic
- **Sub-Penny Dust Edge Case:** When processing a token loop, catch any routing errors from Jupiter. If a balance is un-swappable, bypass Jupiter entirely and issue a native instruction chain containing:
  1. A Token Program `Burn` instruction (to drop the balance to exactly 0).
  2. A `CloseAccount` instruction (to purge the account state and reclaim the 0.00204 SOL rent).
- **MTU Packing Boundaries:** Restrict batched token actions to a maximum of 3 tokens per transaction array to guarantee compliance with the 1232-byte protocol limit.
- **RPC Anti-Throttling:** Enforce an intentional `await asyncio.sleep(1)` inside iteration loops to shield the pipeline from triggering 429 rate-limiting blocks.