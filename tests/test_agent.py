import contextlib
import io
import json
import os
import stat
import subprocess
import tempfile
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, HTTPServer

from zhost import agent as ag

D = "a" * 32
TOKEN = "tok-secret-123456"
NOW = 1_000_000


class FakeService:
    def __init__(self):
        self.jobs = []
        self.reports = []
        self.archive = b"ARCHIVE"
        self.registered = None
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body=b""):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self):
                return json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))

            def do_POST(self):
                if self.path == "/machines":
                    outer.registered = self._body()
                    return self._send(201, json.dumps({"machine_id": 7, "token": TOKEN}).encode())
                if self.headers.get("Authorization") != "Bearer " + TOKEN:
                    return self._send(401)
                outer.reports.append((self.path.rsplit("/", 1)[1], self._body()))
                self._send(204)

            def do_GET(self):
                if self.headers.get("Authorization") != "Bearer " + TOKEN:
                    return self._send(401)
                if self.path == "/agent/jobs":
                    return self._send(200, json.dumps(outer.jobs).encode())
                if self.path.endswith("/archive"):
                    return self._send(200, outer.archive)
                self._send(404)

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class FakeDocker:
    def __init__(self):
        self.calls = []
        self.inputs = []
        self.running = set()
        self.images = set()
        self.build_rc = 0
        self.build_err = b""
        self.removed = []

    def __call__(self, cmd, input=None, capture_output=True, timeout=None):
        args = cmd[1:]
        self.calls.append(args)
        rc, out, err = 0, b"", b""
        if args[0] == "build":
            self.inputs.append(input)
            rc, err = self.build_rc, self.build_err
            if rc == 0:
                self.images.add(args[args.index("-t") + 1])
        elif args[0] == "ps":
            out = "\n".join("zhost-" + d for d in self.running).encode()
        elif args[0] == "images":
            out = "\n".join(sorted(self.images)).encode()
        elif args[0] == "rmi":
            self.images.discard(args[-1])
            self.removed.append(args[-1])
        elif args[0] == "image":
            rc = 0 if args[2] in self.images else 1
        elif args[0] == "run":
            self.running.add(args[args.index("--name") + 1][6:])
        elif args[0] == "rm":
            self.running.discard(args[-1][6:])
        return subprocess.CompletedProcess(cmd, rc, out, err)

    def verbs(self):
        return [c[0] for c in self.calls]


class AgentCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "var", "agent.json")
        self.svc = FakeService()
        self.addCleanup(self.svc.close)
        self.docker = FakeDocker()

    def agent(self, url=None):
        a = ag.Agent(self.state, self.svc.url if url is None else url, runner=self.docker)
        a.state["token"] = TOKEN
        return a

    def job(self, state, paid):
        self.svc.jobs = [{"deploy_id": D, "port": 8080, "state": state, "paid_until": paid}]


class RunArgs(unittest.TestCase):
    def test_exact_args(self):
        self.assertEqual(ag.docker_run_args(D, 8080, 40000), [
            "run", "-d", "--name", "zhost-" + D,
            "--memory", "256m", "--memory-swap", "256m", "--cpus", "0.5",
            "--pids-limit", "64", "--security-opt", "no-new-privileges",
            "--cap-drop", "ALL", "--read-only", "--tmpfs", "/tmp",
            "--log-driver", "none", "--restart", "no",
            "-p", "40000:8080", "zhost-" + D])

    def test_no_forbidden(self):
        args = ag.docker_run_args(D, 80, 1)
        for bad in ("--privileged", "-v", "--volume", "--network", "--net", "--cap-add",
                    "--pid", "--ipc", "--device", "--mount"):
            self.assertNotIn(bad, args)

    def test_validation(self):
        for bad in ("a" * 31, "A" * 32, "a" * 32 + "x", "../x", "", None, "a" * 31 + "\n"):
            with self.assertRaises(ValueError):
                ag.docker_run_args(bad, 80, 1)
        for bad in (0, 65536, -1, "80", None, True, 80.0):
            with self.assertRaises(ValueError):
                ag.docker_run_args(D, bad, 1)


class BuildArgs(unittest.TestCase):
    def test_exact_args(self):
        self.assertEqual(ag.docker_build_args(D), [
            "build", "-q", "--memory", "512m", "--memory-swap", "512m",
            "--cpu-period", "100000", "--cpu-quota", "100000", "--force-rm",
            "-t", "zhost-" + D, "-"])
        self.assertEqual(ag.BUILD_TIMEOUT, 300)


class Build(AgentCase):
    def test_build_ok_then_run(self):
        self.job("assigned", NOW + 3600)
        self.agent().step(NOW)
        self.assertEqual(self.docker.inputs, [b"ARCHIVE"])
        self.assertIn(ag.docker_build_args(D), self.docker.calls)
        states = [r[1]["state"] for r in self.svc.reports]
        self.assertEqual(states, ["building", "ready", "running"])
        self.assertTrue(1 <= self.svc.reports[-1][1]["host_port"] <= 65535)

    def test_build_failed(self):
        self.docker.build_rc = 1
        self.docker.build_err = b"x" * 3000 + b"boom"
        self.job("assigned", NOW + 3600)
        self.agent().step(NOW)
        last = self.svc.reports[-1][1]
        self.assertEqual(last["state"], "failed")
        self.assertTrue(last["error"].endswith("boom"))
        self.assertLessEqual(len(last["error"]), 2000)
        self.assertNotIn("run", self.docker.verbs())

    def test_archive_too_big(self):
        self.svc.archive = b"x" * (ag.MAX_ARCHIVE + 1)
        self.job("assigned", NOW + 3600)
        self.agent().step(NOW)
        self.assertEqual(self.svc.reports[-1][1]["state"], "failed")
        self.assertNotIn("build", self.docker.verbs())


class Start(AgentCase):
    def test_start_only_if_paid(self):
        self.job("ready", NOW)
        a = self.agent()
        a.step(NOW)
        self.assertNotIn("run", self.docker.verbs())
        self.job("ready", NOW + 10)
        a.step(NOW)
        self.assertIn("run", self.docker.verbs())
        self.assertEqual(self.svc.reports[-1][1]["state"], "running")

    def test_extension_does_not_restart(self):
        self.job("ready", NOW + 10)
        a = self.agent()
        a.step(NOW)
        n = self.docker.verbs().count("run")
        self.job("running", NOW + 7200)
        a.step(NOW + 5)
        self.assertEqual(self.docker.verbs().count("run"), n)
        self.assertEqual(a.state["replicas"][D], NOW + 7200)

    def test_bad_job_skipped(self):
        self.svc.jobs = [{"deploy_id": "x; rm", "port": 80, "state": "ready", "paid_until": NOW + 9},
                         {"deploy_id": D, "port": 0, "state": "ready", "paid_until": NOW + 9}]
        self.agent().step(NOW)
        self.assertNotIn("run", self.docker.verbs())


class Deadline(AgentCase):
    def test_stop_when_service_down(self):
        self.job("ready", NOW + 10)
        a = self.agent()
        a.step(NOW)
        self.assertEqual(self.docker.running, {D})
        a2 = self.agent(url="http://127.0.0.1:1")
        a2.step(NOW + 11)
        self.assertEqual(self.docker.running, set())

    def test_keeps_running_before_deadline(self):
        self.job("ready", NOW + 10)
        self.agent().step(NOW)
        self.agent(url="http://127.0.0.1:1").step(NOW + 5)
        self.assertEqual(self.docker.running, {D})

    def test_after_restart_expired_or_unknown(self):
        self.job("ready", NOW + 10)
        self.agent().step(NOW)
        # «перезапуск»: новый объект читает срок из файла
        b = ag.Agent(self.state, "http://127.0.0.1:1", runner=self.docker)
        self.assertEqual(b.state["replicas"][D], NOW + 10)
        b.step(NOW + 20)
        self.assertEqual(self.docker.running, set())
        # контейнер без срока в файле
        self.docker.running.add("b" * 32)
        b.step(NOW)
        self.assertEqual(self.docker.running, set())

    def test_service_expiry_stops(self):
        self.job("ready", NOW + 100)
        a = self.agent()
        a.step(NOW)
        self.job("running", NOW + 1)
        a.step(NOW + 2)
        self.assertEqual(self.docker.running, set())
        self.assertEqual(self.svc.reports[-1][1], {"state": "stopped"})


E = "b" * 32


class Recovery(AgentCase):
    def test_lost_ready_is_resent(self):
        self.docker.images.add("zhost-" + D)
        self.job("building", 0)
        self.agent().step(NOW)
        self.assertEqual([r[1]["state"] for r in self.svc.reports], ["ready"])
        self.assertNotIn("build", self.docker.verbs())
        self.assertNotIn("run", self.docker.verbs())

    def test_lost_running_is_resent(self):
        self.job("ready", NOW + 100)
        a = self.agent()
        a.step(NOW)
        port = self.svc.reports[-1][1]["host_port"]
        self.svc.reports.clear()
        a.step(NOW + 1)  # сервис всё ещё считает копию ready
        self.assertEqual(self.svc.reports, [(D, {"state": "running", "host_port": port})])
        self.assertEqual(self.docker.verbs().count("run"), 1)

    def test_running_without_known_port_restarts(self):
        self.docker.running.add(D)
        self.job("stopped", NOW + 100)
        self.agent().step(NOW)
        self.assertEqual(self.docker.verbs().count("run"), 1)
        self.assertEqual(self.svc.reports[-1][1]["state"], "running")


class Scheduling(AgentCase):
    def test_one_build_per_step_and_expired_stopped(self):
        self.docker.running.add(D)
        self.svc.jobs = [
            {"deploy_id": E, "port": 80, "state": "assigned", "paid_until": NOW + 99},
            {"deploy_id": "c" * 32, "port": 80, "state": "assigned", "paid_until": NOW + 99},
            {"deploy_id": D, "port": 80, "state": "running", "paid_until": NOW + 1}]
        a = self.agent()
        a.step(NOW + 2)
        self.assertEqual(self.docker.verbs().count("build"), 1)
        self.assertNotIn(D, self.docker.running)
        stop_i = self.docker.calls.index(["rm", "-f", "-v", "zhost-" + D])
        build_i = self.docker.verbs().index("build")
        self.assertLess(stop_i, build_i)
        a.step(NOW + 3)
        self.assertEqual(self.docker.verbs().count("build"), 2)

    def test_expiry_during_long_step(self):
        clock = [0.0]
        docker = self.docker

        def slow(cmd, **kw):
            if cmd[1] == "build":
                clock[0] += 400
            return docker(cmd, **kw)

        a = ag.Agent(self.state, self.svc.url, runner=slow, mono=lambda: clock[0])
        a.state["token"] = TOKEN
        self.svc.jobs = [{"deploy_id": E, "port": 80, "state": "assigned", "paid_until": NOW + 100}]
        a.step(NOW)  # сборка длится дольше оплаченного срока: не запускать
        self.assertNotIn("run", docker.verbs())


class Cleanup(AgentCase):
    def test_images_removed(self):
        self.docker.images.update({"zhost-" + D, "zhost-" + E, "zhost-" + "c" * 32,
                                   "other", "zhost-short"})
        self.svc.jobs = [{"deploy_id": D, "port": 80, "state": "failed", "paid_until": 0},
                         {"deploy_id": "c" * 32, "port": 80, "state": "ready", "paid_until": 0}]
        self.agent().step(NOW)
        self.assertEqual(sorted(self.docker.removed), sorted(["zhost-" + D, "zhost-" + E]))
        self.assertIn("other", self.docker.images)

    def test_rm_removes_volumes(self):
        self.docker.running.add(D)
        self.agent(url="http://127.0.0.1:1").step(NOW)
        self.assertIn(["rm", "-f", "-v", "zhost-" + D], self.docker.calls)


class Register(AgentCase):
    def _register(self):
        kf = os.path.join(self.tmp.name, "vk")
        with open(kf, "w") as f:
            f.write("zxviewSECRETKEY\n")
        os.environ["ZHOST_SERVICE"] = self.svc.url
        self.addCleanup(os.environ.pop, "ZHOST_SERVICE", None)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            ag.main(["register", "--price-zat-hour", "1", "--base-url", "http://h:1",
                     "--viewing-key-file", kf, "--state", self.state])
        return out.getvalue() + err.getvalue()

    def test_register_secret(self):
        os.environ["ZHOST_REGISTER_SECRET"] = "reg-secret-xyz"
        self.addCleanup(os.environ.pop, "ZHOST_REGISTER_SECRET", None)
        shown = self._register()
        self.assertEqual(self.svc.registered["secret"], "reg-secret-xyz")
        self.assertNotIn("reg-secret-xyz", shown)

    def test_register_without_secret(self):
        os.environ.pop("ZHOST_REGISTER_SECRET", None)
        self._register()
        self.assertNotIn("secret", self.svc.registered)

    def test_register_and_secrets(self):
        kf = os.path.join(self.tmp.name, "vk")
        with open(kf, "w") as f:
            f.write("zxviewSECRETKEY\n")
        os.environ["ZHOST_SERVICE"] = self.svc.url
        self.addCleanup(os.environ.pop, "ZHOST_SERVICE", None)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = ag.main(["register", "--price-zat-hour", "100", "--base-url", "http://h:1",
                          "--viewing-key-file", kf, "--state", self.state, "--gpu",
                          "--gpu-power", "8"])
        self.assertEqual(rc, 0)
        self.assertEqual(self.svc.registered["viewing_key"], "zxviewSECRETKEY")
        self.assertEqual(self.svc.registered["mem_mb"], 1024)
        self.assertTrue(self.svc.registered["gpu"])
        self.assertEqual(self.svc.registered["gpu_power"], 8)
        self.assertEqual(self.svc.registered["price_zat_hour"], 100)
        shown = out.getvalue() + err.getvalue()
        self.assertIn("7", shown)
        self.assertNotIn(TOKEN, shown)
        self.assertNotIn("SECRETKEY", shown)
        with open(self.state) as f:
            self.assertEqual(json.load(f)["token"], TOKEN)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(self.state).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.state)).st_mode), 0o700)

    def test_step_output_has_no_token(self):
        self.job("assigned", NOW + 100)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.agent().step(NOW)
        shown = out.getvalue() + err.getvalue()
        self.assertIn("running " + D, shown)
        self.assertNotIn(TOKEN, shown)



class JobDocker(FakeDocker):
    def __init__(self, stdout=b"", stderr=b"", rc=0, timeout=False):
        super().__init__()
        self.stdout, self.stderr, self.rc, self.timeout = stdout, stderr, rc, timeout
        self.run_timeout = None

    def __call__(self, cmd, input=None, capture_output=True, timeout=None):
        if cmd[1] == "run":
            self.calls.append(cmd[1:])
            self.run_timeout = timeout
            if self.timeout:
                raise subprocess.TimeoutExpired(cmd, timeout)
            return subprocess.CompletedProcess(cmd, self.rc, self.stdout, self.stderr)
        return super().__call__(cmd, input, capture_output, timeout)


class GpuJobArgs(unittest.TestCase):
    def setUp(self):
        os.environ.pop("ZHOST_NO_GPU_FLAG", None)
        self.addCleanup(os.environ.pop, "ZHOST_NO_GPU_FLAG", None)

    def test_exact_args(self):
        self.assertEqual(ag.docker_job_args(D), [
            "run", "--rm", "--name", "zhost-job-" + D, "--gpus", "all",
            "--memory", "2g", "--memory-swap", "2g", "--cpus", "0.5",
            "--pids-limit", "256", "--security-opt", "no-new-privileges",
            "--cap-drop", "ALL", "--read-only", "--tmpfs", "/tmp",
            "--network", "none", "zhost-job-" + D])

    def test_no_forbidden(self):
        args = ag.docker_job_args(D)
        for bad in ("--privileged", "-p", "--publish", "-v", "--volume", "--cap-add", "-d",
                    "--log-driver", "--pid", "--ipc", "--device"):
            self.assertNotIn(bad, args)
        self.assertEqual(args[args.index("--network") + 1], "none")

    def test_debug_variable_drops_gpus(self):
        os.environ["ZHOST_NO_GPU_FLAG"] = "1"
        self.assertNotIn("--gpus", ag.docker_job_args(D))

    def test_bad_id(self):
        for bad in ("x", D.upper(), D + "a", "../" + D, None, 5):
            with self.assertRaises(ValueError):
                ag.docker_job_args(bad)

    def test_build_tag(self):
        args = ag.docker_build_args(D, "zhost-job-" + D)
        self.assertEqual(args[args.index("-t") + 1], "zhost-job-" + D)
        self.assertEqual(ag.docker_build_args(D)[-2], "zhost-" + D)


class GpuPower(unittest.TestCase):
    def runner(self, out=b"", rc=0, exc=None):
        calls = []

        def run(cmd, capture_output=True, timeout=None):
            calls.append((cmd, timeout))
            if exc:
                raise exc
            return subprocess.CompletedProcess(cmd, rc, out, b"")

        run.calls = calls
        return run

    def test_sum_of_memory_in_gb(self):
        run = self.runner(b"8192\n16384\n")
        self.assertEqual(ag.detect_gpu_power(run), 24)
        cmd, timeout = run.calls[0]
        self.assertEqual(cmd, ["nvidia-smi", "--query-gpu=memory.total",
                               "--format=csv,noheader,nounits"])
        self.assertEqual(timeout, 10)

    def test_minimum_one(self):
        self.assertEqual(ag.detect_gpu_power(self.runner(b"512\n")), 1)

    def test_unavailable_gives_hint(self):
        for run in (self.runner(exc=FileNotFoundError()), self.runner(rc=9),
                    self.runner(b"N/A\n"), self.runner(exc=subprocess.TimeoutExpired("x", 10))):
            with self.assertRaises(ag.AgentError) as cm:
                ag.detect_gpu_power(run)
            self.assertIn("--gpu-power", str(cm.exception))


class GpuRegister(AgentCase):
    def register(self, *extra):
        kf = os.path.join(self.tmp.name, "vk")
        with open(kf, "w") as f:
            f.write("zxview\n")
        os.environ["ZHOST_SERVICE"] = self.svc.url
        self.addCleanup(os.environ.pop, "ZHOST_SERVICE", None)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = ag.main(["register", "--price-zat-hour", "1", "--base-url", "http://h:1",
                          "--viewing-key-file", kf, "--state", self.state, *extra])
        return rc, err.getvalue()

    def test_measured_when_not_given(self):
        with mock.patch.object(ag, "detect_gpu_power", return_value=4):
            self.assertEqual(self.register("--gpu")[0], 0)
        self.assertEqual(self.svc.registered["gpu_power"], 4)

    def test_explicit_power_skips_measurement(self):
        with mock.patch.object(ag, "detect_gpu_power", side_effect=AssertionError):
            self.assertEqual(self.register("--gpu", "--gpu-power", "9")[0], 0)
        self.assertEqual(self.svc.registered["gpu_power"], 9)

    def test_no_nvidia_smi_is_error(self):
        with mock.patch.object(ag, "detect_gpu_power", side_effect=ag.AgentError("hint --gpu-power")):
            rc, err = self.register("--gpu")
        self.assertEqual(rc, 1)
        self.assertIn("--gpu-power", err)
        self.assertIsNone(self.svc.registered)

    def test_without_gpu_flag_power_zero(self):
        self.assertEqual(self.register()[0], 0)
        self.assertEqual(self.svc.registered["gpu_power"], 0)
        self.assertFalse(self.svc.registered["gpu"])


class RunJob(AgentCase):
    def make(self, docker, times=(0.0, 1.2)):
        self.docker = docker
        seq = iter(times)
        a = ag.Agent(self.state, "http://unused", runner=docker, mono=lambda: next(seq))
        self.calls = []
        self.fail_running = False

        def http(method, path, body=None, **kw):
            self.calls.append((method, path, body))
            if path.endswith("/archive"):
                return b"ARCHIVE"
            if body == {"state": "running"} and self.fail_running:
                raise ag.AgentError("network error")
            return b""

        a._http = http
        return a

    def reports(self):
        return [c[2] for c in self.calls if c[0] == "POST"]

    def test_success(self):
        a = self.make(JobDocker(b"hello\n"))
        a.run_job(D, 30)
        self.assertEqual(self.reports(), [{"state": "running"},
                                          {"state": "done", "seconds": 2, "output": "hello\n"}])
        self.assertEqual(self.docker.run_timeout, 30)
        self.assertEqual(self.docker.inputs, [b"ARCHIVE"])
        self.assertIn(["run", "--rm", "--name"], [c[:3] for c in self.docker.calls])
        self.assertEqual(self.docker.removed, ["zhost-job-" + D])  # образ удалён
        self.assertEqual(self.calls[1][1], "/agent/deploys/%s/archive" % D)

    def test_minimum_one_second(self):
        a = self.make(JobDocker(b"x"), times=(5.0, 5.0))
        a.run_job(D, 30)
        self.assertEqual(self.reports()[-1]["seconds"], 1)

    def test_output_tail_limited(self):
        a = self.make(JobDocker(b"a" * 70000 + b"END"))
        a.run_job(D, 30)
        out = self.reports()[-1]["output"]
        self.assertEqual(len(out), ag.MAX_OUTPUT)
        self.assertTrue(out.endswith("END"))

    def test_timeout_reports_failed_and_removes_container(self):
        a = self.make(JobDocker(timeout=True))
        a.run_job(D, 5)
        self.assertEqual(self.reports()[-1], {"state": "failed", "output": "timeout"})
        self.assertIn(["rm", "-f", "-v", "zhost-job-" + D], self.docker.calls)
        self.assertEqual(self.docker.removed, ["zhost-job-" + D])

    def test_build_failure(self):
        d = JobDocker()
        d.build_rc, d.build_err = 1, b"no such base image"
        a = self.make(d)
        a.run_job(D, 30)
        last = self.reports()[-1]
        self.assertEqual(last["state"], "failed")
        self.assertIn("no such base image", last["output"])
        self.assertNotIn("run", d.verbs())

    def test_nonzero_exit_is_failed(self):
        a = self.make(JobDocker(b"partial", b"boom", rc=3))
        a.run_job(D, 30)
        last = self.reports()[-1]
        self.assertEqual(last["state"], "failed")
        self.assertIn("exit code 3", last["output"])
        self.assertIn("boom", last["output"])

    def test_running_report_lost_does_nothing(self):
        a = self.make(JobDocker(b"x"))
        self.fail_running = True
        a.run_job(D, 30)
        self.assertNotIn("build", self.docker.verbs())

    def test_bad_id_rejected(self):
        a = self.make(JobDocker())
        with self.assertRaises(ValueError):
            a.run_job("../x", 30)
        self.assertEqual(self.docker.calls, [])

    def test_gpu_step_starts_one_thread(self):
        a = self.make(JobDocker())
        ran = []
        gate = threading.Event()

        def fake_run(job_id, max_seconds):
            ran.append((job_id, max_seconds))
            gate.wait(5)

        a.run_job = fake_run
        a._json = lambda *x, **k: [{"job_id": D, "max_seconds": 30}]
        a.gpu_step()
        a.gpu_step()  # задача ещё идёт: второй поток не запускается
        gate.set()
        a._job_thread.join()
        self.assertEqual(ran, [(D, 30)])

    def test_gpu_step_ignores_bad_answers(self):
        a = self.make(JobDocker())
        a.run_job = lambda *x: self.fail("must not run")
        for answer in ([], None, [{"job_id": "zz", "max_seconds": 30}],
                       [{"job_id": D, "max_seconds": 999}], [{"job_id": D}], "x"):
            a._json = lambda *x, _a=answer, **k: _a
            a.gpu_step()
        self.assertIsNone(a._job_thread)


class FakeOwnerWallet:
    def __init__(self):
        self.n = 0
        self.entries = []
        self.fail = False

    def new_address(self, name):
        if self.fail:
            raise RuntimeError("secret-wallet-text")
        self.n += 1
        return "u1own%d" % self.n

    def incoming(self, name):
        if self.fail:
            raise RuntimeError("secret-wallet-text")
        return list(self.entries)

    def add(self, i, amount=100, conf=1, address="u1own1", memo=D, vout=0):
        self.entries.append({"txid": "%064x" % i, "output_index": vout, "address": address,
                             "amount_zat": amount, "memo": memo, "confirmations": conf})


class SelfWallet(AgentCase):
    def setUp(self):
        super().setUp()
        self.owner = FakeOwnerWallet()
        os.environ["ZHOST_SERVICE"] = self.svc.url
        self.addCleanup(os.environ.pop, "ZHOST_SERVICE", None)

    def make(self, need=0):
        a = self.agent()
        a.wallet = self.owner
        a.state["self_wallet"] = True
        a.state["issued_addresses"] = ["u1own1"]
        self.svc.jobs = {"jobs": [], "need_addresses": need}
        return a

    def sent(self, kind):
        return [b for k, b in self.svc.reports if k == kind]

    def register(self, *extra, env=None):
        out, err = io.StringIO(), io.StringIO()
        for k in ("ZHOST_AGENT_WALLET", "ZHOST_AGENT_WALLET_NAME"):
            os.environ.pop(k, None)
        for k, v in (env or {}).items():
            os.environ[k] = v
            self.addCleanup(os.environ.pop, k, None)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = ag.main(["register", "--price-zat-hour", "1", "--base-url", "http://h:1",
                          "--state", self.state, *extra])
        return rc, out.getvalue() + err.getvalue()

    def test_register_without_key_file_uses_env(self):
        rc, shown = self.register(env={"ZHOST_AGENT_WALLET": "http://user:pass-secret@127.0.0.1:1"})
        self.assertEqual(rc, 0)
        self.assertNotIn("viewing_key", self.svc.registered)
        self.assertIs(self.svc.registered["self_wallet"], True)
        self.assertNotIn("pass-secret", shown)
        with open(self.state) as f:
            st = json.load(f)
        self.assertEqual((st["token"], st["self_wallet"]), (TOKEN, True))

    def test_register_with_neither_fails(self):
        rc, shown = self.register()
        self.assertNotEqual(rc, 0)
        self.assertIsNone(self.svc.registered)
        self.assertIn("ZHOST_AGENT_WALLET", shown)
        self.assertFalse(os.path.exists(self.state))

    def test_register_with_key_file_is_not_self_wallet(self):
        kf = os.path.join(self.tmp.name, "vk")
        with open(kf, "w") as f:
            f.write("zxviewKEY\n")
        rc, _ = self.register("--viewing-key-file", kf)
        self.assertEqual(rc, 0)
        self.assertEqual(self.svc.registered["viewing_key"], "zxviewKEY")
        with open(self.state) as f:
            self.assertNotIn("self_wallet", json.load(f))

    def test_step_tops_up_addresses_and_reports_payments(self):
        a = self.make(need=3)
        self.owner.add(1, address="u1own1")
        self.owner.add(2, amount=5, vout=1)
        self.owner.add(3, conf=-1)            # конфликтующая
        self.owner.add(4, amount=0)           # пустая
        self.owner.add(5, address="t1transparent")
        a.step(NOW)
        self.assertEqual(self.sent("addresses"), [{"addresses": ["u1own1", "u1own2", "u1own3"]}])
        self.assertEqual(a.state["issued_addresses"], ["u1own1", "u1own1", "u1own2", "u1own3"])
        self.assertEqual(self.sent("payments"), [{"payments": [
            {"txid": "%064x" % 1, "vout": 0, "address": "u1own1", "amount_zat": 100, "memo": D},
            {"txid": "%064x" % 2, "vout": 1, "address": "u1own1", "amount_zat": 5, "memo": D}]}])
        a.step(NOW + 5)  # подтверждённое не отправляется повторно
        self.assertEqual(len(self.sent("payments")), 1)

    def test_only_issued_addresses_are_reported_and_list_survives_reload(self):
        a = self.make(need=2)
        a.state["issued_addresses"] = []
        self.owner.add(1, address="u1foreign")
        self.owner.add(2, address="u1own1")  # будет выдан первым
        a.step(NOW)
        self.assertEqual([p["address"] for b in self.sent("payments") for p in b["payments"]],
                         ["u1own1"])
        b = self.agent()  # перезагрузка из файла состояния
        self.assertEqual(b.state["issued_addresses"], ["u1own1", "u1own2"])

    def test_issued_saved_before_post_and_capped(self):
        a = self.make(need=2)
        a.state["issued_addresses"] = ["u1old%d" % i for i in range(ag.MAX_ISSUED)]
        a.service = "http://127.0.0.1:1"  # отправка не удастся
        with contextlib.redirect_stdout(io.StringIO()):
            a.wallet_step(2)
        b = self.agent()
        self.assertEqual(len(b.state["issued_addresses"]), ag.MAX_ISSUED)
        self.assertEqual(b.state["issued_addresses"][-2:], ["u1own1", "u1own2"])

    def test_top_up_is_capped_and_skipped_when_zero(self):
        a = self.make(need=0)
        a.step(NOW)
        self.assertEqual(self.sent("addresses"), [])
        self.svc.jobs["need_addresses"] = 50
        a.step(NOW + 5)
        self.assertEqual(len(self.sent("addresses")[0]["addresses"]), 16)

    def test_payments_sent_in_chunks_of_200(self):
        a = self.make()
        for i in range(1, 451):
            self.owner.add(i)
        a.step(NOW)
        self.assertEqual([len(b["payments"]) for b in self.sent("payments")], [200, 200, 50])

    def test_restart_resends_everything(self):
        a = self.make()
        self.owner.add(1)
        a.step(NOW)
        b = self.make()
        b.step(NOW + 5)
        self.assertEqual(len(self.sent("payments")), 2)

    def test_wallet_error_does_not_stop_step(self):
        a = self.make(need=2)
        self.svc.jobs["jobs"] = [{"deploy_id": D, "port": 8080, "state": "assigned",
                                  "paid_until": NOW + 100}]
        self.owner.fail = True
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            a.step(NOW)
        self.assertIn("wallet sync error RuntimeError", out.getvalue())
        self.assertNotIn("secret-wallet-text", out.getvalue())
        self.assertIn("running " + D, out.getvalue())  # контейнер обработан

    def test_network_error_does_not_raise(self):
        a = self.make(need=1)
        self.owner.add(1)
        a.service = "http://127.0.0.1:1"
        with contextlib.redirect_stdout(io.StringIO()):
            a.wallet_step(1)  # сервис недоступен: только строка в журнале

    def test_deadline_enforced_before_any_wallet_call(self):
        a = self.make()
        a.state["replicas"] = {D: NOW - 1}
        self.docker.running = {D}
        order = []
        a.wallet_step = lambda need: order.append("wallet")
        orig = a.enforce
        a.enforce = lambda *x, **k: (order.append("enforce"), orig(*x, **k))[1]
        a.step(NOW)
        self.assertEqual(order[0], "enforce")

    def test_viewing_key_machine_list_answer_still_works(self):
        a = self.agent()
        self.job("assigned", NOW + 100)
        a.step(NOW)
        self.assertEqual(self.sent("addresses"), [])


if __name__ == "__main__":
    unittest.main()
