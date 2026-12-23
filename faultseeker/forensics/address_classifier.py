import json
from copy import deepcopy
from faultseeker.prompts.answer_first import OBJECT_FIRST
from faultseeker.data_collection.txn_sequencer import TransactionSequencer
from faultseeker.data_collection.txn_info_collector import TransactionInfoCollector
from faultseeker.forensics.classify_lanes import ResizeRoles, classification_lanes, classify_call
from faultseeker.forensics.contracts import ForensicsModelError, is_flagged
from faultseeker.utils.agent import STRUCTURED_FLOOR, ModelResponseError, ProviderFailure, item_coverage, provider_stage
from faultseeker.forensics.trace_analyzer import TraceAnalyzer
from faultseeker.forensics.fund_flow_analyzer import FundFlowAnalyzer
from faultseeker.prompts.forensics.address_classification_prompts import AddressClassificationPrompts, ROLE_VOCABULARY
from faultseeker.utils.utils import build_agent, get_common_address_lower


class IncompleteRoles(ForensicsModelError):
    """Direct, single-agent callers can repair missing IDs after a failed attempt."""

    def __init__(self, covered):
        super().__init__("address role classification", "missing or empty roles for requested IDs")
        self.covered = covered


class AddressClassifier:

    def __init__(self,
                 model='gpt-4o-mini'):
        self.model = model
        self.txn_sequencer = TransactionSequencer()
        self.txn_info_collector = TransactionInfoCollector()
        self.fundflow_analyzer = FundFlowAnalyzer(model=model)
        self.agent = build_agent('', model)
        self.agent._usage_label = 'stage1:address roles'
        self.prompts = AddressClassificationPrompts()
        self.address_inspected = {}
        self.same_funciton_calls = {}
        self.potential_attacker = []
        self.potential_victim = []

    def _update_potential_attacker_victim(self):
        for addr in self.fundflow_analysis_result['potential_attacker']:
            if addr not in self.txn_seq['created_address']:
                self.potential_attacker.append(addr)
        self.potential_victim = deepcopy(self.fundflow_analysis_result['potential_victim'])
    
    def _filter_address_based_on_victim_attacker(self):
        self.address_to_be_inspected = {}
        self._update_potential_attacker_victim()
        address_to_be_filteted = deepcopy(self.potential_attacker)
        if len(self.potential_victim) > 3:
            address_to_be_filteted.extend(self.potential_victim)
        address_to_be_filteted.extend(self.txn_seq['created_address'])
        for addr in self.tx_analysis['address_calls']:
            if addr.lower() not in address_to_be_filteted:
                if addr in self.tx_analysis['address_calls']:
                    self.address_to_be_inspected[addr]= {'function_calls': self.tx_analysis['address_calls'][addr]}         
                    if addr in self.fundflow_analysis_result['address_memo']:           
                        self.address_to_be_inspected[addr]['label'] = self.fundflow_analysis_result['address_memo'][addr]['label']
                    else:
                        self.address_to_be_inspected[addr]['label'] = ''
    
    def _find_address_with_same_function_calls(self):
        memo = {}
        for addr in self.address_to_be_inspected:
            key = str(self.address_to_be_inspected[addr])
            if key not in memo:
                memo[key] = []
            memo[key].append(addr)
        for key in memo:
            if len(memo[key]) > 3:
                if key not in self.same_funciton_calls:
                    self.same_funciton_calls[key] = []
                self.same_funciton_calls[key].extend(memo[key])
                for addr in memo[key]:
                    if addr in self.address_to_be_inspected:
                        del self.address_to_be_inspected[addr]
    
    # Addresses classified per model call. One call per address cost ~35 calls and ~19K tokens on an
    # address-heavy candidate; batching sends the same evidence once per batch instead.
    ROLE_BATCH_SIZE = 4

    def _role_summary(self, addr):
        """The evidence for one address: its function calls by name, plus the label the fund-flow pass had."""
        summary = dict(self.address_to_be_inspected[addr])
        summary['function_calls'] = list(self.address_to_be_inspected[addr]['function_calls'].keys())
        summary['address'] = addr
        return summary

    def _ask_roles_batch(self, batch):
        """The retry changes only the instruction. Keep the IDs and evidence identical."""
        payload = [dict(self._role_summary(addr), id=f"a{i}") for i, addr in enumerate(batch, 1)]
        evidence = '\nThe addresses are as follows:' + json.dumps(payload)
        prompt = self.prompts.identify_role_of_address_batch + evidence
        terse = OBJECT_FIRST + ("Reply with only the JSON object, no other words. Map every id exactly once to a "
                 "nonempty array using only " + ", ".join(ROLE_VOCABULARY)
                 + ". Include vulnerable for suspect code and unknown if unsure." + evidence)
        cap = max(STRUCTURED_FLOOR, 192 * len(batch))
        try:
            return classify_call(self.agent, "address_roles", prompt, cap,
                                 lambda agent, text: self._roles_reply(agent, batch, text),
                                 batch_size=len(batch), retry_prompt=terse)
        except ResizeRoles:
            mid = len(batch) // 2
            return {**self._ask_roles_batch(batch[:mid]), **self._ask_roles_batch(batch[mid:])}
        except IncompleteRoles as exc:
            # Only a standalone caller without a lane pool propagates this
            # exception. Preserve valid IDs for its missing-address pass.
            return exc.covered

    @staticmethod
    def _roles_reply(agent, batch, prompt):
        ids = {f"a{i + 1}": addr for i, addr in enumerate(batch)}
        try:
            reply = agent.query_json(prompt, expect=dict)
        except ProviderFailure:
            raise
        except ModelResponseError as exc:      # an unusable reply is a typed failure, never a clean classification
            raise ForensicsModelError("address role classification", str(exc)[:160]) from None
        if not isinstance(reply, dict) or not reply or reply.keys() - ids.keys():
            raise ForensicsModelError("address role classification", "unexpected role IDs")
        covered = {}
        for key, value in reply.items():
            if not isinstance(value, list) or any(
                    not isinstance(role, str) or role.strip().casefold() not in ROLE_VOCABULARY for role in value):
                raise ForensicsModelError("address role classification", "expected known role strings")
            if value:
                covered[ids[key]] = [role.strip() for role in value]
        coverage = item_coverage(batch, covered)
        if coverage["entries"] != coverage["candidates"]:
            raise IncompleteRoles(covered)
        return covered

    def _identify_role_of_address(self):
        self._find_address_with_same_function_calls()
        common_address = get_common_address_lower(self.txn_seq['chain'])
        pending = []
        for addr in list(self.address_to_be_inspected):
            if addr in common_address:
                self.address_inspected[addr] = self.address_to_be_inspected[addr]
                self.address_inspected[addr]['role'] = ['common_address']
                continue
            pending.append(addr)

        def apply_roles(addresses, roles_by_address):
            """Record what one reply said. Applied per reply, so a later failure never discards earlier answers."""
            for addr in addresses:
                addr_result = roles_by_address.get(addr, [])
                if addr_result:
                    if not is_flagged(addr_result):
                        self.address_inspected[addr] = self._role_summary(addr)
                        self.address_inspected[addr]['role'] = addr_result
                    self.address_to_be_inspected[addr]['role'] = addr_result

        size = max(1, int(self.ROLE_BATCH_SIZE))
        answered = set()
        for index in range(0, len(pending), size):
            batch = pending[index:index + size]
            with self.agent.params_override(_label=f'stage1:address roles x{len(batch)}'):
                roles = self._ask_roles_batch(batch)
            apply_roles(batch, roles)
            answered.update(roles)
        missing = [addr for addr in pending if addr not in answered]
        for index in range(0, len(missing), size):
            batch = missing[index:index + size]
            with self.agent.params_override(_label=f'stage1:address roles retry x{len(batch)}'):
                roles = self._ask_roles_batch(batch)
            apply_roles(batch, roles)

        for addr in list(self.address_inspected):
            if addr in self.address_to_be_inspected:
                del self.address_to_be_inspected[addr]

    @provider_stage("classify")
    def run(self, txn_hash: str, chain: str) -> dict:
        """
        Classify addresses involved in the transaction.

        Args:
            txn_hash: Transaction hash
            chain: Chain identifier (eth, bsc, poly, etc.)

        Returns:
            Dictionary containing address classification results
        """
        # Initialize state
        self.address_inspected = {}
        self.same_funciton_calls = {}
        self.potential_attacker = []
        self.potential_victim = []
        self.txn_hash = txn_hash

        # Collect data using refactored methods
        self.txn_seq = self.txn_sequencer.run(txn_hash, chain)
        self.txn_info = self.txn_info_collector.run(txn_hash, chain)

        if not (self.txn_seq and self.txn_info):
            return None

        if not self.txn_info.get('transaction_hash'):
            return None

        # Analyze trace and fund flow
        self.tx_analysis = TraceAnalyzer(self.txn_seq, self.txn_info, self.model).run()
        with classification_lanes(self.model):
            self.fundflow_analysis_result = self.fundflow_analyzer.run(self.txn_info)

            if not self.fundflow_analysis_result:
                return None

            # Classify addresses
            self._filter_address_based_on_victim_attacker()
            self._identify_role_of_address()

        # Build result
        result = {
            'chain': self.txn_seq['chain'],
            'txn_hash': self.txn_hash,
            'potential_victim': self.potential_victim,
            'potential_attacker': self.potential_attacker,
            'inspected_address': self.address_inspected,
            'address_to_be_inspected': self.address_to_be_inspected,
            'same_function_calls': self.same_funciton_calls,
            'repeated_patterns': self.tx_analysis['repeated_patterns'],
            'function_calls_to_expand_loc': self.tx_analysis['function_calls_to_expand_loc'],
            'address_calls_with_created_contract_in_params': self.tx_analysis['address_calls_with_created_contract_in_params'],
            'balance_change': self.fundflow_analysis_result.get('balance_change', {}),
            'address_memo': self.fundflow_analysis_result.get('address_memo', {})
        }

        return result
