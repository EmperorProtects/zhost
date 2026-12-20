"""Deploy an app, pay for it with one shielded transaction and print where it runs.

    export ZHOST_SERVICE=http://127.0.0.1:8090
    export ZHOST_WALLET="http://login:password@127.0.0.1:18232"
    python3 sdk_example.py ./example 3
"""
import sys
import time

from zhost.sdk import Client

folder, minutes = sys.argv[1], int(sys.argv[2])
z = Client()  # service and wallet come from ZHOST_SERVICE and ZHOST_WALLET

print("machines online:", sum(1 for m in z.machines() if m["online"]))
deploy = z.deploy(folder, minutes=minutes)
print("deploy id (keep it private):", deploy["deploy_id"])

invoice = z.wait_invoice(deploy["deploy_id"])  # the machines build the app first
for line in invoice["lines"]:
    print("  machine %s  %d zatoshi" % (line["machine_id"][:8], line["amount_zat"]))

paid = z.pay(deploy["deploy_id"])  # one shielded transaction, one output per machine
print("paid %d zatoshi to %d machines in transaction %s"
      % (paid["amount_zat"], paid["recipients"], paid["txid"]))

while not any(r["state"] == "running" for r in z.status(deploy["deploy_id"])["replicas"]):
    time.sleep(3)
print("the app is running at", deploy["app_url"])
