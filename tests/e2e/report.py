"""The result rows: which must exist, and how they are printed.

`python tests/e2e/report.py results.jsonl [more.jsonl ...]` prints the table and exits 1
when a row failed, is missing or was skipped. Standard library only.
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

CACHE = Path(__file__).resolve().parents[2] / "cache" / "e2e"

# The harness's bot token, and a verification link's token that is not "[redacted]".
BOT_TOKEN_SHAPE = re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}")
LINK_TOKEN = re.compile(r"token=(?!\[redacted\])[A-Za-z0-9_\-%.]+")

# (suite, test function) -> number of rows. A row that vanishes fails the run.
EXPECTED: dict[tuple[str, str], int] = {
    ("journeys", "test_join_request_to_member"): 10,
    ("journeys", "test_hold_then_approve"): 10,
    ("journeys", "test_hold_then_deny_and_ban"): 5,
    ("journeys", "test_admit_failed_then_retry"): 10,
    ("journeys", "test_nothing_is_collected_before_consent"): 1,
    ("journeys", "test_expired_link"): 5,
    ("journeys", "test_reused_link"): 5,
    ("journeys", "test_app_restart_while_a_request_waits"): 2,
    ("journeys", "test_join_request_while_the_app_is_down"): 2,
    ("install", "test_missing_right_is_reported"): 3,
    ("install", "test_public_chat_warning"): 3,
    ("install", "test_right_turned_off_later_is_reported"): 1,
    ("telegram_actions", "test_ban_made_in_telegram_forever"): 1,
    ("telegram_actions", "test_temporary_ban_made_in_telegram_is_not_recorded"): 1,
    ("telegram_actions", "test_unban_made_in_telegram"): 2,
    ("telegram_actions", "test_join_requests_older_than_five_minutes"): 1,
    ("telegram_actions", "test_button_pressed_while_the_app_was_down"): 2,
    ("telegram_actions", "test_second_press_says_already_done"): 2,
    ("telegram_actions", "test_no_alerts_chat_alerts_go_to_the_installer"): 1,
    ("telegram_actions", "test_other_community_removes_the_bot_while_a_check_is_pending"): 2,
    ("ladder", "test_e0_banned_account_asks_again"): 1,
    ("ladder", "test_e1_same_browser"): 1,
    ("ladder", "test_e2_storage_cleared_same_network"): 1,
    ("ladder", "test_e3_storage_cleared_other_network"): 6,
    ("ladder", "test_e4_another_browser_same_network"): 6,
    ("ladder", "test_e12_fingerprint_script_blocked"): 6,
    ("ladder", "test_ipv6_network_of_a_ban"): 6,
    ("ladder", "test_remembered_browser_of_a_banned_account"): 6,
    ("legitimate", "test_reload_with_the_script_blocked"): 3,
    ("attacks", "test_r9c_submit_within_3_seconds"): 3,
    ("attacks", "test_e13_replayed_typing_sample"): 18,
    ("attacks", "test_impossible_timings_are_refused"): 3,
    ("ladder", "test_e5_another_device_and_network"): 1,
    ("ladder", "test_e6_low_fingerprint_confidence"): 1,
    ("ladder", "test_e7_claims_another_device_type"): 1,
    ("ladder", "test_e8_empty_telemetry_is_refused"): 1,
    ("ladder", "test_e9_second_account_in_a_members_browser"): 3,
    ("ladder", "test_e10_banned_in_telegram_itself"): 1,
    ("ladder", "test_e11_scripted_client_is_out_of_reach"): 1,
    ("ladder", "test_fallback_id_and_ip_of_a_ban_holds"): 1,
    ("ladder", "test_ban_lists_accounts_sharing_the_device"): 1,
    ("legitimate", "test_l2_two_people_one_home"): 1,
    ("legitimate", "test_l3_fifteen_phones_behind_one_carrier_ip"): 1,
    ("legitimate", "test_l4_same_phone_model_as_a_member"): 2,
    ("legitimate", "test_l5_same_phone_model_as_a_banned_person"): 2,
    ("legitimate", "test_banning_one_phone_does_not_ban_its_twin"): 1,
    ("legitimate", "test_l6_no_username_no_photo"): 1,
    ("legitimate", "test_l7_slow_and_fast_typists"): 2,
    ("legitimate", "test_l8_ad_blocker"): 2,
    ("legitimate", "test_l9_word_per_event_keyboard"): 2,
    ("legitimate", "test_l10_fourth_and_sixth_link_in_a_day"): 1,
    ("legitimate", "test_l11_two_chats_one_day"): 1,
    ("legitimate", "test_l12_names_containing_role_words"): 1,
    ("legitimate", "test_l13_same_ip_as_a_banned_person"): 1,
    ("legitimate", "test_l14_one_language_desktop"): 2,
    ("legitimate", "test_l15_burst_of_sixty"): 1,
    ("attacks", "test_deny_tells_how_to_appeal"): 2,
    ("attacks", "test_x1_used_link_says_it_was_used"): 1,
    ("attacks", "test_x2_submit_without_precheck"): 1,
    ("attacks", "test_x3_forged_challenge_proof"): 1,
    ("attacks", "test_x4_forged_forwarded_for_from_untrusted_peer"): 1,
    ("attacks", "test_x5_flood_past_the_rate_limit"): 1,
    ("attacks", "test_x6_oversize_requests"): 1,
    ("attacks", "test_x7_headless_browser"): 1,
    ("attacks", "test_x8_scripted_typing"): 2,
    ("attacks", "test_x9_pasted_sentence"): 1,
    ("attacks", "test_x10_visitor_id_swapped"): 2,
    ("attacks", "test_x11_banned_device_opens_another_users_link"): 1,
    ("attacks", "test_x12_non_admin_presses_admin_buttons"): 1,
    ("attacks", "test_x14_admin_api_without_the_key"): 1,
    ("attacks", "test_x17_stranger_sends_start"): 1,
    ("attacks", "test_x18_hostile_titles_and_names"): 2,
    ("attacks", "test_x19_bot_loses_a_right_mid_flow"): 2,
    ("attacks", "test_x19_lost_ban_right_does_not_stop_admissions"): 1,
    ("install", "test_one_chat_install"): 2,
    ("install", "test_optional_chats_attached_afterwards"): 2,
    ("install", "test_security_on_demand"): 2,
    ("install", "test_group_upgraded_during_install"): 3,
    ("install", "test_one_admin_protects_two_groups"): 1,
    ("install", "test_card_sent_before_the_upgrade_still_admits"): 1,
    ("install", "test_missed_migrate_message"): 1,
    ("waiting", "test_link_not_sent_then_let_in"): 1,
    ("waiting", "test_link_not_sent_then_declined_can_ask_again"): 1,
    ("waiting", "test_request_made_while_the_app_was_down_is_listed"): 1,
    ("waiting", "test_one_decision_settles_every_appeal_card"): 1,
    ("waiting", "test_appeal_card_older_than_the_ban_is_out_of_date"): 1,
    ("waiting", "test_start_and_verify_answer_only_in_private"): 2,
    ("waiting", "test_r11_social_blocklist_denies"): 1,
    ("attacks", "test_x19b_bot_removed_mid_flow"): 2,
    ("appeals", "test_innocent_person_appeals_and_can_join_again"): 2,
    ("appeals", "test_second_appeal_inside_the_week_is_refused_politely"): 2,
    ("appeals", "test_another_communitys_admin_cannot_decide_an_appeal"): 1,
    ("appeals", "test_held_person_let_in_through_telegram_leaves_held"): 1,
    ("appeals", "test_non_admin_mention_in_the_group_gets_no_reply"): 1,
    ("telegram_actions", "test_held_person_whose_request_is_gone_leaves_held"): 1,
    ("telegram_actions", "test_held_person_gone_in_telegram_leaves_held"): 2,
    ("communities", "test_ban_in_one_community_changes_nothing_in_the_other"): 1,
    ("attacks", "test_x19_right_lost_before_admin_approves"): 1,
    ("attacks", "test_x20_restart_then_same_link"): 1,
    ("communities", "test_a_change_button_of_the_dashboard_opens_its_question"): 1,
    ("communities", "test_x13_forged_callbacks_for_the_other_community"): 1,
    ("communities", "test_x15_attach_the_other_communitys_chat"): 1,
    ("communities", "test_alerts_stay_in_their_community"): 1,
    ("communities", "test_x16_ban_in_a_never_denies_in_b"): 3,
    ("communities", "test_each_community_gets_its_own_ban_record"): 1,
    ("communities", "test_forged_user_id_of_another_communitys_person"): 6,
    ("load", "test_raid_ten_cards_then_one_digest"): 1,
    ("load", "test_card_arrives_after_telegrams_flood_answer"): 1,
    ("load", "test_link_not_sent_alerts_are_never_limited"): 1,
    ("load", "test_informational_alerts_over_the_limit_go_to_the_log_chat"): 1,
    ("load", "test_ban_learned_from_telegram_can_be_finished_with_the_button"): 1,
}

LOG_ROW = ("logs", "no_token_in_app_output")


def log_row(folder: Path | None = None) -> dict:
    """Search everything the app printed during the whole run for tokens."""
    files = sorted((folder or CACHE / "logs").glob("*.log"))
    leaks = []
    for path in files:
        for number, line in enumerate(path.read_text("utf-8", errors="replace").splitlines(), 1):
            if BOT_TOKEN_SHAPE.search(line) or LINK_TOKEN.search(line):
                leaks.append(f"{path.name}:{number}")
    if leaks:
        print(f"\ntoken in app output ({len(leaks)} lines): {leaks[:10]}")
    print(f"searched {len(files)} app log files for tokens")
    outcome = "passed" if files and not leaks else "failed"
    return {"suite": LOG_ROW[0], "row": LOG_ROW[1], "outcome": outcome, "seconds": 0.0}


def key(row: dict) -> tuple[str, str]:
    return row["suite"], row["row"].split("[", 1)[0]


def problems(rows: list[dict], *, complete: bool) -> list[str]:
    """Why the run is not a pass. `complete` also requires every expected row."""
    found = [
        f"{r['outcome']}: {r['suite']} {r['row']}" for r in rows if r["outcome"] != "passed"
    ]
    if complete:
        ran = Counter(key(r) for r in rows if r["outcome"] != "skipped")
        found += [
            f"missing: {suite} {test}: {ran[(suite, test)]} of {count} rows"
            for (suite, test), count in EXPECTED.items()
            if ran[(suite, test)] < count
        ]
        found += [f"not in report.EXPECTED: {s} {t}" for s, t in ran if (s, t) not in EXPECTED]
    return found


def table(rows: list[dict]) -> str:
    lines = []
    for suite in sorted({r["suite"] for r in rows}):
        group = sorted((r for r in rows if r["suite"] == suite), key=lambda r: r["row"])
        passed = sum(r["outcome"] == "passed" for r in group)
        lines.append(f"\n{suite}: {len(group)} rows, {passed} passed, {len(group) - passed} failed")
        lines += [f"  {r['outcome']:<7} {r['seconds']:>6.1f}s  {r['row']}" for r in group]
    return "\n".join(lines)


def combine(folder: str, target: str) -> None:
    """Join the per-row text files that parallel workers wrote."""
    parts = sorted((CACHE / folder).glob("*.txt"))
    if parts:
        (CACHE / target).write_text(
            "\n".join(p.read_text("utf-8") for p in parts), encoding="utf-8"
        )


def main(paths: list[str]) -> int:
    rows = [
        json.loads(line)
        for path in paths
        if Path(path).is_file()
        for line in Path(path).read_text("utf-8").splitlines()
        if line.strip()
    ]
    combine("transcripts", "admin_install_transcript.txt")
    combine("observations", "observations.txt")
    scanned = log_row()
    print(table([*rows, scanned]))
    found = problems(rows, complete=True)
    if scanned["outcome"] != "passed":
        found.append("failed: logs no_token_in_app_output")
    if found:
        print("\nNot a pass:\n  " + "\n  ".join(found))
    return 1 if found or not rows else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main(sys.argv[1:]))
