"""The provider reports token usage on every response; the run log must carry it.

Without this line a finished run cannot answer "how many tokens did that cost", which is
the number that decides whether a free tier can carry the next chain.
"""
import io
from contextlib import redirect_stdout
from types import SimpleNamespace

from faultseeker.utils.agent import _report_usage


def _completion(prompt=None, completion=None, total=None):
    usage = SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion, total_tokens=total)
    return SimpleNamespace(usage=usage)


def test_usage_line_reports_both_counts():
    out = io.StringIO()
    with redirect_stdout(out):
        _report_usage(_completion(41229, 32, 41261))
    line = out.getvalue().strip()
    assert line == "[tokens] prompt 41229, completion 32, total 41261", line


def test_usage_line_survives_a_partial_report():
    out = io.StringIO()
    with redirect_stdout(out):
        _report_usage(_completion(1000, None, None))
    assert "[tokens] prompt 1000, completion 0, total 1000" in out.getvalue()


def test_no_usage_means_no_line():
    out = io.StringIO()
    with redirect_stdout(out):
        _report_usage(SimpleNamespace(usage=None))
    assert out.getvalue() == ""
