"""W2 ERC-8004 identity: offline tests with a fake JSON-RPC registry (default)
plus opt-in live Hedera testnet tests (SCOUT_LIVE_HEDERA=1)."""

from __future__ import annotations

import json
import os

import httpx
import pytest
from eth_abi import decode, encode
from eth_utils import function_signature_to_4byte_selector as sel

from marketplace.onchain.identity import HederaRpc, RegistryReader, verify_agent
from marketplace.onchain.identity_registration import (
    DEPLOYMENTS_FILE,
    IDENTITY_REGISTRY,
    REGISTERED_AGENTS,
    REPUTATION_REGISTRY,
    UNREGISTERED_FIXTURE,
    TemplateError,
    agent_registry_id,
    decode_data_uri,
    load_template,
    render_registration,
    to_data_uri,
)

OWNER = "0xeba6f6D0b2Dc64909b984C537e74198f7a590658"
PAYOUT = "0x1111111111111111111111111111111111111111"
CLIENT = "0x2222222222222222222222222222222222222222"


def crumbs_uri(agent_id: int = 7, payout: str = PAYOUT, **overrides) -> str:
    doc = render_registration(load_template(REGISTERED_AGENTS["crumbs"]),
                              {"OWNER_ADDRESS": OWNER, "HEDERA_CAKESHOP_EVM_ADDRESS": payout}, agent_id=agent_id)
    doc.update(overrides)
    return to_data_uri(doc)


class FakeChain:
    """Answers eth_chainId / eth_call like the ERC-8004 v2.0.0 registries on hashio."""

    def __init__(self, agents: dict[int, dict] | None = None, chain_id: int = 296, reputation: dict | None = None):
        self.agents = agents or {}
        self.chain_id = chain_id
        self.reputation = reputation or {}
        self.fail_reputation = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["method"] == "eth_chainId":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": hex(self.chain_id)})
        call = body["params"][0]
        data = bytes.fromhex(call["data"][2:])
        selector, args = data[:4], data[4:]
        try:
            out = self._dispatch(call["to"].lower(), selector, args)
        except LookupError as exc:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {
                "code": 3, "message": "execution reverted: CONTRACT_REVERT_EXECUTED", "data": str(exc.args[0])}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x" + out.hex()})

    def _agent(self, args: bytes) -> dict:
        (agent_id,) = decode(["uint256"], args[:32])
        if agent_id not in self.agents:
            raise LookupError("0x7e273289" + encode(["uint256"], [agent_id]).hex())
        return self.agents[agent_id]

    def _dispatch(self, to: str, selector: bytes, args: bytes) -> bytes:
        if to == IDENTITY_REGISTRY.lower():
            agent = self._agent(args)
            if selector == sel("ownerOf(uint256)"):
                return encode(["address"], [agent["owner"]])
            if selector == sel("tokenURI(uint256)"):
                return encode(["string"], [agent["uri"]])
            if selector == sel("getAgentWallet(uint256)"):
                return encode(["address"], [agent.get("wallet", agent["owner"])])
        if to == REPUTATION_REGISTRY.lower():
            if self.fail_reputation:
                raise LookupError("0x")
            if selector == sel("getClients(uint256)"):
                return encode(["address[]"], [self.reputation.get("clients", [])])
            if selector == sel("getSummary(uint256,address[],string,string)"):
                return encode(["uint64", "int128", "uint8"], list(self.reputation["summary"]))
        raise AssertionError(f"unexpected call to {to} {selector.hex()}")


def reader_for(chain: FakeChain) -> RegistryReader:
    return RegistryReader(HederaRpc("https://rpc.invalid", client=httpx.Client(transport=httpx.MockTransport(chain.handler))))


def test_registered_agent_with_matching_payout_verifies_and_exposes_card():
    chain = FakeChain({7: {"owner": OWNER, "uri": crumbs_uri()}}, reputation={"clients": [CLIENT], "summary": (2, 450, 2)})
    result = verify_agent(7, expected_payout=PAYOUT.upper().replace("0X", "0x"), reader=reader_for(chain))
    assert result.verified and result.status == "verified" and result.reasons == []
    assert result.name == "Crumbs & Co." and result.role == "seller"
    assert result.categories == ["cakes", "bakery"] and result.region == {"country": "IN", "city": "Bangalore"}
    assert result.x402_endpoint.endswith("/x402/sellers/crumbs/quote")
    assert result.payout_address == PAYOUT and result.owner == OWNER
    assert result.reputation.count == 2 and str(result.reputation.value) == "4.50"
    assert "payout address differs from the on-chain agentWallet" in result.warnings


def test_payout_mismatch_is_rejected():
    chain = FakeChain({7: {"owner": OWNER, "uri": crumbs_uri()}})
    result = verify_agent(7, expected_payout="0x000000000000000000000000000000000000dEaD", reader=reader_for(chain))
    assert not result.verified and result.status == "rejected"
    assert "payout address does not match the expected escrow recipient" in result.reasons


def test_unregistered_agent_is_rejected_not_errored():
    sugar = load_template(UNREGISTERED_FIXTURE)
    result = verify_agent(sugar["scout"]["claimed_agent_id"], reader=reader_for(FakeChain()))
    assert result.status == "rejected" and not result.verified
    assert result.reasons == ["agent is not registered in the ERC-8004 Identity Registry"]


@pytest.mark.parametrize("uri, reason", [
    ("", "agent has no registration file (empty agentURI)"),
    ("data:application/json;base64,!!!", "registration file unreadable"),
    ("ipfs://bafy", "registration file unreadable: unsupported agentURI scheme 'ipfs'"),
    (crumbs_uri(agent_id=8), "registration file is not bound to this agentId on this registry"),
    (crumbs_uri(active=False), "registration file marks the agent inactive"),
    (crumbs_uri(type="something-else"), "registration file type is not ERC-8004 registration-v1"),
])
def test_bad_registration_files_are_rejected(uri, reason):
    result = verify_agent(7, reader=reader_for(FakeChain({7: {"owner": OWNER, "uri": uri}})))
    assert not result.verified and result.status == "rejected"
    assert any(r.startswith(reason) for r in result.reasons), result.reasons


def test_expected_payout_requires_payout_in_file():
    uri = to_data_uri({**decode_data_uri(crumbs_uri()), "scout": {"role": "seller"}})
    result = verify_agent(7, expected_payout=PAYOUT, reader=reader_for(FakeChain({7: {"owner": OWNER, "uri": uri}})))
    assert not result.verified
    assert "registration file has no payout address to match the escrow recipient" in result.reasons


def test_network_failure_is_an_error_never_verified():
    def boom(request):
        raise httpx.ConnectError("offline")
    reader = RegistryReader(HederaRpc("https://rpc.invalid", client=httpx.Client(transport=httpx.MockTransport(boom))))
    result = verify_agent(7, expected_payout=PAYOUT, reader=reader)
    assert result.status == "error" and not result.verified
    assert "ConnectError" in result.reasons[0]


def test_http_500_and_unexpected_revert_are_errors():
    reader = RegistryReader(HederaRpc("https://rpc.invalid", client=httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(500, text="bad gateway")))))
    assert verify_agent(7, reader=reader).status == "error"

    chain = FakeChain({7: {"owner": OWNER, "uri": crumbs_uri()}})
    chain._agent = lambda args: (_ for _ in ()).throw(LookupError("0xdeadbeef"))  # revert, but not "nonexistent"
    result = verify_agent(7, reader=reader_for(chain))
    assert result.status == "error" and not result.verified


def test_wrong_chain_is_refused():
    chain = FakeChain({7: {"owner": OWNER, "uri": crumbs_uri()}}, chain_id=295)
    result = verify_agent(7, reader=reader_for(chain))
    assert result.status == "error" and "expected Hedera testnet 296" in result.reasons[0]


def test_reputation_failure_is_reported_without_changing_identity_result():
    chain = FakeChain({7: {"owner": OWNER, "uri": crumbs_uri(payout=OWNER)}})
    chain.fail_reputation = True
    result = verify_agent(7, expected_payout=OWNER, reader=reader_for(chain))
    assert result.verified and result.warnings == ["reputation registry unavailable"]
    assert result.reputation.available is False and result.reputation.error


def test_no_feedback_yet_skips_get_summary():
    result = verify_agent(7, reader=reader_for(FakeChain({7: {"owner": OWNER, "uri": crumbs_uri()}})))
    assert result.reputation.available and result.reputation.count == 0 and result.reputation.value is None


@pytest.mark.parametrize("bad", [-1, True, "7"])
def test_invalid_agent_ids_are_rejected(bad):
    assert verify_agent(bad, reader=reader_for(FakeChain())).status == "rejected"


def test_templates_render_to_erc8004_registration_files():
    for key, name in REGISTERED_AGENTS.items():
        doc = render_registration(load_template(name), {"OWNER_ADDRESS": OWNER}, agent_id=3)
        assert doc["registrations"] == [{"agentId": 3, "agentRegistry": agent_registry_id()}]
        assert decode_data_uri(to_data_uri(doc)) == doc
        assert "${" not in json.dumps(doc)
    crumbs = render_registration(load_template("crumbs-and-co.json"),
                                 {"OWNER_ADDRESS": OWNER, "SCOUT_PUBLIC_BASE_URL": "https://scout.example"})
    assert crumbs["services"][0]["endpoint"] == "https://scout.example/x402/sellers/crumbs/quote"
    assert crumbs["scout"]["payout"]["address"] == OWNER and "endpoint_placeholder" not in crumbs["scout"]
    with pytest.raises(TemplateError):
        render_registration(load_template("crumbs-and-co.json"), {})
    sugar = load_template(UNREGISTERED_FIXTURE)
    assert sugar["registrations"] == [] and sugar["scout"]["unregistered_fixture"] is True


live = pytest.mark.skipif(os.environ.get("SCOUT_LIVE_HEDERA") != "1", reason="set SCOUT_LIVE_HEDERA=1 for Hedera testnet")


def _deployed() -> dict:
    return json.loads(DEPLOYMENTS_FILE.read_text())


@live
def test_live_registered_demo_agents_verify():
    agents = _deployed()["agents"]
    for key in ("scout-buyer", "crumbs"):
        entry = agents[key]
        result = verify_agent(entry["agent_id"], expected_payout=entry.get("payout_address"))
        assert result.status == "verified", (key, result.reasons)
        assert result.owner == entry["owner"] and result.name == entry["name"]
        assert result.reputation is not None
    crumbs = verify_agent(agents["crumbs"]["agent_id"])
    assert crumbs.payout_address == agents["crumbs"]["payout_address"]
    assert crumbs.x402_endpoint and crumbs.categories == ["cakes", "bakery"]


@live
def test_live_unregistered_bakery_and_wrong_payout_are_rejected():
    deployed = _deployed()
    sugar = deployed["unregistered_fixtures"]["sugar-rush"]
    result = verify_agent(sugar["claimed_agent_id"], expected_payout=sugar["claimed_payout"])
    assert result.status == "rejected" and "not registered" in result.reasons[0]
    impostor = verify_agent(deployed["agents"]["crumbs"]["agent_id"], expected_payout=sugar["claimed_payout"])
    assert impostor.status == "rejected"
    assert "payout address does not match the expected escrow recipient" in impostor.reasons
