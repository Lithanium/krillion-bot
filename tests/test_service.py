from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from helpers import tiers_for

from krillion_bot.formatting import DISPLAY_EMOJI, final_table, live_table, ratings_table
from krillion_bot.puzzle import PuzzleCalendar
from krillion_bot.rating import compute_round
from krillion_bot.service import (
    MAX_OVERRIDE_RATING,
    MIN_OVERRIDE_RATING,
    KrillionService,
    SubmitStatus,
)
from krillion_bot.storage import RATING_ENGINE, Storage

AEST = ZoneInfo("Australia/Brisbane")
GUILD = 1
CHANNEL = 10

# Krillion #58 is live from 11 Sept 2026 14:00 AEST until 12 Sept 14:00 AEST
# (midnight to midnight, New York).
DURING_58 = datetime(2026, 9, 12, 9, 30, tzinfo=AEST)
RESET_59 = datetime(2026, 9, 12, 14, 0, tzinfo=AEST)


def share(n: int, score: int) -> str:
    return f"Krillion #{n} 🦐\n{score}\n\n{tiers_for(score)}"


# Head-to-head between two 1200s: what the Queens-bot engine hands the winner/loser.
WIN, LOSE = compute_round({1: 1200.0, 2: 1200.0}, {1: 1, 2: 2}).values()


@pytest.fixture
def service() -> KrillionService:
    return KrillionService(Storage(":memory:"), PuzzleCalendar(), grace=timedelta(minutes=10))


def submit(service, user, name, text, now=DURING_58):
    return service.submit(
        guild_id=GUILD,
        user_id=user,
        display_name=name,
        text=text,
        channel_id=CHANNEL,
        message_id=None,
        now=now,
    )


def test_accepts_todays_result(service):
    out = submit(service, 1, "alice", share(58, 340))
    assert out.status is SubmitStatus.ACCEPTED
    assert out.current_puzzle == 58
    stored = service.storage.get_result(GUILD, 58, 1)
    assert stored is not None and stored.score == 340 and stored.tiers == tiers_for(340)
    assert service.storage.get_player(GUILD, 1).rating == 1200


def test_ignores_chatter(service):
    assert submit(service, 1, "alice", "good morning").status is SubmitStatus.NOT_A_RESULT


def test_duplicate_keeps_first(service):
    submit(service, 1, "alice", share(58, 340))
    out = submit(service, 1, "alice", share(58, 600))
    assert out.status is SubmitStatus.DUPLICATE
    assert out.existing.score == 340
    assert service.storage.get_result(GUILD, 58, 1).score == 340


def test_rejects_wrong_day(service):
    assert submit(service, 1, "alice", share(57, 340)).status is SubmitStatus.TOO_LATE
    assert submit(service, 1, "alice", share(59, 340)).status is SubmitStatus.NOT_YET


def test_grace_period_after_reset(service):
    just_after = RESET_59 + timedelta(minutes=5)
    assert submit(service, 1, "alice", share(58, 340), now=just_after).status is (
        SubmitStatus.ACCEPTED
    )
    assert submit(service, 2, "bob", share(59, 200), now=just_after).status is (
        SubmitStatus.ACCEPTED
    )
    too_late = RESET_59 + timedelta(minutes=10)
    assert submit(service, 3, "carol", share(58, 340), now=too_late).status is (
        SubmitStatus.TOO_LATE
    )


def test_nothing_due_while_day_open(service):
    submit(service, 1, "alice", share(58, 340))
    assert service.finalize_due(RESET_59 + timedelta(minutes=9)) == []
    assert service.next_finalize_at(DURING_58) == RESET_59 + timedelta(minutes=10)


def test_finalize_applies_rating_and_posts_once(service):
    submit(service, 1, "alice", share(58, 340))
    submit(service, 2, "bob", share(58, 120))
    submit(service, 3, "carol", share(58, 120))

    close = RESET_59 + timedelta(minutes=10)
    days = service.finalize_due(close)
    assert len(days) == 1
    day = days[0]
    assert (day.guild_id, day.puzzle_number, day.channel_id) == (GUILD, 58, CHANNEL)
    by_user = {e.user_id: e for e in day.entries}
    assert by_user[1].placement == 1
    assert by_user[2].placement == 2 and by_user[3].placement == 2
    expected = compute_round({1: 1200.0, 2: 1200.0, 3: 1200.0}, {1: 1, 2: 2, 3: 2})
    assert {u: e.delta for u, e in by_user.items()} == pytest.approx(expected)
    assert by_user[2].performance == by_user[3].performance
    assert by_user[1].performance > by_user[2].performance
    assert service.storage.get_player(GUILD, 1).rating == pytest.approx(1200 + expected[1])
    assert service.storage.history_for(GUILD, 58)[0].performance == pytest.approx(
        by_user[1].performance
    )
    assert day.decay == {}

    # Idempotent: a second pass does nothing, and late results are refused.
    assert service.finalize_due(close + timedelta(hours=1)) == []
    assert submit(service, 4, "dave", share(58, 700), now=close).status is SubmitStatus.TOO_LATE


def test_finalizes_missed_days_after_downtime(service):
    submit(service, 1, "alice", share(58, 340))
    submit(service, 2, "bob", share(58, 100))
    later = RESET_59 + timedelta(days=1, hours=1)
    submit(service, 1, "alice", share(59, 200), now=RESET_59 + timedelta(hours=2))
    submit(service, 2, "bob", share(59, 250), now=RESET_59 + timedelta(hours=2))
    days = service.finalize_due(later)
    assert [d.puzzle_number for d in days] == [58, 59]
    # alice won #58 then lost #59 to a now slightly lower-rated bob.
    alice = service.storage.get_player(GUILD, 1).rating
    bob = service.storage.get_player(GUILD, 2).rating
    assert alice < 1200 + WIN and bob > 1200 + LOSE
    assert bob > alice


def test_live_projection_matches_finalization(service):
    submit(service, 1, "alice", share(58, 340))
    submit(service, 2, "bob", share(58, 120))
    submit(service, 3, "carol", share(58, 250))
    results = service.storage.results_for(GUILD, 58)
    projected = service.rate_day(GUILD, 58, results)
    assert projected.deltas == pytest.approx(service.projected_deltas(GUILD, 58, results))
    day = service.finalize_due(RESET_59 + timedelta(minutes=10))[0]
    assert {e.user_id: e.delta for e in day.entries} == pytest.approx(projected.deltas)
    assert {e.user_id: e.performance for e in day.entries} == pytest.approx(projected.performances)


def test_solo_day_changes_nothing(service):
    submit(service, 1, "alice", share(58, 340))
    day = service.finalize_due(RESET_59 + timedelta(minutes=10))[0]
    assert day.entries[0].delta == 0 and day.entries[0].performance is None
    assert service.storage.get_player(GUILD, 1).rating == 1200


def test_absent_players_decay_towards_1200_and_pay_the_active(service):
    cal = service.calendar
    # #58: alice beats bob, so alice > 1200 > bob.
    submit(service, 1, "alice", share(58, 340))
    submit(service, 2, "bob", share(58, 120))
    service.finalize_due(cal.end(58) + timedelta(minutes=10))
    alice_before = service.storage.get_player(GUILD, 1).rating

    # #59 and #60 are inside the two-day grace: streaks grow but nobody decays.
    for n in (59, 60):
        now = cal.start(n) + timedelta(hours=1)
        submit(service, 3, "carol", share(n, 100), now=now)
        submit(service, 4, "dave", share(n, 200), now=now)
        service.finalize_due(cal.end(n) + timedelta(minutes=10))
        assert service.storage.get_player(GUILD, 1).rating == alice_before

    # #61 is the third consecutive miss: 4% of alice's excess decays and pays the field.
    now61 = cal.start(61) + timedelta(hours=1)
    submit(service, 3, "carol", share(61, 100), now=now61)
    submit(service, 4, "dave", share(61, 200), now=now61)
    absent = service.storage.absentees(GUILD, 61, [3, 4])
    assert absent[1][1] == 3 and absent[2][1] == 3
    pre = {u: service.storage.get_player(GUILD, u).rating for u in (3, 4)}
    day = service.finalize_due(cal.end(61) + timedelta(minutes=10))[0]
    lost = 0.04 * (alice_before - 1200)
    assert day.decay[1] == pytest.approx(-lost)
    assert service.storage.get_player(GUILD, 1).rating == pytest.approx(alice_before - lost)
    # Bob is below 1200 on the same streak: no upward drift.
    assert day.decay[2] == 0.0
    contest = compute_round({3: pre[3], 4: pre[4]}, {3: 2, 4: 1})
    deltas = {e.user_id: e.delta for e in day.entries}
    assert deltas[3] == pytest.approx(contest[3] + lost / 2)
    assert deltas[4] == pytest.approx(contest[4] + lost / 2)


def test_migrate_ratings_replays_once(service):
    submit(service, 1, "alice", share(58, 340))
    submit(service, 2, "bob", share(58, 120))
    service.finalize_due(RESET_59 + timedelta(minutes=10))
    # Simulate history written by the old pairwise engine.
    service.storage._conn.execute("UPDATE players SET rating = 1216 WHERE user_id = 1")
    assert service.migrate_ratings() == 1
    assert service.storage.get_player(GUILD, 1).rating == pytest.approx(1200 + WIN)
    assert service.storage.get_meta("rating_engine") == RATING_ENGINE
    assert service.migrate_ratings() == 0


def test_invalidate_open_day_allows_resubmit(service):
    submit(service, 1, "alice", share(58, 700))
    assert service.invalidate(GUILD, 58, 2) is None
    out = service.invalidate(GUILD, 58, 1)
    assert out is not None and out.removed.score == 700 and out.replayed_days == 0
    assert service.storage.get_result(GUILD, 58, 1) is None
    assert submit(service, 1, "alice", share(58, 340)).status is SubmitStatus.ACCEPTED


def test_invalidate_closed_day_replays_ratings(service):
    cal = service.calendar
    # #58: alice 340, bob 120, mallory 700 (bogus). #59: alice 200 vs bob 250.
    submit(service, 1, "alice", share(58, 340))
    submit(service, 2, "bob", share(58, 120))
    submit(service, 3, "mallory", share(58, 700))
    service.finalize_due(cal.end(58) + timedelta(minutes=10))
    now59 = cal.start(59) + timedelta(hours=1)
    submit(service, 1, "alice", share(59, 200), now=now59)
    submit(service, 2, "bob", share(59, 250), now=now59)
    service.finalize_due(cal.end(59) + timedelta(minutes=10))
    assert service.storage.get_player(GUILD, 3).rating > 1200

    out = service.invalidate(GUILD, 58, 3)
    assert out is not None and out.replayed_days == 2

    # Same ratings as if mallory had never played #58.
    clean = KrillionService(Storage(":memory:"), PuzzleCalendar())
    submit(clean, 1, "alice", share(58, 340))
    submit(clean, 2, "bob", share(58, 120))
    clean.finalize_due(cal.end(58) + timedelta(minutes=10))
    submit(clean, 1, "alice", share(59, 200), now=now59)
    submit(clean, 2, "bob", share(59, 250), now=now59)
    clean.finalize_due(cal.end(59) + timedelta(minutes=10))
    for uid in (1, 2):
        assert service.storage.get_player(GUILD, uid).rating == pytest.approx(
            clean.storage.get_player(GUILD, uid).rating
        )
    assert service.storage.get_player(GUILD, 3).rating == 1200
    assert service.storage.games_played(GUILD) == {1: 2, 2: 2}
    assert [e.user_id for e in service.storage.history_for(GUILD, 58)] == [1, 2]
    assert service.storage.is_finalized(GUILD, 58) and service.storage.is_finalized(GUILD, 59)
    # Nothing is left dangling for the scheduler to re-close.
    assert service.finalize_due(cal.end(59) + timedelta(days=1)) == []


def test_invalidate_only_result_leaves_day_empty(service):
    submit(service, 1, "alice", share(58, 700))
    service.finalize_due(RESET_59 + timedelta(minutes=10))
    out = service.invalidate(GUILD, 58, 1)
    assert out is not None and out.replayed_days == 0
    assert not service.storage.is_finalized(GUILD, 58)
    assert service.storage.history_for(GUILD, 58) == []
    assert submit(
        service, 1, "alice", share(58, 340), now=RESET_59 + timedelta(hours=1)
    ).status is (SubmitStatus.TOO_LATE)


def test_stats_and_games(service):
    submit(service, 1, "alice", share(58, 340))
    submit(service, 2, "bob", share(58, 100))
    service.finalize_due(RESET_59 + timedelta(minutes=10))
    s = service.storage.stats_for(GUILD, 1)
    assert (s.games, s.wins, s.best_score, s.average_score) == (1, 1, 340, 340)
    assert service.storage.games_played(GUILD) == {1: 1, 2: 1}


def test_guilds_are_isolated(service):
    submit(service, 1, "alice", share(58, 340))
    other = service.submit(
        guild_id=2,
        user_id=1,
        display_name="alice",
        text=share(58, 340),
        channel_id=99,
        message_id=None,
        now=DURING_58,
    )
    assert other.status is SubmitStatus.ACCEPTED
    assert service.storage.results_for(2, 58)[0].channel_id == 99


def test_rating_override_immediate_replacement_and_empty_replay(service):
    change = service.set_rating_override(GUILD, 1, "alice", 1500, 99, "fix", DURING_58)
    assert (change.old_rating, change.new_rating, change.replayed_days) == (1200, 1500, 0)
    assert service.storage.get_player(GUILD, 1).rating == 1500
    service.set_rating_override(GUILD, 1, "Alice", 1600, 98, None, RESET_59)
    overrides = service.storage.rating_overrides(GUILD, 1)
    assert len(overrides) == 1
    assert (overrides[0].after_puzzle, overrides[0].rating, overrides[0].set_by) == (0, 1600, 98)
    assert overrides[0].created_at == RESET_59 and overrides[0].reason is None
    assert service.replay(GUILD) == 0
    assert service.storage.get_player(GUILD, 1).rating == 1600
    assert service.storage.get_player(GUILD, 1).display_name == "Alice"
    assert service.storage.rating_overrides(2, 1) == []
    cleared = service.clear_rating_overrides(GUILD, 1)
    assert (cleared.old_rating, cleared.new_rating, cleared.replayed_days) == (1600, 1200, 0)
    assert service.storage.rating_overrides(GUILD, 1) == []


@pytest.mark.parametrize(
    "rating", [MIN_OVERRIDE_RATING - 1, MAX_OVERRIDE_RATING + 1, float("nan"), float("inf")]
)
def test_rating_override_rejects_invalid_rating(service, rating):
    with pytest.raises(ValueError, match="Rating must be between"):
        service.set_rating_override(GUILD, 1, "alice", rating, 99, None, DURING_58)
    assert service.storage.get_player(GUILD, 1) is None


def test_rating_override_survives_invalidation_and_elo_continues(service):
    cal = service.calendar
    submit(service, 1, "alice", share(58, 340))
    submit(service, 2, "bob", share(58, 120))
    service.finalize_due(RESET_59 + timedelta(minutes=10))
    service.set_rating_override(GUILD, 1, "alice", 1500, 99, "fix", RESET_59)
    assert service.storage.rating_overrides(GUILD, 1)[0].after_puzzle == 58
    assert service.invalidate(GUILD, 58, 2).replayed_days == 1
    assert service.storage.get_player(GUILD, 1).rating == 1500
    now59 = cal.start(59) + timedelta(hours=1)
    submit(service, 1, "alice", share(59, 200), now=now59)
    submit(service, 2, "bob", share(59, 250), now=now59)
    expected = service.rate_day(GUILD, 59, service.storage.results_for(GUILD, 59))
    service.finalize_due(cal.end(59) + timedelta(minutes=10))
    assert service.storage.get_player(GUILD, 1).rating == pytest.approx(1500 + expected.deltas[1])
    assert service.replay(GUILD) == 2
    alice = next(e for e in service.storage.history_for(GUILD, 59) if e.user_id == 1)
    assert alice.rating_before == 1500
    assert alice.rating_after == pytest.approx(1500 + expected.deltas[1])
    service.set_rating_override(GUILD, 1, "alice", 1700, 99, None, now59)
    assert len(service.storage.rating_overrides(GUILD, 1)) == 2
    assert service.replay(GUILD) == 2
    assert service.storage.get_player(GUILD, 1).rating == 1700
    change = service.clear_rating_overrides(GUILD, 1)
    assert change.replayed_days == 2 and change.old_rating == 1700
    assert change.new_rating == pytest.approx(1200 + LOSE)
    assert service.storage.rating_overrides(GUILD, 1) == []
    assert service.storage.get_player(GUILD, 2).rating == pytest.approx(1200 + WIN)


def test_clear_rating_override_unknown_user(service):
    change = service.clear_rating_overrides(GUILD, 1)
    assert (change.old_rating, change.new_rating, change.replayed_days) == (1200, 1200, 0)


def test_new_override_replaces_old_anchor_after_latest_day_becomes_empty(service):
    submit(service, 1, "alice", share(58, 340))
    service.finalize_due(RESET_59 + timedelta(minutes=10))
    service.set_rating_override(GUILD, 1, "alice", 1500, 99, None, RESET_59)
    assert service.invalidate(GUILD, 58, 1).replayed_days == 0
    assert service.storage.finalized_puzzles(GUILD) == []
    service.set_rating_override(GUILD, 1, "alice", 1600, 99, "newest", RESET_59)
    overrides = service.storage.rating_overrides(GUILD, 1)
    assert len(overrides) == 1
    assert (overrides[0].after_puzzle, overrides[0].rating) == (58, 1600)
    service.replay(GUILD)
    assert service.storage.get_player(GUILD, 1).rating == 1600


def test_rating_override_survives_manual_insert_and_migration(service):
    service.set_rating_override(GUILD, 1, "alice", 1500, 99, None, DURING_58)
    service.add_manual(
        guild_id=GUILD,
        user_id=1,
        display_name="alice",
        puzzle_number=58,
        score=340,
        tiers=tiers_for(340),
        channel_id=CHANNEL,
        now=RESET_59 + timedelta(hours=1),
    )
    assert service.storage.history_for(GUILD, 58)[0].rating_before == 1500
    assert service.migrate_ratings() == 1
    assert service.storage.get_player(GUILD, 1).rating == 1500


def test_rating_override_storage_persists_and_deletes_per_user(tmp_path):
    path = tmp_path / "overrides.sqlite"
    storage = Storage(path)
    service = KrillionService(storage)
    service.set_rating_override(GUILD, 1, "alice", 1500, 99, "fix", DURING_58)
    service.set_rating_override(GUILD, 2, "bob", 1600, 99, None, DURING_58)
    service.set_rating_override(2, 1, "alice", 1700, 99, None, DURING_58)
    storage.close()
    storage = Storage(path)
    overrides = storage.rating_overrides(GUILD, 1)
    assert len(overrides) == 1 and overrides[0].reason == "fix"
    assert overrides[0].created_at == DURING_58
    assert storage.delete_rating_overrides(GUILD, 1) == 1
    assert storage.delete_rating_overrides(GUILD, 1) == 0
    assert len(storage.rating_overrides(GUILD)) == 1
    assert len(storage.rating_overrides(2, 1)) == 1
    storage.close()


def test_formatting(service):
    submit(service, 1, "alice", share(58, 340))
    submit(service, 2, "bob", share(58, 120))
    results = service.storage.results_for(GUILD, 58)
    players = {p.user_id: p for p in service.storage.players(GUILD)}
    outcome = service.rate_day(GUILD, 58, results)
    live = live_table(
        58,
        results,
        players,
        deltas=outcome.deltas,
        performances=outcome.performances,
        reset_unix=1_800_000_000,
    )
    assert live.header == ("#", "Name", "Result", "Score", "Perf", "Δ")
    assert [c.text for c in live.rows[0]] == [
        "1",
        "alice (1200 E)",
        tiers_for(340).translate(DISPLAY_EMOJI),
        "340",
        "1391",
        "+24",
    ]
    assert [c.text for c in live.rows[1]] == [
        "2",
        "bob (1200 E)",
        tiers_for(120).translate(DISPLAY_EMOJI),
        "120",
        "1009",
        "-25",
    ]
    assert live.rows[0][1].color == live.rows[1][1].color == (0, 0, 255)
    assert live.rows[0][4].color == (170, 0, 170) and live.rows[1][4].color == (0, 128, 0)
    assert live.rows[0][5].color == (0, 128, 0) and live.rows[1][5].color == (128, 128, 128)
    text = live.text()
    assert text.startswith("**Krillion #58 — live** 🦐\n")
    assert (
        f"` 1.`  **alice (1200 E)**  {tiers_for(340).translate(DISPLAY_EMOJI)}  340  1391  +24"
        in text
    )
    assert "<t:1800000000:R>" in text

    day = service.finalize_due(RESET_59 + timedelta(minutes=10))[0]
    tiers = {r.user_id: r.tiers for r in results}
    final = final_table(58, service.calendar.date_for(58), day.entries, day.players, tiers)
    assert final.title == "Krillion #58 2026-09-11 Results"
    assert [c.text for c in final.rows[0]] == [c.text for c in live.rows[0]]
    assert final.notes == []

    table = ratings_table(service.storage.players(GUILD), service.storage.games_played(GUILD))
    assert table is not None and table.header == ("#", "Name", "Rating", "Games")
    assert [c.text for c in table.rows[0]] == ["1", "alice", "1224 · E", "1"]
    assert [c.text for c in table.rows[1]] == ["2", "bob", "1175 · S", "1"]
    assert ratings_table([], {}) is None


def test_black_square_shown_as_snail(service):
    submit(service, 1, "alice", "Krillion #58 🦐\n85\n\n🫧🫧🐟🫧🫧🤡⬛")
    results = service.storage.results_for(GUILD, 58)
    assert results[0].tiers == "🫧🫧🐟🫧🫧🤡⬛"
    players = {p.user_id: p for p in service.storage.players(GUILD)}
    live = live_table(58, results, players, deltas={1: 0.0}, performances={1: None})
    assert live.rows[0][2].text == "🫧🫧🐟🫧🫧🤡🐌"
    assert "🫧🫧🐟🫧🫧🤡🐌" in live.text()


def test_formatting_notes(service):
    submit(service, 1, "alice", share(58, 340))
    results = service.storage.results_for(GUILD, 58)
    players = {p.user_id: p for p in service.storage.players(GUILD)}
    live = live_table(58, results, players, deltas={1: 0.0}, performances={1: None})
    assert [c.text for c in live.rows[0]] == [
        "1",
        "alice (1200 E)",
        tiers_for(340).translate(DISPLAY_EMOJI),
        "340",
        "",
        "+0",
    ]
    assert live.notes == ["_Only one diver so far, so no rating change yet._"]
    day = service.finalize_due(RESET_59 + timedelta(minutes=10))[0]
    final = final_table(58, service.calendar.date_for(58), day.entries, day.players, {}, day.decay)
    assert final.notes == ["_Only one diver today, so no rating change._"]
    decayed = final_table(
        58, service.calendar.date_for(58), day.entries, day.players, {}, {7: -8.0, 8: 0.0}
    )
    assert decayed.notes[-1] == "_Δ includes +8 each from 1 inactive diver's rating decay._"
