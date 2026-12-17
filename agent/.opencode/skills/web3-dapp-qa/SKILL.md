---
name: web3-dapp-qa
description: QA of browser Web3 dApps - wallet connection state, network and chain checks, token approvals, transaction lifecycle and receipt verification, and mismatches between UI balances/quotes and on-chain or RPC truth. Use when testing a dApp, DeFi UI, mint/swap/stake/bridge flow, or any UI that reads from or writes to a chain.
---

# Chain hygiene
- Testnets only. Refuse Ethereum mainnet (chainId 1) and Solana mainnet; if the wallet or dApp is on an unknown chain, stop and report.
- Read chainId from the wallet popup/network indicator and from `eth_chainId`; they must agree.
- Wallet popup mechanics and raw EIP-712 verification: load `web3-wallet-mv3`.

# What to verify
- Connect/disconnect and account/network switching; wrong-network prompts and recovery.
- Amounts, decimals, gas/fee estimates, and spender/recipient before and after approval.
- Transaction lifecycle: request -> wallet confirm -> pending -> receipt status (0x1 vs revert) -> UI reflects the result. Capture the tx hash for every transaction.
- Reconciliation: compare UI numbers (balance, position, quote, fee) against the chain/RPC fact; disagreement is a finding with both values quoted.

# Failure modes worth probing
User rejection in the wallet, insufficient balance, expired quote/stale preview, nonce/activity cache mismatch after a chain reset, RPC errors/timeouts, double-submit.

# Output contract
Per flow: steps (network, route), tx hashes + status, expected vs observed from both UI and chain, artifact paths. Unreachable chains/endpoints listed as blocked with the exact call.

# Example finding
`Approval amount | wallet prompt shows 100 USDC, dApp table shows 100.000000, token
decimals=6, spender matches router | /swap, testnet chainId 31337 | open prompt,
compare fields | medium` with both values quoted and the tx hash (or "not sent").
