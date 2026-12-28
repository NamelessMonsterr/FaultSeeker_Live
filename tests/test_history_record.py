"""The off-box record must answer "where did it get to": stage timeline, token total and what each candidate settled."""
from faultseeker.server import history


class _Run:
    def __init__(self):
        self.id, self.txn_hash, self.chain, self.model = "abc123", "0x" + "11" * 32, "eth", "qwen4-35b-nim"
        self.provider, self.state, self.error = "nvidia", "running", None
        self.created_at, self.finished_at, self.last_activity_at = 1.0, None, 2.0
        self.memory, self.current, self.tokens_total = "after ranking: peak RSS 178.5 MB", {"title": "Analyzing"}, 123456
        self.stages = [{"id": "collect", "label": "Collect transaction", "status": "done"},
                       {"id": "rank", "label": "Rank functions", "status": "pending"}]
        self.events = []
        self.resume_from = "prev000000000000"
        self.profile = "demo"
        self.first_candidates = ["transfer@0x6b175474e89094c44da98b954eedeac495271d0f"]
        self.candidates = [{"identities": ["mint@0xabc"], "ok": True, "reason": "", "tokens": 900, "finished_at": 3.0}]

    def meta(self):
        return {"id": self.id, "txn_hash": self.txn_hash, "chain": self.chain, "model": self.model,
                "provider": self.provider, "state": self.state, "created_at": self.created_at,
                "finished_at": self.finished_at, "last_activity_at": self.last_activity_at,
                "error": self.error, "memory": self.memory, "current": self.current, "stages": self.stages,
                "tokens_total": self.tokens_total, "resume_from": self.resume_from,
                "profile": self.profile, "first_candidates": self.first_candidates}


def test_the_record_carries_the_token_total_and_the_candidate_outcomes():
    doc = history.document(_Run())
    assert doc["tokens_total"] == 123456
    assert doc["resume_from"] == "prev000000000000"
    assert doc["candidates"][0]["identities"] == ["mint@0xabc"] and doc["candidates"][0]["ok"] is True
    assert doc["current_stage"] == "Collect transaction"


def test_the_record_carries_the_profile_and_the_named_first_candidates():
    """Without these, _restore() falls back to Run's "evidence" default and an archived demo run is reported as
    Evidence limits - a false claim about the limits it ran under."""
    doc = history.document(_Run())
    assert doc["profile"] == "demo"
    assert doc["first_candidates"] == ["transfer@0x6b175474e89094c44da98b954eedeac495271d0f"]
