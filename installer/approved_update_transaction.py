"""Host-owned native transaction for a release already verified by the worker.

Install only from a trusted local copy. A fetched release cannot replace this
module, set its paths, or supply Python/build instructions to the root process.
"""
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess

import approved_update_sandbox as sandbox
import maintenance as m
import wizard as w

DASHBOARD = ('css/dashboard.css', 'favicon.svg', 'fonts/SAIRA-OFL.txt', 'index.html',
             'js/admin.js', 'js/countries.js', 'js/dashboard.js')
DASHBOARD_PREFIX = 'source/dashboard/'
REFLECTOR_PREFIX = 'source/reflector/'
BUILD_CONFIG = 'source/config/urfd.mk'
FIXED_SOURCE = {'supervisor': 'supervisor/urf-config-supervisor.py',
                'engine': 'supervisor/activation-engine.py',
                **{name: DASHBOARD_PREFIX + name for name in DASHBOARD}}
SHA256 = re.compile(r'[0-9a-f]{64}')
SHA1 = re.compile(r'[0-9a-f]{40}')
MAX_SOURCE = 64 * 1024 * 1024


class Refused(RuntimeError):
    """A pre-write refusal. No installed native files or services were changed."""


def installed_files():
    return m.targets(DASHBOARD)


def _read(path, limit, mode=None, *, replaceable=False):
    m.safe_parents(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        actual = stat.S_IMODE(info.st_mode)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or actual & 0o7022 or (mode is not None and mode != actual)
                or info.st_size > limit
                or (replaceable and (info.st_gid != 0 or os.listxattr(fd)))):
            raise Refused('Unsafe or oversized native update input')
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise Refused('Oversized native update input')
        return data


def _verify(files, expected=None):
    manifest = m.read_native(m.MANIFEST, 0o600, m.native_limit(m.MANIFEST), replaceable=True)
    if expected is not None and hashlib.sha256(manifest).hexdigest() != expected:
        raise Refused('Installed manifest no longer matches the enrolled receipt')
    replaceable = m.payload_paths(files)
    for path, wanted in m.manifest_hashes(manifest, files).items():
        data = m.read_native(path, files[path], m.native_limit(path), replaceable=path in replaceable)
        if hashlib.sha256(data).hexdigest() != wanted:
            raise Refused('Installed software differs from its native manifest')
    operator = {path: m.read_native(path, 0o600, limit) for path, limit in m.operator_paths().items()}
    policy = json.loads(operator[w.STATE / 'health-policy.json'])
    if not isinstance(policy, dict) or policy.get('activation_allowed') is not False:
        raise Refused('Native activation must be disabled before maintenance')
    return manifest, operator


def _raise_refusal(exc):
    if isinstance(exc, Refused):
        raise exc
    if isinstance(exc, BlockingIOError):
        raise Refused('Native configuration transaction is busy') from None
    raise Refused('Native installation or candidate preflight was refused; no software changed') from None


def receipt(*, create_lock=False):
    """Read and validate the exact manifest under the native flock.

    Enrollment may provision the native lock if absent; an update never creates it.
    """
    try:
        with m.locked(create=create_lock):
            manifest, _ = _verify(installed_files())
            return hashlib.sha256(manifest).hexdigest()
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, RecursionError) as exc:
        _raise_refusal(exc)


@contextmanager
def fresh_enrollment_lock():
    """Hold the existing shared lock through fresh enrollment publication."""
    def verify(expected):
        try:
            m.require_no_activation()
            _verify(installed_files(), expected)
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError, RecursionError) as exc:
            _raise_refusal(exc)

    with ExitStack() as stack:
        try:
            stack.enter_context(m.locked(create=False))
        except (OSError, RuntimeError) as exc:
            _raise_refusal(exc)
        yield verify


def inspect_update_recovery(revision, prior_receipt, intended_receipt, backup_basename, backup_digest):
    """Return the actual verified managed receipt without mutating native state.

    The wizard manifest has no Git revision. The caller must bind its proposed
    revision to this result using the trusted attempt journal; this API only
    checks revision syntax. A wholly absent checkpoint permits only the prior
    receipt, not backup discovery or acceptance of a different manifest.
    """
    def valid(pattern, value):
        return isinstance(value, str) and pattern.fullmatch(value) is not None

    if os.geteuid() != 0 or not valid(SHA1, revision) or not valid(SHA256, prior_receipt):
        raise Refused('Exact managed recovery revision and prior receipt are required')
    checkpointed = (intended_receipt, backup_basename, backup_digest) != (None, None, None)
    if checkpointed and not (valid(SHA256, intended_receipt) and intended_receipt != prior_receipt
                             and valid(m.BACKUP_NAME, backup_basename) and valid(SHA256, backup_digest)):
        raise Refused('Exact managed recovery checkpoint is required')
    try:
        with m.locked(create=False):
            files = installed_files()
            manifest, operator = _verify(files)
            actual = hashlib.sha256(manifest).hexdigest()
            if actual != prior_receipt and (not checkpointed or actual != intended_receipt):
                raise Refused('Verified managed receipt does not match the recovery attempt')
            running = m.running_identity()
            m.baseline()
            if checkpointed:
                backup = w.STATE / backup_basename
                index = m.read_native(backup / m.INVENTORY, 0o600, m.MAX_INVENTORY, replaceable=True)
                if hashlib.sha256(index).hexdigest() != backup_digest:
                    raise Refused('Managed backup inventory differs from the recovery checkpoint')
                saved = m.backup_hashes(backup, files)
                protected = {path: hashlib.sha256(data).hexdigest() for path, data in operator.items()}
                managed = m.payload_paths(files)
                protected.update({path: digest for path, digest in m.manifest_hashes(manifest, files).items()
                                  if path not in managed})
                if (saved[m.MANIFEST] != prior_receipt or index != m.inventory_bytes(backup_basename, saved, intended_receipt)
                        or any(saved[path] != digest for path, digest in protected.items())):
                    raise Refused('Managed backup or protected installation bytes differ from the checkpoint')
            m.require_no_activation()
            if _verify(installed_files(), actual) != (manifest, operator) or m.running_identity() != running:
                raise Refused('Managed recovery evidence changed during inspection')
            m.require_unit_contract()
            return actual
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, RecursionError,
            subprocess.SubprocessError) as exc:
        if isinstance(exc, (Refused, BlockingIOError)):
            _raise_refusal(exc)
        raise Refused('Cannot verify managed recovery evidence; no software changed') from None


def check_candidate(candidate):
    """Check the supported layout without materializing or executing the tree."""
    entries = candidate.entries
    dashboard = {name for name in entries if name.startswith(DASHBOARD_PREFIX)}
    required = set(FIXED_SOURCE.values()) | {BUILD_CONFIG, REFLECTOR_PREFIX + 'Makefile'}
    if dashboard != {DASHBOARD_PREFIX + name for name in DASHBOARD} or not required <= entries.keys():
        raise Refused('Candidate requires an unsupported native file layout')


def _reflector_sources(tree, entries, read=_read):
    if not tree.is_absolute() or '..' in tree.parts:
        raise Refused('Invalid worker checkout path')
    sources = {}
    total = 0
    for name in sorted(entries):
        if not name.startswith(REFLECTOR_PREFIX):
            continue
        rel = name.removeprefix(REFLECTOR_PREFIX)
        if (any(not part or part in ('.', '..') for part in rel.split('/'))
                or '\\' in rel or rel in ('urfd', 'inicheck', 'urfd.mk')
                or rel.endswith(('.o', '.d'))):
            raise Refused('Unsupported reflector source path')
        sources[rel] = read(tree / name, MAX_SOURCE - total)
        total += len(sources[rel])
    sources['urfd.mk'] = read(tree / BUILD_CONFIG, MAX_SOURCE - total)
    return sources


def _inputs(tree, candidate):
    check_candidate(candidate)
    sources = _reflector_sources(tree, candidate.entries)
    targets = {'supervisor': w.SUP, 'engine': w.STATE / 'activation-engine.py',
               **{name: w.WEB / name for name in DASHBOARD}}
    payload = {targets[key]: _read(tree / name, 8 * 1024 * 1024) for key, name in FIXED_SOURCE.items()}
    return sources, payload


def apply(tree, worker_fd, candidate, expected_receipt, *, on_prepared=None):
    """Install exact candidate bytes; return the new manifest SHA-256 on success.

    The caller holds worker_fd in-process through result publication. It is
    never inherited by the build/checker. Refused means safe before native
    writes; other exceptions require inspection, even after an attempted rollback.

    The optional trusted callback receives (backup basename, backup inventory
    SHA-256, intended receipt SHA-256) under the INI flock. The private backup
    and its inventory are durable and verified before the callback, which must
    durably publish the checkpoint before any service or software mutation.
    """
    if os.geteuid() != 0 or not isinstance(expected_receipt, str) or not SHA256.fullmatch(expected_receipt):
        raise Refused('An enrolled manifest receipt and root native host are required')
    started = False

    def prepared(backup, digest, intended):
        nonlocal started
        if on_prepared is not None:
            on_prepared(backup, digest, intended)
        started = True

    try:
        os.fstat(worker_fd)
        with m.locked(create=False):
            files = installed_files()
            _verify(files, expected_receipt)
        sources, payload = _inputs(Path(tree), candidate)
        try:
            payload[w.BIN], payload[w.CHECK] = sandbox.build(sources)
        except RuntimeError as exc:
            raise Refused(str(exc)) from None
        with m.locked(create=False):
            files = installed_files()
            manifest, operator = _verify(files, expected_receipt)
            m.baseline()
            try:
                sandbox.check(payload[w.CHECK], operator[w.DATA / 'urfd.ini'])
            except RuntimeError as exc:
                raise Refused(str(exc)) from None
            if _verify(installed_files(), expected_receipt) != (manifest, operator):
                raise Refused('Native configuration changed during preflight')
            return m.install_approved(files, payload, manifest, operator, on_prepared=prepared)
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, RecursionError, subprocess.SubprocessError) as exc:
        if started:
            raise RuntimeError(str(exc) if isinstance(exc, RuntimeError)
                               else 'Native transaction did not complete; inspect the host') from None
        _raise_refusal(exc)
