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

Examples:
    python bulk_enroll.py --count 5                       # enroll + check in each
    python bulk_enroll.py --count 10 --no-checkin         # enroll only, skip checkin
    python bulk_enroll.py --count 3 --name-style hostname --outdir ./fleet
    python bulk_enroll.py --count 5 --skip-auth          # reuse existing .roadtools_auth
"""

import argparse
import csv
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
        w.writerow(["device_name", "registered", "enrolled", "checked_in", "note"])
        for r in results:
            ci = "" if r["checked_in"] is None else ("yes" if r["checked_in"] else "no")
            w.writerow([r["name"], "yes" if r["registered"] else "no",
                        "yes" if r["enrolled"] else "no", ci, r["note"]])

    def mark(v):
        return "[green]OK[/green]" if v else "[red]FAIL[/red]"

    if HAVE_RICH:
        table = Table(title="Bulk enrollment report", show_lines=False)
        table.add_column("Device", style="bold")
        table.add_column("Registered", justify="center")
        table.add_column("Enrolled", justify="center")
        if did_checkin:
            table.add_column("Checked in", justify="center")
        table.add_column("Note", style="dim", overflow="fold")
        for r in results:
            row = [_esc(r["name"]), mark(r["registered"]), mark(r["enrolled"])]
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
# Main
# --------------------------------------------------------------------------- #
def main():
    global ROADTX

    p = argparse.ArgumentParser(
        description="Bulk-enroll fake devices to Intune via pytune.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("-n", "--count", type=int, required=True, help="number of devices to enroll")
    p.add_argument("-o", "--os", default="Android", choices=["Android", "Windows", "Linux"], help="device OS")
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
    args = p.parse_args()

    if args.seed is not None:
        random.seed(args.seed)

    ROADTX = find_roadtx()

    if not os.path.isfile(PYTUNE):
        sys.exit(f"[!] cannot find pytune.py next to this script ({PYTUNE})")

    outdir = os.path.abspath(args.outdir)
    os.makedirs(outdir, exist_ok=True)
    print(f"[*] output directory: {outdir}")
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
                                     "-f", TOKENFILE, cwd=outdir)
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
                                     "-f", TOKENFILE, "-c", pfx, cwd=outdir)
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
                                         "-m", mdm, cwd=outdir)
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
                if not args.continue_on_error:
                    stopped = True
                    break
                continue

            results.append(rec)
            progress.advance(task)

    _report(results, outdir, os.path.abspath(args.report_dir), args.checkin, stopped)

    all_ok = results and all(
        r["enrolled"] and (r["checked_in"] in (None, True)) for r in results
    ) and not stopped
    sys.exit(0 if all_ok else 1)


if __name__ == "__main__":
    main()
