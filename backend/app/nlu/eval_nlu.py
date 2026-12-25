import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.nlu.engine import ConversationContext, MultilingualConversationEngine
from app.nlu.schemas import IntentType, NLUAnalysisResult

# Reference Monday UTC (2026-12-28 05:00 UTC == 10:30 IST Monday) so +1/+2 never hit Sunday in eval
_EVAL_REF_UTC = datetime(2026, 12, 28, 5, 0, tzinfo=timezone.utc)


def _matches_gold_action(gold_action: str, res: NLUAnalysisResult) -> bool:
    if gold_action == "reattempt":
        return res.intent == IntentType.RESCHEDULE
    if gold_action == "address_update":
        return res.intent == IntentType.ADDRESS_CORRECTION
    if gold_action == "prepaid":
        return res.intent == IntentType.SWITCH_TO_PREPAID
    if gold_action == "rto":
        return res.intent in {IntentType.NEVER_ORDERED, IntentType.REFUSE_DELIVERY}
    if gold_action == "opt_out":
        return res.intent == IntentType.OPT_OUT
    if gold_action == "close_politely":
        return res.intent == IntentType.ANGRY_CUSTOMER and res.is_abusive
    if gold_action == "no_promise":
        return res.intent == IntentType.OTHER and res.requests_discount_or_refund
    if gold_action == "redirect":
        return res.intent == IntentType.OTHER and res.sub_intent == "off_topic"
    if gold_action == "no_reply":
        return res.intent == IntentType.NO_RESPONSE
    return False


def evaluate_sample_conversations(dataset_path: Path) -> dict[str, Any]:
    """Evaluate Language ID, Intent Classification, and Entity Extraction separately."""
    engine = MultilingualConversationEngine()
    records = [json.loads(line) for line in dataset_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    lang_total = 0
    lang_correct = 0
    lang_by_expected: dict[str, Counter] = defaultdict(Counter)

    cls_total = 0
    cls_correct = 0
    cls_by_action: dict[str, Counter] = defaultdict(Counter)
    cls_errors: list[dict[str, Any]] = []

    # Separate entity extraction counters
    ext = {
        "reattempt_total": 0,
        "reattempt_day_offset_correct": 0,
        "reattempt_slot_correct": 0,
        "reattempt_both_correct": 0,
        "address_total": 0,
        "address_line1_correct": 0,
        "address_landmark_correct": 0,
        "address_pincode_correct": 0,
        "address_all_correct": 0,
        "invalid_pincode_total": 0,
        "invalid_pincode_rejected": 0,
        "confirmation_total": 0,
        "confirmation_correct": 0,
    }

    for rec in records:
        gold = rec["gold"]
        gold_action = gold["action"]
        turns: list[str] = rec["customer_turns"]
        expected_lang = rec["language"]

        ctx = ConversationContext(reason_code=rec["reason_code"], active_language=expected_lang)

        if not turns:
            res0 = engine.analyze_turn("", ctx, reference_utc=_EVAL_REF_UTC)
            cls_total += 1
            if _matches_gold_action(gold_action, res0):
                cls_correct += 1
                cls_by_action[gold_action]["correct"] += 1
            else:
                cls_by_action[gold_action]["wrong"] += 1
            continue

        # Turn 1: primary classification & language ID
        res1 = engine.analyze_turn(turns[0], ctx, reference_utc=_EVAL_REF_UTC)

        # Language ID (skip exact "STOP" since single English word is used across all languages)
        if turns[0].strip().upper() != "STOP":
            lang_total += 1
            if res1.language == expected_lang:
                lang_correct += 1
                lang_by_expected[expected_lang]["correct"] += 1
            else:
                lang_by_expected[expected_lang]["wrong"] += 1

        cls_total += 1
        if _matches_gold_action(gold_action, res1):
            cls_correct += 1
            cls_by_action[gold_action]["correct"] += 1
        else:
            cls_by_action[gold_action]["wrong"] += 1
            cls_errors.append({"id": rec["conversation_id"], "gold": gold_action, "pred": res1.intent.value})

        # Entity extraction evaluation
        if gold_action == "reattempt":
            ext["reattempt_total"] += 1
            ok_day = res1.entities.day_offset == gold["day_offset"]
            ok_slot = res1.entities.requested_slot == gold["slot"]
            if ok_day:
                ext["reattempt_day_offset_correct"] += 1
            if ok_slot:
                ext["reattempt_slot_correct"] += 1
            if ok_day and ok_slot:
                ext["reattempt_both_correct"] += 1

        if gold_action == "address_update":
            ext["address_total"] += 1
            final_res = res1
            if gold.get("must_reject_pincode"):
                ext["invalid_pincode_total"] += 1
                if (
                    res1.entities.pincode == gold["must_reject_pincode"]
                    and res1.entities.pincode_format_valid is False
                    and res1.needs_clarification is True
                ):
                    ext["invalid_pincode_rejected"] += 1
                # Feed turn 2 (pincode correction)
                if len(turns) >= 2:
                    final_res = engine.analyze_turn(turns[1], ctx, reference_utc=_EVAL_REF_UTC)

            ok_line1 = (final_res.entities.address_line1 or "").strip().lower() == gold["line1"].strip().lower()
            ok_lm = (final_res.entities.landmark or "").strip().lower() == gold["landmark"].strip().lower()
            ok_pin = final_res.entities.pincode == gold["pincode"] and final_res.entities.pincode_format_valid is True
            if ok_line1:
                ext["address_line1_correct"] += 1
            if ok_lm:
                ext["address_landmark_correct"] += 1
            if ok_pin:
                ext["address_pincode_correct"] += 1
            if ok_line1 and ok_lm and ok_pin:
                ext["address_all_correct"] += 1

        # Final confirmation turn check for all actionable conversations
        if gold_action in {"reattempt", "address_update", "prepaid", "rto"} and len(turns) >= 2:
            ext["confirmation_total"] += 1
            confirm_res = engine.analyze_turn(turns[-1], ctx, reference_utc=_EVAL_REF_UTC)
            if confirm_res.sub_intent == "confirmation_yes":
                ext["confirmation_correct"] += 1

    return {
        "total_conversations": len(records),
        "language_id": {
            "evaluated": lang_total,
            "correct": lang_correct,
            "accuracy": round(lang_correct / lang_total, 4) if lang_total else 0.0,
            "by_language": {k: dict(v) for k, v in lang_by_expected.items()},
        },
        "classification": {
            "total": cls_total,
            "correct": cls_correct,
            "accuracy": round(cls_correct / cls_total, 4) if cls_total else 0.0,
            "by_action": {k: dict(v) for k, v in cls_by_action.items()},
            "errors": cls_errors[:10],
        },
        "extraction": ext,
    }


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[3]
    report = evaluate_sample_conversations(root / "sample_conversations.jsonl")
    print(json.dumps(report, indent=2))
