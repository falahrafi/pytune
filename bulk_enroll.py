#!/usr/bin/env python3
"""
bulk_enroll.py — enroll multiple fake devices to Intune with pytune.

Authenticate ONCE interactively (device-code + MFA). The script then loops over
N devices, silently refreshing the token for each step via roadtx
`--refresh-token file`, so you don't get an MFA prompt per device.

Per device it runs:
    1. roadtx gettokens --refresh-token file -r devicereg      -> DRS access token
    2. pytune.py entra_join   -f .roadtools_auth               -> <name>.pfx
    3. roadtx gettokens --refresh-token file -c broker -r enrollment  -> broker refresh token
    4. pytune.py enroll_intune -f .roadtools_auth -c <name>.pfx -> <name>_mdm.pfx
    5. pytune.py checkin -m <name>_mdm.pfx   (default; disable with --no-checkin)

Certs/tokens (.roadtools_auth, *.pfx, *.pem) go into --outdir (default devices/);
a timestamped CSV run report goes into --report-dir (default bulk-reports/).

Run it inside your activated pytune environment (venv or conda) so `roadtx` and
the right `python` are on PATH. See USAGE.md.

Two modes:
  * single-user (--count):   one device-code sign-in, N devices for that account.
  * multi-user (--users-file): username/password per user from provision_users.py;
    the users must be MFA-exempt. Enrolls --per-user devices for each.

Examples:
    python bulk_enroll.py --count 5                       # enroll + check in each
    python bulk_enroll.py --count 10 --no-checkin         # enroll only, skip checkin
    python bulk_enroll.py --count 3 --name-style hostname --outdir ./fleet
    python bulk_enroll.py --count 5 --skip-auth          # reuse existing .roadtools_auth
    python bulk_enroll.py --users-file users.csv --per-user 15   # many across users
"""

import argparse
import csv
import json
import os
import random
import shutil
import string
import subprocess
import sys
from datetime import datetime

try:
    from rich.console import Console
    from rich.progress import (
        BarColumn, MofNCompleteColumn, Progress, SpinnerColumn,
        TextColumn, TimeElapsedColumn,
    )
    from rich.table import Table
    from rich.markup import escape as _esc
    HAVE_RICH = True
    console = Console()
except ImportError:  # fork can run without rich; just no bar / plain table
    HAVE_RICH = False
    console = None

    def _esc(s):
        return s


def log(msg):
    if HAVE_RICH:
        console.print(msg)
    else:
        print(msg)


class _NullProgress:
    """Stand-in when rich isn't installed."""
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def add_task(self, *a, **k):
        return 0

    def update(self, *a, **k):
        pass

    def advance(self, *a, **k):
        pass


def new_progress():
    if HAVE_RICH:
        return Progress(
            SpinnerColumn(),
            TextColumn("[bold blue]{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=console,
        )
    return _NullProgress()

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PYTUNE = os.path.join(SCRIPT_DIR, "pytune.py")
TOKENFILE = ".roadtools_auth"  # relative to outdir (pytune/roadtx use the cwd)


# --------------------------------------------------------------------------- #
# Device-name generation
# --------------------------------------------------------------------------- #
def _rand(n, chars=string.hexdigits.lower()[:16]):
    return "".join(random.choice(chars) for _ in range(n))


# A few realistic-looking model families per OS.
ANDROID_MODELS = [
    "Pixel-7", "Pixel-8", "Pixel-8-Pro",
    "Galaxy-S23", "Galaxy-S24", "Galaxy-A54", "Galaxy-A35",
    "SM-G991B", "SM-A546B", "SM-S911B",
    "OnePlus-11", "Xiaomi-13", "Moto-G84",
]
WINDOWS_MODELS = ["LAPTOP", "DESKTOP", "SURFACE", "WKS"]
LINUX_MODELS = ["ubuntu", "debian", "fedora", "rhel"]


def gen_name(os_name, style, prefix):
    """Return a device name for the given OS and naming style."""
    if style == "custom":
        # e.g. prefix=LoadTest -> LoadTest-3f9a1c (random, collision-resistant)
        return f"{prefix}-{_rand(6)}"

    if style == "hostname":
        # classic host-style names
        if os_name == "Windows":
            return f"DESKTOP-{_rand(7, string.ascii_uppercase + string.digits)}"
        if os_name == "Linux":
            return f"{random.choice(LINUX_MODELS)}-{_rand(8)}"
        return f"android-{_rand(12)}"

    # style == "model" (default): realistic model + short unique suffix
    if os_name == "Windows":
        return f"{random.choice(WINDOWS_MODELS)}-{_rand(7, string.ascii_uppercase + string.digits)}"
    if os_name == "Linux":
        return f"{random.choice(LINUX_MODELS)}-{_rand(6)}"
    return f"{random.choice(ANDROID_MODELS)}-{_rand(4)}"


# --------------------------------------------------------------------------- #
# Command helpers
# --------------------------------------------------------------------------- #
def find_roadtx():
    exe = shutil.which("roadtx")
    if exe:
        return [exe]
    # fallback: module invocation with the current interpreter
    return [sys.executable, "-m", "roadtools.roadtx.main"]


ROADTX = None  # set in main()


def run(cmd, cwd, interactive=False, label=""):
    """Run a command. Return (ok, combined_output)."""
    try:
        if interactive:
            # inherit stdio so device-code URL / prompts reach the user
            proc = subprocess.run(cmd, cwd=cwd)
            return proc.returncode == 0, ""
        proc = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode == 0, out
    except Exception as e:  # noqa: BLE001
        return False, f"{label} failed to launch: {e}"


def roadtx_refresh(cwd, resource, client=None):
    """Silently refresh tokens from the existing .roadtools_auth refresh token."""
    cmd = ROADTX + ["gettokens", "--refresh-token", "file", "-r", resource]
    if client:
        cmd += ["-c", client]
    return run(cmd, cwd, label="roadtx refresh")


def pytune_cmd(*args, cwd):
    cmd = [sys.executable, PYTUNE, *args]
    return run(cmd, cwd, label="pytune")


def _oneline(out):
    """Collapse command output to a short single-line reason (prefer AADSTS/errors)."""
    lines = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
    for ln in lines:
        if "AADSTS" in ln or "Error" in ln or "error" in ln:
            return ln[:200]
    return (lines[-1][:200] if lines else "no output")


def _is_cap_error(note):
    """True if a failure looks like the Intune per-user device cap / enrollment restriction.

    pytune surfaces the cap as a generic 'maybe enrollment restriction?' message.
    This is an *expected* per-user boundary, not a real pipeline error — when we see
    it we stop enrolling for that user (every further device would fail the same way).
    """
    n = (note or "").lower()
    return ("enrollment restriction" in n
            or "device cap" in n
            or "maximum number of devices" in n
            or "device limit" in n
            or "quota" in n)


def _report(results, outdir, report_dir, did_checkin, stopped):
    """Print a summary report and write a CSV into report_dir."""
    total = len(results)
    registered = sum(1 for r in results if r["registered"])
    enrolled = sum(1 for r in results if r["enrolled"])
    checked_in = sum(1 for r in results if r["checked_in"] is True)

    # CSV report (timestamped, in its own folder)
    os.makedirs(report_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    report_path = os.path.join(report_dir, f"bulk_report_{ts}.csv")
    with open(report_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["device_name", "user", "registered", "enrolled", "checked_in", "note"])
        for r in results:
            ci = "" if r["checked_in"] is None else ("yes" if r["checked_in"] else "no")
            w.writerow([r["name"], r.get("user", ""), "yes" if r["registered"] else "no",
                        "yes" if r["enrolled"] else "no", ci, r["note"]])

    def mark(v):
        return "[green]OK[/green]" if v else "[red]FAIL[/red]"

    show_user = any(r.get("user") for r in results)
    if HAVE_RICH:
        table = Table(title="Bulk enrollment report", show_lines=False)
        table.add_column("Device", style="bold")
        if show_user:
            table.add_column("User")
        table.add_column("Registered", justify="center")
        table.add_column("Enrolled", justify="center")
        if did_checkin:
            table.add_column("Checked in", justify="center")
        table.add_column("Note", style="dim", overflow="fold")
        for r in results:
            row = [_esc(r["name"])]
            if show_user:
                row.append(_esc(r.get("user", "")))
            row += [mark(r["registered"]), mark(r["enrolled"])]
            if did_checkin:
                row.append("-" if r["checked_in"] is None else mark(r["checked_in"]))
            row.append(_esc(r["note"]))
            table.add_row(*row)
        console.print()
        console.print(table)
    else:
        print("\n==== Bulk enrollment report ====")
        for r in results:
            ci = "" if r["checked_in"] is None else (" checkin=OK" if r["checked_in"] else " checkin=FAIL")
            status = "OK" if r["enrolled"] else "FAIL"
            print(f" [{status:4}] {r['name']:<24}"
                  f" reg={'Y' if r['registered'] else 'N'}"
                  f" enroll={'Y' if r['enrolled'] else 'N'}{ci}"
                  f"{('  ' + r['note']) if r['note'] else ''}")

    # totals
    summary = (f"Registered {registered}/{total}  |  "
               f"Enrolled {enrolled}/{total}")
    if did_checkin:
        summary += f"  |  Checked in {checked_in}/{enrolled or total}"
    if stopped:
        summary += "  (stopped early — use --continue-on-error to run all)"
    log(f"\n[bold]{summary}[/bold]" if HAVE_RICH else f"\n{summary}")
    log(f"Certs in:  {outdir}")
    log(f"Report:    {report_path}")


# --------------------------------------------------------------------------- #
# Multi-user (ROPC) mode
# --------------------------------------------------------------------------- #
def _all_ok(results, stopped):
    return bool(results) and not stopped and all(
        r["enrolled"] and (r["checked_in"] in (None, True)) for r in results)


def _run_ropc_device(name, osname, upn, pw, outdir, do_checkin, verbose, step, profile=None):
    """Enroll one device for an MFA-exempt user via username/password. Returns rec."""
    pfx = f"{name}.pfx"
    mdm = f"{name}_mdm.pfx"
    prof = ["--profile", profile] if profile else []
    rec = {"name": name, "user": upn, "registered": False, "enrolled": False,
           "checked_in": None, "note": ""}
    try:
        step("entra_join")
        ok, out = pytune_cmd("entra_join", "-o", osname, "-d", name,
                             "-u", upn, "-p", pw, *prof, cwd=outdir)
        if verbose:
            log(out.rstrip())
        if not ok or not os.path.isfile(os.path.join(outdir, pfx)):
            raise RuntimeError(f"entra_join failed: {_oneline(out)}")
        rec["registered"] = True

        step("enroll_intune")
        ok, out = pytune_cmd("enroll_intune", "-o", osname, "-d", name,
                             "-u", upn, "-p", pw, "-c", pfx, *prof, cwd=outdir)
        if verbose:
            log(out.rstrip())
        if not ok or not os.path.isfile(os.path.join(outdir, mdm)):
            raise RuntimeError(f"enroll_intune failed: {_oneline(out)}")
        rec["enrolled"] = True

        if do_checkin:
            rec["checked_in"] = False
            step("checkin")
            ok, out = pytune_cmd("checkin", "-o", osname, "-d", name, "-m", mdm, *prof, cwd=outdir)
            if verbose:
                log(out.rstrip())
            if not ok:
                raise RuntimeError(f"checkin failed: {_oneline(out)}")
            rec["checked_in"] = True
    except RuntimeError as e:
        rec["note"] = str(e)
    return rec


def _read_users(path):
    if not os.path.isfile(path):
        sys.exit(f"[!] users file not found: {path}")
    users = []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            upn = (row.get("upn") or "").strip()
            pw = row.get("password") or ""
            if not upn or not pw:
                continue
            if (row.get("licensed", "yes") or "yes").strip().lower() in ("yes", "true", "1"):
                users.append((upn, pw))
            else:
                log(f"[yellow][!] skipping unlicensed user {upn}[/yellow]"
                    if HAVE_RICH else f"[!] skipping unlicensed user {upn}")
    if not users:
        sys.exit("[!] no licensed users with credentials in the users file.")
    return users


def run_multiuser(args, outdir):
    """Enroll --per-user devices for each user in --users-file via ROPC."""
    users = _read_users(args.users_file)
    total = len(users) * args.per_user
    print(f"[*] {len(users)} user(s) x {args.per_user} device(s) = {total} {args.os} device(s)\n")

    results = []
    used = set()
    stopped = False
    done = 0
    with new_progress() as progress:
        task = progress.add_task("starting", total=total)
        for upn, pw in users:
            user_ok = 0
            for d in range(args.per_user):
                done += 1
                name = gen_name(args.os, args.name_style, args.prefix)
                while name in used or os.path.isfile(os.path.join(outdir, f"{name}.pfx")):
                    name = gen_name(args.os, args.name_style, args.prefix)
                used.add(name)

                def step(desc, _n=name, _u=upn, _d=done):
                    progress.update(task, description=f"[{_d}/{total}] {_u} {_n}: {desc}")

                rec = _run_ropc_device(name, args.os, upn, pw, outdir,
                                       args.checkin, args.verbose, step, args.profile)
                results.append(rec)
                progress.advance(task)
                if rec["note"]:
                    log(f"[red][!] {name} ({upn}) FAILED:[/red] {_esc(rec['note'])}" if HAVE_RICH
                        else f"[!] {name} ({upn}) FAILED: {rec['note']}")
                    # Hit this user's Intune device cap? That's a per-user boundary,
                    # not a run failure: skip this user's remaining devices (they'd
                    # all fail the same way) and move on — regardless of
                    # --continue-on-error. Also covers re-runs where the user
                    # already had devices from an earlier batch.
                    if _is_cap_error(rec["note"]):
                        skipped = args.per_user - (d + 1)
                        if skipped > 0:
                            progress.advance(task, skipped)
                            done += skipped
                        if user_ok:
                            # enrolled some this run, then hit the wall -> genuine 15 cap
                            msg = (f"{upn} reached the Intune device cap after {user_ok} "
                                   f"device(s); skipping {skipped} more and moving to the next user.")
                        else:
                            # failed on the very first device -> NOT the per-run cap
                            msg = (f"{upn} was blocked on its first device — not the per-run cap. "
                                   f"Could be a device cap from a previous run, an Intune enrollment "
                                   f"restriction, a licensing/MDM-scope issue, or a profile/OS mismatch. "
                                   f"Skipping this user; re-run with -v to see the real error.")
                        log(f"[yellow][*] {msg}[/yellow]" if HAVE_RICH else f"[*] {msg}")
                        break
                    if not args.continue_on_error:
                        stopped = True
                        break
                else:
                    user_ok += 1
                    log(f"[green][+][/green] {name} ({upn})" if HAVE_RICH
                        else f"[+] {name} ({upn})")
            if stopped:
                break
    return results, stopped


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main():
    global ROADTX

    p = argparse.ArgumentParser(
        description="Bulk-enroll fake devices to Intune via pytune.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("-n", "--count", type=int, default=None,
                   help="number of devices (single-user mode; mutually exclusive with --users-file)")
    p.add_argument("--users-file", default=None,
                   help="CSV from provision_users.py (upn,password,licensed); enroll per user via "
                        "username/password (users must be MFA-exempt)")
    p.add_argument("--per-user", type=int, default=15,
                   help="devices per user in --users-file mode (Intune cap is 15)")
    p.add_argument("-o", "--os", default=None, choices=["Android", "Windows", "Linux"],
                   help="device OS (default: inferred from --profile's \"os\", else Android)")
    p.add_argument("--name-style", default="custom", choices=["custom", "model", "hostname"],
                   help="device naming scheme (custom -> <prefix>-<random>, e.g. LoadTest-3f9a1c)")
    p.add_argument("--prefix", default="LoadTest", help="name prefix (used by --name-style custom)")
    p.add_argument("--outdir", default="devices", help="directory for generated certs/tokens")
    p.add_argument("--report-dir", default="bulk-reports",
                   help="directory for the timestamped CSV run reports")
    p.add_argument("--checkin", action=argparse.BooleanOptionalAction, default=True,
                   help="check in after each enroll (default: on; use --no-checkin to skip)")
    p.add_argument("--skip-auth", action="store_true",
                   help="skip the interactive device-code login (reuse existing .roadtools_auth)")
    p.add_argument("--continue-on-error", action="store_true",
                   help="keep going if a device fails (default: stop)")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="print full pytune/roadtx output for each device")
    p.add_argument("--seed", type=int, default=None, help="RNG seed for reproducible names")
    p.add_argument("--profile", default=None,
                   help="device attribute profile JSON applied to every device (see profiles/, "
                        "e.g. profiles/android15.json)")
    args = p.parse_args()

    if args.seed is not None:
        random.seed(args.seed)

    ROADTX = find_roadtx()

    if not os.path.isfile(PYTUNE):
        sys.exit(f"[!] cannot find pytune.py next to this script ({PYTUNE})")

    if bool(args.count) == bool(args.users_file):
        sys.exit("[!] specify exactly one of --count (single-user) or --users-file (multi-user).")

    # Intune's hard ceiling is 15 devices per user; nothing above that can ever
    # enroll, so clamp rather than burn guaranteed-fail attempts. (The tenant's
    # actual limit may be lower — that case is handled at runtime by skipping to
    # the next user when an enrollment restriction is hit.)
    if args.users_file and args.per_user > 15:
        print(f"[!] --per-user {args.per_user} exceeds Intune's hard cap of 15 devices/user; "
              f"clamping to 15.")
        args.per_user = 15
    if args.users_file and args.per_user < 1:
        sys.exit("[!] --per-user must be at least 1.")

    outdir = os.path.abspath(args.outdir)
    os.makedirs(outdir, exist_ok=True)
    report_dir = os.path.abspath(args.report_dir)
    print(f"[*] output directory: {outdir}")

    # resolve the device profile to an absolute path (pytune runs with cwd=outdir,
    # so a relative --profile would otherwise be looked up in the wrong place)
    profile_os = None
    if args.profile:
        args.profile = os.path.abspath(args.profile)
        if not os.path.isfile(args.profile):
            sys.exit(f"[!] profile not found: {args.profile}")
        try:
            with open(args.profile) as f:
                profile_os = (json.load(f) or {}).get("os")
        except (OSError, ValueError) as e:
            sys.exit(f"[!] could not read profile {args.profile}: {e}")
        if profile_os:
            profile_os = str(profile_os).strip().capitalize()  # windows -> Windows
        print(f"[*] device profile: {args.profile}")

    # Reconcile the OS. The profile implies an OS, so you don't have to pass --os;
    # if you pass both, they must agree (a Windows profile on Android devices
    # enrolls junk that Intune rejects).
    if args.os and profile_os and args.os != profile_os:
        sys.exit(f"[!] --os {args.os} but profile is for {profile_os}. "
                 f"Drop --os (it's inferred from the profile) or pick a matching profile.")
    if not args.os:
        args.os = profile_os or "Android"
        if profile_os:
            print(f"[*] OS inferred from profile: {args.os}")

    # ---- multi-user mode: username/password (ROPC); users must be MFA-exempt ----
    if args.users_file:
        results, stopped = run_multiuser(args, outdir)
        _report(results, outdir, report_dir, args.checkin, stopped)
        sys.exit(0 if _all_ok(results, stopped) else 1)

    # ---- single-user mode: one device-code sign-in ----
    print(f"[*] roadtx: {' '.join(ROADTX)}")
    print(f"[*] enrolling {args.count} x {args.os} device(s)\n")

    # 1) one-time interactive auth -> broker refresh token in .roadtools_auth
    if not args.skip_auth:
        print("[*] Interactive sign-in (device code). Complete it + MFA in your browser.")
        ok, _ = run(
            ROADTX + ["gettokens", "--device-code", "-c", "broker", "-r", "enrollment"],
            cwd=outdir, interactive=True, label="initial auth",
        )
        if not ok:
            sys.exit("[!] initial authentication failed. Fix it and retry (or re-run).")
        print("[+] authenticated; refresh token saved.\n")
    else:
        if not os.path.isfile(os.path.join(outdir, TOKENFILE)):
            sys.exit(f"[!] --skip-auth set but no {TOKENFILE} in {outdir}. "
                     f"Run once without --skip-auth first.")
        print("[*] --skip-auth: reusing existing .roadtools_auth\n")

    results = []  # list of records (see below)
    used = set()
    stopped = False
    prof = ["--profile", args.profile] if args.profile else []

    with new_progress() as progress:
        task = progress.add_task("starting", total=args.count)

        for i in range(args.count):
            # unique name (guard against rare random collisions within this run)
            name = gen_name(args.os, args.name_style, args.prefix)
            while name in used or os.path.isfile(os.path.join(outdir, f"{name}.pfx")):
                name = gen_name(args.os, args.name_style, args.prefix)
            used.add(name)
            pfx = f"{name}.pfx"
            mdm = f"{name}_mdm.pfx"

            rec = {"name": name, "registered": False, "enrolled": False,
                   "checked_in": None, "note": ""}

            def step(desc):
                progress.update(task, description=f"[{i + 1}/{args.count}] {name}: {desc}")

            try:
                # 2) token for device registration, then entra_join.
                #    Must use -c broker: the refresh token is a broker-family
                #    token, so only the broker client can redeem it (any other
                #    client -> AADSTS70000 invalid_grant).
                step("auth (devicereg)")
                ok, out = roadtx_refresh(outdir, resource="devicereg", client="broker")
                if args.verbose:
                    log(out.rstrip())
                if not ok:
                    raise RuntimeError(f"token refresh (devicereg) failed: {_oneline(out)}")

                step("entra_join")
                ok, out = pytune_cmd("entra_join", "-o", args.os, "-d", name,
                                     "-f", TOKENFILE, *prof, cwd=outdir)
                if args.verbose:
                    log(out.rstrip())
                if not ok or not os.path.isfile(os.path.join(outdir, pfx)):
                    raise RuntimeError(f"entra_join failed: {_oneline(out)}")
                rec["registered"] = True

                # 3) broker token, then enroll_intune
                step("auth (enrollment)")
                ok, out = roadtx_refresh(outdir, resource="enrollment", client="broker")
                if args.verbose:
                    log(out.rstrip())
                if not ok:
                    raise RuntimeError(f"token refresh (enrollment) failed: {_oneline(out)}")

                step("enroll_intune")
                ok, out = pytune_cmd("enroll_intune", "-o", args.os, "-d", name,
                                     "-f", TOKENFILE, "-c", pfx, *prof, cwd=outdir)
                if args.verbose:
                    log(out.rstrip())
                if not ok or not os.path.isfile(os.path.join(outdir, mdm)):
                    raise RuntimeError(f"enroll_intune failed: {_oneline(out)}")
                rec["enrolled"] = True

                # 4) optional checkin (MDM cert only, no token needed)
                if args.checkin:
                    rec["checked_in"] = False
                    step("checkin")
                    ok, out = pytune_cmd("checkin", "-o", args.os, "-d", name,
                                         "-m", mdm, *prof, cwd=outdir)
                    if args.verbose:
                        log(out.rstrip())
                    if not ok:
                        raise RuntimeError(f"checkin failed: {_oneline(out)}")
                    rec["checked_in"] = True

                log(f"[green][+] {name} OK[/green]" if HAVE_RICH else f"[+] {name} OK")

            except RuntimeError as e:
                rec["note"] = str(e)
                log(f"[red][!] {name} FAILED:[/red] {_esc(str(e))}" if HAVE_RICH
                    else f"[!] {name} FAILED: {e}")
                results.append(rec)
                progress.advance(task)
                # Single-user mode: all devices belong to the one signed-in user,
                # so once their Intune cap is hit every remaining device would fail
                # the same way. Stop early (continuing is pointless here).
                if _is_cap_error(rec["note"]):
                    remaining = args.count - (i + 1)
                    if remaining > 0:
                        progress.advance(task, remaining)
                    enrolled_so_far = sum(1 for r in results if r["enrolled"])
                    if enrolled_so_far:
                        msg = (f"this account reached the Intune device cap after "
                               f"{enrolled_so_far} enrolled; remaining {remaining} would fail — stopping.")
                    else:
                        msg = ("first device was blocked — not the per-run cap. Could be a device cap "
                               "from a previous run, an Intune enrollment restriction, a licensing/"
                               "MDM-scope issue, or a profile/OS mismatch. Stopping; re-run with -v "
                               "for the real error.")
                    log(f"[yellow][*] {msg}[/yellow]" if HAVE_RICH else f"[*] {msg}")
                    break
                if not args.continue_on_error:
                    stopped = True
                    break
                continue

            results.append(rec)
            progress.advance(task)

    _report(results, outdir, report_dir, args.checkin, stopped)
    sys.exit(0 if _all_ok(results, stopped) else 1)


if __name__ == "__main__":
    main()
