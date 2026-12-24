#!/usr/bin/env python3
"""Build demo/index.html from demo/_template.html + evidence/*.json (single file, no deps)."""
from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main() -> int:
    ev = json.loads((HERE / "evidence" / "run_receipt.json").read_text(encoding="utf-8"))
    tb = ev["token_breakdown"]

    evidence = {
        "generated_at_utc": ev["generated_at_utc"],
        "run_tag": ev["run_tag"],
        "model": ev["model"],
        "provider": ev["provider"],
        "tokenizer": ev["tokenizer"],
        "release": ev["release"],
        "ground_truth": ev["ground_truth"],
        "oracle_receipt": {
            "verdict": ev["oracle_receipt"]["verdict"],
            "score": ev["oracle_receipt"]["score"],
            "issues": ev["oracle_receipt"]["issues"],
            "fix_summary": ev["oracle_receipt"]["fix_summary"],
        },
        "runs": {
            k: {
                "version": v["version"],
                "agent_name": v["agent_name"],
                "trace_id": v["trace_id"],
                "conversation_id": v["conversation_id"],
                "outcome": v["outcome"],
                "ground_truth_check": v["ground_truth_check"],
                "final_answer": v["final_answer"],
                "totals": v["totals"],
                "steps": v["steps"],
            }
            for k, v in ev["runs"].items()
        },
        "deltas": ev["deltas"],
        "token_breakdown": {
            "definitions": tb["definitions"],
            "totals": tb["totals"],
            "counterfactual_v1_with_compact_card": tb["counterfactual_v1_with_compact_card"],
        },
    }

    tpl = (HERE / "docs" / "_template.html").read_text(encoding="utf-8")
    out = tpl.replace("/*__EVIDENCE_JSON__*/{}", json.dumps(evidence, ensure_ascii=False, separators=(",", ":")))
    dest = HERE / "docs" / "index.html"
    dest.write_text(out, encoding="utf-8")
    print(f"wrote {dest} ({len(out):,} chars)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
