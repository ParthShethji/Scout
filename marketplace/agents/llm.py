"""Grok (xAI) structured-output client, with Ollama as a fallback."""
from __future__ import annotations
import json
import os
from typing import Mapping

import httpx
import openai
from pydantic import BaseModel

from marketplace.core.contracts import LLM, T
from marketplace.llm import OllamaStructuredClient

XAI_BASE_URL = 'https://api.x.ai/v1'
DEFAULT_GROK_MODEL = 'grok-4.3'


_MAPS = ('properties', '$defs', 'definitions')
_LITERALS = ('default', 'const', 'enum', 'examples')


def _close(node):
    """Close schema nodes in place. Maps of schemas are walked by value, not treated as schemas."""
    if isinstance(node, list):
        for v in node:
            _close(v)
        return
    if not isinstance(node, dict):
        return
    if node.get('type') == 'object' and isinstance(node.get('properties'), dict):
        node['required'] = list(node['properties'])
        if node.get('additionalProperties') in (None, True):
            node['additionalProperties'] = False
    for key, value in node.items():
        if key in _LITERALS:
            continue
        if key in _MAPS and isinstance(value, dict):
            for sub in value.values():
                _close(sub)
        else:
            _close(value)


def strict_schema(schema: type[BaseModel]) -> dict:
    """JSON schema for xAI strict mode: closed objects, every property required."""
    out = schema.model_json_schema()
    _close(out)
    return out


class GrokClient:
    def __init__(self, api_key: str, model: str, *, http_client: httpx.Client | None = None):
        self.model = model
        self._client = openai.OpenAI(base_url=XAI_BASE_URL, api_key=api_key, http_client=http_client,
                                     timeout=30, max_retries=1)

    def complete(self, schema: type[T], system: str, data: dict) -> T:
        try:
            response = self._client.chat.completions.create(
                model=self.model,
                temperature=0,
                messages=[{'role': 'system', 'content': system},
                          {'role': 'user', 'content': json.dumps(data)}],
                response_format={'type': 'json_schema',
                                 'json_schema': {'name': schema.__name__,
                                                 'schema': strict_schema(schema), 'strict': True}},
            )
        except openai.OpenAIError:
            raise ValueError('Model provider failed; no action was taken') from None
        try:
            return schema.model_validate_json(response.choices[0].message.content or '')
        except (ValueError, IndexError, AttributeError):
            raise ValueError('Model returned invalid structured output; no action was taken') from None


def llm_from_env(env: Mapping[str, str] = os.environ) -> LLM | None:
    key = env.get('XAI_API_KEY')
    if key:
        return GrokClient(key, env.get('GROK_MODEL') or DEFAULT_GROK_MODEL)
    model = env.get('OLLAMA_MODEL')
    if model:
        return OllamaStructuredClient(model, env.get('OLLAMA_BASE_URL', 'http://127.0.0.1:11434'))
    return None
