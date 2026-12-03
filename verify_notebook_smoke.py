"""Execute rebuilt notebook in smoke mode with already installed dependencies."""
import ast
import asyncio
import hashlib
import inspect
import json
import os
from pathlib import Path
import subprocess
import tempfile
import nbformat

source = Path(__file__).resolve().parent / 'agentic_commerce'
notebook = nbformat.read(source / 'Agentic_Commerce_Kaggle.ipynb', as_version=4)
nbformat.validate(notebook)
for name, digest in json.loads((source / 'CHECKSUMS.json').read_text()).items():
    assert hashlib.sha256((source / name).read_bytes()).hexdigest() == digest, name
target = Path(tempfile.mkdtemp(prefix='commerce-v4-notebook-'))
os.chdir(target)
os.environ['COMMERCE_MODE'] = 'smoke'
os.environ.pop('TEST_NEO4J', None)
original_run = subprocess.run
skipped_installs = []


def run(command, *args, **kw):
    if isinstance(command, list) and command[1:3] == ['-m', 'pip']:
        skipped_installs.append(command)
        return subprocess.CompletedProcess(command, 0)
    return original_run(command, *args, **kw)


async def main():
    subprocess.run = run
    namespace = {'__name__': '__main__'}
    executed = 0
    try:
        for index, cell in enumerate(notebook.cells):
            if cell.cell_type != 'code': continue
            code = compile(cell.source, f'notebook-cell-{index}', 'exec', flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
            value = eval(code, namespace)
            if inspect.isawaitable(value): await value
            executed += 1
        if namespace['ENGINE'] == 'basket':
            results = namespace['basket_results']
            assert len(results) == 3 and all(r['status'] == 'matched' for r in results)
            assert all(not any(r['model_calls'].values()) for r in results)
            status = 'basket_matched'
        else:
            result = namespace['result']
            assert result.results and all(r.region == 'IN' for r in result.results)
            status = result.status
        extracted = namespace['PROJECT']
        for file in extracted.rglob('*'):
            if file.is_file() and file.relative_to(extracted).parts[0] not in {'outputs', 'cache', '__pycache__', '.pytest_cache'}:
                rel = file.relative_to(extracted)
                if '__pycache__' not in rel.parts:
                    assert file.read_bytes() == (source / rel).read_bytes(), rel
        print(json.dumps(dict(notebook='verified', code_cells=executed, result=status,
            skipped_installs=len(skipped_installs), extracted=str(extracted))))
    finally:
        subprocess.run = original_run


asyncio.run(main())
