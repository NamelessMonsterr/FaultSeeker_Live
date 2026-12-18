"""Function selectors to names, and names to selectors, proven from public sources.

A verdict may name a function by its Solidity name while the candidate is keyed by its 4-byte selector, which is what the
trace carries when no source could be downloaded. Matching the two needs proof, never a guess: a name is accepted only
when a source ties that name to that selector at that address.

Sources, in order: the contract's own ABI (Etherscan V2 when a key is configured, else the Sourcify metadata file), then
the public 4byte.directory signature database, which can say which names a selector has been registered under. Every
lookup is bounded by a timeout, cached for the process, and a failure is "no proof", never a match.
"""
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, Optional, Set

log = logging.getLogger("faultseeker.signatures")

TIMEOUT = 15
_HEADERS = {"Accept": "application/json", "User-Agent": "faultseeker/1.0"}
_SIGNATURE_NAME = re.compile(r'^\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*\(')

_by_selector: Dict[str, Set[str]] = {}          # '0x1234abcd' -> function names registered for it
_abi_by_address: Dict[str, Dict[str, str]] = {}  # '<chain_id>:<address>' -> name -> selector


def _get_json(url: str):
    request = urllib.request.Request(url, headers=_HEADERS)
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.loads(response.read())


def names_for_selector(selector: str) -> Set[str]:
    """Every function name the public signature database registers for this 4-byte selector. Empty when it cannot say."""
    selector = str(selector or "").lower()
    if not re.fullmatch(r'0x[0-9a-f]{8}', selector):
        return set()
    if selector in _by_selector:
        return _by_selector[selector]
    names: Set[str] = set()
    try:
        payload = _get_json("https://www.4byte.directory/api/v1/signatures/?hex_signature=" + selector)
        for item in (payload or {}).get("results") or []:
            match = _SIGNATURE_NAME.match(str(item.get("text_signature") or ""))
            if match:
                names.add(match.group(1))
    except Exception as exc:                      # a lookup that cannot answer proves nothing; it must not fail the analysis
        log.info("signature lookup for %s failed: %s", selector, type(exc).__name__)
        return set()
    _by_selector[selector] = names
    return names


def _selectors_from_abi(abi) -> Dict[str, str]:
    from faultseeker.utils.solidity_selectors import selector_of
    out: Dict[str, str] = {}
    for entry in abi if isinstance(abi, list) else []:
        if not isinstance(entry, dict) or entry.get("type") != "function" or not entry.get("name"):
            continue
        inputs = ",".join(str(i.get("type")) for i in entry.get("inputs") or [] if isinstance(i, dict))
        out[entry["name"]] = "0x" + selector_of(f"{entry['name']}({inputs})")
    return out


def selectors_at(chain_id, address: str) -> Dict[str, str]:
    """name -> selector from the contract's ABI, or {} when no source will give it."""
    address = str(address or "").lower()
    cache_key = f"{chain_id}:{address}"
    if cache_key in _abi_by_address:
        return _abi_by_address[cache_key]
    selectors: Dict[str, str] = {}
    abi = None
    key = os.environ.get("ETHERSCAN_API_KEY", "").strip()
    if key and chain_id:
        url = ("https://api.etherscan.io/v2/api?chainid={}&module=contract&action=getabi&address={}&apikey={}"
               .format(urllib.parse.quote(str(chain_id)), urllib.parse.quote(address), urllib.parse.quote(key)))
        try:
            payload = _get_json(url)
            if isinstance(payload, dict) and payload.get("status") == "1" and isinstance(payload.get("result"), str):
                abi = json.loads(payload["result"])
        except Exception as exc:
            log.info("ABI lookup for %s failed: %s", address, type(exc).__name__)
    if abi is None and chain_id:
        for kind in ("full_match", "partial_match"):
            url = f"https://repo.sourcify.dev/contracts/{kind}/{chain_id}/{address}/metadata.json"
            try:
                payload = _get_json(url)
                abi = ((payload or {}).get("output") or {}).get("abi")
                if abi:
                    break
            except Exception:
                continue
    if abi:
        selectors = _selectors_from_abi(abi)
    _abi_by_address[cache_key] = selectors
    return selectors


def selector_for_name(chain_id, address: str, name: str) -> Optional[str]:
    """The selector a source proves for this function name at this address, or None."""
    return selectors_at(chain_id, address).get(str(name or ""))

def name_for_selector(chain_id, address: str, selector: str) -> Optional[str]:
    """The function name the contract's own ABI gives this selector, or None when it is unknown or ambiguous.

    The trace prints a raw selector whenever Foundry has no name for it, and canonicalize() can only resolve the
    selectors in its bundled table. Euler's EToken is verified and has donateToReserves(uint256,uint256) in its ABI,
    yet the exploit's own function came out as "36f022aa": the contract's ABI was never consulted.
    """
    selector = str(selector or "").lower()
    if not selector:
        return None
    if not selector.startswith("0x"):
        selector = "0x" + selector
    names = [name for name, sel in selectors_at(chain_id, address).items() if str(sel).lower() == selector]
    return names[0] if len(names) == 1 else None
