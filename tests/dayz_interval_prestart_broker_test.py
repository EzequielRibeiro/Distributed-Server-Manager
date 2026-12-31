"""Socket requests cannot choose a root command, user, path or process identity."""
from pathlib import Path
import importlib.util
import json
import socket
import sys
from types import SimpleNamespace
import unittest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location("dayz_prestart_broker",ROOT/"agents"/"linux"/"prestart"/"broker.py")
broker=importlib.util.module_from_spec(spec);spec.loader.exec_module(broker)


class BrokerTest(unittest.TestCase):
    def test_exact_control_pid_and_service_user_only(self):
        unit="capivara-instance-i.service"
        snapshot={"Id":unit,"LoadState":"loaded","ActiveState":"activating","SubState":"start-pre",
                  "MainPID":"0","ControlPID":"123","User":"game","InvocationID":"a"*32}
        def check(data=snapshot,pid=123,uid=1001):
            return broker.check_peer(data,unit=unit,pid=pid,uid=uid,user_lookup=lambda _:SimpleNamespace(pw_uid=1001))
        self.assertEqual(check(),"a"*32)
        for patch in ({"ControlPID":"124"},{"MainPID":"111"},{"SubState":"running"},{"Id":"other.service"},{"InvocationID":"0"*32}):
            with self.subTest(patch=patch),self.assertRaises((PermissionError,ValueError)):
                check({**snapshot,**patch})
        with self.assertRaises(PermissionError):check(pid=124)
        with self.assertRaises(PermissionError):check(uid=1002)

    def test_request_is_bounded_and_contains_only_identity(self):
        def read(payload):
            a,b=socket.socketpair()
            with a,b:
                b.sendall(payload);b.shutdown(socket.SHUT_WR)
                return broker.request_id(a)
        self.assertEqual(read(b'{"instance_id":"i"}\n'),"i")
        for payload in (b'{"instance_id":"i","command":"root"}',b" "*513,b'[]'):
            with self.subTest(payload=payload),self.assertRaises(ValueError):read(payload)

    def test_root_broker_cannot_use_root_validator(self):
        from unittest.mock import patch
        with patch.object(broker.pwd,"getpwnam",return_value=SimpleNamespace(pw_uid=0,pw_gid=0,pw_name="root")), \
             patch.object(broker.os,"getgrouplist",return_value=[0]), \
             patch.object(broker.subprocess,"run") as run:
            with self.assertRaises(PermissionError):broker.agent_ticket("i","a"*32,"root")
            run.assert_not_called()


if __name__=="__main__":unittest.main()
