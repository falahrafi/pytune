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
git clone https://github.com/falahrafi/pytune.git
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
`--no-checkin` (skip the check-in step), `--profile FILE` (device profile —
OS version / model / etc., see §8), `-v/--verbose` (show full pytune/roadtx
output per device). Run `python bulk_enroll.py -h` for all options.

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
- **15-device cap:** a single device-code account can hold at most 15 Intune devices.
  If `--count` (plus any it already has) exceeds that, the script enrolls up to the
  cap, then stops early with a clear message rather than failing device after device.
  To go past 15, use the multi-user flow (§7).
- Devices appear in the Intune console after the usual propagation delay — see
  Troubleshooting.

---

## 7. Large-scale automation across many users — `provision_users.py`

One user can enroll at most **15** devices (Intune's per-user cap). To go beyond
that, enroll across multiple users. `provision_users.py` creates licensed test
users in **your own tenant** (e.g. `loadtest001@<you>.onmicrosoft.com`), and
`bulk_enroll.py --users-file` then enrolls devices for each — **non-interactively**.

The whole pipeline needs **one** interactive admin sign-in (to create the users);
device enrollment afterwards uses username/password, so it must be unblocked by a
one-time MFA exemption (below).

> **Capacity math.** Each licensed user enrolls up to 15 devices, so
> `devices = licensed users × 15`. For ~1000 devices you need ~67 licensed users.
> Check free seats with `--list-skus` before you commit to a target.

### Two scripts, one handoff file

The pipeline is deliberately split so it's **resumable** — a crash never wastes a
created (paid-for) user:

1. **`provision_users.py`** creates licensed users and writes them to `users.csv`.
   The users are real accounts that persist between runs.
2. **`bulk_enroll.py --users-file users.csv`** reads that file and enrolls devices.
   Re-run it as often as you like against the same `users.csv`; each run just adds
   more devices (up to the per-user cap). If enrollment errors out, the users still
   exist — just re-run step 2.

### Step 1 — create the users

```powershell
# see which licenses include Intune and how many seats are free
python provision_users.py --count 10 --list-skus

# create 10 users, auto-pick an Intune SKU, write users.csv
python provision_users.py --count 10
```

You sign in once as admin (device code + MFA). It creates the users in a security
group (`pytune-loadtest`), assigns an Intune license to each, and writes
`users.csv` (`upn,password,licensed`).

The created users are **identifiable** three ways, so you can find or bulk-select
them later (and clean them up): the UPN prefix (`loadtest…`), the security group
(`pytune-loadtest`), and a **Department** stamp (`pytune-loadtest`) — in the Intune
/ Entra user list, add or filter the *Department* column to isolate them. Change
these with `--prefix`, `--group`, `--department`.

**Validate small, then scale.** Create a couple of users first and prove the whole
chain (including check-in) works before committing to dozens:

```powershell
# create 2 users to validate the pipeline
python provision_users.py --count 2

# ... do the MFA exemption (Step 2), then a small enroll run (Step 3) ...

# happy? add 25 MORE users (loadtest003..027) WITHOUT overwriting the first 2
python provision_users.py --count 25 --start-index 3 --append --skip-auth
```

`--append` adds rows to the existing `users.csv` instead of overwriting it, and
`--start-index 3` continues the numbering from where you left off (so UPNs don't
collide). `--skip-auth` reuses the admin token from the first run (`.graph_auth`)
so you don't sign in again.

Useful flags: `--count N`, `--start-index N` (first `NNN` in the UPN),
`--append` (extend `users.csv` rather than overwrite), `--sku <PartNumber>`
(pick a specific license), `--prefix`, `--group`, `--department`, `--job-title`,
`--usage-location`, `--password` (fixed instead of random per user),
`--skip-auth` (reuse `.graph_auth`), `--dry-run` (preview, no changes),
`--list-skus` (list Intune SKUs and exit). `python provision_users.py -h` for all.

### Step 2 — exempt the test users from MFA (one-time, portal)

Username/password (ROPC) auth **can't satisfy MFA**, so the test group must be
excluded from **every** MFA / Conditional Access policy that would otherwise apply.
This is the step that trips people up — read it carefully, because enrollment
touches **two** separate Microsoft resources and a partial exclusion blocks the
second one.

**What "two resources" means.** A full enroll does:
- `entra_join` → talks to **device registration** (`enterpriseregistration.windows.net`)
- `enroll_intune` → talks to the **Microsoft Intune Enrollment** app
  (`enrollment.manage.microsoft.com`)

If your exclusion only covers the first, you'll see **registration succeed but
enrollment fail** with `AADSTS50079` / `interaction_required` — the classic symptom
of "I excluded the group but it still asks for MFA." The exclusion has to cover the
policy that gates **Intune Enrollment** too.

**First: is it Security Defaults or Conditional Access?**
Entra → **Overview → Properties → Manage security defaults**.
- **Security Defaults = Enabled** → MFA is enforced tenant-wide and **can't exclude
  a group**. Switch it **off** and use a Conditional Access policy instead (your A5
  tenant includes CA). Demo tenants only; see the warning below.
- **Security Defaults = Disabled** → you're on Conditional Access; go to the next step.

**Find which policy is blocking (do this first — don't guess).**
The enrollment call is **non-interactive** (ROPC), so look in the right place:
Entra → **Monitoring & health → Sign-in logs** → **User sign-ins
(non-interactive)** tab → filter to a test user (e.g. `loadtest001@…`). Open the
failed sign-in against the **Microsoft Intune Enrollment** app and read its
**Conditional Access** tab — it names the exact policy, its **Grant controls**
(you're looking for `Mfa`), and **Result: Failure**. That policy name is your
target. (The *interactive* tab only shows the registration legs, which succeed —
don't be fooled by those.)

**Exclude the group from that policy.**
Entra → **Protection → Conditional Access → Policies** → open the policy the log
named → **Assignments → Users → Exclude** tab → check **Users and groups** →
**Select excluded users and groups** → pick **`pytune-loadtest`** → **Save**.
Repeat for any other policy with a `Mfa` grant control if a later run surfaces one.

Two things you'll see on that policy page — both are fine:
- **Anti-lockout prompt on Save.** A red *"Don't lock yourself out!"* banner appears
  every time you save a CA policy. Leave the default **"Exclude current user,
  admin@… , from this policy"** selected so your admin can't be locked out, then
  Save. It's a standard safety prompt, unrelated to the `pytune-loadtest` exclusion.
- **Leave the Enable state as-is.** Add the group exclusion only — don't flip the
  policy to **Off** (that disables it for your real users too) or to **Report-only**
  (then it stops enforcing for everyone). The group exclusion is the surgical fix:
  the policy keeps protecting real users, only the test group is exempt.

> This is a deliberate security relaxation for throwaway test accounts on a tenant
> you control. Don't do it for real users, and clean the accounts up afterwards.
> If the blocking policy is clearly scoped to real principals (e.g. a *"MFA for
> partners and vendors"* policy), confirm your `loadtest…` accounts really are the
> intended exemption before saving.

### Step 3 — enroll across all users

```powershell
# small validation run first (2 devices per user)
python bulk_enroll.py --users-file users.csv --per-user 2

# full run once validated
python bulk_enroll.py --users-file users.csv --per-user 15 --continue-on-error
```

For each licensed user it enrolls `--per-user` devices (default 15) with
username/password — no device code, no roadtx. The run report gains a **User**
column so you can see which devices belong to which account. `--continue-on-error`
is recommended here so one user hitting a *non-cap* failure doesn't halt the batch.

#### The 15-device cap, and what happens on re-runs

Intune allows at most **15 devices per user** (hard ceiling; your tenant's limit may
be lower). Two things to understand:

- **`--per-user` is a per-run count, not a "top up to N" target.** The script
  enrolls that many devices *this run* — it doesn't look at how many the user already
  has. So if a user already has 2 devices from an earlier run and you run again with
  `--per-user 15`, it tries to add **15 more** (→ 17) and hits the cap on the 14th.
- **The script handles the cap gracefully.** When a user hits the cap, it logs it,
  **skips that user's remaining devices** (they'd all fail the same way) and moves to
  the next user — it does *not* burn attempts or halt the run. `--per-user` above 15
  is auto-clamped to 15 with a warning.

So re-running a batch that includes already-populated users is safe — those users
just top out early (a couple of skipped attempts) while fresh users fill to 15.

**To scale cleanly, prefer fresh users over re-running old ones.** Your 2 validation
users already hold a few devices; the tidiest path to more capacity is to *add* users
and let each fresh one take a full 15:

```powershell
# add 25 fresh users (loadtest003..027) to the same users.csv
python provision_users.py --count 25 --start-index 3 --append --skip-auth

# enroll 15 each; the 2 old users top out early & are skipped, the 25 new fill up
python bulk_enroll.py --users-file users.csv --per-user 15 --continue-on-error
```

If you specifically want the 2 validation users topped up to 15 as well, that happens
automatically in the run above — they just contribute ~13 each instead of 15, and the
cap-skip covers the overflow.

### Cleanup

Retire/delete the devices in Intune and remove the test users/group in Entra when
you're done. `users.csv` and `.graph_auth` hold credentials/tokens — they're
git-ignored; delete them when finished.

---

## 8. Device profiles — customize OS version, model, serial, etc.

By default every fake Android device reports the attributes of an Android 8.1
emulator (OS `8.2.0`, model `Android SDK built for x86`, serial `PYTUNE`, …). A
**device profile** — a small JSON file — overrides those, so your devices show up
in Intune as, say, Android 15 Pixels instead. Shipped in [`profiles/`](profiles/):

| Profile | Device |
|---------|--------|
| `profiles/android16.json` | Android 16, Google Pixel 9 Pro |
| `profiles/android15.json` | Android 15, Google Pixel 9 |
| `profiles/android14-galaxy.json` | Android 14, Samsung Galaxy S24 |
| `profiles/android8-emulator.json` | Android — the built-in defaults (reference / template) |
| `profiles/windows11.json` | Windows 11, Dell Latitude 7450 |
| `profiles/windows10-vm.json` | Windows — the built-in defaults (reference / template) |

Each profile declares its own `os`, so in a bulk run you just pass `--profile` and
the OS is set for you (Android profiles enroll Android devices, Windows profiles
enroll Windows devices).

**Use it in a bulk run** (applies to every device). You don't pass `--os` — it's
**inferred from the profile** (each profile declares its `os`):

```powershell
# Android 15 fleet  (OS inferred: Android)
python bulk_enroll.py --users-file users.csv --per-user 15 --continue-on-error --profile profiles/android15.json

# Windows 11 fleet  (OS inferred: Windows)
python bulk_enroll.py --users-file users.csv --per-user 15 --continue-on-error --profile profiles/windows11.json
```

> If you pass `--os` *and* a profile and they disagree (e.g. `--os Android` with a
> Windows profile), the run **stops with an error** rather than enrolling a
> mismatched device that Intune would reject. Passing a matching `--os` is fine but
> redundant. (Direct `pytune.py` calls still require `-o`; a mismatch there prints a
> warning.)

**Use it on a single command** (`entra_join`, `enroll_intune`, `checkin` all accept `--profile`):

```powershell
python pytune.py enroll_intune -o Android -d LoadTest-0001 -f .roadtools_auth -c LoadTest-0001.pfx --profile profiles/android15.json
python pytune.py checkin       -o Android -d LoadTest-0001 -m LoadTest-0001_mdm.pfx          --profile profiles/android15.json
```

> Apply the **same** profile at `enroll_intune` **and** `checkin` — the OS version
> is sent at enrollment *and* re-reported at check-in, so a mismatch looks odd.

### What a profile can set

Any subset of these keys (omit a key to keep the default):

| Key | Meaning | Example |
|-----|---------|---------|
| `os_version` | OS version shown in Intune | `"15.0.0"` |
| `api_level` | Android API level — **must match `os_version`** | `35` (Android 15) |
| `manufacturer` / `oem` | maker | `"Google"` |
| `model` | device model | `"Pixel 9"` |
| `device_type` / `hardware_version` | board / codename | `"tokay"` |
| `build_number` | OS build | `"AP3A.241005.015"` |
| `security_patch` | patch level | `"2024-10-05"` |
| `processor_arch` | CPU arch | `"arm64-v8a"` |
| `serial_number` / `imei` / `wifi_mac` / `android_id` | hardware identifiers | — |
| `language` | locale | `"en-US"` |
| `randomize_ids` | if `true`, give **each** device unique serial/IMEI/MAC/Android ID | `true` |
| `name` | label logged when the profile is applied | `"Android 15 (Pixel 9)"` |
| `os` | which OS the profile targets — sets `--os` for you in bulk runs | `"Android"` / `"Windows"` |

**API level ↔ OS version:** 9→28, 10→29, 11→30, 12→31, 13→33, 14→34, 15→35. Set
both together or Intune shows a mismatched device.

**`randomize_ids`** is recommended for load tests: without it every device reports
the same serial/IMEI/MAC (harmless — Intune keys on the unique Entra device ID —
but they look like clones). With it, each device gets distinct, well-formed
identifiers. The `android15` and `android14-galaxy` profiles enable it.

**Windows profiles** use a few different keys (Windows has no `api_level`/`imei`):
`os_platform` (e.g. `"Windows 11 Enterprise"`), `os_edition` (`"4"` = Enterprise),
`firmware_version`, `mac` (dash form, e.g. `00-00-00-00-00-00`), and
`processor_arch` as a number (`"9"` = x64, `"0"` = x86, `"12"` = ARM64).
`randomize_ids` randomizes the `mac` per device.

**Make your own:** copy the matching defaults template —
`profiles/android8-emulator.json` or `profiles/windows10-vm.json` (each lists every
field for that OS) — and edit the values. **Android and Windows** are fully
profile-driven; **Linux** honors `os_version` but not the other hardware fields.

---

## 9. Other commands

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
The account requires MFA; password/ROPC auth can't satisfy it. For single/bulk
device-code runs use the roadtx **device-code** flow (§2b). For the multi-user
ROPC pipeline (§7), exclude the test group from MFA (§7 Step 2).

**`AADSTS50079: ... must use multi-factor authentication` / `interaction_required`
during the multi-user run — registration OK but enrollment FAIL**
Your MFA exclusion doesn't cover the **Intune Enrollment** app. `entra_join`
(device registration) isn't behind the policy, but `enroll_intune`
(`enrollment.manage.microsoft.com`) still is. Add `pytune-loadtest` to the
**Exclude** list of the Conditional Access policy that gates Intune /
*All resources* — and if Security Defaults is enabled, turn it off and use CA
instead (it can't exclude a group). To find the exact policy, look in **Sign-in
logs → User sign-ins (non-interactive)** (the enrollment call is ROPC, so it's
*not* on the interactive tab) → open the **Microsoft Intune Enrollment** failure →
**Conditional Access** tab. Full walkthrough: §7 Step 2. Then re-run the same
`bulk_enroll.py --users-file` command — no code change needed, nothing is wasted.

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

**`enroll_intune failed: ... maybe enrollment restriction?`**
This is pytune's **generic** message for *any* failed Intune enrollment — it is
**not** proof of the 15-device cap. bulk_enroll now words it honestly: if it hits on
a user's **first** device (0 enrolled this run), it says *"blocked on its first
device — not the per-run cap."* Real causes to check, in order: a **profile/OS
mismatch** (a Windows profile enrolled as Android, or vice-versa — let `--profile`
set the OS, don't override with a wrong `--os`); the user already at the cap from a
**previous run**; an **Intune enrollment restriction** (Devices → Enrollment →
Enrollment restrictions) scoped to that user/platform; or a **licensing / MDM-scope**
gap. Re-run that user with **`-v`** to see the real `AADSTS…`/HTTP error instead of
the generic line.

**`provision_users.py`: a user is created but `licensed=False`**
Usually a transient Graph throttle during license assignment — most often
`409 ... concurrent requests being made to the tenant` or `429`. The script now
**auto-retries** these with backoff, so it should be rare. If one still slips
through (you'll see it in the summary and as `licensed=no` in `users.csv`), and a
seat is still free for that SKU, either re-assign the license in the portal
(Entra → **Users → <user> → Licenses → + Assignments**) and change that row's last
column in `users.csv` to `yes`, or just leave it — `bulk_enroll.py` skips
unlicensed users automatically. A `licensed=False` is *not* a capacity problem
unless `--list-skus` shows 0 seats free.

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
