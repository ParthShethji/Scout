"""Explicit Kaggle-only model setup; structured discovery does not require it."""
from pathlib import Path

import httpx


async def model_metadata(model, base_url='http://127.0.0.1:11434'):
    async with httpx.AsyncClient(timeout=15) as client:
        version = await client.get(base_url + '/api/version')
        version.raise_for_status()
        tags = await client.get(base_url + '/api/tags')
        tags.raise_for_status()
        show = await client.post(base_url + '/api/show', json={'model': model})
        show.raise_for_status()
        body = show.json()
        if 'completion' not in body.get('capabilities', []):
            raise ValueError('Selected model does not advertise completion support')
        entry = next((m for m in tags.json().get('models', []) if m.get('name') == model), None)
        if entry is None:
            raise ValueError('Selected model is not installed')
        return dict(model=model, digest=entry.get('digest'), runtime_version=version.json().get('version'),
                    details=body.get('details'), capabilities=body.get('capabilities'), keep_alive='10m')


async def initialize_kaggle(root, *, model='gemma4:e4b', download=False):
    if not Path('/kaggle/working').is_dir() or not download:
        raise ValueError('Model setup requires explicit download=True inside Kaggle')
    import asyncio
    import torch
    if torch.cuda.device_count() < 2:
        raise ValueError('Select two T4 GPUs for the target benchmark')
    from commerce.runtime import start_ollama
    memory = [dict(device=i, free_bytes=torch.cuda.mem_get_info(i)[0], total_bytes=torch.cuda.mem_get_info(i)[1])
              for i in range(torch.cuda.device_count())]
    await asyncio.to_thread(start_ollama, root, models=(model,))
    return dict(**await model_metadata(model), gpu_memory_before=memory,
                validation='off', classifier_loaded=False)
