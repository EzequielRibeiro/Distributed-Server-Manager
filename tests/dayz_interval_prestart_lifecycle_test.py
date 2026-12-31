"""Activation is explicit and role retirement never touches managed games."""
from pathlib import Path
import importlib.util
import json
import os
import stat
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
def module(name):
    spec=importlib.util.spec_from_file_location("test_prestart_"+name,ROOT/"agents"/"linux"/"prestart"/(name+".py"))
    value=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value

stage=module("stage")
broker=module("broker")
spec=importlib.util.spec_from_file_location("test_prestart_installation",ROOT/"agents"/"linux"/"runtime"/"dayz_prestart_installation.py")
installation=importlib.util.module_from_spec(spec)
spec.loader.exec_module(installation)


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.target=self.root/"snapshot"
        self.units=self.root/"units"
        self.tickets=self.root/"tickets"
        self.source=self.root/"source"
        for path in (self.target,self.units,self.tickets,self.source):path.mkdir()
        self.marker=self.target/"enabled"
        self.scope={"control_user":"agent","state_dir":"/var/lib/agent","config_path":"/etc/agent.json"}
        self.sources={}
        for name in ("client.py","broker.py","validate.py","dayz_interval_prestart_publish.py",
                     "dayz_interval_reconcile_fence.py","dayz_interval_prestart.py","dayz_messages.py"):
            self.sources[name]=self.source/name
            for path in (self.source/name,self.target/name):path.write_text(name)
        for name in (stage.SOCKET_UNIT,stage.SERVICE_UNIT):
            for path in (self.source/name,self.units/name):path.write_text(name)
        self.ticket=self.tickets/"old.json"
        self.ticket.write_text("historical")
        self.calls=[]
        def trusted(path,directory=False):
            info=path.lstat()
            if (info.st_uid!=os.getuid() or info.st_mode&0o022
                or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))):
                raise PermissionError("unsafe fixture file")
        def systemctl(*args):
            self.calls.append(args)
            # No command may name a game or another service.
            if args[0]!="daemon-reload":self.assertEqual(args[-1],stage.SOCKET_UNIT)
        for target,kwargs in (
            (stage,dict(TARGET=self.target,UNITS=self.units,TICKETS=self.tickets,SOURCE=self.source,
                        _ROOT_UID=os.getuid(),_trusted=trusted,_require_root=lambda:None,
                        _sources=lambda:self.sources,_scope=lambda *args:self.scope,_systemctl=systemctl)),
            (broker,dict(ROOT=self.target,_ROOT_UID=os.getuid(),trusted_code=trusted))):
            context=patch.multiple(target,**kwargs)
            context.start();self.addCleanup(context.stop)

    def role(self,name):
        path=self.target/(name+".json")
        path.write_text(json.dumps(self.scope));path.chmod(0o600)
        return path

    def test_activate_requires_scope_and_complete_exact_snapshot(self):
        with self.assertRaises(RuntimeError):stage.activate()
        self.role("standalone")
        (self.target/"client.py").write_text("different")
        with self.assertRaises(RuntimeError):stage.activate()
        self.assertFalse(self.marker.exists());self.assertEqual(self.calls,[])

    def test_activation_reversal_and_stale_socket_gate(self):
        self.role("standalone")
        stage.activate()
        self.assertTrue(self.marker.is_file())
        self.assertEqual(self.calls,[("daemon-reload",),("start",stage.SOCKET_UNIT),
                                     ("is-active","--quiet",stage.SOCKET_UNIT)])
        with broker.enabled_session():pass
        stage.deactivate()
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.calls[-1],("stop",stage.SOCKET_UNIT))
        with self.assertRaises(FileNotFoundError):
            with broker.enabled_session():pass
        self.assertEqual(self.ticket.read_text(),"historical")

    def test_activation_failure_leaves_marker_absent(self):
        self.role("standalone")
        def fail(*args):
            self.calls.append(args)
            if args[0]=="is-active":raise RuntimeError("listener failed")
        with patch.object(stage,"_systemctl",side_effect=fail):
            with self.assertRaises(RuntimeError):stage.activate()
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.calls[-1],("stop",stage.SOCKET_UNIT))

    def test_failed_socket_stop_still_revokes_marker(self):
        self.role("standalone");stage.activate()
        with patch.object(stage,"_systemctl",side_effect=RuntimeError("stop failed")):
            with self.assertRaises(RuntimeError):stage.deactivate()
        self.assertFalse(self.marker.exists())
        with self.assertRaises(FileNotFoundError):
            with broker.enabled_session():pass

    def test_lock_serializes_broker_and_retirement(self):
        self.role("standalone");stage.activate()
        with broker.enabled_session():
            with self.assertRaises(BlockingIOError):stage.deactivate()
            self.assertTrue(self.marker.exists())
        with stage._exclusive():
            with self.assertRaises(BlockingIOError):
                with broker.enabled_session():pass
        stage.deactivate()

    def test_standalone_retirement_preserves_hybrid_and_last_role_is_inert(self):
        standalone=self.role("standalone");hybrid=self.role("hybrid")
        stage.activate();self.calls.clear()
        stage.retire("standalone")
        self.assertFalse(standalone.exists());self.assertTrue(hybrid.exists())
        self.assertTrue(self.marker.exists());self.assertEqual(self.calls,[])
        stage.retire("hybrid")
        self.assertFalse(hybrid.exists());self.assertFalse(self.marker.exists())
        self.assertEqual(self.calls,[("stop",stage.SOCKET_UNIT)])
        self.assertTrue((self.target/"client.py").exists())
        self.assertTrue((self.units/stage.SOCKET_UNIT).exists())
        self.assertTrue(self.ticket.exists())
        stage.retire("hybrid")
        self.assertEqual(len(self.calls),1)

    def test_renderer_requires_lifecycle_lock(self):
        self.role("standalone");stage.activate()
        def trusted(path,*,directory=False):
            try:info=path.lstat()
            except OSError:return False
            return info.st_uid==os.getuid() and not info.st_mode&0o022 and (
                stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
        with patch.multiple(installation,ROOT=self.target,SYSTEMD=self.units,TICKETS=self.tickets,_trusted=trusted):
            self.assertEqual(installation.installed_client(),self.target/"client.py")
            (self.target/stage.LOCK_NAME).chmod(0o644)
            self.assertIsNone(installation.installed_client())

    def test_unsafe_lock_and_marker_are_rejected(self):
        self.role("standalone");stage.activate()
        lock=self.target/stage.LOCK_NAME
        lock.chmod(0o666)
        with self.assertRaises(PermissionError):stage.deactivate()
        with self.assertRaises(PermissionError):
            with broker.enabled_session():pass
        lock.chmod(0o600)
        self.marker.unlink();self.marker.symlink_to(self.ticket)
        with self.assertRaises(PermissionError):
            with broker.enabled_session():pass


if __name__=="__main__":unittest.main()
