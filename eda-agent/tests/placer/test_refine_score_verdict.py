"""Pro Score gate of placer__refine: completion beats a small score loss, critical lint does not."""
from eda_agent.placer.refine import score_verdict

OK = {"score": 60.0, "critical_errors": 0}


def test_closing_the_last_open_connection_wins_despite_lower_pro_score():
    v = score_verdict(1, 0, 56.6, 54.3, OK, {"score": 44.0, "critical_errors": 0})
    assert v["completion_win"] and v["reject"] is None


def test_completion_win_rejects_catastrophic_pro_score_drop():
    v = score_verdict(1, 0, 75.0, 65.0, OK, OK)
    assert not v["completion_win"] and v["reject"] == "Pro Score regressed"


def test_completion_that_adds_a_critical_lint_finding_is_still_rejected():
    v = score_verdict(1, 0, 56.6, 54.3, OK, {"score": 44.0, "critical_errors": 1})
    assert not v["completion_win"] and v["reject"] == "Pro Score regressed"


def test_partial_progress_keeps_the_score_gate():
    v = score_verdict(3, 1, 56.6, 54.3, OK, OK)
    assert not v["completion_win"] and v["reject"] == "Pro Score regressed"


def test_fully_routed_boards_still_need_a_score_or_lint_gain():
    assert score_verdict(0, 0, 56.6, 56.6, OK, OK)["reject"] == "Pro Score did not improve"
    assert score_verdict(0, 0, 56.6, 56.5, OK, {"score": 63.0, "critical_errors": 0})["pareto_lint_win"]
    assert score_verdict(0, 0, 56.6, 57.0, OK, OK)["reject"] is None
