"""Build a self-contained v4 Kaggle notebook; no services or model downloads."""
from pathlib import Path
import base64
import ast
import hashlib
import io
import json
import zipfile
import nbformat as nbf

ROOT = Path(__file__).resolve().parent
PATH = ROOT / "Agentic_Commerce_Kaggle.ipynb"
nb = nbf.v4.new_notebook(metadata={"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"}})


def md(text): nb.cells.append(nbf.v4.new_markdown_cell(text))
def code(text): nb.cells.append(nbf.v4.new_code_cell(text))


md("""# Agentic commerce · Independent basket discovery

The default basket demonstration uses shared deterministic routing and simulated providers.
Structured requests make zero generative calls. It does not connect to Zepto or place orders.
Optional Gemma setup is explicit and Kaggle-only; validation is off by default.
Set ENGINE to legacy to run the retained v4 experiment described below.

Taxonomy supplies semantic suggestions. Qwen3 1.7B can infer search meaning when no category fits.
Gate A uses CLM-8B and permits at most two targeted seed repairs; Gate B reports relevance.
Explicit filters stay enforced. Unspecified filters remain empty. Region is IN; prices are INR.

**Live setup:** fresh Kaggle session, Internet enabled, two T4 GPUs. Downloads happen only when
you execute live setup. CLM/vLLM runs in a separate environment; GPU models swap between phases.
This costs startup latency, especially during repair. The supplied notebook has no claimed live results.

**Data:** 40 synthetic shoppers, 1,400 seller agents, 13,600 offers, 1,062 taxonomy leaves.
The 1,000 additional leaves each have ten offers. All offers and historical reviews are fictional.
Smoke mode uses deterministic doubles, not semantic-model intelligence.""")
code("""import os
from pathlib import Path
MODE = os.environ.get('COMMERCE_MODE', 'smoke')
ENGINE = os.environ.get('COMMERCE_ENGINE', 'basket')
assert ENGINE in ('basket', 'legacy')
assert MODE in ('live', 'smoke')
BASE = Path('/kaggle/working') if Path('/kaggle/working').exists() else Path.cwd()
PROJECT = BASE / 'agentic_commerce_v4'
RUNTIME = BASE / 'commerce_runtime_v4'
CLM_MODEL = 'clm-latest'  # Contrastive-LM/CLM-v0.1-8B reference head
EMBEDDING_DEVICE = 'cpu'
print('Mode:', MODE, '| Project:', PROJECT)
""")
md("## Unpack verified source and fixtures")

buffer = io.BytesIO()
excluded = {'cache', 'outputs', '__pycache__', '.pytest_cache', 'runtime', 'data_with_embeddings', '.ipynb_checkpoints'}
with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as bundle:
    for path in sorted(ROOT.rglob('*')):
        rel = path.relative_to(ROOT)
        if not path.is_file() or any(x in excluded for x in rel.parts): continue
        if path.suffix == '.ipynb' or path.name in {'CHECKSUMS.json', 'build_notebook.py'}: continue
        info = zipfile.ZipInfo(rel.as_posix(), date_time=(2026, 10, 11, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        bundle.writestr(info, path.read_bytes())
payload = buffer.getvalue()
code(f"""import base64, hashlib, io, zipfile, json
PAYLOAD_B64 = '{base64.b64encode(payload).decode()}'
EXPECTED_SHA256 = '{hashlib.sha256(payload).hexdigest()}'
payload = base64.b64decode(PAYLOAD_B64)
assert hashlib.sha256(payload).hexdigest() == EXPECTED_SHA256
PROJECT.mkdir(parents=True, exist_ok=True)
with zipfile.ZipFile(io.BytesIO(payload)) as bundle:
    entries = []
    for item in bundle.infolist():
        destination = (PROJECT / item.filename).resolve()
        if not destination.is_relative_to(PROJECT.resolve()): raise ValueError('Unsafe archive path')
        content = bundle.read(item)
        if destination.exists() and destination.read_bytes() != content:
            raise RuntimeError(f'Preserving edited file: {{destination}}. Choose a new PROJECT directory.')
        entries.append((destination, content))
    for destination, content in entries:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)
(PROJECT / 'outputs').mkdir(exist_ok=True)
print('Verified and unpacked', len(entries), 'files.')
""")
md("## Install application dependencies without replacing Kaggle's PyTorch stack")
code("""import subprocess, sys, importlib.metadata
RUNTIME.mkdir(parents=True, exist_ok=True)
pins = []
for package in ('torch', 'torchvision', 'torchaudio'):
    try: pins.append(f'{package}=={importlib.metadata.version(package)}')
    except importlib.metadata.PackageNotFoundError: pass
constraints = RUNTIME / 'kaggle-stack.txt'
constraints.write_text(chr(10).join(pins))
requirements = PROJECT / ('requirements.txt' if MODE == 'live' else 'requirements-smoke.txt')
subprocess.run([sys.executable, '-m', 'pip', 'install', '-r', str(requirements), '-c', str(constraints)], check=True)
if str(PROJECT) not in sys.path: sys.path.insert(0, str(PROJECT))
from IPython.display import display
print('Preserved stack:', pins)
""")
md("""## Start dedicated services (live mode only)

CLM uses Qwen3-8B pooling through vLLM on both T4s, float16, plus a CPU projection head.
The shopper remains Qwen3 1.7B in Ollama. Service startup and a typed CLM probe fail visibly.
Weights, virtual environments and database files stay outside the exported project.
Smoke does not install CLM, start services, or download weights.""")
code("""from commerce.runtime import initialize_kaggle_runtime, stop_services
RUN_BASKET_LIVE_SETUP = False
if ENGINE == 'basket':
    if MODE == 'live' and RUN_BASKET_LIVE_SETUP:
        from commerce.discovery.runtime import initialize_kaggle
        runtime_metadata = await initialize_kaggle(RUNTIME, model='gemma4:e4b', download=True)
        display(runtime_metadata)
    else:
        print('BASKET: no models or CLM provisioned; provider responses are simulated.')
elif MODE == 'live':
    import torch
    assert torch.cuda.device_count() >= 2, 'Select two T4 GPUs for this runtime configuration.'
    await initialize_kaggle_runtime(PROJECT, RUNTIME)
else:
    print('SMOKE: no model downloads or external services.')
""")
md("## Model-free per-line basket discovery")
code("""if ENGINE == 'basket':
    from basket_demo import main as run_basket_demo
    basket_results = await run_basket_demo()
    display(basket_results)
    assert all(row['status'] == 'matched' for row in basket_results)
    assert all(not any(row['model_calls'].values()) for row in basket_results)
    (PROJECT / 'outputs' / 'basket_results.json').write_text(json.dumps(basket_results, indent=2))
""")
legacy_start = len(nb.cells)
md("## Inspect the graph and build the agent")
code("""from commerce.factory import build
from commerce.models import Request, Filters
agent = build(PROJECT, mode=MODE, embedding_device=EMBEDDING_DEVICE, classifier_model=CLM_MODEL)
display(json.loads((PROJECT / 'data/manifest.json').read_text()))
print('Encoder:', agent.index.encoder.name, '| Classifier:', agent.judge.name)
print('Products:', len(agent.index.products), '| Taxonomy leaves:', len(agent.taxonomy.leaves))
display(agent.taxonomy.lookup('silicone pans for baking cakes'))
""")
md("""## Run a shopping request

For `iPhone refurbished`, price, color and exact model remain unspecified. Features rank results;
explicit filters exclude mismatches. A supplied category_id is fixed. Without a suitable taxonomy
selection the seed may search by inferred text across existing categories.""")
code("""QUERY = 'iPhone refurbished'
REQUEST_FILTERS = {}  # e.g. {'color': 'white', 'max_price': 60000}
request = Request(user_id='user_demo', query=QUERY, filters=Filters(**REQUEST_FILTERS), top_k=10)
result = await agent.run(request)
print(result.status, result.message)
display(result.seed.model_dump(exclude={'embedding'}) if result.seed else None)
display([r.model_dump(exclude={'description', 'policies'}) for r in result.results])
""")
md("""## Inspect repair and confidence evidence

Gate A threshold is 0.6; two repairs maximum. The model proposes patches and code enforces
field scope and explicit requirements. Exhaustion returns eligible low-confidence results.
Unavailable classifiers are reported, never given fabricated scores. Gate B does not retry.""")
code("""for event in result.trace:
    if event['stage'] in ('gate_a', 'seed_repair', 'gate_b', 'warning', 'completion'): display(event)
print('Repairs:', agent.last_state.seed_repairs, '| Locked seed:', agent.last_state.seed_hash)
print('Trace log:', result.log_path)
""")
md("""## Optional Kaggle evaluation

Includes semantic paraphrases, expanded categories, taxonomy misses, explicit filters and no-match.
Smoke validates orchestration only. Inspect live relevance and repair traces; scores are uncalibrated.
Failure/retry edge cases are exercised deterministically by the regression suite below.""")
code("""RUN_EVALUATION = False
if RUN_EVALUATION:
    from evaluate import evaluate
    evaluation = await evaluate(agent)
    (PROJECT / 'outputs' / f'{MODE}_evaluation.json').write_text(json.dumps(evaluation, indent=2))
    display({k: v for k, v in evaluation.items() if k != 'results'})
""")
md("## Run model-free regression tests (optional live Neo4j checks are separate)")
legacy_end = len(nb.cells) - 1
code("""RUN_TESTS = True
RUN_NEO4J_TESTS = False
if RUN_TESTS:
    test_env = dict(os.environ)
    test_env.pop('TEST_NEO4J', None)
    if MODE == 'live' and RUN_NEO4J_TESTS: test_env['TEST_NEO4J'] = '1'
    check = subprocess.run([sys.executable, '-m', 'pytest', '-q'], cwd=PROJECT, env=test_env,
                           text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    print(check.stdout)
    (PROJECT / 'outputs' / 'regression.txt').write_text(check.stdout)
    assert check.returncode == 0
""")
md("## Export results; optionally persist live graph embeddings")
code("""import shutil
if ENGINE == 'legacy':
    (PROJECT / 'outputs' / f'{MODE}_result.json').write_text(result.model_dump_json(indent=2))
EXPORT_GRAPH_EMBEDDINGS = False
if ENGINE == 'legacy' and MODE == 'live' and EXPORT_GRAPH_EMBEDDINGS:
    export_root = PROJECT / 'outputs' / 'data_with_embeddings'
    shutil.copytree(PROJECT / 'data', export_root, dirs_exist_ok=True)
    agent.index.persist_embeddings(export_root)
from IPython.display import FileLink
archive = shutil.make_archive(str(BASE / f'commerce_v4_{MODE}_outputs'), 'zip', PROJECT / 'outputs')
display(FileLink(archive))
""")
md("## Stop owned services when finished")
code("""STOP_SERVICES = False
if STOP_SERVICES:
    if ENGINE == 'legacy': agent.graph.close()
    if MODE == 'live': stop_services(RUNTIME)
""")
md("""See README.md and ARCHITECTURE.md for interfaces, limits and scoring. VERIFICATION.md
distinguishes local software tests from live Kaggle validation. The integrated marketplace uses
the shared code but authoritative Supabase inventory; it never searches these CSV fixtures.

CLM setup reference: https://github.com/Contrastive-LM/CLM
Model reference: https://huggingface.co/Contrastive-LM/CLM-v0.1-8B""")
for i, cell in enumerate(nb.cells):
    cell['id'] = f'commerce-v4-{i:02}'
    if cell.cell_type == 'code':
        if legacy_start <= i < legacy_end:
            import textwrap
            cell.source = "if ENGINE == 'legacy':\n" + textwrap.indent(cell.source, '    ')
        compile(cell.source, f'notebook-cell-{i}', 'exec', flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
nbf.validate(nb)
nbf.write(nb, PATH)
# Update the existing manifest and include newly added source/data artifacts.
paths = set(json.loads((ROOT / 'CHECKSUMS.json').read_text()))
paths.update(p.relative_to(ROOT).as_posix() for p in ROOT.rglob('*')
             if p.is_file() and not any(x in excluded for x in p.relative_to(ROOT).parts)
             and p.name != 'CHECKSUMS.json')
hashes = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
          for name in sorted(paths) if (ROOT / name).is_file()}
(ROOT / 'CHECKSUMS.json').write_text(json.dumps(hashes, indent=2) + '\n')
print(PATH.name, PATH.stat().st_size, 'bytes;', len(hashes), 'checksums')
