"""ERC-8004 registration files for Scout's demo agents (W2, Hedera testnet only).

Templates live in ``agents/*.json`` and follow the ERC-8004 ``registration-v1``
schema plus a ``scout`` extension block (role, categories, region, payout).
Rendered files are stored on chain as base64 ``data:`` URIs (see
``erc8004_register.py`` for why), so a verifier needs only a Hedera RPC.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Mapping

HEDERA_TESTNET_CHAIN_ID = 296
HEDERA_TESTNET_RPC_URL = "https://testnet.hashio.io/api"
HEDERA_TESTNET_MIRROR_URL = "https://testnet.mirrornode.hedera.com/api/v1"
IDENTITY_REGISTRY = "0x8004A818BFB912233c491871b3d84c89A494BD9e"
REPUTATION_REGISTRY = "0x8004B663056A597Dffe9eCcC1965A193B7388713"
REGISTRATION_TYPE = "https://eips.ethereum.org/EIPS/eip-8004#registration-v1"
DATA_URI_PREFIX = "data:application/json;base64,"

REPO_ROOT = Path(__file__).resolve().parents[2]
AGENTS_DIR = REPO_ROOT / "agents"
DEPLOYMENTS_FILE = REPO_ROOT / "deployments" / "erc8004-agents.json"

# Registered demo agents (key -> template). Sugar Rush is deliberately absent.
REGISTERED_AGENTS = {
    "scout-buyer": "scout-buyer.json",
    "crumbs": "crumbs-and-co.json",
}
UNREGISTERED_FIXTURE = "sugar-rush-bakery.json"

_VAR = re.compile(r"\$\{([A-Z0-9_]+)(?::-((?:[^{}]|\$\{[^{}]*\})*))?\}")


class TemplateError(ValueError):
    """A registration template references a variable with no value or default."""


def agent_registry_id(chain_id: int = HEDERA_TESTNET_CHAIN_ID, registry: str = IDENTITY_REGISTRY) -> str:
    """CAIP-style ``{namespace}:{chainId}:{identityRegistry}`` used in ``registrations``."""
    return f"eip155:{chain_id}:{registry}"


def hashscan_url(kind: str, value: str) -> str:
    """HashScan testnet link; kind is ``transaction``, ``address`` or ``contract``."""
    return f"https://hashscan.io/testnet/{kind}/{value}"


def _substitute(text: str, env: Mapping[str, str]) -> str:
    def repl(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        value = env.get(name)
        if value:
            return value
        if default is not None:
            return _substitute(default, env)
        raise TemplateError(f"registration template needs ${{{name}}}")

    return _VAR.sub(repl, text)


def _render(node: Any, env: Mapping[str, str]) -> Any:
    if isinstance(node, str):
        return _substitute(node, env)
    if isinstance(node, list):
        return [_render(item, env) for item in node]
    if isinstance(node, dict):
        return {key: _render(value, env) for key, value in node.items()}
    return node


def load_template(name: str, agents_dir: Path = AGENTS_DIR) -> dict[str, Any]:
    return json.loads((agents_dir / name).read_text(encoding="utf-8"))


def render_registration(
    template: Mapping[str, Any],
    env: Mapping[str, str],
    *,
    agent_id: int | None = None,
    chain_id: int = HEDERA_TESTNET_CHAIN_ID,
    registry: str = IDENTITY_REGISTRY,
) -> dict[str, Any]:
    """Fill ``${VAR}``/``${VAR:-default}`` placeholders and bind the file to ``agent_id``."""
    doc = _render(dict(template), env)
    if doc.get("type") != REGISTRATION_TYPE:
        raise TemplateError("template is not an ERC-8004 registration-v1 file")
    doc["registrations"] = (
        [{"agentId": agent_id, "agentRegistry": agent_registry_id(chain_id, registry)}]
        if agent_id is not None
        else []
    )
    if env.get("SCOUT_PUBLIC_BASE_URL") is None:
        doc.setdefault("scout", {})["endpoint_placeholder"] = True
    return doc


def canonical_json(doc: Mapping[str, Any]) -> str:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def to_data_uri(doc: Mapping[str, Any]) -> str:
    raw = canonical_json(doc).encode("utf-8")
    return DATA_URI_PREFIX + base64.b64encode(raw).decode("ascii")


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def decode_data_uri(uri: str) -> dict[str, Any]:
    """Decode a ``data:application/json`` URI (base64 or percent-free plain JSON)."""
    if not uri.startswith("data:"):
        raise ValueError("not a data: URI")
    header, sep, payload = uri[5:].partition(",")
    if not sep:
        raise ValueError("malformed data: URI")
    parts = header.split(";")
    if parts[0] not in ("application/json", ""):
        raise ValueError(f"unsupported data: URI media type {parts[0]!r}")
    raw = base64.b64decode(payload, validate=True) if "base64" in parts[1:] else payload.encode()
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("registration file is not a JSON object")
    return doc
