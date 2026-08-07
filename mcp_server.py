#!/usr/bin/env python3
"""
webSlinger MCP server - exposes recorded webSlinger automations as MCP tools.

Standard stdio MCP server (JSON-RPC over stdin/stdout) spawned by an MCP client
(AgentAPy, Claude Code via `claude mcp add`, Claude Desktop). It composes the
existing taskSpinner launch path (Chrome launch URL into automation.html) with
the file-based result path (the extension writes output/report/status files into
a run directory through its own taskSpinner native-messaging process).

This is a SEPARATE process and entry point from the native messaging host.
It imports TaskSpinner for Chrome launch, profile registry, schedule handlers,
and file locking; it never runs inside the native messaging loop.

Run contract: documentation/webSlinger_MCP_Run_Contract.txt
Design plan:  documentation/webSlinger_MCP_Server_Plan.md

Error handling (per Error Handling Philosophy.txt):
- Coding bugs and contract violations raise immediately with diagnostic context.
  The MCP SDK request handler is the single sanctioned catch-all: it converts
  the exception into a JSON-RPC tool error carrying the full message.
- Expected operational failures (Chrome missing, profile unregistered, server
  unreachable, quota exhausted) and site-specific failures (selector drift,
  script errors) return {'success': False, 'status': <enum>, ...} for the agent
  to check. The only try/except blocks in this file convert exactly those
  expected failures into status returns; none of them are broad catch-alls.
"""

VERSION = "1.0.0"

import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytz
from mcp.server.fastmcp import Context, FastMCP

# Ensure the sibling taskSpinner.py is importable when launched by the bundled
# webSlinger Python, whose python312._pth puts the interpreter in isolated mode
# (sys.flags.isolated == 1). Isolated mode does NOT add the script's own
# directory to sys.path and ignores PYTHONPATH entirely, so without this the
# installed mcp_server.bat dies at import and the MCP client reports reconnect
# error -32000. Same guard as keyCocoon/keybunker_helper.py.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from taskSpinner import TaskSpinner

# Server endpoints per environment - same values as the extension's
# endpoints.json. The mcp_config.json 'environment' field selects one.
SERVER_ENDPOINTS = {
    'dev': 'https://bsacsckfhx.us-west-2.awsapprunner.com',
    'prod': 'https://8k8fisgsj9.us-west-2.awsapprunner.com',
}

# Placeholder passed to find_extension_profile when no extension_id is
# configured. It can never match a real extension directory or preferences
# entry, so only the by-name fallback scan (pass 3) can succeed.
EXTENSION_ID_UNKNOWN = 'webslinger-extension-id-unknown'

# Conservative charsets - tool inputs never become filesystem paths directly,
# but they are matched against server listings and echoed into launch URLs.
SCRIPT_NAME_PATTERN = re.compile(r'^[A-Za-z0-9 ._-]+$')
RUN_ID_PATTERN = re.compile(r'^[A-Za-z0-9_-]+$')
SCHEDULE_FILENAME_PATTERN = re.compile(r'^[A-Za-z0-9._-]+$')
TIME_OF_DAY_PATTERN = re.compile(r'^\d{2}:\d{2}$')

DEFAULT_TIMEOUT_SECONDS = 600
MAX_TIMEOUT_SECONDS = 3600
POLL_INTERVAL_SECONDS = 1.0
PROGRESS_INTERVAL_SECONDS = 5.0
DEFAULT_MAX_RUN_HISTORY = 50
HTTP_TIMEOUT_SECONDS = 30

# A run that's still in this process's _held_locks this long without a
# terminal status.json is presumed dead (hung automation, a crashed browser,
# a rate-limited site) rather than genuinely still in progress - real runs
# finish in well under a minute. Without this, one hung run blocks every
# later run_script/start_run call for its Chrome profile until someone
# notices and calls cancel_run by hand.
STALE_RUN_TIMEOUT_SECONDS = 600

SCHEDULE_TYPES = ('once', 'daily', 'weekly', 'monthly', 'hourly', 'interval')

# Extension error codes that classify as environment failures (fixable setup /
# account state) rather than site-specific failures. Telemetry only.
ENVIRONMENT_ERROR_CODES = {
    'NO_API_KEY', 'INPUT_FILE_READ_FAILED', 'AUTOMATION_PERMISSIONS_REQUIRED',
    'EXECUTION_LIMIT', 'SCRIPT_NOT_FOUND', 'INVALID_KEY', 'SERVER_ERROR',
    'NETWORK_ERROR', 'NO_SUBSCRIPTION', 'ACCOUNT_SUSPENDED',
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class WebSlingerMcpServer:
    """State and helpers behind the MCP tools. One instance per server process."""

    def __init__(self):
        self.spinner = TaskSpinner()
        self.base_dir = self.spinner.base_dir
        self.runs_dir = self.spinner.output_data_dir / 'mcpRuns'
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.logger = self.spinner.logger

        self.config = self._load_config()

        # Defaults to prod: the overwhelming majority of installs are end users
        # running the shipped installer against a production account. A dev
        # machine states 'dev' explicitly.
        environment = self.config.get('environment', 'prod')
        if environment not in SERVER_ENDPOINTS:
            raise ValueError(
                f"mcp_config.json has invalid environment '{environment}'. "
                f"Allowed: {', '.join(SERVER_ENDPOINTS)}."
            )
        self.environment = environment
        self.server_endpoint = SERVER_ENDPOINTS[environment]

        self.api_key = self.config.get('api_key') or None
        self._api_key_hash = None

        max_history = self.config.get('max_run_history', DEFAULT_MAX_RUN_HISTORY)
        if not isinstance(max_history, int) or max_history < 1:
            raise ValueError(
                f"mcp_config.json max_run_history must be a positive integer, got {max_history!r}."
            )
        self.max_run_history = max_history
        self.prune_runs_enabled = self.config.get('prune_runs', True)

        # run_id -> (profile_name, lock file handle) for locks held by this process
        self._held_locks = {}

        if self.prune_runs_enabled:
            self._prune_old_runs()

        self.logger.info(
            f"webSlinger MCP server v{VERSION} started "
            f"(environment={self.environment}, configured={'yes' if self.api_key else 'no'}, "
            f"runs_dir={self.runs_dir})"
        )

    # ------------------------------------------------------------------
    # Configuration and identity
    # ------------------------------------------------------------------

    def _load_config(self) -> dict:
        """Load mcp_config.json (optional) with WEBSLINGER_API_KEY env override.
        A malformed config file raises loudly - it means the user edited it badly
        and every tool call would misbehave."""
        config_path = self.base_dir / 'mcp_config.json'
        config = {}
        if config_path.exists():
            with open(config_path, 'r', encoding='utf-8') as f:
                config = json.load(f)
            if not isinstance(config, dict):
                raise ValueError(
                    f"{config_path} must contain a JSON object, got {type(config).__name__}."
                )
        env_key = os.environ.get('WEBSLINGER_API_KEY')
        if env_key:
            config['api_key'] = env_key
        return config

    @property
    def api_key_hash(self) -> str:
        """SHA-256 hex of the API key - same derivation as background.js hashApiKey().
        Selects the Chrome profile from profileRegistry.json and scopes schedule dirs."""
        if not self.api_key:
            raise RuntimeError(
                'api_key_hash requested with no API key configured. '
                'Callers must check _not_configured() first - this indicates a bug in a tool handler.'
            )
        if self._api_key_hash is None:
            self._api_key_hash = hashlib.sha256(self.api_key.encode('utf-8')).hexdigest()
        return self._api_key_hash

    def _not_configured(self):
        """Return the not_configured status dict if no API key is set, else None.
        An unconfigured server is an expected operational state on first run."""
        if self.api_key:
            return None
        return {
            'success': False,
            'status': 'not_configured',
            'error': 'No webSlinger API key configured for the MCP server.',
            'remediation': (
                f"Create {self.base_dir / 'mcp_config.json'} containing "
                '{"api_key": "<your webSlinger API key>"} '
                'or set the WEBSLINGER_API_KEY environment variable. The API key is the same '
                'credential pasted into the webSlinger extension (shown on the webslinger.ai account page). '
                'See taskSpinner/README.md and mcp_config.example.json for all fields.'
            ),
        }

    def _check_execution_allowed(self):
        """Pre-flight tier/limit check so a Scraper-tier or over-limit caller
        fails fast with the server's message instead of launching Chrome to die.
        Returns None when allowed, else a status dict.

        This is a UX fast-fail, NOT the enforcement point: the extension calls
        /api/check-execution itself before every run and fails CLOSED. So a
        server_unreachable / server_error result here proceeds to launch (the
        extension's own gate will block if the outage is real), while explicit
        auth failures and allowed=false are returned as loud statuses."""
        result = self._http_get_json('/api/check-execution')
        if not result['success']:
            if result['status'] in ('server_unreachable', 'server_error'):
                self.logger.warning(
                    f"Execution pre-check unavailable ({result['status']}); "
                    "proceeding - the extension's fail-closed gate still enforces."
                )
                return None
            return result  # invalid_key / no_subscription / account_suspended
        data = result['data']
        if not data.get('allowed'):
            return {
                'success': False,
                'status': 'not_allowed',
                'error': data.get('error') or 'Execution not allowed on the current plan.',
                'environment': self.environment,
            }
        return None

    # ------------------------------------------------------------------
    # HTTP client for the Flask server (script listing / metadata only)
    # ------------------------------------------------------------------

    def _http_get_json(self, path: str):
        """GET a JSON endpoint with the configured API key.
        Returns {'success': True, 'data': ...} or an expected-failure status dict.
        The narrow except clauses convert exactly the expected operational
        failures (auth rejection, server unreachable) into status returns."""
        url = self.server_endpoint + path
        request = urllib.request.Request(url, headers={
            'Authorization': f'Bearer {self.api_key}',
            'Content-Type': 'application/json',
        })
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
                body = response.read().decode('utf-8')
        except urllib.error.HTTPError as e:
            # Expected: auth/subscription/server-side rejection
            body_excerpt = e.read().decode('utf-8', errors='replace')[:500]
            lowered = body_excerpt.lower()
            if e.code in (401, 403):
                if 'no active subscription' in lowered:
                    status = 'no_subscription'
                elif 'suspended' in lowered:
                    status = 'account_suspended'
                else:
                    status = 'invalid_key'
                return {
                    'success': False,
                    'status': status,
                    'error': f'Server rejected the API key at {url} (HTTP {e.code}).',
                    'http_status': e.code,
                    'body_excerpt': body_excerpt,
                }
            return {
                'success': False,
                'status': 'server_error',
                'error': f'Server error at {url} (HTTP {e.code}).',
                'http_status': e.code,
                'body_excerpt': body_excerpt,
            }
        except urllib.error.URLError as e:
            # Expected: server unreachable / DNS / TLS failure
            return {
                'success': False,
                'status': 'server_unreachable',
                'error': f'Could not reach webSlinger server at {url}: {e.reason}',
                'endpoint': self.server_endpoint,
                'environment': self.environment,
            }
        # Malformed JSON from our own server is a contract violation - raise loudly.
        return {'success': True, 'data': json.loads(body)}

    def _fetch_scripts(self, script_source: str):
        """Fetch the script listing (user scripts or a library).
        Returns {'success': True, 'scripts': [...]} or a status dict."""
        if script_source == 'user':
            result = self._http_get_json('/api/list-automation-scripts')
        else:
            result = self._http_get_json(f'/api/library/{script_source}/scripts')
        if not result['success']:
            return result
        data = result['data']
        if not data.get('success') or 'scripts' not in data:
            raise ValueError(
                f"Script list endpoint for source '{script_source}' returned an unexpected payload. "
                f"Keys present: {sorted(data.keys())}. Expected success=True with a 'scripts' array. "
                f"This indicates a server contract change."
            )
        return {'success': True, 'scripts': data['scripts']}

    def _find_script_entry(self, scripts: list, script_name: str):
        """Match a tool-supplied script name against listing entries by filename,
        filename stem, or metadata name. Returns the entry or None."""
        for entry in scripts:
            filename = entry.get('filename', '')
            if script_name in (filename, filename[:-3] if filename.endswith('.js') else filename):
                return entry
            if entry.get('name') == script_name:
                return entry
        return None

    def _resolve_script(self, script_name: str, script_source: str):
        """Resolve a script name to its listing entry (launch filename + metadata).
        Returns {'success': True, 'entry': ..., 'launch_name': ...} or a status dict."""
        listing = self._fetch_scripts(script_source)
        if not listing['success']:
            return listing
        entry = self._find_script_entry(listing['scripts'], script_name)
        if entry is None:
            available = [s.get('filename', '?') for s in listing['scripts']]
            return {
                'success': False,
                'status': 'script_not_found',
                'error': f"Script '{script_name}' not found in source '{script_source}'.",
                'available_scripts': available,
                'remediation': 'Use list_scripts to see available scripts; pass the listed filename or name.',
            }
        launch_name = entry.get('filename')
        if not launch_name:
            raise ValueError(
                f"Script listing entry for '{script_name}' has no 'filename'. "
                f"Entry keys: {sorted(entry.keys())}. This indicates a server contract change."
            )
        return {'success': True, 'entry': entry, 'launch_name': launch_name}

    # ------------------------------------------------------------------
    # Profile / extension resolution
    # ------------------------------------------------------------------

    def _resolve_launch_context(self):
        """Resolve the Chrome profile (from profileRegistry.json via apiKeyHash)
        and the extension id (config override or by-name scan).
        Returns {'success': True, 'profile_name', 'extension_id'} or a status dict.
        Never guesses a profile - an unregistered key is a loud status return."""
        registry_file = self.spinner.registry_file
        if not registry_file.exists():
            return {
                'success': False,
                'status': 'launch_failed',
                'reason': 'profile_not_registered',
                'error': f'profileRegistry.json not found at {registry_file}.',
                'remediation': (
                    'Open Chrome with the webSlinger extension active (with this API key configured '
                    'in it) so taskSpinner can register the profile, then retry.'
                ),
            }
        entry = self.spinner.resolve_registry_entry(self.api_key_hash)  # malformed registry raises loudly
        if entry is None:
            with open(registry_file, 'r', encoding='utf-8') as f:
                registry = json.load(f)
            return {
                'success': False,
                'status': 'launch_failed',
                'reason': 'profile_not_registered',
                'error': (
                    f'No Chrome profile registered for API key hash {self.api_key_hash[:8]}... '
                    f'in {registry_file}.'
                ),
                'registered_key_hashes': [f'{h[:8]}...' for h in registry],
                'remediation': (
                    'Open Chrome with the webSlinger extension active and this exact API key '
                    'configured in it - the extension registers its profile at startup.'
                ),
            }
        profile_name = entry['profileName']

        # Extension precedence: explicit config override, then the identity the
        # extension registered for this key (chrome.runtime.id - by construction
        # the copy holding this API key), then legacy by-name scan for registry
        # rows written before extensionId registration existed. The scan can pick
        # a disabled or wrong copy when several webSlinger installs coexist.
        extension_id = self.config.get('extension_id') or entry['extensionId']
        if not extension_id:
            found = self.spinner.find_extension_profile(EXTENSION_ID_UNKNOWN)
            if found is None:
                return {
                    'success': False,
                    'status': 'launch_failed',
                    'reason': 'extension_not_found',
                    'error': 'webSlinger extension not found in any Chrome profile and no extension_id configured.',
                    'remediation': (
                        'Install the webSlinger extension, or add "extension_id" to mcp_config.json '
                        '(visible at chrome://extensions with Developer mode on).'
                    ),
                }
            extension_id = found[1]
            self.logger.warning(
                f"Registry row for {self.api_key_hash[:8]}... has no extensionId "
                f"(pre-registration row); by-name scan chose {extension_id}. "
                "Reload the extension so it re-registers with its identity."
            )

        return {'success': True, 'profile_name': profile_name, 'extension_id': extension_id}

    # ------------------------------------------------------------------
    # Per-profile run lock (cross-process via TaskSpinner helpers)
    # ------------------------------------------------------------------

    def _active_run_sidecar_path(self, profile_name: str) -> Path:
        safe_name = re.sub(r'[^A-Za-z0-9_-]', '_', profile_name)
        return self.base_dir / f'.mcp_active_run_{safe_name}.json'

    def _acquire_run_lock(self, profile_name: str, run_id: str):
        """Acquire the exclusive per-profile run lock for a new run.
        Returns {'success': True} or a 'busy' status dict (expected contention)."""
        # Snapshot via list() - auto-releasing a stale entry below mutates
        # _held_locks mid-iteration.
        for held_run_id, (held_profile, _handle, acquired_at) in list(self._held_locks.items()):
            if held_profile != profile_name:
                continue
            elapsed = (datetime.now(timezone.utc) - acquired_at).total_seconds()
            if elapsed < STALE_RUN_TIMEOUT_SECONDS:
                return {
                    'success': False,
                    'status': 'busy',
                    'error': f"Chrome profile '{profile_name}' already has an active run started by this MCP server.",
                    'active_run_id': held_run_id,
                    'remediation': 'Wait for the active run to finish (get_run_status), or cancel_run it.',
                }
            # Stale - held past the timeout with no sign of finishing.
            # Recover automatically instead of leaving every future run on
            # this profile blocked until someone notices and calls
            # cancel_run by hand.
            self.logger.warning(
                f"Auto-releasing stale lock: run {held_run_id!r} on profile "
                f"{profile_name!r} has been held {elapsed:.0f}s, exceeding "
                f"the {STALE_RUN_TIMEOUT_SECONDS}s staleness timeout."
            )
            held_run_dir = self._run_dir(held_run_id)
            if (held_run_dir / 'status.json').exists():
                # It actually finished - record the real result instead of
                # overwriting it with a fake 'abandoned'.
                self._finalize_terminal_run(held_run_id, held_run_dir)
            else:
                self._release_run_lock(held_run_id)
                self._update_run_request(
                    held_run_dir,
                    final_status='abandoned', failure_class='timeout',
                    completed_at=_utc_now_iso(),
                )

        handle = self.spinner.acquire_profile_lock(profile_name)
        if handle is None:
            active_run_id = None
            sidecar = self._active_run_sidecar_path(profile_name)
            if sidecar.exists():
                sidecar_data = json.loads(sidecar.read_text(encoding='utf-8'))
                active_run_id = sidecar_data.get('run_id')
            return {
                'success': False,
                'status': 'busy',
                'error': (
                    f"Chrome profile '{profile_name}' is locked by another process "
                    '(another MCP server instance or the taskSpinner scheduler).'
                ),
                'active_run_id': active_run_id,
                'remediation': 'Retry after the active run finishes.',
            }

        sidecar = self._active_run_sidecar_path(profile_name)
        sidecar.write_text(json.dumps({
            'run_id': run_id,
            'started_at': _utc_now_iso(),
            'pid': os.getpid(),
        }, indent=2), encoding='utf-8')
        self._held_locks[run_id] = (profile_name, handle, datetime.now(timezone.utc))
        return {'success': True}

    def _release_run_lock(self, run_id: str) -> None:
        if run_id not in self._held_locks:
            raise RuntimeError(
                f"_release_run_lock called for run '{run_id}' which this process does not hold. "
                f"Held locks: {sorted(self._held_locks)}. This indicates a bug in run lifecycle management."
            )
        profile_name, handle, _acquired_at = self._held_locks.pop(run_id)
        sidecar = self._active_run_sidecar_path(profile_name)
        if sidecar.exists():
            sidecar.unlink()
        self.spinner.release_profile_lock(handle)

    # ------------------------------------------------------------------
    # Run directory lifecycle
    # ------------------------------------------------------------------

    def _new_run_id(self) -> str:
        return datetime.now().strftime('%Y%m%d_%H%M%S') + '_' + secrets.token_hex(2)

    def _run_dir(self, run_id: str) -> Path:
        return self.runs_dir / run_id

    def _prune_old_runs(self) -> None:
        """Keep the newest max_run_history run directories (retention policy for
        potentially sensitive input_data). Disabled via prune_runs=false in config."""
        run_dirs = sorted(
            (p for p in self.runs_dir.iterdir() if p.is_dir()),
            key=lambda p: p.name,
        )
        excess = run_dirs[:-self.max_run_history] if len(run_dirs) > self.max_run_history else []
        for old_dir in excess:
            shutil.rmtree(old_dir)
        if excess:
            self.logger.info(f'Pruned {len(excess)} old MCP run directories (keeping {self.max_run_history}).')

    def _update_run_request(self, run_dir: Path, **fields) -> None:
        """Merge fields into run_request.json. This is the telemetry hook that
        records run status and failure class for the permanent (site-specific)
        failure category - nothing deletes it."""
        path = run_dir / 'run_request.json'
        if not path.exists():
            raise FileNotFoundError(
                f'run_request.json missing from {run_dir}. The MCP server writes it at launch, '
                'so its absence indicates external deletion or a bug in run creation.'
            )
        request = json.loads(path.read_text(encoding='utf-8'))
        request.update(fields)
        path.write_text(json.dumps(request, indent=2), encoding='utf-8')

    def _read_run_request(self, run_dir: Path) -> dict:
        path = run_dir / 'run_request.json'
        if not path.exists():
            raise FileNotFoundError(
                f'run_request.json missing from {run_dir}. The MCP server writes it at launch, '
                'so its absence indicates external deletion or a bug in run creation.'
            )
        return json.loads(path.read_text(encoding='utf-8'))

    # ------------------------------------------------------------------
    # Terminal-state reading (extension-authored files)
    # ------------------------------------------------------------------

    def _read_status_json(self, run_dir: Path, run_id: str) -> dict:
        """Read and validate the extension-authored status.json.
        Retries briefly on partial-write races (taskSpinner's writeFile is not
        atomic and polling can observe a mid-write file), then fails loudly.
        Contract violations are extension bugs and raise."""
        status_path = run_dir / 'status.json'
        status = None
        text = ''
        for _ in range(10):
            text = status_path.read_text(encoding='utf-8')
            if text.strip():
                try:
                    status = json.loads(text)
                    break
                except json.JSONDecodeError:
                    pass  # mid-write - retry below, raise after the loop if persistent
            time.sleep(0.2)
        if status is None:
            raise ValueError(
                f'status.json in {run_dir} is not valid JSON after 2s of retries. '
                f'Content starts with: {text[:200]!r}. This indicates a corrupt write by the extension.'
            )
        if status.get('status') not in ('completed', 'failed'):
            raise ValueError(
                f"status.json in {run_dir} has invalid status {status.get('status')!r}; "
                f"expected 'completed' or 'failed'. Keys present: {sorted(status.keys())}. "
                'This violates the MCP run contract (extension bug).'
            )
        if status.get('runId') != run_id:
            raise ValueError(
                f"status.json in {run_dir} carries runId {status.get('runId')!r} but the run "
                f"directory is for {run_id!r}. This violates the MCP run contract (extension bug)."
            )
        return status

    def _collect_completed_payload(self, run_dir: Path) -> dict:
        """Read the output and report payload of a completed run. The extension
        writes both BEFORE status.json, so their absence on a completed run is a
        contract violation - raise, never return an empty output_data."""
        output_files = sorted(run_dir.glob('*_output_*.json'))
        if not output_files:
            raise FileNotFoundError(
                f'Run directory {run_dir} has a completed status.json but no *_output_*.json payload. '
                f'Directory contains: {sorted(p.name for p in run_dir.iterdir())}. '
                'The extension writes output before status - this violates the MCP run contract (extension bug).'
            )
        output_data = json.loads(output_files[-1].read_text(encoding='utf-8'))

        report_files = sorted(run_dir.glob('*_report_*.json'))
        if not report_files:
            raise FileNotFoundError(
                f'Run directory {run_dir} has a completed status.json but no *_report_*.json file. '
                f'Directory contains: {sorted(p.name for p in run_dir.iterdir())}. '
                'The extension writes the report before status - this violates the MCP run contract (extension bug).'
            )
        report = json.loads(report_files[-1].read_text(encoding='utf-8'))
        if 'summary' not in report:
            raise ValueError(
                f"Execution report {report_files[-1].name} has no 'summary' block. "
                f'Top-level keys: {sorted(report.keys())}. This indicates an interpreter report format change.'
            )
        return {'output_data': output_data, 'summary': report['summary']}

    def _read_report_summary_if_present(self, run_dir: Path):
        """For failed runs a report may or may not have been written - absence
        is a valid state (the run can fail before the interpreter starts)."""
        report_files = sorted(run_dir.glob('*_report_*.json'))
        if not report_files:
            return None
        report = json.loads(report_files[-1].read_text(encoding='utf-8'))
        return report.get('summary')

    def _finalize_terminal_run(self, run_id: str, run_dir: Path) -> dict:
        """Build the tool result for a run whose status.json exists, releasing
        this process's profile lock and recording final status telemetry."""
        status = self._read_status_json(run_dir, run_id)
        if run_id in self._held_locks:
            self._release_run_lock(run_id)

        if status['status'] == 'completed':
            payload = self._collect_completed_payload(run_dir)
            self._update_run_request(
                run_dir,
                final_status='completed', failure_class=None, completed_at=_utc_now_iso(),
            )
            return {
                'success': True,
                'status': 'completed',
                'run_id': run_id,
                'output_data': payload['output_data'],
                'summary': payload['summary'],
                'start_time': status.get('startTime'),
                'end_time': status.get('endTime'),
            }

        # status == 'failed'
        error = status.get('error')
        if error == 'EXECUTION_LIMIT':
            mapped_status = 'throttled'
            failure_class = 'environment'
        elif error in ENVIRONMENT_ERROR_CODES:
            mapped_status = 'failed'
            failure_class = 'environment'
        else:
            mapped_status = 'failed'
            failure_class = 'site'

        self._update_run_request(
            run_dir,
            final_status=mapped_status, failure_class=failure_class, completed_at=_utc_now_iso(),
        )
        result = {
            'success': False,
            'status': mapped_status,
            'run_id': run_id,
            'error': error,
            'error_context': status.get('errorContext'),
            'start_time': status.get('startTime'),
            'end_time': status.get('endTime'),
        }
        summary = self._read_report_summary_if_present(run_dir)
        if summary is not None:
            result['summary'] = summary
        if mapped_status == 'throttled':
            result['remediation'] = (
                'The account has no automation executions left for its subscription tier this '
                'billing period. Upgrade the tier or add a booster pack on webslinger.ai.'
            )
        return result

    # ------------------------------------------------------------------
    # Run preparation and launch (shared by run_script and start_run)
    # ------------------------------------------------------------------

    def _prepare_and_launch_run(self, script_name: str, input_data: dict,
                                script_source: str, run_mode: str,
                                timeout_seconds=None):
        """Validate, resolve, lock, create the run directory, and launch Chrome.
        Returns {'success': True, 'run_id', 'run_dir', 'profile_name'} or an
        expected-failure status dict. On success the profile lock is HELD and
        registered under the new run_id."""
        failure = self._validate_script_identifiers(script_name, script_source)
        if failure:
            return failure
        failure = self._not_configured()
        if failure:
            return failure
        failure = self._check_execution_allowed()
        if failure:
            return failure

        resolved = self._resolve_script(script_name, script_source)
        if not resolved['success']:
            return resolved
        entry = resolved['entry']
        launch_name = resolved['launch_name']

        target_website = entry.get('initialWebsite')
        if not target_website:
            return {
                'success': False,
                'status': 'launch_failed',
                'reason': 'missing_initial_website',
                'error': (
                    f"Script '{launch_name}' has no initialWebsite in its metadata, so the launch "
                    'target URL cannot be determined.'
                ),
                'remediation': 'Regenerate the script through the wizard so its metadata records the initial website.',
            }

        context = self._resolve_launch_context()
        if not context['success']:
            return context
        profile_name = context['profile_name']
        extension_id = context['extension_id']

        run_id = self._new_run_id()
        lock_result = self._acquire_run_lock(profile_name, run_id)
        if not lock_result['success']:
            return lock_result

        run_dir = self._run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=False)

        input_path = run_dir / 'input.json'
        input_path.write_text(json.dumps(input_data, indent=2), encoding='utf-8')

        # MCP-server-authored file: snake_case fields (server-originated data).
        run_request = {
            'run_id': run_id,
            'script_name': launch_name,
            'script_source': script_source,
            'target_website': target_website,
            'profile': profile_name,
            'extension_id': extension_id,
            'environment': self.environment,
            'run_mode': run_mode,
            'timeout_seconds': timeout_seconds,
            'created_at': _utc_now_iso(),
            'final_status': None,
            'failure_class': None,
            'completed_at': None,
        }
        (run_dir / 'run_request.json').write_text(
            json.dumps(run_request, indent=2), encoding='utf-8'
        )

        task_data = {
            'taskId': f'mcp_{run_id}',
            'scriptName': launch_name,
            'scriptSource': script_source,
            'dataFilePath': str(input_path),
            'targetWebsite': target_website,
            'outputFolder': str(run_dir),
            'apiKeyHash': self.api_key_hash,
            'extensionId': extension_id,
            'runId': run_id,
        }
        try:
            self.spinner.execute_browser_automation(task_data)
        except FileNotFoundError as e:
            # Expected: Chrome executable not installed on this machine
            self._release_run_lock(run_id)
            self._update_run_request(
                run_dir,
                final_status='launch_failed', failure_class='environment', completed_at=_utc_now_iso(),
            )
            return {
                'success': False,
                'status': 'launch_failed',
                'reason': 'chrome_not_found',
                'run_id': run_id,
                'error': str(e),
                'remediation': 'Install Google Chrome; taskSpinner checks the standard Windows install paths.',
            }

        self.logger.info(
            f"MCP run {run_id} launched: script={launch_name} source={script_source} "
            f"profile={profile_name} mode={run_mode}"
        )
        return {
            'success': True,
            'run_id': run_id,
            'run_dir': run_dir,
            'profile_name': profile_name,
        }

    # ------------------------------------------------------------------
    # Input validation (agent-supplied values are user input - status returns)
    # ------------------------------------------------------------------

    def _validate_script_identifiers(self, script_name: str, script_source: str):
        if not script_name or not SCRIPT_NAME_PATTERN.match(script_name) or '..' in script_name:
            return {
                'success': False,
                'status': 'invalid_arguments',
                'error': (
                    f'script_name {script_name!r} contains characters outside the allowed set '
                    '(letters, digits, space, dot, underscore, hyphen; no "..").'
                ),
            }
        if not script_source or not RUN_ID_PATTERN.match(script_source):
            return {
                'success': False,
                'status': 'invalid_arguments',
                'error': (
                    f"script_source {script_source!r} must be 'user' or a library name "
                    '(letters, digits, underscore, hyphen).'
                ),
            }
        return None

    def _validate_run_id(self, run_id: str):
        if not run_id or not RUN_ID_PATTERN.match(run_id):
            return {
                'success': False,
                'status': 'invalid_arguments',
                'error': (
                    f'run_id {run_id!r} contains characters outside the allowed set '
                    '(letters, digits, underscore, hyphen).'
                ),
            }
        return None

    def _recent_run_ids(self, limit: int = 20) -> list:
        run_dirs = sorted(
            (p for p in self.runs_dir.iterdir() if p.is_dir()),
            key=lambda p: p.name,
            reverse=True,
        )
        return [p.name for p in run_dirs[:limit]]

    # ------------------------------------------------------------------
    # Schedule helpers (Phase 3)
    # ------------------------------------------------------------------

    def _validate_schedule_arguments(self, schedule_type, scheduled_time, execution_times,
                                     weekdays, execution_timezone, monthly_day,
                                     interval_value, interval_unit, hourly_start, hourly_end):
        """Validate agent-supplied schedule arguments BEFORE the schedule file is
        written - handle_save_schedule saves first and only then computes the next
        run, so bad arguments must be rejected here. Returns a status dict or None."""
        def invalid(message):
            return {'success': False, 'status': 'invalid_arguments', 'error': message}

        if schedule_type not in SCHEDULE_TYPES:
            return invalid(
                f"schedule_type {schedule_type!r} is not one of {', '.join(SCHEDULE_TYPES)}."
            )

        if schedule_type == 'once':
            if not scheduled_time:
                return invalid("schedule_type 'once' requires scheduled_time (timezone-aware ISO-8601).")
            try:
                parsed = datetime.fromisoformat(scheduled_time.replace('Z', '+00:00'))
            except ValueError:
                return invalid(
                    f'scheduled_time {scheduled_time!r} is not valid ISO-8601 '
                    '(example: 2026-07-11T09:00:00Z).'
                )
            if parsed.tzinfo is None:
                return invalid(
                    f'scheduled_time {scheduled_time!r} has no timezone. Pass a timezone-aware '
                    'ISO-8601 timestamp (example: 2026-07-11T09:00:00-07:00) - the server never '
                    'guesses which timezone a naive time meant.'
                )
            return None

        # Recurring schedules - execution_timezone is required (rejected loudly).
        if not execution_timezone:
            return invalid(
                f"Recurring schedule_type '{schedule_type}' requires execution_timezone "
                "(IANA name, e.g. 'America/Los_Angeles')."
            )
        if execution_timezone not in pytz.all_timezones_set:
            return invalid(
                f'execution_timezone {execution_timezone!r} is not a valid IANA timezone name.'
            )

        if schedule_type in ('daily', 'weekly', 'monthly'):
            if not execution_times:
                return invalid(
                    f"schedule_type '{schedule_type}' requires execution_times "
                    "(list of 24h 'HH:MM' strings in the execution timezone)."
                )
            for value in execution_times:
                if not isinstance(value, str) or not TIME_OF_DAY_PATTERN.match(value):
                    return invalid(
                        f"execution_times entry {value!r} is not a 24h 'HH:MM' string."
                    )

        if schedule_type == 'weekly':
            if not weekdays:
                return invalid(
                    "schedule_type 'weekly' requires weekdays (list of integers, Sunday=0 .. Saturday=6)."
                )
            for day in weekdays:
                if not isinstance(day, int) or day < 0 or day > 6:
                    return invalid(f'weekdays entry {day!r} must be an integer 0 (Sunday) .. 6 (Saturday).')

        if schedule_type == 'monthly':
            if monthly_day is None:
                return invalid("schedule_type 'monthly' requires monthly_day (1-31 or 'last').")
            if monthly_day != 'last':
                if not isinstance(monthly_day, int) or monthly_day < 1 or monthly_day > 31:
                    return invalid(f"monthly_day {monthly_day!r} must be an integer 1-31 or 'last'.")

        if schedule_type == 'interval':
            if not isinstance(interval_value, int) or interval_value < 1:
                return invalid(f'interval_value {interval_value!r} must be a positive integer.')
            if interval_unit not in ('minutes', 'hours'):
                return invalid(f"interval_unit {interval_unit!r} must be 'minutes' or 'hours'.")

        if schedule_type == 'hourly':
            for label, value in (('hourly_start', hourly_start), ('hourly_end', hourly_end)):
                if value is not None and (not isinstance(value, str) or not TIME_OF_DAY_PATTERN.match(value)):
                    return invalid(f"{label} {value!r} is not a 24h 'HH:MM' string.")

        return None


# ----------------------------------------------------------------------
# MCP tool surface
# ----------------------------------------------------------------------

mcp = FastMCP(
    'webslinger',
    instructions=(
        'Runs the user\'s recorded webSlinger browser automations in their real Chrome profile. '
        'Discover scripts with list_scripts, inspect required inputs with describe_script, then '
        'execute with run_script (blocking) or start_run/get_run_status (async). Every tool returns '
        'a JSON object; check the "success" flag and, on failure, the "status" enum and "error" text.\n\n'
        'When a task needs a website interaction, check list_scripts FIRST: a script matches when '
        'its description, initialWebsite, and declared inputs/outputs cover the subtask (small gaps '
        'like fewer output fields than ideal are fine - prefer running a close match over asking '
        'for new work). If NO script covers it, do not improvise the site interaction yourself '
        '(no ad-hoc browsing, scraping, or HTTP calls to the site) - webSlinger exists because '
        'demonstrated automations are far more reliable and cheaper than ad-hoc navigation. '
        'Instead, call request_demonstration(target_url, task_description, goals) - it opens a '
        'pre-filled briefing page in the user\'s Chrome where they review the request and record '
        'the demonstration; nothing needs to be pasted. Also summarize in chat what you requested '
        'and why. Compose the request as:\n'
        '1. target_url - the starting URL.\n'
        '2. task_description - one or two sentences of what to demonstrate, including any '
        'filtering or looping the generated script should perform.\n'
        '3. goals - one line per goal, using these exact formats (the "- description" suffix is '
        'optional everywhere, but include it on input goals so the script generator knows where '
        'the value gets entered):\n'
        '   "array: arrayName(field1, field2, field3)" for repeating structures (lists, tables, '
        'search results)\n'
        '   "extract: fieldName - description" for single values\n'
        '   "input: inputName - description of where to enter it" for values the script should '
        'accept as run-time parameters\n'
        '   "click: description" for a navigation step worth calling out\n'
        'Name arrays, fields, and inputs exactly as you want them to appear in the script\'s '
        'input_data/output_data - webSlinger\'s semantic matcher binds detected page fields to '
        'these goal names during recording.\n'
        'The tool returns immediately; the user then demonstrates, saves the session map, and '
        'generates the script through the webSlinger website. Call list_scripts again afterwards '
        'to find the new script and proceed with run_script. If a task must pause while waiting, '
        'record it as waiting on a demonstration rather than failed.\n\n'
        'Credentials: sites that need a login are handled by webSlinger\'s zero-knowledge '
        'credential store (keyCocoon). Scripts that were recorded against credentialed sites log '
        'in by themselves; you never see, request, or supply passwords. If a run fails because a '
        'credential is missing, report that the user must add it through the webSlinger '
        'extension - do not attempt the login yourself or ask for the password.\n\n'
        'Concurrency and expected failures: one run at a time per Chrome profile. A "busy" status '
        'is normal contention (another run or a scheduled task holds the profile) - wait and '
        'retry, do not treat it as an error. "throttled" means the account\'s execution limit is '
        'reached; retry later. "timeout", "launch_failed", "script_not_found", and '
        '"not_configured" are expected-failure statuses with remediation in the "error" text. '
        'Prefer run_script (blocking) for ordinary runs; use start_run/get_run_status only when '
        'you have other useful work to do while a long run executes.'
    ),
)

SERVER = None


def _server() -> WebSlingerMcpServer:
    if SERVER is None:
        raise RuntimeError(
            'MCP tool invoked before server initialization. main() must construct '
            'WebSlingerMcpServer before mcp.run(). This indicates a bug in the entry point.'
        )
    return SERVER


# ------------------------------ Phase 1 ------------------------------

@mcp.tool()
async def run_script(script_name: str, input_data: dict[str, Any], ctx: Context,
                     script_source: str = 'user',
                     timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> dict:
    """Run a recorded webSlinger automation script and wait for completion.

    Launches the user's Chrome profile with the webSlinger extension, executes the
    script, and returns its extracted output_data plus an execution summary.
    input_data must match the script's input_template (see describe_script); pass
    {} when the script takes no inputs. script_source is 'user' or a library name.
    Blocks up to timeout_seconds (default 600, max 3600). Expected failures return
    success=false with status: 'failed', 'timeout', 'busy', 'launch_failed',
    'script_not_found', 'throttled', or 'not_configured'."""
    server = _server()

    if not isinstance(timeout_seconds, (int, float)) or timeout_seconds < 1 or timeout_seconds > MAX_TIMEOUT_SECONDS:
        return {
            'success': False,
            'status': 'invalid_arguments',
            'error': f'timeout_seconds must be between 1 and {MAX_TIMEOUT_SECONDS}, got {timeout_seconds!r}.',
        }

    prep = server._prepare_and_launch_run(
        script_name, input_data, script_source,
        run_mode='wait', timeout_seconds=timeout_seconds,
    )
    if not prep['success']:
        return prep
    run_id = prep['run_id']
    run_dir = prep['run_dir']

    await ctx.report_progress(
        0, timeout_seconds,
        f"launched Chrome profile '{prep['profile_name']}' for script '{script_name}' (run {run_id})",
    )

    start = time.monotonic()
    last_progress = 0.0
    while True:
        elapsed = time.monotonic() - start
        if (run_dir / 'status.json').exists():
            return server._finalize_terminal_run(run_id, run_dir)
        if elapsed >= timeout_seconds:
            break
        if elapsed - last_progress >= PROGRESS_INTERVAL_SECONDS:
            last_progress = elapsed
            await ctx.report_progress(
                elapsed, timeout_seconds,
                f'waiting {int(elapsed)}s/{int(timeout_seconds)}s for run {run_id}',
            )
        await asyncio.sleep(POLL_INTERVAL_SECONDS)

    # Timeout - release the lock and report exactly what the run dir contained.
    server._release_run_lock(run_id)
    server._update_run_request(
        run_dir,
        final_status='timeout', failure_class='unknown', completed_at=_utc_now_iso(),
    )
    contents = sorted(p.name for p in run_dir.iterdir())
    diagnosis = (
        'No status.json was written: the extension likely never started, or the run is still '
        f"executing. Verify the webSlinger extension is enabled in Chrome profile '{prep['profile_name']}'."
    )
    return {
        'success': False,
        'status': 'timeout',
        'run_id': run_id,
        'error': f'Run {run_id} timed out after {int(timeout_seconds)}s.',
        'run_dir_contents': contents,
        'diagnosis': diagnosis,
        'note': 'The browser run may still finish on its own; check get_run_status later.',
    }


@mcp.tool()
def get_run_report(run_id: str) -> dict:
    """Fetch the full execution report of a run (actions with timing and
    validation results, extractions, dataStorage, logs). Reports can be large;
    prefer the summary returned by run_script/get_run_status unless debugging.
    Returns status 'not_found' (with available run ids) or 'no_report' (run
    ended before the extension wrote a report) as expected failures."""
    server = _server()
    failure = server._validate_run_id(run_id)
    if failure:
        return failure

    run_dir = server._run_dir(run_id)
    if not run_dir.is_dir():
        return {
            'success': False,
            'status': 'not_found',
            'error': f'No run directory for run_id {run_id!r}.',
            'available_run_ids': server._recent_run_ids(),
        }

    report_files = sorted(run_dir.glob('*_report_*.json'))
    if not report_files:
        result = {
            'success': False,
            'status': 'no_report',
            'run_id': run_id,
            'error': f'Run {run_id} has no execution report (the run ended before the extension wrote one).',
            'run_dir_contents': sorted(p.name for p in run_dir.iterdir()),
        }
        if (run_dir / 'status.json').exists():
            result['run_status'] = server._read_status_json(run_dir, run_id)
        return result

    report = json.loads(report_files[-1].read_text(encoding='utf-8'))
    return {'success': True, 'run_id': run_id, 'report': report}


@mcp.tool()
def list_runs(limit: int = 20) -> dict:
    """List recent MCP-launched automation runs, newest first, with per-run
    status and payload availability flags."""
    server = _server()
    if not isinstance(limit, int) or limit < 1 or limit > 200:
        return {
            'success': False,
            'status': 'invalid_arguments',
            'error': f'limit must be an integer between 1 and 200, got {limit!r}.',
        }

    runs = []
    run_dirs = sorted(
        (p for p in server.runs_dir.iterdir() if p.is_dir()),
        key=lambda p: p.name,
        reverse=True,
    )
    for run_dir in run_dirs[:limit]:
        run_id = run_dir.name
        entry = {'run_id': run_id}

        request_path = run_dir / 'run_request.json'
        if request_path.exists():
            request = json.loads(request_path.read_text(encoding='utf-8'))
            entry['script_name'] = request.get('script_name')
            entry['run_mode'] = request.get('run_mode')
            entry['start_time'] = request.get('created_at')
            entry['end_time'] = request.get('completed_at')
            entry['failure_class'] = request.get('failure_class')
            final_status = request.get('final_status')
        else:
            entry['warning'] = 'run_request.json missing - not a valid MCP run directory'
            final_status = None

        if (run_dir / 'status.json').exists():
            status = server._read_status_json(run_dir, run_id)
            entry['status'] = status['status']
            entry['end_time'] = status.get('endTime')
            if status.get('error'):
                entry['error'] = status['error']
        elif final_status:
            entry['status'] = final_status
        else:
            entry['status'] = 'running'

        entry['has_output'] = bool(list(run_dir.glob('*_output_*.json')))
        entry['has_report'] = bool(list(run_dir.glob('*_report_*.json')))
        runs.append(entry)

    return {'success': True, 'runs': runs}


# ------------------------------ Phase 2 ------------------------------

@mcp.tool()
def list_scripts(script_source: str = 'user') -> dict:
    """List the user's automation scripts (or a shared library's, e.g.
    script_source='tutorial'). Returns each script's server metadata verbatim:
    filename, name, description, declared inputs/outputs, initialWebsite,
    created_date. Use describe_script for the exact input_data shape."""
    server = _server()
    failure = server._validate_script_identifiers('placeholder', script_source)
    if failure:
        return failure
    failure = server._not_configured()
    if failure:
        return failure

    listing = server._fetch_scripts(script_source)
    if not listing['success']:
        return listing
    return {'success': True, 'script_source': script_source, 'scripts': listing['scripts']}


def _build_input_template(entry: dict) -> dict:
    """Build the example input_data JSON for a script from its wizard-generated
    metadata (inputData + inputDataStructure), mirroring the server's
    example-input construction. Inputs the structure does not classify default
    to singletons so the template always covers every declared input."""
    input_vars = entry.get('inputData') or []
    structure = entry.get('inputDataStructure') or {}

    array_names = set()
    for index in structure.get('arrayIndices') or []:
        if isinstance(index, int) and 0 <= index < len(input_vars):
            array_names.add(input_vars[index].get('name'))

    template = {}
    for input_var in input_vars:
        name = input_var.get('name', 'unnamed')
        example = input_var.get('example', f"<{input_var.get('type', 'value')}>")
        if name in array_names:
            template[name] = [example, '...']
        else:
            template[name] = example
    return template


@mcp.tool()
def describe_script(script_name: str, script_source: str = 'user') -> dict:
    """Everything needed to call one script correctly: its description, declared
    inputs and outputs, target website, and input_template - the exact JSON
    shape to pass as run_script's input_data."""
    server = _server()
    failure = server._validate_script_identifiers(script_name, script_source)
    if failure:
        return failure
    failure = server._not_configured()
    if failure:
        return failure

    resolved = server._resolve_script(script_name, script_source)
    if not resolved['success']:
        return resolved
    entry = resolved['entry']

    return {
        'success': True,
        'script_name': resolved['launch_name'],
        'display_name': entry.get('name'),
        'description': entry.get('description', ''),
        'inputs': entry.get('inputData', []),
        'internal_inputs': entry.get('internalInputs', []),
        'outputs': entry.get('outputData', []),
        'input_template': _build_input_template(entry),
        'target_website': entry.get('initialWebsite', ''),
        'created_date': entry.get('created_date'),
    }


# ------------------------------ Phase 3 ------------------------------

@mcp.tool()
def start_run(script_name: str, input_data: dict[str, Any],
              script_source: str = 'user') -> dict:
    """Fire-and-return variant of run_script for long automations. Launches the
    run and returns immediately with a run_id; poll get_run_status for the
    result. Same launch-failure statuses as run_script."""
    server = _server()
    prep = server._prepare_and_launch_run(
        script_name, input_data, script_source,
        run_mode='async', timeout_seconds=None,
    )
    if not prep['success']:
        return prep
    return {
        'success': True,
        'run_id': prep['run_id'],
        'status': 'running',
        'note': 'Poll get_run_status until the status is terminal.',
    }


@mcp.tool()
def get_run_status(run_id: str) -> dict:
    """Poll an async run started with start_run. Returns status 'running' with
    elapsed_seconds, or the terminal result (same payload as run_script) once
    the run has completed, failed, or been abandoned."""
    server = _server()
    failure = server._validate_run_id(run_id)
    if failure:
        return failure

    run_dir = server._run_dir(run_id)
    if not run_dir.is_dir():
        return {
            'success': False,
            'status': 'not_found',
            'error': f'No run directory for run_id {run_id!r}.',
            'available_run_ids': server._recent_run_ids(),
        }

    request = server._read_run_request(run_dir)
    created_at = request.get('created_at')
    if not created_at:
        raise ValueError(
            f'run_request.json for run {run_id} has no created_at. '
            f'Keys present: {sorted(request.keys())}. This indicates a bug in run creation.'
        )
    elapsed_seconds = (
        datetime.now(timezone.utc) - datetime.fromisoformat(created_at)
    ).total_seconds()

    # status.json is the ground truth - it wins even over an earlier abandon,
    # because the browser run finished regardless of the bookkeeping.
    if (run_dir / 'status.json').exists():
        result = server._finalize_terminal_run(run_id, run_dir)
        result['elapsed_seconds'] = round(elapsed_seconds, 1)
        return result

    final_status = request.get('final_status')
    if final_status in ('abandoned', 'timeout', 'launch_failed'):
        return {
            'success': False,
            'status': final_status,
            'run_id': run_id,
            'elapsed_seconds': round(elapsed_seconds, 1),
            'note': (
                f"Run was marked '{final_status}' without a terminal status.json from the "
                'extension. If the browser run later finishes, status.json will appear and '
                'get_run_status will report the real result.'
            ),
        }

    return {
        'success': True,
        'status': 'running',
        'run_id': run_id,
        'elapsed_seconds': round(elapsed_seconds, 1),
    }


@mcp.tool()
def cancel_run(run_id: str) -> dict:
    """Best-effort cancel of a run: marks it abandoned and releases the profile
    lock so new runs can launch. The browser run itself may still finish and
    write its files - there is no kill channel in v1 (Phase 4 adds one)."""
    server = _server()
    failure = server._validate_run_id(run_id)
    if failure:
        return failure

    run_dir = server._run_dir(run_id)
    if not run_dir.is_dir():
        return {
            'success': False,
            'status': 'not_found',
            'error': f'No run directory for run_id {run_id!r}.',
            'available_run_ids': server._recent_run_ids(),
        }

    if (run_dir / 'status.json').exists():
        status = server._read_status_json(run_dir, run_id)
        return {
            'success': False,
            'status': 'already_terminal',
            'run_id': run_id,
            'terminal_status': status['status'],
            'note': 'The run already finished; nothing to cancel. Use get_run_status for its result.',
        }

    if run_id in server._held_locks:
        server._release_run_lock(run_id)
    server._update_run_request(
        run_dir,
        final_status='abandoned', failure_class='unknown', completed_at=_utc_now_iso(),
    )
    return {
        'success': True,
        'status': 'abandoned',
        'run_id': run_id,
        'note': (
            'Best-effort cancel: the run is marked abandoned and the profile lock released, but '
            'the browser may still finish the automation and write its output files.'
        ),
    }


@mcp.tool()
def list_schedules() -> dict:
    """List the user's scheduled automation tasks (the same schedules visible in
    the extension UI, executed by the taskSpinner Windows Task Scheduler flow)."""
    server = _server()
    failure = server._not_configured()
    if failure:
        return failure

    response = server.spinner.handle_list_schedules(server.api_key_hash)
    if not response.get('success'):
        return {
            'success': False,
            'status': 'schedule_read_failed',
            'error': response.get('error', 'handle_list_schedules returned failure with no error text'),
        }
    return {'success': True, 'schedules': response['schedules']}


@mcp.tool()
def create_schedule(script_name: str, schedule_type: str, output_folder: str,
                    data_file_path: str | None = None, scheduled_time: str | None = None,
                    execution_times: list[str] | None = None, weekdays: list[int] | None = None,
                    execution_timezone: str | None = None, target_website: str | None = None,
                    monthly_day: int | str | None = None, interval_value: int | None = None,
                    interval_unit: str | None = None, hourly_start: str | None = None,
                    hourly_end: str | None = None, task_name: str | None = None,
                    enabled: bool = True, script_source: str = 'user') -> dict:
    """Create a scheduled automation task, visible in the extension UI and
    executed unattended by taskSpinner. schedule_type: once (needs timezone-aware
    ISO scheduled_time) | daily | weekly (weekdays: Sunday=0..Saturday=6) |
    monthly (monthly_day: 1-31 or 'last') | hourly | interval (interval_value +
    interval_unit 'minutes'|'hours'). Recurring types require execution_timezone
    (IANA name); daily/weekly/monthly require execution_times ('HH:MM' in that
    timezone). Output and report files are written to output_folder on each run.
    target_website defaults to the script's recorded initial website."""
    server = _server()
    failure = server._validate_script_identifiers(script_name, script_source)
    if failure:
        return failure
    failure = server._not_configured()
    if failure:
        return failure
    if not output_folder or not output_folder.strip():
        return {
            'success': False,
            'status': 'invalid_arguments',
            'error': 'output_folder is required - scheduled runs write their output and report files there.',
        }
    failure = server._validate_schedule_arguments(
        schedule_type, scheduled_time, execution_times, weekdays, execution_timezone,
        monthly_day, interval_value, interval_unit, hourly_start, hourly_end,
    )
    if failure:
        return failure

    resolved = server._resolve_script(script_name, script_source)
    if not resolved['success']:
        return resolved
    launch_name = resolved['launch_name']

    if not target_website:
        target_website = resolved['entry'].get('initialWebsite')
        if not target_website:
            return {
                'success': False,
                'status': 'invalid_arguments',
                'error': (
                    f"Script '{launch_name}' has no initialWebsite in its metadata and no "
                    'target_website was passed; the schedule would have no launch URL.'
                ),
                'remediation': 'Pass target_website explicitly or regenerate the script through the wizard.',
            }

    context = server._resolve_launch_context()
    if not context['success']:
        return context

    if schedule_type == 'once':
        parsed = datetime.fromisoformat(scheduled_time.replace('Z', '+00:00'))
        scheduled_time_utc = parsed.astimezone(timezone.utc).isoformat()
    else:
        # Recurring: taskSpinner recomputes the real next run from the type-specific
        # fields; scheduledTime just seeds the filename (same as the website UI).
        scheduled_time_utc = _utc_now_iso()

    # Extension/taskSpinner schedule-file format: camelCase (browser-context data).
    schedule = {
        'taskName': task_name or launch_name,
        'taskId': f'{launch_name}_{int(time.time() * 1000)}',
        'scriptName': launch_name,
        'scriptSource': script_source,
        'dataFilePath': data_file_path or '',
        'outputFolder': output_folder,
        'targetWebsite': target_website,
        'scheduleType': schedule_type,
        'scheduledTime': scheduled_time_utc,
        'recurring': schedule_type != 'once',
        'enabled': enabled,
        'apiKeyHash': server.api_key_hash,
        'extensionId': context['extension_id'],
    }
    if execution_times:
        schedule['executionTimes'] = execution_times
    if weekdays:
        schedule['weekdays'] = weekdays
    if execution_timezone:
        schedule['executionTimezone'] = execution_timezone
    if monthly_day is not None:
        schedule['monthlyDay'] = str(monthly_day)
    if interval_value is not None:
        schedule['intervalValue'] = interval_value
    if interval_unit is not None:
        schedule['intervalUnit'] = interval_unit
    if hourly_start is not None:
        schedule['hourlyStart'] = hourly_start
    if hourly_end is not None:
        schedule['hourlyEnd'] = hourly_end

    response = server.spinner.handle_save_schedule(schedule)
    if not response.get('success'):
        return {
            'success': False,
            'status': 'schedule_save_failed',
            'error': response.get('error', 'handle_save_schedule returned failure with no error text'),
        }
    return {
        'success': True,
        'file_name': response['fileName'],
        'task_id': schedule['taskId'],
        'schedule': schedule,
    }


@mcp.tool()
def delete_schedule(file_name: str) -> dict:
    """Delete a scheduled task by its file name (the fileName field returned by
    list_schedules / create_schedule)."""
    server = _server()
    failure = server._not_configured()
    if failure:
        return failure
    if not file_name or not SCHEDULE_FILENAME_PATTERN.match(file_name) or '..' in file_name:
        return {
            'success': False,
            'status': 'invalid_arguments',
            'error': (
                f'file_name {file_name!r} contains characters outside the allowed set '
                '(letters, digits, dot, underscore, hyphen; no "..").'
            ),
        }

    response = server.spinner.handle_delete_schedules([file_name], server.api_key_hash)
    if not response.get('success'):
        return {
            'success': False,
            'status': 'schedule_delete_failed',
            'error': response.get('error', 'handle_delete_schedules returned failure with no error text'),
        }
    if response.get('deleted_count', 0) == 0:
        user_tasks_dir = server.spinner.scheduled_tasks_dir / server.api_key_hash
        available = sorted(p.name for p in user_tasks_dir.glob('*.json')) if user_tasks_dir.exists() else []
        return {
            'success': False,
            'status': 'not_found',
            'error': f'No schedule file named {file_name!r} for this user.',
            'available_schedule_files': available,
        }
    return {'success': True, 'file_name': file_name, 'deleted_count': response['deleted_count']}


# ------------------------- Demonstration requests -------------------------

# Mirrors the goal grammar in webslinger-extension/metadata-extractor.js
# parseStructuredGoals(). Goals failing every pattern would silently parse to
# nothing during recording, so the tool rejects them up front.
GOAL_PATTERNS = (
    re.compile(r'^input:\s*\w+(?:\s*-\s*.+)?$', re.IGNORECASE),
    re.compile(r'^click:\s*.+$', re.IGNORECASE),
    re.compile(r'^\w*(?:array|extract|table)\w*\s*:\s*\w+\s*\([^)]+\)(?:\s*-\s*.+)?$', re.IGNORECASE),
    re.compile(r'^extract:\s*\w+(?:\s*-\s*.+)?$', re.IGNORECASE),
)

GOAL_FORMAT_HELP = (
    'Each goal must match one of: "array: name(field1, field2)", '
    '"extract: fieldName - description", "input: inputName - description", '
    '"click: description" (the "- description" suffix is optional everywhere).'
)


@mcp.tool()
def request_demonstration(target_url: str, task_description: str, goals: list[str]) -> dict:
    """Ask the user to record a webSlinger demonstration for a web task no
    existing script covers. Opens a briefing page in the user's Chrome with the
    task and goals pre-filled; the user reviews it, clicks Begin Recording,
    demonstrates the task, and generates the script through the webSlinger
    website. This tool returns immediately after launching the briefing - it
    does NOT wait for the recording. Re-run list_scripts later to find the new
    script. Also tell the user in chat what you requested and why.
    Goal name choices become the script's input_data/output_data keys."""
    server = _server()
    failure = server._not_configured()
    if failure:
        return failure

    if not target_url.startswith(('http://', 'https://')):
        return {
            'success': False,
            'status': 'invalid_arguments',
            'error': f'target_url must start with http:// or https://, got {target_url!r}.',
        }
    if not task_description.strip():
        return {
            'success': False,
            'status': 'invalid_arguments',
            'error': 'task_description must not be empty.',
        }
    if not goals:
        return {
            'success': False,
            'status': 'invalid_arguments',
            'error': f'goals must contain at least one goal line. {GOAL_FORMAT_HELP}',
        }
    bad_goals = [g for g in goals if not any(p.match(g.strip()) for p in GOAL_PATTERNS)]
    if bad_goals:
        return {
            'success': False,
            'status': 'invalid_arguments',
            'error': f'These goals do not match the goal grammar: {bad_goals!r}. {GOAL_FORMAT_HELP}',
        }

    context = server._resolve_launch_context()
    if not context['success']:
        return context

    request_id = _utc_now_iso().replace(':', '').replace('-', '')[:15] + '_demo'
    requests_dir = server.base_dir / 'demonstrationRequests'
    requests_dir.mkdir(parents=True, exist_ok=True)
    request_record = {
        'request_id': request_id,
        'target_url': target_url,
        'task_description': task_description,
        'goals': goals,
        'status': 'requested',
        'created_at': _utc_now_iso(),
    }
    (requests_dir / f'{request_id}.json').write_text(
        json.dumps(request_record, indent=2), encoding='utf-8'
    )

    from urllib.parse import quote
    briefing_url = (
        f"chrome-extension://{context['extension_id']}/record.html"
        f"?target={quote(target_url, safe='')}"
        f"&task={quote(task_description, safe='')}"
        f"&goals={quote(json.dumps(goals), safe='')}"
        f"&keyHash={quote(server.api_key_hash, safe='')}"
        f"&requestId={quote(request_id, safe='')}"
    )
    try:
        server.spinner.launch_chrome_extension_page(context['profile_name'], briefing_url)
    except FileNotFoundError as e:
        return {
            'success': False,
            'status': 'launch_failed',
            'reason': 'chrome_not_found',
            'error': str(e),
            'remediation': 'Install Google Chrome; taskSpinner checks the standard Windows install paths.',
        }

    server.logger.info(
        f"Demonstration request {request_id} launched: target={target_url} "
        f"goals={len(goals)} profile={context['profile_name']}"
    )
    return {
        'success': True,
        'status': 'requested',
        'request_id': request_id,
        'message': (
            'Briefing page opened in the user\'s Chrome. The user must click Begin '
            'Recording, demonstrate the task, save the session map, and generate the '
            'script from the webSlinger website. Re-run list_scripts afterwards to '
            'find the new script; treat the waiting period as a task waiting on a '
            'demonstration, not a failure.'
        ),
    }


# ----------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------

def main():
    global SERVER
    SERVER = WebSlingerMcpServer()
    mcp.run(transport='stdio')


if __name__ == '__main__':
    main()
