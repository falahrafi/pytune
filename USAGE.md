# pytune — Usage Guide

`pytune` impersonates a device to Microsoft Intune for **authorized security
research / red-team testing**. It registers a fake device to Entra ID, enrolls
it to Intune, and then "checks in" to pull down whatever configuration and
compliance profiles Intune would push to a real managed device.

> Use only against tenants you own or are explicitly authorized to test.

The flow has three stages:

1. **`entra_join`** — register the fake device to Entra ID → produces a device certificate (`<device>.pfx`).
2. **`enroll_intune`** — enroll that device to Intune → produces an MDM certificate (`<device>_mdm.pfx`).
3. **`checkin`** — talk to the Intune management server and dump the config pushed to the device.

Authentication to Microsoft is the fiddly part. `pytune` can take a
username/password directly, but most real tenants enforce **MFA**, which
password auth can't satisfy. The reliable path is to get tokens with
[`roadtx`](https://github.com/dirkjanm/ROADtools) (device-code flow handles MFA)
and feed the resulting `.roadtools_auth` token file to `pytune` with `-f`.

---

## Quick start (from scratch)

If you just want several devices enrolled and don't care about the internals,
this is the whole thing:

```powershell
# 1. get the code
git clone <your-fork-url> pytune
cd pytune

# 2. isolated environment + dependencies (includes roadtx)
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # Linux/macOS: source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt

# 3. enroll 5 Android devices (each is checked in by default).
#    You complete ONE device-code sign-in + MFA in your browser; it does the rest.
python bulk_enroll.py --count 5 --os Android
```

When it finishes you get a report table (how many registered / enrolled /
checked in) and a timestamped `bulk-reports\bulk_report_<timestamp>.csv`. Certs
land in `devices\`.

The rest of this guide explains each piece and the single-device commands.
New to this / something broke? Read on, and see **Troubleshooting** at the end.

---

## 1. Set up a Python environment

`pytune` and `roadtx` pull in specific versions of `cryptography`, `selenium`,
etc. **Install them into an isolated environment — never your global/base
interpreter.** (Installing into a shared base can partially overwrite
`cryptography` and break other tools.)

`roadtx` is already listed in `requirements.txt`, so one install gives you both.

### Option A — venv + pip (general, no conda)

From the repo root (`pytune/`):

**Windows (PowerShell):**
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

**Linux / macOS (bash):**
```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
```

When the env is active your prompt shows `(.venv)`. Run every `roadtx` /
`python pytune.py` command below in that activated shell. Open a new terminal
later? Just re-activate (`.\.venv\Scripts\Activate.ps1` or
`source .venv/bin/activate`) — no reinstall needed. Leave it with `deactivate`.

> If PowerShell blocks `Activate.ps1` with an execution-policy error, run once
> (per-user, no admin):
> `Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned`

### Option B — conda

```powershell
conda create -n pytune -c conda-forge --override-channels python=3.11 pip -y
conda activate pytune
pip install -r requirements.txt
```

Using `-c conda-forge --override-channels` avoids the Anaconda default-channel
Terms-of-Service prompt.

If `conda activate pytune` doesn't change your prompt to `(pytune)`, conda isn't
hooked into your shell yet. Run `conda init powershell` (or `conda init bash`),
**reopen the terminal**, then `conda activate pytune`.

Prefer not to activate? Prefix each command with
`conda run --no-capture-output -n pytune ...`. The `--no-capture-output` flag is
important — without it, interactive prompts (passwords, device-code URLs) get
buffered and look like a hang.

---

## 2. Get Microsoft tokens with roadtx

Which token each `pytune` step needs:

| pytune step     | Token file field used | roadtx resource to request |
|-----------------|-----------------------|----------------------------|
| `entra_join`    | `accessToken`         | device registration (`devicereg`) |
| `enroll_intune` | `refreshToken`        | `enrollment`, as **broker** client |
| `checkin`       | *(none — uses MDM cert)* | n/a |

### 2a. Simple case — tenant WITHOUT MFA

You can skip roadtx entirely and pass credentials straight to pytune with
`-u` / `-p` (pytune mints what it needs via ROPC). If that returns
`AADSTS50076` (MFA required), use the device-code flow below instead.

### 2b. Tenant WITH MFA — device-code flow

The device-code flow prints a URL + code; you complete sign-in **and MFA** in any
normal browser, so it works even on locked-down / proxied networks where an
automated Selenium browser login fails.

**For `enroll_intune`** — the refresh token must be redeemable by the Microsoft
Authentication Broker, so request it as the `broker` client for the
`enrollment` resource:

```powershell
roadtx gettokens --device-code -c broker -r enrollment
```

**For `entra_join`** (only if you still need to register the device) — request a
token for the device-registration service:

```powershell
roadtx gettokens --device-code -r devicereg
```

Each run writes/overwrites **`.roadtools_auth`** in the current directory. Do
**not** pass `-u`/`-p` with `--device-code` — supplying a password makes roadtx
fall back to the password flow and ignore `--device-code`.

> Minting a PRT (during `enroll_intune`) can rotate the refresh token, so if a
> later step complains the grant is invalid, just re-run the matching
> `roadtx gettokens ...` to refresh `.roadtools_auth`.

---

## 3. Register the device to Entra ID — `entra_join`

Skip this if you already have a valid `<device>.pfx` for a device registered in
the target tenant.

With a token file (`.roadtools_auth` holding a `devicereg` access token):

```powershell
python pytune.py entra_join -o Android -d LoadTest-0001 -f .roadtools_auth
```

Or, on a non-MFA tenant, directly:

```powershell
python pytune.py entra_join -o Android -d LoadTest-0001 -u user@tenant.onmicrosoft.com -p "<password>"
```

On success you get the Entra device certificate **`LoadTest-0001.pfx`**
(default password: `password`). Supported `-o` values: `Android`, `Windows`,
`Linux`.

---

## 4. Enroll the device to Intune — `enroll_intune`

Needs the Entra device cert (`-c`) and a broker refresh token (`-f`):

```powershell
python pytune.py enroll_intune -o Android -d LoadTest-0001 -f .roadtools_auth -c LoadTest-0001.pfx
```

On success you get the Intune MDM certificate **`LoadTest-0001_mdm.pfx`**
(password: `password`), and output like:

```
[*] resolved enrollment url: https://fef.<region>.manage.microsoft.com/StatelessEnrollmentService/DeviceEnrollment.svc
[+] successfully enrolled LoadTest-0001 to Intune!
[*] here is your MDM pfx: LoadTest-0001_mdm.pfx (pw: password)
```

---

## 5. Check in / steal configuration — `checkin`

`checkin` authenticates with the **MDM certificate only** (mutual TLS) — no
token file or device cert required:

```powershell
python pytune.py checkin -o Android -d LoadTest-0001 -m LoadTest-0001_mdm.pfx
```

It exchanges device info with Intune and prints any configuration/compliance
profiles targeted at the device (VPN, Wi-Fi, schedulers, device-lock policy,
etc.):

```
[*] checkin ended!
[!] maybe these are configuration profiles:
- .../Vendor/MSFT/VPNv2/Contoso%20VPN/AlwaysOn: false
...
```

Run it again any time to re-sync.

---

## 6. Bulk enrollment — `bulk_enroll.py`

To enroll many devices at once, use the `bulk_enroll.py` helper. You complete the
**device-code sign-in + MFA once**; it then loops over N devices, silently
refreshing tokens per device (via roadtx `--refresh-token file`) and running the
full `entra_join → enroll_intune` chain for each. All artifacts land in
`--outdir` (default `./devices`).

```powershell
# 5 Android devices named LoadTest-<random>, each checked in (default)
python bulk_enroll.py --count 5

# custom prefix -> Kiosk-3f9a1c, Kiosk-b4517a, ...
python bulk_enroll.py --count 3 --prefix Kiosk

# 10 devices, enroll only (skip check-in)
python bulk_enroll.py --count 10 --os Android --no-checkin

# realistic model-style names instead (Pixel-8-Pro-283f, ...)
python bulk_enroll.py --count 3 --name-style model

# Reuse an existing .roadtools_auth (no new sign-in)
python bulk_enroll.py --count 5 --skip-auth --outdir ./devices
```

Naming styles (`--name-style`, default `custom`). Every name gets a random
suffix so names never collide across runs; the script also skips any name whose
`.pfx` already exists in `--outdir`.

| style      | Android              | Windows           | Linux           |
|------------|----------------------|-------------------|-----------------|
| `custom`   | `LoadTest-3f9a1c`    | `LoadTest-3f9a1c` | `LoadTest-3f9a1c` (uses `--prefix`) |
| `model`    | `Pixel-8-Pro-283f`   | `DESKTOP-GUBBB8A` | `rhel-7b77e9`   |
| `hostname` | `android-efc63f0cd0e8` | `DESKTOP-YN1B7O2` | `ubuntu-d3593ad6` |

Check-in runs after each enroll **by default** (so OS/ownership details populate
in Intune); pass `--no-checkin` to enroll only.

Useful flags: `--continue-on-error` (don't stop on the first failure),
`--seed N` (reproducible names), `--prefix NAME` (custom-style prefix),
`--no-checkin` (skip the check-in step), `-v/--verbose` (show full
pytune/roadtx output per device). Run `python bulk_enroll.py -h` for all options.

### Progress + report

While it runs you get a live progress bar showing the current device and step.
When it finishes you get a summary table and totals, e.g.:

```
         Bulk enrollment report
┌─────────────────┬────────────┬──────────┬────────────┬──────┐
│ Device          │ Registered │ Enrolled │ Checked in │ Note │
├─────────────────┼────────────┼──────────┼────────────┼──────┤
│ LoadTest-8f38d4 │     OK     │    OK    │     OK     │      │
│ LoadTest-873744 │     OK     │   FAIL   │     -      │ ...  │
│ LoadTest-174d9d │     OK     │    OK    │     OK     │      │
└─────────────────┴────────────┴──────────┴────────────┴──────┘

Registered 3/3  |  Enrolled 2/3  |  Checked in 2/2
```

A machine-readable copy is written to its own folder,
`bulk-reports\bulk_report_<timestamp>.csv` (columns: device_name, registered,
enrolled, checked_in, note) — one timestamped file per run, kept separate from
the certs in `--outdir`. Change the location with `--report-dir`. The script
exits non-zero if any device failed, so it's CI/automation friendly.

Notes:
- Run it inside your activated env (so `roadtx` and the right `python` are on PATH).
  Under conda without activation, prefix with `conda run --no-capture-output -n pytune ...`.
- If a token refresh fails mid-run (e.g. the refresh token expired or Conditional
  Access demands re-auth), re-run without `--skip-auth` to sign in again.
- Devices appear in the Intune console after the usual propagation delay — see
  Troubleshooting.

---

## 7. Other commands

```powershell
python pytune.py -h                 # list all subcommands
python pytune.py check_compliant -h # check compliance status
python pytune.py retire_intune -h   # retire the device from Intune
python pytune.py entra_delete -c LoadTest-0001.pfx   # delete the device from Entra ID
python pytune.py download_apps -h   # download available Win32 apps/scripts (Windows)
python pytune.py get_remediations -h# download remediation scripts (Windows)
```

All auth-bearing commands accept the same `-u/-p`, `-r`, or `-f` options as
above.

---

## Troubleshooting

**`AADSTS50076: ... must use multi-factor authentication`**
The account requires MFA; password/ROPC auth can't satisfy it. Use the roadtx
**device-code** flow (§2b).

**`AADSTS70000: Provided grant is invalid or malformed` (during enroll)**
The refresh token in `.roadtools_auth` was issued for the wrong client. The PRT
request redeems it as the broker client, so the token must be requested that
way: `roadtx gettokens --device-code -c broker -r enrollment`. If it was fine
before and suddenly fails, the token was rotated/expired — re-run that command.

**`token file not found` / `UnboundLocalError: ... 'data'`**
`-f` points at a missing/invalid token file. Generate it first with
`roadtx gettokens ...`, and confirm `.roadtools_auth` exists in the directory
you run pytune from.

**roadtx `interactiveauth` fails: `Unable to obtain driver for firefox` /
`invalid peer certificate: UnknownIssuer`**
The Selenium browser flow needs Firefox + a driver, and a corporate
TLS-inspecting proxy blocks the driver download. Avoid it entirely — use the
**device-code** flow (§2b), which needs no local automated browser.

**`conda activate` does nothing (no `(pytune)` prefix)**
conda isn't initialized for your shell. Run `conda init powershell`, reopen the
terminal, then activate. Or prefix commands with
`conda run --no-capture-output -n pytune ...`.

**Device appears in Entra ID but not in Intune**
Usually just propagation lag — the Intune admin center can trail Entra by
minutes. Check the **Managed by / MDM** column on the Entra device object:
if it shows **Microsoft Intune**, the link is good and the console will catch
up; if it shows **None**, verify the user has an **Intune license** and is in
the **MDM user scope** (Entra → Mobility (MDM and MAM) → Microsoft Intune).

**A command "hangs" with no output under `conda run`**
Add `--no-capture-output` so interactive prompts and device-code URLs stream to
you: `conda run --no-capture-output -n pytune <command>`.

---

## Quick reference (full MFA run, from scratch)

```powershell
# one-time setup
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# (if the device isn't registered yet)
roadtx gettokens --device-code -r devicereg
python pytune.py entra_join -o Android -d LoadTest-0001 -f .roadtools_auth

# enroll to Intune
roadtx gettokens --device-code -c broker -r enrollment
python pytune.py enroll_intune -o Android -d LoadTest-0001 -f .roadtools_auth -c LoadTest-0001.pfx

# check in / dump config
python pytune.py checkin -o Android -d LoadTest-0001 -m LoadTest-0001_mdm.pfx
```
