"""Disposable full Dashboard + Linux file scheduler for Chromium acceptance."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "tests", ROOT / "database", ROOT / "dashboard",
             ROOT / "agents/common", ROOT / "agents/linux/runtime"):
    sys.path.insert(0, str(path))


def main():
    if (os.getenv("GITHUB_ACTIONS") != "true"
        or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted"
        or os.getenv("CAPIVARA_RUN_1233_BROWSER_E2E") != "1"
        or os.geteuid() == 0 or not str(ROOT).startswith("/tmp/")
        or Path("/opt/dsm").exists()):
        raise RuntimeError("requires an unprivileged disposable GitHub-hosted runner")
    import customer_workspace_functional_deployment_test as f
    f.require_isolated_target()
    if os.getenv("DSM_DATABASE_HOST") != "127.0.0.1" or os.getenv("DSM_DATABASE_NAME") != "capivara_1233_browser_test":
        raise RuntimeError("unexpected isolated database")
    from core.agent_identity import secret_digest
    from instance_file_repository import InstanceFileRepository

    ready = Path(sys.argv[1]).resolve()
    if ROOT not in ready.parents:
        raise RuntimeError("ready file must be inside fixture")
    with tempfile.TemporaryDirectory(prefix="file-browser-", dir=ROOT) as temp:
        work = Path(temp)
        cert, key = work / "cert.pem", work / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-days", "1", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(key), "-out", str(cert)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        port = f.free_port()
        os.environ.update({"DSM_ROOT": str(ROOT), "DSM_WEB_SCHEME": "https",
                           "DSM_WEB_HOST": "127.0.0.1", "DSM_WEB_PORT": str(port),
                           "DSM_TLS_CERT_FILE": str(cert), "DSM_TLS_KEY_FILE": str(key),
                           "SSL_CERT_FILE": str(cert),
                           "DSM_FILE_INTERACTIVE_REMOTE_AGENTS": "functional-agent",
                           "DSM928_CONTROLLER_AGENT_HTTP_FLOCK": "0",
                           "CAPIVARA_AGENT_STATE_DIR": str(work / "agent-state")})
        for directory in ("dashboard/state", "config", "logs", "runtime/operations", "data"):
            (ROOT / directory).mkdir(parents=True, exist_ok=True)
        (ROOT / "config/agent.conf").write_text("DSM_NODE_ROLE=controller\n")
        backend, customer, _, plan = f.bootstrap()
        iid, agent = plan["instance_id"], "functional-agent"
        host, secret, fingerprint = "fixture-host", "fixture-secret", "fixture-fingerprint"
        with backend.transaction() as db:
            db.execute("UPDATE agents SET metadata_json=%s WHERE id=%s",
                       (json.dumps({"capivara_host_identity_v1": host}), agent))
            db.execute("INSERT INTO agent_runtime_inventory(agent_id,hostname,os_name,architecture,capivara_version,address,fingerprint) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                       (agent, "fixture", "linux", "x86_64", "2.0.133", "127.0.0.1", fingerprint))
            db.execute("INSERT INTO agent_credentials(id,agent_id,controller_id,credential_type,secret_hash,fingerprint) VALUES (%s,%s,%s,%s,%s,%s)",
                       ("fixture-credential", agent, "functional-controller", "opaque-v1", secret_digest(secret), fingerprint))
        import instance_runtime
        import instance_files_client as client
        from instance_file_interactive_scheduler import FileInteractiveScheduler
        assert client.RESULT_DIR.is_relative_to(work) and instance_runtime.INSTANCE_DIR.is_relative_to(work)
        files = work / "files"
        large = files / "large"
        large.mkdir(parents=True)
        for i in range(99):
            (files / f"small-{i:03d}.log").write_text(f"small-{i}\n")
        for i in range(5001):
            (large / f"log-{i:05d}.log").write_text(f"large-{i}\n")
        instance_runtime.INSTANCE_DIR.mkdir(parents=True)
        (instance_runtime.INSTANCE_DIR / f"{iid}.json").write_text(json.dumps(
            {"instance_id": iid, "agent_id": agent, "files_root": str(files), "game_id": "minecraft"}))
        log = ROOT / "controller-1233.log"
        with log.open("w") as out:
            controller = subprocess.Popen([sys.executable, str(ROOT / "dashboard/server_part17.py")],
                                          cwd=ROOT, env=os.environ.copy(), stdout=out,
                                          stderr=subprocess.STDOUT)
        scheduler = FileInteractiveScheduler()
        stopped = False
        def stop(*_):
            nonlocal stopped
            stopped = True
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        try:
            base = f"https://127.0.0.1:{port}"
            f.wait_dashboard(base, controller, log)
            browser = f.Browser(base)
            temporary = str(customer["temporary_password"])
            browser.customer_login(f.CUSTOMER_USER, temporary)
            final = "Functional-Customer-Final-2027"
            with browser._open("/api/customer/password/change-temporary", method="POST",
                               body={"password": final, "password_confirmation": final},
                               headers={"Authorization": f.auth_value(f.CUSTOMER_USER, temporary),
                                        "Accept": "application/json"}) as response:
                assert response.status == 200
            browser.cookies.clear()
            browser.customer_login(f.CUSTOMER_USER, final)
            assert browser.json("/api/whoami")["role"] == "customer"
            token = next(c.value for c in browser.cookies if c.name == "capivara_customer_session")
            cfg = {"interactive_file_exchange": True, "controller_url": base, "agent_id": agent,
                   "credential_id": "fixture-credential", "credential_secret": secret,
                   "fingerprint": fingerprint}
            scheduler.configure(cfg, 1, host_identity=host)
            repo = InstanceFileRepository(backend)
            metrics = {"fast_list": 0, "fast_read_text": 0, "fallback_read": 0, "fallback_usage": 0}
            evidence = work / "exchange-evidence.json"
            def save_metrics():
                pending_path = evidence.with_suffix(".tmp")
                pending_path.write_text(json.dumps(metrics))
                pending_path.replace(evidence)
            def handle_fast(cfg, command):
                report = client.handle_command(cfg, command)
                if report["status"] == "completed":
                    metrics["fast_" + command["action"]] += 1
                    save_metrics()
                return report
            save_metrics()
            ready.write_text(json.dumps({"base_url": base, "instance_id": iid, "customer_token": token,
                                         "evidence": str(evidence)}))
            ready.chmod(0o600)
            print("DSM1233_BROWSER_FIXTURE_READY", flush=True)
            next_fallback = time.monotonic() + 1
            while not stopped:
                if controller.poll() is not None:
                    raise RuntimeError("isolated Controller exited")
                scheduler.wait(0.1)
                scheduler.process_ready(config=cfg, handle_command=handle_fast,
                                        read_result=client.read_result, clear_result=client.clear_result)
                # Usage remains outside the fast lane. Only the same fixture
                # executor services it, without racing the fast transport.
                if time.monotonic() >= next_fallback:
                    next_fallback = time.monotonic() + 1
                    pending = client.read_result()
                    if pending is not None:
                        repo.apply_result(agent, pending)
                        client.clear_result(pending["command_id"])
                    command = None if repo.interactive_work_ready(agent) else repo.command_for_interactive_agent(agent, reads_only=False)
                    if command is not None:
                        if command["action"] not in {"list", "read_text", "usage"}:
                            raise RuntimeError("unexpected mutation in read-only fixture")
                        result = client.handle_command(cfg, command)
                        metrics["fallback_usage" if command["action"] == "usage" else "fallback_read"] += 1
                        save_metrics()
                        repo.apply_result(agent, result)
                        client.clear_result(command["command_id"])
        finally:
            scheduler.configure(None, None)
            ready.unlink(missing_ok=True)
            controller.terminate()
            try:
                controller.wait(timeout=10)
            except subprocess.TimeoutExpired:
                controller.kill()
                controller.wait(timeout=5)


if __name__ == "__main__":
    main()
