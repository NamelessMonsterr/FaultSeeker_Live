import re
import subprocess
from bs4 import BeautifulSoup
import pandas as pd
import os
import traceback
import pandas
from tqdm import tqdm
import subprocess
import logging
import json
import shutil
import threading
from collections import OrderedDict
from collections.abc import Mapping
from faultseeker.utils.solidityParser.loc_parser import get_loc_info


from faultseeker.utils.scratch import scratch_path  # noqa: E402  (path helpers, no import cycle)

LOGGGING_FILE_PATH = scratch_path('logs', 'get_source_code.log')
os.makedirs(os.path.dirname(LOGGGING_FILE_PATH), exist_ok=True)
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',filename=LOGGGING_FILE_PATH, filemode='w')


CONTRACT_SOURCES ={
    'eth': 'https://etherscan.io/contractsverified',
    'bsc': 'https://bscscan.com/contractsverified',
    'poly': 'https://polygonscan.com/contractsverified',
    'fantom': 'https://ftmscan.com/contractsverified',
    'arbi': 'https://arbiscan.io/contractsverified',
    'avax': 'https://snowtrace.io/contractsverified',
    'opt': 'https://optimistic.etherscan.io/contractsverified',
    'base': 'https://basescan.org/contractsverified'
}

def describe_source_lookup(outcome: dict) -> str:
    """One honest sentence about why a contract's source was not retrieved: what each lookup reported, the likely cause when the
    evidence supports one, and uncertainty otherwise. It never claims that adding a key would recover the source."""
    sourcify = outcome.get('sourcify', 'not tried')
    explorer = outcome.get('explorer', 'not tried')
    parts = [f"Sourcify: {sourcify}", f"Etherscan API ({'key configured' if outcome.get('explorer_key_configured') else 'no ETHERSCAN_API_KEY'}): {explorer}"]
    cause = outcome.get('cause', 'unknown')
    meaning = {
        'explorer_credentials': 'the explorer reported a missing or invalid API key; a valid key may allow the lookup, which is not guaranteed to find source',
        'explorer_rate_limited': 'the explorer reported rate limiting; the source may exist but could not be fetched this time',
        'lookup_unreachable': 'a lookup service could not be reached; this is a connectivity problem, not evidence that the contract is unverified',
        'unverified': 'neither service has verified source for this address',
        'no_files': 'neither lookup returned source files and neither said why; whether the contract is unverified is not established',
        'unknown': 'the cause could not be determined from the lookup output',
    }.get(cause, 'the cause could not be determined from the lookup output')
    return "; ".join(parts) + f". Likely cause: {meaning}."


def _scrub(text) -> str:
    """Removes the explorer API key from lookup output before it is stored, printed or reported."""
    text = str(text)
    key = os.environ.get('ETHERSCAN_API_KEY', '').strip()
    return text.replace(key, '[redacted]') if key else text


def _classify_lookup(outcome: dict) -> str:
    text = " ".join(str(outcome.get(k, '')) for k in ('sourcify', 'explorer')).lower()
    if 'could not be reached' in text or 'unreachable' in text:
        return 'lookup_unreachable'
    if re.search(r'api[ _-]?key', text):
        return 'explorer_credentials'
    if re.search(r'rate.?limit|max rate', text):
        return 'explorer_rate_limited'
    if 'no verified match' in outcome.get('sourcify', '') and re.search(r'not verified|unverified', outcome.get('explorer', '').lower()):
        return 'unverified'
    if 'no verified match' in outcome.get('sourcify', '') and outcome.get('explorer', '').startswith('returned no source files'):
        return 'no_files'        # a zero exit and no files, with nothing in the output that says why: absence is not established
    return 'unknown'


def _contract_cache_dir() -> str:
    """Where parsed sources are cached. Shared between runs on purpose; FAULTSEEKER_CONTRACT_CACHE moves it."""
    return (os.environ.get('FAULTSEEKER_CONTRACT_CACHE') or './data/cache/contracts').strip() or './data/cache/contracts'


def _write_cache(path: str, data) -> None:
    """Write a cache entry atomically: a concurrent reader sees the whole file or no file, never half of one."""
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, 'w') as handle:
        json.dump(data, handle, indent=4)
    os.replace(tmp, path)


class ContractDownloader:
    PARSE_VERSION = 3          # exact declaration spans and all overloads
    # address(lower) -> what each lookup reported for the contracts looked up in THIS process (never persisted, never contains a key).
    lookup_outcomes = {}

    def __init__(self, chain:str, address:list, output_dir:str=None, cache_dir:str=None):
        self.chain = chain.lower()
        self.address = address
        # Scratch is per run (two runs must never parse into the same folder); the parsed cache is shared and
        # written atomically, because re-downloading sources spends the explorer's rate limit.
        self.output_dir = output_dir or scratch_path('temp2')
        self.cache_dir = cache_dir or _contract_cache_dir()
        # os.makedirs(self.output_dir, exist_ok=True)
        os.makedirs(self.cache_dir, exist_ok=True)

    @staticmethod
    def _run_getcode(chain, address, output_dir):
        from faultseeker import chains
        known = chains.get(chain)
        network_args = ['--chainid', str(known['chain_id'])] if known else ['-n', chain]
        command = ['getCode', *network_args, '-a', address, '-o', output_dir]
        explorer_key = os.environ.get('ETHERSCAN_API_KEY', '').strip()
        if explorer_key:
            command += ['-k', explorer_key]
        ret = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, shell = False)
        out, err = _scrub(ret.stdout.decode('utf-8', 'ignore')), _scrub(ret.stderr.decode('utf-8', 'ignore'))
        logging.info('==========================================')
        logging.info(f'{address}[{chain}]')
        logging.info(out)
        logging.info(err)
        if err != '':
            print(f'{address}[{chain}]')
            print(err)
        logging.info('==========================================')
        return (out + ' ' + err).strip()[:2000]            # what the tool said (key scrubbed), so a zero exit is read for what it reports

    @staticmethod
    def _has_sources(output_dir):
        return any(f.endswith('.sol') for _, _, files in os.walk(output_dir) for f in files)

    @staticmethod
    def get_source_code(chain, address, output_dir):
        """Download verified source into output_dir.

        Order: Sourcify (free, keyless, fast), then the Etherscan V2 API when a key is set (the key is issued for V2;
        the legacy getCode tool speaks the retired V1 endpoints, writes no files and takes minutes per address, so it
        only runs when V2 could not answer at all). Without a key: Sourcify, then a keyless getCode attempt. A proxy is
        followed to its implementation by both the V2 lookup and Sourcify. If nothing yields source, a clear 'Contract source unavailable' line is
        printed and the call returns without raising.
        """
        from faultseeker import chains
        from faultseeker.data_collection import source_fetcher, explorer_fetcher
        os.makedirs(output_dir, exist_ok=True)
        known = chains.get(chain)
        has_key = bool(os.environ.get('ETHERSCAN_API_KEY', '').strip())
        outcome = {'chain': chain, 'explorer_key_configured': has_key}
        ContractDownloader.lookup_outcomes[address.lower()] = outcome

        def via_sourcify():
            if not known:
                outcome['sourcify'] = f"not tried (chain '{chain}' is not in the supported chain list)"
                return False
            try:
                found = source_fetcher.fetch(known['chain_id'], address, output_dir) > 0
            except source_fetcher.SourceUnavailable as exc:
                outcome['sourcify'] = f'could not be reached or answered with an error ({_scrub(exc)})'
                print(f'Sourcify lookup failed for {address}[{chain}]: {_scrub(exc)}', flush=True)
                return False
            outcome['sourcify'] = 'found' if found else 'no verified match'
            return found

        def via_getcode():
            if outcome.get('explorer_authoritative'):
                return False        # the explorer's own V2 answer already said this address has no source files
            try:
                said = ContractDownloader._run_getcode(chain, address, output_dir)
            except (subprocess.CalledProcessError, OSError) as exc:
                detail = (getattr(exc, 'stderr', b'') or b'').decode('utf-8', 'ignore').strip()[:200] if isinstance(
                    getattr(exc, 'stderr', None), bytes) else str(exc)[:200]
                detail = _scrub(detail)
                outcome['explorer'] = f"failed ({detail or type(exc).__name__})"
                print(f'getCode failed for {address}[{chain}]: {detail}', flush=True)
                return False
            found = ContractDownloader._has_sources(output_dir)
            note = " ".join(_scrub(said or '').split())[:200]
            outcome['explorer'] = 'found' if found else (f'returned no source files ({note})' if note else 'returned no source files')
            return found

        def via_explorer_v2():
            key = os.environ.get('ETHERSCAN_API_KEY', '').strip()
            if not key:
                return False
            if not known:
                outcome['explorer'] = f"not tried (chain '{chain}' is not in the supported chain list)"
                return False
            try:
                found = explorer_fetcher.fetch(known['chain_id'], address, output_dir, key) > 0
            except explorer_fetcher.ExplorerError as exc:
                detail = _scrub(exc)
                outcome['explorer'] = f"Etherscan V2: {detail}"
                print(f'Etherscan V2 lookup failed for {address}[{chain}]: {detail}', flush=True)
                return False
            except explorer_fetcher.ExplorerUnavailable as exc:
                detail = _scrub(exc)
                outcome['explorer'] = f"Etherscan V2: {detail}"
                print(f'Etherscan V2 lookup failed for {address}[{chain}]: {detail}', flush=True)
                return False
            outcome['explorer_authoritative'] = True
            outcome['explorer'] = 'found (Etherscan V2)' if found else 'Etherscan V2: returned no source files'
            return found

        order = (via_sourcify, via_explorer_v2, via_getcode) if has_key else (via_sourcify, via_getcode)
        for attempt in order:
            if attempt():
                outcome['cause'] = 'found'
                return
        outcome['cause'] = _classify_lookup(outcome)
        print(f'Contract source unavailable for {address}[{chain}]: {describe_source_lookup(outcome)} '
              f'Setting ETHERSCAN_API_KEY may widen coverage but does not guarantee the source is found.', flush=True)


    @staticmethod
    def process_log(chain, address, output_root):
        f = open(LOGGGING_FILE_PATH, 'r')
        lines = f.readlines()
        f.close()
        output = []
        temp_output = ""

        # split the log file based on projects
        for line in lines:
            if "==========================================" in line:
                if temp_output != "":
                    output.append(temp_output)
                temp_output = ""
            else:
                temp_output += line

        # find projects with implementations
        implementations = {}
        for content in output:
            if f'{address}[{chain}]' in content:
                if 'Implementation/' in content:
                    content_lines = content.split('\n')
                    project_name = content_lines[0].split(' - ')[-1]
                    for line in content_lines:
                        path = line.split(' ')[-1].strip()
                        if 'Implementation/' in line:
                            if project_name not in implementations:
                                implementations[project_name] = [path]
                            else:
                                implementations[project_name].append(path)


        # save implementation to respective project dir
        for project_name in implementations:
            # temp = project_name.split('[')
            # address_temp = temp[0].strip()
            # chain_temp = temp[1].replace(']','').strip()
            project_dir = os.path.join(output_root, 'Implementation')
            os.makedirs(project_dir, exist_ok=True)
            for path in implementations[project_name]:
                # copy the file to project dir
                try:
                    shutil.copy(path, project_dir)
                except Exception as e:
                    # traceback.print_exc()
                    pass

    @staticmethod
    def parse_contract(output_dir):
        output = {}
        for root,_, files in os.walk(output_dir):
            for file in files:
                if file.endswith('.sol'):
                    path = os.path.join(root, file)
                    with open(path, encoding='utf-8') as source:
                        content = source.read()
                    lines = content.split('\n')
                    for contract in get_loc_info(content).values():
                        definitions = contract.get('definitions', {})
                        for function, default in contract['functions'].items():
                            for loc in definitions.get(function, [default]):
                                start, end = loc['start_line'], loc['end_line']
                                if 'start_offset' in loc and 'end_offset' in loc:
                                    body = content[loc['start_offset']:loc['end_offset']]
                                else:
                                    body = '\n'.join(lines[start - 1:end])
                                output.setdefault(function, []).append({
                                    'path': os.path.join('.', os.path.relpath(path, output_dir)),
                                    'start_line': start,
                                    'end_line': end,
                                    'content': body,
                                })
        return output

    def run(self):
        output = {}
        for address in self.address:
            # The cache is versioned: a parse that predates modifiers and state variables would silently answer
            # 'source not found' for the exact guard the analysis asks about.
            path = os.path.join(self.cache_dir, f'{address.lower()}_{self.chain}_{self.PARSE_VERSION}.json')
            cached = None
            if os.path.exists(path):
                try:
                    with open(path, 'r', encoding='utf-8') as f:
                        cached = json.load(f)
                except (OSError, ValueError):
                    cached = None
                if not cached:
                    # An empty parse on disk is a failed lookup frozen into the cache: every later run reads it back as
                    # 'no source' without asking either service again, so one bad fetch silences that contract for the
                    # life of the container. Treat it as no cache at all and look again.
                    print(f'cached source for {address}[{self.chain}] is empty: looking it up again', flush=True)
                    cached = None
            if cached:
                output[address.lower()] = cached
            else:
                # Files left by an earlier address that failed mid-parse must never be read as this contract's source.
                shutil.rmtree(self.output_dir, ignore_errors=True)
                shutil.rmtree(scratch_path('Implementation'), ignore_errors=True)
                self.get_source_code(self.chain, address, self.output_dir)
                # self.process_log(self.chain, address, self.output_dir)
                data = self.parse_contract(self.output_dir)
                if data:
                    # Written under the SAME name run() reads, version included: an unversioned write never hit the
                    # versioned read, so every run re-downloaded and re-parsed every address from the network.
                    _write_cache(os.path.join(self.cache_dir, f'{address.lower()}_{self.chain}_{self.PARSE_VERSION}.json'), data)
                shutil.rmtree(self.output_dir, ignore_errors=True)
                shutil.rmtree(scratch_path('Implementation'), ignore_errors=True)
                output[address.lower()] = data
        return output

if __name__ == '__main__':
    ContractDownloader('bsc','0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c').run()


class ContractInfoStore(Mapping):
    """Parsed contract sources for a whole run, loaded one address at a time.

    Parsing every address of a chain into memory at once is what pushed optimism run ffb4801bd0f941f4 past the free
    tier's 512 MiB: collect, trace, classify and rank had finished at a peak RSS of 196.5 MB, then the source stage
    held all 40 addresses' functions as strings and the box was OOM-killed as the review began. Each address's parse
    is written to the versioned disk cache, so this mapping loads an address when it is first asked for and keeps at
    most `keep` of them. Reads never change the answer: an evicted address is read back from the cache, and an address
    whose source could not be found is remembered as empty so it is not looked up twice.
    """

    def __init__(self, chain, addresses, keep=4, cache_dir=None, output_dir=None,
                 downloader=None):
        self.chain = (chain or '').lower()
        # The downloader is injected so a caller's patched class is the one used, never a second hard reference.
        self.downloader = downloader or ContractDownloader
        self.addresses = [str(a).strip().lower() for a in (addresses or []) if str(a).strip()]
        self.keep = max(1, int(keep))
        self.cache_dir = cache_dir or _contract_cache_dir()
        self.output_dir = output_dir or scratch_path('temp2')
        self._known = set(self.addresses)
        self._loaded = OrderedDict()
        self._empty = set()
        self._lock = threading.Lock()

    def _cache_path(self, address):
        return os.path.join(self.cache_dir, f'{address}_{self.chain}_{ContractDownloader.PARSE_VERSION}.json')

    @staticmethod
    def _read(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _load(self, address):
        """One address: from the cache when it is there, otherwise a download that writes the cache."""
        path = self._cache_path(address)
        data = self._read(path)
        if data:
            return data
        if data is not None:
            # An empty parse on disk is a failed lookup frozen into the cache. Returning it here is what kept a
            # contract source-less for the life of the container: the downloader below never ran, no lookup was
            # recorded, and every later run read the same empty entry back. Treat it as no cache and look again.
            print(f'cached source for {address}[{self.chain}] is empty: looking it up again', flush=True)
        result = self.downloader(self.chain, [address], output_dir=self.output_dir, cache_dir=self.cache_dir).run()
        data = self._read(path)
        if data is None:
            # A downloader that only returns its parse (a caller's stand-in, or a run without a writable cache) still
            # answers: the cache is the fast path, never the only path.
            data = (result or {}).get(address) or {}
        return data

    def __getitem__(self, address):
        key = str(address).strip().lower()
        with self._lock:
            if key in self._loaded:
                self._loaded.move_to_end(key)
                return self._loaded[key]
            if key not in self._known:
                return {}                      # an address the run never queued: the caller does its own single lookup
            if key in self._empty:
                return {}
            data = self._load(key)
            if not data:
                self._empty.add(key)           # no source found: never look this address up twice
                return {}
            self._loaded[key] = data
            while len(self._loaded) > self.keep:
                self._loaded.popitem(last=False)
            return data

    def __contains__(self, address):
        key = str(address).strip().lower()
        return key in self._known or key in self._loaded

    def __iter__(self):
        return iter(self.addresses)

    def __len__(self):
        return len(self.addresses)

    def loaded_addresses(self):
        """The addresses currently held in memory, oldest first. Bounded by `keep`."""
        with self._lock:
            return list(self._loaded)