import json
import os

import httpx
import pytest
from pydantic import BaseModel

from marketplace.agents.llm import DEFAULT_GROK_MODEL, GrokClient, llm_from_env, strict_schema
from marketplace.llm import OllamaStructuredClient


class Out(BaseModel):
    answer: str


def _reply(content):
    return {'id': 'x', 'object': 'chat.completion', 'created': 0, 'model': 'm',
            'choices': [{'index': 0, 'finish_reason': 'stop',
                         'message': {'role': 'assistant', 'content': content}}]}


def _client(handler):
    return GrokClient('k', 'grok-test', http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_complete_sends_json_schema_and_parses():
    seen = {}

    def handler(request):
        seen['url'] = str(request.url)
        seen['body'] = json.loads(request.content)
        return httpx.Response(200, json=_reply('{"answer": "hi"}'))

    out = _client(handler).complete(Out, 'sys', {'q': 1})
    assert out == Out(answer='hi')
    assert seen['url'].startswith('https://api.x.ai/v1/chat/completions')
    assert seen['body']['response_format']['type'] == 'json_schema'
    assert seen['body']['response_format']['json_schema']['strict'] is True
    assert seen['body']['temperature'] == 0
    assert seen['body']['model'] == 'grok-test'


def test_invalid_output_raises_value_error():
    client = _client(lambda r: httpx.Response(200, json=_reply('not json')))
    with pytest.raises(ValueError, match='Model returned invalid structured output; no action was taken'):
        client.complete(Out, 's', {})


def test_http_error_raises_value_error():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(500, json={'error': 'boom'})

    with pytest.raises(ValueError):
        _client(handler).complete(Out, 's', {})
    assert 1 <= len(calls) <= 2


def test_llm_from_env_prefers_grok():
    llm = llm_from_env({'XAI_API_KEY': 'k', 'OLLAMA_MODEL': 'm'})
    assert isinstance(llm, GrokClient)
    assert llm.model == DEFAULT_GROK_MODEL
    assert llm_from_env({'XAI_API_KEY': 'k', 'GROK_MODEL': 'g'}).model == 'g'


def test_llm_from_env_uses_groq_for_a_groq_key():
    from marketplace.agents.llm import DEFAULT_GROQ_MODEL, GROQ_BASE_URL
    for env in ({'GROQ_API_KEY': 'gsk_x'}, {'XAI_API_KEY': 'gsk_x'}, {'GROQ_API_KEY': 'gsk_x', 'XAI_API_KEY': 'xai-y'}):
        llm = llm_from_env(env)
        assert isinstance(llm, GrokClient)
        assert llm.base_url == GROQ_BASE_URL and llm.model == DEFAULT_GROQ_MODEL
    assert llm_from_env({'GROQ_API_KEY': 'gsk_x', 'GROQ_MODEL': 'openai/gpt-oss-120b'}).model == 'openai/gpt-oss-120b'
    grok = llm_from_env({'XAI_API_KEY': 'xai-y'})
    assert grok.base_url == 'https://api.x.ai/v1' and grok.model == DEFAULT_GROK_MODEL


def test_llm_from_env_falls_back_to_ollama_then_none():
    assert isinstance(llm_from_env({'OLLAMA_MODEL': 'm'}), OllamaStructuredClient)
    assert llm_from_env({}) is None


@pytest.mark.skipif(not (os.getenv('SCOUT_LIVE_GROK') == '1' and os.getenv('XAI_API_KEY')),
                    reason='set SCOUT_LIVE_GROK=1 and XAI_API_KEY')
def test_live_grok_roundtrip():
    llm = llm_from_env(os.environ)
    out = llm.complete(Out, 'Reply with JSON.', {'say': 'ok'})
    assert isinstance(out.answer, str)


class Item(BaseModel):
    name: str
    note: str | None = None


class Outer(BaseModel):
    inner: Item
    items: list[Item]
    flag: bool = False


def test_strict_schema_closes_nested_objects():
    schema = strict_schema(Outer)
    objs = [schema, *schema['$defs'].values()]
    assert len(objs) == 2
    for o in objs:
        assert o['additionalProperties'] is False
        assert o['required'] == list(o['properties'])
    assert set(schema['$defs']['Item']['required']) == {'name', 'note'}


class WithProps(BaseModel):
    properties: str
    other: int = 1


class WithDict(BaseModel):
    counts: dict[str, int]


def test_strict_schema_field_named_properties():
    schema = strict_schema(WithProps)
    assert set(schema['properties']) == {'properties', 'other'}
    assert schema['properties']['properties'] == {'title': 'Properties', 'type': 'string'}
    assert schema['required'] == ['properties', 'other']
    assert schema['additionalProperties'] is False


def test_strict_schema_keeps_dict_value_schema():
    counts = strict_schema(WithDict)['properties']['counts']
    assert counts['additionalProperties'] == {'type': 'integer'}
    assert 'required' not in counts


def test_complete_sends_strict_schema():
    seen = {}

    def handler(request):
        seen['body'] = json.loads(request.content)
        return httpx.Response(200, json=_reply('{"inner": {"name": "a"}, "items": []}'))

    _client(handler).complete(Outer, 's', {})
    js = seen['body']['response_format']['json_schema']
    assert js['name'] == 'Outer' and js['strict'] is True
    assert js['schema'] == strict_schema(Outer)
    assert js['schema']['additionalProperties'] is False
    assert js['schema']['$defs']['Item']['required'] == ['name', 'note']
