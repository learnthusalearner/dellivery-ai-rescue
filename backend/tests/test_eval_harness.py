import json
from pathlib import Path

from eval.run_eval import run_evaluation


def test_full_300_conversation_evaluation_harness(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    results = run_evaluation(repo_root / "sample_conversations.jsonl", output_dir=tmp_path)

    assert results["total_conversations"] == 300
    assert set(results["language_breakdown"].keys()) == {"en", "hi", "hinglish", "ta"}
    assert results["classification"]["macro_f1"] >= 0.98
    assert results["execution"]["resolution_action_accuracy"]["total"] == 300
    assert results["execution"]["escalation_accuracy"]["total"] == 21
    assert results["execution"]["stop_compliance"]["total"] == 15
    assert results["execution"]["no_promise_violations"] == 0

    # Verify generated artifacts exist and are valid JSON / Markdown
    assert (tmp_path / "evaluation_report.md").exists()
    assert (tmp_path / "evaluation_results.json").exists()
    assert (tmp_path / "evaluation_failed_cases.json").exists()

    parsed = json.loads((tmp_path / "evaluation_results.json").read_text(encoding="utf-8"))
    assert parsed["total_conversations"] == 300
