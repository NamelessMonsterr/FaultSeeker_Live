"""Address role classification asks one question per batch of addresses, not one per address (OFFLINE, fake agent).

Measured on a real candidate: one call per address cost 35 calls and ~19K tokens for the classification stage alone.
These tests pin the batching contract: a batch is one call, every address in it is still classified, an address the
reply leaves out is asked again once, and a reply that covers nothing fails loudly instead of dropping addresses.
"""
import json

import pytest

try:
    from faultseeker.forensics import address_classifier as module
    from faultseeker.forensics.contracts import ForensicsModelError
    from faultseeker.utils.agent import AbstractAgent
except ImportError as exc:                                     # pragma: no cover - environment without requirements
    pytest.skip(f"full requirements not installed: {exc}", allow_module_level=True)


class BatchScript(AbstractAgent):
    """A fake provider: answers each call with the next scripted JSON object and remembers the prompts."""

    def __init__(self, *replies):
        super().__init__("", "script")
        self.replies = list(replies)
        self.prompts = []

    def _send_message(self, user_message, temperature=0):
        self.prompts.append(user_message)
        reply = self.replies[min(len(self.prompts) - 1, len(self.replies) - 1)]
        return json.dumps(reply) if not isinstance(reply, str) else reply

    def ids_asked(self, index):
        """The ids in the JSON payload of prompt `index`."""
        payload = self.prompts[index].split("The addresses are as follows:")[1]
        return [entry["id"] for entry in json.loads(payload)]


def make_classifier(agent, addresses, monkeypatch):
    c = module.AddressClassifier.__new__(module.AddressClassifier)
    c.agent = agent
    c.prompts = module.AddressClassificationPrompts()
    c.address_inspected = {}
    c.same_funciton_calls = {}
    # Distinct call sets: identical ones are grouped out by _find_address_with_same_function_calls before any model call.
    c.address_to_be_inspected = {
        addr: {"function_calls": {f"fn{i}(uint256)": 1}, "label": ""} for i, addr in enumerate(addresses)
    }
    c.txn_seq = {"chain": "eth"}
    monkeypatch.setattr(module, "get_common_address_lower", lambda chain: set())
    return c


def addr(n):
    return "0x" + f"{n:040x}"


def test_one_call_per_batch_and_every_address_classified(monkeypatch):
    addresses = [addr(i) for i in range(20)]
    agent = BatchScript({"a1": ["lending"], "a2": ["flashloan"], "a3": ["stablecoin"], "a4": ["unknown"],
                         "a5": ["lending"], "a6": ["lending"], "a7": ["lending"], "a8": ["lending"]})
    c = make_classifier(agent, addresses, monkeypatch)
    c._identify_role_of_address()

    assert len(agent.prompts) == 3, "20 addresses at 8 per call is 3 calls, not 20"
    assert agent.ids_asked(0) == [f"a{i}" for i in range(1, 9)]
    assert agent.ids_asked(2) == ["a1", "a2", "a3", "a4"]
    assert len(c.address_inspected) == 17, "roles that are not unknown/vulnerable are inspected"
    assert all(c.address_to_be_inspected[a]["role"] == ["unknown"] for a in [addr(3), addr(11), addr(19)])
    assert addr(0) in c.address_inspected and addr(0) not in c.address_to_be_inspected


def test_an_address_the_reply_leaves_out_is_asked_again_once(monkeypatch):
    addresses = [addr(i) for i in range(4)]
    first = {"a1": ["lending"], "a3": ["lending"]}                     # a2 and a4 missing
    second = {"a1": ["flashloan"], "a2": ["stablecoin"]}               # the retry covers only the missing ones
    agent = BatchScript(first, second)
    c = make_classifier(agent, addresses, monkeypatch)
    c._identify_role_of_address()

    assert len(agent.prompts) == 2
    assert agent.ids_asked(1) == ["a1", "a2"], "only the addresses the first reply left out are asked again"
    assert c.address_inspected[addr(0)]["role"] == ["lending"], "the first reply's answer is never overwritten"
    assert c.address_inspected[addr(1)]["role"] == ["flashloan"]
    assert c.address_inspected[addr(2)]["role"] == ["lending"]
    assert c.address_inspected[addr(3)]["role"] == ["stablecoin"]


def test_a_reply_that_covers_no_address_fails_the_stage(monkeypatch):
    agent = BatchScript({"zzz": ["lending"]})
    c = make_classifier(agent, [addr(0), addr(1)], monkeypatch)
    with pytest.raises(ForensicsModelError):
        c._identify_role_of_address()


def test_a_common_address_costs_no_model_call(monkeypatch):
    addresses = [addr(0), addr(1)]
    agent = BatchScript({"a1": ["lending"]})
    c = make_classifier(agent, addresses, monkeypatch)
    monkeypatch.setattr(module, "get_common_address_lower", lambda chain: {addr(0)})
    c._identify_role_of_address()

    assert c.address_inspected[addr(0)]["role"] == ["common_address"]
    assert len(agent.prompts) == 1
    assert agent.ids_asked(0) == ["a1"]


def test_batch_size_of_one_still_works(monkeypatch):
    agent = BatchScript({"a1": ["lending"]})
    c = make_classifier(agent, [addr(0)], monkeypatch)
    c.ROLE_BATCH_SIZE = 1
    c._identify_role_of_address()
    assert len(agent.prompts) == 1
    assert c.address_inspected[addr(0)]["role"] == ["lending"]
