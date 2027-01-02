"""Full Controller + remote file scheduler across isolated network namespaces."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
NS = "dsm1233-agent"
HOST_IF = "dsm1233-host"
AGENT_IF = "dsm1233-peer"
HOST_IP = "10.203.123.1"
AGENT_IP = "10.203.123.2"
for path in (ROOT, ROOT / "tests", ROOT / "database", ROOT / "dashboard",
             ROOT / "agents/common", ROOT / "agents/linux/runtime"):
    sys.path.insert(0, str(path))


def guard():
    if (os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
        or os.environ.get("CAPIVARA_RUN_1233_NETWORK_E2E") != "1"
        or os.geteuid() == 0 or not str(ROOT).startswith("/tmp/")
        or Path("/opt/dsm").exists()):
        raise RuntimeError("requires an unprivileged disposable hosted runner")


def write_json(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value))
    tmp.chmod(0o600)
    tmp.replace(path)


def wait_for(predicate, description, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.1)
    raise AssertionError(f"timed out: {description}")


def netem(loss):
    # Only the dedicated disposable veth pair is changed. No production routing.
    subprocess.run(["sudo", "tc", "qdisc", "replace", "dev", HOST_IF, "root",
                    "netem", "delay", "75ms", "loss", loss], check=True)
    subprocess.run(["sudo", "ip", "netns", "exec", NS, "tc", "qdisc", "replace",
                    "dev", AGENT_IF, "root", "netem", "delay", "75ms", "loss", loss], check=True)


def agent_main(config_path):
    guard()
    data = json.loads(config_path.read_text())
    work = config_path.parent
    cfg = data["config"]
    host = data["host_identity"]
    os.environ["CAPIVARA_AGENT_STATE_DIR"] = str(work / "agent-state")
    os.environ["SSL_CERT_FILE"] = data["cert"]
    actual_ns = os.readlink("/proc/self/ns/net")
    assert actual_ns != data["controller_netns"]
    with socket.socket() as probe:
        probe.connect((HOST_IP, data["port"]))
        assert probe.getsockname()[0] == AGENT_IP
    from instance_file_interactive_scheduler import FileInteractiveScheduler
    import instance_files_client as files
    assert files.RESULT_DIR.is_relative_to(work)
    scheduler = FileInteractiveScheduler()
    evidence = {"netns": actual_ns, "local_ip": AGENT_IP, "offer": None, "fast_list": 0,
                "ordinary_list": 0, "network_failure": False, "phase": "starting"}
    def save():
        write_json(work / "evidence.json", evidence)
    def heartbeat(*, legacy=False, result=None, timeout=8):
        body = {"agent_id": cfg["agent_id"], "host_identity": host,
                "heartbeat_interval_seconds": 30}
        if not legacy:
            body["file_interactive_version"] = 1
        if result is not None:
            body.update({"result_flush": True, "file_result": result})
        request = Request(cfg["controller_url"] + "/api/agent/heartbeat",
                          data=json.dumps(body).encode(), method="POST",
                          headers={"Content-Type": "application/json",
                                   "X-Capivara-Agent-Credential": cfg["credential_id"],
                                   "X-Capivara-Agent-Secret": cfg["credential_secret"],
                                   "X-Capivara-Agent-Fingerprint": cfg["fingerprint"]})
        try:
            with urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except HTTPError as exc:
            raise AssertionError(f"heartbeat HTTP {exc.code}: {exc.read(2000)!r}") from exc
    def handle_fast(config, command):
        assert command["action"] == "list", command["action"]
        report = files.handle_command(config, command)
        assert report["status"] == "completed", report
        evidence["fast_list"] += 1
        save()
        return report
    def enable():
        response = heartbeat()
        assert response.get("file_command") is None
        offer = response.get("file_interactive_version")
        assert type(offer) is int and offer == 1, response
        evidence["offer"] = offer
        scheduler.configure(cfg, offer, host_identity=host)
        evidence["phase"] = "fast"
        save()
    enable()
    try:
        while not (work / "stop").exists():
            control = work / "control.json"
            if control.exists():
                action = json.loads(control.read_text())["action"]
                control.unlink()
                if action == "legacy":
                    scheduler.configure(None, None)
                    evidence["phase"] = "legacy"
                    save()
                elif action == "simulate_outage":
                    # Only run after both veth interfaces have 100% loss.
                    try:
                        heartbeat(legacy=True, timeout=2)
                        raise AssertionError("heartbeat unexpectedly crossed interrupted link")
                    except (URLError, TimeoutError, OSError):
                        evidence["network_failure"] = True
                        evidence["phase"] = "outage"
                        save()
                elif action == "recover":
                    # The actual legacy heartbeat endpoint claims the queued
                    # read and the real result-flush acknowledges its result.
                    response = heartbeat(legacy=True)
                    assert "file_interactive_version" not in response
                    command = response.get("file_command")
                    assert command and command["action"] == "list", response
                    result = files.handle_command(cfg, command)
                    assert result["status"] == "completed", result
                    receipt = heartbeat(legacy=True, result=result)["file_state"]
                    assert receipt["command_id"] == result["command_id"]
                    assert receipt["status"] == "completed"
                    files.clear_result(result["command_id"])
                    evidence["ordinary_list"] += 1
                    evidence["phase"] = "recovered"
                    save()
                elif action == "enable":
                    enable()
                else:
                    raise AssertionError(f"unexpected phase {action}")
            if evidence["phase"] == "fast":
                scheduler.wait(0.1)
                scheduler.process_ready(config=cfg, handle_command=handle_fast,
                                        read_result=files.read_result, clear_result=files.clear_result)
            else:
                time.sleep(0.05)
        assert files.read_result() is None
        print("REMOTE_AGENT_PASS", json.dumps(evidence), flush=True)
    finally:
        scheduler.configure(None, None)


def controller_main():
    guard()
    import customer_workspace_functional_deployment_test as f
    f.require_isolated_target()
    if os.getenv("DSM_DATABASE_HOST") != "127.0.0.1" or os.getenv("DSM_DATABASE_NAME") != "capivara_1233_network_test":
        raise RuntimeError("unexpected fixture database")
    from core.agent_identity import secret_digest
    from instance_file_repository import InstanceFileRepository
    with tempfile.TemporaryDirectory(prefix="file-network-", dir=ROOT) as temp:
        work = Path(temp)
        cert, key = work / "cert.pem", work / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-days", "1", "-subj", "/CN=1233-network-fixture",
                        "-addext", f"subjectAltName=IP:{HOST_IP}",
                        "-keyout", str(key), "-out", str(cert)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with socket.socket() as s:
            s.bind((HOST_IP, 0))
            port = s.getsockname()[1]
        os.environ.update({"DSM_ROOT": str(ROOT), "DSM_WEB_SCHEME": "https",
                           "DSM_WEB_HOST": HOST_IP, "DSM_WEB_PORT": str(port),
                           "DSM_TLS_CERT_FILE": str(cert), "DSM_TLS_KEY_FILE": str(key),
                           "SSL_CERT_FILE": str(cert),
                           "DSM_FILE_INTERACTIVE_REMOTE_AGENTS": "functional-agent",
                           "DSM928_CONTROLLER_AGENT_HTTP_FLOCK": "0"})
        for directory in ("dashboard/state", "config", "logs", "runtime/operations", "data"):
            (ROOT / directory).mkdir(parents=True, exist_ok=True)
        (ROOT / "config/agent.conf").write_text("DSM_NODE_ROLE=controller\n")
        backend, customer, _, plan = f.bootstrap()
        iid, agent = plan["instance_id"], "functional-agent"
        host, secret, fingerprint = "network-test-host", "network-test-secret", "network-test-fingerprint"
        with backend.transaction() as db:
            # Leave host identity unbound; the authenticated first heartbeat binds it.
            db.execute("INSERT INTO agent_runtime_inventory(agent_id,hostname,os_name,architecture,capivara_version,address,fingerprint) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                       (agent, "fixture", "linux", "x86_64", "2.0.133", AGENT_IP, fingerprint))
            db.execute("INSERT INTO agent_credentials(id,agent_id,controller_id,credential_type,secret_hash,fingerprint) VALUES (%s,%s,%s,%s,%s,%s)",
                       ("network-test-credential", agent, "functional-controller", "opaque-v1", secret_digest(secret), fingerprint))
        files = work / "files"
        large = files / "large"
        large.mkdir(parents=True)
        for i in range(99):
            (files / f"small-{i:03d}.log").write_text(f"small-{i}\n")
        for i in range(5001):
            (large / f"log-{i:05d}.log").touch()
        state = work / "agent-state" / "instances"
        state.mkdir(parents=True)
        (state / f"{iid}.json").write_text(json.dumps(
            {"instance_id": iid, "agent_id": agent, "files_root": str(files), "game_id": "minecraft"}))
        base = f"https://{HOST_IP}:{port}"
        cfg = {"interactive_file_exchange": True, "controller_url": base, "agent_id": agent,
               "credential_id": "network-test-credential", "credential_secret": secret, "fingerprint": fingerprint}
        config_path = work / "agent-config.json"
        write_json(config_path, {"config": cfg, "cert": str(cert), "port": port,
                                 "host_identity": host, "controller_netns": os.readlink("/proc/self/ns/net")})
        controller_log, agent_log = ROOT / "controller-network.log", ROOT / "agent-network.log"
        with controller_log.open("w") as out:
            controller = subprocess.Popen([sys.executable, str(ROOT / "dashboard/server_part17.py")],
                                          cwd=ROOT, env=os.environ.copy(), stdout=out,
                                          stderr=subprocess.STDOUT)
        remote = None
        try:
            f.wait_dashboard(base, controller, controller_log)
            browser = f.Browser(base)
            temporary = str(customer["temporary_password"])
            browser.customer_login(f.CUSTOMER_USER, temporary)
            final = "Functional-Customer-Network-Final-2027"
            with browser._open("/api/customer/password/change-temporary", method="POST",
                               body={"password": final, "password_confirmation": final},
                               headers={"Authorization": f.auth_value(f.CUSTOMER_USER, temporary),
                                        "Accept": "application/json"}) as response:
                assert response.status == 200
            browser.cookies.clear()
            browser.customer_login(f.CUSTOMER_USER, final)
            assert browser.json("/api/whoami")["role"] == "customer"
            with agent_log.open("w") as out:
                # The remote process receives only its synthetic credential
                # file; no database configuration or production privileges.
                remote = subprocess.Popen(["sudo", "ip", "netns", "exec", NS, "runuser",
                                           "-u", os.environ["USER"], "--", "env", "-i",
                                           "PATH=/usr/local/bin:/usr/bin:/bin", f"HOME={work}",
                                           "GITHUB_ACTIONS=true", "RUNNER_ENVIRONMENT=github-hosted",
                                           "CAPIVARA_RUN_1233_NETWORK_E2E=1", "PYTHONDONTWRITEBYTECODE=1",
                                           sys.executable, str(Path(__file__).resolve()), "agent", str(config_path)],
                                          stdout=out, stderr=subprocess.STDOUT)
            def evidence():
                if remote.poll() is not None:
                    raise AssertionError(f"remote Agent exited: {remote.returncode}")
                path = work / "evidence.json"
                return json.loads(path.read_text()) if path.exists() else {}
            def phase(name):
                return wait_for(lambda: (value if (value := evidence()).get("phase") == name else None),
                                f"Agent phase {name}")
            def control(action):
                write_json(work / "control.json", {"action": action})
            first = phase("fast")
            assert first["offer"] == 1 and first["netns"] != os.readlink("/proc/self/ns/net")
            print("NETWORK_SEPARATION_AND_NEGOTIATION_PASS", json.dumps(first), flush=True)
            repo = InstanceFileRepository(backend)
            prefix = "/api/customer/instance/workspace"
            def enqueue(path):
                return browser.json(prefix + "/files", method="POST",
                                    body={"instance_id": iid, "action": "list", "path": path,
                                          "payload": {"list_version": 1, "limit": 100}}, expected=(202,))["command_id"]
            def completed(cid, expected):
                def status():
                    report = browser.json(f"{prefix}/files/status?instance_id={iid}&command_id={cid}")
                    assert report["status"] != "failed", report
                    return report if report["status"] == "completed" else None
                result = wait_for(status, cid, timeout=30)
                assert len(result["result"]["entries"]) == 100
                assert result["result"]["pagination"]["total"] == expected
            def measure(path, count, expected):
                values = []
                for _ in range(count):
                    s = time.perf_counter()
                    completed(enqueue(path), expected)
                    values.append((time.perf_counter()-s)*1000)
                return {"n": len(values), "p50_ms": round(statistics.median(values), 2),
                        "p95_ms": round(sorted(values)[math.ceil(.95*len(values))-1], 2)}
            small, big = measure(".", 20, 100), measure("large", 5, 5001)
            print("NETWORK_LATENCY", json.dumps({"small": small, "large": big}), flush=True)
            assert evidence()["fast_list"] == 25
            # Losing the whole simulated WAN must retain the queued request.
            control("legacy")
            phase("legacy")
            netem("100%")
            cid = enqueue(".")
            assert repo.snapshot(cid)["status"] == "queued"
            control("simulate_outage")
            phase("outage")
            assert repo.snapshot(cid)["status"] == "queued"
            netem("0%")
            control("recover")
            completed(cid, 100)
            recovered = phase("recovered")
            assert recovered["ordinary_list"] == 1 and recovered["network_failure"]
            control("enable")
            phase("fast")
            completed(enqueue("."), 100)
            summary = evidence()
            assert summary["fast_list"] == 26 and summary["ordinary_list"] == 1
            print("NETWORK_RECOVERY_PASS", json.dumps(summary), flush=True)
            assert small["p95_ms"] < 2000, f"small-directory WAN-model target exceeded: {small}"
            print("DSM1233_NETWORK_E2E_PASS", flush=True)
            (work / "stop").touch()
            assert remote.wait(timeout=15) == 0
        finally:
            netem("0%")
            if remote is not None and remote.poll() is None:
                (work / "stop").touch()
                try:
                    remote.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    remote.terminate()
                    remote.wait(timeout=5)
            controller.terminate()
            try:
                controller.wait(timeout=10)
            except subprocess.TimeoutExpired:
                controller.kill()
                controller.wait(timeout=5)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "agent":
        agent_main(Path(sys.argv[2]))
    else:
        controller_main()
