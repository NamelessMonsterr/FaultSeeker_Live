"""Verified contract source from the Etherscan V2 API: one key covers every supported chain.

The legacy `getCode` tool speaks the retired V1 endpoints: with a V2 key it prints a success line and writes no
files, which is why ETH, BSC and Polygon reported source-missing for contracts both explorers hold. This module
talks to V2 directly, writes every source file under `output_dir` in the layout ContractDownloader.parse_contract
walks, follows a proxy to its implementation (`Implementation/<address>/`), and uses only the standard library.
Returns the number of .sol files written.
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

TIMEOUT = 30
# See source_fetcher: a rate limit or a server error is not an answer about the contract, so it is retried briefly
# instead of being frozen into "no source" for the address.
RETRY_STATUS = (429, 500, 502, 503, 504)
ATTEMPTS = 3
BACKOFF = (1.0, 3.0)
DEFAULT_URL = "https://api.etherscan.io/v2/api"


class ExplorerUnavailable(Exception):
    """The explorer could not be reached, or answered with something that is not a contract-source answer."""


class ExplorerError(Exception):
    """The explorer answered about this contract with an error (missing key, rate limit, unsupported chain)."""


def _base() -> str:
    return os.environ.get("FAULTSEEKER_ETHERSCAN_V2_URL", DEFAULT_URL).rstrip("/")


def _get(params: dict):
    url = _base() + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "faultseeker/1.0"})
    for attempt in range(ATTEMPTS):
        last = attempt + 1 == ATTEMPTS
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            if exc.code in RETRY_STATUS and not last:
                time.sleep(BACKOFF[min(attempt, len(BACKOFF) - 1)])
                continue
            raise ExplorerUnavailable(f"Etherscan V2 answered HTTP {exc.code}")
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            if not last:
                time.sleep(BACKOFF[min(attempt, len(BACKOFF) - 1)])
                continue
            raise ExplorerUnavailable(f"Etherscan V2 could not be reached ({type(getattr(exc, 'reason', exc)).__name__})")


def _safe_join(root: str, rel: str) -> Optional[str]:
    rel = rel.replace("\\", "/").lstrip("/")
    path = os.path.normpath(os.path.join(root, rel))
    return path if path == root or path.startswith(root + os.sep) else None


def _write(sources: dict, root: str) -> int:
    count = 0
    for rel, item in (sources or {}).items():
        content = item.get("content") if isinstance(item, dict) else item
        target = _safe_join(root, rel)
        if target is None or not isinstance(content, str) or not content.strip():
            continue
        os.makedirs(os.path.dirname(target) or root, exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(content)
        count += rel.endswith(".sol")
    return count


def _sources_of(source_code: str, contract_name: str, address: str) -> dict:
    """The source files in one getsourcecode reply: a standard-JSON input (single or double braces) or one flat file."""
    text = (source_code or "").strip()
    if not text:
        return {}
    if text.startswith("{{") and text.endswith("}}"):
        text = text[2:-2]              # Etherscan wraps the standard-JSON input in a second pair of braces
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("sources"), dict):
            return parsed["sources"]
    return {f"{contract_name or address}.sol": {"content": source_code}}


def _reply(data, address: str) -> dict:
    """The one result object of a getsourcecode reply, or ExplorerError with the explorer's own words."""
    if not isinstance(data, dict):
        raise ExplorerUnavailable("Etherscan V2 returned a non-JSON body")
    status = str(data.get("status", ""))
    message = str(data.get("message", "")).strip()
    result = data.get("result")
    if status != "1":
        detail = result if isinstance(result, str) else message
        raise ExplorerError(f"{message or 'NOTOK'}: {detail}"[:200])
    if not isinstance(result, list) or not result or not isinstance(result[0], dict):
        raise ExplorerUnavailable("Etherscan V2 returned no result object")
    return result[0]


def fetch(chain_id: int, address: str, output_dir: str, api_key: str, _depth: int = 0) -> int:
    """Download verified source into output_dir. Raises ExplorerError/ExplorerUnavailable; 0 means no source files."""
    if not api_key:
        raise ExplorerError("no ETHERSCAN_API_KEY is configured")
    data = _get({"chainid": str(chain_id), "module": "contract", "action": "getsourcecode",
                 "address": address, "apikey": api_key})
    item = _reply(data, address)
    root = os.path.abspath(output_dir)
    contract_name = str(item.get("ContractName") or "").strip()
    count = _write(_sources_of(str(item.get("SourceCode") or ""), contract_name, address),
                   os.path.join(root, address.lower()) if _depth else root)

    implementation = str(item.get("Implementation") or "").strip()
    is_proxy = str(item.get("Proxy") or "").strip() == "1" or bool(implementation)
    if _depth == 0 and is_proxy and implementation.lower() != address.lower():
        try:
            count += fetch(chain_id, implementation, os.path.join(root, "Implementation"), api_key, 1)
        except (ExplorerError, ExplorerUnavailable):
            pass                                  # the proxy's own source, when there was any, is still written
    return count
