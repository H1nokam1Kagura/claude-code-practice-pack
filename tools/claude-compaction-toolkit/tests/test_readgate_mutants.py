# -*- coding: utf-8 -*-
"""Mutant proof for ../readgate.py: each guard has a mutant (the source with one condition broken) that its
targeted test (in test_readgate.py) must FAIL against; the same test must PASS on the real gate. Slow (about a
minute), hence its own file.

A gate whose tests have never been seen to fail on a broken gate is not evidence; this file is the proof
that each one can. If you change readgate.py and a pattern below stops matching, the run fails with
"mutant pattern not unique/present" -- re-point the mutant at the new code, never delete it.

Run:  python tests/test_readgate_mutants.py     (exit 0 = all pass)
"""
import importlib.util
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("test_readgate_base", os.path.join(HERE, "test_readgate.py"))
rg = importlib.util.module_from_spec(_spec)      # a variable, not a module-level name: unittest must not collect it twice
_spec.loader.exec_module(rg)


# (mutant name, test that must FAIL against it, text in readgate.py, replacement)
MUTANTS = [
    ("allow_all_tools", rg.Gate, "test_denies_bash_while_entry_unread_and_names_files",
     "tool.lower() in ALLOWED_OTHER", "True"),
    ("no_truncation_check", rg.Gate, "test_truncated_read_does_not_clear",
     "        if need > n:\n            return True\n    return need > n", "        return True\n    return True"),
    ("read_of_any_file_allowed", rg.Gate, "test_denies_read_of_unlisted_file",
     'tool == "Read" and norm(', 'tool == "Read" and True or norm('),
    ("never_clears", rg.Gate, "test_full_read_clears_and_removes_marker",
     'e["covered"].append([off, off + lim - 1])', "pass"),
    ("ignores_ttl", rg.FailOpen, "test_stale_marker_fails_open_and_logs", 'now - m["created_at"] > TTL_S', "False"),
    ("corrupt_denies", rg.FailOpen, "test_corrupt_marker_fails_open_and_logs",
     '_delete_if(mp, claude, lambda cur: cur is None)\n        return None, "marker_unparseable"',
     '_deny("corrupt marker")\n        return None, "marker_unparseable"'),
    ("ignores_session", rg.FailOpen, "test_wrong_session_fails_open", 'm.get("session_id") != sid', "False"),
    ("gates_subagents", rg.FailOpen, "test_subagent_never_gated",
     "    if is_subagent(payload):\n        return\n    m, _ = load(payload, claude, now)\n    if m is None:\n        return\n    if not_main",
     "    m, _ = load(payload, claude, now)\n    if m is None:\n        return\n    if not_main"),
    ("no_denial_cap", rg.FailOpen, "test_max_denials_fails_open",
     'if cur["denials"] > MAX_DENIALS:\n            return "delete"', 'if False:\n            return "delete"'),
    ("failed_read_counts", rg.Gate, "test_failed_read_does_not_clear",
     'resp.get("is_error") or resp.get("error")', "False"),
    ("large_file_not_any", rg.Traps, "test_too_large_file_is_satisfied_by_any_read",
     "big = size > MAX_GATE_BYTES or (count_lines(p) > READ_WINDOW)", "big = False"),
    ("any_needs_full_cover", rg.Traps, "test_too_large_file_is_satisfied_by_any_read",
     'return bool(e["covered"]) if e.get("any") else covers(e["covered"], e["lines"])',
     'return covers(e["covered"], e["lines"])'),
    ("fail_event_ignored", rg.Traps, "test_failed_read_counts_toward_cap_and_does_not_clear",
     "        if failed:\n            cur[\"denials\"] += 1", "        if False:\n            cur[\"denials\"] += 1"),
    ("failed_missing_not_dropped", rg.Traps, "test_failed_read_of_missing_file_drops_entry",
     'if not os.path.isfile(e["path"]) or not _readable(e["path"]):', "if False:"),
    ("write_failure_denies", rg.Traps, "test_marker_write_failure_fails_open",
     "        return None\n    finally:\n        _unlock(lp)", "        return \"write\"\n    finally:\n        _unlock(lp)"),
    ("lock_failure_denies", rg.Traps, "test_lock_failure_fails_open",
     '        _log(claude, "fail_open", reason="lock_failed")\n        return None',
     '        _log(claude, "fail_open", reason="lock_failed")\n        return "write"'),
    ("no_lock", rg.Traps, "test_concurrent_clears_lose_no_coverage",
     "    lp = _lock(mp)\n    if lp is None:\n        _log(claude, \"fail_open\", reason=\"lock_failed\")",
     "    lp = (mp + '.nolock', 'x')\n    if lp is None:\n        _log(claude, \"fail_open\", reason=\"lock_failed\")"),
    ("no_lock_processes", rg.Traps, "test_concurrent_processes_post",
     "    lp = _lock(mp)\n    if lp is None:\n        _log(claude, \"fail_open\", reason=\"lock_failed\")",
     "    lp = (mp + '.nolock', 'x')\n    if lp is None:\n        _log(claude, \"fail_open\", reason=\"lock_failed\")"),
    ("not_main_transcript_ignored", rg.Traps, "test_non_main_transcript_fails_open",
     "    if not_main_transcript(payload):\n        _log(claude, \"fail_open\", reason=\"not_main_transcript\"",
     "    if False:\n        _log(claude, \"fail_open\", reason=\"not_main_transcript\""),
    ("rearm_resets_coverage", rg.Traps, "test_rearm_keeps_coverage_deadline_and_denials",
     "entries = [have.get(norm(e[\"path\"]), e) for e in new]", "entries = [e for e in new]"),
    ("rearm_resets_deadline", rg.Traps, "test_rearm_keeps_coverage_deadline_and_denials",
     'data = dict(old, entries=entries, arms=n_arms + 1)',
     'data = dict(old, entries=entries, arms=n_arms + 1, created_at=now)'),
    ("rearm_resets_denials", rg.Traps, "test_rearm_keeps_coverage_deadline_and_denials",
     'data = dict(old, entries=entries, arms=n_arms + 1)',
     'data = dict(old, entries=entries, arms=n_arms + 1, denials=0)'),
    ("no_arm_cap", rg.Traps, "test_arm_cap_fails_open_with_log", 'n_arms + 1 > MAX_ARMS', "False"),
    # A1: the count must outlive the marker
    ("ledger_not_persisted", rg.Traps, "test_arm_cap_is_per_session_across_marker_deletion",
     '_write(lg, {"arms": n_arms + 1})', "pass"),
    ("ledger_ignored", rg.Traps, "test_arm_cap_is_per_session_across_marker_deletion",
     "n_arms = json.load(f)[\"arms\"]", "n_arms = 0; json.load(f)"),
    ("ledger_corrupt_arms_anyway", rg.Traps, "test_corrupt_ledger_refuses_arming",
     '                _log(claude, "fail_open", reason="ledger_unreadable", session_id=session_id)\n                return None',
     '                n_arms = 0'),
    # A2: lock ownership and takeover
    ("takeover_without_takeover_file", rg.Traps, "test_stale_lock_takeover_needs_the_takeover_file",
     "    try:\n        os.close(os.open(tk, os.O_CREAT | os.O_EXCL | os.O_WRONLY))\n    except (FileExistsError, PermissionError):",
     "    try:\n        raise_if = 0\n    except (FileExistsError, PermissionError):"),
    ("takeover_no_age_recheck", rg.Traps, "test_stale_lock_takeover_rechecks_age",
     "        if time.time() - os.path.getmtime(lp) > LOCK_STALE_S:\n            os.remove(lp)\n    except OSError:",
     "        if True:\n            os.remove(lp)\n    except OSError:"),
    ("unlock_not_owner_checked", rg.Traps, "test_unlock_does_not_remove_a_lock_it_does_not_own",
     "            mine = f.read() == token", "            mine = True"),
    # A3: deletes under the lock, re-checked
    ("stale_delete_unlocked", rg.Traps, "test_stale_marker_not_deleted_without_the_lock",
     "        _delete_if(mp, claude, lambda cur: cur is not None and _expired(cur, now))", "        _remove(mp)"),
    ("corrupt_delete_unlocked", rg.Traps, "test_corrupt_marker_not_deleted_without_the_lock",
     "        _delete_if(mp, claude, lambda cur: cur is None)", "        _remove(mp)"),
    ("nothing_pending_delete_unlocked", rg.Traps, "test_nothing_pending_delete_not_done_without_the_lock",
     "        _delete_if(m[\"_path\"], claude, lambda cur: cur is not None and not pending(cur))",
     "        _remove(m[\"_path\"])"),
    ("delete_not_rechecked", rg.Traps, "test_delete_rechecks_under_the_lock", "        if still(m):", "        if True:"),
    # B2 / B5
    ("fail_dispatch_ignored", rg.Traps, "test_fail_subprocess_counts_denial_keeps_coverage_and_opens_at_cap",
     "            post(payload, failed=True)", "            post(payload)"),
    ("unreadable_not_dropped", rg.Traps, "test_unreadable_existing_file_is_dropped",
     'if not os.path.isfile(e["path"]) or not _readable(e["path"]):', 'if not os.path.isfile(e["path"]):'),
    ("bad_offset_failure_uncounted", rg.Traps, "test_failed_read_with_bad_offset_still_counts",
     "        if not failed:\n            return\n        off, lim", "        return\n        off, lim"),
    ("missing_file_still_denies", rg.Traps, "test_listed_file_missing_is_dropped_and_logged",
     'return [e for e in m["entries"] if os.path.isfile(e["path"]) and not _done(e)]',
     'return [e for e in m["entries"] if not _done(e)]'),
    # round 3
    ("undeletable_state_lost", rg.Round3, "test_undeletable_marker_keeps_the_cleared_state",
     "            try:\n                _write(mp, m)\n            except OSError:\n                _write_in_place(mp, m)",
     "            pass"),
    ("non_finite_accepted", rg.Round3, "test_non_finite_values_are_corrupt_and_fail_open",
     "return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)",
     "return isinstance(x, (int, float)) and not isinstance(x, bool) and True"),
    ("offset_overflow_uncaught", rg.Round3, "test_non_finite_offset_does_not_crash_or_credit",
     "except (TypeError, ValueError, OverflowError):", "except (TypeError, ValueError):"),
    ("ledger_range_unchecked", rg.Round3, "test_ledger_count_is_range_checked",
     "if not _num(n_arms) or isinstance(n_arms, float) or not 0 <= n_arms <= MAX_ARMS:", "if False:"),
    ("readable_always_true", rg.Round3, "test_readable_probe",
     "        return True\n    except OSError:\n        return False",
     "        return True\n    except OSError:\n        return True"),
    ("fail_credits_coverage", rg.Round3, "test_fail_keeps_existing_coverage",
     "        if failed:\n            cur[\"denials\"] += 1", "        if False:\n            cur[\"denials\"] += 1"),
    # round 4
    ("refused_arm_leaves_gate", rg.Round4, "test_refused_arm_releases_an_undeletable_marker",
     '                _release(mp)\n                return None', '                _remove(mp)\n                return None'),
    ("counter_range_unchecked", rg.Round4, "test_out_of_range_counters_are_corrupt_and_fail_open",
     " or not 0 <= m[k] <= hi", ""),
    # round 5
    ("delete_if_ignores_failed_remove", rg.Round5, "test_nothing_pending_with_undeletable_marker_cannot_revive_when_file_returns",
     "            _release(mp)          # delete, or write it back expired when another process holds it open",
     "            _remove(mp)"),
    ("no_recheck_before_deny", rg.Round5, "test_release_between_load_and_deny_wins",
     "    todo = pending(m2) if m2 is not None else []   # and the message names what is STILL unread\n    if not todo:\n        return\n",
     "    todo = pending(m)\n"),
    # round 6
    ("deny_lists_stale_files", rg.Round5, "test_deny_message_names_what_is_still_unread",
     "    todo = pending(m2) if m2 is not None else []   # and the message names what is STILL unread\n    if not todo:\n        return\n",
     "    if m2 is None or not pending(m2):\n        return\n"),
    # round 7: marker-first contract
    ("marker_check_skipped", rg.Round7, "test_no_marker_means_zero_parse_calls",
     "if len(argv) < 2 or not _any_marker():", "if len(argv) < 2:"),
    ("marker_check_always_false", rg.Round7, "test_with_a_marker_every_key_spelling_gates_as_the_full_parse_decides",
     "if len(argv) < 2 or not _any_marker():", "if len(argv) < 2 or True:"),
    ("lock_files_count_as_markers", rg.Round7, "test_files_that_are_not_markers_do_not_count",
     'if e.name.startswith("readgate-") and e.name.endswith(".json"):\n                    return True', 'if e.name.startswith("readgate-"):\n                    return True'),
    ("any_file_counts_as_marker", rg.Round7, "test_files_that_are_not_markers_do_not_count",
     'if e.name.startswith("readgate-") and e.name.endswith(".json"):\n                    return True', "if True:\n                    return True"),
    # round 9: sweep of orphaned markers
    ("sweep_not_called", rg.Round8, "test_expired_orphan_is_removed_and_the_next_call_takes_the_fast_path",
     "        _sweep_expired(CLAUDE, time.time())\n", ""),
    ("sweep_removes_live", rg.Round8, "test_live_unparseable_and_future_markers_of_other_sessions_are_never_removed",
     "            if now - m[\"created_at\"] <= TTL_S:\n                continue\n            if _delete_if(mp, claude, lambda cur: cur is not None and time.time() - cur[\"created_at\"] > TTL_S,",
     "            if _delete_if(mp, claude, lambda cur: True,"),
    ("sweep_removes_unparseable", rg.Round8, "test_live_unparseable_and_future_markers_of_other_sessions_are_never_removed",
     "if time.time() - os.path.getmtime(mp) > ORPHAN_CORRUPT_S and _delete_if(\n                        mp, claude, lambda cur: cur is None and time.time() - os.path.getmtime(mp) > ORPHAN_CORRUPT_S,",
     "if _delete_if(\n                        mp, claude, lambda cur: True,"),
    # a lock already in the listing is skipped before any lock attempt, so the one-try path is reached by a
    # lock taken AFTER the listing (test_a_held_lock_means_skip_not_wait still runs)
    ("sweep_waits_for_lock", rg.Round8, "test_a_lock_taken_after_the_listing_means_skip_not_wait",
     "cur[\"created_at\"] > TTL_S,\n                          wait=False)", "cur[\"created_at\"] > TTL_S)"),
    ("lock_one_try_still_sleeps", rg.Round8, "test_a_lock_taken_after_the_listing_means_skip_not_wait",
     "            if tries > 1:\n                time.sleep(LOCK_SLEEP_S)", "            time.sleep(LOCK_SLEEP_S)"),
    ("sweep_uses_file_time", rg.Round8, "test_orphan_expiry_is_the_recorded_one_not_the_file_time",
     "            if now - m[\"created_at\"] <= TTL_S:\n                continue\n",
     "            if now - os.path.getmtime(mp) <= TTL_S:\n                continue\n"),
    # round 10
    ("sweep_first_in_main", rg.Round8, "test_sweep_runs_after_the_decision_is_emitted_and_flushed",
     "            return 0\n        try:\n            if argv[1] == \"pre\":", "            return 0\n        _sweep_expired(CLAUDE, time.time())\n        try:\n            if argv[1] == \"pre\":"),
    ("no_flush_before_sweep", rg.Round8, "test_sweep_runs_after_the_decision_is_emitted_and_flushed",
     "                sys.stdout.flush()         # the decision is out before any housekeeping starts", "                pass"),
    ("sweep_uncapped", rg.Round8, "test_sweep_examines_at_most_three_markers_per_call_oldest_first",
     "if removed >= SWEEP_MAX or examined >= SWEEP_EXAMINE:", "if examined >= SWEEP_EXAMINE:"),
    ("sweep_newest_first", rg.Round8, "test_sweep_examines_at_most_three_markers_per_call_oldest_first",
     "    for _, n in sorted(files):\n", "    for _, n in sorted(files, reverse=True):\n"),
    # round 11: fair selection within a bounded budget
    ("sweep_reads_uncapped", rg.Round8, "test_sweep_reads_at_most_ten_markers_per_call",
     "if removed >= SWEEP_MAX or examined >= SWEEP_EXAMINE:", "if removed >= SWEEP_MAX:"),
    ("kept_uses_a_slot", rg.Round8, "test_live_markers_older_than_an_orphan_do_not_use_up_its_slot",
     "        examined += 1\n", "        examined += 1\n        removed += 1\n"),
    ("locked_uses_a_slot", rg.Round8, "test_three_stale_locked_orphans_do_not_starve_a_fourth",
     "        if n in locked:            # held or stale: skip unread, using up neither budget\n            continue\n",
     "        if n in locked:\n            removed += 1\n            continue\n"),
    ("locks_not_skipped", rg.Round8, "test_many_stale_locks_cannot_use_up_the_read_budget",
     "        if n in locked:            # held or stale: skip unread, using up neither budget\n", "        if False:\n"),
    ("flush_before_decision", rg.Round8, "test_sweep_runs_after_the_decision_is_emitted_and_flushed",
     "        try:\n            if argv[1] == \"pre\":\n                pre(payload)\n            elif argv[1] == \"post\":\n"
     "                post(payload)\n            elif argv[1] == \"fail\":\n                post(payload, failed=True)\n"
     "        finally:\n            try:\n                sys.stdout.flush()         # the decision is out before any housekeeping starts\n",
     "        try:\n            sys.stdout.flush()\n            if argv[1] == \"pre\":\n                pre(payload)\n            elif argv[1] == \"post\":\n"
     "                post(payload)\n            elif argv[1] == \"fail\":\n                post(payload, failed=True)\n"
     "        finally:\n            try:\n                pass\n"),
    ("one_try_lock_breaks_stale", rg.Round8, "test_a_one_try_lock_never_breaks_a_lock",
     "if tries > 1 and time.time() - os.path.getmtime(lp) > LOCK_STALE_S:", "if time.time() - os.path.getmtime(lp) > LOCK_STALE_S:"),
    ("recheck_uses_start_time", rg.Round8, "test_recheck_uses_the_current_time_not_the_time_sampled_at_the_start",
     "lambda cur: cur is not None and time.time() - cur[\"created_at\"] > TTL_S,", "lambda cur: cur is not None and now - cur[\"created_at\"] > TTL_S,"),
    ("race_recheck_dropped", rg.Round8, "test_race_the_sweep_does_not_remove_a_marker_re_armed_between_read_and_delete",
     "lambda cur: cur is not None and time.time() - cur[\"created_at\"] > TTL_S,", "lambda cur: True,"),
    ("corrupt_never_swept", rg.Round8, "test_old_corrupt_or_nan_orphans_are_swept_young_ones_are_not",
     "                if time.time() - os.path.getmtime(mp) > ORPHAN_CORRUPT_S and _delete_if(", "                if False and _delete_if("),
    ("corrupt_swept_when_young", rg.Round8, "test_old_corrupt_or_nan_orphans_are_swept_young_ones_are_not",
     "ORPHAN_CORRUPT_S = 24 * 3600", "ORPHAN_CORRUPT_S = 0"),
    # housekeeping: platform-correct paths, bounded state and log
    ("posix_paths_read_as_drives", rg.Housekeeping, "test_git_bash_drive_paths_are_converted_only_on_windows",
     "if _GITBASH_DRIVES and len(p) > 3", "if len(p) > 3"),
    ("ledger_of_live_marker_removed", rg.Housekeeping, "test_old_arm_ledgers_are_expired_live_ones_kept",
     '        if "readgate-" + n[len("armledger-"):] in names:\n            continue\n', ""),
    ("ledgers_never_expire", rg.Housekeeping, "test_old_arm_ledgers_are_expired_live_ones_kept",
     "        _sweep_ledgers(CLAUDE, time.time())\n", ""),
    ("log_never_rotated", rg.Housekeeping, "test_activity_log_is_rotated_past_its_cap",
     "            if os.path.getsize(lg) > LOG_MAX_BYTES:\n                os.replace(lg, lg + \".1\")",
     "            pass"),
]
if sys.platform == "win32":     # these tests are skipped elsewhere, where a skip would read as a survivor
    MUTANTS += [
        ("in_place_fallback_removed", rg.Round3, "test_marker_held_open_by_another_process_is_still_cleared",
         "                _write_in_place(mp, m)", "                raise"),
    ]


class MutantsAreCaught(unittest.TestCase):
    def test_every_mutant_fails_its_test(self):
        src = open(rg.GATE, encoding="utf-8", newline="").read().replace("\r\n", "\n")
        d = tempfile.mkdtemp()
        try:
            for name, cls, meth, old, new in MUTANTS:
                with self.subTest(mutant=name):
                    self.assertEqual(src.count(old), 1, "mutant pattern not unique/present: " + name)
                    mutated = src.replace(old, new)
                    # A mutant that does not compile is killed by ANY test and so proves nothing about the guard
                    # it targets: refuse it rather than count it. (The kills that land as test ERRORS rather
                    # than failures are behavioural -- e.g. no deny JSON where the test indexes one -- and the
                    # baseline run below proves the same test passes on the real gate.)
                    compile(mutated, "mut_%s.py" % name, "exec")
                    mp = os.path.join(d, "mut_%s.py" % name)
                    with open(mp, "w", encoding="utf-8", newline="\n") as f:
                        f.write(mutated)
                    Mut = type("Mut", (cls,), {"gate": mp})
                    Mut.__module__ = cls.__module__
                    # sanity: the same test passes on the real gate
                    ok = unittest.TestResult()
                    cls(meth).run(ok)
                    self.assertTrue(ok.wasSuccessful(), "baseline failed: " + name)
                    res = unittest.TestResult()
                    Mut(meth).run(res)
                    self.assertTrue(res.failures or res.errors, "mutant %s survived %s" % (name, meth))
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
