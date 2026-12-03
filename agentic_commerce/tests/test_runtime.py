"""Runtime bootstrap tests: no package installs, model downloads, GPUs or services."""
import asyncio
import io
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from commerce import runtime


def environment(tmp_path):
    python = tmp_path / 'clm-env/bin/python'
    python.parent.mkdir(parents=True)
    python.touch()
    lock = tmp_path / 'requirements.lock'
    lock.write_text('vllm==0.11.0\n')
    return python, lock


def test_reuses_verified_environment(tmp_path, monkeypatch):
    python, lock = environment(tmp_path)
    run = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
    monkeypatch.setattr(runtime, '_run', run)
    monkeypatch.setattr(runtime, '_dependencies_ok', lambda *args: True)
    assert runtime.ensure_clm_environment(tmp_path, lock) == python
    assert all('install' not in call.args[0] and 'virtualenv' not in call.args[0]
               for call in run.call_args_list)


@pytest.mark.parametrize('exists', [True, False])
def test_repairs_pip_without_clearing_packages(tmp_path, monkeypatch, exists):
    python, lock = environment(tmp_path)
    retained = python.parent.parent / 'lib/retained-package'
    retained.parent.mkdir()
    retained.write_text('keep')
    if not exists: python.unlink()
    calls = []
    def run(command, log, required=True):
        calls.append(command)
        broken = exists and len(calls) == 1
        return subprocess.CompletedProcess(command, int(broken), '', '')
    monkeypatch.setattr(runtime, '_run', run)
    monkeypatch.setattr(runtime, '_dependencies_ok', lambda *args: True)
    runtime.ensure_clm_environment(tmp_path, lock)
    create = next(c for c in calls if '--no-download' in c)
    assert 'virtualenv' in create and '--clear' not in create
    assert retained.read_text() == 'keep'
    assert calls[-1][1:] == ['-I', '-m', 'pip', '--version']


def test_dependency_mismatch_installs_normal_lock(tmp_path, monkeypatch):
    python, lock = environment(tmp_path)
    before = lock.read_bytes()
    run = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
    monkeypatch.setattr(runtime, '_run', run)
    monkeypatch.setattr(runtime, '_dependencies_ok', Mock(side_effect=[False, True]))
    runtime.ensure_clm_environment(tmp_path, lock)
    installs = [call.args[0] for call in run.call_args_list if 'install' in call.args[0]]
    assert installs == [[python, '-I', '-m', 'pip', 'install', '-r', lock]]
    assert lock.read_bytes() == before


def test_unresolved_dependencies_fail(tmp_path, monkeypatch):
    _, lock = environment(tmp_path)
    (tmp_path / 'clm-install.log').write_text('conflicting dependencies')
    monkeypatch.setattr(runtime, '_run', Mock(return_value=subprocess.CompletedProcess([], 0, '', '')))
    monkeypatch.setattr(runtime, '_dependencies_ok', lambda *args: False)
    with pytest.raises(RuntimeError, match='conflicting dependencies'):
        runtime.ensure_clm_environment(tmp_path, lock)


def test_pip_check_failure_is_not_healthy(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime, '_run', Mock(side_effect=[
        subprocess.CompletedProcess([], 0, '', ''),
        subprocess.CompletedProcess([], 1, '', 'conflict')]))
    assert not runtime._dependencies_ok('python', tmp_path / 'lock', tmp_path / 'log')


def test_subprocess_sanitization_and_install_failure(monkeypatch, tmp_path):
    monkeypatch.setenv('PYTHONPATH', '/injected')
    monkeypatch.setenv('PYTHONHOME', '/wrong')
    run = Mock(return_value=subprocess.CompletedProcess([], 1, 'pip output', 'ResolutionImpossible'))
    monkeypatch.setattr(subprocess, 'run', run)
    with pytest.raises(RuntimeError, match='ResolutionImpossible'):
        runtime._run(['python', '-m', 'pip'], tmp_path / 'install.log')
    env = run.call_args.kwargs['env']
    assert 'PYTHONPATH' not in env and 'PYTHONHOME' not in env
    assert env['PYTHONNOUSERSITE'] == '1'
    assert 'ResolutionImpossible' in (tmp_path / 'install.log').read_text()


def test_broken_executable_is_repairable(monkeypatch, tmp_path):
    monkeypatch.setattr(subprocess, 'run', Mock(side_effect=OSError('broken interpreter')))
    assert runtime._run(['bad-python'], tmp_path / 'log', required=False).returncode == 127


@pytest.mark.parametrize('fails', [False, True])
def test_initialization_order_and_probe_cleanup(monkeypatch, tmp_path, fails):
    from commerce import llm
    calls = []
    monkeypatch.setattr(runtime, 'ensure_clm_environment', lambda *args: calls.append('environment') or 'python')
    monkeypatch.setattr(runtime, 'start_neo4j', lambda *args: calls.append('neo4j'))
    def ollama(*args, **kwargs):
        assert kwargs['models'] == ('qwen3:1.7b',)
        calls.append('ollama')
    monkeypatch.setattr(runtime, 'start_ollama', ollama)
    monkeypatch.setattr(runtime, 'configure_kaggle_clm', lambda *args: calls.append('configure'))
    async def phase(value): calls.append(value)
    async def judge(self, state, questions):
        calls.append('probe')
        if fails: raise ValueError('classifier unavailable')
        return {'supported': 0.9}
    monkeypatch.setattr(runtime, 'activate_phase', phase)
    monkeypatch.setattr(llm.CLMJudge, 'judge', judge)
    if fails:
        with pytest.raises(RuntimeError, match='CLM classifier probe failed: classifier unavailable'):
            asyncio.run(runtime.initialize_kaggle_runtime(tmp_path, tmp_path))
    else:
        assert asyncio.run(runtime.initialize_kaggle_runtime(tmp_path, tmp_path)) == {'supported': 0.9}
    assert calls == ['environment', 'neo4j', 'ollama', 'configure', 'probe', 'shopper']


def test_cached_ollama_model_is_not_pulled(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime, 'port_open', lambda port: True)
    requests = []
    def urlopen(url, **kwargs):
        requests.append(url)
        assert isinstance(url, str) and '/api/pull' not in url
        data = {'version': '0.9.0'} if url.endswith('version') else {'models': [{'name': 'qwen3:1.7b'}]}
        return io.BytesIO(json.dumps(data).encode())
    monkeypatch.setattr(runtime.urllib.request, 'urlopen', urlopen)
    assert runtime.start_ollama(tmp_path) == '0.9.0'
    assert (tmp_path / 'model-manifest.json').exists()


def test_manager_reuse_and_classifier_failure_cleanup(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime, '_phase_manager', None)
    runtime.configure_kaggle_clm(tmp_path, tmp_path / 'python')
    manager = runtime._phase_manager
    runtime.configure_kaggle_clm(tmp_path, tmp_path / 'python')
    assert runtime._phase_manager is manager
    monkeypatch.setattr(runtime, 'post_json', lambda *args: {})
    stop = Mock()
    monkeypatch.setattr(manager, 'stop', stop)
    monkeypatch.setattr(manager, 'launch', Mock(side_effect=RuntimeError('encoder log')))
    with pytest.raises(RuntimeError, match='encoder log'): manager.activate('classifier')
    stop.assert_called_once()


def test_t4_configuration_and_child_environment(monkeypatch, tmp_path):
    monkeypatch.setenv('PYTHONPATH', '/bad')
    monkeypatch.setattr(runtime, 'port_open', lambda port: False)
    monkeypatch.setattr(runtime, 'wait_ready', lambda *args, **kwargs: None)
    post = Mock(return_value={})
    monkeypatch.setattr(runtime, 'post_json', post)
    popen = Mock(return_value=Mock(poll=lambda: 0))
    monkeypatch.setattr(subprocess, 'Popen', popen)
    manager = runtime.KaggleCLM(tmp_path, tmp_path / 'python')
    manager.activate('classifier')
    post.assert_called_once_with('http://127.0.0.1:11434/api/generate',
                                 {'model': 'qwen3:1.7b', 'keep_alive': 0})
    command = popen.call_args_list[0].args[0]
    assert command[command.index('--model') + 1] == 'Qwen/Qwen3-8B'
    assert command[command.index('--tensor-parallel-size') + 1] == '2'
    assert command[command.index('--dtype') + 1] == 'half'
    for call in popen.call_args_list:
        assert call.kwargs['env']['CUDA_VISIBLE_DEVICES'] == '0,1'
        assert 'PYTHONPATH' not in call.kwargs['env']


def test_timeout_includes_log_and_health_error(tmp_path, monkeypatch):
    log = tmp_path / 'service.log'
    log.write_text('tokenizer startup error')
    monkeypatch.setattr(runtime.time, 'monotonic', Mock(side_effect=[0, 0, 2]))
    monkeypatch.setattr(runtime.time, 'sleep', lambda seconds: None)
    def check(): raise ValueError('health unavailable')
    with pytest.raises(TimeoutError, match='health unavailable') as error:
        runtime.wait_ready(check, Mock(poll=lambda: None), log, seconds=1)
    assert 'tokenizer startup error' in str(error.value)
