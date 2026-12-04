"""Day 4: ERC-8004 deal feedback (marketplace/onchain/reputation.py) against an in-memory registry. No network."""
from __future__ import annotations

import base64
import json

import pytest
from eth_utils import keccak

from marketplace.onchain import reputation as rep
from marketplace.onchain.escrow_config import ConfigError
from marketplace.onchain.identity import RegistryReader, verify_agent
from test_d2_settlement import account

BUYER = account(5, "erc8004-agent-205-owner")
SHOP_OWNER = account(6, "erc8004-agent-206-owner")


class FakeRegistry:
    """Mimics ReputationRegistryUpgradeable v2.0.0 storage and its self-feedback rule."""

    def __init__(self, owners=None):
        self.feedback: dict[tuple[int, str], list[dict]] = {}
        self.owners = owners or {206: SHOP_OWNER.evm_address}
        self.calls = []

    def last_index(self, agent_id, client):
        return len(self.feedback.get((agent_id, client), []))

    def read_feedback(self, agent_id, client, index):
        items = self.feedback[(agent_id, client)]
        assert 0 < index <= len(items), "index out of bounds"
        f = items[index - 1]
        return f["value"], f["decimals"], f["tag1"], f["tag2"], f["revoked"]

    def clients(self, agent_id):
        return [c for (a, c) in self.feedback if a == agent_id]

    def summary(self, agent_id, clients, tag1="", tag2=""):
        assert clients, "clientAddresses required"
        vals = [f["value"] for c in clients for f in self.feedback.get((agent_id, c), [])
                if not f["revoked"] and (not tag1 or f["tag1"] == tag1)]
        return (len(vals), sum(vals) // len(vals) if vals else 0, 0)

    def give(self, signer, agent_id, value, decimals, tag1, tag2, endpoint, uri, feedback_hash):
        if self.owners.get(agent_id) == signer.evm_address:
            raise rep.FeedbackError("giveFeedback would revert: Self-feedback not allowed")
        self.calls.append(dict(agent_id=agent_id, value=value, decimals=decimals, tag1=tag1, tag2=tag2,
                               endpoint=endpoint, uri=uri, hash=feedback_hash))
        self.feedback.setdefault((agent_id, signer.evm_address), []).append(
            dict(value=value, decimals=decimals, tag1=tag1, tag2=tag2, revoked=False))
        return {"txHash": "0x" + "ab" * 32, "status": 1, "gasUsed": 1, "blockNumber": 1}


RELEASED = {"deal_id": "deal-42", "state": "RELEASED", "amount": 205000, "listing_id": "crumbs-chocolate"}


def test_give_feedback_once_per_deal_with_public_content_only():
    reg = FakeRegistry()
    out = rep.give_feedback(RELEASED, 95, seller_agent_id=206, client=reg, signer=BUYER)
    assert out["status"] == "given" and out["feedback_index"] == 1 and out["value"] == 95
    assert out["tx"]["hashscan"] == "https://hashscan.io/testnet/transaction/0x" + "ab" * 32
    call = reg.calls[0]
    assert call["agent_id"] == 206 and call["decimals"] == 0 and call["tag1"] == rep.FEEDBACK_TAG
    assert call["tag2"] == rep.deal_ref("deal-42") and "deal-42" not in call["tag2"]
    doc_bytes = base64.b64decode(call["uri"].split(",", 1)[1])
    assert keccak(doc_bytes) == call["hash"]
    doc = json.loads(doc_bytes)
    assert doc == rep.feedback_document(rep.deal_ref("deal-42"), 95, 206)
    text = json.dumps(doc)
    assert "205000" not in text and "2050" not in text and "0x" not in text and "deal-42" not in text

    again = rep.give_feedback(RELEASED, 95, seller_agent_id=206, client=reg, signer=BUYER)
    assert again["status"] == "already_given" and again["feedback_index"] == 1 and len(reg.calls) == 1


def test_other_deals_and_revoked_feedback_do_not_count_as_given():
    reg = FakeRegistry()
    rep.give_feedback({**RELEASED, "deal_id": "deal-1"}, 80, seller_agent_id=206, client=reg, signer=BUYER)
    reg.feedback[(206, BUYER.evm_address)][0]["revoked"] = True
    out = rep.give_feedback({**RELEASED, "deal_id": "deal-1"}, 90, seller_agent_id=206, client=reg, signer=BUYER)
    assert out["status"] == "given" and out["feedback_index"] == 2
    other = rep.give_feedback(RELEASED, 70, seller_agent_id=206, client=reg, signer=BUYER)
    assert other["status"] == "given" and other["feedback_index"] == 3


@pytest.mark.parametrize("deal,score,msg", [
    ({**RELEASED, "state": "HELD"}, 90, "after release"),
    ({**RELEASED, "state": "DISPUTED"}, 90, "after release"),
    (RELEASED, 101, "0-100"), (RELEASED, -1, "0-100"), (RELEASED, 9.5, "0-100"), (RELEASED, True, "0-100"),
])
def test_refuses_unreleased_deals_and_bad_scores(deal, score, msg):
    reg = FakeRegistry()
    with pytest.raises(rep.FeedbackError, match=msg):
        rep.give_feedback(deal, score, seller_agent_id=206, client=reg, signer=BUYER)
    assert reg.calls == []


def test_self_feedback_is_refused():
    reg = FakeRegistry(owners={206: BUYER.evm_address})
    with pytest.raises(rep.FeedbackError, match="Self-feedback"):
        rep.give_feedback(RELEASED, 90, seller_agent_id=206, client=reg, signer=BUYER)


def test_signer_comes_from_env_and_is_redacted():
    with pytest.raises(ConfigError, match=rep.SIGNER_ENV):
        rep.signer_from_env({})
    key = "0x" + "07" * 32
    signer = rep.signer_from_env({rep.SIGNER_ENV: key})
    assert key not in repr(signer) and "redacted" in repr(signer)


def test_summary_read_back_and_events_record():
    reg = FakeRegistry()
    assert rep.reputation_summary(206, client=reg) == {"agent_id": 206, "count": 0, "value": None, "clients": []}
    rep.give_feedback(RELEASED, 90, seller_agent_id=206, client=reg, signer=BUYER)
    s = rep.reputation_summary(206, client=reg)
    assert s["count"] == 1 and s["value"] == "90.0" and s["clients"] == [BUYER.evm_address]


class EventsDb:
    """Just enough of marketplace.db.Database for the events record (tx() -> conn)."""

    def __init__(self):
        self.rows = []

    def tx(self):
        db = self

        class Conn:
            def one(self, q, p):
                hit = [r for r in db.rows if r[1] == p[0] and r[2] == p[1]]
                return ({"payload": hit[0][3], "1": 1} if hit else None)

            def execute(self, q, p):
                db.rows.append(p)

        class Ctx:
            def __enter__(self):
                return Conn()

            def __exit__(self, *a):
                return False
        return Ctx()


def test_events_record_skips_chain_on_retry_and_keeps_addresses_out():
    from datetime import datetime, timezone

    reg, db = FakeRegistry(), EventsDb()
    now = datetime(2026, 12, 4, tzinfo=timezone.utc)
    first = rep.give_feedback(RELEASED, 95, seller_agent_id=206, client=reg, signer=BUYER, db=db, now=now)
    assert first["status"] == "given" and len(db.rows) == 1 and db.rows[0][2] == rep.EVENT_KIND
    assert BUYER.evm_address.lower() not in db.rows[0][3].lower()

    class Exploding(FakeRegistry):
        def last_index(self, *a):
            raise AssertionError("chain must not be touched once recorded")
    again = rep.give_feedback(RELEASED, 95, seller_agent_id=206, client=Exploding(), signer=BUYER, db=db, now=now)
    assert again["status"] == "already_given" and again["source"] == "events" and len(db.rows) == 1


def test_seller_agent_id_for_listing():
    class C:
        def one(self, q, p):
            return {"crumbs-chocolate": {"agent_id": "crumbs"}, "sugar-rush-chocolate": {"agent_id": "sugar-rush"}}.get(p[0])
    assert rep.seller_agent_id_for_listing(C(), "crumbs-chocolate") == 206
    assert rep.seller_agent_id_for_listing(C(), "sugar-rush-chocolate") is None
    assert rep.seller_agent_id_for_listing(C(), "missing") is None


def test_abi_matches_deployed_v2_selectors():
    """Selectors confirmed present in the deployed implementation bytecode (Hedera testnet)."""
    from eth_utils import function_signature_to_4byte_selector as sel
    sigs = {f"{i['name']}({','.join(x['type'] for x in i['inputs'])})" for i in rep.REPUTATION_ABI}
    assert "giveFeedback(uint256,int128,uint8,string,string,string,string,bytes32)" in sigs
    assert "getSummary(uint256,address[],string,string)" in sigs
    assert sel("giveFeedback(uint256,int128,uint8,string,string,string,string,bytes32)").hex() == "3c036a7e"


def test_verify_agent_reads_back_reputation_summary():
    from eth_abi import encode
    from eth_utils import function_signature_to_4byte_selector as sel

    client_addr = BUYER.evm_address
    registration = {"type": "https://eips.ethereum.org/EIPS/eip-8004#registration-v1", "active": True,
                    "registrations": [{"agentId": 206,
                                       "agentRegistry": "eip155:296:0x8004A818BFB912233c491871b3d84c89A494BD9e"}]}

    class Rpc:
        def chain_id(self):
            return 296

        def call(self, to, data):
            s = data[:4]
            if s == sel("ownerOf(uint256)"):
                return encode(["address"], [SHOP_OWNER.evm_address])
            if s == sel("tokenURI(uint256)"):
                return encode(["string"], ["data:x"])
            if s == sel("getAgentWallet(uint256)"):
                return encode(["address"], ["0x" + "00" * 20])
            if s == sel("getClients(uint256)"):
                return encode(["address[]"], [[client_addr]])
            if s == sel("getSummary(uint256,address[],string,string)"):
                return encode(["uint64", "int128", "uint8"], [1, 95, 0])
            raise AssertionError(s.hex())

    out = verify_agent(206, reader=RegistryReader(Rpc()), fetch=lambda uri: registration)
    assert out.verified and out.reputation.count == 1 and out.reputation.value == 95
    assert out.reputation.clients == [client_addr]


def test_marketplace_rates_seller_only_after_an_on_chain_release():
    """Wiring: Marketplace.confirm calls the reputation hook after the release commits, never for mock deals."""
    from marketplace.service import Marketplace, reputation_from_env
    assert reputation_from_env({}) is None
    assert reputation_from_env({'SCOUT_SETTLEMENT': 'hedera'}) is None
    calls = []
    market = Marketplace.__new__(Marketplace)
    market.reputation = lambda deal, agent, db, now: calls.append((deal['deal_id'], agent))
    market.db, market.clock = None, lambda: None
    market.deal = lambda deal_id: {'deal_id': deal_id, 'test_mode': True, 'listing_id': 'x'}
    assert market._rate('d1') is None and calls == []  # mock settlement: no rating

    def boom(deal, agent, db, now):
        raise RuntimeError('registry down')
    market.reputation = boom
    market.deal = lambda deal_id: {'deal_id': deal_id, 'test_mode': False, 'listing_id': 'x'}

    class DB:
        def tx(self):
            import contextlib
            return contextlib.nullcontext(type('C', (), {'one': lambda *a: {'agent_id': 'crumbs'}})())
    market.db = DB()
    assert market._rate('d2') is None  # a failing registry never raises into confirm
