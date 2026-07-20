# Mobile-first evasion implementation

- [x] Preserve and match mobile + desktop profiles per identity
- [x] Add mobile input-timing capture and fingerprint confidence
- [x] Add conservative account-newness/profile-photo signals
- [x] Add combined, explainable evasion scoring
- [x] Retain identity snapshots after account deletion
- [x] Log username/display-name changes
- [x] Run targeted tests and full verification gate

## Review

Implemented dual-device matching, virtual-keyboard timing fallback, confidence-aware
fingerprint handling, sparse-account corroboration, combined 0–100 evasion evidence,
durable name/message attribution, and one-shot identity-change log alerts.

Account age was intentionally not inferred from Telegram user-id magnitude: it is not a
reliable Bot API signal and would add false positives. Missing username/photo remain
weak corroborators only and cannot independently block or hold a user.

Verification: `scripts/verify.ps1` passes (418 Python tests, Ruff, Hardhat compile,
6 contract tests). Restarted the local server and confirmed `/health` reports DB OK.
