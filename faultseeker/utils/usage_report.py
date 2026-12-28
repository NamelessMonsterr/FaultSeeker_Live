"""Run-local accounting only. No prompts, responses or identities are stored."""
import re
from dataclasses import dataclass, asdict


@dataclass
class UsageReport:
    usage_records: int = 0
    estimated_records: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    unsplit_tokens: int = 0
    unsplit_records: int = 0
    successful_jobs: int = 0
    failed_jobs: int = 0
    zero_cost_failed_jobs: int = 0
    successful_job_tokens: int = 0
    failed_job_tokens: int = 0

    def receipt(self, prompt, output, total, estimated=False):
        self.usage_records += 1
        self.estimated_records += int(estimated)
        if (type(prompt) is int and type(output) is int and min(prompt, output) >= 0
                and prompt + output == total):
            self.input_tokens += prompt
            self.output_tokens += output
        else:
            self.unsplit_tokens += total
            self.unsplit_records += 1

    def job(self, ok, tokens):
        if ok:
            self.successful_jobs += 1
            self.successful_job_tokens += tokens
        else:
            self.failed_jobs += 1
            self.failed_job_tokens += tokens
            self.zero_cost_failed_jobs += int(tokens == 0)

    def export(self):
        return asdict(self)


def breakdown(data, used):
    """Only display complete, nonnegative counters that reconcile to the run."""
    if not isinstance(data, dict) or type(used) is not int:
        return {}
    keys = UsageReport.__dataclass_fields__
    if any(type(data.get(k)) is not int or data[k] < 0 for k in keys):
        return {}
    values = {k: data[k] for k in keys}
    jobs = values["successful_job_tokens"] + values["failed_job_tokens"]
    if (sum(values[k] for k in ("input_tokens", "output_tokens", "unsplit_tokens")) != used
            or jobs > used or values["zero_cost_failed_jobs"] > values["failed_jobs"]
            or max(values["estimated_records"], values["unsplit_records"]) > values["usage_records"]):
        return {}
    return dict(values, other_tokens=used - jobs)


def summarize_log(lines):
    """Read one historical run. A grouped job counts once, regardless of group size."""
    report = UsageReport()
    total = 0
    for line in lines:
        match = re.search(r"\[tokens\].*? prompt (\d+), completion (\d+), total (\d+)(.*)", line)
        if match:
            prompt, output, amount = map(int, match.groups()[:3])
            report.receipt(prompt, output, amount, "estimated" in match[4])
            total += amount
        job = re.search(r"\[candidates\] (\d+) recorded \((analysed|failed), (\d+) tokens\)", line)
        if job:
            if int(job[1]) != report.successful_jobs + report.failed_jobs + 1:
                raise ValueError("Missing or repeated job records. Use one continuous run log.")
            report.job(job[2] == "analysed", int(job[3]))
    counts = breakdown(report.export(), total)
    if not counts or not report.usage_records:
        raise ValueError("Missing or inconsistent usage records.")
    return dict(counts, run_tokens_used=total)


if __name__ == "__main__":
    import argparse
    import json
    parser = argparse.ArgumentParser(description="Summarize recorded usage for one saved log.")
    parser.add_argument("log")
    args = parser.parse_args()
    with open(args.log, encoding="utf-8") as stream:
        print(json.dumps(summarize_log(stream), indent=2))
