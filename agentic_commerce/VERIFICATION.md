# Verification — best-effort ReAct version 3

Local Python 3.12 checks:
- 54 tests pass; two live Neo4j tests are skipped without TEST_NEO4J.
- Includes nine new confidence/recovery/logging tests and updated expectations for advisory gates.
- Actual Pydantic AI FunctionModel tests cover tool selection and intentional unknown-tool retry
  exhaustion, with recovery to real fixture-backed candidates.
- Eight deterministic smoke scenarios pass, including unsupported storage -> low_confidence,
  impossible budget -> no_match, and explicit constraint conflicts -> no_match.
- Notebook code is executed sequentially with Python top-level await in smoke mode. This is not
  a Kaggle-hosted run or a live Qwen/Tev benchmark.

Full Qwen3/Tev inference has not been verified in this environment. Live model quality and confidence
threshold calibration remain user-side Kaggle evaluation. No calibrated probability claim is made.
Historical v2 Neo4j import/traversal integration passed two tests. Neo4j import/schema are unchanged;
the v3 change targets orchestration, advisory scoring, attribute filtering and logs.

Evidence: outputs/v3_tests.txt, outputs/smoke_evaluation.json and outputs/v3_notebook_smoke.txt.
Old reports are historical and should not be interpreted as new live-model verification.
