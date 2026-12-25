from datetime import datetime, timezone
from pathlib import Path

from app.config import Settings
from app.nlu.engine import ConversationContext, MultilingualConversationEngine, detect_language
from app.nlu.eval_nlu import evaluate_sample_conversations
from app.nlu.llm_adapter import RedactedLLMAdapter, build_pii_safe_prompt
from app.nlu.schemas import IntentType


def test_language_identification_all_four_languages() -> None:
    assert detect_language("Please deliver tomorrow evening") == "en"
    assert detect_language("कल शाम को भेज दीजिए।") == "hi"
    assert detect_language("Main ghar pe nahi tha, parso subah theek hai") == "hinglish"
    assert detect_language("ஆம் வேண்டும். நாளை காலை வாருங்கள்.") == "ta"


def test_deterministic_stop_bypasses_llm() -> None:
    llm_called = False

    class _SpyLLM(RedactedLLMAdapter):
        @property
        def is_enabled(self) -> bool:
            return True

        def classify_redacted(self, **_kw):  # type: ignore[override]
            nonlocal llm_called
            llm_called = True
            return None

    engine = MultilingualConversationEngine(llm_adapter=_SpyLLM(Settings(app_env="test")))
    for phrase in ("STOP", "stop", "stop bhejna band karo"):
        res = engine.analyze_turn(phrase, ConversationContext())
        assert res.intent == IntentType.OPT_OUT
        assert res.source == "deterministic_opt_out"
        assert res.confidence == 1.0
    assert llm_called is False


def test_pii_never_enters_llm_prompt() -> None:
    prompt = build_pii_safe_prompt(
        utterance="Call me at 9876543210, Flat 302, Shanti Apartments, Sector 21",
        reason_code="ADDRESS_ISSUE",
        active_language="en",
        recent_turns=[{"role": "customer", "text": "My mobile is +91 9123456789"}],
    )
    serialized = str(prompt)
    assert "9876543210" not in serialized
    assert "9123456789" not in serialized
    assert "Shanti Apartments" not in serialized


def test_missing_address_details_not_invented_and_triggers_clarification() -> None:
    engine = MultilingualConversationEngine()
    ctx = ConversationContext(reason_code="ADDRESS_ISSUE")
    res = engine.analyze_turn("Address galat hai, pincode 400021", ctx)
    assert res.intent == IntentType.ADDRESS_CORRECTION
    assert res.entities.house_number is None
    assert res.entities.landmark is None
    assert res.entities.city is None
    assert res.entities.pincode == "400021"
    assert res.needs_clarification is True
    assert "house_number" in res.missing_fields
    assert "landmark" in res.missing_fields
    assert res.clarification_question is not None


def test_low_confidence_triggers_clarification_and_escalation() -> None:
    engine = MultilingualConversationEngine()
    res = engine.analyze_turn("hmm maybe later idk", ConversationContext())
    assert res.intent == IntentType.OTHER
    assert res.confidence < 0.70
    assert res.needs_clarification is True
    assert res.escalate_to_human is True
    assert res.clarification_question is not None


def test_multiturn_invalid_pincode_correction_and_sunday_clarification() -> None:
    engine = MultilingualConversationEngine()

    # 1. Invalid 5-digit pincode -> correction -> confirmation
    ctx = ConversationContext(reason_code="ADDRESS_ISSUE")
    r1 = engine.analyze_turn(
        "Address galat hai. Flat 302, Shanti Apartments, Sector 21, SBI ATM ke paas, pincode 41102",
        ctx,
    )
    assert r1.intent == IntentType.ADDRESS_CORRECTION
    assert r1.entities.pincode == "41102"
    assert r1.entities.pincode_format_valid is False
    assert r1.needs_clarification is True

    r2 = engine.analyze_turn("Sorry, 411021 hai", ctx)
    assert r2.intent == IntentType.ADDRESS_CORRECTION
    assert r2.entities.address_line1 == "Flat 302, Shanti Apartments, Sector 21"
    assert r2.entities.landmark == "SBI ATM"
    assert r2.entities.pincode == "411021"
    assert r2.entities.pincode_format_valid is True
    assert r2.needs_clarification is False

    r3 = engine.analyze_turn("Haan sahi hai", ctx)
    assert r3.sub_intent == "confirmation_yes"

    # 2. Sunday collision on reschedule (2026-12-26 Saturday IST + 1 day = Sunday 2026-12-27)
    ref_sat = datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc)
    r_sun = engine.analyze_turn("Deliver tomorrow evening please", ConversationContext(), reference_utc=ref_sat)
    assert r_sun.intent == IntentType.RESCHEDULE
    assert r_sun.needs_clarification is True
    assert r_sun.clarification_question is not None and "Sunday" in r_sun.clarification_question


def test_evaluate_all_300_sample_conversations() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    report = evaluate_sample_conversations(repo_root / "sample_conversations.jsonl")

    assert report["total_conversations"] == 300
    assert report["classification"]["accuracy"] >= 0.98
    assert report["language_id"]["accuracy"] >= 0.95

    ext = report["extraction"]
    assert ext["reattempt_both_correct"] == ext["reattempt_total"]
    assert ext["address_all_correct"] == ext["address_total"]
    assert ext["invalid_pincode_rejected"] == ext["invalid_pincode_total"] == 11
    assert ext["confirmation_correct"] == ext["confirmation_total"]
