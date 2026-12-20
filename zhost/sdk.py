"""zhost SDK: the customer side of zhost as a Python library. Standard library only.

    from zhost.sdk import Client

    z = Client("http://127.0.0.1:8090", wallet_url="http://user:password@127.0.0.1:18232")
    d = z.deploy("./example", minutes=3)        # folder with a Dockerfile
    z.wait_invoice(d["deploy_id"])              # one line per machine that built the app
    z.pay(d["deploy_id"])                       # ONE shielded transaction to all machines
    print(z.status(d["deploy_id"])["app_url"])  # single address of the app

The deploy id is the only credential: keep it private. The wallet is a local `zecd`
daemon; its address and password never leave this machine. The service never receives
money or keys: `pay` sends directly to the machine owners, memo = deploy id.
All amounts are integers of zatoshi (1 ZEC = 100 000 000 zatoshi).

Connection settings come from the environment, as for the command-line client:
ZHOST_PROXY (socks5h://host:port, for Tor) and ZHOST_CA (PEM file for https).
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from zhost import cli, net
from zhost.wallet import PaymentPending, WalletError

DEFAULT_MAX_ZAT = cli.DEFAULT_MAX_ZAT  # pay() refuses a bigger total unless told otherwise
MAX_RESPONSE = cli.MAX_RESPONSE


class Error(Exception):
    """A request failed or was refused. `code` is the HTTP status, if there was one."""
    code = None


class PaymentUnknown(Error):
    """The payment may have been sent. Do NOT call pay() again: check status() and the
    wallet first. `opid` is the wallet's operation id, if known."""
    opid = None


class Client:
    def __init__(self, service_url=None, wallet_url=None, wallet_name=None):
        url = (service_url or os.environ.get("ZHOST_SERVICE", "")).strip().rstrip("/")
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise Error("service url must look like http://host:port")
        self.service_url = url
        self.wallet_url = (wallet_url or os.environ.get("ZHOST_WALLET", "")).strip()
        self.wallet_name = (wallet_name or os.environ.get("ZHOST_WALLET_NAME", "")).strip() \
            or "customer"

    # --- transport ---

    def _call(self, method, path, body=None, content_type=None, timeout=cli.TIMEOUT):
        req = urllib.request.Request(self.service_url + path, data=body, method=method)
        if content_type:
            req.add_header("Content-Type", content_type)
        try:
            opener = net.opener()
        except ValueError:
            raise Error("ZHOST_PROXY must look like socks5h://host:port") from None
        except OSError:
            raise Error("cannot read the certificate file named in ZHOST_CA") from None
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read(MAX_RESPONSE + 1)
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read(MAX_RESPONSE + 1)).get("error")
            except Exception:
                msg = None
            e.close()
            err = Error("service: %s" % (cli._clean(msg) if isinstance(msg, str) and msg
                                         else "HTTP %d" % e.code))
            err.code = e.code
            raise err from None
        except (urllib.error.URLError, OSError, ValueError):
            raise Error("service is unreachable or did not answer in time") from None
        if len(raw) > MAX_RESPONSE:
            raise Error("service answer is too large")
        try:
            return json.loads(raw)
        except (ValueError, RecursionError):
            raise Error("service answer is not JSON") from None

    def _dict(self, method, path, *args, **kw):
        data = self._call(method, path, *args, **kw)
        if not isinstance(data, dict):
            raise Error("unexpected service answer")
        return data

    def _text(self, text):
        """Error text without the wallet address and password."""
        text = str(text)
        if self.wallet_url:
            parts = urllib.parse.urlsplit(self.wallet_url)
            for s, shortest in ((self.wallet_url, 1), (parts.password, 1), (parts.username, 4)):
                if s and len(s) >= shortest:  # a short login would blank ordinary words
                    text = text.replace(s, "***")
        return text

    @staticmethod
    def _id(value):
        if not isinstance(value, str) or not cli._ID.match(value):
            raise Error("id must be 32 characters 0-9a-f")
        return value

    def _invoice(self, raw, deploy_id):
        """Checked invoice: lines, what is still due, and a ZIP-321 payment link."""
        if raw is None:
            return None
        try:
            inv = cli.parse_invoice(raw)
        except cli.CliError as e:
            raise Error("bad invoice from the service: %s" % e) from None
        due = sum(max(0, l["amount_zat"] - l["received_zat"]) for l in inv["lines"])
        return {"expires": inv["expires"], "lines": inv["lines"], "due_zat": due,
                "total_zat": sum(l["amount_zat"] for l in inv["lines"]),
                "payment_uri": cli.zingo_uri(inv, deploy_id)}

    def _archive(self, folder):
        try:
            return cli.build_archive(folder)
        except cli.CliError:
            raise Error("folder must exist, contain a Dockerfile and pack into 20 MB") from None

    # --- machines and deploys ---

    def machines(self):
        """Machines known to the service: id, price_zat_hour, cpus, mem_mb, gpu, online."""
        data = self._call("GET", "/machines")
        if not isinstance(data, list):
            raise Error("unexpected service answer")
        return [m for m in data if isinstance(m, dict)]

    def deploy(self, folder, minutes, port=8080, zns=False):
        """Upload a folder with a Dockerfile; every online machine builds and runs it.

        port: the port the app listens on inside the container. zns: pay machines that
        have a ZNS name on the name's address (a wallet can check the recipient, but that
        address repeats between invoices). Returns deploy_id, public_id and app_url."""
        query = urllib.parse.urlencode({"minutes": int(minutes), "port": int(port)})
        resp = self._dict("POST", "/deploys?%s%s" % (query, "&zns=1" if zns else ""),
                          self._archive(folder), "application/gzip", cli.UPLOAD_TIMEOUT)
        deploy_id, public_id = self._id(resp.get("deploy_id")), self._id(resp.get("public_id"))
        return {"deploy_id": deploy_id, "public_id": public_id,
                "app_url": "%s/app/%s" % (self.service_url, public_id)}

    def status(self, deploy_id):
        """State of a deploy: app_url, replicas (one per machine: machine_id, state, url,
        available, paid_until as Unix seconds, error) and the current invoice or None."""
        info = self._dict("GET", "/deploys/" + self._id(deploy_id))
        replicas = []
        for r in info.get("replicas") if isinstance(info.get("replicas"), list) else []:
            if isinstance(r, dict):
                replicas.append({"machine_id": r.get("machine_id"), "state": r.get("state"),
                                 "url": r.get("url"), "available": r.get("available"),
                                 "paid_until": cli.parse_time(r.get("paid_until")) or None,
                                 "error": r.get("error")})
        return {"deploy_id": deploy_id,
                "app_url": "%s/app/%s" % (self.service_url, self._id(info.get("public_id"))),
                "replicas": replicas, "invoice": self._invoice(info.get("invoice"), deploy_id)}

    def wait_invoice(self, deploy_id, timeout=900, poll=3):
        """Wait until the app is built somewhere and the invoice exists; return the invoice."""
        deadline = time.monotonic() + timeout
        while True:
            st = self.status(deploy_id)
            if st["invoice"] is not None:
                return st["invoice"]
            if st["replicas"] and all(r["state"] == "failed" for r in st["replicas"]):
                raise Error("the build failed on every machine")
            if time.monotonic() >= deadline:
                raise Error("no invoice yet; check status() later")
            time.sleep(poll)

    def extend(self, deploy_id, minutes):
        """Ask for an invoice for more time. Pay it with pay(). Returns the invoice."""
        resp = self._dict("POST", "/deploys/%s/invoices" % self._id(deploy_id),
                          json.dumps({"minutes": int(minutes)}).encode(), "application/json")
        return self._invoice(resp.get("invoice"), deploy_id)

    def report(self, deploy_id):
        """Availability and share of the current period per machine:
        {"from", "to", "machines": [{"machine_id", "available_seconds", "share_zat"}]}."""
        return self._dict("GET", "/deploys/%s/report" % self._id(deploy_id))

    # --- one-off GPU jobs ---

    def job(self, folder, max_seconds=120, zns=False):
        """Run a folder with a Dockerfile once on the cheapest GPU machine; returns job_id.
        The result is given out after payment: job_status(), pay(job_id), result()."""
        resp = self._dict("POST", "/jobs?max_seconds=%d%s" % (int(max_seconds),
                                                                "&zns=1" if zns else ""),
                          self._archive(folder), "application/gzip", cli.UPLOAD_TIMEOUT)
        return self._id(resp.get("job_id"))

    def job_status(self, job_id):
        """state (queued, running, done, failed), power, seconds, cost_zat, invoice, and
        output once the job is paid."""
        info = self._dict("GET", "/jobs/" + self._id(job_id))
        info["invoice"] = self._invoice(info.get("invoice"), job_id)
        return info

    def result(self, job_id):
        """Output of a paid job, or None while it is not paid or not finished."""
        output = self._dict("GET", "/jobs/" + self._id(job_id)).get("output")
        return output if isinstance(output, str) else None

    # --- wallet ---

    def _wallet(self):
        if not self.wallet_url:
            raise Error("no wallet: pass wallet_url or set ZHOST_WALLET"
                        " (http://login:password@host:port)")
        try:
            return cli.make_wallet(self.wallet_url)
        except (WalletError, ValueError) as e:
            raise Error("wallet: %s" % self._text(e)) from None

    def balance(self):
        """Spendable balance of the local wallet, zatoshi."""
        try:
            return self._wallet().balance_zat(self.wallet_name)
        except (WalletError, ValueError) as e:
            raise Error("wallet: %s" % self._text(e)) from None

    def pay(self, deploy_id, max_zat=DEFAULT_MAX_ZAT, pad=0):
        """Pay what is due on the current invoice of a deploy or job: one shielded
        transaction, one output per machine, memo = deploy id.

        max_zat: refuse to pay more than this in total. pad: add 1-zatoshi outputs to own
        fresh addresses up to this many recipients, to hide how many machines are paid.
        Returns {"txid", "amount_zat", "recipients"}. Raises PaymentUnknown when the
        outcome is not known: never retry blindly after that."""
        self._id(deploy_id)
        if isinstance(pad, bool) or not isinstance(pad, int) or not 0 <= pad <= cli.MAX_LINES:
            raise Error("pad must be an integer from 0 to %d" % cli.MAX_LINES)
        if isinstance(max_zat, bool) or not isinstance(max_zat, int) or max_zat < 1:
            raise Error("max_zat must be a positive integer")
        try:
            info = self._dict("GET", "/deploys/" + deploy_id)
        except Error as e:
            if e.code != 404:
                raise
            info = self._dict("GET", "/jobs/" + deploy_id)  # a job has the same invoice format
        if info.get("invoice") is None:
            raise Error("no invoice yet: the app is not built on any machine")
        try:
            inv = cli.parse_invoice(info["invoice"])
        except cli.CliError as e:
            raise Error("bad invoice from the service: %s" % e) from None
        due = [(l["address"], l["amount_zat"] - l["received_zat"]) for l in inv["lines"]
               if l["amount_zat"] - l["received_zat"] > 0]
        if not due:
            raise Error("nothing to pay: the invoice is paid")
        if inv["expires"] is None or inv["expires"] <= time.time():
            raise Error("the invoice has expired; ask for a new one with extend()")
        if len(inv["lines"]) > cli.MAX_LINES:
            raise Error("the invoice has more than %d lines: not paid" % cli.MAX_LINES)
        total = sum(z for _, z in due)
        if total > max_zat:
            raise Error("%d zatoshi is due, more than the ceiling max_zat=%d: not paid"
                        % (total, max_zat))
        wallet = self._wallet()
        try:
            # ZIP-317 fee: 5000 zatoshi per action; actions = outputs + change
            fee = max(cli.FEE_ZAT, 5000 * (max(len(due), pad) + 1)) if pad else cli.FEE_ZAT
            need = total + max(0, pad - len(due)) + fee
            balance = wallet.balance_zat(self.wallet_name)
            if balance < need:
                raise Error("not enough funds: %d zatoshi needed with the fee, %d in the wallet"
                            % (need, balance))
            sender = wallet.new_address(self.wallet_name)
            recipients = [(address, zat, deploy_id) for address, zat in due]
            # one fresh own address per padding output: the wallet refuses duplicates
            recipients += [(wallet.new_address(self.wallet_name), 1, None)
                           for _ in range(pad - len(recipients))]
            opid = wallet.send(self.wallet_name, sender, recipients)
        except PaymentPending as e:
            raise self._unknown(e.opid) from None
        except (WalletError, ValueError) as e:
            raise Error("payment not sent: %s" % self._text(e)) from None
        try:
            txid = wallet.wait_payment(self.wallet_name, opid)
        except PaymentPending as e:
            raise self._unknown(e.opid or opid) from None
        except (WalletError, ValueError) as e:
            raise Error("payment not sent: %s" % self._text(e)) from None
        return {"txid": txid, "amount_zat": total, "recipients": len(recipients)}

    @staticmethod
    def _unknown(opid):
        err = PaymentUnknown("the outcome of the payment is unknown: it may have been sent."
                             " Do not pay again; check status() and the wallet. Operation: %s"
                             % (opid or "unknown"))
        err.opid = opid
        return err
