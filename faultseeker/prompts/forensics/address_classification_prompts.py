"""
Token Filter Prompts

Prompts used by TokenFilterAgent for filtering and classifying
addresses based on their role in transactions.
"""

from dataclasses import dataclass
from faultseeker.prompts.answer_first import OBJECT_FIRST


ROLE_VOCABULARY = ("flashloan", "lending", "stablecoin", "unknown", "vulnerable")


@dataclass
class AddressClassificationPrompts:
    """Prompts for token filtering and address classification"""

    identify_role_of_address: str = """You're an excellent smart contract security expert who excels at fault localization by investigating and understanding malicious transactions.
You need to help the security analyst in a fault localization training process, and your commitment is essential to the task. You have been provided with an address and its functions called in the transaction. Your task is to identify possible role of the address in the transaction (e.g., flashloan, lending, stablecoin, unknown, etc.). In addition, descide if the address potentially contains vulnerable code to be examined further.
Return the possible roles in a list, and vulnerable in the list if it is potentially vulnerable. Do not include any further explaination."""

    identify_role_of_address_batch: str = OBJECT_FIRST + (
        "You are classifying addresses involved in one blockchain transaction. Each item has an id "
        "and the functions called on the address. For every id, identify its roles and decide whether "
        "its code should be examined for vulnerabilities. Use only these role strings: "
        + ", ".join(ROLE_VOCABULARY) + ". Include vulnerable for potentially vulnerable code, "
        "and unknown when you cannot tell. Return only a JSON object mapping each id exactly once "
        'to a nonempty list of role strings, for example {"a1":["lending"],"a2":["unknown","vulnerable"]}.'
    )
