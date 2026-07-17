# Appendix B — UAT script

> Master plan: [`../master_plan.md`](../master_plan.md)

Reproducible 4-step manual test for Streamlit UI. Operator runs after PR merge ([Step 2.3](../archive/plans/phase-2-calculator.md#step-23-manual-uat-m1--operator-drives-the-calculator-ui) and [Step 3.2b](../archive/plans/phase-3-reproducibility.md#step-32b-uat-m2-against-iteration-2-calculator)), accessing UI at `http://localhost:8501` (locally or via SSH tunnel from VPS).

| # | Action | Expected |
|---|---|---|
| 1 | Enter `7` and `5`; click "+" | Result shows `12` |
| 2 | Enter `7` and `5`; click "−" | Result shows `2` |
| 3 | Enter `7` and `5`; click "×" | Result shows `35` |
| 4 | Enter `7` and `0`; click "÷" | Clear error message, no stack trace, no blank screen |

**Pass:** all 4 expected outputs match.
**Fail:** any expected output mismatched.

UX gripes (font, layout, error styling) are recorded for V2 backlog but do NOT fail M1/M2 on aesthetic grounds.
