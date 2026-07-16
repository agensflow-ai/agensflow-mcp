"""Signature folding — the explicit `stage` dimension + backward-compat.

The backward-compat test is load-bearing: if a stage-less (live) payload
ever starts emitting the `s` key, every existing per-user policy silently
resets, because the signature string is the DB lookup key.
"""

from __future__ import annotations

from agensflow_mcp.engine.folding import fold_pretooluse_payload


def _payload(desc: str, stage: str | None = None) -> dict:
    p = {"tool_input": {"description": desc, "prompt": ""}, "effort": {"level": "medium"}}
    if stage:
        p["stage"] = stage
    return p


def test_stageless_signature_is_backward_compatible():
    sig = fold_pretooluse_payload(_payload("Fix the failing leap-year tests"))
    assert sig.stage == ""
    assert '"s"' not in sig.as_string()
    assert sig.as_string() == '{"c": 0, "e": "medium", "g": 0, "p": 0, "r": "fix", "t": 1}'


def test_stage_makes_signatures_distinct():
    desc = "Fix the failing leap-year tests"
    sigs = {st: fold_pretooluse_payload(_payload(desc, st)).as_string()
            for st in ("BUILD", "TEST", "REVIEW")}
    assert len(set(sigs.values())) == 3                  # distinct by design
    for st, s in sigs.items():
        assert f'"s": "{st}"' in s                        # carries the stage
        assert '"r": "fix"' in s                          # regime stays task-nature


def test_only_the_stage_dimension_differs():
    a = fold_pretooluse_payload(_payload("Fix the leap bug", "BUILD")).as_tuple()
    b = fold_pretooluse_payload(_payload("Fix the leap bug", "TEST")).as_tuple()
    assert a[:-1] == b[:-1]                               # all but stage identical
    assert (a[-1], b[-1]) == ("BUILD", "TEST")


def test_stage_can_come_from_tool_input():
    # The harness may put stage top-level or inside tool_input; both work.
    p = {"tool_input": {"description": "Fix the leap bug", "prompt": "", "stage": "REVIEW"},
         "effort": {"level": "medium"}}
    assert fold_pretooluse_payload(p).stage == "REVIEW"
