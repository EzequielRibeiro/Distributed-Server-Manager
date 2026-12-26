"""Protected host sources and service-private mount targets for Linux DayZ mods."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_POOL_DIRECTORY = ".capivara-dayz-mods"
_OWNER = 0
_GENERATION = re.compile(r"[a-f0-9]{64}")
_WORKSHOP_ID = re.compile(r"[1-9][0-9]{0,19}")


class ProjectionUnavailable(RuntimeError):
    pass


def is_dayz(spec):
    return str(spec.get("game_id") or "").strip().lower() == "dayz"


def _prefix(spec):
    instance_id = str(spec["instance_id"])
    if instance_id in {".", "..", _POOL_DIRECTORY} or not re.fullmatch(r"[A-Za-z0-9._-]{1,191}", instance_id):
        raise ValueError("unsafe DayZ projection instance ID")
    return f"@dsm-{instance_id}-"


def _mount_name(value):
    # systemd splits mount specifications on colons and expands percent
    # specifiers. Do not pass either syntax through from Workshop content.
    if not value or value in {".", ".."} or any(
        char in '/:%"\\' or ord(char) < 32 or ord(char) == 127 for char in value
    ):
        raise ValueError("unsafe DayZ projection mount name")
    return value


def _state_root(spec):
    state = Path(str(spec.get("instance_state_root") or ""))
    if not state.is_absolute() or state.name != spec["instance_id"]:
        raise ValueError("invalid DayZ projection state root")
    for part in state.parts[1:]:
        _mount_name(part)
    return state


def projection_root(spec):
    state = _state_root(spec)
    return state.parent / _POOL_DIRECTORY / state.name


def workshop_aliases(spec):
    if not is_dayz(spec):
        return {}
    aliases = spec.get("content_dayz_mod_aliases", [])
    if not isinstance(aliases, list) or len(aliases) > 128:
        raise ValueError("invalid DayZ Workshop alias list")
    if not aliases:
        return {}
    state = _state_root(spec)
    working = Path(str(spec["working_directory"]))
    prefix = _prefix(spec)
    result = {}
    for item in aliases:
        if not isinstance(item, dict) or not isinstance(item.get("alias"), str):
            raise ValueError("invalid DayZ Workshop alias")
        alias = item["alias"]
        workshop_id = alias.removeprefix(prefix)
        if not alias.startswith(prefix) or not _WORKSHOP_ID.fullmatch(workshop_id) or alias in result:
            raise ValueError("invalid or duplicate DayZ Workshop alias")
        source = state / "content" / "workshop" / f"steam-workshop:{workshop_id}"
        if item.get("source") != str(source) or item.get("target") != str(working / alias):
            raise ValueError("DayZ Workshop alias is outside its canonical location")
        result[alias] = source
    return result


@contextmanager
def _directory(path, *, dir_fd=None):
    fd = os.open(path, _DIRECTORY, dir_fd=dir_fd)
    try:
        yield fd
    finally:
        os.close(fd)


def _safe_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != _OWNER or info.st_mode & 0o022:
        raise RuntimeError(f"unsafe DayZ projection directory: {path}")


def _make_directory(path, mode):
    try:
        path.mkdir(mode=mode)
    except FileExistsError:
        pass
    else:
        path.chmod(mode)
    _safe_directory(path)
    if stat.S_IMODE(path.lstat().st_mode) != mode:
        raise RuntimeError(f"unexpected DayZ projection directory mode: {path}")


def _check_pool(pool, agent_uid):
    # An intact leaf is insufficient if the runtime can replace an ancestor.
    runtime = pool.parent
    # The Hybrid root helper's service environment identifies the canonical
    # storage pool. Its installer deliberately leaves runtime/ root-owned
    # and sticky/group-writable for service-owned siblings of the private pool.
    hybrid = (
        pool.name == "hybrid-instance-storage"
        and runtime.name == "runtime"
        and Path(os.environ.get("CAPIVARA_AGENT_ROOT", "")) == runtime.parent / "agents/linux"
        and Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR", "")) == runtime / "hybrid-agent-state"
    )
    owners = {_OWNER} if hybrid else {_OWNER, agent_uid}
    for path in (Path("/"), *reversed(pool.parents[:-1]), pool):
        info = path.lstat()
        # Sticky, root-owned runtime/ cannot have its root-owned pool
        # replaced by the service. No other writable ancestor is admitted.
        protected_runtime = (
            hybrid and path == runtime and stat.S_IMODE(info.st_mode) == 0o1775
        )
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in owners
                or (info.st_mode & 0o022 and not protected_runtime)):
            raise RuntimeError(f"unsafe DayZ projection storage ancestor: {path}")
    _safe_directory(pool)


def _provider_entry(info, agent_uid):
    if info.st_uid != agent_uid or info.st_mode & 0o022:
        raise RuntimeError("DayZ Workshop payload is not protected Agent content")


def _inventory(fd, destination, agent_uid, digest, *, top=False):
    names = sorted(os.listdir(fd))
    layout = {}
    addons = [name for name in names if name.casefold() == "addons"]
    if top and "addons" in addons:
        lower = os.stat("addons", dir_fd=fd, follow_symlinks=False)
        if stat.S_ISLNK(lower.st_mode):
            link = os.readlink("addons", dir_fd=fd)
            if len(addons) != 2 or link not in addons or link == "addons":
                raise RuntimeError("unsafe DayZ addons case alias")
            names.remove("addons")
            addons.remove("addons")
    if top and len(addons) > 1:
        raise RuntimeError("ambiguous DayZ addons directory casing")

    for name in names:
        target_name = name
        if top:
            target_name = "addons" if name in addons else _mount_name(name)
        target = destination / target_name
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        _provider_entry(info, agent_uid)
        directory = stat.S_ISDIR(info.st_mode)
        if not directory and (not stat.S_ISREG(info.st_mode) or (top and name in addons)):
            raise RuntimeError("DayZ Workshop payload contains an unsafe entry")
        digest.update(json.dumps([target_name, info.st_dev, info.st_ino, info.st_mode,
                                  info.st_size, info.st_mtime_ns]).encode())
        if directory:
            with _directory(name, dir_fd=fd) as child:
                pinned = os.fstat(child)
                if (info.st_dev, info.st_ino) != (pinned.st_dev, pinned.st_ino):
                    raise RuntimeError("DayZ Workshop directory changed during projection")
                target.mkdir(mode=0o755)
                target.chmod(0o755)
                _inventory(child, target, agent_uid, digest)
        else:
            # Preserve ownership and ACLs. A hardlink from the private source
            # tree pins the inode without copying multi-gigabyte PBOs.
            os.link(name, target, src_dir_fd=fd, follow_symlinks=False)
            pinned = target.lstat()
            if (info.st_dev, info.st_ino) != (pinned.st_dev, pinned.st_ino):
                raise RuntimeError("DayZ Workshop file changed during projection")
        if top:
            layout[target_name] = directory

    if top and addons and addons[0] != "addons" and "addons" not in os.listdir(fd):
        # Backup/restore recognizes this exact relative alias in canonical
        # content. The runtime mount sources do not use the symlink.
        try:
            os.symlink(addons[0], "addons", dir_fd=fd, target_is_directory=True)
        except FileExistsError as exc:
            raise RuntimeError("DayZ addons case alias changed during projection") from exc
    return layout


def _read_manifest(root):
    for path in (root.parent, root):
        _safe_directory(path)
    fd = os.open(root / "current.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != _OWNER or info.st_mode & 0o022
                or info.st_nlink != 1 or info.st_size > 1024 * 1024):
            raise RuntimeError("unsafe DayZ projection manifest")
        generation, layout = json.load(stream)
    if not isinstance(generation, str) or not _GENERATION.fullmatch(generation) or not isinstance(layout, dict):
        raise RuntimeError("invalid DayZ projection manifest")
    return generation, layout


def mount_entries(spec):
    """Return validated, colon-free source/target pairs for the owned unit."""
    aliases = workshop_aliases(spec)
    if not aliases:
        return []
    root = projection_root(spec)
    try:
        generation, layout = _read_manifest(root)
        _safe_directory(root / "payload")
        _safe_directory(root / "entries")
        if layout.keys() != aliases.keys():
            raise ProjectionUnavailable("DayZ projection needs to be materialized")
        entries = []
        for alias, children in sorted(layout.items()):
            target = root / "entries" / alias
            _safe_directory(target)
            if not isinstance(children, dict):
                raise RuntimeError("invalid DayZ projection children")
            entries.append((target, [
                (root / "payload" / generation / alias / _mount_name(name), target / name)
                for name in sorted(children)
            ]))
        return entries
    except FileNotFoundError as exc:
        raise ProjectionUnavailable("DayZ projection needs to be materialized") from exc


def prepare_mod_projection(spec, pool, agent_uid):
    aliases = workshop_aliases(spec)
    root = projection_root(spec)
    if root.parent.parent != pool:
        raise RuntimeError("DayZ projection storage pool mismatch")
    _check_pool(pool, agent_uid)
    _make_directory(root.parent, 0o755)
    _make_directory(root, 0o755)
    _make_directory(root / "entries", 0o755)
    _make_directory(root / "payload", 0o700)

    with tempfile.TemporaryDirectory(prefix=".stage-", dir=root / "payload") as staging:
        stage = Path(staging)
        digest = hashlib.sha256()
        layout = {}
        with ExitStack() as opened:
            parent = opened.enter_context(_directory(pool))
            for part in (spec["instance_id"], "content", "workshop"):
                parent = opened.enter_context(_directory(part, dir_fd=parent))
                if part != spec["instance_id"]:
                    _provider_entry(os.fstat(parent), agent_uid)
            for alias, source in sorted(aliases.items()):
                with _directory(source.name, dir_fd=parent) as mod:
                    _provider_entry(os.fstat(mod), agent_uid)
                    target = stage / alias
                    target.mkdir()
                    target.chmod(0o755)
                    digest.update(alias.encode())
                    layout[alias] = _inventory(mod, target, agent_uid, digest, top=True)
                _make_directory(root / "entries" / alias, 0o755)
        generation = digest.hexdigest()
        published = root / "payload" / generation
        if published.exists() or published.is_symlink():
            _safe_directory(published)
        else:
            stage.rename(published)
        try:
            changed = _read_manifest(root) != (generation, layout)
        except FileNotFoundError:
            changed = True
        if changed:
            fd, name = tempfile.mkstemp(prefix=".current-", dir=root)
            try:
                with os.fdopen(fd, "w") as stream:
                    json.dump([generation, layout], stream, sort_keys=True)
                    stream.flush()
                    os.fchmod(stream.fileno(), 0o644)
                os.replace(name, root / "current.json")
            finally:
                Path(name).unlink(missing_ok=True)
    return changed


def sync_working_aliases(spec, *, remove=False):
    """Reconcile compatibility symlinks, which systemd never uses for mounts."""
    desired = {} if remove else workshop_aliases(spec)
    prefix = _prefix(spec)
    working = Path(spec["working_directory"])
    if not working.is_absolute() or ".." in working.parts:
        raise ValueError("unsafe DayZ Workshop working directory")
    state = _state_root(spec)
    root = projection_root(spec)
    changed = []
    with ExitStack() as opened:
        fd = opened.enter_context(_directory("/"))
        for part in working.parts[1:]:
            fd = opened.enter_context(_directory(part, dir_fd=fd))
        existing = {}
        for name in os.listdir(fd):
            if not name.startswith(prefix):
                continue
            workshop_id = name.removeprefix(prefix)
            if not _WORKSHOP_ID.fullmatch(workshop_id):
                continue
            target = root / "entries" / name
            legacy = state / "content" / "workshop" / f"steam-workshop:{workshop_id}"
            try:
                current = os.readlink(name, dir_fd=fd)
            except OSError as exc:
                raise RuntimeError(f"unsafe existing DayZ Workshop alias: {name}") from exc
            if current not in {str(legacy), str(target)}:
                raise RuntimeError(f"unsafe existing DayZ Workshop alias: {name}")
            existing[name] = current
        for name in sorted(existing.keys() | desired.keys()):
            target = root / "entries" / name
            current = existing.get(name)
            if name in desired and current == str(target):
                continue
            if current is not None:
                os.unlink(name, dir_fd=fd)
            if name in desired:
                os.symlink(str(target), name, dir_fd=fd, target_is_directory=True)
            changed.append(str(working / name))
    return changed


def prune_projection(spec, pool, agent_uid, *, remove=False):
    root = projection_root(spec)
    if root.parent.parent != pool:
        raise RuntimeError("DayZ projection storage pool mismatch")
    _check_pool(pool, agent_uid)
    try:
        _safe_directory(root.parent)
        _safe_directory(root)
    except FileNotFoundError:
        return
    if remove or not workshop_aliases(spec):
        shutil.rmtree(root)
        return
    current, entries = _read_manifest(root)
    for child in (root / "payload").iterdir():
        if child.name != current and _GENERATION.fullmatch(child.name):
            _safe_directory(child)
            shutil.rmtree(child)
    for child in (root / "entries").iterdir():
        if child.name not in entries:
            _safe_directory(child)
            child.rmdir()
