"""Kaggle local services. No Docker, systemd, cloud credentials or paid API."""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from .llm import post_json
from .model_config import SHOPPER_MODEL


_phase_manager = None


def subprocess_env(**overrides):
    """Keep notebook Python injection out of isolated services and installers."""
    env = dict(os.environ)
    for key in ('PYTHONPATH', 'PYTHONHOME'):
        env.pop(key, None)
    env['PYTHONNOUSERSITE'] = '1'
    env.update(overrides)
    return env


def _run(command, log, *, required=True):
    try:
        result = subprocess.run([str(x) for x in command], env=subprocess_env(),
                                capture_output=True, text=True)
    except OSError as exc:
        result = subprocess.CompletedProcess(command, 127, '', str(exc))
    with Path(log).open('a') as stream:
        stream.write(result.stdout + result.stderr)
    if required and result.returncode:
        raise RuntimeError(f'Runtime command failed (exit {result.returncode}); see {log}\n'
                           + (result.stdout + result.stderr)[-4000:])
    return result


def _dependencies_ok(python, lock, log):
    # Evaluate markers in the service interpreter, not the notebook interpreter.
    script = '''
import importlib.metadata as m
from packaging.requirements import Requirement
from pathlib import Path
import sys
bad = []
for line in Path(sys.argv[1]).read_text().splitlines():
    line = line.split('#', 1)[0].strip()
    if not line: continue
    r = Requirement(line)
    if r.marker and not r.marker.evaluate(): continue
    try: version = m.version(r.name)
    except m.PackageNotFoundError: version = None
    if version is None or version not in r.specifier: bad.append(str(r))
print('Missing or incompatible dependencies:', bad)
sys.exit(bool(bad))
'''
    versions = _run([python, '-I', '-c', script, lock], log, required=False)
    check = _run([python, '-I', '-m', 'pip', 'check'], log, required=False)
    return versions.returncode == 0 and check.returncode == 0


def ensure_clm_environment(root, lock):
    """Repair bundled pip in place; install only when the immutable lock differs."""
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock = Path(lock).resolve()
    if not lock.is_file(): raise FileNotFoundError(lock)
    service_env = root / 'clm-env'
    python = service_env / 'bin' / 'python'
    log = root / 'clm-install.log'
    healthy = python.exists() and _run(
        [python, '-I', '-m', 'pip', '--version'], log, required=False).returncode == 0
    if not healthy:
        print('Creating or repairing CLM environment (preserving installed packages) ...', flush=True)
        if _run([sys.executable, '-I', '-m', 'virtualenv', '--version'], log,
                required=False).returncode:
            _run([sys.executable, '-I', '-m', 'pip', 'install', 'virtualenv==20.35.3'], log)
        _run([sys.executable, '-I', '-m', 'virtualenv', '--no-download',
              '--python', sys.executable, service_env], log)
    _run([python, '-I', '-m', 'pip', '--version'], log)
    if not _dependencies_ok(python, lock, log):
        print(f'Installing compatible CLM dependencies; log: {log}', flush=True)
        _run([python, '-I', '-m', 'pip', 'install', '-r', lock], log)
        if not _dependencies_ok(python, lock, log):
            raise RuntimeError(f'CLM dependency verification failed; see {log}\n'
                               + log.read_text(errors='replace')[-4000:])
    else:
        print('Reusing verified CLM dependencies.', flush=True)
    return python


async def initialize_kaggle_runtime(project, root):
    """Explicit live setup only. No models are downloaded by importing this module."""
    import asyncio
    from .llm import CLMJudge
    stage = 'CLM environment'
    try:
        python = await asyncio.to_thread(ensure_clm_environment, root,
                                        Path(project) / 'requirements-clm-runtime.lock')
        stage = 'Neo4j startup'
        print(stage, flush=True)
        await asyncio.to_thread(start_neo4j, root)
        stage = 'Ollama startup'
        print(stage, flush=True)
        await asyncio.to_thread(start_ollama, root, models=(SHOPPER_MODEL,))
        configure_kaggle_clm(root, python)
        stage = 'CLM classifier probe'
        print(stage, flush=True)
        try:
            probe = await CLMJudge().judge({'color': 'white'}, {'supported': 'Is the color white?'})
        finally:
            await activate_phase('shopper')
        print('CLM probe:', probe, '| Shopper phase ready.', flush=True)
        return probe
    except Exception as exc:
        raise RuntimeError(f'{stage} failed: {exc}') from exc


async def activate_phase(phase):
    """No-op for external services and smoke tests; never downloads implicitly."""
    if _phase_manager is not None:
        import asyncio
        await asyncio.to_thread(_phase_manager.activate, phase)


def configure_kaggle_clm(root, python):
    """Explicit notebook setup; assumes isolated runtime dependencies installed."""
    global _phase_manager
    if _phase_manager is not None:
        if _phase_manager.root == Path(root).resolve() and _phase_manager.python == str(Path(python).absolute()):
            return
        _phase_manager.stop()
    _phase_manager = KaggleCLM(root, python)
    import atexit
    atexit.register(_phase_manager.stop)


class KaggleCLM:
    """Swap shopper/CLM GPU phases. Only child processes we own are stopped."""
    def __init__(self, root, python):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.python = str(Path(python).absolute())
        self.processes = []
        self.phase = None

    def stop(self):
        import signal
        for process in reversed(self.processes):
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try: process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=10)
        self.processes.clear()
        self.phase = None

    def launch(self, command, name, port, check_path):
        if port_open(port): raise RuntimeError(f'Port {port} is occupied; refusing to replace an external service')
        log = self.root / f'{name}.log'
        env = subprocess_env(CUDA_VISIBLE_DEVICES='0,1', VLLM_ATTENTION_BACKEND='XFORMERS')
        with log.open('a') as f:
            process = subprocess.Popen(command, env=env, stdout=f, stderr=subprocess.STDOUT, start_new_session=True)
        self.processes.append(process)
        def ready():
            with urllib.request.urlopen(f'http://127.0.0.1:{port}/{check_path}', timeout=3) as response:
                return response.status == 200
        wait_ready(ready, process, log, seconds=1200)

    def activate(self, phase):
        if self.phase == phase:
            if phase == 'shopper' or (len(self.processes) == 2 and all(p.poll() is None for p in self.processes)):
                return
            self.stop()
        if phase == 'shopper':
            self.stop()
            self.phase = phase
            return
        if phase != 'classifier': raise ValueError('Unknown inference phase')
        post_json('http://127.0.0.1:11434/api/generate', {'model': SHOPPER_MODEL, 'keep_alive': 0})
        try:
            self.launch([self.python, '-m', 'vllm.entrypoints.openai.api_server',
                '--model', 'Qwen/Qwen3-8B', '--served-model-name', 'qwen3-8b',
                '--runner', 'pooling', '--dtype', 'half', '--tensor-parallel-size', '2',
                '--max-model-len', '2048', '--gpu-memory-utilization', '0.85', '--enforce-eager',
                '--host', '127.0.0.1', '--port', '8090'], 'clm-encoder', 8090, 'health')
            self.launch([str(Path(self.python).parent / 'clm-serve'), '--host', '127.0.0.1', '--device', 'cpu', '--port', '8700',
                '--emb-url', 'http://127.0.0.1:8090/v1/embeddings', '--emb-model', 'qwen3-8b'],
                'clm-api', 8700, 'health')
            self.phase = phase
        except Exception:
            self.stop()
            raise


def download(url, destination):
    destination = Path(destination)
    if destination.exists() and destination.stat().st_size: return destination
    temp = destination.with_suffix(destination.suffix + ".partial")
    print(f"Downloading {destination.name} ...", flush=True)
    with urllib.request.urlopen(url, timeout=120) as src, temp.open("wb") as dst:
        shutil.copyfileobj(src, dst)
    temp.replace(destination)
    return destination


def port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1): return True
    except OSError: return False


def wait_ready(check, process, log, seconds=180):
    deadline = time.monotonic() + seconds
    last_error = 'health check returned false'
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Service exited ({process.returncode}); see {log}\n" + Path(log).read_text(errors="replace")[-3000:])
        try:
            if check(): return
        except Exception as exc: last_error = str(exc)
        time.sleep(1)
    raise TimeoutError(f"Service did not become ready ({last_error}); inspect {log}\n"
                       + Path(log).read_text(errors='replace')[-3000:])


def start_neo4j(root, version="5.26.32", direct_java=True):
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    home = root / f"neo4j-community-{version}"
    if port_open(7687):
        if not (root / "neo4j.pid").exists(): raise RuntimeError("Port 7687 belongs to another service; choose a clean runtime.")
        from neo4j import GraphDatabase
        with GraphDatabase.driver('bolt://127.0.0.1:7687', auth=None, connection_timeout=2) as driver:
            driver.verify_connectivity()
        return home
    # Neo4j 5.26 supports Java 17 and 21. Kaggle commonly already has Java 17.
    java = shutil.which("java")
    output = subprocess.run([java, "-version"], capture_output=True, text=True, env=subprocess_env()).stderr if java else ""
    match = re.search(r'version "(\d+)', output)
    if match and int(match.group(1)) in (17, 21):
        os.environ["JAVA_HOME"] = str(Path(java).resolve().parent.parent)
    if not match or int(match.group(1)) not in (17, 21):
        if os.geteuid() != 0: raise RuntimeError("Install Java 17 or 21, then rerun setup.")
        subprocess.run(["apt-get", "update", "-qq"], check=True, env=subprocess_env())
        subprocess.run(["apt-get", "install", "-y", "-qq", "openjdk-17-jre-headless"], check=True, env=subprocess_env())
        os.environ["JAVA_HOME"] = "/usr/lib/jvm/java-17-openjdk-amd64"
    if not home.exists():
        archive = download(f"https://dist.neo4j.org/neo4j-community-{version}-unix.tar.gz", root / "neo4j.tar.gz")
        import tarfile
        with tarfile.open(archive) as tf: tf.extractall(root, filter="data")
    # This is a dedicated synthetic notebook database bound only to localhost.
    # Never use this auth-disabled configuration on a shared/public server.
    config = "\n".join([
        "server.default_listen_address=127.0.0.1", "server.bolt.enabled=true",
        "server.bolt.listen_address=127.0.0.1:7687", "server.http.enabled=false",
        "server.https.enabled=false", "dbms.security.auth_enabled=false",
        "server.memory.heap.initial_size=256m", "server.memory.heap.max_size=768m",
        "server.memory.pagecache.size=256m", "dbms.usage_report.enabled=false",
    ]) + "\n"
    (home / "conf" / "neo4j.conf").write_text(config)
    log = root / "neo4j-console.log"
    command = [str(home / "bin" / "neo4j"), "console"]
    if direct_java:
        # Direct Community entry point avoids service/process-discovery assumptions
        # in notebook containers. Still uses the official Neo4j distribution/config.
        command = [str(Path(os.environ["JAVA_HOME"]) / "bin" / "java"), "-Xms256m", "-Xmx768m",
                   "--add-opens=java.base/java.nio=ALL-UNNAMED", "--add-opens=java.base/java.lang=ALL-UNNAMED",
                   "--add-opens=java.base/java.io=ALL-UNNAMED", "--add-opens=java.base/sun.nio.ch=ALL-UNNAMED",
                   "-cp", str(home / "lib" / "*"), "org.neo4j.server.CommunityEntryPoint",
                   "--home-dir=" + str(home), "--config-dir=" + str(home / "conf")]
    with log.open("a") as f:
        process = subprocess.Popen(command, env=subprocess_env(), stdout=f, stderr=subprocess.STDOUT, start_new_session=True)
    (root / "neo4j.pid").write_text(str(process.pid))
    def ready():
        from neo4j import GraphDatabase
        with GraphDatabase.driver("bolt://127.0.0.1:7687", auth=None, connection_timeout=2) as d:
            d.verify_connectivity()
        return True
    wait_ready(ready, process, log)
    return home


def start_ollama(root, models=(SHOPPER_MODEL,)):
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    home = root / "ollama"
    binary = home / "bin" / "ollama"
    existing = shutil.which("ollama")
    if existing: binary = Path(existing)
    if not port_open(11434):
        if not binary.exists():
            home.mkdir(exist_ok=True)
            if not shutil.which("zstd"):
                if os.geteuid() != 0: raise RuntimeError("Install zstd, then rerun setup.")
                subprocess.run(["apt-get", "update", "-qq"], check=True, env=subprocess_env())
                subprocess.run(["apt-get", "install", "-y", "-qq", "zstd"], check=True, env=subprocess_env())
            archive = download("https://ollama.com/download/ollama-linux-amd64.tar.zst", root / "ollama.tar.zst")
            subprocess.run(["tar", "--zstd", "-xf", str(archive), "-C", str(home)], check=True, env=subprocess_env())
        env = subprocess_env(OLLAMA_HOST='127.0.0.1:11434', OLLAMA_MODELS=str(root / 'ollama-models'), OLLAMA_NUM_PARALLEL='1', OLLAMA_MAX_LOADED_MODELS='2', OLLAMA_CONTEXT_LENGTH='16384')
        log = root / "ollama.log"
        with log.open("a") as f:
            process = subprocess.Popen([str(binary), "serve"], env=env, stdout=f, stderr=subprocess.STDOUT, start_new_session=True)
        (root / "ollama.pid").write_text(str(process.pid))
        def ready():
            with urllib.request.urlopen('http://127.0.0.1:11434/api/version', timeout=3) as response:
                return bool(json.load(response).get('version'))
        wait_ready(ready, process, log)
    with urllib.request.urlopen("http://127.0.0.1:11434/api/version", timeout=10) as r:
        version = json.load(r)["version"]
    numbers = tuple(map(int, re.findall(r"\d+", version)[:2]))
    if numbers < (0, 9): raise RuntimeError(f"Qwen3 requires a current Ollama installation; found {version}.")
    with urllib.request.urlopen('http://127.0.0.1:11434/api/tags', timeout=10) as response:
        installed = {item['name'] for item in json.load(response).get('models', [])}
    for model in models:
        if model in installed:
            print(f'Reusing Ollama model {model}.', flush=True)
            continue
        print(f"Pulling {model} (first run downloads weights) ...", flush=True)
        # Streaming API avoids a silent, single long HTTP wait during large downloads.
        req = urllib.request.Request("http://127.0.0.1:11434/api/pull", data=json.dumps({"model": model, "stream": True}).encode(), headers={"Content-Type": "application/json"})
        last_status = None
        with urllib.request.urlopen(req, timeout=900) as response:
            for line in response:
                data = json.loads(line)
                if "error" in data: raise RuntimeError(data["error"])
                if data.get("status") != last_status:
                    print(data.get("status"), flush=True)
                    last_status = data.get("status")
    with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=10) as r: tags = json.load(r)
    (root / "model-manifest.json").write_text(json.dumps({"ollama_version": version, "models": tags}, indent=2))
    return version


def stop_services(root):
    import signal
    if _phase_manager is not None: _phase_manager.stop()
    root = Path(root)
    for name in ["ollama", "neo4j"]:
        path = root / f"{name}.pid"
        if path.exists():
            pid = int(path.read_text())
            # Only signal a still-matching process; PIDs can be reused after restarts.
            cmdline = Path(f"/proc/{pid}/cmdline")
            if cmdline.exists() and name in cmdline.read_text(errors="replace").lower():
                os.killpg(pid, signal.SIGTERM)
            path.unlink()
