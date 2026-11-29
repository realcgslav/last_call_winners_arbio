"""Offline tests for the Decision 1 escalation policy (no API calls)."""

from app.config import get_settings
from app.decision_engine import apply_calibrated_policy, emotion_summary

S = get_settings()


def answers(emotion="calm", p_emo=0.9, frustration=0.3, path="utilities_maintenance", prio="P2_high",
            human=0.2, explicit=0.05, safety=0.05, impact=0.2, complexity=1.0):
    rest = (1 - p_emo) / 5
    probs = {k: (p_emo if k == emotion else rest) for k in ["calm", "confused", "worried", "frustrated", "angry", "distressed"]}
    return {
        "resolution_path": {"choice": path, "confidence": 0.8},
        "ticket_priority": {"choice": prio, "confidence": 0.8},
        "needs_human_agent": {"noul": human},
        "explicit_human_request": {"noul": explicit},
        "safety_or_uninhabitable": {"noul": safety},
        "stay_severely_impacted": {"noul": impact},
        "guest_frustration": {"score": frustration},
        "issue_complexity": {"score": complexity},
        "guest_emotion": {"choice": emotion, "confidence": p_emo, "probabilities": probs},
    }


def test_calm_caller_stays_with_ai():
    path, prio, esc, _, trig = apply_calibrated_policy(answers(), S, caller_turns=1)
    assert not esc and trig == []


def test_one_swear_word_does_not_hand_over():
    # "My fucking Wi-Fi is not working." scored angry 0.81 / frustration 1.87 in a real call
    a = answers("angry", 0.81, 1.87)
    assert not apply_calibrated_policy(a, S, caller_turns=1)[2]
    assert emotion_summary(a)["level"] == "heated"


def test_anger_that_persists_after_deescalation_hands_over_with_priority():
    a = answers("angry", 0.8, 2.2, prio="P3_normal")
    _, prio, esc, queue, trig = apply_calibrated_policy(a, S, caller_turns=2, previous_level="heated")
    assert esc and prio == "P1_urgent" and queue == "guest_communication" and "angry" in trig[0]


def test_one_furious_message_gets_a_real_attempt_before_any_handoff():
    furious = answers("angry", 0.95, 2.9)
    assert not apply_calibrated_policy(furious, S, caller_turns=1)[2]
    assert emotion_summary(furious)["level"] == "heated"
    assert apply_calibrated_policy(furious, S, caller_turns=2, previous_level="heated")[2]   # still furious after help


def test_distress_that_persists_is_not_anger():
    panicked = answers("distressed", 0.9, 2.4)
    assert not apply_calibrated_policy(panicked, S, caller_turns=2, previous_level="heated")[2]


def test_tense_caller_triggers_deescalation_not_handoff():
    a = answers("frustrated", 0.7, 1.6)
    assert emotion_summary(a)["deescalate"]
    assert not apply_calibrated_policy(a, S, caller_turns=1)[2]


def test_explicit_human_request_hands_over():
    assert apply_calibrated_policy(answers(explicit=0.95), S)[2]


def test_T11_danger_is_p0_and_goes_to_the_pm_lead_on_duty():
    # HOW_WE_WORK 11 step 1: the guest calls 112, Guest Communication calls the Property Management lead on duty.
    from app.decision_engine import policy_details
    d = policy_details(answers(safety=0.9), S)
    assert d["emergency"] and d["priority"] == "P0_critical" and d["should_escalate"]
    assert d["path"] == "safety_emergency" and d["queue"] == "property_management"


def test_hard_cases_go_to_a_team_not_a_live_transfer():
    from app.decision_engine import policy_details
    hard = answers(human=0.9, complexity=2.6, impact=0.9, path="billing_refund_relocation")
    d = policy_details(hard, S, caller_turns=6, failed_actions=["dispatch_maintenance"])
    assert not d["should_escalate"] and d["priority"] == "P1_urgent"
    assert any("Guest Experience" in r for r in d["team_review"])


def test_no_escalation_without_a_real_problem():
    # the bug from the first browser call: echo/noise turns, "needs human" drifting up, no complaint
    a = answers(human=0.74, complexity=1.2)
    a["caller_described_problem"] = {"noul": 0.1}
    assert not apply_calibrated_policy(a, S, caller_turns=5)[2]


def test_echo_filter():
    from app.live_agent import is_echo
    agent = ["Hello, this is Mia from Arbio. Am I speaking with Anna? How can I help you today?", "Yes, this is Mia. Am I speaking"]
    assert is_echo("Hello. This is Mia from RBO. Am I speaking with Anna?", agent)
    assert is_echo("How can I help you? Yes, this", agent)
    assert not is_echo("Yes it's Anna, the heating is broken and the boiler shows F.28", agent)
    assert not is_echo("Yes", agent)


def test_calm_question_after_heated_turn_is_not_a_handoff():
    # real call: "OK. So what happens now?" after a heated turn; frustration stays high from context, tone is calm
    a = answers("frustrated", 0.8, 2.28)
    a["guest_emotion"]["probabilities"]["angry"] = 0.1
    assert not apply_calibrated_policy(a, S, caller_turns=3, previous_level="heated")[2]


def test_conduct_strikes():
    from app.decision_engine import conduct_action
    s = {}
    assert conduct_action("manipulation", s) == "warn_lockdown"
    assert conduct_action("manipulation", s) == "end"
    s = {}
    assert conduct_action("abuse", s) == "warn" and conduct_action("abuse", s) == "end"
    s = {}
    assert [conduct_action("off_topic_or_trolling", s) for _ in range(3)] == ["decline", "redirect", "end"]
    assert conduct_action("genuine", {}) == "none"
    assert conduct_action("abuse", {"abuse": 5}, danger=True) == "none"   # never end a conversation about danger


def test_flagged_conversation_is_not_escalated_as_angry_guest():
    a = answers("angry", 0.95, 2.9)
    a["conduct"] = {"choice": "abuse", "confidence": 0.95, "probabilities": {"abuse": 0.95, "genuine": 0.05}}
    assert not apply_calibrated_policy(a, S, caller_turns=2, previous_level="heated")[2]
    a["conduct"] = {"choice": "genuine", "confidence": 0.9, "probabilities": {"genuine": 0.9}}
    assert apply_calibrated_policy(a, S, caller_turns=2, previous_level="heated")[2]
