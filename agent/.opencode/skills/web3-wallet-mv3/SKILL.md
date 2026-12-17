---
name: Web3 Wallet MV3 Playbook
description: Use when a Web3 dApp flow involves connecting a wallet, SIWE sign-in, switching networks, token approvals, or signing/confirming transactions in MetaMask, Rabby, or Phantom on the assigned Chromium slot.
---

# MV3 Web3 Wallet Playbook

Load this skill before touching any wallet connect / SIWE / approval / signing
flow. The slot Chromium runs unpacked, version-pinned MV3 extensions from
`/extensions/<wallet>` with deterministic `chrome-extension://<id>/` origins.

## 1. Discover wallet popups

- Start from the live tab list (`playwright_browser_tabs` with `action: "list"`);
  a wallet notification/approval tab may already be open from the dApp or a
  previous step before you click anything.
- Never click the Chromium toolbar puzzle/pin icon.
- After clicking "Connect Wallet" / "Sign" in the dApp, list tabs with
  `playwright_browser_tabs` (action `list`) and switch to the new target whose
  URL starts with `chrome-extension://<id>/notification.html` or `popup.html`.
- If no popup target appears, re-snapshot the dApp for an in-page wallet modal
  or approval step; wait briefly once, then check tabs again.

## 2. Direct extension pages

- To unlock or inspect the wallet directly, open a tab to
  `chrome-extension://<id>/home.html` (or `/popup.html` for simple approvals).
- Extension IDs are deterministic from the pinned manifest `key`; run
  `./bin/bb.py extensions verify` from the repo root or read the lock file to obtain
  the expected ID. Never guess an ID from the store.
- Unlock with the disposable testnet password from the golden profile only.
  Never print passwords, seed phrases, or private keys.

## 3. Network and chain verification

- Before approving, read the wallet's network indicator and verify the chain:
  - EVM: `chainId` must be a local Anvil/Hardhat/Surfpool chain or the
    designated public testnet. Reject Ethereum Mainnet (`chainId` 1) and any
    unknown chain immediately.
  - Phantom / multi-chain: check whether the popup shows an EVM request
    (`0x...`, gas in ETH) or a Solana request (lamports, program
    instructions). Cross-check the expected chain and amount before signing.
- For a chain mismatch, switch networks inside the wallet UI (or the dApp's
  network prompt) and re-verify; do not approve on the wrong network.

## 4. Approval checklist (before every Confirm)

1. Origin/domain shown in the popup matches the dApp under test.
2. Network/chainId matches the expected testnet or local chain.
3. Spender / recipient address matches the expected contract or account.
4. Amount, decimals, and token symbol are correct (watch for garbled token
   decimals in the dApp display vs wallet display).
5. Gas/fee is plausible and the transaction is testnet-only.

## 5. MetaMask re-lock recovery

MetaMask v13+ can re-lock itself inside `notification.html` mid-flow. If the
snapshot shows a password field instead of the approval, unlock with the
disposable password, wait for the popup to reload, re-snapshot, and verify the
pending confirmation queue before clicking Confirm.

## 6. Failure handling

| Symptom | Action |
|---|---|
| Popup did not appear | `playwright_browser_tabs` list, wait once, re-snapshot dApp modal |
| Confirm button disabled | Snapshot popup for unmet requirement (network, fee, password) |
| Chain mismatch | Switch network in wallet or dApp prompt, re-verify chainId |
| Wrong EVM vs Solana payload | Stop; report payload mismatch; do not sign |
| Mainnet network shown | Refuse; switch to testnet or escalate to operator |
| CAPTCHA / hardware prompt / broken OAuth | Emit `HUMAN_TAKEOVER_REQUIRED` and stop |
| Wallet state corrupted after a failed flow | Run `./bin/bb.py fleet reset <slot>` from the repo root |

## 7. Post-test hygiene

- Summarize wallet observations as text (origin, chain, spender, amount, tx
  hash/status) and discard stale screenshots.
- For a clean slate between test cases, reset the slot pod from the repo root
  with `./bin/bb.py fleet reset <slot>` (never hand-edit extension IndexedDB state).
