#!/usr/bin/env python3
"""
provision_users.py — create load-test users in your tenant and license them for
Intune, so bulk_enroll.py can enroll devices for each one non-interactively.

You sign in ONCE as an admin (device code). The script then, via Microsoft
Graph:
  1. finds a license SKU that includes Intune (or use --sku),
  2. ensures a security group exists (default: pytune-loadtest),
  3. creates N users  <prefix>NNN@<domain>  with a password, usageLocation set,
     "change password at next sign-in" OFF (required for username/password auth),
     and identifying Department / jobTitle stamps,
  4. adds each to the group and assigns the Intune license,
  5. writes users.csv (upn,password) for bulk_enroll.py --users-file.

AFTER running this you must, once, exclude that group from your MFA /
Conditional Access policy in the portal (see USAGE.md), so the users can
authenticate with username/password (ROPC). Then:

    python bulk_enroll.py --users-file users.csv --per-user 15

Run inside your activated pytune env (needs roadtx + requests).

Examples:
    python provision_users.py --count 10 --list-skus        # just show licenses
    python provision_users.py --count 10
    python provision_users.py --count 25 --sku ENTERPRISEPREMIUM --usage-location US
    python provision_users.py --count 5 --dry-run           # no changes, show plan
"""

import argparse
import csv
import json
import os
import re
import secrets
import shutil
import string
import subprocess
import sys
import time

try:
    import requests
except ImportError:
    sys.exit("[!] 'requests' not installed. Activate the pytune env (pip install -r requirements.txt).")

GRAPH = "https://graph.microsoft.com/v1.0"
# Microsoft Graph Command Line Tools — public client that supports device-code
# login with dynamic consent for the admin Graph scopes we need.
GRAPH_CLI_CLIENT = "14d82eec-204b-4c2f-b7e8-296a70dab67e"
GRAPH_SCOPES = ("https://graph.microsoft.com/User.ReadWrite.All "
                "https://graph.microsoft.com/Group.ReadWrite.All "
                "https://graph.microsoft.com/Organization.Read.All "
                "https://graph.microsoft.com/Directory.Read.All")
TOKENFILE = ".graph_auth"   # kept separate from device-enrollment .roadtools_auth

try:
    from rich.console import Console
    _con = Console()
    def log(m): _con.print(m)
except ImportError:
    def log(m): print(_strip(m))

def _strip(s):
    return re.sub(r"\[/?[a-z0-9 _#]+\]", "", s)


# --------------------------------------------------------------------------- #
# token + graph helpers
# --------------------------------------------------------------------------- #
def find_roadtx():
    exe = shutil.which("roadtx")
    return [exe] if exe else [sys.executable, "-m", "roadtools.roadtx.main"]


def get_admin_token(skip_auth):
    """Return an admin Graph access token (device-code sign-in, once)."""
    if not (skip_auth and os.path.isfile(TOKENFILE)):
        log("[*] Admin sign-in (device code). Complete it + MFA in your browser.")
        cmd = find_roadtx() + ["gettokens", "--device-code",
                               "-c", GRAPH_CLI_CLIENT, "-s", GRAPH_SCOPES,
                               "-f", TOKENFILE]
        if subprocess.run(cmd).returncode != 0:
            sys.exit("[!] admin sign-in failed.")
    else:
        log("[*] reusing existing admin token (.graph_auth)")
    try:
        with open(TOKENFILE) as f:
            tok = json.load(f).get("accessToken")
    except Exception as e:  # noqa: BLE001
        sys.exit(f"[!] could not read {TOKENFILE}: {e}")
    if not tok:
        sys.exit(f"[!] no accessToken in {TOKENFILE}")
    return tok


class Graph:
    # Statuses worth retrying: 429 throttling, 5xx server blips, and the specific
    # 409 "concurrent requests being made to the tenant" (assignLicense races when
    # provisioning many users quickly — a brief wait + retry clears it).
    _RETRY_STATUS = (429, 500, 502, 503, 504)
    _MAX_RETRIES = 5

    def __init__(self, token):
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}",
                               "Content-Type": "application/json"})

    def _retryable(self, r):
        if r.status_code in self._RETRY_STATUS:
            return True
        if r.status_code == 409 and "concurrent" in (r.text or "").lower():
            return True
        return False

    def _send(self, method, url, **kw):
        delay = 2.0
        for attempt in range(self._MAX_RETRIES):
            r = self.s.request(method, url, **kw)
            if attempt < self._MAX_RETRIES - 1 and self._retryable(r):
                # honor Retry-After when present, else exponential backoff
                try:
                    wait = float(r.headers.get("Retry-After", delay))
                except (TypeError, ValueError):
                    wait = delay
                log(f"[yellow][.] Graph {r.status_code} (transient); "
                    f"retrying in {wait:.0f}s (attempt {attempt + 1}/{self._MAX_RETRIES})[/yellow]")
                time.sleep(wait)
                delay = min(delay * 2, 30.0)
                continue
            return r
        return r

    def get(self, path, **kw):
        url = path if path.startswith("http") else f"{GRAPH}{path}"
        r = self._send("GET", url, **kw)
        _check(r)
        return r.json()

    def post(self, path, body, ok=(200, 201, 204)):
        r = self._send("POST", f"{GRAPH}{path}", data=json.dumps(body))
        _check(r, ok)
        return r.json() if r.text else {}


def _check(r, ok=(200, 201, 204)):
    if r.status_code not in ok:
        try:
            msg = r.json().get("error", {}).get("message", r.text)
        except Exception:  # noqa: BLE001
            msg = r.text
        raise RuntimeError(f"Graph {r.request.method} {r.url} -> {r.status_code}: {msg}")


# --------------------------------------------------------------------------- #
# license / group / user operations
# --------------------------------------------------------------------------- #
def intune_skus(g):
    """Return SKUs that include an Intune service plan and have free seats."""
    out = []
    for sku in g.get("/subscribedSkus").get("value", []):
        plans = sku.get("servicePlans", [])
        has_intune = any("INTUNE" in (p.get("servicePlanName") or "").upper() for p in plans)
        if not has_intune:
            continue
        units = sku.get("prepaidUnits", {})
        enabled = units.get("enabled", 0)
        consumed = sku.get("consumedUnits", 0)
        out.append({
            "skuId": sku["skuId"],
            "skuPartNumber": sku["skuPartNumber"],
            "enabled": enabled,
            "consumed": consumed,
            "available": enabled - consumed,
        })
    return out


def ensure_group(g, name, dry):
    found = g.get(f"/groups?$filter=displayName eq '{name}'").get("value", [])
    if found:
        log(f"[*] group '{name}' exists ({found[0]['id']})")
        return found[0]["id"]
    if dry:
        log(f"[dry-run] would create group '{name}'")
        return "DRYRUN-GROUP"
    nick = re.sub(r"[^a-zA-Z0-9]", "", name) or "loadtest"
    grp = g.post("/groups", {
        "displayName": name,
        "mailEnabled": False,
        "mailNickname": nick,
        "securityEnabled": True,
    })
    log(f"[+] created group '{name}' ({grp['id']})")
    return grp["id"]


def gen_password():
    # 16 chars, guaranteed upper/lower/digit/symbol
    pools = [string.ascii_uppercase, string.ascii_lowercase, string.digits, "!@#$%^&*-_"]
    pw = [secrets.choice(p) for p in pools]
    pw += [secrets.choice("".join(pools)) for _ in range(12)]
    secrets.SystemRandom().shuffle(pw)
    return "".join(pw)


def create_user(g, upn, display, password, usage_location, department, job_title, dry):
    if dry:
        log(f"[dry-run] would create {upn}  (dept={department})")
        return "DRYRUN-USER"
    body = {
        "accountEnabled": True,
        "displayName": display,
        "mailNickname": upn.split("@")[0],
        "userPrincipalName": upn,
        "usageLocation": usage_location,
        # identifiers so these are easy to spot / filter / bulk-select later
        "department": department,
        "jobTitle": job_title,
        "passwordProfile": {
            "password": password,
            "forceChangePasswordNextSignIn": False,  # required for ROPC
        },
    }
    u = g.post("/users", body)
    return u["id"]


def add_to_group(g, group_id, user_id, dry):
    if dry:
        return
    g.post(f"/groups/{group_id}/members/$ref",
           {"@odata.id": f"https://graph.microsoft.com/v1.0/directoryObjects/{user_id}"})


def assign_license(g, user_id, sku_id, dry):
    if dry:
        return
    g.post(f"/users/{user_id}/assignLicense",
           {"addLicenses": [{"skuId": sku_id, "disabledPlans": []}], "removeLicenses": []})


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main():
    p = argparse.ArgumentParser(
        description="Provision Intune-licensed load-test users via Microsoft Graph.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("-n", "--count", type=int, help="number of users to create")
    p.add_argument("--prefix", default="loadtest", help="UPN prefix -> <prefix>NNN@<domain>")
    p.add_argument("--domain", default=None, help="UPN domain (default: tenant default / admin's)")
    p.add_argument("--start-index", type=int, default=1, help="first NNN index")
    p.add_argument("--group", default="pytune-loadtest", help="security group for the test users")
    p.add_argument("--department", default="pytune-loadtest",
                   help="Department stamped on each user (filterable in the admin center)")
    p.add_argument("--job-title", default="Automated load-test (pytune)",
                   help="Job title stamped on each user")
    p.add_argument("--sku", default=None, help="license SKU part number or GUID (default: auto Intune SKU)")
    p.add_argument("--usage-location", default="US", help="usageLocation (ISO country) for licensing")
    p.add_argument("--password", default=None, help="fixed password for all users (default: random per user)")
    p.add_argument("--out", default="users.csv", help="output CSV (upn,password)")
    p.add_argument("--append", action="store_true",
                   help="append to --out instead of overwriting (to extend an existing batch)")
    p.add_argument("--list-skus", action="store_true", help="just list Intune-capable SKUs and exit")
    p.add_argument("--skip-auth", action="store_true", help="reuse existing .graph_auth admin token")
    p.add_argument("--dry-run", action="store_true", help="show what would happen; make no changes")
    args = p.parse_args()

    token = get_admin_token(args.skip_auth)
    g = Graph(token)

    # whoami / default domain
    me = g.get("/me?$select=userPrincipalName")
    admin_upn = me.get("userPrincipalName", "")
    default_domain = args.domain or (admin_upn.split("@", 1)[1] if "@" in admin_upn else None)
    log(f"[*] signed in as {admin_upn}")

    # licenses
    skus = intune_skus(g)
    if not skus:
        sys.exit("[!] no Intune-capable license SKUs found in this tenant.")
    log("\n[bold]Intune-capable SKUs:[/bold]")
    for s in skus:
        log(f"  {s['skuPartNumber']:<28} available {s['available']:>4} "
            f"(enabled {s['enabled']}, used {s['consumed']})  {s['skuId']}")
    if args.list_skus:
        return

    if not args.count:
        sys.exit("[!] --count is required (or use --list-skus).")
    if not default_domain:
        sys.exit("[!] could not determine domain; pass --domain.")

    # choose SKU
    if args.sku:
        chosen = next((s for s in skus if args.sku in (s["skuPartNumber"], s["skuId"])), None)
        if not chosen:
            sys.exit(f"[!] --sku '{args.sku}' is not an Intune-capable SKU here.")
    else:
        chosen = max(skus, key=lambda s: s["available"])
    log(f"\n[*] using SKU: {chosen['skuPartNumber']} ({chosen['available']} seats free)")
    if chosen["available"] < args.count and not args.dry_run:
        log(f"[yellow][!] only {chosen['available']} seats free but {args.count} requested; "
            f"users beyond that will be created unlicensed (can't enroll).[/yellow]")

    group_id = ensure_group(g, args.group, args.dry_run)

    # create users
    created = []  # (upn, password, licensed)
    for i in range(args.count):
        idx = args.start_index + i
        upn = f"{args.prefix}{idx:03d}@{default_domain}"
        display = f"LoadTest {idx:03d}"
        pw = args.password or gen_password()
        try:
            uid = create_user(g, upn, display, pw, args.usage_location,
                              args.department, args.job_title, args.dry_run)
            add_to_group(g, group_id, uid, args.dry_run)
            licensed = False
            if not args.dry_run:
                try:
                    assign_license(g, uid, chosen["skuId"], False)
                    licensed = True
                except RuntimeError as e:
                    log(f"[yellow][!] {upn}: license assign failed: {e}[/yellow]")
            created.append((upn, pw, licensed))
            log(f"[green][+][/green] {upn}" + ("" if args.dry_run else f"  licensed={licensed}"))
        except RuntimeError as e:
            log(f"[red][!] {upn} failed: {e}[/red]")

    # write csv (skip in dry-run)
    if not args.dry_run and created:
        append = args.append and os.path.isfile(args.out)
        with open(args.out, "a" if append else "w", newline="") as f:
            w = csv.writer(f)
            if not append:
                w.writerow(["upn", "password", "licensed"])
            for upn, pw, lic in created:
                w.writerow([upn, pw, "yes" if lic else "no"])
        log(f"\n[bold]Created {len(created)} users[/bold] "
            f"({sum(1 for _, _, l in created if l)} licensed)")
        log(f"Identify them by: UPN prefix '{args.prefix}', group '{args.group}', "
            f"Department '{args.department}'")
        log(f"Credentials written to: {os.path.abspath(args.out)}")
        log("\nNext:")
        log(f"  1. In the portal, exclude the '{args.group}' group from your MFA / "
            f"Conditional Access policy (see USAGE.md).")
        log(f"  2. python bulk_enroll.py --users-file {args.out} --per-user 15")
    elif args.dry_run:
        log("\n[dry-run] no changes made.")


if __name__ == "__main__":
    main()
