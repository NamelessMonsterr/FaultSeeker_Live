"""Verified contract source from Sourcify: free, no API key, no explorer page.

Writes every source file under `output_dir` (the layout ContractDownloader.parse_contract walks) and, for proxies,
the implementation's files too. Only the standard library is used. Returns the number of .sol files written.
"""
import json
import os
import time
import urllib.error
import urllib.request
from typing import Optional

TIMEOUT = 30
# A rate limit or a server error is the service asking us to come back, not an answer about the contract. Retrying a
# couple of times keeps one refusal from freezing "no source" for that address for the rest of the run.
RETRY_STATUS = (429, 500, 502, 503, 504)
ATTEMPTS = 3
BACKOFF = (1.0, 3.0)


class SourceUnavailable(Exception):
    pass


def _get(url: str):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "faultseeker/1.0"})
    for attempt in range(ATTEMPTS):
        last = attempt + 1 == ATTEMPTS
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            if exc.code in RETRY_STATUS and not last:
                time.sleep(BACKOFF[min(attempt, len(BACKOFF) - 1)])
                continue
            raise SourceUnavailable(f"Sourcify answered HTTP {exc.code}")
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            if not last:
                time.sleep(BACKOFF[min(attempt, len(BACKOFF) - 1)])
                continue
            raise SourceUnavailable(f"Sourcify could not be reached ({type(getattr(exc, 'reason', exc)).__name__})")


def _safe_join(root: str, rel: str) -> Optional[str]:
    rel = rel.replace("\\", "/").lstrip("/")
    path = os.path.normpath(os.path.join(root, rel))
    return path if path == root or path.startswith(root + os.sep) else None


def _write(sources: dict, root: str) -> int:
    count = 0
    for rel, item in (sources or {}).items():
        content = item.get("content") if isinstance(item, dict) else item
        target = _safe_join(root, rel)
        if target is None or not isinstance(content, str):
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(content)
        count += rel.endswith(".sol")
    return count



def _etherscan_sources(chain_id: int, address: str):
    """(sources, implementation) from Etherscan's verified-source endpoint, or (None, None).

    Sourcify does not carry every verified contract. Euler's EToken is verified on Etherscan with 26 functions in its
    ABI and has no Sourcify match, so every function in the Euler exploit came out as a bare selector:
    donateToReserves(uint256,uint256) was analysed as "36f022aa". The explorer's reply carries the same file map the
    Sourcify one does, either as a standard-json input or as a single Solidity blob.
    """
    key = os.environ.get("ETHERSCAN_API_KEY", "").strip()
    base = os.environ.get("FAULTSEEKER_ETHERSCAN_URL", "https://api.etherscan.io/v2/api").rstrip("/")
    url = (f"{base}?chainid={int(chain_id)}&module=contract&action=getsourcecode"
           f"&address={address}&apikey={key}")
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "faultseeker/1.0"})
    payload = None
    for attempt in range(ATTEMPTS):
        last = attempt + 1 == ATTEMPTS
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                payload = json.loads(resp.read())
            break
        except urllib.error.HTTPError as exc:
            if exc.code in RETRY_STATUS and not last:
                time.sleep(BACKOFF[min(attempt, len(BACKOFF) - 1)])
                continue
            raise SourceUnavailable(f"Etherscan answered HTTP {exc.code}")
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            if not last:
                time.sleep(BACKOFF[min(attempt, len(BACKOFF) - 1)])
                continue
            raise SourceUnavailable(f"Etherscan could not be reached ({type(getattr(exc, 'reason', exc)).__name__})")
    if isinstance(payload, dict) and str(payload.get("message", "")).strip().upper() == "NOTOK":
        # An error reply is not "no verified source": an invalid key, a rate limit or an unsupported chain all come
        # back this way, and reporting them as a missing match would claim the contract is unverified.
        detail = payload.get("result")
        detail = " ".join(str(detail).split())[:160] if isinstance(detail, str) and detail.strip() else "no reason given"
        raise SourceUnavailable(f"Etherscan rejected the lookup ({detail})")
    rows = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        return None, None
    row = rows[0]
    implementation = str(row.get("Implementation") or "").strip() or None
    raw = row.get("SourceCode") or ""
    if not raw.strip():
        return None, implementation
    if raw.strip().startswith("{{"):
        try:
            parsed = json.loads(raw.strip()[1:-1])
            sources = (parsed.get("sources") or {}) if isinstance(parsed, dict) else {}
            if sources:
                return {name: {"content": (item or {}).get("content", "")} for name, item in sources.items()}, implementation
        except ValueError:
            return None, implementation
    name = str(row.get("ContractName") or "Contract").strip() or "Contract"
    return {f"{name}.sol": {"content": raw}}, implementation


def fetch(chain_id: int, address: str, output_dir: str, _depth: int = 0) -> int:
    base = os.environ.get("FAULTSEEKER_SOURCIFY_URL", "https://sourcify.dev/server").rstrip("/")
    data = _get(f"{base}/v2/contract/{chain_id}/{address}?fields=sources,proxyResolution")
    if not data or not data.get("sources"):
        # Sourcify has no match: ask the explorer before giving up, or every function in this contract stays a selector.
        sources, implementation = _etherscan_sources(chain_id, address)
        if sources:
            root = os.path.abspath(output_dir)
            count = _write(sources, os.path.join(root, address.lower()) if _depth else root)
            if _depth == 0 and implementation:
                try:
                    count += fetch(chain_id, implementation, os.path.join(root, "Implementation"), 1)
                except SourceUnavailable:
                    pass
            if count:
                return count
    # Sourcify v2 answers a perfect match without a `match` field (it is null on some replies) while still returning
    # `sources`. The files are the evidence, so they are written whenever they are present; a reply with no sources
    # is the one that means "no verified match".
    if not data or not data.get("sources"):
        return 0
    root = os.path.abspath(output_dir)
    count = _write(data["sources"], os.path.join(root, address.lower()) if _depth else root)
    proxy = data.get("proxyResolution") or {}
    if _depth == 0 and proxy.get("isProxy"):
        for impl in (proxy.get("implementations") or [])[:3]:
            impl_address = impl.get("address") if isinstance(impl, dict) else None
            if impl_address:
                try:
                    count += fetch(chain_id, impl_address, os.path.join(root, "Implementation"), 1)
                except SourceUnavailable:
                    pass
    return count
