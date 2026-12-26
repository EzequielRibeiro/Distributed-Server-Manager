#!/usr/bin/env python3
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(platform: str, body: str) -> subprocess.CompletedProcess[str]:
    runtime = ROOT / "agents" / platform / "runtime"
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(runtime), str(ROOT / "core"), str(ROOT / "database"), str(ROOT)]
    )
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(body)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


class DayZWorkshopActivationIsolationTest(unittest.TestCase):
    def assert_ok(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, msg=f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}")

    def test_dayz_protected_payload_preserves_cache_and_projects(self) -> None:
        result = _run("linux", r'''
import os, stat, tempfile
from pathlib import Path
from unittest.mock import patch
import dayz_mod_projection as projection
from dayz_workshop_payload import stage_protected_payload, protected_payload_current

with tempfile.TemporaryDirectory() as td:
    root=Path(td); source=root/'cache'; (source/'Addons').mkdir(parents=True)
    source.chmod(0o770); (source/'Addons').chmod(0o770)
    unsafe=source/'Addons'/'legacy.pbo'; unsafe.write_bytes(b'legacy'); unsafe.chmod(0o770)
    shared=root/'another-instance.pbo'; os.link(unsafe,shared)
    safe=source/'Addons'/'safe.pbo'; safe.write_bytes(b'safe'); safe.chmod(0o640)
    before=unsafe.stat()
    state=root/'dayz-a'; workshop=state/'content'/'workshop'; workshop.mkdir(parents=True)
    payload=workshop/'steam-workshop:111'; payload.mkdir()
    stage_protected_payload(source,payload,gid=os.getgid())
    assert protected_payload_current(payload,gid=os.getgid())
    assert (payload/'Addons'/'legacy.pbo').read_bytes()==b'legacy'
    assert (payload/'Addons'/'legacy.pbo').stat().st_ino!=before.st_ino
    assert (payload/'Addons'/'safe.pbo').stat().st_ino==safe.stat().st_ino
    assert (unsafe.stat().st_ino,unsafe.stat().st_mode,unsafe.stat().st_nlink)==(before.st_ino,before.st_mode,before.st_nlink)
    assert shared.stat().st_ino==before.st_ino and stat.S_IMODE(shared.stat().st_mode)==0o770
    assert stat.S_IMODE((source/'Addons').stat().st_mode)==0o770
    assert stat.S_IMODE(payload.stat().st_mode)==0o750
    assert stat.S_IMODE((payload/'Addons'/'legacy.pbo').stat().st_mode)==0o750
    work=root/'serverfiles'; work.mkdir(); alias='@dsm-dayz-a-111'
    spec={'instance_id':'dayz-a','game_id':'dayz','instance_state_root':str(state),
          'working_directory':str(work),'content_dayz_mod_aliases':[{'alias':alias,'source':str(payload),'target':str(work/alias)}]}
    with patch.object(projection,'_OWNER',os.geteuid()),patch.object(projection,'_check_pool'):
        assert projection.prepare_mod_projection(spec,root,os.geteuid())
    assert (payload/'addons').is_symlink()
    assert protected_payload_current(payload,gid=os.getgid())
''')
        self.assert_ok(result)

    def test_dayz_protected_payload_fails_closed_on_low_space_and_unsafe_entries(self) -> None:
        result = _run("linux", r'''
import errno,os,tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import dayz_workshop_payload as payload_module

with tempfile.TemporaryDirectory() as td:
    root=Path(td); source=root/'cache'; source.mkdir(); payload=root/'stage'; payload.mkdir()
    mod=source/'mod.pbo'; mod.write_bytes(b'original'); mod.chmod(0o770)
    before=mod.stat()
    with patch.object(payload_module.shutil,'disk_usage',return_value=SimpleNamespace(free=0)):
        try:payload_module.stage_protected_payload(source,payload,gid=os.getgid())
        except OSError as exc:assert exc.errno==errno.ENOSPC
        else:raise AssertionError('low disk admitted')
    assert list(payload.iterdir())==[]
    assert mod.stat().st_mode==before.st_mode and mod.stat().st_ino==before.st_ino
    mod.unlink(); (source/'unsafe').symlink_to('/etc/passwd')
    try:payload_module.stage_protected_payload(source,payload,gid=os.getgid())
    except ValueError:pass
    else:raise AssertionError('symlink admitted')
    (source/'unsafe').unlink(); os.mkfifo(source/'unsafe')
    try:payload_module.stage_protected_payload(source,payload,gid=os.getgid())
    except ValueError:pass
    else:raise AssertionError('FIFO admitted')
''')
        self.assert_ok(result)

    def test_dayz_protected_payload_exdev_and_non_exdev(self) -> None:
        result = _run("linux", r'''
import errno,os,tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import dayz_workshop_payload as payload_module

with tempfile.TemporaryDirectory() as td:
    root=Path(td); source=root/'cache'; source.mkdir()
    mod=source/'mod.pbo'; mod.write_bytes(b'protected'); mod.chmod(0o640)
    payload=root/'stage'; payload.mkdir()
    with patch.object(payload_module.os,'link',side_effect=OSError(errno.EXDEV,'cross-device')), \
         patch.object(payload_module.shutil,'disk_usage',return_value=SimpleNamespace(free=3*1024**3)):
        payload_module.stage_protected_payload(source,payload,gid=os.getgid())
    assert (payload/'mod.pbo').read_bytes()==b'protected'
    assert (payload/'mod.pbo').stat().st_ino!=mod.stat().st_ino
    other=root/'other'; other.mkdir()
    with patch.object(payload_module.os,'link',side_effect=OSError(errno.EPERM,'blocked')):
        try:payload_module.stage_protected_payload(source,other,gid=os.getgid())
        except OSError as exc:assert exc.errno==errno.EPERM
        else:raise AssertionError('unexpected hardlink failure admitted')
    assert list(other.iterdir())==[]
''')
        self.assert_ok(result)

    def test_dayz_protected_install_scans_staged_bytes_before_activation(self) -> None:
        result = _run("linux", r'''
import os,tempfile
from pathlib import Path
from unittest.mock import patch
import content_client
from dayz_workshop_payload import protected_payload_current

with tempfile.TemporaryDirectory() as td:
    root=Path(td); instance=root/'instance'; target=instance/'content'/'workshop'/'steam-workshop:111'
    target.mkdir(parents=True); (target/'last.pbo').write_bytes(b'last-good')
    source=root/'cache'; source.mkdir(); (source/'mod.pbo').write_bytes(b'new')
    (source/'mod.pbo').chmod(0o770)
    cmd={'instance_id':'dayz-a','game_id':'dayz','content_id':'steam-workshop:111',
         'target':'workshop/steam-workshop:111','provider':'steam-workshop','artifact':{}}
    seen=[]
    def scan(path,**kw):
        seen.append(path)
        if path!=source:
            assert protected_payload_current(path,gid=os.getgid())
            raise RuntimeError('staged scan refused')
        return {'security_state':'clean'}
    with patch.object(content_client,'_owned',return_value=({'game_id':'dayz'},instance)), \
         patch.object(content_client,'_validate_relations'),patch.object(content_client,'_security_context',return_value={}), \
         patch.object(content_client,'runtime_group',return_value=os.getgid()), \
         patch.object(content_client.content_provider_steam_workshop,'materialize_steam_workshop',side_effect=lambda a,b,consume:consume(source)), \
         patch.object(content_client,'require_clean',side_effect=scan), \
         patch.object(content_client,'_activate_target') as activate:
        try:content_client._install({},cmd)
        except RuntimeError as exc:assert 'staged scan refused' in str(exc)
        else:raise AssertionError('unscanned payload activated')
        activate.assert_not_called()
    assert len(seen)==2 and seen[0]==source
    assert (target/'last.pbo').read_bytes()==b'last-good'
    assert list(target.parent.iterdir())==[target]
''')
        self.assert_ok(result)

    def test_dayz_reuse_requires_protection_only_for_new_revision(self) -> None:
        result = _run("linux", r'''
import json,os,tempfile
from pathlib import Path
from unittest.mock import patch
import content_client

with tempfile.TemporaryDirectory() as td:
    root=Path(td); target=root/'content'/'workshop'/'steam-workshop:111'; target.mkdir(parents=True)
    mod=target/'mod.pbo'; mod.write_bytes(b'legacy'); mod.chmod(0o770)
    cmd={'instance_id':'dayz-a','game_id':'dayz','content_id':'steam-workshop:111','provider':'steam-workshop',
         'target':'workshop/steam-workshop:111','version':'1','revision':1,'checksum':'abc','content_type':'workshop'}
    meta=content_client._source_metadata(cmd)
    previous={**meta,'status':'applied','installed_version':'1','managed_path':str(target),
              'applied_revision':1,'applied_checksum':'abc','security_state':'clean','security_policy_version':1}
    state=root/'state.json'; state.write_text(json.dumps(previous))
    with patch.object(content_client,'_managed_path_current',return_value=True), \
         patch.object(content_client,'runtime_group',return_value=os.getgid()):
        assert not content_client._reuse_installed({},previous,{**cmd,'revision':2},meta)
        with patch.object(content_client,'_state_path',return_value=state), \
             patch.object(content_client,'_install') as install:
            assert content_client._apply({},cmd)['status']=='applied'
            install.assert_not_called()
        # Public readability also satisfies the projected service's read access.
        mod.chmod(0o644)
        assert content_client._reuse_installed({},previous,{**cmd,'revision':2},meta)
''')
        self.assert_ok(result)

    def test_linux_projects_modes_deduplicates_and_materializes_private_keyring(self) -> None:
        result = _run(
            "linux",
            r'''
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from content_activation_runtime import project_runtime_spec, materialize_content_activation
from runtime_spec import validate_runtime_spec
from materializers.systemd import render_unit
import dayz_mod_projection as projection

with tempfile.TemporaryDirectory() as td:
    root=Path(td);state=root/'dayz-a';work=root/'serverfiles';state.mkdir();work.mkdir();(work/'keys').mkdir()
    (work/'keys'/'dayz_base.bikey').write_bytes(b'base')
    mod_a=state/'content'/'workshop'/'steam-workshop:111';mod_b=state/'content'/'workshop'/'steam-workshop:222'
    (mod_a/'keys').mkdir(parents=True);(mod_b/'Keys').mkdir(parents=True)
    (mod_a/'keys'/'a.bikey').write_bytes(b'a-key');(mod_b/'Keys'/'b.bikey').write_bytes(b'b-key')
    exe=work/'DayZServer';exe.write_bytes(b'x')
    spec={'instance_id':'dayz-a','agent_id':'agent-a','game_id':'dayz','runtime_id':'dayz-a','adapter':'systemd','user':'capivara-instance','working_directory':str(work),'path':str(work),'instance_state_root':str(state),'executable':str(exe),'arguments':['-config=serverDZ.cfg'],'environment':{},'desired_state':'stopped'}
    entries=[
      {'game_id':'dayz','package_id':'221100:111','managed_path':str(mod_a),'activation':{'adapter':'dayz','mode':'mod'}},
      {'game_id':'dayz','package_id':'221100:111','managed_path':str(mod_a),'activation':{'adapter':'dayz','mode':'mod'}},
      {'game_id':'dayz','package_id':'221100:222','managed_path':str(mod_b),'activation':{'adapter':'dayz','mode':'server-mod'}},
    ]
    projected=project_runtime_spec(spec,{'checksum':'abc','entries':entries})
    assert projected['arguments'][0]=='-config=serverDZ.cfg'
    assert projected['arguments'].count('-mod=@dsm-dayz-a-111')==1
    assert projected['arguments'].count('-serverMod=@dsm-dayz-a-222')==1
    assert projected['content_dayz_mod_aliases']==[
      {'alias':'@dsm-dayz-a-111','source':str(mod_a.resolve()),'target':str(work/'@dsm-dayz-a-111')},
      {'alias':'@dsm-dayz-a-222','source':str(mod_b.resolve()),'target':str(work/'@dsm-dayz-a-222')},
    ]
    keyring=str((state/'.dsm/dayz-keys').resolve());target=str((work/'keys').resolve())
    assert {'source':keyring,'target':target} in projected['bind_paths']
    assert len(projected['content_dayz_key_sources'])==2
    validated=validate_runtime_spec(projected,expected_agent_id='agent-a')
    written=materialize_content_activation(validated)
    assert set(p.name for p in (state/'.dsm/dayz-keys').iterdir())=={'dayz_base.bikey','a.bikey','b.bikey'}
    assert '.dsm/dayz-keys/a.bikey' in written and '.dsm/dayz-keys/b.bikey' in written
    with patch.object(projection, '_OWNER', os.getuid()), patch.object(projection, '_check_pool'):
        projection.prepare_mod_projection(validated, root, os.getuid())
        with patch('materializers.systemd.pwd.getpwnam', return_value=SimpleNamespace(pw_uid=1234,pw_gid=1235)):
            unit=render_unit(validated)
    assert f'BindPaths={keyring}:{target}' in unit
    assert unit.count('TemporaryFileSystem=')==2
    assert unit.count('BindReadOnlyPaths=')==2
''',
        )
        self.assert_ok(result)

    def test_dayz_keyring_preserves_directory_inode_across_reconciliation(self) -> None:
        result = _run(
            "linux",
            r'''
import tempfile
from pathlib import Path
from content_activation_dayz import materialize_dayz_keyring
with tempfile.TemporaryDirectory() as td:
    root=Path(td); state=root/'instance';game=root/'game';source=root/'source.bikey'
    state.mkdir();game.mkdir();(game/'keys').mkdir();source.write_bytes(b'first-key')
    spec={'instance_state_root':str(state),'working_directory':str(game),
          'content_dayz_key_sources':[{'source':str(source),'name':'source.bikey'}]}
    materialize_dayz_keyring(spec)
    keyring=state/'.dsm/dayz-keys'
    directory_ino=keyring.stat().st_ino
    key_ino=(keyring/'source.bikey').stat().st_ino
    # A periodic re-materialization must not replace the live bind source.
    materialize_dayz_keyring(spec)
    assert keyring.stat().st_ino==directory_ino
    assert (keyring/'source.bikey').stat().st_ino==key_ino
    source.write_bytes(b'updated-key')
    materialize_dayz_keyring(spec)
    assert keyring.stat().st_ino==directory_ino
    assert (keyring/'source.bikey').read_bytes()==b'updated-key'
    source.unlink()
    second=root/'another.bikey';second.write_bytes(b'other')
    spec['content_dayz_key_sources']=[{'source':str(second),'name':'another.bikey'}]
    materialize_dayz_keyring(spec)
    assert keyring.stat().st_ino==directory_ino
    assert sorted(x.name for x in keyring.iterdir())==['another.bikey']
''',
        )
        self.assert_ok(result)

    def test_linux_fails_closed_on_conflicts_tampering_and_shared_paths(self) -> None:
        result = _run(
            "linux",
            r'''
import tempfile
from pathlib import Path
from content_activation_dayz import DayZContentActivationError,project_dayz_activation,materialize_dayz_keyring

with tempfile.TemporaryDirectory() as td:
    root=Path(td);state=root/'state';work=root/'serverfiles';state.mkdir();work.mkdir();(work/'keys').mkdir()
    a=state/'content'/'a';b=state/'content'/'b';(a/'keys').mkdir(parents=True);(b/'keys').mkdir(parents=True)
    (a/'keys'/'same.bikey').write_bytes(b'one');(b/'keys'/'same.bikey').write_bytes(b'two')
    spec={'instance_id':'dayz-a','instance_state_root':str(state),'working_directory':str(work)}
    ea={'package_id':'221100:111','managed_path':str(a),'activation':{'mode':'mod'}}
    eb={'package_id':'221100:222','managed_path':str(b),'activation':{'mode':'mod'}}
    try:project_dayz_activation(spec,[ea,eb])
    except DayZContentActivationError as exc:assert 'conflicting DayZ signature key' in str(exc)
    else:raise AssertionError('conflicting key accepted')
    try:project_dayz_activation(spec,[ea,{**ea,'activation':{'mode':'server-mod'}}])
    except DayZContentActivationError as exc:assert 'simultaneously' in str(exc)
    else:raise AssertionError('conflicting activation mode accepted')
    shared=work/'content'/'workshop'/'333';shared.mkdir(parents=True)
    try:project_dayz_activation(spec,[{'package_id':'221100:333','managed_path':str(shared),'activation':{'mode':'mod'}}])
    except DayZContentActivationError as exc:assert 'not instance-scoped' in str(exc)
    else:raise AssertionError('shared managed path accepted')
    (b/'keys'/'same.bikey').unlink();(b/'keys'/'b.bikey').write_bytes(b'b')
    projected=project_dayz_activation(spec,[ea])
    runtime={**spec,'content_dayz_key_sources':projected['key_sources'],'content_dayz_keyring':str(state/'.dsm/dayz-keys'),'content_dayz_base_keys_root':str(work/'keys')}
    (a/'keys'/'same.bikey').write_bytes(b'tampered')
    try:materialize_dayz_keyring(runtime)
    except DayZContentActivationError as exc:assert 'changed after discovery' in str(exc)
    else:raise AssertionError('tampered key accepted')
''',
        )
        self.assert_ok(result)

    def test_linux_content_storage_migrates_dayz_off_shared_runtime_tree(self) -> None:
        result = _run(
            "linux",
            r'''
import tempfile
from pathlib import Path
import content_client

with tempfile.TemporaryDirectory() as td:
    root=Path(td);state=root/'instance-state';work=root/'shared-serverfiles';state.mkdir();work.mkdir()
    record={'instance_id':'dayz-a','agent_id':'agent-a','game_id':'dayz','path':str(work),'instance_state_root':str(state)}
    content_client.instance_runtime.get_instance=lambda iid:dict(record)
    _,selected=content_client._owned({'agent_id':'agent-a'},{'instance_id':'dayz-a','game_id':'dayz'})
    assert selected==state.resolve()
    legacy=work/'content'/'workshop'/'111';legacy.mkdir(parents=True)
    isolated=state/'content'/'workshop'/'111';isolated.mkdir(parents=True)
    cmd={'instance_id':'dayz-a','game_id':'dayz'}
    assert not content_client._managed_path_current({'agent_id':'agent-a'},cmd,str(legacy))
    assert content_client._managed_path_current({'agent_id':'agent-a'},cmd,str(isolated))
    minecraft={**record,'game_id':'minecraft'}
    content_client.instance_runtime.get_instance=lambda iid:dict(minecraft)
    _,selected=content_client._owned({'agent_id':'agent-a'},{'instance_id':'dayz-a','game_id':'minecraft'})
    assert selected==work.resolve()
''',
        )
        self.assert_ok(result)

    def test_windows_is_instance_scoped_and_fails_closed_when_workshop_has_bikey(self) -> None:
        result = _run(
            "windows",
            r'''
import tempfile
from pathlib import Path
from content_activation_runtime import ContentRuntimeActivationError,project_runtime_spec

with tempfile.TemporaryDirectory() as td:
    root=Path(td);state=root/'state';work=root/'serverfiles';state.mkdir();work.mkdir()
    mod=state/'content'/'workshop'/'111';(mod/'keys').mkdir(parents=True);(mod/'keys'/'a.bikey').write_bytes(b'a-key')
    spec={'instance_id':'dayz-a','agent_id':'agent-a','game_id':'dayz','runtime_id':'dayz-a','working_directory':str(work),'path':str(work),'instance_state_root':str(state),'executable':str(work/'DayZServer_x64.exe'),'arguments':[],'environment':{},'desired_state':'stopped'}
    entry={'game_id':'dayz','managed_path':str(mod),'activation':{'adapter':'dayz','mode':'mod'}}
    try:project_runtime_spec(spec,{'checksum':'1','entries':[entry]})
    except ContentRuntimeActivationError as exc:assert 'cannot be isolated safely' in str(exc)
    else:raise AssertionError('Windows accepted Workshop signature key without isolation')
    (mod/'keys'/'a.bikey').unlink()
    projected=project_runtime_spec(spec,{'checksum':'2','entries':[entry]})
    assert projected['arguments']==['-mod='+str(mod.resolve())]
    shared=work/'content'/'workshop'/'111';shared.mkdir(parents=True)
    bad={**entry,'managed_path':str(shared)}
    try:project_runtime_spec(spec,{'checksum':'3','entries':[bad]})
    except ContentRuntimeActivationError as exc:assert 'not instance-scoped' in str(exc)
    else:raise AssertionError('Windows accepted shared DayZ mod path')
''',
        )
        self.assert_ok(result)

    def test_windows_content_storage_prefers_instance_state_for_dayz(self) -> None:
        result = _run(
            "windows",
            r'''
import tempfile
from pathlib import Path
import content_client

with tempfile.TemporaryDirectory() as td:
    root=Path(td);state=root/'instance-state';work=root/'shared-serverfiles';state.mkdir();work.mkdir()
    record={'instance_id':'dayz-a','agent_id':'agent-a','game_id':'dayz','path':str(work),'instance_state_root':str(state)}
    content_client.instance_runtime.get_instance=lambda iid:dict(record)
    _,selected=content_client._owned({'agent_id':'agent-a'},{'instance_id':'dayz-a','game_id':'dayz'})
    assert selected==state.resolve()
    legacy=work/'content'/'workshop'/'111';legacy.mkdir(parents=True)
    isolated=state/'content'/'workshop'/'111';isolated.mkdir(parents=True)
    cmd={'instance_id':'dayz-a','game_id':'dayz'}
    assert not content_client._managed_path_current({'agent_id':'agent-a'},cmd,str(legacy))
    assert content_client._managed_path_current({'agent_id':'agent-a'},cmd,str(isolated))
''',
        )
        self.assert_ok(result)


if __name__ == "__main__":
    unittest.main()
