"""Offline worker with deterministic candidate durations and real checkpoint I/O."""
import json
import os
import time
from types import SimpleNamespace

from tests import pipeline_fakes as fakes
from faultseeker.function_analysis import function_analyzer as module
from faultseeker.server import worker


def main():
    fakes.install("ok", setattr)
    candidates = [(f"item{i:03d}", fakes.A) for i in range(361)]
    fakes.SCENARIOS["ok"] = (candidates, [], set(), set(), set())
    fakes.RANK["ok"] = json.dumps([f"{name}_{address}" for name, address in candidates])
    end = float(os.environ["FAULTSEEKER_SEGMENT_DEADLINE"])
    now = [end - 121 if os.environ.get("TEST_SEGMENT") else end - 400]
    module.time = SimpleNamespace(monotonic=lambda: now[0], time=time.time, sleep=time.sleep)

    def analyze(self):
        identity, = self._current_identities
        print("TEST analyzed " + identity, flush=True)
        self.potentially_vulnerable_functions[identity.replace("@", "_")] = {
            "confidence_score": [0.8], "depth": 1, "evidence": ["test evidence"]}
        now[0] += 1

    module.FunctionAnalyzer._function_analysis_init = analyze
    return worker.main()


if __name__ == "__main__":
    raise SystemExit(main())
