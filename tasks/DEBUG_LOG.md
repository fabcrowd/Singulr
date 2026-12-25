# Deep-debugging loop: fix log

Owner's goal (2026-12-25): "run deep debugging skills in loops for 10 hours or until i say stop. be thorough. log all fixes categorically, and dont try to refix something you already fixed unless proven via hyptohesis it needs fixing. work your hardest with swarm subagents".

Started 2026-12-25 12:39 (local). Planned end 22:39. Branch `debug-loop`, base `2b558f7`.

## How a round works

1. Hunters read one area through one lens and report only findings with a concrete trigger (inputs, order, state) and the code path.
2. Verifiers, who did not write the finding, try to refute each one.
3. A surviving finding is a hypothesis. A builder first writes a test that fails because of the bug. If no such test can be made to fail, the finding moves to "Refuted" and nothing is changed.
4. The fix is the smallest change that makes that test pass. `scripts\verify.ps1` must pass. A rule change is written into `tests/e2e/EXPECTATIONS.md` before the engine changes.
5. A cold review reads the round's diff before the pull request is merged.

## Rule against fixing twice

Before reporting or fixing, read the three lists below ("Fixed in this loop", "Refuted", "Known limits"). An item in any of them is closed. It may be reopened only with a new hypothesis: a concrete trigger that the existing fix or test does not cover, proven by a test that fails on the current code. A reopened item keeps its id and gets a "reopened" line that states the new hypothesis.

Earlier work (pull requests 1 to 5) is recorded in `tasks/todo.md`, `docs/BALANCE.md` and the test names under `tests/`. The same rule applies to it.

## Fixed in this loop

Categories: A data integrity and persistence; B concurrency and ordering; C security, spoofing and tenant isolation; D Telegram failure handling; E detection rules; F admin experience; G joiner page and client contract; H upgrade, retention and time; I tests and tools; J documents.

| Id | Round | Cat. | Defect | Trigger | Fix (commit) | Test |
|---|---|---|---|---|---|---|

## Refuted (do not raise again without a new trigger)

| Id | Round | Claim | Why it does not hold |
|---|---|---|---|

## Known limits (accepted by decision; not defects)

- A banned person on a new device and a new network is not recognized (rung E5), nor a scripted client with invented telemetry (E11).
- Rate limits and alert queues are in memory: one app process per deployment.
- A flood wait from Telegram can delay one chat's alerts by up to five minutes per message.
- A retry after a network timeout can deliver an alert twice; the buttons answer "already done".
- After a group upgrade a chat id set in the environment must be changed by hand; old alert cards work until the next restart; on-chain records keep the old chat id.
- The chat-move code uses two private hooks of python-telegram-bot (dependency held below version 23).
- A join request is lost if the process is killed or the database is down while its decision is carried out; a database error while a join request arrives still drops it. The person can ask again.
- Typing patterns: a sample between an account's first and newest attempt is not kept; 50 accounts with two patterns each can push an original out of the 100-pattern window; a replay cut to under 40 events gets the stricter 0.998 bar.
- The ban offered again on a card after a failed ban write records the account only.
- Identical machines on one address can be held for 30 days (rule R5b); 1 to 2.5 percent false typing-link holds at the Strict preset.
- Submit is about 3 ms slower than before the tuning (durability kept).

## Rounds

| Round | Lens | Raised | Survived verification | Fixed | Refuted | Pull request |
|---|---|---|---|---|---|---|
