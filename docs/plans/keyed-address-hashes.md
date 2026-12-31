# Plan: keyed hashes for addresses and device profiles

Status: proposed, nothing built. Written 2026-12-31 after the security review of that day.

## The problem

`singulr/services/hashing.py` stores an IP address as `0x` plus the SHA-256 of the address, with no key (`hash_ip`, line 47). There are only 2^32 IPv4 addresses, so anyone who holds a copy of the database, a backup or a dump can try them all. The review's probe recovered one address at once and estimated every IPv4 address in about 1.4 hours on one core. The device profile hash (`hash_device_profile`, line 70) has the same weakness: it is made from seven values with few common combinations (screen size, pixel ratio, color depth, time zone, platform, touch points).

The terms and the privacy text call the address hash a "one-way hash" (`singulr/main.py:281`, `static/terms.html:30`, `docs/TERMS.md`). For an input this small that is not true in practice.

## What changes and what does not

| Hash | Change | Why |
|---|---|---|
| `hash_ip`, `legacy_ip_hash` | keyed | small input, personal data |
| `hash_device_profile` | keyed | small input |
| `hash_fingerprint` | unchanged | it goes on the shared registry, so every deployment must compute the same value; the FingerprintJS id is long and random |
| `hash_device_token` | unchanged | the token is a random UUID |

One related defect is handled outside this plan, in the registry change of the same day: a ban of an account that never verified uses the hash of the Telegram account id as its fingerprint (`services/bans.py:396`, `:439`), and that hash could be written to the public registry.

## The design

**The new value is a keyed hash of the old value.** `keyed(h) = "0x" + HMAC-SHA256(key, bytes of h)`, where `h` is the SHA-256 the code computes today. So `hash_ip(ip) = keyed(sha256(identity of ip))`.

This choice removes the hardest part of the change. The raw addresses are not stored, so a scheme that keys the raw input could never convert old rows, and bans never expire. Because the new value is computed from the old one, every stored value can be converted in place, once, and no period of matching two hashes is needed. Comparisons between two stored rows (`matching.py:290`, `bans.py:463`, `identity.py:185-245`, `watcher.py:94-99`) keep working, because both sides are converted by the same function.

**The key.** A new setting `ADDRESS_HASH_KEY`: 32 random bytes as 64 hex characters, in `.env` on the host, never in the repository. It is not the bot token and not the wallet key, and nothing else uses it.

**The conversion.** A step in `init_db`, before the app serves, like the existing backfills (`db.py:35-40`). In one transaction it:
1. reads the distinct values of each column below and replaces each with `keyed(value)`;
2. rewrites the `ip_hash` and `device_profile_hash` keys inside `waiting_people.retry_evidence` (JSON), because those values are copied into bans later;
3. writes one row to a new table `hash_scheme` holding the scheme number and a check value, `HMAC(key, "singulr-key-check")`.

Columns: `profiles.ip_hash`, `profiles.device_profile_hash`, `bans.ip_hash`, `bans.device_profile_hash`, `ip_sessions.ip_hash`, `ip_sessions.device_profile_hash`.

A keyed value and an unkeyed value look alike (both are `0x` and 64 hex characters), so the conversion must never run twice. The `hash_scheme` row is what prevents that: it is written in the same transaction, and a start that finds the row skips the conversion.

**Start-up rules.**
- No key and no `hash_scheme` row: the app runs as today, and the start-up checks report a problem ("address hashes can be reversed"), so `/health` says degraded. This keeps tests and a fresh development copy working.
- Key set and no row: convert, then serve.
- Row present and the key is missing or its check value differs: the app refuses to start and the log names the setting, never the value. A wrong key would silently stop every address match, which is worse than a failed start.

## What it protects against, and what it does not

It protects a copy of the database that leaves the server without the key: a backup, a dump, a database read through a bug. It does not protect against someone who reads both the database and `.env` on the host. Backups made before the conversion still hold the unkeyed hashes, so they have to be deleted or kept as secret as the key.

## Steps

1. **Specification first.** `tests/e2e/EXPECTATIONS.md`: a bullet for the three start-up rules and for what the hash now is. Terms and privacy text (`singulr/main.py:278-288`, `static/terms.html:26-44`, `docs/TERMS.md`): replace "one-way hash" with a sentence that says the hash is keyed with a secret held on the server.
2. **Slice 1, the functions.** `config.py` (the setting), `hashing.py` (`keyed`, used by the three functions when a key is set), `startup_checks.py` (the degraded-health problem), `.env.example`, tests. Gate: `tests/test_hashing.py` and the files that call `hash_ip` pass with and without a key.
3. **Slice 2, the conversion.** `models.py` (`hash_scheme`), `db.py` (the step and the refusal to start), tests on SQLite that convert a filled database and check that every rule that matched before still matches (R3, R3b, R5, R5b, linked accounts, the watcher), that a second start changes nothing, and that a wrong key stops the start. Gate: those tests, then the whole suite.
4. **Postgres check.** The conversion against a Postgres 16 container with rows in every column, because the live database is Postgres and the unit tests run on SQLite. The browser suite on Postgres in CI then covers the start-up path.
5. **Cold review**, with a second review of the integrated result, because the change rewrites stored evidence.
6. **Deploy, by the owner's order.** Back up the live database; generate the key on the host and put it in `.env`; deploy; read the log line that reports how many values were converted; run the smoke check. Then delete the older backups or lock them away.

## Risks

- **Rollback.** After the conversion the old image no longer matches addresses. Going back means restoring the backup from step 6, which loses what happened since. The deploy should therefore be watched before the backup is deleted.
- **Losing the key.** Without the key no new address can be matched against stored ones. The key needs the same care as the bot token: one copy on the host and one in the owner's password manager.
- **Two programs on one database.** Every program that writes these columns needs the same key. Today that is one container.
- **Tests that pin values.** 43 test files mention these hashes; most call the functions and need no change. `tests/test_hashing.py` pins the format and gets the new cases.
- **Not covered:** changing the key later. A new key cannot be applied without the raw inputs unless the old key is still known; the plan does not build that.

## Size

Two builder slices, about one working session including the reviews. The deploy step needs the owner, because the key is created on the live host.
