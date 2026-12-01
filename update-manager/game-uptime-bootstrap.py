#!/usr/bin/env python3
"""Transactional publication of the reviewed #928 bootstrap snapshots."""

from contextlib import contextmanager
import argparse
import ctypes
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import secrets
import select
import re
import shutil
import stat
import subprocess
import sys
import time

if __name__ == "__main__" and not (
        sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode):
    raise SystemExit("Use python3 -I -S -B from independently audited source.")

HERE = Path(__file__).resolve().parent


def _load(filename):
    spec = importlib.util.spec_from_file_location(
        filename.replace("-", "_"), HERE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


stage = _load("game-uptime-bootstrap-stage.py")
legacy = _load("game-uptime-bootstrap-legacy.py")
Blocked = legacy.BootstrapBlocked


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _record(path, payload, *, mode=0o600):
    data = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()
    fd, temporary = _temporary(path)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.link(temporary, path, follow_symlinks=False)
    finally:
        temporary.unlink()
    _sync_dir(path.parent)


def _temporary(path):
    name = path.with_name("." + path.name + "-" + secrets.token_hex(12))
    return os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), name


def _read(path):
    stage._trusted(path)
    if path.stat().st_size > 1048576:
        raise Blocked("bootstrap_record_too_large:" + path.name)
    return json.loads(path.read_bytes())


def _fingerprint(path):
    if not os.path.lexists(path):
        return None
    directory = stat.S_ISDIR(path.lstat().st_mode)
    if directory:
        stage._trusted_tree(path, no_bytecode=True)
    else:
        stage._trusted(path)
    checksum = hashlib.sha256()
    entries = [path, *sorted(path.rglob("*"))] if directory else [path]
    for entry in entries:
        info = entry.lstat()
        digest = None
        if stat.S_ISREG(info.st_mode):
            with entry.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
        record = (str(entry.relative_to(path)), info.st_mode, info.st_uid, info.st_gid, digest)
        checksum.update(json.dumps(record).encode() + b"\n")
    return checksum.hexdigest()


def _durable_copy(source, candidate):
    if source.is_dir():
        shutil.copytree(source, candidate)
        for folder, _, names in os.walk(candidate, topdown=False):
            for name in names:
                _sync_file(Path(folder) / name)
            _sync_dir(folder)
    else:
        stage._copy_file(source, candidate)
        _sync_file(candidate)
    _sync_dir(candidate.parent)
    if _fingerprint(source) != _fingerprint(candidate):
        raise Blocked("bootstrap_stage_copy_mismatch")


def _rename(source, destination):
    if os.path.lexists(destination):
        raise Blocked("bootstrap_destination_changed:" + destination.name)
    os.rename(source, destination)
    _sync_dir(destination.parent)


def _exchange(one, two):
    # Both paths are on the same filesystem. Keep a live name visible even
    # while updating a directory another service may already reference.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(one), -100, os.fsencode(two), 2) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    _sync_dir(one.parent)


class Bootstrap:
    def __init__(self, root, hold, pending, fence, stage_inputs, destinations,
                 *, boot_id, clock=time.time, verify_archived_bundle=None):
        self.root = root
        self.hold = hold
        self.pending = pending
        self.fence = fence
        self.stage_inputs = stage_inputs
        self.destinations = destinations
        self.boot_id = boot_id
        self.clock = clock
        self.verify_archived_bundle = verify_archived_bundle

    def _open(self, role, *, create=False, recover=False):
        request_path = self.root / "request.json"
        if not request_path.exists():
            if not create:
                raise Blocked("bootstrap_prepare_required")
            if self.hold.parent.stat().st_mode & 0o001 == 0:
                raise Blocked("bootstrap_hold_directory_not_searchable")
            if self.pending.parent.stat().st_mode & 0o001 == 0:
                raise Blocked("bootstrap_pending_directory_not_searchable")
            if os.path.lexists(self.pending) or os.path.lexists(self.hold):
                raise Blocked("existing_maintenance_requires_review")
            issued = int(self.clock())
            _record(request_path, {
                "kind": "DSM928LegacyBootstrap", "role": role, "boot": self.boot_id(),
                "transaction_id": secrets.token_hex(16), "issued_at": issued,
                "expires_at": issued + 900,
            })
        request = _read(request_path)
        if (request["role"] != role or request["boot"] != self.boot_id()
                or request["kind"] != "DSM928LegacyBootstrap"):
            raise Blocked("bootstrap_role_or_boot_changed")
        hold = {"kind": "CapivaraDSMNoDrainMaintenanceHold", "schema_version": 1,
                **{key: request[key] for key in ("transaction_id", "issued_at", "expires_at")}}
        terminal = self.root / "terminal.json"
        if terminal.exists():
            return request, hold
        if create and not (self.root / "prepared.json").exists():
            if not os.path.lexists(self.pending):
                _record(self.pending, request)
            if _read(self.pending) != request:
                raise Blocked("bootstrap_pending_ownership_changed")
            if not os.path.lexists(self.hold):
                _record(self.hold, hold, mode=0o644)
        if recover and not os.path.lexists(self.hold) and _read(self.pending) == request:
            _record(self.hold, hold, mode=0o644)
        self._check_gate(request, hold)
        return request, hold

    def _check_gate(self, request, hold):
        if (request["boot"] != self.boot_id() or _read(self.pending) != request
                or _read(self.hold) != hold or stat.S_IMODE(self.hold.stat().st_mode) != 0o644):
            raise Blocked("bootstrap_admission_evidence_changed")

    def _paths(self, name, tx):
        destination = self.destinations[name]
        stage._trusted(destination.parent, directory=True)
        return (destination, destination.with_name("." + destination.name + ".incoming-" + tx),
                destination.with_name("." + destination.name + ".backup-" + tx))

    def _prepare(self, role, request, hold, checkpoint):
        prepared_path = self.root / "prepared.json"
        if prepared_path.exists():
            result = _read(prepared_path)
            if result["witness"] != checkpoint():
                raise Blocked("bootstrap_quiescence_witness_changed")
            return result
        witness = checkpoint()
        sources, proof = self.stage_inputs(role, self.root)
        if sources.keys() != self.destinations.keys():
            raise Blocked("bootstrap_publication_inventory_mismatch")
        entries = {}
        for name, source in sources.items():
            destination, candidate, backup = self._paths(name, request["transaction_id"])
            before, after = _fingerprint(destination), _fingerprint(source)
            if os.path.lexists(backup) or after is None:
                raise Blocked("bootstrap_publication_input_invalid:" + name)
            entries[name] = {"before": before, "after": after}
        staging = self.root / "staging.json"
        plan = {"transaction_id": request["transaction_id"], "entries": entries}
        if staging.exists():
            if _read(staging) != plan:
                raise Blocked("bootstrap_staging_plan_changed")
        else:
            if any(os.path.lexists(self._paths(name, request["transaction_id"])[1])
                   for name in entries):
                raise Blocked("bootstrap_unrecorded_staged_candidate")
            _record(staging, plan)
        for name, source in sources.items():
            _, candidate, _ = self._paths(name, request["transaction_id"])
            before, after = entries[name]["before"], entries[name]["after"]
            if before != after:
                if not os.path.lexists(candidate):
                    _durable_copy(source, candidate)
                if _fingerprint(candidate) != after:
                    raise Blocked("bootstrap_staged_candidate_changed:" + name)
            elif os.path.lexists(candidate):
                raise Blocked("bootstrap_unexpected_unchanged_candidate:" + name)
        self._check_gate(request, hold)
        if checkpoint() != witness:
            raise Blocked("bootstrap_quiescence_witness_changed")
        result = {"entries": entries, "proof": proof, "witness": witness}
        _record(prepared_path, result)
        return result

    def _publication(self, request, prepared, checkpoint, *, rollback):
        if set(prepared["entries"]) != set(self.destinations):
            raise Blocked("bootstrap_publication_inventory_changed")
        names = list(self.destinations)
        for name in reversed(names) if rollback else names:
            checkpoint()
            destination, candidate, backup = self._paths(name, request["transaction_id"])
            entry = prepared["entries"][name]
            before, after = entry["before"], entry["after"]
            state = tuple(_fingerprint(path) for path in (destination, candidate, backup))
            if before == after:
                if state != (before, None, None):
                    raise Blocked("bootstrap_unchanged_entry_drift:" + name)
                continue
            original = (before, after, None)
            exchanged = (after, before, None)
            applied = (after, None, before)
            restoring = (before, None, after)
            if state not in (original, exchanged, applied, restoring):
                raise Blocked("bootstrap_entry_has_unrecorded_state:" + name)
            if rollback:
                if state == applied:
                    if before is None:
                        _rename(destination, candidate)
                    else:
                        _exchange(backup, destination)
                        _rename(backup, candidate)
                elif state == exchanged:
                    _exchange(candidate, destination)
                elif state == restoring:
                    _rename(backup, candidate)
                expected = original
            else:
                if state != original:
                    raise Blocked("bootstrap_apply_entry_not_original:" + name)
                if before is None:
                    _rename(candidate, destination)
                else:
                    _exchange(candidate, destination)
                    _rename(candidate, backup)
                expected = applied
            if tuple(_fingerprint(path) for path in (destination, candidate, backup)) != expected:
                raise Blocked("bootstrap_publication_verification_failed:" + name)
        checkpoint()

    def _release(self, request, hold):
        for path, expected in ((self.hold, hold), (self.pending, request)):
            if os.path.lexists(path):
                if _read(path) != expected:
                    raise Blocked("bootstrap_refuses_to_clear_foreign_marker:" + path.name)
                path.unlink()
                _sync_dir(path.parent)

    def _cancel_staging(self, request, hold, updater):
        """Archive private staging without a remote witness or publication.

        The updater mutex excludes prepare/apply; absence of apply intent
        and unchanged destinations exclude publication. Every candidate
        remains on its original filesystem. A durable cancel intent makes
        the sequence resumable, including interruption after any rename.
        """
        tx = request["transaction_id"]
        if not re.fullmatch(r"[0-9a-f]{32}", tx):
            raise Blocked("bootstrap_cancel_invalid_transaction")
        names = {p.name for p in self.root.iterdir()}
        allowed = {"request.json", "bundle", "supervisor-publication",
                   "staging.json", "cancel-intent.json"}
        if "request.json" not in names or not names <= allowed:
            raise Blocked("bootstrap_cancel_requires_request_only")
        for name in ("bundle", "supervisor-publication"):
            path = self.root / name
            if os.path.lexists(path):
                stage._trusted_tree(path, no_bytecode=True)
        staging = self.root / "staging.json"
        plan = _read(staging) if staging.exists() else None
        if plan is not None and (set(plan) != {"transaction_id", "entries"}
                or plan["transaction_id"] != tx
                or set(plan["entries"]) != set(self.destinations)):
            raise Blocked("bootstrap_cancel_staging_plan_invalid")
        intent = self.root / "cancel-intent.json"
        existing = _read(intent) if intent.exists() else None
        evidence, moves = {}, []
        for name in self.destinations:
            destination, candidate, backup = self._paths(name, tx)
            archived = candidate.with_name(candidate.name + ".cancelled")
            if os.path.lexists(backup):
                raise Blocked("bootstrap_cancel_publication_evidence")
            before = _fingerprint(destination)
            incoming, saved = _fingerprint(candidate), _fingerprint(archived)
            if plan is None:
                if incoming is not None or saved is not None:
                    raise Blocked("bootstrap_cancel_publication_evidence")
            else:
                entry = plan["entries"][name]
                if (set(entry) != {"before", "after"} or entry["before"] != before
                        or entry["after"] is None
                        or (before == entry["after"] and (incoming is not None or saved is not None))
                        or (incoming is not None and incoming != entry["after"])
                        or (saved is not None and saved != entry["after"])):
                    raise Blocked("bootstrap_cancel_staged_state_changed:" + name)
            if saved is not None and (existing is None or incoming is not None):
                raise Blocked("bootstrap_cancel_archive_conflict:" + name)
            evidence[name] = {"before": before,
                              "candidate": incoming if incoming is not None else saved}
            if incoming is not None:
                moves.append((candidate, archived))
        record = {"transaction_id": tx, "entries": evidence}
        if existing is not None and existing != record:
            raise Blocked("bootstrap_cancel_intent_changed")
        # Preserve the request-only fast path used by earlier versions.
        if names != {"request.json"} and existing is None:
            _record(intent, record)
        for candidate, archived in moves:
            updater()
            self._check_gate(request, hold)
            _rename(candidate, archived)
        for name, entry in evidence.items():
            destination, candidate, backup = self._paths(name, tx)
            archived = candidate.with_name(candidate.name + ".cancelled")
            if (_fingerprint(destination) != entry["before"]
                    or os.path.lexists(candidate) or os.path.lexists(backup)
                    or _fingerprint(archived) != entry["candidate"]):
                raise Blocked("bootstrap_cancel_postcheck_failed:" + name)

    def _verify_cancelled_archive(self, request):
        tx = request["transaction_id"]
        names = {p.name for p in self.root.iterdir()}
        if names == {"request.json", "terminal.json"}:
            entries = {name: {"candidate": None} for name in self.destinations}
        else:
            if not {"request.json", "terminal.json", "cancel-intent.json"} <= names or not names <= {
                    "request.json", "terminal.json", "cancel-intent.json",
                    "staging.json", "bundle", "supervisor-publication"}:
                raise Blocked("bootstrap_cancelled_archive_unverified")
            intent = _read(self.root / "cancel-intent.json")
            if (set(intent) != {"transaction_id", "entries"}
                    or intent["transaction_id"] != tx
                    or set(intent["entries"]) != set(self.destinations)):
                raise Blocked("bootstrap_cancelled_archive_unverified")
            entries = intent["entries"]
            for name in ("bundle", "supervisor-publication"):
                if (self.root / name).exists():
                    stage._trusted_tree(self.root / name, no_bytecode=True)
        for name in self.destinations:
            _, incoming, backup = self._paths(name, tx)
            if (os.path.lexists(incoming) or os.path.lexists(backup)
                    or _fingerprint(incoming.with_name(incoming.name + ".cancelled"))
                    != entries[name]["candidate"]):
                raise Blocked("bootstrap_cancel_publication_evidence")

    def _verify_recovered_archive(self, request):
        tx = request["transaction_id"]
        names = {path.name for path in self.root.iterdir()}
        required = {"request.json", "staging.json", "prepared.json", "terminal.json"}
        if names == {"request.json", "terminal.json"}:
            self._verify_cancelled_archive(request)
            return
        if not required <= names <= required | {"apply.json", "bundle", "supervisor-publication"}:
            raise Blocked("bootstrap_recovered_journal_inventory_invalid")
        prepared = _read(self.root / "prepared.json")
        staging = _read(self.root / "staging.json")
        if (set(prepared) != {"entries", "proof", "witness"}
                or not isinstance(prepared["proof"], dict) or not prepared["proof"]
                or not isinstance(prepared["witness"], dict) or not prepared["witness"]
                or staging != {"transaction_id": tx, "entries": prepared["entries"]}
                or set(prepared["entries"]) != set(self.destinations)):
            raise Blocked("bootstrap_recovered_preparation_unverified")
        remote = prepared["witness"].get("remote", {})
        if not isinstance(remote, dict) or any(
                not isinstance(receipt, dict)
                or set(receipt) != {"agent_id", "transaction_id", "proof", "witness_sha256", "expires_at"}
                or receipt["agent_id"] != agent or receipt["proof"] != prepared["proof"]
                or not re.fullmatch(r"[0-9a-f]{32}", str(receipt["transaction_id"]))
                or not re.fullmatch(r"[0-9a-f]{64}", str(receipt["witness_sha256"]))
                or type(receipt["expires_at"]) is not int
                for agent, receipt in remote.items()):
            raise Blocked("bootstrap_recovered_remote_receipt_invalid")
        if "apply.json" in names and _read(self.root / "apply.json") != request:
            raise Blocked("bootstrap_apply_intent_changed")
        for name in ("bundle", "supervisor-publication"):
            if name in names:
                stage._trusted_tree(self.root / name, no_bytecode=True)
        if self.verify_archived_bundle is not None:
            self.verify_archived_bundle(self.root, prepared)
        for name, entry in prepared["entries"].items():
            destination, candidate, backup = self._paths(name, tx)
            if set(entry) != {"before", "after"} or not entry["after"]:
                raise Blocked("bootstrap_recovered_entry_invalid:" + name)
            expected = None if entry["before"] == entry["after"] else entry["after"]
            if (_fingerprint(destination) != entry["before"]
                    or _fingerprint(candidate) != expected or os.path.lexists(backup)
                    or os.path.lexists(candidate.with_name(candidate.name + ".cancelled"))):
                raise Blocked("bootstrap_recovered_entry_changed:" + name)

    def _rotate_terminal(self, role, updater):
        terminal = _read(self.root / "terminal.json")
        phase = terminal.get("phase")
        if phase not in ("cancelled", "recovered"):
            raise Blocked("bootstrap_already_terminal")
        request = _read(self.root / "request.json")
        tx = request["transaction_id"]
        expected = {"phase": phase, "transaction_id": tx, "live_no_drain_authorized": False}
        if phase == "cancelled":
            expected["publication_performed"] = False
        if (not re.fullmatch(r"[0-9a-f]{32}", tx) or request["role"] != role
                or request["kind"] != "DSM928LegacyBootstrap" or terminal != expected
                or terminal["live_no_drain_authorized"] is not False
                or (phase == "cancelled" and terminal["publication_performed"] is not False)
                or any(os.path.lexists(path) for path in (
                    self.hold, self.pending,
                    *(self.pending.parent / name for name in (
                        "no-drain-release-binding.json", "no-drain-agent-inventory.json"))))):
            raise Blocked("bootstrap_terminal_archive_unverified")
        if phase == "recovered":
            self._verify_recovered_archive(request)
        else:
            self._verify_cancelled_archive(request)
        updater()
        _rename(self.root, self.root.with_name(self.root.name + "-" + phase + "-" + tx))
        self.root.mkdir(mode=0o700)
        _sync_dir(self.root.parent)

    @contextmanager
    def _drained(self, wait, *, abandon, request, hold, updater):
        try:
            with self.fence.drained(wait) as observe:
                yield observe
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
            if abandon and {path.name for path in self.root.iterdir()} == {"request.json"}:
                updater()
                self._check_gate(request, hold)
                self._cancel_staging(request, hold, updater)
                _record(self.root / "terminal.json", {
                    "phase": "cancelled", "transaction_id": request["transaction_id"],
                    "publication_performed": False, "live_no_drain_authorized": False,
                })
                self._release(request, hold)
            raise

    def run(self, role, phase, *, wait=0):
        with self.fence.update_mutex() as updater:
            if phase == "prepare" and os.path.lexists(self.root / "terminal.json"):
                self._rotate_terminal(role, updater)
            fresh = phase == "prepare" and not os.path.lexists(self.root / "request.json")
            if fresh:
                self.fence.check_ready()
            request, hold = self._open(role, create=phase == "prepare", recover=phase in ("recover", "cancel"))
            terminal = self.root / "terminal.json"
            if terminal.exists():
                if phase not in ("recover", "cancel") or (phase == "cancel" and _read(terminal).get("phase") != "cancelled"):
                    raise Blocked("bootstrap_already_terminal")
                result = _read(terminal)
                updater()
                self._release(request, hold)
                return result

            # Cancel only before prepared/apply intent; preserve private
            # staging and never publish or roll back a live destination here.
            if phase == "cancel":
                updater()
                self._check_gate(request, hold)
                self._cancel_staging(request, hold, updater)
                updater()
                self._check_gate(request, hold)
                result = {"phase": "cancelled", "transaction_id": request["transaction_id"],
                          "publication_performed": False, "live_no_drain_authorized": False}
                _record(terminal, result)
                updater()
                self._release(request, hold)
                return result

            if (self.root / "cancel-intent.json").exists():
                raise Blocked("bootstrap_cancel_in_progress_resume_cancel")
            with self._drained(wait, abandon=fresh, request=request, hold=hold,
                               updater=updater) as observe:
                def checkpoint():
                    updater_identity = updater()
                    self._check_gate(request, hold)
                    # Normalize tuples returned by the existing inventories.
                    witness = observe()
                    witness["updater_lock"] = updater_identity
                    if phase in ("prepare", "apply") and any(
                            item["expires_at"] <= self.clock()
                            for item in witness.get("remote", {}).values()):
                        raise Blocked("standalone_bootstrap_prepare_expired")
                    return json.loads(json.dumps(witness, sort_keys=True))

                prepared_path = self.root / "prepared.json"
                intent = self.root / "apply.json"
                if phase == "prepare":
                    if intent.exists() or not request["issued_at"] <= self.clock() < request["expires_at"]:
                        raise Blocked("bootstrap_apply_intent_or_expired_prepare")
                    self._prepare(role, request, hold, checkpoint)
                    return {"phase": "prepared", "transaction_id": request["transaction_id"],
                            "live_no_drain_authorized": False}

                if phase == "apply" and (not prepared_path.exists() or intent.exists()):
                    raise Blocked("bootstrap_apply_requires_fresh_prepare")

                if prepared_path.exists():
                    prepared = _read(prepared_path)

                    def pinned_checkpoint():
                        if phase == "apply" and not request["issued_at"] <= self.clock() < request["expires_at"]:
                            raise Blocked("bootstrap_apply_window_expired")
                        if checkpoint() != prepared["witness"]:
                            raise Blocked("bootstrap_quiescence_witness_changed")

                    pinned_checkpoint()
                    if phase == "apply":
                        _record(intent, request)
                        self._publication(request, prepared, pinned_checkpoint, rollback=False)
                    elif intent.exists():
                        if _read(intent) != request:
                            raise Blocked("bootstrap_apply_intent_changed")
                        self._publication(request, prepared, pinned_checkpoint, rollback=True)
                elif intent.exists():
                    raise Blocked("bootstrap_prepared_record_missing")
                else:
                    checkpoint()

                result = {"phase": "applied" if phase == "apply" else "recovered",
                          "transaction_id": request["transaction_id"],
                          "live_no_drain_authorized": False}
                _record(terminal, result)
                updater()
                self._release(request, hold)
                return result


    def serve_witness(self, ssh, protocol):
        raw = ssh._root_file(ssh.LOCAL_ID, 192)
        agent = raw.decode("ascii").removesuffix("\n")
        config = Path("/etc/capivara-agent/agent.json")
        actual = self.fence.scope._mutator_bytes(config)[0]
        if (not ssh._ID.fullmatch(agent) or raw != (agent + "\n").encode("ascii")
                or json.loads(actual).get("agent_id") != agent):
            raise Blocked("standalone_bootstrap_identity_mismatch")
        with self.fence.update_mutex() as updater:
            request, hold = self._open("agent")
            prepared = _read(self.root / "prepared.json")
            if (self.root / "apply.json").exists() or (self.root / "terminal.json").exists():
                raise Blocked("standalone_bootstrap_prepare_not_retained")
            with self.fence.drained(5) as observe:
                protocol._session_write(1, {
                    "protocol": "dsm928-bootstrap-witness-v1",
                    "status": "authenticated_endpoint_ready", "agent_id": agent,
                    "live_no_drain_authorized": False,
                }, time.monotonic() + 5)
                while select.select([0], [], [], 120)[0]:
                    try:
                        message = protocol._session_read(0, time.monotonic() + 5)
                    except protocol.HoldPreparationBlocked as exc:
                        if str(exc) == "agent_session_disconnected":
                            return
                        raise
                    challenge = message.get("challenge")
                    if (set(message) != {"challenge"} or type(challenge) is not str
                            or not re.fullmatch(r"[0-9a-f]{32}", challenge)):
                        raise Blocked("invalid_bootstrap_witness_challenge")
                    updater_identity = updater()
                    self._check_gate(request, hold)
                    evidence = observe()
                    evidence["updater_lock"] = updater_identity
                    witness = json.dumps(evidence, sort_keys=True)
                    if json.loads(witness) != prepared["witness"]:
                        raise Blocked("standalone_bootstrap_witness_changed")
                    protocol._session_write(1, {
                        "challenge": challenge, "agent_id": agent,
                        "transaction_id": request["transaction_id"], "proof": prepared["proof"],
                        "witness_sha256": hashlib.sha256(witness.encode()).hexdigest(),
                        "expires_at": request["expires_at"],
                    }, time.monotonic() + 5)


def _verified_reference(review, role):
    reference = legacy.STATE / ("bootstrap-legacy-" + role)
    version, commit = legacy.LEGACY[role]
    stage._trusted_tree(reference, no_bytecode=True)
    proof = review._verify_fixed_artifact(reference / "payload", reference)
    if (proof["verified_release_commit"] != commit
            or (reference / "payload/version").read_text().strip() != version):
        raise Blocked("unsupported_legacy_release")
    root = legacy.CONTROLLER if role == "controller" else legacy.AGENT
    stage._trusted(root, directory=True)
    marker = root / ("version" if role == "controller" else "VERSION")
    stage._trusted(marker)
    if marker.read_text().strip() != version:
        raise Blocked("installed_legacy_version_mismatch")
    return reference


@contextmanager
def _installed_runtime():
    runtime = HERE.parent / "agents/linux/runtime"
    stage._trusted_tree(runtime, no_bytecode=True)
    sys.path.insert(0, str(runtime))
    try:
        import game_uptime_hold_coordinator as coordinator
        import game_uptime_privileged_flock as privileged
        import game_uptime_finalization_flock as finalization
        import game_uptime_ssh_transport as ssh
        yield (_load("game-uptime-local-scope-lease.py"),
               _load("game-uptime-live-daemon-identity.py"),
               coordinator, privileged, finalization, ssh)
    finally:
        sys.path.remove(str(runtime))


def _previous_terminal_phase(work, role):
    request = _read(work / "request.json")
    terminal = _read(work / "terminal.json")
    phase = terminal.get("phase")
    if (request.get("role") != role
            or request.get("kind") != "DSM928LegacyBootstrap"
            or not re.fullmatch(r"[0-9a-f]{32}", str(request.get("transaction_id")))
            or terminal.get("transaction_id") != request["transaction_id"]
            or terminal.get("live_no_drain_authorized") is not False
            or phase not in ("applied", "recovered", "cancelled")
            or (phase == "cancelled" and terminal.get("publication_performed") is not False)):
        raise Blocked("previous_bootstrap_terminal_unverified")
    return phase


def _publication_layout(role, phase):
    work = legacy.STATE / ("bootstrap-" + role)
    destinations = {"agent": legacy.LIBEXEC / "capivara-dsm-928-agent"}
    if role == "agent" and os.path.lexists(work):
        stage._trusted(work, directory=True)
        terminal = work / "terminal.json"
        refresh = work.with_name("bootstrap-agent-hybrid-refresh")
        if (terminal.exists() and _previous_terminal_phase(work, role) == "applied"
                and (phase == "prepare" or os.path.lexists(refresh))):
            # An applied standalone still needs a new witness for the exact
            # signed archive used to repair the Controller publication.
            return refresh, destinations
    if role == "controller":
        legacy_destinations = {
            "updater": legacy.LIBEXEC / "capivara-dsm-928-updater",
            "installed-baseline": legacy.STATE / "installed-baseline",
            "supervisor-versions": legacy.STATE / "supervisor-versions",
        }
        destinations.update(legacy_destinations)
        if os.path.lexists(work):
            stage._trusted(work, directory=True)
            records = ("prepared.json", "staging.json", "cancel-intent.json")
            old_inventory = any(
                set(_read(work / name)["entries"]) == set(legacy_destinations)
                for name in records if (work / name).exists())
            if old_inventory:
                terminal = work / "terminal.json"
                repair = work.with_name("bootstrap-controller-hybrid")
                if terminal.exists() and (phase == "prepare" or repair.exists()):
                    # Keep the prior publication and its backups for audit.
                    # A fresh transaction will acquire the normal mutex and
                    # holds before touching any destination.
                    _previous_terminal_phase(work, role)
                    work = repair
                elif phase in ("recover", "cancel"):
                    destinations = legacy_destinations
                else:
                    raise Blocked("recover_legacy_bootstrap_before_hybrid_publication")
    return work, destinations


def _provision_locks(fence):
    fence.privileged.provision_privileged_helper_lock()
    fence.finalization.provision_finalization_lock()
    if fence.role == "controller":
        # Run the official provisioner from the already authenticated rc.12
        # reference, under the same account contract as its installed units.
        user = fence.identity._systemd_status("dsm-dashboard.service")["User"]
        group = fence.scope._systemd_read(
            "show", "dsm-dashboard.service", "--property=Group", "--value").strip()
        worker = fence.identity._systemd_status("dsm-dashboard-worker.service")
        worker_group = fence.scope._systemd_read(
            "show", "dsm-dashboard-worker.service", "--property=Group", "--value").strip()
        if (not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user) or user == "root"
                or worker["User"] != user or not group or worker_group != group):
            raise Blocked("controller_worker_account_mismatch")
        script = fence.reference / "dashboard/workers/prepare_maintenance_worker_locks.py"
        argv = ("/usr/bin/python3", "-E", "-s", "-B", str(script),
                "--user", user, "--group", group)
        for extra in (("--controller-only",), ()):
            subprocess.run((*argv, *extra), check=True, timeout=15, cwd="/")


def _install_agent_bytecode_policy(fence):
    manifest = fence.scope._mutator_bytes(legacy.AGENT / "manifest.json", owner=0)[0]
    if hashlib.sha256(manifest).hexdigest() != legacy.AGENT_MANIFEST_SHA256:
        raise Blocked("unsupported_standalone_rc9_package_manifest")
    package = json.loads(manifest)["files"]
    fence.coordinator._check_installed_systemd_work()
    stage._trusted(legacy.UNITS, directory=True)
    changes = []
    for name in legacy.AGENT_BYTECODE_UNITS:
        expected = (fence.reference / "agents/linux/services" / name).read_bytes()
        if hashlib.sha256(expected).hexdigest() != package["services/" + name]["sha256"]:
            raise Blocked("standalone_unit_contract_differs_from_rc9:" + name)
        if fence.scope._mutator_bytes(legacy.UNITS / name, owner=0)[0] != expected:
            raise Blocked("standalone_installed_unit_changed:" + name)
        content = legacy.bytecode_dropin(expected)
        folder = legacy.UNITS / (name + ".d")
        path = folder / legacy.BYTECODE_DROPIN
        if os.path.lexists(folder):
            stage._trusted(folder, directory=True)
            if any(item != path for item in folder.iterdir()):
                raise Blocked("unreviewed_rc9_bytecode_dropin_directory:" + name)
        unit = name.replace("@.", "@dsm928-probe.")
        effective = fence.scope._systemd_read("show", unit, "--property=DropInPaths", "--value")
        if effective.strip() not in ("", str(path)):
            raise Blocked("unreviewed_rc9_bytecode_dropins:" + name)
        if os.path.lexists(path):
            if fence.scope._mutator_bytes(path, owner=0)[0] != content:
                raise Blocked("unverified_rc9_bytecode_unit:" + name)
        changes.append((path, content, expected))
    for path, content, _ in changes:
        path.parent.mkdir(mode=0o755, exist_ok=True)
        stage._trusted(path.parent, directory=True)
        if not os.path.lexists(path):
            fd, temporary = _temporary(path)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fchmod(stream.fileno(), 0o644)
                    os.fsync(stream.fileno())
                _rename(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
            _sync_dir(path.parent.parent)
    subprocess.run(("/usr/bin/systemctl", "daemon-reload"), check=True, timeout=30)
    for path, _, expected in changes:
        fence._bytecode_unit(path.parent.name.removesuffix(".d"), expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "apply", "recover", "cancel", "admin-topology", "install-admin-gate", "witness",
                                          "check-ready", "provision-locks", "install-bytecode-policy"))
    parser.add_argument("role", choices=legacy.LEGACY)
    args = parser.parse_args()
    if os.geteuid() != 0 or not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        parser.exit(2, "Use root and python3 -I -S -B from independently audited source.\n")
    os.environ.clear()
    os.environ.update(PATH="/usr/bin:/bin", LANG="C.UTF-8")
    try:
        for root in (HERE, legacy.STATE, legacy.LIBEXEC):
            for path in (*reversed(root.parents), root):
                stage._trusted(path, directory=True)
        if args.phase == "install-admin-gate":
            for path in (legacy.POLICY.parent.parent, legacy.POLICY.parent):
                stage._trusted(path, directory=True)
            stage._trusted(legacy.POLICY_SOURCE)
            if not os.path.lexists(legacy.POLICY):
                stage._copy_file(legacy.POLICY_SOURCE, legacy.POLICY, mode=0o644)
                _sync_file(legacy.POLICY)
                _sync_dir(legacy.POLICY.parent)
            stage._trusted(legacy.POLICY)
            if legacy.POLICY.read_bytes() != legacy.POLICY_SOURCE.read_bytes():
                raise Blocked("independent_systemd_admission_policy_differs")
            return 0
        review = _load("game-uptime-operational-release-review.py")
        reference = _verified_reference(review, args.role)
        with _installed_runtime() as modules:
            proof = (None if args.phase in ("admin-topology", "witness", "check-ready",
                                              "provision-locks", "install-bytecode-policy")
                     else review.verify_reviewed_artifact(stage.REVIEWED / "payload"))
            fence = legacy.InstalledFence(args.role, modules, reference, proof)
            if args.phase == "admin-topology":
                if args.role != "controller":
                    raise Blocked("topology_requires_legacy_controller")
                import game_uptime_maintenance_hold as hold

                relative = Path("systemd/controller-service-topology.sh")
                with fence.privileged.shared_privileged_helper_lock(enabled=True):
                    if hold.observe()["active"] is not False:
                        raise Blocked("administrative_topology_admission_closed")
                    if (fence.scope._mutator_bytes(legacy.CONTROLLER / relative)[0]
                            != fence.scope._mutator_bytes(reference / "payload" / relative, owner=0)[0]):
                        raise Blocked("administrative_topology_source_changed")
                    return subprocess.run(("/bin/bash", str(legacy.CONTROLLER / relative)),
                                          check=False, cwd="/").returncode

            fence.verify_policy_file()
            if args.phase == "check-ready":
                fence.check_ready()
                print(json.dumps({"phase": "ready_for_attempt", "live_no_drain_authorized": False}))
                return 0
            if args.phase == "install-bytecode-policy" and args.role != "agent":
                raise Blocked("bytecode_policy_requires_legacy_agent")
            if args.phase in ("prepare", "provision-locks", "install-bytecode-policy"):
                with fence.update_mutex():
                    _provision_locks(fence)
                    if args.phase == "install-bytecode-policy":
                        modules[0]._require_absent(
                            modules[2].HOLD_PATH, modules[2].PENDING_PATH,
                            legacy.STATE / "no-drain-release-binding.json",
                            legacy.STATE / "no-drain-agent-inventory.json")
                        with (fence.finalization.exclusive_finalization_lock(wait_seconds=0),
                              fence.privileged.exclusive_privileged_helper_lock()):
                            _install_agent_bytecode_policy(fence)
                if args.phase != "prepare":
                    print(json.dumps({"phase": args.phase, "live_no_drain_authorized": False}))
                    return 0
            stage._trusted(legacy.RUNTIME, directory=True)
            work, destinations = _publication_layout(args.role, args.phase)
            if args.phase == "prepare":
                work.mkdir(mode=0o700, exist_ok=True)
                _sync_dir(work.parent)
            stage._trusted(work, directory=True)
            if stat.S_IMODE(work.stat().st_mode) != 0o700:
                raise Blocked("bootstrap_transaction_storage_not_private")

            def stage_inputs(role, root):
                version = (stage.REVIEWED / "payload/version").read_text().strip()
                bundle = root / "bundle"
                bundle.mkdir(mode=0o700, exist_ok=True)
                if not any(bundle.iterdir()):
                    stage._stage_bundle(stage.REVIEWED, bundle, version=version,
                                        commit=proof["verified_release_commit"],
                                        digest=proof["verified_archive_sha256"])
                else:
                    # A partially staged or unverified bundle stays private.
                    stage._trusted_tree(bundle, no_bytecode=True)
                verification = review._verify_fixed_artifact(
                    bundle / "installed-baseline/payload", bundle / "installed-baseline")
                if verification != proof:
                    raise Blocked("staged_bootstrap_package_mismatch")
                payload = bundle / "installed-baseline/payload"
                for name in ("agents", "dashboard", "systemd", "update-manager"):
                    if _fingerprint(bundle / "updater" / name) != _fingerprint(payload / name):
                        raise Blocked("staged_updater_snapshot_mismatch:" + name)
                for name in stage.MODULES:
                    if ((bundle / "agent" / name).read_bytes()
                            != (payload / "agents/linux/runtime" / name).read_bytes()):
                        raise Blocked("staged_agent_snapshot_mismatch:" + name)
                if set(path.name for path in (bundle / "agent").iterdir()) != set(stage.MODULES):
                    raise Blocked("staged_agent_snapshot_inventory_changed")
                sources = {name: bundle / name for name in destinations}
                if role == "controller":
                    previous_baseline = destinations["installed-baseline"]
                    sources["installed-baseline"] = reference
                    if os.path.lexists(previous_baseline):
                        stage._trusted_tree(previous_baseline, no_bytecode=True)
                        installed_proof = review._verify_fixed_artifact(
                            previous_baseline / "payload", previous_baseline)
                        if installed_proof != review._verify_fixed_artifact(reference / "payload", reference):
                            raise Blocked("existing_installed_baseline_mismatch")
                        sources["installed-baseline"] = previous_baseline
                    versions = root / "supervisor-publication"
                    if not versions.exists():
                        previous = destinations["supervisor-versions"]
                        if os.path.lexists(previous):
                            stage._trusted_tree(previous, no_bytecode=True)
                            shutil.copytree(previous, versions)
                        else:
                            versions.mkdir(mode=0o755)
                        supervisor = _load("game-uptime-supervisor-stage.py")
                        source = payload / "agents/linux/runtime/console_supervisor.py"
                        digest = hashlib.sha256(source.read_bytes()).hexdigest()
                        supervisor.stage_supervisor(source, versions, expected_sha256=digest)
                        pin = versions / "active-pin.json"
                        if pin.exists():
                            stage._trusted(pin)
                            pin.unlink()
                        _record(pin, {"sha256": digest}, mode=0o644)
                    source = payload / "agents/linux/runtime/console_supervisor.py"
                    digest = hashlib.sha256(source.read_bytes()).hexdigest()
                    if (_read(versions / "active-pin.json") != {"sha256": digest}
                            or hashlib.sha256((versions / ("console-supervisor-" + digest + ".py"))
                                              .read_bytes()).hexdigest() != digest):
                        raise Blocked("staged_supervisor_pin_mismatch")
                    sources["supervisor-versions"] = versions
                return sources, proof

            def verify_archived_bundle(root, prepared):
                baseline = root / "bundle/installed-baseline"
                if review._verify_fixed_artifact(baseline / "payload", baseline) != prepared["proof"]:
                    raise Blocked("bootstrap_recovered_signed_artifact_changed")

            coordinator = Bootstrap(
                work, modules[2].HOLD_PATH, modules[2].PENDING_PATH,
                fence, stage_inputs, destinations,
                verify_archived_bundle=verify_archived_bundle,
                boot_id=lambda: Path("/proc/sys/kernel/random/boot_id").read_text().strip())
            if args.phase == "witness":
                if args.role != "agent":
                    raise Blocked("bootstrap_witness_requires_standalone_agent")
                coordinator.serve_witness(modules[-1], modules[2])
                return 0
            if args.phase == "apply" and _read(work / "prepared.json")["proof"] != proof:
                raise Blocked("reviewed_bootstrap_artifact_changed")
            result = coordinator.run(args.role, args.phase, wait=45 if args.phase == "prepare" else (5 if args.role == "agent" else 0))
            print(json.dumps(result, sort_keys=True))
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        parser.exit(2, str(exc) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
