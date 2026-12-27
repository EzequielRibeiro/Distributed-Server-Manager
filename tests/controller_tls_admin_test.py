import importlib.util
import json
import os
import pwd
import grp
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
import controller_tls_admin_http as http
spec = importlib.util.spec_from_file_location("tls_admin_broker", ROOT/"installer/controller_tls_admin.py")
broker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(broker)
REQUEST_ID = "a903e29e-3c21-4b8e-8c6c-0adad6db0de2"


class ControllerTlsAdminTest(unittest.TestCase):
    def test_role_and_strict_request(self):
        for role in ("admin", "controller"):
            self.assertTrue(http.allowed({"role": role}))
        for role in ("client", "customer", "agent", ""):
            self.assertFalse(http.allowed({"role": role}))
        valid = {"action": "configure", "profile": "dns-acme", "alert_to": "admin@example.com"}
        self.assertEqual(http.validate_request(valid), valid)
        self.assertEqual(broker.validate_request({**valid, "request_id": REQUEST_ID})["profile"], "dns-acme")
        for extra in ("command", "source_key", "token", "hostname", "certbot_lineage", "path"):
            with self.assertRaises(ValueError):
                http.validate_request({**valid, extra: "/tmp/unsafe"})
            with self.assertRaises(broker.Blocked):
                broker.validate_request({**valid, extra: "/tmp/unsafe", "request_id": REQUEST_ID})
        with self.assertRaises(ValueError):
            http.validate_request({**valid, "alert_to": "admin@example.com\\nBcc:bad@example.net"})
        for action in ("enroll", "activate"):
            with self.assertRaises(ValueError):
                http.validate_request({"action": action})
            with self.assertRaises(broker.Blocked):
                broker.validate_request({"action": action, "request_id": REQUEST_ID})

    def test_unapproved_profile_and_incomplete_acceptance_fail_closed(self):
        cfg = {"hostname":"controller.example.com", "alert_to":"admin@example.com"}
        with patch.object(broker, "trusted_json", return_value=cfg), patch.object(broker, "require_idle"), patch.object(broker, "lifecycle") as call:
            for request in ({"action":"configure", "profile":"unapproved", "alert_to":"admin@example.com"},
                            {"action":"enroll", "delivery_confirmed":True},
                            {"action":"activate", "delivery_confirmed":True}):
                with self.assertRaises(broker.Blocked):
                    broker.perform(request, {}, {}, uid=123, group=456)
            call.assert_not_called()

    def test_test_alert_binds_result_to_exact_configuration(self):
        cfg = {"hostname":"controller.example.com", "alert_to":"admin@example.com"}
        with patch.object(broker, "trusted_json", return_value=cfg), patch.object(broker, "require_idle"), patch.object(broker, "lifecycle") as call:
            state = broker.perform({"action":"test-alert"}, {}, {}, uid=123, group=456)
            self.assertEqual(state, {"alert_digest":broker.digest(cfg)})
            self.assertEqual([x.args for x in call.call_args_list], [("--verify-active",),("--test-alert",)])
        modified = {**cfg, "alert_to":"other@example.com"}
        with patch.object(broker, "trusted_json", return_value=modified), patch.object(broker, "require_idle"), patch.object(broker, "lifecycle") as call:
            with self.assertRaises(broker.Blocked):
                broker.perform({"action":"enroll", "delivery_confirmed":True}, {}, state, uid=123, group=456)
            call.assert_not_called()

    def test_http_requires_authentication_admin_role_and_same_origin(self):
        class Handler:
            def __init__(self, headers):
                self.path = http.PATH
                self.headers = headers
                self.result = None
            def do_GET(self): self.result=404
            def do_POST(self): self.result=404
            def unauthorized(self): self.result=401
            def forbidden(self): self.result=403
            def send_json(self, status, data): self.result=status
            def read_json_body(self): return {"action":"status"}
        class Legacy: DashboardHandler=Handler
        user={"role":"customer"}
        http.install_controller_tls_admin_http(Legacy, lambda headers:user)
        headers={"Origin":"https://other.example", "Host":"controller.example", "Content-Type":"application/json",
                 "X-Capivara-Auth-Area":"controller","Content-Length":"19"}
        h=Handler(headers);h.do_POST();self.assertEqual(h.result,403)
        user["role"]="admin"
        h=Handler(headers);h.do_POST();self.assertEqual(h.result,403)
        headers["Origin"]="https://controller.example"
        with patch.object(http,"submit",return_value={"request_id": REQUEST_ID,"status":"queued"}) as submit:
            h=Handler(headers);h.do_POST();self.assertEqual(h.result,202)
            submit.assert_called_once_with({"action":"status"})

    def test_activation_uses_only_fixed_timer_after_matching_enrollment(self):
        cfg = {"hostname":"controller.example.com", "alert_to":"admin@example.com"}
        motor=Mock()
        with patch.object(broker,"trusted_json",return_value=cfg), patch.object(broker,"engine",return_value=motor), patch.object(broker,"require_idle"), patch.object(broker,"lifecycle") as lifecycle, patch.object(broker,"run",return_value=Mock(returncode=0)) as run:
            state={"enrolled_digest":broker.digest(cfg)}
            self.assertEqual(broker.perform({"action":"activate","delivery_confirmed":True},{},state,uid=123,group=456),state)
            motor.Lifecycle.return_value.require_enrollment.assert_called_once()
            lifecycle.assert_called_once_with("--verify-active")
            run.assert_called_once_with([broker.SYSTEMCTL,"enable","--now",broker.TIMER])

    @unittest.skipUnless(os.geteuid() == 0, "requires root to model queue ownership")
    def test_broker_consumes_only_private_owned_request_and_publishes_receipt(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            base=Path(td)
            account=pwd.getpwnam("nobody")
            group=grp.getgrgid(account.pw_gid)
            base.chmod(0o755)
            (base/"private").mkdir(mode=0o700)
            queue=base/"requests";queue.mkdir();os.chown(queue,0,group.gr_gid);queue.chmod(0o1730)
            request=queue/"request.json"
            request.write_text(json.dumps({"action":"status","request_id":REQUEST_ID}))
            os.chown(request,account.pw_uid,group.gr_gid);request.chmod(0o600)
            def system_property(unit,name,**kwargs):
                return account.pw_name if name=="User" else group.gr_name
            def trusted_json(path,**kwargs):return {}
            def status(profiles,state,receipt):return {"schema_version":1,"receipt":receipt}
            with patch.object(broker,"BASE",base),patch.object(broker,"system_property",side_effect=system_property),patch.object(broker,"profiles",return_value={}),patch.object(broker,"trusted_json",side_effect=trusted_json),patch.object(broker,"status",side_effect=status):
                self.assertEqual(broker.main(),0)
            self.assertFalse(request.exists())
            self.assertFalse((base/"private/processing.json").exists())
            receipt=json.loads((base/"status.json").read_text())["receipt"]
            self.assertEqual(receipt,{"status":"completed","request_id":REQUEST_ID,"action":"status"})
            self.assertEqual((base/"status.json").stat().st_uid,0)

    def test_profile_metadata_does_not_publish_private_paths(self):
        profile={"dns":{"label":"DNS-01","method":"dns-01","config":{"source_key":"/root/secret.pem"}}}
        with patch.object(broker,"trusted_json",return_value={"alert_to":"private@example.com","hostname":"controller.example.com"}), patch.object(broker,"run",return_value=Mock(returncode=0,stdout="notAfter=Feb 24 00:00:00 2027 GMT")), patch.object(broker,"timer_state",return_value="inactive"), patch.object(broker.Path,"exists",return_value=False):
            view=broker.status(profile,{},{"status":"completed"})
        self.assertEqual(view["profiles"],[{"id":"dns","label":"DNS-01","method":"dns-01"}])
        self.assertNotIn("private@example.com",json.dumps(view))
        self.assertNotIn("/root/secret.pem",json.dumps(view))


if __name__ == "__main__":
    unittest.main()
