import json
import pickle
from contextlib import ExitStack, contextmanager
import logging
import math
import os
import re
import signal
import sys
import threading
import networkx as nx
from copy import deepcopy
import time
from faultseeker.data_collection import signature_lookup
from faultseeker.utils.agent import transcript as _agent_transcript
from faultseeker.data_collection.contract_downloader import ContractDownloader, ContractInfoStore
from faultseeker.function_analysis.function_ranker import RankingResult
from faultseeker.prompts.answer_first import OBJECT_FIRST, ARRAY_FIRST, TREE_FIRST, ADEQUACY_FIRST
from faultseeker.prompts.function_analysis import (
    OrchestrationSessionPrompts,
    TaskCoordinatorPrompts,
    WorkerPrompts,
    VulnerabilityAnalysisPrompts,
    LocalTaskPrompts,
)
from faultseeker.budget import Part, REQUIRED
from faultseeker.utils.agent import (AbstractAgent, InputLimitExceeded, ModelResponseError, ProviderFailure, deadline,
                                     item_coverage, logical_call, provider_stage, remaining_seconds, stage_attempt, tokens_spent,
                                     token_budget, check_token_limits, analysis_request_seconds)
from faultseeker.utils.evidence import normalize_confidence, normalize_evidence
from faultseeker.utils.identity import IdentityError, parse_identity, resolve_identity
from faultseeker.utils.solidity_selectors import (function_matches_selector, is_bare_selector, normalize_selector,
                                                   selector_from_function_source)
from faultseeker.utils.utils import build_agent
from faultseeker.providers import load_registry


# Maximum number of model requests permitted for one task-selection operation.
# Includes the initial request and all formatting/structured-response retries.
MAX_TASK_SELECTION_ATTEMPTS = 4


# Resume across runs: a chain that cannot finish inside one window carries the candidates it did analyse into the next run
# instead of paying for them again. Only the CUMULATIVE state travels (findings, memos, counters); per-candidate scratch
# (task tree, current task, understanding) is rebuilt by the candidate that owns it. The carry is refused unless the
# transaction and chain match, because findings are grounded in this transaction's trace.
CARRY_VERSION = 1
_CARRY_STATE_FIELDS = ("potentially_vulnerable_functions", "children_call_memo", "children_call_memo_single",
                       "verdict_rejections", "reduction_log")

_CANDIDATE_ATTEMPT_STATE_FIELDS = (
    "task_tree",
    "function_call_info_summary",
    "current_task",
    "processing_result",
    "understanding_result",
    "potentially_vulnerable_functions",
    "children_call_memo_single",
    "children_call_memo",
    "repeated_patterns",
    "verdict_rejections",
    "reduction_log",
)


# Keep both structured ranking requests low effort unless explicitly configured.
RANKING_REASONING_EFFORT = os.environ.get("FAULTSEEKER_RANKING_REASONING_EFFORT", "low").strip() or "low"
RANKING_RETRY_REASONING_EFFORT = os.environ.get("FAULTSEEKER_RANKING_RETRY_REASONING_EFFORT", "low").strip() or "low"


class _SegmentExpired(BaseException):
    """Escape inner model/tool retry handlers without recording an item failure."""


class _CandidateExpired(BaseException):
    """Interrupt a blocked tool without being swallowed by a task's error handler."""


class AllProvidersDegraded(RuntimeError):
    """No eligible model remains for this run."""


class CandidateIncomplete(RuntimeError):
    """A candidate's task loop ended without an explicit completion signal (iteration limit, or stopped by an error)."""

    def __init__(self, message, retryable=False, provider_kind=None, provider_error=None):
        self.provider_error = provider_error
        self.provider_kind = provider_kind
        super().__init__(message)
        self.retryable = bool(retryable)


class FunctionAnalysisIncomplete(RuntimeError):
    """Stage 2 attempted candidates it could not analyze. Raised instead of returning a result that would look complete."""


_URL = re.compile(r'(https?|wss?)://([^/\s]+)\S*')
_SECRET_SHAPES = (
    re.compile(r'sk-[A-Za-z0-9_\-]{8,}'),
    re.compile(r'(?i)bearer\s+[A-Za-z0-9._~+/\-]{8,}=*'),
    re.compile(r'(?i)((?:api[_-]?key|token|secret|password|authorization)["\']?\s*[:=]\s*["\']?)[^\s"\',;)]{6,}'),
)


def scrub_error(text, limit=200):
    """Bounded, secret-free text for an exception message: URLs are cut to their host, key-shaped strings and any
    secret-named environment value are masked."""
    text = _URL.sub(lambda m: f"{m.group(1)}://{m.group(2)}/...", str(text))
    for shape in _SECRET_SHAPES:
        text = shape.sub(lambda m: (m.group(1) if m.groups() else '') + '[redacted]', text)
    for name, value in os.environ.items():
        if len(value) >= 8 and re.search(r'KEY|TOKEN|SECRET|PASSWORD', name, re.I):
            text = text.replace(value, '[redacted]')
    return ' '.join(text.split())[:limit]


# A verdict only counts as a finding at or above this score. Below it the model has said, in its own scale, that the
# function is not the fault: the Euler chain filed DAI's transfer and approve at 0.05, which are noise, alongside the
# real 0.95 on donateToReserves. One constant, so the bar can be tuned in one place.
FINDING_CONFIDENCE_THRESHOLD = float(os.environ.get("FAULTSEEKER_FINDING_THRESHOLD", "0.5") or 0.5)


class PartialRanking(RuntimeError):
    """The ranker omitted candidates it was given."""


class FunctionAnalyzer:

    def __init__(self,
                 model='gpt-4o-mini',
                 carry_out=None,
                 carry_in=None,
                 carry_in_label=''):
        self.carry_out = carry_out or ''          # where this run keeps the candidates it finished
        self.carry_in = carry_in or ''            # the previous run's carry file, when this run resumes
        self.carry_in_label = carry_in_label or ''  # that run's id, for the report
        self.resumed_from = None                  # set by _carry_load; None means a cold run
        self.carried_identities = set()

        # Initialize all prompt classes
        self.session_prompts = OrchestrationSessionPrompts()
        self.task_prompts = TaskCoordinatorPrompts()
        self.function_prompts = WorkerPrompts()
        self.vulnerability_prompts = VulnerabilityAnalysisPrompts()
        self.local_task_prompts = LocalTaskPrompts()

        self._build_agents(model)
        self._configured_lanes = load_registry().analysis_lanes(model)
        self._lanes = self._configured_lanes.copy()

        self.task_tree = ''
        self.function_call_info_summary = {}
        self.current_task = ''
        self.processing_result = ''
        self.understanding_result = ''
        self.potentially_vulnerable_functions = {}
        self.children_call_memo_single = {}
        self.children_call_memo = {}
        self.repeated_patterns = []
        self.ranking_problem = ''             # why the ranking reply was unusable ('' when it was fine)
        self.examined_function_memo = []      # identities ('function@address', lower-case) analyzed successfully
        self.failed_function_memo = {}        # identity -> number of failed attempts (history; never cleared)
        self.attempted_function_memo = []     # identities whose analysis was attempted at least once
        self.unresolved_failures = {}         # identity -> bounded, redacted error; removed when a retry succeeds
        self.evidence_gaps = {}               # identity -> what the analysis had to do without (e.g. no function source code)

    def _build_agents(self, model):
        self.txn_analyzer_model = model
        # Initialize agents with session prompts
        self.reasoning_agent = build_agent(self.session_prompts.function_call_reasoning_init, model)
        self.reasoning_agent._usage_label = 'stage2:reasoning'
        self.generation_agent = build_agent(self.session_prompts.function_call_task_generation_init, model)
        self.generation_agent._usage_label = 'stage2:generation'
        self.processing_agent = build_agent(self.session_prompts.function_call_info_processing_init, model)
        self.processing_agent._usage_label = 'stage2:processing'
        self.organization_agent = build_agent(self.session_prompts.function_call_organization_init, model)
        self.organization_agent._usage_label = 'stage2:organization'
        self.children_call_filtering_agent = build_agent(self.session_prompts.function_call_children_call_filtering_init, model)
        self.children_call_filtering_agent._usage_label = 'stage2:children-filter'
        self.agent = build_agent("", model)
        self.agent._usage_label = 'stage2:other'

    def _get_function_call_depth(self, function_call):
        temp = function_call.rsplit('_',1)
        function_name = temp[0].lower()
        address = temp[1].lower()
        key = f"{function_name}::{address}"
        current_depth = 0
        if key in self.tx_analysis['function_call_loc_memo']:
            for call in self.tx_analysis['function_call_loc_memo'][key]:
                if len(call['depth']) > current_depth:
                    current_depth = len(call['depth'])
        return current_depth
        
    def _retrieve_function_call_by_depth(self, depth , function_name, get_children=False):
        depth_temp = depth[:-1]
        current = deepcopy(self.trace)
        for d in depth_temp:
            current = current[d]['children']
        if get_children:
            output = []
            for c in current[depth[-1]]['children']:
                if c['function']:
                    if (c['function'] == function_name) and (c['call_type'] == 'delegatecall'):
                        output.extend(deepcopy(c['children']))
                    elif c['type'] not in ['return']:
                        output.append(deepcopy(c))      
            for c in output:                    
                c['children'] = [f"[{child['call_type']}]{child['address']}::{child['function']}({child['params']})" for child in c['children'] if child['function']]
            return output
        if depth[-1] < len(current):
            output = deepcopy(current[depth[-1]])
            output['children'] = [f"[{child['call_type']}]{child['address']}::{child['function']}({child['params']})" for child in output['children'] if child['function']]
            return output
        
    @staticmethod
    def _children_memo_key(function, address):
        """One normalisation for both storing and looking up children context."""
        return f"{function}_{str(address).lower()}"

    @classmethod
    def _canonical_key(cls, key):
        name, address = cls._split_function_key(key)
        return cls._children_memo_key(name, address)

    @staticmethod
    def _split_function_key(key):
        """'safe_transfer_0xabc' -> ('safe_transfer', '0xabc'). The address is whatever follows the LAST underscore."""
        name, sep, address = key.rpartition('_')
        return (name, address) if sep else (key, '')

    def _retrieve_chidlren_calls_memo_single(self, function, address):
        # Per-candidate context is cleared first: a miss must yield an empty context, never the previous function's.
        self.children_call_memo_single = {}
        stored = self.children_call_memo.get(self._children_memo_key(function, address))
        if stored is not None:
            self.children_call_memo_single = deepcopy(stored)      # a copy: later filtering must not edit the memo

    def select_high_appreance_count_children_calls(self):
        function_info = {}
        # Filter out read-only functions and standard safe state-changing functions
        filtered_list = [
            # ERC20 read-only functions
            'totalSupply', 'balanceOf', 'allowance', 'decimals', 'name', 'symbol',
            # ERC721 read-only functions
            'ownerOf', 'balanceOf', 'tokenURI', 'getApproved', 'isApprovedForAll',
            # Uniswap/DEX read-only functions
            'token0', 'token1', 'getReserves', 'getAmountOut', 'getAmountIn',
            'getAmountsOut', 'getAmountsIn', 'factory', 'pair', 'getPair',
            # Other common read-only functions
            'paused', 'owner', 'admin', 'isPaused', 'totalShares', 'pricePerShare',
            # Standard state-changing functions (usually safe)
            'transfer', 'transferFrom', 'approve'
        ]
        filtered_list = [func.lower() for func in filtered_list]
        selected_functions = {}
        functions_to_be_included = {}
        for k,v in self.children_call_memo_single.items():
            function_name = k.split('::')[0]
            v_param_lower = str(v['params']).lower()
            for vi in self.txn_seq['created_address']:
                if vi.lower() in v_param_lower:
                    v['note'] = f"created address {vi} in params (this could suggest a risky action for insufficient validation if related to token transfers)"
                    function_info[k] = {'count': v['count'],'note': v['note']}
                    break
            if function_name.lower() not in filtered_list:
                selected_functions[k] = v
                if function_name.lower().startswith('set'):
                    functions_to_be_included[function_name] = v
        self.children_call_memo_single = selected_functions
        for k,v in sorted(self.children_call_memo_single.items(), key=lambda x: x[1]['count'], reverse=True)[:33]:
            if k not in function_info:
                function_info[k] = v['count']
        for k,v in sorted(functions_to_be_included.items(), key=lambda x: x[1]['count'], reverse=True)[:3]:
            if k not in function_info:
                function_info[k] = v['count']
        return function_info
    
    def _retrieve_function_calls(self, function_call):
        function_calls = []
        if isinstance(function_call, dict):
            function_name = function_call['function']
            address = function_call['address']
        else:
            function_name = function_call[1]
            address = function_call[0]
        if ('function' in self.function_call_info_summary) and (function_name == self.function_call_info_summary['function']):
            if 'calls' not in self.current_task:
                param_memo = []
                for call in self.function_call_info_summary['calls']:
                    if call['params'] not in param_memo:
                        param_memo.append(call['params'])
                        call_copy = deepcopy(call)
                        call_copy['function'] = function_name
                        function_calls.append(call_copy)
        else:
            key = f"{function_name}::{address}".lower()
            memo = []
            if key in self.tx_analysis['function_call_loc_memo']:
                for call in self.tx_analysis['function_call_loc_memo'][key]:
                    if call['params'] not in memo:
                        memo.append(call['params'])
                        function_calls.append(self._retrieve_function_call_by_depth(call['depth'],function_name=function_name))
        return function_calls
    
    def _retrieve_children_calls(self, function_name, address):
        calls = []
        function_calls = []
        if ('function' in self.function_call_info_summary) and (function_name == self.function_call_info_summary['function']):
            calls = self.function_call_info_summary['calls']
        else:
            key = f"{function_name}::{address}".lower()
            if key in self.tx_analysis['function_call_loc_memo']:
                calls = self.tx_analysis['function_call_loc_memo'][key]
        if calls:
                memo = []
                for call in calls:
                    if call['params'] not in memo:
                        memo.append(call['params'])
                        function_calls.extend(self._retrieve_function_call_by_depth(call['depth'],function_name=function_name,get_children=True))
        return function_calls

    # -- model-supplied structures: validate before use ----------------------------------------------------------
    _ADDRESS = re.compile(r'^0x[0-9a-fA-F]{40}$')

    @classmethod
    def _is_address(cls, value):
        """0x followed by exactly 40 hex digits. Required before any model-influenced contract lookup."""
        return isinstance(value, str) and bool(cls._ADDRESS.match(value.strip()))

    @classmethod
    def _call_ref(cls, entry, legacy_order):
        """(function, address) from one model-supplied reference, or None when it is malformed.

        Supported forms: {"function": f, "address": a} (also "function_name"), and a 2-item list/tuple of strings. In a
        pair the address is the element that looks like one; if neither (or both) does, `legacy_order` decides
        ('address_first' or 'function_first'). Plain strings, numbers and other shapes are rejected, never indexed.
        """
        if isinstance(entry, dict):
            function, address = entry.get('function', entry.get('function_name')), entry.get('address')
        elif isinstance(entry, (list, tuple)) and len(entry) == 2:
            first, second = entry
            if cls._is_address(first) and not cls._is_address(second):
                address, function = first, second
            elif cls._is_address(second) and not cls._is_address(first):
                function, address = first, second
            elif legacy_order == 'address_first':
                address, function = first, second
            else:
                function, address = first, second
        else:
            return None
        if isinstance(function, str) and function.strip() and isinstance(address, str) and address.strip():
            return function.strip(), address.strip()
        return None

    @staticmethod
    def _entries(value):
        """The list of entries in a model-supplied section: a list/tuple as is, a lone dict as one entry, else none
        (in particular a string is never iterated character by character)."""
        if isinstance(value, (list, tuple)):
            return list(value)
        if isinstance(value, dict):
            return [value]
        return []

    def _same_function_next_address(self, function_name, address):
        """Existing rule: if the next high-count child entry is the same function on another contract, use that one."""
        children = self.function_call_info_summary.get('high_appreance_count_children_calls') or {}
        key = f'{function_name}::{address}'
        if key in children:
            key_list = list(children.keys())
            index = key_list.index(key)
            if index + 1 < len(key_list):
                next_function_name, _, next_address = key_list[index + 1].partition('::')
                if next_function_name == function_name and self._is_address(next_address):
                    return next_address
        return address

    def _retrieve_additional_info(self, additional_info):
        prompt = self._fit_prompt(self.generation_agent, [
            Part('instructions', OBJECT_FIRST + self.function_prompts.retrieve_additional_info, REQUIRED),
            Part('current available information (label)', "Current available information:", REQUIRED),
            *self._dict_parts(self.function_call_info_summary, 'candidate evidence', fmt='repr'),
            Part('additional information (label)', "\nAdditional information to be reorganized:", REQUIRED),
            Part('additional information to reorganize', str(additional_info), REQUIRED)], 'additional information')
        # The reply as a whole must be a JSON object (else ModelResponseError: the step fails and the loop handles it);
        # individual malformed entries inside it are optional pieces and are skipped.
        formatted_additional_info = self.generation_agent.query_json(prompt, expect=dict)
        output = {}
        function_call = []
        for entry in self._entries(formatted_additional_info.get('function_call')):
            ref = self._call_ref(entry, 'address_first')
            if ref:
                function_call.extend(self._retrieve_function_calls({'function': ref[0], 'address': ref[1]}))
        if function_call:
            output['function_call'] = function_call
        children_call = {}
        for entry in self._entries(formatted_additional_info.get('children_calls')):
            ref = self._call_ref(entry, 'function_first')
            if ref:
                children_call[f'{ref[0]}::{ref[1]}'] = self._retrieve_children_calls(ref[0], ref[1])
        if children_call:
            output['children_calls (i.e., for {k:v}, v is the children calls of k)'] = children_call
        raw_source = formatted_additional_info.get('source_code')
        source_code = {}
        for entry in self._entries(raw_source):
            ref = self._call_ref(entry, 'address_first')
            if not ref or not self._is_address(ref[1]):
                continue                                   # malformed entry or not a real address: never look it up
            function_name, address = ref[0], self._same_function_next_address(ref[0], ref[1])
            retrieved_source_code = self._retrieve_source_code(address, function_name)
            if any(isinstance(item, dict) and str(item.get('source_code') or '').strip()
                   for item in retrieved_source_code or []):
                self._mark_source_used(self._identity(function_name, address))
            fallback = ('no source code found, proceed to other analysis for other functions'
                        if isinstance(raw_source, dict) else 'no source code found, proceed to other analysis')
            source_code[f'{function_name}_{address}'] = retrieved_source_code if retrieved_source_code else fallback
        if source_code:
            output['source_code'] = source_code
        raw_balance = formatted_additional_info.get('balance_change')
        balance_change = {}
        for address in ([raw_balance] if isinstance(raw_balance, str) else self._entries(raw_balance) if not isinstance(raw_balance, dict) else []):
            if not isinstance(address, str):
                continue
            address = address.lower()
            if address in self.fundflow_analysis['balance_change']:
                balance_change[address] = deepcopy(self.fundflow_analysis['balance_change'][address])
            for addr in self.fundflow_analysis['balance_change']:
                if addr != address:
                    if address in self.fundflow_analysis['balance_change'][addr]:
                        balance_change[addr] = deepcopy(self.fundflow_analysis['balance_change'][addr])
        if balance_change:
            output['balance_change'] = balance_change
        return output

    @staticmethod
    def _normalize_task(task):
        """Validates a model-selected task in place and returns it; raises ModelResponseError when a REQUIRED part is
        wrong. Required: a JSON object with a non-empty string task_description (or description). Optional and skipped
        when malformed: additional_information (anything but text, a list or an object becomes empty)."""
        if not isinstance(task, dict):
            raise ModelResponseError(
                f"the selected task is not a JSON object (got {type(task).__name__})"
            )

        description = task.get('description')
        if not (isinstance(description, str) and description.strip()):
            description = task.get('task_description')

        if not (isinstance(description, str) and description.strip()):
            raise ModelResponseError(
                "the selected task has no usable task_description: "
                "it must be a non-empty string "
                f"(got {type(task.get('task_description', task.get('description'))).__name__})"
            )

        task['task_description'] = description

        if not isinstance(task.get('additional_information'), (str, list, dict)):
            task['additional_information'] = ''

        return task


    def _perform_task(self):
        self._normalize_task(self.current_task)
        self.current_task['additional_information'] = self._retrieve_additional_info(str(self.current_task['additional_information'])+ self.current_task['task_description'])
        processing_prompt = self._fit_prompt(
            self.processing_agent,
            self._template_parts(self.function_prompts.function_call_info_processing,
                                 {'selected_task': self._dict_parts(self.current_task, 'selected task')}),
            'task processing')
        self.processing_result = self.processing_agent.query_text(processing_prompt)
        logging.info(f"Processing result: {self.processing_result}")

    @logical_call()
    def _select_task(self):
        task_selection_prompt = self._fit_prompt(
            self.generation_agent,
            self._template_parts(OBJECT_FIRST + self.function_prompts.function_call_task_selection, {
                'task_tree': (str(self.task_tree), 'history'),
                'function_call_info_summary': self._dict_parts(self.function_call_info_summary, 'candidate evidence', fmt='repr'),
                'current_understanding': (str(self.understanding_result), 'history')}),
            'task selection')

        problem = ''
        cutoff_retry = False
        for attempt in range(MAX_TASK_SELECTION_ATTEMPTS):
            message = (
                task_selection_prompt
                if attempt == 0
                else (
                    OBJECT_FIRST + "The previous task selection was unusable. "
                    "Please reformat the task into a standard JSON object "
                    "with a non-empty task_description. Preserve the original "
                    "requested task and do not invent missing information."
                )
            )

            if cutoff_retry:
                # Preserve the evidence: a failed transport turn adds no usable history.
                _, marker, context = task_selection_prompt.partition("Task tree:")
                context = (marker + context).partition("Return your answer in the following JSON")[0] if marker else task_selection_prompt
                message = OBJECT_FIRST + "Return only one compact JSON object with a nonempty task_description. No prose.\n" + context
            try:
                # One model request per iteration; no nested query_json retries.
                task = self.generation_agent.query_json_once(
                    message,
                    expect=dict
                )

                # Validate each reply before accepting it. Invalid required fields
                # consume one selection attempt just like malformed structured data.
                task = self._normalize_task(task)

            except ProviderFailure as exc:
                if (exc.kind in ("truncated", "output_limit") and not cutoff_retry
                        and attempt + 1 < MAX_TASK_SELECTION_ATTEMPTS):
                    cutoff_retry = True
                    continue
                raise

            except ModelResponseError as exc:
                problem = str(exc)
                if cutoff_retry:
                    break
                continue

            self.current_task = task
            logging.info(f"Selected task: {self.current_task}")
            return

        raise CandidateIncomplete(
            f"no usable task after {attempt + 1} model requests: {problem}",
            retryable=True
        ) from None

    @logical_call()
    def _read_task_tree(self, prompt):
        try:
            text = self.reasoning_agent.query_text(prompt)
        except ProviderFailure as exc:
            if exc.kind not in ("output_limit", "truncated"):
                raise
            text = self.reasoning_agent.query_text(
                TREE_FIRST + "Only the compact tree.\n" + prompt.removeprefix(TREE_FIRST))
        # Older agents supply the numbered tree directly.
        if not text.lstrip().startswith("{"):
            return text
        try:
            tree, _ = json.JSONDecoder().raw_decode(text.lstrip())
        except ValueError:
            raise ModelResponseError("Incomplete task tree object") from None
        if not isinstance(tree.get("task_tree"), str) or not tree["task_tree"].strip():
            raise ModelResponseError("Missing task_tree text")
        return tree["task_tree"]

    def _update_task_tree(self):
        prompt = self._fit_prompt(
            self.reasoning_agent,
            self._template_parts(TREE_FIRST + self.task_prompts.update_task_tree, {
                'task_tree': (str(self.task_tree), 'history'),
                'current_understanding': (str(self.understanding_result), 'history'),
                'task_completed': (str(self.processing_result), 'context')}),
            'task tree update')
        self.task_tree = self._read_task_tree(prompt)
        logging.info(f"Task tree: {self.task_tree}")

    # ---- budgeted prompts: what is required, what may be reduced, in which order ------------------------------------------
    # Tiers (faultseeker.budget): REQUIRED is never reduced. Reducible evidence goes in this order when a request does not fit:
    # history (earlier understanding, task tree), context (balances, relations, children calls), source (function source code),
    # trace (the candidate's own call data) last. Everything that is reduced is recorded (reduction_log) and reported.
    _KEY_TIERS = {
        'function': REQUIRED, 'address': REQUIRED, 'appreance_count': REQUIRED, 'note': REQUIRED,
        'task_description': REQUIRED, 'description': REQUIRED,
        'calls': 'trace', 'address_calls': 'trace', 'function_call': 'trace',
        'function_source_code': 'source', 'source_code': 'source', 'function_call_related_info': 'source', 'address_related_info': 'source',
    }

    def _tier_of_key(self, key):
        return self._KEY_TIERS.get(key, 'context')

    def _dict_parts(self, value, label, fmt='json', nested=('additional_information',)):
        """A dict rendered as `{k: v, ...}` text split into one part per key, each with its tier. Unknown keys are 'context'."""
        show = json.dumps if fmt == 'json' else repr
        if not isinstance(value, dict):
            return [Part(label, show(value), 'context')]
        parts = [Part(f"{label} (open)", '{', REQUIRED)]
        for n, (key, item) in enumerate(value.items()):
            lead = (', ' if n else '') + show(key) + ': '
            if key in nested and isinstance(item, dict):
                parts.append(Part(f"{label}.{key} (open)", lead, REQUIRED))
                parts.extend(self._dict_parts(item, f"{label}.{key}", fmt, nested=()))
            else:
                parts.append(Part(f"{label}.{key}", lead + show(item), self._tier_of_key(key)))
        parts.append(Part(f"{label} (close)", '}', REQUIRED))
        return parts

    def _template_parts(self, template, fields):
        """Parts of a prompt template: its literal text is REQUIRED; each {field} becomes the part(s) given in `fields`
        (a list of Part, or a (text, tier) pair)."""
        import string
        parts = []
        for literal, name, _spec, _conv in string.Formatter().parse(template):
            if literal:
                parts.append(Part('instructions', literal, REQUIRED))
            if name is not None:
                value = fields[name]
                parts.extend(value if isinstance(value, list) else [Part(name, value[0], value[1])])
        return parts

    def _fit_prompt(self, agent, parts, step):
        """The prompt text within the agent's input budget, recording whatever had to be reduced for the candidates being analyzed.
        Raises InputLimitExceeded (the candidate fails closed) when the required parts alone do not fit."""
        text, reductions = agent.fit(parts)
        if reductions:
            self._note_reductions(step, reductions)
        return text

    def _note_reductions(self, step, reductions):
        log = self.__dict__.setdefault('reduction_log', {})
        for identity in (getattr(self, '_current_identities', None) or ['(unattributed)']):
            entries = log.setdefault(identity, [])
            for r in reductions:
                record = dict(r, step=step)
                same = next((e for e in entries if e['step'] == step and e['section'] == r['section']), None)
                if same is None:
                    if len(entries) < 60:
                        entries.append(record)
                elif record['kept_bytes'] < same['kept_bytes']:
                    same.update(record)

    def _update_current_understanding(self, is_init=False):
        understanding_prompt = self._fit_prompt(
            self.organization_agent,
            self._template_parts(self.function_prompts.function_call_organization_function_call,
                                 {'function_call_info_summary': self._dict_parts(self.function_call_info_summary, 'candidate evidence')}),
            'understanding')
        self.understanding_result = self.organization_agent.query_text(understanding_prompt)
        logging.info(f"Current understanding: {self.understanding_result}")

    _VERDICT_KEY = re.compile(r'^.+_0x[0-9a-fA-F]{40}$')

    def _candidate_context(self):
        """[(identifier, has_source)] for the candidate(s) of the analysis in progress: `<function>_<address>` exactly as the
        model is told to key its verdict, and whether that function's source code is in the analysis context."""
        s = self.function_call_info_summary if isinstance(self.function_call_info_summary, dict) else {}
        out = []
        if isinstance(s.get('pattern'), list):
            related = s.get('function_call_related_info') or {}
            for f in s['pattern']:
                if isinstance(f, dict) and f.get('function') and f.get('address'):
                    info = related.get(f"{f['function']}::{f['address']}") or {}
                    out.append((f"{f['function']}_{f['address']}", bool(info.get('function_source_code'))))
        elif s.get('function'):
            if s.get('address'):
                out.append((f"{s['function']}_{s['address']}", bool(s.get('function_source_code'))))
            for address, info in (s.get('address_related_info') or {}).items():
                out.append((f"{s['function']}_{address}", bool(isinstance(info, dict) and info.get('function_source_code'))))
        seen, unique = set(), []
        retrieved = {self._source_key(i) for i in (getattr(self, '_retrieved_sources', ()) or ())}
        retrieved.update(self._source_key(k) for k in (getattr(self, '_prefetched_source', None) or {}))
        cited = {self._source_key(i) for i in (getattr(self, '_cited_sources', ()) or ())}
        for identifier, has_source in out:
            if identifier not in seen:
                seen.add(identifier)
                name, _, address = identifier.rpartition('_')
                key = self._source_key(f"{name}@{address}")
                unique.append((identifier, has_source or key in retrieved or key in cited))
        return unique

    @staticmethod
    def _source_key(identity):
        """`function@address` with only the address normalised, for matching a source to the candidate that needs it.

        The whole identity used to be lower-cased here, which erased the case of the function name. Solidity names are
        case-sensitive, so every camelCase candidate read as source-less: Seneca run 544a16ae stopped
        performOperations@0x65c210... and transferFrom@0xb05cab... as source_unavailable while both sources were in the
        retrieved set - `performOperations@...` against `performoperations@...` never matched. Addresses are lower-cased
        because the same address is written in more than one case by the explorer, trace and source APIs.
        """
        name, _, address = str(identity).strip().rpartition('@')
        return f"{name}@{address.strip().lower()}"

    def _record_evidence_gaps(self):
        for identity in (getattr(self, '_current_identities', None) or []):
            if getattr(self, '_adequacy_unconfirmed', False):
                gaps = self.evidence_gaps.setdefault(identity, [])
                if self._ADEQUACY_GAP not in gaps:
                    gaps.append(self._ADEQUACY_GAP)
            if self.__dict__.get('reduction_log', {}).get(identity):
                gaps = self.evidence_gaps.setdefault(identity, [])
                if self._INPUT_LIMIT_GAP not in gaps:
                    gaps.append(self._INPUT_LIMIT_GAP)
        for identifier, has_source in self._candidate_context():
            function, _, address = identifier.rpartition('_')
            identity = self._identity(function, address)
            if has_source:
                gaps = self.evidence_gaps.get(identity, [])
                if 'no function source code' in gaps:
                    gaps.remove('no function source code')
                    if not gaps:
                        del self.evidence_gaps[identity]
            else:
                gaps = self.evidence_gaps.setdefault(identity, [])
                if 'no function source code' not in gaps:
                    gaps.append('no function source code')

    def _selector_of_name(self, name, address):
        """The 4-byte selector of one candidate function, proven from its downloaded source, or None when it cannot be."""
        entries = (getattr(self, 'contract_info', None) or {}).get(str(address or '').lower()) or {}
        selectors = set()
        for entry in (entries.get(name) or []):
            content = entry.get('content') if isinstance(entry, dict) else None
            if isinstance(content, str):
                selector = selector_from_function_source(content)
                if selector:
                    selectors.add(selector.lower())
        return selectors.pop() if len(selectors) == 1 else None

    def _selector_aliases(self, identifiers):
        """{(selector, address): identifier} for the candidates whose selector is proven by their source, so a model that
        keys a verdict or a ranking by `selector_address` instead of `<function>_<address>` is understood rather than
        rejected. Only proven selectors are in the map; nothing is guessed."""
        cache = self.__dict__.setdefault('_selector_alias_cache', {})
        cache_key = tuple(identifiers)
        if cache_key in cache:
            return cache[cache_key]
        aliases = {}
        ambiguous = set()
        for identifier in identifiers:
            name, _, address = str(identifier).rpartition('_')
            if not self._is_address(address):
                continue
            selector = normalize_selector(name) if is_bare_selector(name) else self._selector_of_name(name, address)
            if selector:
                key = (selector, address.lower())
                if key in aliases and aliases[key] != identifier:
                    ambiguous.add(key)
                aliases[key] = identifier
        for key in ambiguous:
            del aliases[key]
        cache[cache_key] = aliases
        return aliases

    def _selector_alias(self, key, identifiers):
        """The one candidate identifier a model-supplied key names when the two spellings differ only by selector versus
        name: the key's function part is a bare 4-byte selector, or the candidate's is. None when it cannot be proven."""
        parsed = parse_identity(key) if isinstance(key, str) else None
        if not parsed:
            return None
        name, digits, suffix = parsed
        if suffix or len(digits) != 42:
            return None
        address = digits.lower()
        aliases = self._selector_aliases(identifiers)
        if is_bare_selector(name):
            return aliases.get((normalize_selector(name), address))
        selector = self._selector_of_name(name, address)
        if selector:
            candidate = aliases.get((selector, address))
            if candidate and str(candidate).rpartition('_')[0] != name:
                return candidate
        # No downloaded source proves the name here, so ask the sources that can: the contract's own ABI, then the public
        # signature database. Only a proof is accepted, and only when it names exactly one candidate at this address.
        at_address = [(sel, cand) for (sel, a), cand in aliases.items() if a == address]
        if not at_address:
            return None
        proven = signature_lookup.selector_for_name(self._chain_id(), address, name)
        if proven:
            candidate = aliases.get((str(proven).lower().replace('0x', '', 1), address))
            if candidate and str(candidate).rpartition('_')[0] != name:
                return candidate
        named = [cand for sel, cand in at_address
                 if name in signature_lookup.names_for_selector(sel if sel.startswith('0x') else '0x' + sel)]
        return named[0] if len(named) == 1 else None

    def _chain_id(self):
        """The numeric chain id of the transaction under analysis, or None when it is not known.

        The trace carries the chain string as well, and the analysis result may not be populated yet when a candidate
        list is being built: without this fallback the ABI lookup silently had no chain and every name came back empty.
        """
        from faultseeker import chains
        result = getattr(self, 'analysis_result', None)
        for name in (getattr(result, 'chain', '') or '', (self.txn_seq or {}).get('chain') or ''):
            known = chains.get(name) if name else None
            if known:
                return known.get('chain_id')
        return None

    def _resolve_verdict_key(self, key, context):
        """The identifier of THE ONE allowed identity a model-supplied key names, or ValueError.

        `context` is the list of (identifier, has_source) the analysis allows: the candidates of this analysis and the
        trace-backed functions its context shows. Whatever spelling is used (complete, abbreviated, decorated) the key must
        resolve to exactly one of them (see utils.identity): function-name case is preserved, only the address is
        case-insensitive, and an abbreviation shared by several identities is ambiguous, never guessed. A key that names a
        function by its 4-byte selector instead of its name resolves through the selector its source proves."""
        identifiers = [identifier for identifier, _ in context]
        try:
            return resolve_identity(key, identifiers)
        except IdentityError as exc:
            alias = self._selector_alias(key, identifiers)
            if alias:
                return alias
            raise ValueError({"malformed": "the key is not <function>_<address>",
                              "too_short": "the abbreviated address is too short to identify anything",
                              "ambiguous": "ambiguous abbreviation"}.get(exc.kind, "not a candidate of this analysis")) from None

    def _verdict_allowed(self):
        """[(identifier, has_source)] a verdict may name: this analysis's candidates, plus functions its context shows that the
        trace backs (a child call listed in the analysis context that exists in the transaction's call memo)."""
        allowed = list(self._candidate_context())
        summary = self.function_call_info_summary if isinstance(self.function_call_info_summary, dict) else {}
        memo = (getattr(self, 'tx_analysis', None) or {}).get('function_call_loc_memo') or {}
        for key in (summary.get('high_appreance_count_children_calls') or {}):
            name, sep, address = str(key).partition('::')
            if sep and name and self._is_address(address) and str(key).lower() in memo:
                identifier = f"{name}_{address.lower()}"
                if identifier not in [i for i, _ in allowed]:
                    allowed.append((identifier, False))
        return allowed

    _VERDICT_FIELDS = ('evidence', 'confidence_score', 'confidence', 'score')

    def _fold_a_flat_verdict(self, result):
        """A verdict that keys its evidence by function and puts the score beside it as a field, like
        {"withdraw_0x…": "unchecked transfer", "confidence_score": 0.8}, is one verdict for that function: fold the field
        into the entry. Only when exactly one key names a candidate and every other key is a known field name, so nothing
        is guessed about which function is meant; anything else is left exactly as the model sent it."""
        if not isinstance(result, dict) or len(result) < 2:
            return result
        fields, named = {}, []
        for key, value in result.items():
            if isinstance(key, str) and key in self._VERDICT_FIELDS:
                fields[key] = value
            else:
                named.append((key, value))
        if len(named) != 1 or 'evidence' in fields:
            return result
        try:
            identity = self._resolve_verdict_key(named[0][0], self._verdict_allowed())
        except ValueError:
            return result
        if isinstance(named[0][1], dict):
            return result
        merged = dict(fields)
        merged['evidence'] = named[0][1]
        return {identity: merged}

    def _flat_verdict_is_below_the_bar(self, result):
        """True when an unkeyed single verdict rates the item below FINDING_CONFIDENCE_THRESHOLD (or zero)."""
        score = next((result[k] for k in ('confidence_score', 'confidence', 'score') if k in result), None)
        verdict = self._verdict_confidence(score)
        if verdict is None:
            return False
        return verdict[0] == 'none' or verdict[1] < FINDING_CONFIDENCE_THRESHOLD

    @staticmethod
    def _is_one_verdict(value):
        """True for a verdict object that names no function and carries the evidence and score directly."""
        return isinstance(value, dict) and 'evidence' in value and any(
            key in value for key in ('confidence_score', 'confidence', 'score'))

    def _note_rejection(self, reason):
        rejections = self.__dict__.setdefault('verdict_rejections', {})
        rejections[reason] = rejections.get(reason, 0) + 1

    @staticmethod
    def _confidence(value):
        """A usable confidence score as a float, or None: finite and in (0, 1]. Zero means no support."""
        return normalize_confidence(value)

    @staticmethod
    def _verdict_confidence(value):
        """('ok', score) for a usable 0-1 score, ('none', 0.0) when the model rated the function zero support, or None when
        the value is not a score at all.

        A number above 1 up to 100 is read as a percentage: on a 0-1 scale there is no other reading for 85, and refusing it
        cost run 919dde31b2624e1e a candidate (0dfe1681 at 0xf3bc6fc0) after both attempts. Zero is not a parse failure: it
        is the model saying the function is not vulnerable, which is a finished analysis, not a broken one."""
        score = normalize_confidence(value)
        if score is not None:
            return 'ok', score
        if isinstance(value, bool) or value is None or not isinstance(value, (int, float, str)):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        if number == 0:
            return 'none', 0.0
        if 1 < number <= 100:
            return 'ok', number / 100
        return None

    @staticmethod
    def _no_claim(value):
        """True when a verdict entry carries neither evidence nor a score.

        A model told that an empty answer is complete may key a candidate to an empty object or null instead of leaving
        it out. That names the function and claims nothing: a finished analysis with no finding, exactly like an explicit
        zero. It is not an unreadable reply, and it must not fail the candidate."""
        if value is None:
            return True
        if isinstance(value, str):
            return not value.strip()
        if isinstance(value, (list, tuple)):
            return not value
        if isinstance(value, dict):
            score = next((value[k] for k in ('confidence_score', 'confidence', 'score') if k in value), None)
            if score is not None and score != '':
                return False
            evidence = value.get('evidence')
            if evidence is None:
                return True
            texts, _ = normalize_evidence(evidence)
            return not texts
        return False

    @staticmethod
    def _adequacy_verdict(reply):
        """Check the leading answer and the opening of the next sentence."""
        if not isinstance(reply, str):
            return False
        text = reply.strip()
        if re.match(r"yes(?:$|[,.!;:\s-])", text, re.I):
            end = re.search(r"[.!?\r\n]", text)
            if end and end.group() == "?":
                return False
            clause = (text[:end.start()] if end else text).rstrip()
            if len(clause) > 120:
                return False
            # A second bare answer is ambiguous. "No gaps remain" is explanatory.
            if re.fullmatch(r"yes[,;:\s-]+(?:yes|no)", clause, re.I):
                return False
            if re.search(r"\b(?:not\s+adequate|inadequate|insufficient)\b", clause, re.I):
                return False
            contrast = r"\s*(?:but|however|though|yet)\b"
            if end and re.match(contrast, text[end.end():], re.I):
                return False
            return not re.search(r"(?:^|[,;:-])" + contrast, clause[3:], re.I)
        if not text.startswith(("{", "```")):
            return False
        try:
            value = json.loads(AbstractAgent._unfence(text))
        except ValueError:
            return False
        return isinstance(value, dict) and value.get('adequate') is True

    def _update_potentially_vulnerable_function(self):
        instructions = OBJECT_FIRST + self.vulnerability_prompts.update_potentially_vulnerable_function
        context = self._candidate_context()
        allowed = self._verdict_allowed()
        if context:
            instructions += "\nCandidate function identifiers for this analysis (use exactly these strings as keys): " + ", ".join(i for i, _ in context)
            extra = [i for i, _ in allowed[len(context):]]
            if extra:
                instructions += "\nFunctions shown in the trace context that may also be named: " + ", ".join(extra)
            missing = [i for i, has in context if not has]
            instructions += ("\nFunction source code in the analysis context: "
                             + ("available for every candidate. " if not missing else
                                "NOT available for " + ", ".join(missing) + " (judge only from the supplied trace facts; missing source "
                                "is not evidence that the function is safe). "))
        tail = ('The following function calls have been confirmed to be vulnerable, if it is in the provided information, please add it to the returned JSON with the predefined format: '
                + str(self.cheatsheet))
        # Required: the instructions, the candidate identifiers, the task description and the closing contract. Reducible, in the
        # defined order (history, context, source, trace): the earlier understanding, the evidence inside the task, and the analysis
        # result. Whatever is reduced is recorded for the candidate; text that cannot fit even then fails the step closed.
        text = self._fit_prompt(self.organization_agent, [
            Part('instructions', instructions, REQUIRED),
            Part('current understanding', "Current understanding:" + self.understanding_result, 'history'),
            Part('current task (label)', "Current task:", REQUIRED),
            *self._dict_parts(self.current_task, 'current task'),
            Part('analysis result', 'Analysis result of current task:' + json.dumps(self.processing_result), 'trace'),
            Part('closing contract', tail, REQUIRED)], 'verdict')
        result = self.organization_agent.query_json(text, expect=(dict, list))
        if isinstance(result, list):
            if result:
                raise ModelResponseError("expected a JSON object of potentially vulnerable functions, got a non-empty list")
            result = {}
        elif self._is_one_verdict(result):
            # The model answered with a single verdict object instead of keying it by identity. When the analysis has exactly
            # one candidate, the verdict is that candidate's, and saying so is not a guess: there is nothing else it can name.
            context = self._candidate_context()
            if len(context) == 1:
                result = {context[0][0]: result}
            elif self._flat_verdict_is_below_the_bar(result):
                # Several candidates and one unkeyed verdict: which function it means cannot be known. Below the bar it
                # means none of them is a finding, which is the same answer as naming no candidate, so the item is a
                # finished analysis. At or above the bar it is left alone and the step fails, because guessing the
                # function would file a real finding against the wrong one. Cost of not doing this: run 49e9de6f4e2c4623
                # item 1, where the model answered {"evidence": ..., "confidence_score": ...} for a two-candidate item and
                # every retry was rejected as "the key is not <function>_<address>".
                result = {k: v for k, v in result.items() if k == '__assessment'}
                print("         verdict answered once for a multi-candidate item, below the bar: analyzed, no finding",
                      flush=True)
        else:
            result = self._fold_a_flat_verdict(result)
        if isinstance(result, dict) and "__assessment" in result:
            # The invariant answer is required of every verdict, including an empty one, and is not a candidate.
            self.last_assessment = result.pop("__assessment")
            if not result:
                self.empty_verdict = {"reason": "empty_verdict", "assessment": deepcopy(self.last_assessment)}
        logging.info(f"Vulnerable function: {result}")
        accepted, ignored, seen, rejected, named_empty = 0, 0, set(), [], []
        for raw_key in result:
            try:
                value = result[raw_key]
                try:
                    key = self._resolve_verdict_key(raw_key, allowed)
                except ValueError as exc:
                    self._note_rejection(str(exc))
                    raise
                if key in seen:
                    self._note_rejection("duplicate entry for the same function")
                    raise ValueError("duplicate")
                if self._no_claim(value):
                    # The model named a candidate and returned nothing for it: no evidence and no score. That is the
                    # model saying this function is not the fault, the same answer as leaving the key out. Rejecting it
                    # made a clean candidate unreadable and cost run 8ec6e43bd9b64aa2 its first candidate
                    # (computeInterestRate at 0x42ec0eb1, analyzed clean on the previous build).
                    seen.add(key)
                    accepted += 1
                    named_empty.append(key)
                    print(f"         verdict entry for {key} carries no evidence and no score: analyzed, no finding", flush=True)
                    continue
                if isinstance(value, (list, tuple)):
                    if len(value) < 2:
                        self._note_rejection("evidence or confidence missing")
                        raise ValueError("expected evidence and a confidence score")
                    evidence, confidence_score = value[0], value[1]      # extra elements (e.g. a labelled hypothesis) are ignored
                elif isinstance(value, dict):
                    # A model may label the score 'confidence', 'score' or 'confidence_score'; the meaning is the same.
                    score = next((value[k] for k in ('confidence_score', 'confidence', 'score') if k in value), None)
                    if 'evidence' not in value or score is None:
                        self._note_rejection("evidence or confidence missing")
                        raise KeyError("evidence/confidence_score")
                    evidence, confidence_score = value['evidence'], score
                else:
                    self._note_rejection("unsupported value shape")
                    raise TypeError("unsupported evidence value shape")
                texts, _ = normalize_evidence(evidence)
                verdict = self._verdict_confidence(confidence_score)
                if not texts:
                    self._note_rejection("evidence is empty")
                    raise ValueError(f"evidence for this function is empty (confidence {str(confidence_score)[:20]!r})")
                if verdict is None:
                    self._note_rejection("confidence is not a score")
                    raise ValueError(f"confidence {str(confidence_score)[:20]!r} is not a 0-1 score or a percentage")
                if verdict[0] == 'none':
                    # The model examined this function and rated it no support: that is a finished analysis with no finding,
                    # not a verdict that could not be read.
                    seen.add(key)
                    accepted += 1
                    continue
                confidence_score = verdict[1]
                if confidence_score < FINDING_CONFIDENCE_THRESHOLD:
                    name, address = self._split_function_key(key)
                    identity = self._identity(name, address)
                    self._note_rejection(f"{identity}: confidence below {FINDING_CONFIDENCE_THRESHOLD:g}")
                    # Below the bar the model is saying this function is not the fault. Filing it as a finding makes a
                    # 0.05 look the same as a 0.95 in every record and report.
                    seen.add(key)
                    accepted += 1
                    continue

                seen.add(key)
                if key not in self.potentially_vulnerable_functions:
                    self.potentially_vulnerable_functions[key] = {
                        'confidence_score': [confidence_score],
                        'evidence': list(texts),
                        'depth': self._get_function_call_depth(key),
                    }
                else:
                    self.potentially_vulnerable_functions[key]['confidence_score'].append(confidence_score)
                    self.potentially_vulnerable_functions[key]['evidence'].extend(texts)
                self._accepted_in_attempt = True
                # A candidate can cite retrieved implementation helpers even if
                # its own setup lookup was empty. Never infer source from prose alone.
                name, address = self._split_function_key(key)
                for ref in getattr(self, '_retrieved_sources', ()):
                    helper, _, contract = ref.partition('@')
                    if contract == address.lower() and any(
                            re.search(r'(?<![\w$])' + re.escape(helper) + r'(?![\w$])', text)
                            for text in texts):
                        self.__dict__.setdefault('_cited_sources', set()).add(self._identity(name, address))
                        break
                accepted += 1
            except Exception as exc:
                ignored += 1
                # Say why, in the log and in the failure itself: a rejected verdict entry is the difference between
                # "nothing found" and "nothing usable", and the next run must not need a console to tell them apart.
                rejected.append(f"{str(raw_key)[:60]!r}: {str(exc)[:80]}")
                print(f"         verdict entry {rejected[-1]} rejected", flush=True)
        if result and not accepted:
            # The model named function(s) but nothing was usable. That must not read as "analyzed and clean": fail the step
            # (the candidate loop retries it, and an unrecovered candidate fails Stage 2 as before).
            detail = "; ".join(rejected)[:400]
            raise ModelResponseError(f"the verdict named {ignored} function(s) but none had a usable <function>_<address> key, "
                                     f"evidence and confidence score (rejected {detail})")
        if ignored:
            print(f"         {ignored} verdict entr{'y' if ignored == 1 else 'ies'} without a usable key, evidence or confidence ignored")
        if named_empty:
            print(f"         {len(named_empty)} verdict entr{'y' if len(named_empty) == 1 else 'ies'} named a candidate with no evidence "
                  f"and no score: counted as analyzed with no finding", flush=True)

    _ADEQUACY_GAP = 'adequacy not confirmed'
    _INPUT_LIMIT_GAP = 'evidence reduced to fit the model input budget'

    def _update_children_call_memo(self, function_call, function_name=''):
        for i in function_call:
            if (i['function'] == function_name) and (i['call_type'] == 'delegatecall'):
                self._update_children_call_memo(i['children'])
            elif i['type'] not in ['return']:
                ii = deepcopy(i)
                del ii['children']
                key = f"{i['function']}::{i['address']}"
                if key not in self.children_call_memo_single:
                    self.children_call_memo_single[key] = {
                        'count': 1,
                        'call_details':ii,
                        'params': [i['params']],
                    }
                else:
                    self.children_call_memo_single[key]['count'] += 1
                    if i['params'] not in self.children_call_memo_single[key]['params']:
                        self.children_call_memo_single[key]['params'].append(i['params'])
                self._update_children_call_memo(i['children'])

    def _trace_children_at(self, depth):
        """The child list under a call path, read straight from the live trace.

        Used by the per-candidate passes (repeated patterns, created-contract parameters) that
        collect a node's children once. The trace is only ever read, so there is no copy to take.
        """
        node = self.trace
        for index in depth:
            node = node[index]['children']
        return node

    def _record_child(self, summary, node):
        """Record one call node in a children summary, exactly as _update_children_call_memo does."""
        key = f"{node['function']}::{node['address']}"
        details = deepcopy({k: v for k, v in node.items() if k != 'children'})
        if key not in summary:
            summary[key] = {'count': 1, 'call_details': details, 'params': [node['params']]}
        else:
            summary[key]['count'] += 1
            if node['params'] not in summary[key]['params']:
                summary[key]['params'].append(node['params'])

    @staticmethod
    def _merge_summary(target, source):
        """Merge one children summary into another without copying what is already immutable.

        Entries are shared between summaries: nothing mutates a summary once it is built, and the
        only reader copies what it hands out (_retrieve_chidlren_calls_memo_single). Copying every
        entry at every merge is what pushed this phase past a gigabyte of resident memory on a
     5168-node trace: the same node is merged once per ancestor, so the copies multiplied.
        Only a key that appears on both sides allocates, and then it allocates a new dict and a new
        params list rather than editing one that is already shared.
        """
        for key, entry in source.items():
            current = target.get(key)
            if current is None:
                target[key] = entry
                continue
            params = list(current['params'])
            for value in entry['params']:
                if value not in params:
                    params.append(value)
            target[key] = {'count': current['count'] + entry['count'],
                           'call_details': current['call_details'], 'params': params}

    def _children_summaries(self, function_name):
        """One bottom-up pass over the trace for one function name.

        Returns per_node, mapping id(node) to the summary of t
hat node's children, which is exactly
        what one step of a call path asks for. Every node is visited once and its summary built from
        its children's summaries, so a subtree shared by several call occurrences is never walked
        twice. The previous shape walked a whole subtree per call occurrence, which is what kept a
        288-candidate transaction in this phase for hours.

        The function name matters because a delegatecall whose function name matches the candidate is
        not recorded (its children still are), so the pass is per name rather than per trace.
        """
        per_node = {}

        def fold(nodes):
            summary = {}
            for node in nodes:
                children_summary = fold(node['children'])
                per_node[id(node)] = children_summary
                skipped = node.get('function') == function_name and node.get('call_type') == 'delegatecall'
                if not skipped and node.get('type') != 'return':
                    self._record_child(summary, node)
                self._merge_summary(summary, children_summary)
            return summary

        # The trace's own entries are never a memo target and are never recorded themselves; only the
        # lists below them are, exactly as the old walk recorded only the lists it was handed.
        for top_node in self.trace:
            per_node[id(top_node)] = fold(top_node['children'])
        return per_node

    def _children_summary_at(self, depth, per_node):
        """The summaries a call path contributes, one per step, as the old walk collected them."""
        summaries = []
        nodes = self.trace
        for index in depth:
            node = nodes[index]
            nodes = node['children']
            summaries.append(per_node[id(node)])
        return summaries

    def _prepare_children_call_memo(self, function_calls, *, isolate=False):
        """Build the per-function children-call memo, reporting every function as it goes.

        Progress is printed for every function with the elapsed seconds: a phase this expensive has
        to say what it is doing, and the old build printed nothing at all for hours.
        """
        total = len(function_calls)
        started = time.monotonic()
        by_name = {}
        for position, function in enumerate(function_calls, 1):
            if function not in self.functions_to_be_inspected:
                # Only the address part of a key is case-insensitive; Solidity function names are case-sensitive.
                by_canonical = {self._canonical_key(k): k for k in self.functions_to_be_inspected}
                if self._canonical_key(function) not in by_canonical:
                    continue
                function = by_canonical[self._canonical_key(function)]
            identity = self._identity(*self._split_function_key(function))
            if isolate and (not self._candidate_pending(identity) or self._segment_expired()):
                continue
            try:
                name = self._split_function_key(function)[0]
                if name not in by_name:
                    by_name[name] = self._children_summaries(name)
                per_node = by_name[name]
                merged = {}
                for function_call in self.functions_to_be_inspected[function]['calls']:
                    depth = function_call['depth']
                    if not depth:
                        continue                      # the old walk called nothing for an empty path
                    for summary in self._children_summary_at(depth, per_node):
                        self._merge_summary(merged, summary)
                self.children_call_memo[self._canonical_key(function)] = merged
                self.children_call_memo_single = {}
            except Exception as exc:
                if not isolate:
                    raise
                self._record_item_error([identity], exc)
                continue
            print(f"         building children-call memo: {position}/{total} functions "
                  f"({time.monotonic() - started:.1f}s)", flush=True)

    def _temp_check(self):
        return False
    
    def _function_analysis_init(self):
        if self._temp_check():
            return
        self._update_current_understanding(is_init=True)
        prompt = TREE_FIRST + self.function_prompts.function_analysis_init_prompt
        initial_task_tree = '''1. Basic Function Call Info Gathering - [completed]
   1.1 Summary of appreance in the transaction - (completed)
   1.2 Summary of the relation with other addresses - (completed)
   1.3 Retrieve the source code of the function call - (completed)
'''
        parts = self._template_parts(prompt, {
                'task_tree': (initial_task_tree, 'history'),
                'current_understanding': (str(self.understanding_result), 'history'),
                'function_call_info_summary': self._dict_parts(self.function_call_info_summary, 'candidate evidence')})
        parts.extend(self._prefetched_source_parts(getattr(self, '_current_identities', None)))
        prompt = self._fit_prompt(self.reasoning_agent, parts, 'analysis init')
        self.task_tree = self._read_task_tree(prompt)
        logging.info(f"Function call info summary: {json.dumps(self.function_call_info_summary)}")
        logging.info(f"Current understanding: {self.understanding_result}")
        logging.info(f"Task tree: {self.task_tree}")

        # Findings accumulate across the run. Only a verdict accepted in this
        # attempt can settle this candidate without an affirmative adequacy reply.
        self._accepted_in_attempt = False
        i = 0
        completed_steps, last_error, completed, stopped = 0, None, False, 'iteration limit'
        while True:
            i += 1
            left = remaining_seconds()
            if left is not None and left <= 0:
                stopped = 'wall-clock'
                break
            try:
                self._select_task()
                self._perform_task()
                self._update_current_understanding()
                self._update_task_tree()
                self._update_potentially_vulnerable_function()
                completed_steps += 1

                if self._temp_check():
                    completed = True
                    break

                if i % 3 == 0:
                    check_prompt = self._fit_prompt(self.organization_agent, [
                        Part('instructions', ADEQUACY_FIRST + self.function_prompts.check_analysis_adequacy, REQUIRED),
                        Part('current understanding', "Current understanding:" + self.understanding_result, 'trace')], 'adequacy check')   # the very text being judged: reduced last
                    result = self.organization_agent.query_text(check_prompt)
                    if self._adequacy_verdict(result):
                        completed = True
                        break
                    if self._accepted_in_attempt:
                        self._adequacy_unconfirmed = True
                        completed = True
                        break
                    answer = result.strip().lower() if isinstance(result, str) else ""
                    try:
                        parsed = json.loads(AbstractAgent._unfence(answer))
                    except ValueError:
                        parsed = {}
                    if (answer.rstrip(".") in ("unanswerable", "cannot determine", "insufficient evidence")
                            or isinstance(parsed, dict) and parsed.get("unanswerable") is True):
                        stopped = 'adequacy_unanswerable'
                        break
                    context = self._candidate_context()
                    if context and not any(has_source for _, has_source in context):
                        # Name both sides on the run's own log: a candidate whose source was fetched and still reads as
                        # missing is an identifier mismatch, and the two sets are what show it.
                        print(f"         [source] no source matched for {[i for i, _ in context]}; "
                              f"retrieved={sorted(str(i) for i in (getattr(self, '_retrieved_sources', ()) or ()))[:4]} "
                              f"prefetched={sorted((getattr(self, '_prefetched_source', None) or {}))[:4]}", flush=True)
                        stopped = 'source_unavailable'
                        break

            except ProviderFailure as exc:
                # The provider gave no usable text (already re-asked by the agent). That is neither "adequate" nor "not
                # adequate": the candidate stops here, as a provider failure, instead of burning the iteration cap.
                # An input-budget refusal is the application's own limit, not a provider failure, and is named as such.
                if exc.kind in ('candidate_token_budget', 'run_token_budget'):
                    raise
                last_error = exc
                stopped = ('input budget' if isinstance(exc, InputLimitExceeded)
                           else 'wall-clock' if getattr(exc, 'kind', '') == 'deadline' else 'provider')
                break

            except CandidateIncomplete as exc:
                last_error, stopped = exc, 'error'
                break

            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if self.potentially_vulnerable_functions:
                    stopped = 'error'          # the pre-existing early exit once something was found: still not complete
                    break

            if i > 30:
                break

        if not completed:
            reason = {
                'adequacy_unanswerable': 'adequacy_unanswerable: model reported insufficient evidence',
                'source_unavailable': 'source_unavailable: no function source code and trace alone was inadequate',
                'iteration limit': f"iteration limit ({i}) reached without an adequacy confirmation",
                'provider': "stopped by a provider failure without an adequacy confirmation",
                'input budget': "stopped because a request did not fit the model input budget (an application limit, not a provider outage)",
                'wall-clock': "stopped because the candidate's wall-clock budget ended (an application limit; the provider was too slow or kept failing)",
            }.get(stopped, "stopped by an error without an adequacy confirmation")

            detail = f"{reason} after {completed_steps} completed step(s)"
            if last_error is not None:
                detail += f"; last error {type(last_error).__name__}: {last_error}"

            # Transport failures use lane failover, never the formatting retry allowance.
            if isinstance(last_error, ProviderFailure):
                retryable = False
            elif isinstance(last_error, CandidateIncomplete):
                retryable = last_error.retryable
            elif isinstance(last_error, ModelResponseError):
                retryable = True
            else:
                retryable = False

            raise CandidateIncomplete(
                detail,
                retryable=retryable,
                provider_error=last_error if isinstance(last_error, ProviderFailure) else None,
                provider_kind=('deadline' if stopped == 'wall-clock' else
                               last_error.kind if isinstance(last_error, ProviderFailure) else None),
            ) from None  # no chaining: the raw provider text stays out of tracebacks

    def _implementation_candidates(self, exclude=None):
        """Every function the transaction actually calls, as a candidate at the address that runs it.

        Selection keeps one representative per repeated pattern and one list from the narrowing round, so a contract the
        transaction calls can vanish from the candidate list entirely: in the Euler chain donateToReserves at the EToken
        (0xbb0d4bb6) was called, named from its own ABI, and still never analysed - the model named
        36f022aa_0xbb0d4bb6 in a verdict and the analysis rejected it as "not a candidate of this analysis".
        `exclude` holds the identities the selection already covers.
        """
        skip = set(exclude or ())
        out = []
        calls = (self.txn_seq or {}).get('address_calls') or {}
        edges = getattr(self, 'proxy_implementations', None) or {}
        for address, functions in calls.items():
            for function in functions or []:
                named = function
                if is_bare_selector(function):
                    named = (signature_lookup.name_for_selector(self._chain_id(), address, function)
                             or signature_lookup.name_for_selector(self._chain_id(), edges.get(address), function)
                             if address in edges else
                             signature_lookup.name_for_selector(self._chain_id(), address, function))
                if not named or is_bare_selector(named):
                    continue
                identity = self._identity(named, address)
                if identity not in skip and identity not in out:
                    out.append(identity)
        return out

    @staticmethod
    def _single_line_bodies(text, name):
        """Isolate implementations even when the parser returned a whole minified line."""
        # Preserve offsets while hiding braces and declarations inside comments and literals.
        masked = re.sub(
            r"""//[^\n]*|/\*.*?(?:\*/|\Z)|"(?:\\.|[^"\\])*(?:"|\Z)|'(?:\\.|[^'\\])*(?:'|\Z)""",
            lambda m: ' ' * len(m.group()), text, flags=re.S,
        )
        header = re.compile(
            r'(?<![\w$])(?:(?:function|modifier)\s+([\w$]+)(?![\w$])'
            r'|(constructor|fallback|receive)\s*(?=\())'
        )
        for match in header.finditer(masked):
            if (match[1] or match[2]) != name:
                continue
            depth = 0
            for i in range(match.end(), len(masked)):
                char = masked[i]
                if char == '(':
                    depth += 1
                elif char == ')':
                    depth -= 1
                elif depth == 0 and char in ';}':
                    break
                elif depth == 0 and char == '{':
                    level = 1
                    for j in range(i + 1, len(masked)):
                        level += (masked[j] == '{') - (masked[j] == '}')
                        if not level:
                            if masked[i + 1:j].strip():
                                yield text[match.start():j + 1], masked[match.start():j + 1]
                            break
                    break

    @classmethod
    def _source_rows(cls, by_name, function_name):
        """Use the same evidence and deduplication rules for cached and downloaded entries."""
        selector = is_bare_selector(function_name) and by_name.get(function_name) is None
        groups = by_name.items() if selector else [(function_name, by_name.get(function_name))]
        seen = set()
        output = []
        for name, entries in groups:
            for info in entries or ():
                text = info.get('content') if isinstance(info, dict) else None
                if not isinstance(text, str) or not text.strip():
                    continue
                if info.get('start_line') == info.get('end_line') and '\n' not in text.strip():
                    candidates = cls._single_line_bodies(text, name)
                else:
                    candidates = ((text, text),)
                for content, signature_text in candidates:
                    if content in seen or (selector and not function_matches_selector(signature_text, function_name)):
                        continue
                    seen.add(content)
                    output.append({'path': info.get('path'), 'source_code': content})
        return output

    def _retrieve_source_code(self, address, function_name):
        if not isinstance(function_name, str):
            return []
        proxies = getattr(self, 'proxy_implementations', None) or {}
        visited = set()
        while self._is_address(address):
            address = address.strip().lower()
            if address in visited:
                break
            visited.add(address)
            if address in self.contract_info:
                rows = self._source_rows(self.contract_info[address] or {}, function_name)
            else:
                rows = self._source_from_downloader(address, function_name)
            if rows:
                return rows
            address = proxies.get(address)
        return []

    @staticmethod
    def _matches_prefetch_name(text, function):
        """A different function's definition cannot establish coverage of this candidate."""
        if not isinstance(text, str):
            return False
        if is_bare_selector(function):
            return function_matches_selector(text, function)
        declaration = re.match(r'\s*(?:function|modifier)\s+([\w$]+)\s*\(', text)
        return not declaration or declaration[1] == re.split(r'[({]', function, 1)[0].strip()

    def _prefetch_candidate_source(self, identities):
        """The candidate's own function source, fetched before its analysis starts.

        Source used to reach a candidate only when the model asked for it in a step, so a candidate whose model never
        asked was analysed without source and then stopped by the adequacy check as source_unavailable. Fetch it here,
        one candidate at a time, and keep only that candidate's entries: the box is 512 MiB and a chain's worth of
        contracts does not fit in it.
        """
        section = {}
        for identity in identities or []:
            identity = str(identity)
            function, _, address = identity.rpartition('@')
            if not function or not self._is_address(address):
                print(f"         prefetch {identity}: not a parseable function@address, skipped", flush=True)
                continue
            entries = []
            try:
                entries = self._retrieve_source_code(address, function) or []
                print(f"         prefetch {identity}: store path returned {len(entries)} entr{'y' if len(entries) == 1 else 'ies'}", flush=True)
            except Exception as exc:                           # noqa: BLE001 - a source lookup never fails a candidate
                self._note_prefetch_failure(identity, 'store', exc)
                entries = []
            if not self._has_source_text(entries):
                try:
                    entries = self._source_from_downloader(address, function) or []
                except Exception as exc:                       # noqa: BLE001 - a failed lookup is reported, never raised
                    self._note_prefetch_failure(identity, 'downloader', exc)
                    entries = []
            usable = [entry for entry in entries if self._has_source_text([entry])
                      and self._matches_prefetch_name(entry['source_code'], function)]
            if usable:
                section[identity] = usable
                self._mark_source_used(identity)
        self._prefetched_source = section
        if section:
            print(f"         source fetched before analysis: {len(section)} of {len(list(identities or []))} candidate(s)", flush=True)
        else:
            # No source for this candidate. Say why on the run's own log: the failure of a lookup is the one thing that
            # cannot be recovered from the report afterwards, and a silent empty section is what made the last two
            # canaries undiagnosable.
            reasons = getattr(self, '_prefetch_failures', {}) or {}
            detail = '; '.join(f"{k}: {v}" for k, v in reasons.items()) or 'no source returned'
            print(f"         source fetched before analysis: 0 of {len(list(identities or []))} candidate(s) ({detail})", flush=True)
        return section

    def _note_prefetch_failure(self, identity, stage, exc):
        """Record why a prefetch did not produce source, on the run's own log."""
        reason = f"{stage} lookup failed: {type(exc).__name__}: {str(exc)[:200]}"
        self.__dict__.setdefault('_prefetch_failures', {})[str(identity)] = reason
        print(f"         prefetch {identity} {reason}", flush=True)

    def _mark_source_used(self, identity):
        """Record that this candidate's source reached the analysis.

        _retrieved_sources is per attempt and is cleared before every attempt, so a prefetched source lost its mark
        the moment the attempt started. The ever-set survives the whole run, which is what the provenance report counts.
        """
        identity = str(identity)
        self.__dict__.setdefault('_retrieved_sources', set()).add(identity)
        self.__dict__.setdefault('_sources_used_ever', set()).add(identity)

    @staticmethod
    def _has_source_text(entries):
        return any(isinstance(entry, dict) and str(entry.get('source_code') or '').strip() for entry in entries or [])

    def _source_from_downloader(self, address, function_name):
        """One address's function source straight from the downloader.

        The store answers only for addresses the ranking queued, so a candidate outside that list would otherwise never
        be looked up at all; this is the same lookup, made for this one address.
        """
        if not self._is_address(address) or not isinstance(function_name, str):
            return []
        address = address.strip().lower()
        parsed = ContractDownloader(self.analysis_result.chain, [address]).run() or {}
        return self._source_rows(parsed.get(address) or {}, function_name)

    def _release_prefetched_source(self):
        """Drop the candidate's source once its verdict is recorded: the box must not accumulate contracts."""
        self._prefetched_source = {}

    def _prefetched_source_parts(self, identities):
        """The prefetched source as prompt parts, so it is in the model's context from the first step."""
        parts = []
        section = getattr(self, '_prefetched_source', None) or {}
        for identity in identities or []:
            for entry in section.get(str(identity)) or []:
                parts.append(Part(f"source code of {identity} ({entry.get('path') or 'downloaded'})",
                                  entry.get('source_code') or '', 'source'))
        return parts

    def _retrieve_related_info(self, address, function_name):
        output = {}
        related_balance_change = {}
        address = address.lower()
        if address in self.fundflow_analysis['balance_change']:
            related_balance_change = deepcopy(self.fundflow_analysis['balance_change'][address])
        for key,value in self.fundflow_analysis['balance_change'].items():
            if (key!=address) and (address in value):
                related_balance_change[key] = deepcopy(value)
        if related_balance_change:
            output['related_balance_change'] = related_balance_change
        address_calls = []
        if address in self.txn_seq['address_calls']:
            address_calls = self.txn_seq['address_calls'][address]
        if address_calls:
            output['address_calls'] = address_calls
        relations_with_other_addresses = []
        if address in self.address_relation.nodes():
            relations_with_other_addresses.extend(list(self.address_relation.out_edges(address, data=True)))
            relations_with_other_addresses.extend(list(self.address_relation.in_edges(address, data=True)))
        if relations_with_other_addresses:
            output['relations_with_other_addresses(i.e., sender, receiver, function)'] = relations_with_other_addresses
        function_source_code = self._retrieve_source_code(address, function_name)
        if not function_source_code:
            # Fetched before the analysis started (see _prefetch_candidate_source): the candidate's own source is
            # evidence whether or not the model thought to ask for it in a step.
            function_source_code = (getattr(self, '_prefetched_source', None) or {}).get(
                self._identity(function_name, address)) or []
        if function_source_code:
            output['function_source_code'] = function_source_code
        return output
    
    def _finalize_potentially_vulnerable_functions(self):
        current_depth = 0
        finalized_potentially_vulnerable_functions = []
        for key in self.potentially_vulnerable_functions:
            if self.potentially_vulnerable_functions[key]['depth'] > current_depth:
                current_depth = self.potentially_vulnerable_functions[key]['depth']
                potentially_vulnerable_functions = deepcopy(self.potentially_vulnerable_functions[key])
                temp = key.rsplit('_',1)
                function_name = temp[0]
                address = temp[1].lower()
                potentially_vulnerable_functions['function'] = function_name
                potentially_vulnerable_functions['address'] = address
                del potentially_vulnerable_functions['confidence_score']
                finalized_potentially_vulnerable_functions = [potentially_vulnerable_functions]
            elif self.potentially_vulnerable_functions[key]['depth'] == current_depth:
                potentially_vulnerable_functions = deepcopy(self.potentially_vulnerable_functions[key])
                temp = key.rsplit('_',1)
                function_name = temp[0]
                address = temp[1].lower()
                potentially_vulnerable_functions['function'] = function_name
                potentially_vulnerable_functions['address'] = address
                del potentially_vulnerable_functions['confidence_score']
                finalized_potentially_vulnerable_functions.append(potentially_vulnerable_functions)
        return finalized_potentially_vulnerable_functions
        
    def _process_potentially_vulnerable_functions(self):
        # Keep scores out of the ranking prompt, but retain them for the report.
        self._verdict_scores = {key: value.get('confidence_score', [])
                                for key, value in self.potentially_vulnerable_functions.items()}
        potentially_vulnerable_functions = {}
        for func in self.potentially_vulnerable_functions:
            potentially_vulnerable_functions[func] = self.potentially_vulnerable_functions[func]['evidence']
        self.potentially_vulnerable_functions = potentially_vulnerable_functions

    def _normalize_ranking(self, ranked):
        """The ranking reply with every entry that names a candidate by its 4-byte selector rewritten to the candidate's
        `<function>_<address>` identifier. Entries that name nothing stay exactly as the model sent them, so the report
        still says what it could not use."""
        identifiers = list(self.potentially_vulnerable_functions or {}) if isinstance(
            self.potentially_vulnerable_functions, dict) else []
        if not identifiers:
            return ranked

        def one(entry):
            if not isinstance(entry, str):
                return entry
            try:
                return resolve_identity(entry, identifiers)
            except IdentityError:
                matches = [key for key in identifiers if key.rpartition('_')[0] == entry]
                if len(matches) == 1:
                    return matches[0]
                return self._selector_alias(entry, identifiers) or entry

        if isinstance(ranked, list):
            return [one(entry) for entry in ranked]
        if isinstance(ranked, dict):
            return {one(key): value for key, value in ranked.items()}
        return ranked

    def _candidate_agents(self):
        """Every agent a candidate's analysis can call.

        The work is spread across six agents (reasoning, generation, processing, organization,
        children-call filtering, and the ranking agent), so a label set on one of them leaves most
        of a candidate's calls unattributed in the run log.
        """
        names = ("reasoning_agent", "generation_agent", "processing_agent", "organization_agent",
                 "children_call_filtering_agent", "agent")
        return [getattr(self, name) for name in names if getattr(self, name, None) is not None]

    @contextmanager
    def _candidate_scope(self, label):
        """Label every call a candidate makes with the candidate AND the agent that made it.

        A single label for the whole candidate hides which of the six agents spent the tokens, and that
        is what a cost reduction has to act on: the run log now reads "candidate(...)/reasoning".
        """
        names = ("reasoning_agent", "generation_agent", "processing_agent", "organization_agent",
                 "children_call_filtering_agent", "agent")
        with ExitStack() as stack:
            for name in names:
                agent = getattr(self, name, None)
                if agent is not None:
                    stack.enter_context(agent.params_override(_label=f"{label}/{name.replace('_agent', '')}"))
            yield

    def _ranking_reply(self, prompt_text, effort):
        """One ranking request, at the effort this step needs rather than the run's analysis effort.

        Labelled, because otherwise its tokens are indistinguishable from the candidate analysis in the
        run log and a chain's cost cannot be attributed to the step that spent it.
        """
        with (stage_attempt("rank", getattr(self, 'txn_analyzer_model', ''), "ranking") as row,
              self.agent.params_override(_label=f"ranking({effort})", reasoning_effort=effort)):
            row.update(item_coverage(self.potentially_vulnerable_functions, ()))
            ranked = self._normalize_ranking(self.agent.query_json(ARRAY_FIRST + prompt_text, expect=(list, dict)))
            self.ranking_coverage = item_coverage(self.potentially_vulnerable_functions, ranked)
            row.update(self.ranking_coverage)
            if not self._ranking_covers_candidates(ranked):
                row["reason"] = "partial_ranking"
                self.ranking_problem = f"partial_ranking: {row['entries']}/{row['candidates']} candidates ranked"
                # Preserve unmatched names for rejection diagnostics, never a partial order.
                self.ranked_result = [] if row["entries"] else ranked
                raise PartialRanking(self.ranking_problem)
            return ranked

    def _ranking_covers_candidates(self, ranked):
        required = self.potentially_vulnerable_functions
        coverage = item_coverage(required if isinstance(required, dict) else (),
                                 ranked if isinstance(ranked, (list, dict)) else ())
        return coverage["entries"] == coverage["candidates"]

    @provider_stage("rank")
    @logical_call()
    def _rank_potentially_vulnerable_functions(self):
        prompt_text = self.vulnerability_prompts.rank_potentially_vulnerable_functions.format(
            current_understanding=json.dumps(self.understanding_result),
            potentially_vulnerable_functions=json.dumps(self.potentially_vulnerable_functions)
        )
        self.ranking_problem = ''
        self.ranked_result = []
        self.ranking_coverage = item_coverage(self.potentially_vulnerable_functions, ())
        for attempt, effort in enumerate((RANKING_REASONING_EFFORT, RANKING_RETRY_REASONING_EFFORT)):
            try:
                self.ranked_result = self._ranking_reply(prompt_text, effort)
                self.ranking_problem = ''
                return
            except PartialRanking:
                if attempt:
                    raise
                prompt_text = ("Rank every supplied identifier exactly once. Return only the ordered JSON array.\n"
                               + json.dumps(self.potentially_vulnerable_functions))
            except ModelResponseError as exc:
                if not attempt and getattr(exc, "kind", None) in ("truncated", "output_limit"):
                    prompt_text = ("Return only a JSON array ranking every identifier exactly once.\n"
                                   + json.dumps(self.potentially_vulnerable_functions))
                    continue
                if self.ranking_problem:
                    self.ranked_result = []
                    raise PartialRanking(self.ranking_problem) from exc
                self.ranking_problem = scrub_error(f"{type(exc).__name__}: {exc}", 160)
                return

    def _narrowing_reply(self, prompt, current_count):
        """Names from a narrowing reply, or None when the reply is unusable. Narrowing is an optimisation: an unusable
        reply (text, wrong type, empty) is ignored and the larger candidate list is kept, so nothing is dropped by a
        garbled answer and an unparsed string is never iterated as if it were a list of functions."""
        try:
            with stage_attempt("analyze", getattr(self, 'txn_analyzer_model', ''), "narrowing"):
                reply = self.agent.query_json(ARRAY_FIRST + prompt, expect=(list, dict))
                names = [name for name in reply if isinstance(name, str) and name.strip()]
                if not names:
                    raise ModelResponseError("no usable narrowing names")
                return names
        except ModelResponseError as exc:
            print(f"         narrowing reply ignored ({exc}); keeping all {current_count} candidates")
            return None

    def _resolve_selection(self, names, resolve):
        """(valid keys in the model's order without duplicates, number of rejected names). `resolve(name)` returns the candidate
        key a name stands for or None; names that are not candidates, and repeats, are rejected, never analyzed."""
        valid, rejected = [], 0
        for name in names:
            key = resolve(name)
            if key is None or key in valid:
                rejected += 1
            else:
                valid.append(key)
        return valid, rejected

    def _apply_narrowing(self, current, names, resolve):
        """The selection after a narrowing reply: the validated subset when it is non-empty and actually smaller, else the
        current selection unchanged (an unusable or fully invalid reply is ignored and counted, never trusted)."""
        if names is None:
            self.selection_replies_ignored += 1
            return current
        valid, rejected = self._resolve_selection(names, resolve)
        self.selection_rejected += rejected
        if not valid:
            self.selection_replies_ignored += 1
            return current
        return valid if len(valid) < len(current) else current

    def _candidate_universe(self):
        """identities (function@address) of every candidate this analysis could examine, before any narrowing."""
        universe = set()
        for key in self.functions_to_be_inspected:
            name, address = self._split_function_key(key)
            universe.add(self._identity(name, address))
        for function, info in self.address_calls_with_created_contract_in_params.items():
            for address in info.get('address', []):
                universe.add(self._identity(function, address))
        for pattern in self.repeated_patterns:
            for f in pattern.get('pattern', []):
                if f.get('function'):
                    universe.add(self._identity(f['function'], f['address']))
        return universe

    def _compute_coverage(self, selected_inspected, selected_created):
        from faultseeker.utils.coverage_audit import scope_counts
        universe = self._candidate_universe()
        report_inventory = getattr(self, '_report_inventory', set())
        selected = set()
        for pattern in self.repeated_patterns:
            for f in pattern.get('pattern', []):
                if f.get('function'):
                    selected.add(self._identity(f['function'], f['address']))
        for key in selected_inspected:
            name, address = self._split_function_key(key)
            selected.add(self._identity(name, address))
        for function in selected_created:
            for address in self.address_calls_with_created_contract_in_params[function].get('address', []):
                selected.add(self._identity(function, address))
        selected.update(getattr(self, 'implementation_items', []))
        if getattr(self, 'only_candidates', None):
            selected.intersection_update(self.only_candidates)
        universe.update(selected)
        # Additional identities already seen before scope filtering, never extra work.
        pre_scope_only = len(report_inventory - universe)
        universe.update(report_inventory)
        # An earlier retryable failure remains pending until its turn in this segment.
        awaiting_retry = set(getattr(self, 'retry_records', {})) - set(self.attempted_function_memo)
        failed = sorted(selected.intersection(self.unresolved_failures) - awaiting_retry)
        pending = sorted(selected - set(self.examined_function_memo) - set(failed))
        recorded = getattr(self, '_limit_stops', {})
        # Preserve event order. Sorting identities here used to invent a stopping point.
        failed_set = set(failed)
        limits = {i: reason for i, reason in recorded.items() if i in failed_set or i in set(pending)}
        stop = getattr(self, 'review_stop', None)
        if limits and not stop:
            first = next(iter(limits))
            stop = dict(stop_reason=limits[first], stopped_at=first, remaining_candidates=len(pending),
                        first_limit_identity=first, limit_scope='individual')
        if stop:
            # The review walker counts groups. Coverage and pending count unique identities.
            stop = dict(stop)
            if self.__dict__.get('review_stop') and 'remaining_candidates' in stop:
                stop['remaining_groups'] = stop['remaining_candidates']
            stop['remaining_candidates'] = len(pending)
        omitted = sorted(universe - selected)
        analyzed = [i for i in selected if i in self.examined_function_memo]
        scope = scope_counts(getattr(self, 'only_candidates', None) or (), universe, selected, analyzed)
        limited = bool(omitted or failed or pending or (scope and scope['requested'] != scope['completed']))
        log = self.__dict__.get('reduction_log', {})
        reduced = sorted(i for i in analyzed if log.get(i))
        source_missing = sorted(i for i in analyzed if 'no function source code' in self.evidence_gaps.get(i, []))
        self._selected_identities, self._analyzed_identities, self._universe_identities = selected, set(analyzed), universe
        self._coverage = {
            # execution axis: did every candidate get analyzed (status / limited)
            # evidence axis: was the evidence each analyzed function saw adequate (evidence_limited): reduced to fit the input budget
            # and/or its contract source missing. A completed execution with limited evidence is NOT a clean negative.
            **({'request_scope': scope, 'pre_scope_only_count': pre_scope_only,
                'requested_complete': bool(scope['requested'] and scope['completed'] == scope['requested']
                                           and not pending and not failed),
                'scope_status': 'requested_complete' if (scope['requested'] and scope['completed'] == scope['requested']
                                                         and not pending and not failed) else 'requested_incomplete'} if scope else {}),
            'reduced_count': len(reduced), 'source_missing_count': len(source_missing),
            'evidence_limited': bool(reduced or source_missing or any(
                self._ADEQUACY_GAP in self.evidence_gaps.get(i, []) for i in analyzed)),
            'status': 'no_candidates' if not universe else ('limited' if limited else 'complete'),
            'limited': limited, 'candidates': len(universe), 'selected': len(selected), 'analyzed': len(analyzed),
            'resume_at': getattr(self, 'resume_at', None), 'pending': pending,
            **(stop or {}), 'limit_stops': limits,
            'omitted': omitted, 'failed': failed, 'selection_rejected': self.selection_rejected,
            'narrowing_disabled': os.environ.get('FAULTSEEKER_ANALYZE_ALL', '').strip().lower() in ('1', 'true', 'yes', 'on'),
            'selection_replies_ignored': self.selection_replies_ignored,
        }

    def function_results(self, limit=None):
        """One record per candidate: its EXECUTION outcome (completed / failed / omitted) and the ADEQUACY of the evidence it saw
        (complete / reduced / source_missing / reduced_source_missing / not_analyzed), with what was reduced and why. Sizes are bytes."""
        universe = getattr(self, '_universe_identities', None)
        if not universe:
            return []
        out = []
        log = self.__dict__.get('reduction_log', {})
        for identity in sorted(universe):
            function, _, address = identity.partition('@')
            analyzed = identity in self._analyzed_identities
            if analyzed:
                execution = 'completed'
            elif identity in self._coverage['failed']:
                execution = 'failed'
            else:
                execution = 'pending' if identity in self._selected_identities else 'omitted'
            reduced = bool(log.get(identity)) if analyzed else False
            no_source = analyzed and 'no function source code' in self.evidence_gaps.get(identity, [])
            evidence = ('not_analyzed' if not analyzed else 'reduced_source_missing' if reduced and no_source
                        else 'reduced' if reduced else 'source_missing' if no_source else 'complete')
            record = {'identity': identity, 'function': function, 'address': address, 'execution': execution, 'evidence': evidence}
            if analyzed:
                scores = getattr(self, '_verdict_scores', {}).get(f"{function}_{address}")
                if scores:
                    record['confidence_scores'] = list(scores)
                if self._ADEQUACY_GAP in self.evidence_gaps.get(identity, []):
                    record['reason'] = self._ADEQUACY_GAP
            if reduced:
                record['reductions'] = [{k: r[k] for k in ('step', 'section', 'tier', 'original_bytes', 'kept_bytes', 'action')}
                                        for r in log[identity][:12]]
            if execution == 'pending':
                own = getattr(self, '_limit_stops', {}).get(identity)
                if own:
                    record['stop_reason'] = own
                stop = own or self._coverage.get('stop_reason')
                if self._coverage.get('resume_at'):
                    record['reason'] = (stop or 'run budget reached').replace('_', ' ') + ', awaiting resume'
                else:
                    record['reason'] = 'not started' + (': ' + stop.replace('_', ' ') if stop else '')
            if execution == 'failed':
                record['failure'] = str(self.unresolved_failures[identity])[:300]
                if identity in getattr(self, '_limit_stops', {}):
                    record['stop_reason'] = self._limit_stops[identity]
            if execution == 'omitted':
                only = getattr(self, 'only_candidates', None)
                if only and identity not in only:
                    record.update(omission_cause='request_scope', reason='Outside the requested scope.')
                else:
                    dropped = getattr(self, 'narrowed_out', {})
                    key = next((k for k in dropped if self._identity(*self._split_function_key(k)) == identity), None)
                    reason = str(dropped.get(key, 'Not selected for analysis.'))[:200]
                    record.update(omission_cause='model_selection' if reason.startswith('narrowing round ') else 'unknown',
                                  reason=reason)
            out.append(record)
            if limit is not None and len(out) >= limit:
                break
        return out

    def source_provenance_report(self):
        """How many contracts' source the analysis actually used. Every source comes from a CURRENT-state lookup (Sourcify or the
        explorer API), never one pinned to the transaction's block, so the report states that as evidence uncertainty."""
        info = getattr(self, 'contract_info', None) or {}
        addresses = set()
        if isinstance(info, dict):
            # A plain dict is already in memory, so reading it costs nothing. The run's store is a lazy mapping that
            # downloads an address on first read, so it is never iterated here.
            addresses.update(str(a).lower() for a, value in info.items() if value)
        # A prefetched or step-fetched source is a source the analysis used, even when the store never held that address.
        for identity in (getattr(self, '_sources_used_ever', ()) or ()):
            address = str(identity).rpartition('@')[2].strip().lower()
            if address:
                addresses.add(address)
        for identity in getattr(self, '_retrieved_sources', ()) or ():
            address = str(identity).rpartition('@')[2].strip().lower()
            if address:
                addresses.add(address)
        return {'sources_used': len(addresses), 'pinned_to_transaction_block': False}

    def source_lookup_report(self, limit=50):
        """What the contract-source lookups reported for the candidate addresses (cause or uncertainty; never a credential)."""
        from faultseeker.data_collection.contract_downloader import ContractDownloader, describe_source_lookup
        addresses = {i.partition('@')[2].lower() for i in (getattr(self, '_universe_identities', None) or [])}
        report = {}
        for address in sorted(addresses):
            outcome = ContractDownloader.lookup_outcomes.get(address)
            if outcome and outcome.get('cause') != 'found' and len(report) < limit:
                key = os.environ.get('ETHERSCAN_API_KEY', '').strip()
                clean = {k: (v.replace(key, '[redacted]') if key and isinstance(v, str) else v) for k, v in outcome.items()}
                report[address] = dict(clean, summary=describe_source_lookup(clean))
        return report

    def coverage_report(self):
        """What the analysis covered: candidates / selected / analyzed / omitted (not selected, never analyzed) / failed.
        status: no_candidates (nothing to analyze), complete, or limited (some candidates were omitted or failed). An omitted
        candidate is not analyzed and says nothing about whether it is safe."""
        cov = getattr(self, '_coverage', None)
        if cov is None:
            return {'status': 'no_candidates', 'limited': False, 'candidates': 0, 'selected': 0, 'analyzed': 0, 'omitted': [],
                    'failed': [], 'selection_rejected': 0, 'selection_replies_ignored': 0}
        return deepcopy(cov)

    def _segment_expired(self):
        end = getattr(self, 'segment_deadline', None)
        return end is not None and time.monotonic() >= end

    @contextmanager
    def _attempt_timer(self, seconds):
        """Interrupt even a blocked tool inside the Linux worker, outside checkpoint I/O."""
        end = getattr(self, 'segment_deadline', None)
        if (not hasattr(signal, 'setitimer')
                or os.getenv('FAULTSEEKER_ISOLATED_RUN') != '1'
                or threading.current_thread() is not threading.main_thread()):
            yield
            return

        outer = remaining_seconds()
        if end is not None:
            outer = min(outer if outer is not None else float('inf'), end - time.monotonic())
        segment_first = outer is not None and outer <= seconds

        def expired(signum, frame):
            if segment_first:
                raise _SegmentExpired()
            raise _CandidateExpired()

        previous = signal.signal(signal.SIGALRM, expired)
        try:
            signal.setitimer(signal.ITIMER_REAL, max(.000001, outer if segment_first else seconds))
            yield
        except _CandidateExpired:
            raise ProviderFailure('deadline', 'candidate wall-clock budget ended') from None
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

    @contextmanager
    def _review_item(self, identities):
        """Guard preparation as well as execution in each of the four passes."""
        pending = list(dict.fromkeys(i for i in identities if self._candidate_pending(i)))
        if not pending or getattr(self, 'resume_at', None):
            yield []
            return
        if getattr(self, 'review_stop', None):
            # Walk the remaining groups for accounting only. A repeated pattern
            # can have several identities but is one candidate.
            unseen = set(pending) - self._untouched
            if unseen:
                self._untouched.update(unseen)
                self.review_stop['remaining_candidates'] += 1
                self.review_stop.setdefault('next_candidate', next(i for i in pending if i in unseen))
            yield []
            return
        if self._segment_expired():
            self.resume_at = pending[0]
            yield []
            return
        try:
            yield pending
        except AllProvidersDegraded:
            raise
        except Exception as exc:
            self._record_item_error(pending, exc)

    def _record_item_error(self, identities, exc):
        self._provider_streak = 0
        self.local_failures.update(identities)
        reason = scrub_error(f"{type(exc).__name__}: {exc}")
        for identity in identities:
            if identity not in self.attempted_function_memo:
                self.attempted_function_memo.append(identity)
            self.failed_function_memo[identity] = self.MAX_CANDIDATE_ATTEMPTS
            self.unresolved_failures[identity] = reason
        self._carry_append(self._candidate_record(identities, False, reason, 0))

    # -- candidate order ---------------------------------------------------------------------------------------
    def _candidate_order(self, selected_functions, implementation_candidates):
        """Order the three candidate groups so a named candidate is attempted FIRST, and record the order used.

        FAULTSEEKER_FIRST_CANDIDATES names candidates (`function@address`, comma separated). It reorders and nothing
        else: every candidate is still attempted, in the same three groups, and coverage still says what the budget
        cut. A group holding a named candidate runs before the other groups, and inside each group the named ones come
        first; everything else keeps its order.

        Why: run 9d5071bca9f744a7 reached the candidate that carries the verdict (performOperations@0x45e1...) with 4.5
        seconds of run budget left, after two other candidates had spent the cap. Order is a budget decision, so the
        candidate whose verdict matters should meet the budget first.
        """
        first = set()
        for raw in (os.environ.get('FAULTSEEKER_FIRST_CANDIDATES') or '').split(','):
            raw = raw.strip()
            if not raw:
                continue
            # Only the address is case-insensitive: Solidity names are not (`Foo` and `foo` are different functions).
            name, _, address = raw.partition('@')
            first.add(self._identity(name, address) if address else raw)
        self.first_candidates = first
        patterns = list(self.repeated_patterns)
        # Preserve ranked sequences. Sets have no stable order across processes.
        selected = (sorted(selected_functions) if isinstance(selected_functions, (set, frozenset))
                    else list(selected_functions))
        implementation = list(implementation_candidates)

        def pattern_identities(pattern):
            return [self._identity(c['function'], c.get('address'))
                    for c in (pattern.get('pattern') or []) if c.get('function')]

        def selected_identity(key):
            return self._identity(*self._split_function_key(key))

        if first:
            # Stable sorts: without a named candidate every list keeps exactly the order it had before this existed, so
            # nothing about an ordinary run changes.
            patterns.sort(key=lambda p: 0 if first.intersection(pattern_identities(p)) else 1)
            selected.sort(key=lambda f: 0 if selected_identity(f) in first else 1)
            implementation.sort(key=lambda i: 0 if i in first else 1)
        groups = [
            ('pattern', patterns, lambda items: bool(items) and bool(first.intersection(pattern_identities(items[0])))),
            ('implementation', implementation, lambda items: bool(items) and items[0] in first),
            ('selected', selected, lambda items: bool(items) and selected_identity(items[0]) in first),
        ]
        groups.sort(key=lambda group: 0 if group[2](group[1]) else 1)
        self._group_order = [group[0] for group in groups]
        if first:
            print('candidate groups in order:', self._group_order, '| first:', sorted(first))
        return patterns, selected, implementation, self._group_order

    @token_budget()
    def _review_function_calls(self):
        # The CLI may reuse the same analyzer for another transaction.
        if hasattr(self, '_configured_lanes') and (self._lanes != self._configured_lanes
                                                  or self.txn_analyzer_model != self._configured_lanes[0]):
            self._lanes = self._configured_lanes.copy()
            self._build_agents(self._lanes[0])
        self.resume_at = None
        self.review_stop = None
        self._untouched = set()
        self._provider_streak = 0
        self._verdict_scores = {}
        self._terminal_gaps = set()
        self._limit_stops = {}
        self._retry_at = {}
        self.local_failures = set()
        self.selection_plan = None
        self.selection_rejected = 0
        self.selection_replies_ignored = 0
        self.narrowed_out = {}
        self._coverage = None
        self.verdict_rejections = {}
        self.examined_function_memo = []
        self.evidence_gaps = {}
        self.failed_function_memo = {}
        self.attempted_function_memo = []
        self.unresolved_failures = {}
        self.narrowed_out = {}                      # candidate key -> why it was not analysed (never silent)
        self._carry_load()
        if os.getenv("FAULTSEEKER_REQUIRE_CARRY") == "1" and (
                not self.resumed_from or self.resumed_from["skipped_lines"]):
            raise RuntimeError("Verified candidate checkpoint could not be loaded")
        analyze_all = os.environ.get('FAULTSEEKER_ANALYZE_ALL', '').strip().lower() in ('1', 'true', 'yes', 'on')
        # Request scope is applied BEFORE narrowing and address-normalized on every path
        # (API and env): a named candidate can never be narrowed away or lost to checksum case.
        only = set()
        for raw in (os.environ.get('FAULTSEEKER_ONLY_CANDIDATES') or '').split(','):
            raw = raw.strip()
            if '@' in raw:
                name, _, address = raw.partition('@')
                if name.strip() and address.strip():
                    only.add(self._identity(name.strip(), address.strip()))
        self.only_candidates = only
        self._report_inventory = self._candidate_universe() if only else set()
        selected_functions = list(self.functions_to_be_inspected)
        if only:
            selected_functions = [f for f in selected_functions
                                  if self._identity(*self._split_function_key(f)) in only]
            self.repeated_patterns = [
                pat for pat in self.repeated_patterns
                if any(self._identity(c['function'], c.get('address')) in only
                       for c in (pat.get('pattern') or []) if c.get('function'))]
        plan = self.selection_plan
        if plan:
            selected_functions = [k for k in plan['inspected'] if k in self.functions_to_be_inspected]
            self.selection_rejected = plan['rejected']
            self.selection_replies_ignored = plan['ignored']
            self.narrowed_out = plan['omissions']
        if analyze_all:
            print(f"         narrowing disabled (FAULTSEEKER_ANALYZE_ALL): analysing all {len(selected_functions)} candidates", flush=True)
        count = 0
        while not plan and (not analyze_all) and (not only) and (len(selected_functions) > 5) and (count < 3):
            count += 1
            function_call_to_be_inspected_summary = {}
            for function_call in self.functions_to_be_inspected:
                function_call_to_be_inspected_summary[function_call] = {
                    'count_of_appreance': self.functions_to_be_inspected[function_call]['count'],
                    'example_calls': self.functions_to_be_inspected[function_call]['calls'][:3]
                }
            prompt = self.function_prompts.narrow_down_functions.format(
                function_call_to_be_inspected = json.dumps(function_call_to_be_inspected_summary),
                balance_change = json.dumps(self.fundflow_analysis['balance_change'])
            )
            by_canonical = {self._canonical_key(k): k for k in self.functions_to_be_inspected}
            before = set(selected_functions)
            selected_functions = self._apply_narrowing(
                selected_functions, self._narrowing_reply(prompt, len(selected_functions)),
                lambda n: (n if n in self.functions_to_be_inspected else by_canonical.get(self._canonical_key(n))) if isinstance(n, str) else None)
            for dropped in before - set(selected_functions):
                self.narrowed_out.setdefault(dropped, f"narrowing round {count}: the model did not name it among the functions most likely to be vulnerable")
        selected_functions_with_created_contract_in_params = list(self.address_calls_with_created_contract_in_params.keys())
        if only:
            selected_functions_with_created_contract_in_params = [
                f for f in selected_functions_with_created_contract_in_params
                if any(self._identity(f, a) in only
                       for a in self.address_calls_with_created_contract_in_params[f]['address'])]
        count = 0
        while not plan and (not analyze_all) and (not only) and (len(selected_functions_with_created_contract_in_params) > 5) and (count < 3):
            count += 1
            function_call_to_be_inspected_summary = {}
            for function_call in self.address_calls_with_created_contract_in_params:
                function_call_to_be_inspected_summary[function_call] = {
                    'count_of_appreance': self.address_calls_with_created_contract_in_params[function_call]['count'],
                    'example_calls': self.address_calls_with_created_contract_in_params[function_call]['calls'][:3]
                }
            prompt = self.function_prompts.narrow_down_functions_with_created_contracts.format(
                function_call_to_be_inspected = json.dumps(function_call_to_be_inspected_summary),
            )
            created = self.address_calls_with_created_contract_in_params
            before_created = set(selected_functions_with_created_contract_in_params)
            selected_functions_with_created_contract_in_params = self._apply_narrowing(
                selected_functions_with_created_contract_in_params,
                self._narrowing_reply(prompt, len(selected_functions_with_created_contract_in_params)),
                lambda n: n if n in created else (self._split_function_key(n)[0] if self._split_function_key(n)[0] in created else None))
            for dropped in before_created - set(selected_functions_with_created_contract_in_params):
                self.narrowed_out.setdefault(dropped, f"narrowing round {count}: the model did not name it among the functions most likely to be vulnerable")
        
        if plan:
            selected_functions_with_created_contract_in_params = plan['created']
        else:
            self.selection_plan = dict(inspected=list(selected_functions),
                                       created=selected_functions_with_created_contract_in_params,
                                       rejected=self.selection_rejected, ignored=self.selection_replies_ignored,
                                       omissions=self.narrowed_out)
        coverage_inspected = [f for f in selected_functions if f in self.functions_to_be_inspected]
        coverage_created = [f if f in self.address_calls_with_created_contract_in_params else self._split_function_key(f)[0]
                            for f in selected_functions_with_created_contract_in_params
                            if f in self.address_calls_with_created_contract_in_params
                            or self._split_function_key(f)[0] in self.address_calls_with_created_contract_in_params]

        if only:
            def _kept(identity):
                return identity in only
            selected_functions = [f for f in selected_functions
                                  if _kept(self._identity(*self._split_function_key(f)))]
            selected_functions_with_created_contract_in_params = [
                f for f in selected_functions_with_created_contract_in_params
                if any(_kept(self._identity(f, a)) for a in self.address_calls_with_created_contract_in_params[f]['address'])]
            self.repeated_patterns = [
                pat for pat in self.repeated_patterns
                if any(_kept(self._identity(c['function'], c.get('address')))
                       for c in (pat.get('pattern') or []) if c.get('function'))]
        self._prepare_children_call_memo(selected_functions, isolate=True)
        covered = {self._identity(*self._split_function_key(f)) for f in
                   list(selected_functions) + list(selected_functions_with_created_contract_in_params)}
        for pattern in self.repeated_patterns:
            for call in pattern.get('pattern') or []:
                if call.get('function'):
                    covered.add(self._identity(call['function'], call.get('address')))
        implementation_pool = self._implementation_candidates(exclude=covered)
        if only:
            self._report_inventory.update(implementation_pool)
        self.implementation_items = [i for i in implementation_pool if (not only or i in only)]
        implementation_candidates = [i for i in self.implementation_items if self._candidate_inline_pending(i)]
        total_functions = (len(self.repeated_patterns) + len(selected_functions_with_created_contract_in_params)
                           + len(selected_functions) + len(implementation_candidates))
        print('candidates to be analyzed (named, by address):', {
            'repeated_patterns': [f"{i.get('function')}@{str(i.get('address') or '').lower()}" for pat in self.repeated_patterns for i in (pat.get('pattern') or [])],
            'selected_functions': sorted(selected_functions),
            'created_contract_params': sorted(selected_functions_with_created_contract_in_params),
            'trace_functions_kept_whole': implementation_candidates,
        })
        current = 0
        self._candidate_total = total_functions
        self._selected_count = total_functions
        self._candidate_index = 0
        print('repeated patterns to be analyzed:', self.repeated_patterns)
        self._ordered_patterns, self._ordered_selected, self._ordered_implementation, self._group_order = (
            self._candidate_order(selected_functions, implementation_candidates))
        for kind in self._group_order:
            if kind == 'pattern':
                for repeated_pattern in self._ordered_patterns:
                    if self.resume_at:
                        break
                    group = [self._identity(f['function'], f.get('address')) for f in repeated_pattern['pattern'] if f.get('function')]
                    group = [i for i in group if self._candidate_inline_pending(i) and (not only or i in only)]
                    with self._review_item(group) as identities:
                        if not identities:
                            continue
                        current += 1
                        print(f"         [{current}/{total_functions}] Analyzing repeated pattern...")
                        self.task_tree = ''
                        self.function_call_info_summary = {}
                        self.current_task = ''
                        self.processing_result = ''
                        self.children_call_memo_single = {}
                        if 'start_index' in repeated_pattern:
                            del repeated_pattern['start_index']
                        if 'end_index' in repeated_pattern:
                            del repeated_pattern['end_index']
                        self.function_call_info_summary = dict(repeated_pattern)
                        self.function_call_info_summary['pattern'] = [
                            f for f in repeated_pattern['pattern'] if f.get('function')
                            and self._identity(f['function'], f.get('address')) in identities]
                        function_call_related_info = {}
                        for f in self.function_call_info_summary['pattern']:
                            if f['function']:
                                related_info = self._retrieve_related_info(f['address'], f['function'])
                                if related_info:
                                    self._update_children_call_memo(self._trace_children_at(f['depth']), f['function'])
                                    function_call_related_info[f"{f['function']}::{f['address']}"] = related_info
                        self.function_call_info_summary['function_call_related_info'] = function_call_related_info
                        self.function_call_info_summary['high_appreance_count_children_calls'] = self.select_high_appreance_count_children_calls()
                        if self._run_candidate(identities, 'repeated pattern'):
                            continue
                        repeated_pattern['analysis_result'] = {
                            'task_tree': self.task_tree,
                            'function_call_info_summary': self.function_call_info_summary,
                            'potentially_vulnerable_functions': self.potentially_vulnerable_functions,
                            'current_understanding': self.understanding_result
                        }
            elif kind == 'implementation':
                print('implementation functions to be analyzed (proxy -> code that runs):', self._ordered_implementation)
                for identity in self._ordered_implementation:
                    if self.resume_at:
                        break
                    with self._review_item([identity]) as pending:
                        if not pending:
                            continue
                        function, address = identity.rsplit('@', 1)
                        current += 1
                        print(f"         [{current}/{total_functions}] Analyzing {function} (proxy implementation)...")
                        self.task_tree = ''
                        self.function_call_info_summary = {}
                        self.current_task = ''
                        self.processing_result = ''
                        self.children_call_memo_single = {}
                        related = self._retrieve_related_info(address, function)
                        # The same shape the ranked pass builds. A summary with 'function' but no 'calls' makes the child-call
                        # readers raise KeyError('calls') and the candidate dies before its first step.
                        key = f"{function}::{address}".lower()
                        self.function_call_info_summary = {
                            'function': function,
                            'address': address,
                            'appreance_count': len((self.tx_analysis or {}).get('function_call_loc_memo', {}).get(key) or []),
                            'calls': list((self.tx_analysis or {}).get('function_call_loc_memo', {}).get(key) or []),
                            'function_call_related_info': {f"{function}::{address}": related} if related else {},
                        }
                        self.function_call_info_summary['high_appreance_count_children_calls'] = self.select_high_appreance_count_children_calls()
                        if self._run_candidate([identity], 'proxy implementation'):
                            continue
                print('functions with created contract in params to be analyzed:', selected_functions_with_created_contract_in_params)
                for function in selected_functions_with_created_contract_in_params:
                    # Keys of this mapping are bare function names; an underscore is part of the name, never a separator.
                    if function not in self.address_calls_with_created_contract_in_params:
                        bare = self._split_function_key(function)[0]
                        if bare not in self.address_calls_with_created_contract_in_params:
                            continue
                        function = bare
                    addresses = [a for a in self.address_calls_with_created_contract_in_params[function]['address']
                                 if self._candidate_inline_pending(self._identity(function, a))
                                 and (not only or self._identity(function, a) in only)]
                    if not addresses:
                        continue
                    if self.resume_at:
                        break
                    with self._review_item([self._identity(function, a) for a in addresses]) as pending:
                        if not pending:
                            continue
                        current += 1
                        print(f"         [{current}/{total_functions}] Analyzing {function} (created contract param)...")
                        self.task_tree = ''
                        self.function_call_info_summary = {}
                        self.current_task = ''
                        self.processing_result = ''
                        # self.understanding_result = ''
                        self.children_call_memo_single = {}
                        function_name = function
                        appreance_count = self.address_calls_with_created_contract_in_params[function]['count']
                        function_calls = self.address_calls_with_created_contract_in_params[function]['calls']
                        # self._retrieve_children_calls(function_calls,function_name)
                        self.function_call_info_summary = {
                            'function': function_name,
                            'appreance_count': appreance_count,
                            'calls': function_calls,
                            'note': 'this function contains a created contract in its params'
                        }
                        address_related_info = {}
                        self.children_call_memo_single = {}
                        for address in addresses:
                            related_info = self._retrieve_related_info(address, function_name)
                            if related_info:
                                self._update_children_call_memo(self._trace_children_at(function_calls[0]['depth']), function_name)
                                address_related_info[address] = related_info
                        if address_related_info:
                            self.function_call_info_summary['address_related_info'] = address_related_info
                        self.function_call_info_summary['high_appreance_count_children_calls'] = self.select_high_appreance_count_children_calls()
                        if self._run_candidate([self._identity(function, a) for a in addresses], function_name):
                            continue
                        self.address_calls_with_created_contract_in_params[function]['analysis_result'] = {
                            'task_tree': self.task_tree,
                            'function_call_info_summary': self.function_call_info_summary,
                            'potentially_vulnerable_functions': self.potentially_vulnerable_functions,
                            'current_understanding': self.understanding_result
                        }
            else:
                print('ranked-pass functions (proxy implementations are listed separately):', self._ordered_selected)
                for function in self._ordered_selected:
                    if function in self.functions_to_be_inspected:
                        self.task_tree = ''
                        self.function_call_info_summary = {}
                        self.current_task = ''
                        self.processing_result = ''
                        # self.understanding_result = ''
                        function_name, address = self._split_function_key(function)
                        if not self._candidate_inline_pending(self._identity(function_name, address)):
                            continue
                        if self.resume_at:
                            break
                        with self._review_item([self._identity(function_name, address)]) as pending:
                            if not pending:
                                continue
                            current += 1
                            print(f"         [{current}/{total_functions}] Analyzing {function_name}...")
                            appreance_count = self.functions_to_be_inspected[function]['count']
                            function_calls = self.functions_to_be_inspected[function]['calls']
                            # self._retrieve_children_calls(function_calls,function_name)
                            related_info = self._retrieve_related_info(address, function_name)
                            self.function_call_info_summary = {
                                'function': function_name,
                                'address': address,
                                'appreance_count': appreance_count,
                                'calls': function_calls,
                            }
                            if related_info:
                                self.function_call_info_summary.update(related_info)
                            self._retrieve_chidlren_calls_memo_single(function_name,address)
                            self.function_call_info_summary['high_appreance_count_children_calls'] = self.select_high_appreance_count_children_calls()
                            if self._run_candidate([self._identity(function_name, address)], function_name):
                                continue
                            self.functions_to_be_inspected[function]['analysis_result'] = {
                                'task_tree': self.task_tree,
                                'function_call_info_summary': self.function_call_info_summary,
                                'potentially_vulnerable_functions': self.potentially_vulnerable_functions,
                                'current_understanding': self.understanding_result
                            }
        self._run_deferred_budget_retries()
        if self.review_stop:
            next_item = self.review_stop.pop('next_candidate', self.review_stop['stopped_at'])
            resume_self = self.review_stop.pop('resume_self', False)
            self.resume_at = (self.review_stop['stopped_at']
                              if resume_self or self.review_stop['stop_reason'] == 'run_token_budget'
                              else next_item)
        # Keep retry eligibility when the segment ends before the retry pass.
        waiting = set(self.retry_records) - set(self.attempted_function_memo)
        for line in dict.fromkeys(self.retry_records[i] for i in sorted(waiting)):
            record = json.loads(line)
            record['identities'] = [i for i in record['identities'] if i in waiting]
            self._carry_append_raw(json.dumps(record))
        self._compute_coverage(coverage_inspected, coverage_created)

    def _run_deferred_budget_retries(self):
        """Retry, at the END of the run, the candidates an earlier run's wall-clock budget cut short.

        At the end and not inline, because a slow candidate that eats the run is exactly what a budget stop means. Each
        one gets a single attempt at double the budget; a second budget stop is frozen as a named gap by the record's
        budget_raised flag.
        """
        for identity in sorted(getattr(self, 'deferred_budget_retry', set())):
            if not self._candidate_pending(identity):
                continue
            function, _, address = identity.rpartition('@')
            if not function or not address:
                continue
            if getattr(self, 'resume_at', None):
                break
            if getattr(self, 'only_candidates', None) and identity not in self.only_candidates:
                continue
            with self._review_item([identity]) as pending:
                if not pending:
                    continue
                print(f"         [deferred] retrying {function} with a raised budget", flush=True)
                self.task_tree = ''
                self.current_task = ''
                self.processing_result = ''
                self.children_call_memo_single = {}
                related = self._retrieve_related_info(address, function)
                key = f"{function}::{address}".lower()
                self.function_call_info_summary = {
                    'function': function,
                    'address': address,
                    'appreance_count': len((self.tx_analysis or {}).get('function_call_loc_memo', {}).get(key) or []),
                    'calls': list((self.tx_analysis or {}).get('function_call_loc_memo', {}).get(key) or []),
                    'function_call_related_info': {f"{function}::{address}": related} if related else {},
                }
                self._run_candidate([identity], f"{function} (raised budget)", budget_raised=True)

    # -- candidate identity and outcomes -----------------------------------------------------------------------
    # How many full attempts one candidate gets inside a run. Two was the only setting until run 7b8a2af7220848b2: a
    # candidate that overran its wall was cut, the second attempt re-sent the whole prompt, and the candidate paid twice
    # for the same work and failed both times. A demo run sets one attempt and a longer wall (FAULTSEEKER_CANDIDATE_ATTEMPTS).
    try:
        MAX_CANDIDATE_ATTEMPTS = max(1, int(os.environ.get("FAULTSEEKER_CANDIDATE_ATTEMPTS", "2") or 2))
    except ValueError:
        MAX_CANDIDATE_ATTEMPTS = 2

    @staticmethod
    def _identity(function, address):
        """A candidate is a function ON A CONTRACT: 'function@address'. The address is normalized (lower-case); the function
        name is not, because Solidity names are case-sensitive (`Foo` and `foo` are different functions)."""
        return f"{function}@{str(address or '').lower()}"

    def _candidate_pending(self, identity):
        """True unless it was already analyzed successfully or has used up its attempts."""
        return (identity not in self.examined_function_memo
                and self.failed_function_memo.get(identity, 0) < self.MAX_CANDIDATE_ATTEMPTS)

    def _candidate_inline_pending(self, identity):
        """Pending, and not waiting for its raised-budget retry.

        A candidate whose earlier wall-clock budget cut it short is retried ONCE at double the budget, at the end of the
        run. Without this the normal loop picks it up first at the default budget, spends the whole budget again, marks it
        failed, and the deferred pass then finds it no longer pending - so the raised-budget retry the rule promises would
        never happen. Run bbceb2d7fdd54624 hit exactly that with computeLiquidity@0x3297c8db.
        """
        return self._candidate_pending(identity) and identity not in getattr(self, 'deferred_budget_retry', set())

    # -- durable per-candidate records, and resuming a chain from them -------------------------------------------
    # A container restart used to erase a whole run: fifteen hours of analysis lived only in this process. Each finished
    # candidate is now written to a JSON line the moment it finishes, and a later run reads those lines back and carries
    # on from the first candidate that has no line. One candidate is the shortest thing that can be lost.

    def _candidate_record(self, identities, ok, reason, tokens):
        """What one finished candidate leaves behind: its verdicts, why it failed when it did, and what it cost."""
        findings = {}
        for identity in identities:
            # Verdicts are stored under the analysis's own identifier form (<name>_<address>); a candidate is named
            # <name>@<address>. Looking the record up by the '@' form silently dropped every accepted finding - the
            # Euler control's verdict came back at 0.95 and the record still said {}.
            name, _, address = str(identity).partition('@')
            key = f"{name}_{address.lower()}" if address else identity
            stored = self.potentially_vulnerable_functions.get(key)
            if stored is not None:
                findings[identity] = deepcopy(stored)
        log = self.__dict__.get('reduction_log', {}) or {}
        rejections = self.__dict__.get('verdict_rejections', {}) or {}
        return {
            # The transaction and chain ride on every line: a record of another transaction must never be carried in,
            # because the findings were grounded in that transaction's trace.
            'txn_hash': getattr(self, 'txn_hash', ''),
            'chain': getattr(self, 'chain', ''),
            'identities': list(identities),
            'ok': bool(ok),
            'reason': str(reason or '')[:300],
            # A candidate retried with a raised wall-clock budget says so, so a second budget stop is final instead of
            # being retried forever across runs.
            'budget_raised': bool(getattr(self, '_budget_raised_attempt', False)),
            'tokens': int(tokens or 0),
            'model': getattr(self, 'txn_analyzer_model', ''),
            **({'run_id': os.environ['FAULTSEEKER_RUN_ID']} if os.getenv('FAULTSEEKER_RUN_ID') else {}),
            'finished_at': 
time.time(),
            'findings': findings,
            'evidence_gaps': {i: self.evidence_gaps[i] for i in identities if i in getattr(self, 'evidence_gaps', {})},
            'local_error': not ok and bool(set(identities) & getattr(self, 'local_failures', set())),
            **({'plan': self.selection_plan} if getattr(self, 'selection_plan', None) and not self.candidates_done else {}),
            'reduction_log': {i: deepcopy(log[i]) for i in identities if i in log},
            # A failed candidate keeps every rejection: when the model named a function the parser could not use,
            # the key it used is the only evidence of why, and filtering by identity used to drop exactly that case.
            'transcript': _agent_transcript(),
            'invariant_assessment': deepcopy(getattr(self, 'last_assessment', None)),
            **({'empty_verdict': deepcopy(self.empty_verdict)} if getattr(self, 'empty_verdict', None) else {}),
            'verdict_rejections': {k: deepcopy(v) for k, v in rejections.items()
                                   if (not ok) or any(i in str(k) for i in identities)},
        }

    def _carry_append_raw(self, line):
        """Copy one record line from an earlier run into this run's record, unchanged."""
        carry_out = getattr(self, 'carry_out', '')
        if not carry_out:
            return
        try:
            with open(carry_out, 'a', encoding='utf-8') as fh:
                fh.write(str(line).rstrip('\n') + '\n')
        except OSError:
            if os.getenv("FAULTSEEKER_CHECKPOINT_ACK") == "1":
                raise SystemExit("Could not preserve inherited checkpoint")

    def _carry_append(self, record):
        """Append one finished candidate to this run's record file, so a restart costs that candidate at most."""
        # Count the completed job once, before optional checkpoint I/O. Inherited rows
        # use _carry_append_raw and belong to the earlier run.
        from faultseeker.utils.agent import current_ledger
        usage = getattr(current_ledger('run'), 'usage_report', None)
        if usage is not None:
            usage.job(record['ok'], record['tokens'])
        carry_out = getattr(self, 'carry_out', '')
        if not carry_out:
            return
        try:
            os.makedirs(os.path.dirname(carry_out) or '.', exist_ok=True)
            with open(carry_out, 'a', encoding='utf-8') as fh:
                fh.write(json.dumps(record, default=str) + '\n')
                fh.flush()
                os.fsync(fh.fileno())
            self.candidates_done = getattr(self, 'candidates_done', 0) + 1
            print(f"         [candidates] {self.candidates_done} recorded "
                  f"({'analysed' if record['ok'] else 'failed'}, {record['tokens']} tokens)", flush=True)
            if os.getenv("FAULTSEEKER_CHECKPOINT_ACK") == "1" and sys.stdin.readline() != "ok\n":
                raise SystemExit("Candidate checkpoint was not acknowledged")
        except Exception as exc:                       # noqa: BLE001 - losing the record costs time, never the run
            if os.getenv("FAULTSEEKER_CHECKPOINT_ACK") == "1":
                raise SystemExit("Candidate checkpoint failed") from exc
            print(f"         ! could not write the candidate record ({type(exc).__name__}): a restart would lose this run",
                  flush=True)

    @staticmethod
    def _is_budget_reason(reason):
        """True when a recorded failure was the candidate's own wall-clock budget ending."""
        text = str(reason or '').lower()
        return 'candidate_time_budget' in text or 'wall-clock budget' in text or 'wall-clock' in text and 'budget' in text

    @staticmethod
    def _is_provider_reason(reason):
        """True when a recorded failure was the provider failing, not the analysis concluding."""
        text = str(reason or '').lower()
        if any(k in text for k in FunctionAnalyzer._LIMITS):
            return False
        return ('providerfailure' in text or 'provider failure' in text
                or 'provider call failed' in text or 'providertimeout' in text)

    def _carry_load(self):
        """Take the candidates an earlier run of this same transaction and chain already finished.

        Never raises: an unreadable, foreign or older record is reported and the run goes on cold, because a resume that
        cannot be trusted must not quietly change what the report means."""
        self.resumed_from = None
        self.carried_identities = set()
        self.deferred_budget_retry = set()
        self.retry_records = {}
        self.__dict__.setdefault('reduction_log', {})
        self.candidates_done = 0
        carry_in = getattr(self, 'carry_in', '')
        if not carry_in:
            return
        try:
            with open(carry_in, 'r', encoding='utf-8') as fh:
                lines = [line for line in fh.read().splitlines() if line.strip()]
        except FileNotFoundError:
            print(f"         \u21ba no candidate record at {os.path.basename(carry_in)}: running cold", flush=True)
            return
        except Exception as exc:                       # noqa: BLE001 - a damaged record is a cold run, never a crash
            print(f"         \u21ba candidate record could not be read ({type(exc).__name__}): running cold", flush=True)
            return
        carried, skipped = 0, 0
        keep_lines = []          # lines this run will never write itself, so it must pass them on
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                skipped += 1
                continue
            if not isinstance(record, dict) or not isinstance(record.get('identities'), list):
                skipped += 1
                continue
            identities = [i for i in record['identities'] if isinstance(i, str)]
            if not identities:
                skipped += 1
                continue
            if (str(record.get('txn_hash') or '').lower() != str(getattr(self, 'txn_hash', '')).lower()
                    or record.get('chain') != getattr(self, 'chain', '')):
                skipped += 1
                continue
            limit = record.get('stop_reason')
            if limit not in self._LIMITS:
                # Older snapshots stored the exception class as a prefix.
                detail = str(record.get('reason')).removeprefix('ProviderFailure: ')
                limit = detail.split(':', 1)[0]
            if limit in self._LIMITS:
                record['reason'] = str(record['reason']).removeprefix('ProviderFailure: ')
                record['stop_reason'] = limit
                line = json.dumps(record)
                self.__dict__.setdefault('_terminal_gaps', set()).update(identities)
                self.__dict__.setdefault('_limit_stops', {}).update(dict.fromkeys(identities, limit))
            if record.get('local_error'):
                self.__dict__.setdefault('local_failures', set()).update(identities)
            if record.get('plan'):
                self.selection_plan = record['plan']
            self.__dict__.setdefault('evidence_gaps', {}).update(record.get('evidence_gaps') or {})
            for identity, findings in (record.get('findings') or {}).items():
                # The record names a candidate <name>@<address>; the analysis stores verdicts as <name>_<address>.
                name, _, address = str(identity).partition('@')
                key = f"{name}_{address.lower()}" if address else identity
                self.potentially_vulnerable_functions[key] = findings
            for identity, entry in (record.get('reduction_log') or {}).items():
                self.reduction_log[identity] = entry
            for key, entry in (record.get('verdict_rejections') or {}).items():
                self.verdict_rejections[key] = entry
            if record.get('ok'):
                for identity in identities:
                    if identity not in self.examined_function_memo:
                        self.examined_function_memo.append(identity)
                    self.carried_identities.add(identity)
                keep_lines.append(line)
            elif self._is_budget_reason(record.get('reason')) and not record.get('budget_raised'):
                # The candidate's own wall-clock budget ended: the model was too slow, which is not a verdict on the
                # candidate. It is retried ONCE at the end of the next run with double the budget; if it stops on budget
                # again at that setting it is frozen as a named gap, so a candidate that can never finish cannot loop.
                for identity in identities:
                    self.unresolved_failures[identity] = str(record.get('reason'))
                    self.deferred_budget_retry.add(identity)
                    self.retry_records[identity] = line
            elif self._is_provider_reason(record.get('reason')) or 'run_token_budget' in str(record.get('reason')):
                # A provider outage is not a verdict on the candidate. It stays pending so a later run can analyse it, and
                # keeps the earlier reason in case it fails again. Freezing it as a named gap makes an outage permanent:
                # run 3e37e2babde844f3 lost 39 candidates to the provider answering "DEGRADED function cannot be invoked",
                # and carrying those as gaps would have meant no resume ever analysed them.
                for identity in identities:
                    self.unresolved_failures[identity] = str(record.get('reason'))
                    # Keep the row until a new attempt replaces it, or a second resume finds the record short.
                    self.retry_records[identity] = line
            else:
                # A candidate that failed on its own merits in the earlier run is still a named gap, not a retry: it keeps
                # its reason.
                for identity in identities:
                    self.failed_function_memo[identity] = self.MAX_CANDIDATE_ATTEMPTS
                    self.unresolved_failures[identity] = record.get('reason') or 'failed in an earlier run'
                    self.carried_identities.add(identity)
                keep_lines.append(line)
            carried += 1
        if not carried:
            print("         \u21ba candidate record held nothing usable: running cold", flush=True)
            return
        for line in keep_lines:
            # A resume carries the record it read, it does not consume it. Without this, a second resume in the same
            # chain lost everything the first one had carried: run 868334228aba47e9 resumed from 6b1b4b3aafbc4797 and
            # saw only its 5 lines, so glm's 14 analysed candidates from 3e37e2babde844f3 were put back on the work list
            # and would have been judged again by a different model. Only the lines this run will never write itself are
            # copied - a candidate being retried gets a fresh line of its own.
            self._carry_append_raw(line)
        self.resumed_from = {
            'run': getattr(self, 'carry_in_label', '') or 'an earlier run',
            'candidates': carried,
            'analysed': len([i for i in self.examined_function_memo if i in self.carried_identities]),
            'skipped_lines': skipped,
        }
        print(f"         \u21ba resuming from {self.resumed_from['run']}: {carried} candidate(s) already recorded "
              f"({self.resumed_from['analysed']} analysed), skipping them", flush=True)

    def _capture_candidate_attempt_state(self):
        """Capture an isolated baseline of mutable per-candidate analysis state."""
        self.__dict__.setdefault('verdict_rejections', {})
        self.__dict__.setdefault('reduction_log', {})
        return {
            field: deepcopy(getattr(self, field))
            for field in _CANDIDATE_ATTEMPT_STATE_FIELDS
        }


    def _restore_candidate_attempt_state(self, state):
        """Restore mutable per-candidate state without changing failure/success history."""
        for field, value in state.items():
            setattr(self, field, deepcopy(value))


    @staticmethod
    def _candidate_seconds():
        """Shared wall clock across all attempts, including retries and pauses."""
        # Two full 600s requests + 600s to iterate = 1,800s, above the observed
        # 19 minutes (1,140s). A larger request override needs at least two slots.
        default = max(1800, math.ceil(2 * min(analysis_request_seconds(), 3600)))
        raw = os.environ.get('FAULTSEEKER_CANDIDATE_SECONDS', '').strip()
        try:
            value = int(raw) if raw else default
        except ValueError:
            value = default
        return min(max(value, 30), 7200)

    def _candidate_budget_seconds(self, budget_raised=False):
        """Wall-clock budget of one attempt: the default, or double it for a deferred retry, capped at two hours."""
        return min(self._candidate_seconds() * (2 if budget_raised else 1), 7200)

    @staticmethod
    def _rss_mb():
        """This process's current resident memory in MB, from the kernel (VmRSS, not the peak)."""
        try:
            with open('/proc/self/status') as handle:
                for line in handle:
                    if line.startswith('VmRSS:'):
                        return int(line.split()[1]) / 1024.0
        except OSError:
            pass
        return -1.0

    @staticmethod
    def _peak_rss_mb():
        """This process's peak resident memory in MB (VmHWM): the number the 512 MiB ceiling is measured against."""
        try:
            with open('/proc/self/status') as handle:
                for line in handle:
                    if line.startswith('VmHWM:'):
                        return int(line.split()[1]) / 1024.0
        except OSError:
            pass
        return -1.0

    def _memory_line(self, label):
        """One line per candidate: what the process holds, before and after the work.

        Two runs on the free tier have been OOM-killed at 512 MiB, and the record carried a number only at stage
        boundaries, so the growth between them was invisible. The line uses the same [memory] shape the server
        already parses, so it reaches the run record, and it names how many addresses' parsed sources are resident.
        """
        held = ''
        store = getattr(self, 'contract_info', None)
        if hasattr(store, 'loaded_addresses'):
            try:
                held = f", sources held {len(store.loaded_addresses())}"
            except Exception:
                held = ''
        index = getattr(self, '_candidate_index', 0)
        total = getattr(self, '_candidate_total', 0)
        where = f"candidate {index} of {total}" if total else f"candidate {index}"
        print(f"      [memory] {label} {where}: peak RSS {self._peak_rss_mb():.1f} MB "
              f"(now {self._rss_mb():.1f} MB{held})", flush=True)

    def _run_candidate(self, identities, label, budget_raised=False):
        """Run one candidate, recording what the process holds before and after it.

        The work itself is _run_candidate_impl; this wrapper exists so a run that is killed by the box still leaves
        the memory it reached in its own record.
        """
        from faultseeker.utils import agent as _agent_module
        reserve = _agent_module.run_budget_reserve()
        selected = getattr(self, '_selected_count', None)
        if reserve and selected:
            # Ranking cost scales with findings (observed ~0.7-1k tokens for one), not with
            # the run cap: holding the full 50k for a one-candidate scope starves candidates.
            reserve = min(reserve, 5000 + 1000 * int(selected))
        ledger = _agent_module.current_ledger('run')
        if ledger is not None:
            ledger.reserve_cap = reserve
        if reserve and ledger is not None and ledger.remaining() < reserve:
            # Stop starting candidates while the ranking stage's share is still there, and say so for each one.
            for identity in identities:
                self.__dict__.setdefault('_limit_stops', {})[identity] = 'ranking_reserve'
            print(f"         [budget] {ledger.remaining()} tokens left, {reserve} reserved for ranking: "
                  f"{len(identities)} candidate(s) not started", flush=True)
            return 'ranking_reserve'
        self._candidate_index = getattr(self, '_candidate_index', 0) + 1
        self._memory_line(f"before ({label})")
        try:
            return self._run_candidate_impl(identities, label, budget_raised)
        finally:
            self._release_prefetched_source()
            self._memory_line(f"after ({label})")

    @token_budget('candidate')
    def _run_candidate_impl(self, identities, label, budget_raised=False):
        """Run a candidate with bounded real attempts and isolated per-attempt state.

        Roll back incomplete attempts. A segment deadline leaves the item pending.
        A deferred attempt uses the raised budget once and records that fact.
        """
        for identity in identities:
            if identity not in self.attempted_function_memo:
                self.attempted_function_memo.append(identity)
        for identity in identities:
            getattr(self, '_limit_stops', {}).pop(identity, None)
        self._current_identities = list(identities)
        self._prefetch_candidate_source(identities)
        self.empty_verdict = self.last_assessment = None
        self.__dict__.setdefault('reduction_log', {})

        baseline = self._capture_candidate_attempt_state()
        last_detail = "candidate analysis did not complete"
        attempts_used = 0

        from faultseeker.utils import agent as _agent_module
        ledger = _agent_module.current_ledger('candidate')
        started = _agent_module.monotonic()
        wall_limit = self._candidate_seconds()
        tokens_at_start = tokens_spent()
        self._budget_raised_attempt = bool(budget_raised)
        budget_seconds = self._candidate_budget_seconds(budget_raised)
        lanes = getattr(self, '_lanes', None)
        failed_attempts = []

        def persist(ok, reason):
            record = self._candidate_record(identities, ok, reason, tokens_spent() - tokens_at_start)
            if terminal in self._LIMITS:
                record['stop_reason'] = terminal
            record.update(token_basis=ledger.basis, token_limit=ledger.limit, wall_limit_seconds=wall_limit,
                          elapsed_seconds=round(_agent_module.monotonic() - started, 3),
                          unconfirmed_reserve=ledger.reserved)
            record['failed_attempts'] = failed_attempts
            record['failed_tokens'] = sum(row['tokens'] for row in failed_attempts)
            self._carry_append(record)

        # Keep the last successful lane first. Each candidate gets a fresh
        # queue, but a provider's explicit cooldown survives candidate changes.
        counts, causes = {}, {}
        terminal = None
        # Respect an explicitly shorter candidate deadline by sizing requests to fit the attempts that will actually be
        # made: the attempt share divides by the attempt count, not by a hardcoded two, so a one-attempt candidate gets
        # the whole wall instead of half of it. All attempts share the same wall clock.
        request_seconds = min(analysis_request_seconds(), wall_limit / 2, budget_seconds)
        if lanes:
            budget_seconds = max(request_seconds,
                                 budget_seconds / (self.MAX_CANDIDATE_ATTEMPTS * len(lanes)))
        retry_at = self.__dict__.setdefault('_retry_at', {})
        queue = list(lanes or [])
        format_retries = 0 if budget_raised else self.MAX_CANDIDATE_ATTEMPTS - 1
        # A candidate that has actually spent tokens gets at most ONE further attempt. Two lanes and their in-place
        # retries used to add up to four, so a candidate that could not converge in fifteen minutes got a second full
        # run and stopped on the token budget having produced nothing. Instant provider refusals (429, no tokens) still
        # fall through to the next lane, because they cost nothing.
        real_attempts = 0
        while True:
            left = remaining_seconds()
            if self._segment_expired() or (left is not None and left <= 1):
                self.resume_at = identities[0]
                break
            wall_left = started + wall_limit - _agent_module.monotonic()
            if wall_left <= 0:
                terminal = 'candidate_time_budget'
                break
            model = getattr(self, 'txn_analyzer_model', '')
            if lanes:
                now = _agent_module.monotonic()
                end = getattr(self, 'segment_deadline', None)
                if end is not None:
                    left = min(left if left is not None else float('inf'), end - time.monotonic())
                # Never spend a long Retry-After waiting in front of a usable lane.
                while queue:
                    model = queue.pop(0)
                    delay = retry_at.get(model, 0) - now
                    if delay <= 30 and (left is None or delay + 1 < left):
                        break
                    causes.setdefault(model, "unavailable during Retry-After")
                else:
                    if left is not None and left <= 31:
                        self.resume_at = identities[0]
                    break
                if delay >= wall_left:
                    terminal = 'candidate_time_budget'
                    break
                if delay > 0:
                    _agent_module.sleep(delay)
                    queue.insert(0, model)
                    continue
                if model != self.txn_analyzer_model or model in causes:
                    self._build_agents(model)
                    self.agent._pin_analysis_model = True
            causes.pop(model, None)
            counts[model] = counts.get(model, 0) + 1
            attempts_used += 1
            self._restore_candidate_attempt_state(baseline)
            self.last_assessment = self.empty_verdict = None
            self._retrieved_sources = set()
            self._cited_sources = set()
            self._adequacy_unconfirmed = False
            before = tokens_spent()
            try:
                _agent_module.begin_transcript()
                label_scope = f"candidate({','.join(identities)[:40]})"
                attempt_limit = min(budget_seconds, started + wall_limit - _agent_module.monotonic())
                if attempt_limit <= 0:
                    terminal = 'candidate_time_budget'
                    break
                timeout = min(attempt_limit, left) if left is not None else attempt_limit
                if getattr(self, 'segment_deadline', None) is not None:
                    timeout = min(timeout, max(0, self.segment_deadline - time.monotonic()))
                with (stage_attempt("analyze", model, label_scope, attempt=counts[model],
                                    timeout_seconds=timeout) as metrics,
                      self._attempt_timer(attempt_limit), deadline(timeout), _agent_module.candidate_requests(request_seconds),
                      self._candidate_scope(label_scope)):
                    provider = getattr(getattr(getattr(self, 'agent', None), 'resolved', None), 'provider', None)
                    metrics['request_timeout_seconds'] = _agent_module._attempt_seconds(provider)
                    check_token_limits()
                    self._function_analysis_init()
                    check_token_limits()
                    if _agent_module.monotonic() - started >= wall_limit:
                        raise _agent_module.ApplicationLimit('candidate_time_budget', 'candidate_time_budget')
                    self._record_evidence_gaps()
                    if remaining_seconds() <= 0:
                        raise ProviderFailure("deadline", "candidate wall-clock budget ended")
            except _SegmentExpired:
                self.resume_at = identities[0]
                break
            except Exception as exc:  # noqa: BLE001 - model/tool failures are per-candidate
                kind = exc.kind if isinstance(exc, ProviderFailure) else getattr(exc, 'provider_kind', None)
                if kind in self._LIMITS:
                    last_detail = scrub_error(str(exc)) if isinstance(exc, _agent_module.ApplicationLimit) else kind
                elif _agent_module.monotonic() - started >= wall_limit:
                    last_detail = f'candidate_time_budget: {wall_limit}s ceiling'
                else:
                    last_detail = scrub_error(f"{type(exc).__name__}: {exc}")
                failed_attempts.append({"model": model, "attempt": counts[model], "timeout_seconds": timeout,
                                        "reason": last_detail, "tokens": tokens_spent() - before})
                if tokens_spent() - before >= 1000:      # an attempt that really ran, not a refused call
                    real_attempts += 1
                if real_attempts >= 2:
                    # The cap: a candidate gets one retry after an attempt that spent tokens, and no more.
                    terminal = terminal or 'candidate_attempt_cap'
                    break
                left = remaining_seconds()
                if self._segment_expired() or (left is not None and left <= 1):
                    self.resume_at = identities[0]
                    break
                if kind in self._LIMITS:
                    terminal = kind
                    break
                if _agent_module.monotonic() - started >= wall_limit:
                    terminal = 'candidate_time_budget'
                    break
                if isinstance(exc, CandidateIncomplete) and str(exc).startswith(('source_unavailable:', 'adequacy_unanswerable:')):
                    terminal = str(exc).split(':', 1)[0]
                    self._record_evidence_gaps()
                    break
                if kind == 'usage_limit_reached':
                    causes[model] = 'usage_limit_reached'
                    if queue:
                        continue
                    self._window_pause = True
                    break
                if lanes and kind and kind not in ('input_limit', 'call_budget', 'workers_busy', 'pacing_deadline'):
                    error = exc if isinstance(exc, ProviderFailure) else getattr(exc, 'provider_error', None)
                    status = getattr(error, 'status', None)
                    transport = kind in ('call_failed', 'deadline') and not getattr(error, 'content_failure', False)
                    if transport:
                        causes[model] = (f"HTTP {status}" if status else
                                         "timeout" if kind == "deadline" else str(error or last_detail)[:80])
                        asked = getattr(error, 'retry_after', None)
                        transient = status is None or status in (408, 409, 425, 429) or status >= 500
                        retry = transient and counts[model] < 2
                        if retry or asked:
                            retry_at[model] = _agent_module.monotonic() + max(2, asked or 0)
                        if retry:
                            # Retry brief overloads in place. After a long timeout
                            # give the next lane a chance before coming back.
                            if status in (429, 503) and (asked or 0) <= 30:
                                queue.insert(0, model)
                            else:
                                queue.append(model)
                    if queue:
                        continue
                    break
                if not isinstance(exc, (CandidateIncomplete, ModelResponseError)):
                    self.__dict__.setdefault('local_failures', set()).update(identities)
                if isinstance(exc, CandidateIncomplete) and exc.retryable and format_retries and counts[model] < 2:
                    format_retries -= 1
                    if lanes:
                        queue.insert(0, model)
                    continue
                break

            else:
                # Success: retain this attempt's state and clear earlier unresolved failures.
                for identity in identities:
                    self.unresolved_failures.pop(identity, None)
                    if identity not in self.examined_function_memo:
                        self.examined_function_memo.append(identity)
                self._provider_streak = 0
                if lanes:
                    lanes.remove(model)
                    lanes.insert(0, model)
                persist(True, '')
                self._budget_raised_attempt = False
                return None

        # Restore the original state after total failure. In particular, findings
        # produced during an unsuccessful attempt must not leak into later candidates.
        self._restore_candidate_attempt_state(baseline)

        if getattr(self, '_window_pause', False):
            # Quota exhausted: candidate stays pending (never a persisted failure),
            # run pauses with the provider reset time instead of dying on 429s.
            self._window_pause = False
            self.resume_at = identities[0]
            self.review_stop = dict(stop_reason='provider_outage', stopped_at=identities[0],
                                    remaining_candidates=0, resume_self=True)
            self._budget_raised_attempt = False
            return 'provider usage limit reached'
        left = remaining_seconds()
        if (getattr(self, 'resume_at', None) or self._segment_expired()
                or (getattr(self, 'segment_deadline', None) and left is not None and left <= 1)):
            self.resume_at = identities[0]
            self._budget_raised_attempt = False
            for identity in identities:
                if identity in getattr(self, 'retry_records', {}):
                    self.attempted_function_memo.remove(identity)
            return 'run budget reached'
        if terminal in self._LIMITS:
            self.__dict__.setdefault('_limit_stops', {}).update(dict.fromkeys(identities, terminal))
        if terminal:
            self.__dict__.setdefault('_terminal_gaps', set()).update(identities)
            if terminal == 'candidate_time_budget':
                last_detail = f'candidate_time_budget: {wall_limit}s ceiling'
            elif terminal == 'run_token_budget':
                self.review_stop = dict(stop_reason=terminal, stopped_at=identities[0], remaining_candidates=0)
        exhausted = not terminal and bool(lanes) and len(causes) == len(lanes)
        if exhausted:
            detail = ', '.join(f"{m} {why}" for m, why in causes.items())
            last_detail = scrub_error(f"Provider failure on every lane ({detail})")
        for identity in identities:
            self.failed_function_memo[identity] = (
                max(self.MAX_CANDIDATE_ATTEMPTS if exhausted or terminal else 0,
                    self.failed_function_memo.get(identity, 0) + attempts_used)
            )
            self.unresolved_failures[identity] = last_detail

        print(
            f"         ✗ Analysis of {label} failed ({last_detail}); "
            f"{attempts_used} attempt(s) used."
        )
        persist(False, last_detail)
        self._budget_raised_attempt = False
        if exhausted:
            self.__dict__.setdefault('_terminal_gaps', set()).update(identities)
            self._provider_streak = getattr(self, '_provider_streak', 0) + 1
            if self._provider_streak == 3:
                self.review_stop = dict(stop_reason='provider_outage', stopped_at=identities[0], remaining_candidates=0)
        else:
            self._provider_streak = 0
        return last_detail

    # Preserve classification of provider failures carried from earlier runs.
    _LIMITS = ('candidate_token_budget', 'candidate_time_budget', 'run_token_budget', 'ranking_reserve')
    _PROVIDER_FAILURE_MARKERS = ('Provider failure on every lane', 'ProviderFailure', 'provider returned null content', 'provider returned an empty')

    def _provider_caused(self, detail) -> bool:
        text = str(detail or '')
        return not any(k in text for k in self._LIMITS) and any(marker in text for marker in self._PROVIDER_FAILURE_MARKERS)

    def _raise_if_unresolved_failures(self):
        """Name every candidate that could not be analyzed, and let the run finish.

        A run that leaves a candidate unanalyzed is not a clean result, so the report says exactly which functions those were
        and why: coverage marks the run limited and function_results carries one record per candidate with its failure. The bar
        is no silent gaps, not zero gaps: the model's output varies, and a parser that refuses a shape costs the whole candidate.

        Transport gaps yield a partial report even if no candidate completed.
        Keep the existing fail-closed rule for wholly unusable model replies."""
        if not self.unresolved_failures:
            return
        total, failed = len(self.attempted_function_memo), list(self.unresolved_failures.items())
        # An isolated local failure can itself be reported.
        single_local = len(failed) == 1 and failed[0][0] in getattr(self, 'local_failures', set())
        if (not self.examined_function_memo and not getattr(self, 'resume_at', None)
                and not single_local and not getattr(self, '_terminal_gaps', None)):
            # Preserve the no-usable-content error after the entire review, never mid-chain.
            if getattr(self, '_lanes', None) and all(self._provider_caused(d) for _, d in failed):
                identity, detail = failed[0]
                raise AllProvidersDegraded(f"Stage 2 (Function Analysis) incomplete: {identity} ({detail})")
            head = (f"Stage 2 (Function Analysis) incomplete: {len(failed)} of {total} attempted candidate(s) failed "
                    f"and nothing was analyzed: ")
            parts, used = [], len(head)
            room = max(70, min(200, (430 - len(head)) // max(len(failed), 1) - len(failed[0][0]) - 4))
            for n, (identity, detail) in enumerate(failed):
                piece = f"{identity} ({detail[:room]})"
                if parts and used + len(piece) + 2 > 440:
                    parts.append(f"and {len(failed) - n} more")
                    break
                parts.append(piece)
                used += len(piece) + 2
            raise FunctionAnalysisIncomplete(head + "; ".join(parts))
        self.named_gaps = dict(self.unresolved_failures)
        provider_only = all(self._provider_caused(detail) for _, detail in failed)
        if provider_only:
            self.provider_skipped = dict(self.unresolved_failures)
        print(f"         ! {len(self.named_gaps)} of {total} candidate(s) could not be analyzed"
              f"{' (provider failures)' if provider_only else ''}; the report names each one with its reason.", flush=True)

    def _txn_analysis_init(self):
        self._update_current_understanding(is_init=True)
        prompt = TREE_FIRST + self.function_prompts.function_analysis_init_prompt
        initial_task_tree = '''1. Basic Function Call Info Gathering - [completed]
   1.1 Summary of appreance in the transaction - (completed)
   1.2 Summary of the relation with other addresses - (completed)
   1.3 Retrieve the source code of the function call - (completed)
'''
        prompt = prompt.format(
            task_tree = initial_task_tree,
            current_understanding = self.understanding_result,
            function_call_info_summary = json.dumps(self.function_call_info_summary)
        )
        self.task_tree = self._read_task_tree(prompt)

        logging.info(f"Function call info summary: {json.dumps(self.function_call_info_summary)}")
        logging.info(f"Current understanding: {self.understanding_result}")
        logging.info(f"Task tree: {self.task_tree}")

        for i in range(5):
            try:
                self._select_task()
                self._perform_task()
                self._update_current_understanding()
                self._update_task_tree()
                self._update_potentially_vulnerable_function()
                if i > 0:
                    check_prompt = ADEQUACY_FIRST + self.function_prompts.check_analysis_adequacy_alt
                    check_prompt += "Current understanding:" + self.understanding_result
                    result = self.organization_agent.query_text(check_prompt)
                    if self._adequacy_verdict(result):
                        break
            except ProviderFailure:
                raise                      # never swallowed: it would leave the transaction understanding silently short
            except CandidateIncomplete:
                raise                      # candidate-level failure must propagate
            except Exception:
                if self.potentially_vulnerable_functions:
                    break
    @provider_stage("analyze")
    def run(self, forensics_result, txn_seq: dict, txn_info: dict, ranking_result: RankingResult) -> dict:
        """
        Run function analysis using forensics results from Stage 1 and ranking results.

        Args:
            forensics_result: ForensicsResult object from Stage 1
            txn_seq: Transaction sequence data
            txn_info: Transaction info data
            ranking_result: RankingResult from FunctionRanker

        Returns:
            Dictionary containing function analysis results
        """
        # Initialize state
        self.task_tree = ''
        self.txn_hash = forensics_result.transaction_hash
        self.chain = getattr(forensics_result, 'chain', '')
        self.cheatsheet = []

        # Store Stage 1 outputs
        self.analysis_result = forensics_result
        self.txn_seq = txn_seq
        # proxy address -> implementation, so a candidate recorded against a proxy reads the code that runs there
        self.proxy_implementations = (txn_seq or {}).get('proxy_implementations') or {}
        self.txn_info = txn_info

        # Store ranking results
        self.repeated_patterns = ranking_result.repeated_patterns
        self.address_calls_with_created_contract_in_params = ranking_result.address_calls_with_created_contract_in_params
        self.functions_to_be_inspected = ranking_result.functions_to_be_inspected
        self.address_list = ranking_result.address_list

        if not (self.txn_seq and self.txn_info and self.analysis_result):
            return None

        if not self.txn_info.get('transaction_hash'):
            return None

        start_time = time.time()

        # Prepare trace data from forensics result
        self.tx_analysis = {
            'transaction_hash': forensics_result.transaction_hash,
            'chain': forensics_result.chain,
            'trace': forensics_result.trace,
            'address_relation': self.txn_seq['address_relation'],
            'address_calls': self.txn_seq['address_calls'],
            'created_address': self.txn_seq['created_address'],
            'repeated_patterns': forensics_result.repeated_patterns,
            'function_calls_to_expand_loc': forensics_result.function_calls_to_expand_loc,
            'address_calls_with_created_contract_in_params': forensics_result.address_calls_with_created_contract,
            'flatten_trace': forensics_result.flatten_trace,
            'function_call_loc_memo': forensics_result.function_call_loc_memo
        }

        # Prepare fund flow analysis from forensics result
        self.fundflow_analysis = {
            'balance_change': forensics_result.balance_change,
            'address_memo': forensics_result.address_memo,
            'potential_attacker': forensics_result.potential_attacker,
            'potential_victim': forensics_result.potential_victim
        }

        self.trace = [forensics_result.trace]
        self.address_relation = nx.node_link_graph(self.txn_seq['address_relation'], directed=True, edges='edges')

        print("      → Downloading contract source code...")
        # One address at a time: holding every address's parsed source at once is what OOM-killed the optimism run
        # on a 512 MiB box. The store keeps a few in memory and reads the rest back from the versioned cache.
        self.contract_info = ContractInfoStore(self.analysis_result.chain, self.address_list,
                                                downloader=ContractDownloader)

        print("      → Reviewing function calls...")
        self._review_function_calls()
        self._raise_if_unresolved_failures()

        before_ranking = tokens_spent()
        self._process_potentially_vulnerable_functions()
        if self.unresolved_failures and not self.examined_function_memo and not self.resume_at:
            self.ranked_result = []
            self.ranking_problem = 'No candidate could be analyzed.'
        elif self.resume_at:
            self.ranked_result = []
            cause = self.review_stop['stop_reason'].replace('_', ' ').capitalize() if self.review_stop else 'Run budget reached'
            self.ranking_problem = f'{cause}. Resume this run to finish analysis and ranking.'
        else:
            try:
                self._rank_potentially_vulnerable_functions()
            except PartialRanking:
                if self.ranking_coverage["entries"] or not self.ranked_result:
                    raise
                # Retain unmatched names for the explicitly unranked diagnostic report.
                # The supervisor treats partial_ranking as a stage failure.

        # Build result
        result = {
            'duration': time.time() - start_time,
            "ranked_result": self.ranked_result,
            "ranking_phase_tokens": max(0, tokens_spent() - before_ranking),
            "analysis_jobs_started": getattr(self, '_candidate_index', 0),
            'ranking_problem': self.ranking_problem,
            'ranking_coverage': getattr(self, 'ranking_coverage', None),
            'evidence_gaps': {k: list(v) for k, v in self.evidence_gaps.items()},
            'coverage': self.coverage_report(),
            'function_results': self.function_results(),
            'source_lookups': self.source_lookup_report(),
            'source_provenance': self.source_provenance_report(),
            'verdict_rejections': dict(self.verdict_rejections),
            'potentially_vulnerable_functions': self.potentially_vulnerable_functions,
            "transaction_understanding": self.understanding_result,
            'functions_to_be_inspected': self.functions_to_be_inspected,
            'resumed_from': dict(self.resumed_from) if self.resumed_from else None,
            # The order the candidates were attempted in, and who was named to go first. Ordering is a budget
            # decision: with a cap, the candidate analysed last is the one the cap cuts.
            'candidate_order': {'groups': getattr(self, '_group_order', None),
                                'first': sorted(getattr(self, 'first_candidates', set()))},
        }

        return result
