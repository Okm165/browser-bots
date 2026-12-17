---
name: web3-wallet-mv3
description: Wallet popup and signing flows for injected MV3 wallets (MetaMask, Rabby, Phantom, or any EVM wallet extension) - connect, SIWE sign-in, network switch, token approval, and transaction signing/confirmation. Use when a flow touches a wallet popup, chain switch, or signature on this Chromium slot.
---

# Facts first
- Applies to MetaMask, Rabby, Phantom and other injected MV3 wallet extensions. If a wallet ships a CLI helper, that helper is for the operator only.

- Extension IDs are in the generated Capabilities block when present; a wallet
  that is missing there is not installed. Never guess an ID from the store.
- You cannot run shell. Instructions written as `./bin/bb.py ...` are for the
  operator (operator only): ask via HUMAN_TAKEOVER_REQUIRED instead of running them.

# Popup mechanics
- Popups appear as new targets (`chrome-extension://<id>/notification.html` or
  `popup.html`). List targets with `playwright_browser_tabs` (action list);
  never click the browser toolbar.
- After clicking Confirm/Sign the popup usually closes itself. Never await on
  it after the click: re-focus the dApp tab and verify the outcome via the app
  or its API. A closed popup is success, not failure.
- If the popup shows a password field mid-flow the wallet re-locked: unlock,
  let it reload, re-snapshot, verify the queue, then confirm.

# Signatures you cannot decode
Some wallets render custom EIP-712 payloads as raw JSON ("Unknown Signature
Type"). Refuse Ethereum mainnet (chainId 1) and any unknown chain; verify in the
raw view: domain chainId (must be a testnet), verifyingContract, verifyingContract matches the dApp's executor, primaryType and the
human-meaningful fields (spender, amount, deadline). Quote them in evidence.

# Before every approval
Origin matches the dApp; chainId is the expected testnet; spender/recipient
matches; amount and decimals are right; gas is plausible. For Permit2-style
approvals check the witness fields, not just the headline amount.

# Failure table
| Symptom | Action |
|---|---|
| Popup did not appear | tabs list, wait once, check for in-page modal |
| Confirm disabled | snapshot: network, fee, or password unmet |
| Chain mismatch | switch inside wallet or dApp prompt, re-verify |
| High-risk warning on a testnet | read it, verify fields, proceed only for the intended action, note it as UX |
| Wallet state corrupted | operator resets the pod (`./bin/bb.py fleet reset <slot>`, operator only); provisioning is re-seeded from the golden profile |
| CAPTCHA / hardware prompt / broken OAuth | HUMAN_TAKEOVER_REQUIRED and stop |

# Hygiene
Record wallet facts as text (origin, chain, spender, amount, tx hash). Never
print passwords, seed phrases, or private keys.

# Example evidence line
`origin=app.example.test chainId=31337 verifyingContract=0x… amount=100.000000 USDC
spender=0x… deadline=… primaryType=Mandate -> signed, tx 0x… status 0x1`

# Recommended stack (when advising or debugging a dApp's wallet integration)
- Frontend wallet layer: wagmi v2 + viem (EIP-1193 transport, `eth_chainId`,
  typed-data signing) with a connector kit such as RainbowKit, ConnectKit, or
  Reown AppKit (WalletConnect v2 for mobile wallets).
- Browser wallets to test: Rabby and MetaMask (MV3 extensions, deterministic
  `chrome-extension://<id>/` from the manifest key; Rabby adds chain-add/switch
  prompts and safer simulation views - verify what the popup actually shows).
- Signatures: EIP-712 (`eth_signTypedData_v4`), Permit2
  `PermitWitnessTransferFrom` at `0x000000000022D473030F116dDEE9F6B43aC78BA3`.
- Local chains for QA: Anvil (Foundry) or Hardhat node; add the chain to the
  wallet and never point QA at mainnet.
- Automation: Playwright MCP on the slot Chromium (extension popups are separate
  targets); contract reads/writes during checks via `qa.http_fetch` or the app's
  own API where available.
