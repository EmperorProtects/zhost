"""Агент машины: регистрация, сборка и запуск чужих приложений в контейнерах.

Только стандартная библиотека; работает на Linux и в Windows с Docker Desktop.
Чужой код запускается только в контейнере с лимитами и без привилегий (docker_run_args).
Срок оплаты каждой копии хранится в файле состояния агента и соблюдается по его часам,
даже когда сервис недоступен. Токен и ключ просмотра нигде не печатаются.

Режим собственного кошелька (регистрация без ключа просмотра): сервис не знает ключа машины,
поэтому агент берёт свежие адреса у кошелька владельца (ZHOST_AGENT_WALLET, адрес может
содержать пароль и не печатается) и сам присылает сервису свои входящие платежи. Агент может
солгать только в ущерб себе: выдуманный платёж лишь заставит его работать бесплатно.
Сообщаются только платежи на адреса, выданные самим агентом (issued_addresses в файле
состояния): остальная история кошелька владельца сервису не уходит.
"""
import argparse
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from zhost import net
from zhost.wallet import Wallet, _is_shielded

DEFAULT_STATE = os.path.join("var", "agent.json")
POLL_SECONDS = 5
HTTP_TIMEOUT = 10
ARCHIVE_TIMEOUT = 120
BUILD_TIMEOUT = 300
MAX_ARCHIVE = 20 * 1024 * 1024
MAX_ERROR = 2000
MAX_JSON = 1024 * 1024
_ID = re.compile(r"[0-9a-f]{32}\Z")
MAX_OUTPUT = 65536  # байт результата задачи
NVIDIA_SMI = ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"]
_CONTAINER = re.compile(r"zhost-([0-9a-f]{32})\Z")  # имя контейнера и образа
MAX_NEW_ADDRESSES = 16  # адресов за один запрос
PAYMENT_CHUNK = 200  # платежей в одном отчёте
MAX_ADDRESS = 512
MAX_ISSUED = 2000  # сколько последних выданных адресов помнить


class AgentError(Exception):
    pass


def check_deploy_id(deploy_id):
    if not isinstance(deploy_id, str) or not _ID.match(deploy_id):
        raise ValueError("bad deploy_id")
    return deploy_id


def check_port(port):
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("bad port")
    return port


def docker_run_args(deploy_id, port, host_port):
    """Список аргументов `docker run` (без самой программы docker). Чистая функция."""
    check_deploy_id(deploy_id)
    check_port(port)
    check_port(host_port)
    name = "zhost-" + deploy_id
    return [
        "run", "-d",
        "--name", name,
        "--memory", "256m",
        "--memory-swap", "256m",
        "--cpus", "0.5",
        "--pids-limit", "64",
        "--security-opt", "no-new-privileges",
        "--cap-drop", "ALL",
        "--read-only",
        "--tmpfs", "/tmp",
        "--log-driver", "none",
        "--restart", "no",
        "-p", "%d:%d" % (host_port, port),
        name,
    ]


def docker_build_args(deploy_id, tag=None):
    """Список аргументов `docker build` с лимитами: Dockerfile чужой. Чистая функция."""
    return ["build", "-q",
            "--memory", "512m", "--memory-swap", "512m",
            "--cpu-period", "100000", "--cpu-quota", "100000",
            "--force-rm",
            "-t", tag or "zhost-" + check_deploy_id(deploy_id), "-"]


def job_name(job_id):
    return "zhost-job-" + check_deploy_id(job_id)  # имя и контейнера, и образа задачи


def docker_job_args(job_id):
    """Аргументы `docker run` разовой задачи на GPU: до завершения, без портов и сети, без
    привилегий. Журнал контейнера не отключается: из него берётся результат. Чистая функция."""
    name = job_name(job_id)
    gpus = [] if os.environ.get("ZHOST_NO_GPU_FLAG") == "1" else ["--gpus", "all"]  # только отладка
    return ["run", "--rm", "--name", name, *gpus,
            "--memory", "2g", "--memory-swap", "2g", "--cpus", "0.5",
            "--pids-limit", "256", "--security-opt", "no-new-privileges",
            "--cap-drop", "ALL", "--read-only", "--tmpfs", "/tmp",
            "--network", "none", name]


def detect_gpu_power(runner=subprocess.run):
    """Мощность по видеопамяти: сумма МБ // 1024, минимум 1. Нет nvidia-smi -> AgentError."""
    hint = "не удалось измерить видеокарту (nvidia-smi); укажите --gpu-power N"
    try:
        r = runner(NVIDIA_SMI, capture_output=True, timeout=10)
        if r.returncode != 0:
            raise AgentError(hint)
        total = sum(int(x) for x in (r.stdout or b"").decode(errors="replace").split())
    except (OSError, subprocess.TimeoutExpired, ValueError):
        raise AgentError(hint) from None
    return min(1024, max(1, total // 1024))


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        return s.getsockname()[1]


def write_private(path, data):
    """Записать файл, создав его сразу с правами владельца (в Windows chmod почти без эффекта)."""
    d = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(d):
        os.makedirs(d, mode=0o700, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def log(msg):
    print(msg, flush=True)


class Agent:
    def __init__(self, state_path=DEFAULT_STATE, service=None, docker="docker",
                 runner=subprocess.run, mono=time.monotonic, wallet=None, wallet_name="owner"):
        self.mono = mono
        self.wallet = wallet  # кошелёк владельца, только в режиме собственного кошелька
        self.wallet_name = wallet_name
        self._acked = set()  # (txid, vout) платежей, о которых сервис уже подтвердил приём
        self.state_path = state_path
        self.service = (service or "").rstrip("/")
        self.docker = docker
        self.runner = runner
        self.state = self._load()
        self._job_thread = None

    # --- состояние ---

    def _load(self):
        try:
            with open(self.state_path, "rb") as f:
                st = json.loads(f.read(MAX_JSON))
        except (OSError, ValueError):
            return {"replicas": {}, "ports": {}}
        if not isinstance(st, dict):
            return {"replicas": {}, "ports": {}}
        issued = st.get("issued_addresses")
        st["issued_addresses"] = [a for a in (issued if isinstance(issued, list) else [])
                                  if isinstance(a, str)][-MAX_ISSUED:]
        reps = st.get("replicas")
        st["replicas"] = {k: v for k, v in (reps.items() if isinstance(reps, dict) else [])
                          if isinstance(k, str) and _ID.match(k)
                          and isinstance(v, int) and not isinstance(v, bool)}
        ports = st.get("ports")
        st["ports"] = {k: v for k, v in (ports.items() if isinstance(ports, dict) else [])
                       if k in st["replicas"] and isinstance(v, int)
                       and not isinstance(v, bool) and 1 <= v <= 65535}
        return st

    def _save(self):
        write_private(self.state_path, json.dumps(self.state).encode())

    # --- сеть ---

    def _http(self, method, path, body=None, timeout=HTTP_TIMEOUT, limit=MAX_JSON, auth=True):
        if not self.service.startswith(("http://", "https://")):
            raise AgentError("bad service url")
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.service + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if auth:
            req.add_header("Authorization", "Bearer " + str(self.state.get("token", "")))
        try:
            with net.opener().open(req, timeout=timeout) as resp:
                out = resp.read(limit + 1)
        except urllib.error.HTTPError as e:
            raise AgentError("http %d" % e.code) from None
        except (urllib.error.URLError, OSError, ValueError):
            raise AgentError("network error") from None
        if len(out) > limit:
            raise AgentError("response too large")
        return out

    def _json(self, method, path, body=None, **kw):
        out = self._http(method, path, body, **kw)
        try:
            return json.loads(out) if out else None
        except ValueError:
            raise AgentError("bad json") from None

    def report(self, deploy_id, state, **extra):
        body = {"state": state}
        body.update(extra)
        try:
            self._http("POST", "/agent/replicas/" + deploy_id, body)
        except AgentError:
            pass

    def register(self, price_zat_hour, base_url, viewing_key, cpus, mem_mb, gpu, secret=None,
                 gpu_power=0, zns_name=None):
        body = {"price_zat_hour": price_zat_hour, "base_url": base_url, "cpus": cpus,
                "mem_mb": mem_mb, "gpu": bool(gpu), "gpu_power": gpu_power if gpu else 0,
                }
        if viewing_key is None:
            body["self_wallet"] = True
        else:
            body["viewing_key"] = viewing_key
        if secret:
            body["secret"] = secret
        if zns_name:
            body["zns_name"] = zns_name
        res = self._json("POST", "/machines", body, auth=False)
        if not isinstance(res, dict) or "machine_id" not in res or not res.get("token"):
            raise AgentError("bad register response")
        self.state["machine_id"] = res["machine_id"]
        self.state["token"] = res["token"]
        if viewing_key is None:
            self.state["self_wallet"] = True
        else:
            self.state.pop("self_wallet", None)
        self._save()
        return res["machine_id"]

    # --- docker ---

    def _docker(self, *args, input=None, timeout=60):
        try:
            return self.runner([self.docker, *args], input=input, capture_output=True,
                               timeout=timeout)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(args, 124, b"", b"timeout")
        except OSError:
            return subprocess.CompletedProcess(args, 127, b"", b"docker not found")

    def running_containers(self):
        """Идентификаторы деплоев запущенных контейнеров zhost-*; None, если docker не ответил."""
        r = self._docker("ps", "--format", "{{.Names}}", "--filter", "name=zhost-")
        if r.returncode != 0:
            return None
        ids = set()
        for line in (r.stdout or b"").decode(errors="replace").split():
            m = _CONTAINER.match(line.strip())
            if m:
                ids.add(m.group(1))
        return ids

    def has_image(self, deploy_id):
        return self._docker("image", "inspect", "zhost-" + deploy_id).returncode == 0

    def stop(self, deploy_id):
        name = "zhost-" + deploy_id
        self._docker("stop", "-t", "5", name, timeout=30)
        self._docker("rm", "-f", "-v", name, timeout=30)  # -v: убрать анонимные тома
        if self.state["ports"].pop(deploy_id, None) is not None:
            self._save()
        log("stopped " + deploy_id)

    def remove_images(self, listed, running, failed):
        """Удалить образы zhost-<id> копий, которых нет в ответе сервиса или что в failed."""
        r = self._docker("images", "--format", "{{.Repository}}")
        if r.returncode != 0:
            return
        for line in (r.stdout or b"").decode(errors="replace").split():
            m = _CONTAINER.match(line.strip())
            if not m:
                continue
            did = m.group(1)
            if did not in running and (did not in listed or did in failed):
                self._docker("rmi", "-f", "zhost-" + did, timeout=30)
                log("removed image " + did)

    def build(self, deploy_id):
        log("building " + deploy_id)
        self.report(deploy_id, "building")
        try:
            archive = self._http("GET", "/agent/deploys/%s/archive" % deploy_id,
                                 timeout=ARCHIVE_TIMEOUT, limit=MAX_ARCHIVE)
        except AgentError as e:
            if str(e) == "network error":
                return False  # временная ошибка: повторим на следующем шаге
            self.report(deploy_id, "failed", error="archive: " + str(e))
            return False
        r = self._docker(*docker_build_args(deploy_id), input=archive, timeout=BUILD_TIMEOUT)
        if r.returncode != 0:
            text = ((r.stderr or b"") + b"\n" + (r.stdout or b"")).decode(errors="replace")
            self.report(deploy_id, "failed", error=text.strip()[-MAX_ERROR:])
            log("failed " + deploy_id)
            return False
        self.report(deploy_id, "ready")
        return True

    def start(self, deploy_id, port):
        name = "zhost-" + deploy_id
        self._docker("rm", "-f", "-v", name, timeout=30)  # остатки упавшего контейнера
        host_port = free_port()
        r = self._docker(*docker_run_args(deploy_id, port, host_port))
        if r.returncode != 0:
            text = ((r.stderr or b"") + b"\n" + (r.stdout or b"")).decode(errors="replace")
            self.report(deploy_id, "failed", error=text.strip()[-MAX_ERROR:])
            log("failed " + deploy_id)
            return
        self.state["ports"][deploy_id] = host_port
        self._save()
        self.report(deploy_id, "running", host_port=host_port)
        log("running %s port %d" % (deploy_id, host_port))

    # --- собственный кошелёк владельца ---

    def wallet_step(self, need):
        """Пополнить пул адресов и сообщить сервису о входящих платежах. Сбой кошелька или сети
        не мешает остальному: печатается только имя класса исключения."""
        if self.wallet is None or not self.state.get("self_wallet"):
            return
        for part in (lambda: self._top_up(need), self._report_payments):
            try:
                part()
            except Exception as e:
                log("wallet sync error " + type(e).__name__)

    def _top_up(self, need):
        if isinstance(need, bool) or not isinstance(need, int) or need <= 0:
            return
        addresses = []
        try:
            for _ in range(min(need, MAX_NEW_ADDRESSES)):
                addresses.append(self.wallet.new_address(self.wallet_name))
        finally:
            if addresses:  # запомнить до отправки: платёж на забытый адрес не был бы сообщён
                issued = self.state.get("issued_addresses", []) + addresses
                self.state["issued_addresses"] = issued[-MAX_ISSUED:]
                self._save()
        self._json("POST", "/agent/addresses", {"addresses": addresses})

    def _report_payments(self):
        todo = []
        issued = set(self.state.get("issued_addresses", []))  # чужие платежи владельца не уходят
        for e in self.wallet.incoming(self.wallet_name):
            key = (e["txid"], e["output_index"])
            if (key in self._acked or e["address"] not in issued or e["confirmations"] < 0 or e["amount_zat"] < 1
                    or len(e["address"]) > MAX_ADDRESS or not _is_shielded(e["address"])):
                continue  # конфликтующие, пустые и чужие по виду записи сервис не принял бы
            todo.append((key, {"txid": e["txid"], "vout": e["output_index"],
                               "address": e["address"], "amount_zat": e["amount_zat"],
                               "memo": e["memo"]}))
        for i in range(0, len(todo), PAYMENT_CHUNK):
            chunk = todo[i:i + PAYMENT_CHUNK]
            self._json("POST", "/agent/payments", {"payments": [p for _, p in chunk]})
            self._acked.update(k for k, _ in chunk)

    # --- разовые задачи на GPU ---

    def report_job(self, job_id, state, **extra):
        try:
            self._http("POST", "/agent/gpu-jobs/" + job_id, dict(extra, state=state))
            return True
        except AgentError:
            return False

    def run_job(self, job_id, max_seconds):
        """Собрать и запустить задачу до завершения; отчитаться done или failed. Образ удаляется."""
        job_id = check_deploy_id(job_id)
        name = job_name(job_id)
        log("job " + job_id)
        if not self.report_job(job_id, "running"):
            return  # осталась queued: следующий шаг попробует снова
        try:
            self._run_job(job_id, name, max_seconds)
        finally:
            self._docker("rm", "-f", "-v", name, timeout=30)
            self._docker("rmi", "-f", name, timeout=30)

    def _run_job(self, job_id, name, max_seconds):
        def fail(text):
            self.report_job(job_id, "failed", output=text[-MAX_ERROR:])
            log("failed job " + job_id)

        try:
            archive = self._http("GET", "/agent/deploys/%s/archive" % job_id,
                                 timeout=ARCHIVE_TIMEOUT, limit=MAX_ARCHIVE)
        except AgentError as e:
            return fail("archive: " + str(e))
        r = self._docker(*docker_build_args(job_id, name), input=archive, timeout=BUILD_TIMEOUT)
        if r.returncode != 0:
            text = ((r.stderr or b"") + b"\n" + (r.stdout or b"")).decode(errors="replace")
            return fail(text.strip())
        t0 = self.mono()
        try:
            r = self.runner([self.docker, *docker_job_args(job_id)], capture_output=True,
                            timeout=max_seconds)
        except subprocess.TimeoutExpired:
            return fail("timeout")
        except OSError:
            return fail("docker not found")
        seconds = max(1, -int(-(self.mono() - t0) // 1))  # вверх до целого
        text = ((r.stdout or b"") + (r.stderr or b""))[-MAX_OUTPUT:].decode(errors="replace")
        if r.returncode != 0:
            return fail("exit code %d\n%s" % (r.returncode, text))
        self.report_job(job_id, "done", seconds=seconds, output=text)
        log("done job %s %d s" % (job_id, seconds))

    def gpu_step(self):
        """Не больше одной задачи за раз; идёт в потоке, чтобы не задерживать остановку по сроку."""
        if self._job_thread is not None and self._job_thread.is_alive():
            return
        try:
            jobs = self._json("GET", "/agent/gpu-jobs")
            j = jobs[0]
            job_id, max_seconds = check_deploy_id(j["job_id"]), j["max_seconds"]
            if isinstance(max_seconds, bool) or not isinstance(max_seconds, int) \
                    or not 1 <= max_seconds <= 300:
                return
        except (AgentError, IndexError, KeyError, TypeError, ValueError):
            return

        def target():
            try:
                self.run_job(job_id, max_seconds)
            except Exception as e:
                log("job error " + type(e).__name__)

        self._job_thread = threading.Thread(target=target, daemon=True)
        self._job_thread.start()

    # --- цикл ---

    def enforce(self, now, running):
        """Остановить контейнеры, чей срок по файлу состояния истёк или неизвестен."""
        reps = self.state["replicas"]
        for did in sorted(running):
            if reps.get(did, 0) <= now:
                self.stop(did)
                self.report(did, "stopped")
                running.discard(did)

    def step(self, now):
        t0 = self.mono()

        def cur():  # актуальное время: сборки и запуски занимают минуты
            return now + int(self.mono() - t0)

        running = self.running_containers()
        if running is None:
            return
        self.enforce(now, running)  # до и независимо от запроса к сервису
        try:
            jobs = self._json("GET", "/agent/jobs")
        except AgentError:
            return
        need = 0
        if isinstance(jobs, dict):  # машина с собственным кошельком: {"jobs", "need_addresses"}
            need, jobs = jobs.get("need_addresses", 0), jobs.get("jobs")
        if not isinstance(jobs, list):
            return
        valid, listed = [], set()
        for j in jobs:
            try:
                did = check_deploy_id(j["deploy_id"])
                listed.add(did)
                port = check_port(j["port"])
                paid = j["paid_until"]
                if isinstance(paid, bool) or not isinstance(paid, int):
                    raise ValueError
                valid.append((did, port, j.get("state"), paid))
            except (KeyError, TypeError, ValueError):
                continue
        new = {did: paid for did, _, _, paid in valid}
        ports = {d: p for d, p in self.state["ports"].items() if d in new}
        if new != self.state["replicas"] or ports != self.state["ports"]:
            self.state["replicas"] = new
            self.state["ports"] = ports
            self._save()
        self.enforce(cur(), running)  # срок мог измениться по ответу сервиса
        todo = []  # копии на сборку: не больше одной за шаг, после запусков и остановок
        for did, port, state, paid in valid:
            self.enforce(cur(), running)
            if did in running:
                if state in ("ready", "stopped", "building", "assigned"):
                    hp = self.state["ports"].get(did)
                    if hp is None:
                        self.start(did, port)  # порт неизвестен: перезапуск
                    else:
                        self.report(did, "running", host_port=hp)
                continue
            if state in ("assigned", "building") and not self.has_image(did):
                todo.append((did, port, paid))
                continue
            if state in ("assigned", "building"):
                self.report(did, "ready")  # отчёт мог потеряться: повторять до подтверждения
            elif state not in ("ready", "stopped", "running"):
                continue
            if paid > cur():
                self.start(did, port)
            elif state == "running":
                self.report(did, "stopped")
        if todo:
            did, port, paid = todo[0]
            if self.build(did):
                self.enforce(cur(), running)
                if paid > cur():
                    self.start(did, port)
        failed = {d for d, _, s, _ in valid if s == "failed"}
        self.remove_images(listed, running, failed)
        self.gpu_step()
        self.wallet_step(need)

    def loop(self):
        while True:
            try:
                self.step(int(time.time()))
            except Exception as e:  # цикл не должен падать от ошибки одной копии
                log("error " + type(e).__name__)
            time.sleep(POLL_SECONDS)


def _service_url():
    url = os.environ.get("ZHOST_SERVICE", "")
    if not url:
        raise SystemExit("ZHOST_SERVICE is not set")
    try:
        net.opener()  # неверный прокси или сертификат: сказать сразу, а не "network error" в цикле
    except (ValueError, OSError):
        raise SystemExit("bad ZHOST_PROXY (socks5h://host:port) or ZHOST_CA (PEM file)") from None
    return url


def main(argv=None):
    p = argparse.ArgumentParser(prog="zhost.agent")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("register")
    r.add_argument("--price-zat-hour", type=int, required=True)
    r.add_argument("--base-url", required=True)
    r.add_argument("--viewing-key-file",
                   help="файл с ключом просмотра; без него нужна переменная ZHOST_AGENT_WALLET"
                        " (режим собственного кошелька)")
    r.add_argument("--cpus", type=int, default=os.cpu_count() or 1)
    r.add_argument("--mem-mb", type=int, default=1024)
    r.add_argument("--gpu", action="store_true")
    r.add_argument("--gpu-power", type=int, choices=range(1, 1025), metavar="N",
                   help="мощность видеокарты 1..1024; без флага измеряется через nvidia-smi")
    r.add_argument("--zns-name", help="ZNS-имя владельца (например kzgpu.zcash): адрес этого"
                   " имени пойдёт в счета, если он выведен из ключа просмотра машины")
    r.add_argument("--state", default=DEFAULT_STATE)
    u = sub.add_parser("run")
    u.add_argument("--state", default=DEFAULT_STATE)
    a = p.parse_args(argv)
    wallet_url = os.environ.get("ZHOST_AGENT_WALLET")
    wallet_name = os.environ.get("ZHOST_AGENT_WALLET_NAME") or "owner"
    agent = Agent(a.state, _service_url(), wallet_name=wallet_name)
    if a.cmd == "register":
        if a.viewing_key_file:
            with open(a.viewing_key_file, "r", encoding="utf-8") as f:
                key = f.read().strip()
        elif wallet_url:
            key = None
        else:
            print("register failed: give --viewing-key-file or set ZHOST_AGENT_WALLET",
                  file=sys.stderr)
            return 1
        try:
            power = (a.gpu_power or detect_gpu_power()) if a.gpu else 0
            mid = agent.register(a.price_zat_hour, a.base_url, key, a.cpus, a.mem_mb, a.gpu,
                                 os.environ.get("ZHOST_REGISTER_SECRET") or None, power,
                                 a.zns_name)
        except AgentError as e:
            print("register failed: " + str(e), file=sys.stderr)
            return 1
        print("machine %s" % mid)
        if a.zns_name:
            print("zns name: pending check (GET /machines shows zns_status: verified/rejected)")
        return 0
    if not agent.state.get("token"):
        print("not registered", file=sys.stderr)
        return 1
    if agent.state.get("self_wallet"):
        if not wallet_url:
            print("ZHOST_AGENT_WALLET is not set (machine uses its own wallet)", file=sys.stderr)
            return 1
        try:
            agent.wallet = Wallet(wallet_url)
        except ValueError:
            print("ZHOST_AGENT_WALLET is not a valid http(s) url", file=sys.stderr)
            return 1
    try:
        agent.loop()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
