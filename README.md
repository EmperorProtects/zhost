# zhost: app hosting paid privately in ZEC

Submission for Zcash Build Weekend (Kazakhstan), track "Payments, Finance & Commerce".

A customer uploads a folder with a `Dockerfile`. Machines owned by other people build
and run it. The customer pays the machine owners directly, in one shielded Zcash
transaction with several recipients. The coordinating service never holds money: it
only checks, through viewing keys, that each owner was paid.

Status: the full flow below was run on Zcash **testnet** with real Docker on **one
Linux machine**. See [Limitations](#limitations) for what was not run.

## Team

- One participant. GitHub: [EmperorProtects](https://github.com/EmperorProtects).
- AI assistant: Claude (Anthropic), used through Claude Code. See
  [Prior Work and AI Use](#prior-work-and-ai-use).

## Project Description

### The problem

Renting a server normally means an account, an email address and a card payment that
ties the customer to the deployment. Paying with a transparent cryptocurrency removes
the card but publishes who paid whom and how much.

### What zhost does

There are three programs, all in Python with the standard library only (no pip
packages), SQLite for storage, and Docker driven through the `docker` command.

| Part | Command | Who runs it | What it does |
|---|---|---|---|
| Service (coordinator) | `python3 -m zhost.service` | the operator | Keeps the list of machines, stores uploaded apps, issues invoices, watches for payments, checks that apps respond |
| Agent | `python3 -m zhost.agent` | each machine owner | Polls the service, builds the app image, runs the container while it is paid for, stops it when the paid time ends |
| Client | `python3 -m zhost.cli` | the customer | `deploy`, `pay`, `status`, `extend`, `report` |

### Flow

```
customer (cli)            service                  agent (owner's machine)
      |                      |                              |
      | deploy folder -----> | stores archive               |
      |                      | <------- polls every 5 s --- |
      |                      | ---- archive --------------> | docker build
      |                      | <------- "ready" ----------- |
      | <--- invoice ------- | one fresh shielded address per machine
      |
      | pay: ONE shielded transaction, one output per machine,
      |      memo = deploy id      (goes to the owners, not to the service)
      |
      |                      | sees the outputs through the owners' viewing keys,
      |                      | sets paid_until per machine
      |                      | <------- polls -------------- |
      |                      | ---- paid_until ------------> | docker run
      | status / report ---> | checks the app every 10 s     | stops the container at
      |                      |                               | paid_until by its own clock
```

1. The owner registers a machine: price in zatoshi per hour, the address where apps
   on this machine are reachable, and a viewing key (UFVK) of a wallet made for this
   purpose.
2. `deploy` packs the folder into a tar.gz (up to 20 MB) and uploads it. Every machine
   that polled within the last 30 seconds gets a copy to build.
3. When the builds finish, the service issues an invoice: one line per machine, each
   with a new address and the amount `price * minutes / 60`, rounded up.
4. `pay` sends one transaction to all lines. The memo of every output is the deploy id.
5. The service credits an output when the address matches an invoice line and the memo
   matches the deploy id. Each output is counted once, keyed by (txid, output index).
6. The agent starts the container and stops it when the paid time is over, even if the
   service is down. `extend` produces a new invoice; paying it starts a stopped app
   again.
7. `report` shows, per machine, how long the app answered checks and the share earned
   (`available seconds * price / 3600`). A machine with no successful check in the
   previous period is left out of the next invoice.

### Measurements from the live run (testnet, one machine, 2026-12-19/20)

| Step | Observed |
|---|---|
| Invoice appears after `deploy` (image build) | about 40 s |
| `pay` sends the transaction | 3-4 s |
| App running after payment (seen with 0 confirmations) | 13-16 s |
| Agent stops the container after the paid time, service switched off | about 4 s |
| Paying an `extend` invoice for a stopped deploy | the app starts again |
| Report after 80 s of running at 60000 zatoshi/hour | 80 s available, share 1333 zatoshi |

## Zcash Integration

### What is used

- **Shielded payments only.** Invoice addresses come from the wallet and are rejected
  unless they start with `u` or `z`; the client also refuses to pay to anything else.
  Transparent addresses are not used anywhere.
- **One transaction, several recipients.** The client calls `z_sendmany` once with one
  output per machine. Fee observed for two outputs: 10000 zatoshi.
- **Viewing keys (UFVK).** At registration the service adds a watch-only wallet for the
  owner's key. It can see incoming payments and produce new addresses, but it cannot
  spend. The service wallet has no spending keys of any machine or customer.
- **A new address per invoice line**, so two invoices cannot be linked by address.
  Exception, only when the customer asks for it with `--zns`: a machine whose owner
  bound a ZNS name then gets that name's address (see
  [ZNS names and payment links](#zns-names-and-payment-links-for-zingo)).
- **Encrypted memo** carries the deploy id (32 hex characters) and nothing else. It is
  how a payment is tied to a deployment.
- **No custom cryptography.** All Zcash work goes through a ready-made wallet. This
  project makes no zero-knowledge claims about hosting or computation; the only proofs
  involved are the ones inside Zcash shielded transactions.

### Wallet

- `zecd` v0.12.0-rc2 (<https://github.com/valargroup/zecd>), JSON-RPC interface.
  **Testnet only**; there was no mainnet run.
- The first choice was `zkool_graphql`. Its prebuilt binary did not start on the
  development machine (the CPU has no AVX), so `zecd` was used instead.
- One `zecd` process holds at most one spending wallet. The customer and the service
  therefore need two separate `zecd` processes. The service's process needs
  `[fleet] enabled = true` in its config so that watch-only wallets can be added while
  it runs (`zecd` marks this option as experimental).
- Amounts are kept as integer zatoshi in the code; ZEC decimals from the wallet are
  converted without floating point.

### ZNS names and payment links for Zingo

Two additions let a customer pay from an ordinary wallet and see who the recipients are.

- **Payment link.** Every invoice has `zip321_uri`, a [ZIP-321](https://zips.z.cash/zip-0321)
  link with one payment per unpaid line: address, amount, memo = deploy id (base64url) and,
  for machines with a verified name, `label` = the name. The client prints it as
  `Оплатить в Zingo: zcash:?address=...` after `deploy`, `extend`, `job` and `status`, and
  `pay` prints it when no wallet is configured. A wallet that supports multi-payment links
  (Zingo PC does) sends all lines in one transaction.
- **ZNS name of a machine.** The owner can register with `--zns-name kzgpu.zcash`. The
  service resolves the name once through the Zcash Names resolver (testnet by default,
  `--zns-url` / `ZHOST_ZNS_URL` to change), stores the unified address, and checks in the
  background that this address belongs to the machine's viewing key (`z_validateaddress`,
  field `ismine`, in the machine's watch-only wallet). Only after that check can the
  machine's invoice line use the name's address instead of a fresh one. A wallet can then
  check the recipient: reverse lookup of the address gives the name, and the `label` in the
  link must match it.
- **The customer decides.** By default every invoice line gets a fresh address, name or no
  name. The name's address is used only for a deploy or job the customer started with
  `--zns` (`zns=1` in the request); its extensions follow the same choice. The reason: a
  name has one address, so it repeats from invoice to invoice and such invoices can be
  linked by address. The customer who wants the recipient checked in the wallet accepts
  that for their own deploy; nobody else's invoices change.
- **Why the ownership check.** Payments are credited only when the machine's viewing key sees
  them. If an owner registered someone else's name, customers would pay an address the
  service cannot see, and the app would never start. A name whose address does not belong
  to the key ends up `rejected`, and the machine keeps getting fresh addresses.
- **Crediting.** `zecd` reports a received shielded output with a single-receiver address,
  not the full address the customer typed, so for a machine with a verified name the
  service credits the output by memo (deploy id) to the newest line with the name's address.
  The output is visible only to that machine's key, so the money is that machine's.
- An existing database is upgraded on first start; machines and payments are kept.

### Who sees what

| Party | Sees | Does not see |
|---|---|---|
| Blockchain observer | That a shielded transaction exists | Sender, recipients, amounts, memo |
| Service operator | Amounts and memos of payments coming into machine wallets (through the viewing keys; a viewing key shows everything about that wallet, which is why it must be a dedicated one); the uploaded app archive; machine addresses and prices; the deploy id | The customer's identity (there is no account); the customer's wallet or balance. IP addresses are **not written** to logs or the database, but see the note below |
| Machine owner | Their own incoming payment and its memo; the app archive (full source); the app's traffic; IP addresses of visitors only if they use the machine's direct address (through the single address the machine sees the service, not the visitor) | The customer's identity; payments to other machines |
| Customer | Addresses (URLs) of the machines running the app; the per-line payment addresses; machine prices; the ZNS name of a machine whose owner bound one | Owners' identities (unless the ZNS name reveals them); owners' wallets beyond the invoice address |
| ZNS resolver (`light.zcash.me` by default) | The name asked for and the service's IP, once per machine registration with a name. A wallet that checks recipients (reverse lookup) shows the resolver which addresses the customer is about to pay | Deploys, amounts, memos |

Known leaks, stated plainly:

- **IP address.** The customer's IP is visible to the service at the TCP level. The
  service does not record it (the HTTP server's access log is switched off, proxy
  headers are not read), but an operator who wanted to log addresses could do so
  outside this code. To take the address away rather than trust the operator, the
  client and the agent can reach the service through Tor: set `ZHOST_PROXY` (see
  [Encryption and Tor](#encryption-and-tor)). This is off by default, and it does not
  cover visitors of the app or the wallet's own connections.
- **Code is not hidden.** The service stores the archive and every machine owner
  receives it.
- **The app and machine addresses are public** to anyone who knows them.
- **Prepayment risk.** A machine can take payment for a period and not do the work.
  The customer's loss is limited to one period; the next invoice excludes a machine
  that never answered checks.
- **The deploy id is the only credential.** Anyone who learns it can read the status,
  the invoice (payment addresses, amounts, machine addresses) and the report, and
  request invoices for that deploy. It is not in the public link: the single address
  uses a separate random public id, which opens only the app and none of these.
- **Plain HTTP by default.** Without TLS the viewing key at registration, agent
  tokens, deploy ids and archives cross the network in the clear; anyone on the path
  can copy them. The service can serve HTTPS (`--tls-cert`, `--tls-key`) or sit behind
  an onion address; both are optional. In the two-machine run the path was a private
  Tailscale network and plain HTTP. The service's requests to the copies (availability
  check and the single address) are always plain HTTP.
- **The lightwalletd server** used by the wallets sees the IP address of the
  customer's wallet when the payment is sent.
- **The number of recipients leaks in part:** the size of a shielded transaction grows
  with the number of outputs, so a payment to five machines looks different from a
  payment to one. `pay --pad N` adds 1-zatoshi outputs to the customer's own fresh
  addresses up to N recipients, so every payment of up to N machines has the same
  number of outputs. It is off by default because the fee grows (5000 zatoshi per
  output), and the padded size itself still says "at most N".
- **The single address shows the app's traffic to the service.** The balancer reads and
  forwards every request and answer. Visitors who do not want that use a machine's
  direct address, which shows their IP to that machine instead. One of the two always
  sees the traffic; nothing here hides it from both.
- **The machine owner sees the code and the traffic of the app.** This cannot be fixed
  in this design: the machine has to run the code. Hiding it needs hardware enclaves,
  which are not used.
- **A ZNS name trades unlinkability for a checkable recipient.** A name has one public
  address. Invoices of deploys started with `--zns` carry that address for a machine with
  a verified name, so those invoices can be linked by address by anyone who sees them
  (customers comparing invoices, anyone the link is shared with). On chain the payments
  stay shielded. It takes two choices: the owner binds a name and the customer asks for
  it. Without `--zns` every line has a fresh address.

What is stored: the database has no viewing keys and no agent tokens (only a SHA-256
hash of each token), no accounts, no IP addresses. The agent keeps its token in its
state file (`var/agent.json`, owner-only permissions).

## Installation

Requirements:

- Python 3.11 or newer with the built-in `sqlite3` module. No packages to install.
  Development and all test runs used Python 3.14; the code has **not** been run under
  3.11.
- Docker on every machine that runs an agent, usable without `sudo` by the agent's user.
- The `zecd` binary (v0.12.0-rc2) from <https://github.com/valargroup/zecd/releases>.

```
git clone <this repository>
cd zcash_hack
```

Everything the programs write (database, agent state, wallets) goes under `var/`,
which is ignored by git. Never commit that directory.

## Running

The steps below put the service, one agent and the client on a single Linux machine,
which is the configuration that was actually run.

### 1. Wallets

Three wallets are needed: the customer's (spends), the machine owner's (receives; only
its viewing key is used here) and the service's (watch-only, filled automatically).

The `zecd` subcommands below are the ones recorded during the wallet check in
`specs/001-private-zec-hosting/research.md`. Check `zecd <command> --help` for anything
not shown.

```
# Current height; use the "birthday for new" value as H below
zecd chain-info --testnet --server zecrocks

# Customer wallet and owner wallet (separate data directories).
# init may print a seed phrase: send the output to a private file, do not show it.
umask 077
zecd init --datadir var/zecd       --wallet customer --testnet --server zecrocks --birthday H > var/customer-init.txt
zecd init --datadir var/zecd-owner --wallet owner    --testnet --server zecrocks --birthday H > var/owner-init.txt

# The owner's viewing key, into a file (it starts with "uviewtest")
zecd export-ufvk --datadir var/zecd-owner --wallet owner --testnet > var/owner.ufvk
```

Start two daemons with `zecd run`: one on the customer's data directory, one on an
empty data directory for the service. From the wallet check:

- wallets are listed in `zecd.toml` as `[wallets.<name>]` sections with `dir`;
- give the two daemons different `--rpcport` values (the test run used 18232 for the
  customer and 18242 for the service);
- in the service daemon's `zecd.toml` set `[fleet] enabled = true`, and
  `[health] enabled = false` on the second daemon (otherwise both try to take port 9233);
- login and password for the RPC are in the `.cookie` file of each data directory.

The configs and commands used in the test run (paths relative to the repository root):

```
# var/zecd/zecd.toml - customer daemon (one spending wallet)
network = "test"
datadir = "var/zecd"
default_wallet = "customer"
[wallets.customer]
dir = "var/zecd/customer"
[backend]
server = "zecrocks"
[health]
enabled = false

# var/zecd-svc/zecd.toml - service daemon (watch-only wallets only)
network = "test"
datadir = "var/zecd-svc"
[backend]
server = "zecrocks"
[health]
enabled = false
[fleet]
enabled = true
```

```
zecd run --conf var/zecd/zecd.toml     --rpcport 18232
zecd run --conf var/zecd-svc/zecd.toml --rpcport 18242
```

In the test run the service daemon's config also listed two watch-only wallets created
with `zecd init --ufvk` and a `default_wallet`; a fleet-only config as shown above was
not run separately.

Test coins for the customer: ask the customer daemon for an address and claim from the
faucet (0.125 TAZ per IP per day). `fauzec.com` is a second faucet.

```
curl -s -u "$(cat var/zecd/.cookie)" \
  -d '{"jsonrpc":"1.0","id":1,"method":"getnewaddress","params":[]}' \
  http://127.0.0.1:18232/wallet/customer

curl -s -X POST https://faucet.testnet.valargroup.dev/api/claim \
  -H 'Content-Type: application/json' -d '{"address":"<address from above>"}'
```

Received coins can be spent after 10 confirmations (about 3 minutes on testnet).

### 2. Service

```
export ZHOST_WALLET="http://$(cat var/zecd-svc/.cookie)@127.0.0.1:18242"
export ZHOST_REGISTER_SECRET="<a long random string>"
python3 -m zhost.service --db var/zhost.db --host 127.0.0.1 --port 8080
```

`ZHOST_WALLET` has the form `http://login:password@host:port` (the example assumes
`.cookie` holds `login:password` on one line). Flags: `--db` (default `var/zhost.db`),
`--host` (default `127.0.0.1`; use the LAN address for agents on other machines),
`--port` (default 8080), `--wallet`, `--register-secret`, `--tls-cert` and `--tls-key`.
Without a registration secret the service prints a warning and anyone who can reach it
can register a machine.

#### Encryption and Tor

Both are optional and off by default.

**HTTPS.** Give the service a certificate and its key; clients and agents then use an
`https://` address. For a self-signed certificate they also need the certificate file:

```
openssl req -x509 -newkey rsa:2048 -nodes -keyout var/tls.key -out var/tls.pem \
    -days 30 -subj /CN=zhost -addext "subjectAltName=IP:<address of the service>"
python3 -m zhost.service ... --tls-cert var/tls.pem --tls-key var/tls.key

export ZHOST_SERVICE=https://<address of the service>:8080
export ZHOST_CA=/path/to/tls.pem      # client and agent; not needed for a public CA
```

**Tor.** The client and the agent can send every request to the service through a
SOCKS5 proxy. The host name goes to the proxy unresolved, so `.onion` addresses work
and no DNS request leaves the machine. A wrong `ZHOST_PROXY` value is an error; the
request is never sent directly instead. Redirects are not followed. Give the proxy
as an IP address: a host name for the proxy itself would be resolved locally.

```
export ZHOST_PROXY=socks5h://127.0.0.1:9050      # a local Tor
```

To give the service an onion address, keep it on `127.0.0.1` and add to `torrc`:

```
HiddenServiceDir /var/lib/tor/zhost/
HiddenServicePort 80 127.0.0.1:8080
```

Then `ZHOST_SERVICE=http://<name>.onion` with `ZHOST_PROXY` set: the service does not
see the client's IP, the client does not learn the service's IP, and Tor encrypts the
path, so TLS is not needed on top. What Tor does not cover here: the service's own
requests to the copies and to the ZNS resolver, Docker pulling base images on a
machine, the wallet's connection to lightwalletd, and visitors of the app (they need
Tor Browser and the onion single address). Machine addresses (`--base-url`) cannot be
`.onion`.

### 3. Agent (machine owner)

```
export ZHOST_SERVICE=http://127.0.0.1:8080
export ZHOST_REGISTER_SECRET="<the same string>"
python3 -m zhost.agent register --price-zat-hour 60000 \
    --base-url http://127.0.0.1 --viewing-key-file var/owner.ufvk
python3 -m zhost.agent run
```

**Without giving the service a viewing key** (self-wallet mode, added last): leave out
`--viewing-key-file` and point the agent at the owner's own wallet daemon instead.

```
export ZHOST_AGENT_WALLET="http://$(cat var/zecd-owner/.cookie)@127.0.0.1:18252"
export ZHOST_AGENT_WALLET_NAME=owner        # default
python3 -m zhost.agent register --price-zat-hour 60000 --base-url http://127.0.0.1
python3 -m zhost.agent run
```

Limits in this mode: the service stores at most 64 reported payments with a wrong memo
and 1024 with the right memo per invoice address, and accepts one extension invoice
per deploy per 10 seconds (HTTP 429 otherwise), so that nobody can use up a machine's
stock of addresses.

In this mode the agent takes fresh addresses from the owner's wallet and hands them to
the service for invoices, and reports to the service only the payments that arrived at
those addresses. The service holds no key for this machine and never asks a wallet
about it. The mode needs a registration secret on the service and a wallet daemon the
agent can reach, so it does not work on Windows (`zecd` has no Windows build).

`--base-url` is the address (scheme and host, no port) where apps on this machine are
reachable by the service and by visitors; the agent picks a free port for each app.
`--zns-name kzgpu.zcash` (optional) binds the owner's Zcash Names name; the name must point
to an address of the same wallet whose viewing key is registered. `GET /machines` shows
`zns_status` (`pending`, then `verified` or `rejected`).
Other `register` flags: `--cpus`, `--mem-mb`, `--gpu`, `--gpu-power N`, `--state`
(default `var/agent.json`, also accepted by `run`).

Wait 30-60 seconds after registering before the first deploy: a new watch-only wallet
does not hand out addresses immediately. The service retries by itself, so the only
effect of deploying early is a later invoice.

### 4. Client (customer)

```
export ZHOST_SERVICE=http://127.0.0.1:8080
export ZHOST_WALLET="http://$(cat var/zecd/.cookie)@127.0.0.1:18232"
export ZHOST_WALLET_NAME=customer        # default: customer

python3 -m zhost.cli deploy ./example --minutes 3     # prints the deploy id and the invoice
python3 -m zhost.cli pay <deploy_id>                  # prints the transaction id
python3 -m zhost.cli status <deploy_id>               # per machine: URL, state, paid until
python3 -m zhost.cli extend <deploy_id> --minutes 3   # new invoice; then pay again
python3 -m zhost.cli report <deploy_id>               # available time and share per machine
```

- `deploy` takes `--port` (the port the app listens on inside the container, default
  8080), `--no-wait` (do not wait for the invoice) and `--zns` (pay machines that have
  a ZNS name on the name's address, so a wallet can check the recipient; `job` takes
  it too). Files that look like secrets
  (`.env`, `*.key`, `*.pem`, `.cookie` and similar) and the directories `.git`, `var`,
  `__pycache__`, `node_modules` are left out of the archive.
- `pay` refuses to send more than `--max-zat` zatoshi in total (default 1000000, which
  is 0.01 ZEC) and refuses invoices with more than 16 lines. If the outcome of a
  payment is unknown it says so and must not be re-run blindly. `--pad N` (up to 16)
  pads the transaction with outputs to the customer's own addresses up to N recipients
  to hide how many machines are paid; each extra output costs 5000 zatoshi of fee and
  leaves a 1-zatoshi note in the wallet that is not worth spending.
- `example/` is a static page served by `python -m http.server` on port 8080.
- Open the URL from `status` in a browser once the state is `running`.
- Client messages are currently printed in Russian.

### 5. Web interface and SDK (customer)

The same customer actions without the command line.

**Web interface.** A local page that runs on the customer's computer:

```
export ZHOST_SERVICE=http://127.0.0.1:8080
export ZHOST_WALLET="http://$(cat var/zecd/.cookie)@127.0.0.1:18232"
python3 -m zhost.ui          # prints "Open: http://127.0.0.1:8765/?k=..."; --port to change
```

It shows the machines and their prices, uploads a folder, shows the build, the invoice
(one line per machine), a "Pay from my wallet" button (one shielded transaction, with
optional padding), the ZIP-321 link for any other wallet, the time left on each machine,
extension, the shares of the period, and a one-off GPU job with its result after payment.
It is in English.

It is a separate local process, not part of the service: the wallet address and password
stay on the customer's computer and the service still never sees keys or money. Because
the page can spend from the local wallet, it listens on `127.0.0.1` only, every request
needs the random key from the printed link and must be addressed to `127.0.0.1`, and it
grants no cross-origin access, so another site open in the same browser cannot press
"Pay". Anyone who can read that link, or another user of the same computer who learns
the key, can. Do not show the link on a recording that others see while it is running.

**SDK.** `zhost/sdk.py` is the customer side as a Python library (standard library
only); the web interface is built on it:

```python
from zhost.sdk import Client

z = Client()                                # ZHOST_SERVICE and ZHOST_WALLET, or arguments
d = z.deploy("./example", minutes=3)        # {"deploy_id", "public_id", "app_url"}
z.wait_invoice(d["deploy_id"])              # lines, due_zat, payment_uri (ZIP-321)
z.pay(d["deploy_id"], pad=4)                # {"txid", "amount_zat", "recipients"}
z.status(d["deploy_id"])                    # replicas: state, available, paid_until
z.extend(d["deploy_id"], minutes=3)         # a new invoice; pay() again
z.report(d["deploy_id"])                    # availability and share per machine
```

Also `machines()`, `balance()`, `job()`, `job_status()`, `result()`. Errors are
`sdk.Error`; `sdk.PaymentUnknown` means the payment may have been sent and must not be
repeated blindly. `sdk_example.py` is a complete script: deploy, pay, print the address.

### How an app is run

The agent passes `docker` its arguments as a list, never through a shell, and never
unpacks the archive on disk (it is piped to `docker build`).

- Run: `--memory 256m --memory-swap 256m --cpus 0.5 --pids-limit 64 --cap-drop ALL
  --security-opt no-new-privileges --read-only --tmpfs /tmp --log-driver none
  --restart no`, one published port.
- Build: time limit 300 s, and the flags `--memory 512m --memory-swap 512m
  --cpu-period 100000 --cpu-quota 100000`. Whether Docker enforces these build flags
  depends on the builder in use; this was not checked separately.
- Because the root filesystem is read-only, an app can write only to `/tmp`.

## Testing

```
python3 -m compileall -q zhost tests
python3 -m unittest discover -s tests
```

About 620 unit tests; all pass on Python 3.14 on Linux. They need neither Docker nor a
wallet: Docker and the wallet daemon are replaced by stand-ins. They cover amount and
share arithmetic, the database schema, HTTP handling and limits, payment matching
(memo, duplicates, under- and overpayment), the agent's start/stop decisions and
container arguments, the client, and the wallet client's parsing.

There are no automated end-to-end tests. The end-to-end checks are the manual scenarios
in `specs/001-private-zec-hosting/quickstart.md`.

## Limitations

Scope of what was verified:

- **Testnet only.** No mainnet run. `zecd` supports testnet only.
- **Two machines, once.** A Linux host (service, one agent, client, both wallet
  daemons) and a Windows machine with Docker Desktop (second agent), connected over a
  private Tailscale network. One deploy was built on both, both owners were paid in
  one transaction, both copies answered and the single address alternated between
  them. This was a single run, not repeated testing; the Windows firewall had to be
  opened by hand for the app ports.
- **Shares with one machine switched off** (two machines, one run): a 4-minute
  period with the Linux machine stopped after 40 s gave 230 s / 3833 zatoshi to the
  Windows machine and 40 s / 666 zatoshi to the Linux one; `status` showed the stopped
  copy as not answering within 40 s while the single address kept answering; after a
  further period with the Linux machine off all the time (0 s, share 0), the next
  invoice listed the Windows machine only.
- **Not done:** looking up a payment in a public testnet block explorer to confirm by
  eye that nothing is visible there.
- **Registering a machine twice with the same viewing key breaks its invoices.** The
  wallet daemon refuses the second import without an error to the service, so no
  invoice is ever issued for the new registration. This happened during the run and
  was repaired by hand in the database. One viewing key = one registration.
- Not run under Python 3.11 (developed on 3.14).

Security and trust:

- **Plain HTTP, no TLS** between client, service and agent. An active attacker on the
  network path can replace the invoice with their own addresses. The client's only
  defence is the payment ceiling `--max-zat`.
- **Machine registration is protected only by one shared secret**, and is open if the
  secret is not set.
- **The machine owner sees the app's code** and its traffic.
- **Outbound network access from containers is not blocked.** Builds also run the
  customer's Dockerfile on the owner's machine, inside Docker.
- **The service connects to whatever host the owner registered** (availability checks
  and the load balancer), so an owner can make the service send requests to a host of
  their choice and, through the single address, read the answers. Loopback, link-local
  addresses and the service's own port are refused; hosts on private networks are not,
  because that is where the machines are.
- **Do not put a proxy with an access log in front of the service**: it would record
  the IP addresses the service itself avoids recording.
- **No quotas on deploys.** Anyone who can reach the service can upload archives.
- Availability is judged by the service alone (any HTTP answer below 500 counts), from
  one vantage point.

Payments:

- **Payments are credited with 0 confirmations.** A transaction that is later dropped
  would still have started the app. This risk was accepted for speed; the exposure is
  one paid period.
- **The price is the machine's current price**; it is not snapshotted in the invoice.
- **No refunds.** Overpayment extends the paid time. An underpaid line gives no time
  until the full amount has arrived. A payment with the wrong memo is not credited.
- **After paying, the customer's change is unavailable for about 3 minutes**
  (10 confirmations), so a second payment right after the first has to wait.
- **One viewing key cannot be registered twice.** There is no command to change a
  machine's price or remove a machine.
- **A newly registered machine hands out addresses only after 30-60 s.**
- Availability time is counted as the number of successful checks times 10 s, so it is
  accurate to about 10 s.

Other:

- The agent declares CPU, memory and GPU at registration, but these values are not
  used for placement: every online machine gets every deploy.

### Stage 4 features (added last, less tested)

- **Single address with a load balancer.** `/app/<public_id>/<path>` on the service is
  a reverse proxy (GET, HEAD, POST up to 1 MB): it sends each request to one of the
  copies that are running and passed their last availability check, in turn, and moves
  to the next copy if one does not connect. 503 if there is no such copy, 502 if all
  fail. `deploy` and `status` print this address. The public id is random and separate
  from the deploy id: a visitor who has the link cannot read the status, invoice or
  machine addresses of the deploy, and `/app/<deploy id>` answers 404.
  - What it changes for privacy: a visitor no longer learns the machine's address, and
    the machine owner no longer sees the visitor's IP address (no `X-Forwarded-For` or
    similar header is added; `User-Agent` is passed on). The price: the app's traffic
    now passes through the service, in plain HTTP, so the service operator could read
    it. Nothing about these requests is logged.
  - All apps share the service's origin, so the proxy does not pass cookies in either
    direction and adds `Content-Security-Policy: sandbox ...`: apps that need cookie
    sessions or browser storage do not work through the single address (the direct
    machine address from `status` still works for them). Links inside an app must be
    relative, because the app is served under `/app/<public_id>/`.
  - Limits: response body up to 8 MB, buffered, no streaming and no WebSocket; 30 s for
    a whole request; 16 requests in flight in total and 4 per deploy. Only a fixed list
    of response headers is passed on (content type, length, encoding, caching, range,
    `Location`); everything else from the app is dropped.
  - Known weak spots: the time to resolve a machine's host name is not inside the 30 s
    limit; a visitor who reads a large answer very slowly holds a place for up to 30 s,
    so 4 such connections block one app and 16 block the balancer; a wallet daemon
    listening on a non-loopback address of the service host is not excluded as a
    target (keep wallet daemons on loopback, as in this README).
  - The proxy connects only to `http://<host>` of a registered machine and the port its
    agent reported. It refuses link-local addresses, its own port, and loopback unless
    the service is started with `--allow-loopback-replicas` (needed when service and
    agent share one host, as in the demo). A machine owner can still point it at a
    host on a private network the service can reach; see Limitations.
  - Verified live once on two machines (Linux and Windows): pages served through the
    single address with no redirect, and with the Linux copy stopped all requests were
    answered by the Windows copy. Alternation between two healthy copies is covered by
    unit tests only.
- **One GPU compute job, paid after the fact.** `python3 -m zhost.cli job <folder>
  [--max-seconds N]` sends a folder with a Dockerfile to the cheapest online machine
  that declared a GPU. The agent builds it, runs it to completion (`--gpus all`,
  no network, at most 300 s) and reports the run time. The service then issues an
  invoice for `power x seconds x price / 3600` (rounded up); `pay <job_id>` pays it and
  `result <job_id>` prints the output, which the service releases only after the
  invoice is paid in full. `power` is the machine's video memory in GB, read from
  `nvidia-smi` at registration (or set with `--gpu-power`).
  - Verified live on testnet without a GPU (debug variable `ZHOST_NO_GPU_FLAG=1`
    drops `--gpus all`): job ran 5 s on a machine with power 2 at 60000 zatoshi/hour,
    invoice 167 zatoshi, result hidden before payment and shown 6 s after it.
  - Verified once on a real card (Windows, Docker Desktop, GeForce RTX 2060 8 GB):
    power 8 detected by `nvidia-smi` at registration, the example job ran 2 s,
    invoice 267 zatoshi, `nvidia-smi` output released after payment. The first two
    attempts failed inside Docker (`libnvidia-ml.so.1` not found) until the Windows
    side was fixed; the agent only reports such a failure, it does not diagnose it.
  - The owner runs the job before being paid; a customer who never pays gets no output
    but the owner's compute time is lost. A job that exits non-zero is not billed.
    There is no service-side timeout for a job whose machine went offline.

### Web interface and SDK (added last)

- Unit tests cover the SDK (payment refusals, padding, unknown outcome, no wallet
  password in errors) and the page server (key, Host check, no payment without the key).
- Run live once on the two-machine stand through the page's own API: deploy, invoice,
  payment with padding to 4 outputs, both machines running; a GPU job whose result
  (the `nvidia-smi` table) appeared only after payment. The page was checked on
  screenshots from a headless browser, not by clicking through it by hand, and it has
  no tests in a browser.
- `sdk_example.py` was run live once: two machines, one transaction, app address printed.
- One security review; no critical or high findings. Fixed after it: two simultaneous
  "Pay" requests could both send (now one payment at a time), a payment with an unknown
  outcome could be offered again (now that id stays blocked until restart), port reuse
  on Windows. Left as is: the key is in the first link, so it stays in the browser's
  history while the process runs. The fixes were not reviewed again.
- The page shows the spendable balance; right after a payment it is 0 for about three
  minutes while the change confirms.

### Encryption, Tor and padding (added last)

- **HTTPS:** unit tests with a real self-signed certificate, and one live run of a
  separate service instance: a client with the certificate got an answer, a client
  without it and a plain-HTTP client got nothing. The two-machine stand itself still
  runs on plain HTTP; the agent was not run over HTTPS live.
- **Tor:** **not run with a real Tor** (it is not installed on the development
  machine). The SOCKS5 code is tested against a stand-in proxy: the host name reaches
  the proxy unresolved, a refused connection is an error and not a direct request,
  HTTPS works through the proxy. No onion service was set up.
- **Padding:** run once on testnet: a two-machine invoice paid with `--pad 4`, both
  machines credited; the fee was 25000 zatoshi against 15000 without padding and the
  transaction was 18634 bytes against 12322. The first attempt failed because the wallet
  refuses the same address twice in one transaction, hence one fresh address per
  padding output.

### ZNS names and payment links (added last, partly run live)

- Covered by unit tests with stand-ins for the resolver and the wallet. Run live on
  testnet after the merge: a registration with an unknown name is refused by the real
  testnet resolver (`zns name not found`); `z_validateaddress` in a fleet watch-only
  wallet answers `ismine: true` for the machine's own address and `false` for another
  machine's; the client prints the ZIP-321 link for a two-machine invoice, and that
  invoice was then paid from the command-line wallet and credited on both machines.
- **Not run live:** a machine with a real registered ZNS name (no name was registered),
  so a payment to a name's address and the `label` in the link are covered by unit tests
  only; opening the link in Zingo PC and the Zingo patch in `zingo/` were not run on
  this side.
- The customer's choice (`--zns`, off by default) is covered by unit tests only.
- A machine in the self-wallet mode cannot bind a name: the ownership check needs the
  machine's viewing key, which the service does not have in that mode.
- No QR code is printed; `qrencode -t ANSIUTF8 '<link>'` can draw one.
- A name is resolved once, at registration. If the owner later points the name to another
  address, the service keeps paying the old one (still the owner's), and a wallet's check
  will show a mismatch.

### Not a network without a centre

zhost is one coordinator plus machines, not a peer-to-peer network. Money already
bypasses the coordinator (customers pay owners directly), but the coordinator still
holds the owners' viewing keys, hands out payment addresses, decides whether a payment
counts, measures availability and computes shares. If it is down there are no new
deploys or invoices; apps already paid for keep running until their deadline.

Plan for taking that power away. Step 1 is built as an optional mode; the rest is not:

1. Each machine runs its own wallet, hands out its own fresh addresses and sees its
   own payments, so the coordinator holds no viewing key for it (self-wallet mode, see
   "Agent" above). Verified once on testnet: one deploy on a Linux machine in this
   mode and a Windows machine in the viewing-key mode, both paid by one transaction.
   What it does not change: the coordinator still learns the amount and the time of
   each payment the machine reports, and still decides whether it counts. A machine
   in this mode can claim a payment that never happened; that only makes it work for
   free. The viewing-key mode remains the default.
2. Payment in small portions as the work goes on, so a cheating side loses at most
   one portion and no arbiter is needed. The existing extension flow is close to this.
3. Availability measured by the customer or by several independent watchers instead
   of one service.
4. The machine list moves to a peer-to-peer directory.

Open problems with no cheap answer: proving that a compute job was done correctly,
escrow without a trusted party, and reputation that does not reveal payments.

Also after the hackathon: TLS and custom domains, access over Tor, hiding code from
the machine, closing outbound network access, quotas.

## Prior Work and AI Use

- **Prior work:** none. There was no code before the event; the whole project was
  written during the hackathon.
- **AI use:** the code, the tests and the documentation (including this file) were
  written by an AI assistant, Claude (Anthropic) in Claude Code, directed by the
  participant. Product decisions and verification on the running system were the
  participant's.
- **Process:** Spec Kit (specification, then plan, then tasks; see
  `specs/001-private-zec-hosting/` and `.specify/memory/constitution.md`). Reviews and
  security checks by separate AI agents covered the base flow (deploy, payment,
  extension); the self-wallet mode, the load balancer and the public id were reviewed, the
  findings fixed, and a second security review (which ran attacks against the code)
  found nothing critical or high; its five cheaper findings were fixed and not
  reviewed again. The GPU job was not reviewed. The web interface and the SDK had one
  security review (see their section). HTTPS, the SOCKS5 proxy and payment
  padding had one security review: its high finding (an agent could be redirected past
  the proxy) and the cheap ones were fixed and not reviewed again; one finding is left
  open (a client can hold a connection slot by sending the TLS handshake or the request
  headers one byte at a time, as it could before TLS). The ZNS code merged from the
  teammate's branch and the customer's `--zns` choice were not reviewed.
- **Third-party software:** `zecd` (wallet) and Docker are used as external programs;
  no third-party code is included in this repository.

## License

MIT, see `LICENSE`.
