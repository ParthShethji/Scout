# Agentic commerce v4: semantic discovery lab

Open `Agentic_Commerce_Kaggle.ipynb` in a fresh Kaggle session with Internet and
two T4 GPUs. Run cells in order. The notebook includes all source and synthetic
CSV fixtures; no separate dataset attachment is needed. Live setup downloads
Qwen3 1.7B, the CLM Qwen3-8B backbone/head, and embedding/reranking models on Kaggle.
Live model quality and two-T4 startup are not certified by local smoke tests.

Cell 7 calls `initialize_kaggle_runtime`: it reuses a verified `clm-env`, repairs
missing pip with `virtualenv --no-download`, and installs the classifier lock
only when package versions or `pip check` require it. The small virtualenv
bootstrap tool is installed if missing. Inherited `PYTHONPATH`/`PYTHONHOME` are
removed for subprocesses; Kaggle's notebook PyTorch/CUDA stack is untouched.
Existing Ollama weights are reused. The CLM probe must succeed before setup
reports success, and its GPU processes are released back to the shopper phase
even when the probe fails. Installation diagnostics are in
`commerce_runtime_v4/clm-install.log`; classifier logs are `clm-encoder.log` and
`clm-api.log` in that directory.

The classifier lock targets Linux Python 3.13 and pins vLLM 0.11.0, Transformers
4.57.3, huggingface-hub 0.36.0 and tokenizers 0.22.1. Regenerate it from
`requirements-clm-runtime.txt` using the command recorded in the lock header;
never patch it at runtime. Dependency resolution is validated separately from
live GPU execution. When replacing an older notebook in an existing session,
use a new `PROJECT` directory if unpacking detects changed source; keep `RUNTIME`
to reuse installed dependencies and cached models.

The agent uses taxonomy as semantic guidance, can infer search meaning when no
category fits, and automatically repairs low-confidence Gate A fields twice at
most. CLM-8B judges; Qwen3 1.7B generates. No user clarification is required.

```python
from commerce.factory import build
from commerce.models import Request, Filters
agent = build('.', mode='smoke')
result = await agent.run(Request(query='iPhone refurbished', filters=Filters(), top_k=10))
```

No price, color or exact model is assumed in this example. Explicit filters are
enforced. Feature targets remain soft and missing features are reported. Region
is always IN; prices use INR. Legacy constraint names remain accepted on input.

## Local model-free verification

Use Python 3.12. From this directory:

```sh
python -m pip install -r requirements-smoke.txt
python -m pytest -q
python run_demo.py --mode smoke
python evaluate.py --mode smoke
```

Smoke uses a scripted controller, regex parser, lexical embeddings and fake
classifier. It tests software behavior, not live semantic/model accuracy.
Neo4j tests remain opt-in via TEST_NEO4J. Do not use an application graph for tests.

## Data and notebook regeneration

The default taxonomy has 1,062 leaves under 30 parents. Existing 3,600 offers are
preserved; 1,000 additional leaves have ten offers each, giving 13,600 offers and
1,400 seller-agent identities. All data, prices and reviews are fictional.
The new product types are curated in commerce/catalog_expansion.py.

```sh
python -m commerce.data_v2 --root data
python -m pip install nbformat==5.10.4
python build_notebook.py
```

The builder embeds current source/data, clears notebook outputs, and updates
CHECKSUMS.json. Existing historical outputs remain historical. Custom taxonomy
files can be passed with --taxonomy; graph import uses stable IDs and MERGE.
Regenerating with fewer categories does not delete old Neo4j nodes: use a fresh
dedicated demonstration graph for a replacement dataset.

## Integration

The repository-root marketplace shares this discovery implementation but uses
authoritative Supabase listings. It never substitutes this CSV catalog. An
explicit additive fixture loader is available as `python -m marketplace.expanded_seed`
from the repository root; it is not run automatically. See ../docs/integration.md.

ARCHITECTURE.md documents behavior and scoring. VERIFICATION.md distinguishes
historical results from current validation. LEGACY_PIPELINE.md describes only
the opt-in old strict engine, not the v4 ReAct runtime.
