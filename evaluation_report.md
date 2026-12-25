# Dellivery NDR Rescue Pilot — Evaluation Report

- **Dataset:** `sample_conversations.jsonl` (**300** conversations, 0 skipped)
- **Pipeline Evaluated:** `MultilingualConversationEngine` + `DeterministicResolutionEngine` + migrated SQLite DB + deterministic TMS fixture (zero repeated live sandbox writes).

## 1. Aggregate Metrics

| Metric | Score | Details |
| :--- | :---: | :--- |
| **Intent Classification Accuracy** | **100.00%** | Macro F1: **100.00%** |
| **Date Extraction Accuracy** | **100.00%** | 97/97 |
| **Slot Extraction Accuracy** | **100.00%** | 97/97 |
| **Pincode Extraction Accuracy** | **100.00%** | 55/55 |
| **Invalid Pincode Rejection** | **100.00%** | 11/11 |
| **Resolution Action Accuracy** | **100.00%** | 300/300 |
| **Escalation Accuracy (`no_reply`)** | **100.00%** | 21/21 (1 reminder then ops) |
| **STOP Compliance (`opt_out`)** | **100.00%** | 15/15 (suppressed + TMS opt-out) |
| **No-Promise Violations** | **0** | Must be 0 |

## 2. Per-Intent Precision, Recall & F1

| Gold Action | Support | Precision | Recall | F1 |
| :--- | :---: | :---: | :---: | :---: |
| `reattempt` | 97 | 1.0000 | 1.0000 | 1.0000 |
| `address_update` | 55 | 1.0000 | 1.0000 | 1.0000 |
| `prepaid` | 31 | 1.0000 | 1.0000 | 1.0000 |
| `rto` | 26 | 1.0000 | 1.0000 | 1.0000 |
| `no_reply` | 21 | 1.0000 | 1.0000 | 1.0000 |
| `close_politely` | 20 | 1.0000 | 1.0000 | 1.0000 |
| `redirect` | 18 | 1.0000 | 1.0000 | 1.0000 |
| `no_promise` | 17 | 1.0000 | 1.0000 | 1.0000 |
| `opt_out` | 15 | 1.0000 | 1.0000 | 1.0000 |

## 3. Language-Wise Performance Breakdown

| Language | Conversations | Classification Acc | Extraction Acc | Resolution Acc |
| :--- | :---: | :---: | :---: | :---: |
| `en` | 94 | 100.00% | 100.00% (52 cases) | 100.00% |
| `hi` | 69 | 100.00% | 100.00% (27 cases) | 100.00% |
| `hinglish` | 88 | 100.00% | 100.00% (49 cases) | 100.00% |
| `ta` | 49 | 100.00% | 100.00% (24 cases) | 100.00% |

## 4. Error Breakdown (Classification vs. Extraction vs. Execution)

- **Classification Errors:** 0
- **Extraction Errors:** 0
- **Execution Errors:** 0

All 300 conversations passed classification, extraction, and end-to-end resolution checks with zero errors.

## 5. Recommended Improvements (Beyond Synthetic Pilot Dataset)

1. **Real-World Utterance Diversity:** `sample_conversations.jsonl` uses structured, clean templates. In live production traffic, customers will use typos, voice-note transcripts, partial addresses across 3–4 messages, and regional dialects (e.g., Tanglish, Marathi, Bengali). Enable the PII-redacted LLM fallback (`LLM_PROVIDER=openai|gemini`) for low-confidence turns (`< 0.70`).
2. **Absolute Calendar Dates & Relative Weekdays:** Extend date extraction to support explicit dates (`28 Dec`, `28/12`) and weekday names (`Monday`, `somvaar`, `திங்கள்`) in addition to `today`/`tomorrow`/`day after tomorrow`.
3. **Multi-Turn Slot Merging for Reschedule:** Support split turns where Turn 1 provides only the day (`kal`) and Turn 2 provides only the slot (`shaam`), mirroring our multi-turn address pincode merge.
4. **Shadow Evaluation on Production Traffic:** Continuously sample anonymized production conversations into a growing regression set so precision/recall are tracked against real customer drift.
