"""The candidate's own source must be in its context whether or not the model asks for it.

Source used to reach a candidate only when the model asked for it in a step. On the live service that meant a
candidate whose model never asked was analysed without source and then stopped by the adequacy check as
"source_unavailable" - run e0b857f14fb44840 lost transfer@0x6b175474 exactly that way, with no lookup ever recorded.

Pinned here: the prefetch runs before the analysis, puts the source into the initial prompt, keeps it available to
later steps, and reports a genuine absence honestly instead of pretending the source is present.
"""
import networkx as nx
import pytest

from faultseeker.function_analysis.function_analyzer import FunctionAnalyzer

ADDRESS = "0x6b175474e89094c44da98b954eedeac495271d0f"
IDENTITY = f"transfer@{ADDRESS}"
SOURCE = "function transfer(address dst, uint wad) external returns (bool) { return transferFrom(msg.sender, dst, wad); }"


def _bare():
    a = object.__new__(FunctionAnalyzer)
    a.fundflow_analysis = {'balance_change': {}}
    a.txn_seq = {'address_calls': {}}
    a.address_relation = nx.Graph()
    a._retrieved_sources = set()
    return a


def test_the_source_is_fetched_before_the_analysis_and_reaches_the_prompt(monkeypatch):
    a = _bare()
    monkeypatch.setattr(a, '_retrieve_source_code',
                        lambda address, function: [{'path': './Dai.sol', 'source_code': SOURCE}])

    section = a._prefetch_candidate_source([IDENTITY])

    assert IDENTITY in section, "the candidate's source should be held for its analysis"
    assert IDENTITY in a._retrieved_sources, "a fetched source must count as retrieved evidence"
    parts = a._prefetched_source_parts([IDENTITY])
    assert parts and SOURCE in parts[0].text, "the source text must be in the initial prompt"


def test_the_downloader_is_asked_when_the_store_has_nothing(monkeypatch):
    """The store only answers for addresses the ranking queued; a candidate outside it must still be looked up."""
    a = _bare()
    monkeypatch.setattr(a, '_retrieve_source_code', lambda address, function: [])
    monkeypatch.setattr(a, '_source_from_downloader',
                        lambda address, function: [{'path': './Dai.sol', 'source_code': SOURCE}])

    section = a._prefetch_candidate_source([IDENTITY])

    assert IDENTITY in section
    assert a._prefetched_source_parts([IDENTITY])[0].text == SOURCE


def test_no_source_is_reported_missing_not_invented(monkeypatch):
    a = _bare()
    monkeypatch.setattr(a, '_retrieve_source_code', lambda address, function: [])
    monkeypatch.setattr(a, '_source_from_downloader', lambda address, function: [])

    section = a._prefetch_candidate_source([IDENTITY])

    assert section == {}, "nothing was found, so nothing is claimed"
    assert IDENTITY not in a._retrieved_sources
    assert a._prefetched_source_parts([IDENTITY]) == []


def test_a_lookup_that_raises_is_a_gap_not_a_crash(monkeypatch):
    a = _bare()

    def boom(address, function):
        raise RuntimeError("downloader exploded")

    monkeypatch.setattr(a, '_retrieve_source_code', boom)
    monkeypatch.setattr(a, '_source_from_downloader', boom)

    assert a._prefetch_candidate_source([IDENTITY]) == {}


def test_later_steps_see_the_prefetched_source(monkeypatch):
    a = _bare()
    monkeypatch.setattr(a, '_retrieve_source_code', lambda address, function: [])
    a._prefetched_source = {IDENTITY: [{'path': './Dai.sol', 'source_code': SOURCE}]}

    related = a._retrieve_related_info(ADDRESS, 'transfer')

    assert related.get('function_source_code'), "the related-info view must carry the prefetched source"
    assert related['function_source_code'][0]['source_code'] == SOURCE


def test_the_source_is_released_after_the_candidate(monkeypatch):
    a = _bare()
    a._prefetched_source = {IDENTITY: [{'path': './Dai.sol', 'source_code': SOURCE}]}
    a._candidate_index = 0
    a._memory_line = lambda label: None
    monkeypatch.setattr(a, '_run_candidate_impl', lambda identities, label, budget_raised=False: 'done')

    a._run_candidate([IDENTITY], 'transfer')

    assert a._prefetched_source == {}, "512 MiB box: one candidate's source must not outlive its verdict"


def test_a_failed_lookup_is_recorded_with_its_reason(monkeypatch, capsys):
    """A prefetch that finds nothing must say why on the run's own log: a silent empty section is undiagnosable."""
    a = _bare()

    def _boom(address, function):
        raise RuntimeError("Sourcify answered HTTP 429")

    monkeypatch.setattr(a, '_retrieve_source_code', _boom)
    monkeypatch.setattr(a, '_source_from_downloader', _boom)

    section = a._prefetch_candidate_source([IDENTITY])

    assert section == {}
    assert 'RuntimeError: Sourcify answered HTTP 429' in a._prefetch_failures[IDENTITY]
    printed = capsys.readouterr().out
    assert 'prefetch' in printed and 'RuntimeError: Sourcify answered HTTP 429' in printed
    assert '0 of 1 candidate(s)' in printed


def test_an_unparseable_identity_is_reported_not_silently_dropped(capsys):
    a = _bare()

    assert a._prefetch_candidate_source(["transfer@not-an-address"]) == {}
    assert 'not a parseable function@address' in capsys.readouterr().out


def test_a_fetched_source_counts_in_the_provenance_report():
    """sources_used used to count only the store's own mapping, which a prefetched source never enters."""
    a = _bare()
    a.contract_info = {}
    a._retrieved_sources = {IDENTITY, "approve@0x0000000000000000000000000000000000000001"}

    assert a.source_provenance_report()['sources_used'] == 2


def test_a_prefetched_source_still_counts_after_the_attempt_clears_its_own_set(monkeypatch):
    """_retrieved_sources is cleared at the start of every attempt, so the report needs the run-long mark."""
    a = _bare()
    a.contract_info = {}
    monkeypatch.setattr(a, '_retrieve_source_code',
                        lambda address, function: [{'path': './Dai.sol', 'source_code': SOURCE}])
    a._prefetch_candidate_source([IDENTITY])
    a._retrieved_sources = set()          # what _run_candidate_impl does before each attempt

    assert a.source_provenance_report()['sources_used'] == 1


SENECA_ADDRESS = "0x65c210c59b43eb68112b7a4f75c8393c36491f06"
SENECA_IDENTITY = f"performOperations@{SENECA_ADDRESS}"


def _with_candidate(a, function, address, has_source_in_summary=False):
    a.function_call_info_summary = {
        'pattern': [{'function': function, 'address': address}],
        'function_call_related_info': {
            f"{function}::{address}": {'function_source_code': SOURCE if has_source_in_summary else ''}},
    }
    return a


def test_a_camel_case_candidate_sees_its_prefetched_source():
    """Seneca run 544a16ae stopped performOperations@0x65c210... as source_unavailable with the source in hand:
    the retrieved set had been lower-cased whole, so `performOperations@...` was compared against `performoperations@...`.
    """
    a = _with_candidate(_bare(), 'performOperations', SENECA_ADDRESS)
    a._prefetched_source = {SENECA_IDENTITY: [{'path': './Chamber.sol', 'source_code': SOURCE}]}

    context = a._candidate_context()

    assert context == [(f"performOperations_{SENECA_ADDRESS}", True)], \
        "a camelCase function's source must match its own candidate"


def test_a_camel_case_candidate_sees_its_step_fetched_source():
    a = _with_candidate(_bare(), 'transferFrom', SENECA_ADDRESS)
    a._retrieved_sources = {f"transferFrom@{SENECA_ADDRESS}"}

    assert a._candidate_context() == [(f"transferFrom_{SENECA_ADDRESS}", True)]


def test_the_address_case_does_not_matter_but_the_function_case_does():
    """Addresses arrive in more than one case from the explorer, trace and source APIs; function names do not."""
    a = _with_candidate(_bare(), 'performOperations', SENECA_ADDRESS)
    a._prefetched_source = {f"performOperations@{SENECA_ADDRESS.upper().replace('0X', '0x')}": [{'source_code': SOURCE}]}

    assert a._candidate_context() == [(f"performOperations_{SENECA_ADDRESS}", True)]
    assert FunctionAnalyzer._source_key('Foo@0xAbC') == 'Foo@0xabc'
    assert FunctionAnalyzer._source_key('foo@0xAbC') != FunctionAnalyzer._source_key('Foo@0xAbC')


def test_a_differently_cased_function_is_not_credited():
    a = _with_candidate(_bare(), 'foo', SENECA_ADDRESS)
    a._prefetched_source = {f"Foo@{SENECA_ADDRESS}": [{'source_code': SOURCE}]}

    assert a._candidate_context() == [(f"foo_{SENECA_ADDRESS}", False)]
