# Adding more devices to the test Intune tenant

A short guide for adding fake devices to our test Intune tenant with pytune.
For what each command and flag does, see [USAGE.md](USAGE.md).

**Account:** everyone uses the shared admin account **`admin@M365EDU241947.onmicrosoft.com`**.
Use it to sign in to every portal link in this guide, and whenever a script asks you to sign in.
Ask the repo owner for the password and for how to complete the MFA prompt.

---

## How capacity works: users, licenses, device limit

Three things decide how many devices you can add:

| | What it is | Limit |
|---|---|---|
| **User** | Every device is enrolled *by* a user account. Our test users are `loadtestNNN@m365edu241947.onmicrosoft.com` and are in the `pytune-loadtest` group. | Any number, but each one needs a license. |
| **License** | A user can only enroll devices if it has a license that includes Intune. The tenant has a fixed pool of license seats, and each new user takes one. | Number of free seats in the tenant. |
| **Device limit** | Intune lets each user hold a limited number of devices. Once a user is full, the next enrollment for that user fails. | **15 devices per user.** |

So the formula is:

```
max devices = licensed users × 15
```

When you want more devices, find the first row that matches your situation:

| Situation | What to do |
|---|---|
| Some users still have fewer than 15 devices | Enroll more devices on those users. |
| Every user is full, **and there are free license seats** | Create new users, then enroll on them. |
| Every user is full, **and there are no free seats** | Free up room: **delete old devices** (frees slots on that user), or **delete old test users** (frees license seats). |

### Where to see and change each one

| To… | Link | Menu path (if the link moves) |
|---|---|---|
| See **license seats** (total / used / free) | [Microsoft 365 admin → Licenses](https://admin.cloud.microsoft/#/licenses) | Microsoft 365 admin center → Billing → Licenses |
| See **test users** and their licenses | [Entra → All users](https://entra.microsoft.com/#view/Microsoft_AAD_UsersAndTenants/UserManagementMenuBlade/~/AllUsers) | Entra admin center → Identity → Users → All users (filter Department = `pytune-loadtest`; open a user → **Licenses**) |
| See the **test group** | [Entra → Groups](https://entra.microsoft.com/#view/Microsoft_AAD_IAM/GroupsManagementMenuBlade/~/AllGroups) | Entra admin center → Identity → Groups → All groups → `pytune-loadtest` |
| See / set the **device limit per user** (Intune) | [Intune → Device limit restrictions](https://intune.microsoft.com/#view/Microsoft_Intune_DeviceSettings/DevicesEnrollmentMenu/~/deviceLimitEnrollmentRestrictions) | Intune admin center → Devices → Device onboarding → Enrollment → Enrollment device limit restrictions → **All users and all devices** → Properties → **Device limit** (currently 15, the max) |
| See / set **max devices per user** (Entra) | [Entra → Device settings](https://entra.microsoft.com/#view/Microsoft_AAD_Devices/DevicesMenuBlade/~/DeviceSettings/menuId/Devices) | Entra admin center → Identity → Devices → Device settings → **Maximum number of devices per user** (currently 50; keep it ≥ 15) |
| See / delete **devices** in Intune | [Intune → All devices](https://intune.microsoft.com/#view/Microsoft_Intune_DeviceSettings/DevicesMenu/~/allDevices) | Intune admin center → Devices → All devices |
| See / delete **devices** in Entra | [Entra → All devices](https://entra.microsoft.com/#view/Microsoft_AAD_Devices/DevicesMenuBlade/~/Devices/menuId/Devices) | Entra admin center → Identity → Devices → All devices |

There are two device limits. The **Intune** one (15) is the one you'll normally hit.
The **Entra** one counts registered devices, including ones you deleted in Intune but
not in Entra. If it's set lower than 15, it blocks enrollment first.

> **Most likely case:** the tenant is close to full. Users `loadtest001`–`loadtest073`
> already exist, and Intune holds about 1,060 devices out of a possible 1,095
> (73 × 15), as of 18 Dec 2026. Expect to remove old devices or users before you
> can add many new ones.

---

## Before you start

### Get the repo ready (one time)

You need git and Python 3 (3.11 is known to work). In PowerShell:

```powershell
git clone https://github.com/falahrafi/pytune.git
cd pytune
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

When the environment is active, your prompt starts with `(.venv)`. Run every command in
this guide from the `pytune` folder with the environment active. Next time you open a terminal,
just `cd pytune` and run `.\.venv\Scripts\Activate.ps1` again; you don't need to reinstall.

> If PowerShell refuses to run `Activate.ps1`, run this once, then try again:
> `Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned`
>
> On Linux or macOS, or to use conda instead, see [USAGE.md §1](USAGE.md#1-set-up-a-python-environment).

To get the latest changes later, run `git pull` in the `pytune` folder.

### Good to know

- **When you sign in:** `provision_users.py` prints a code and a link. Open the link in any
  browser, enter the code, and sign in as `admin@M365EDU241947.onmicrosoft.com`. The token is
  saved in `.graph_auth`, so later `provision_users.py` runs can add `--skip-auth` to reuse it.
  `bulk_enroll.py --users-file` doesn't ask you to sign in. It uses the test users' passwords
  from the CSV.
- **`users.csv` is not in the repo.** It holds passwords, so it's git-ignored. To enroll on
  *existing* users, ask the repo owner for the CSV of those users. Otherwise create new users.
- **MFA is already handled.** The `pytune-loadtest` group is excluded from MFA, and new users
  are added to that group automatically, so you don't need to change anything in the portal.

---

## Step 1: Check what's free

**License seats:** sign in as the admin account when asked, then look at the `available` number.

```powershell
python provision_users.py --list-skus
```

You can also see seats in the portal: [Microsoft 365 admin → Licenses](https://admin.cloud.microsoft/#/licenses).

**Devices per user:** open [Intune → All devices](https://intune.microsoft.com/#view/Microsoft_Intune_DeviceSettings/DevicesMenu/~/allDevices),
then filter or sort by **Primary user UPN** to see how many devices each `loadtest…` user has.

---

## Step 2 (if needed): Free up room

### Delete old devices (frees device slots on their user)

1. **[Intune → All devices](https://intune.microsoft.com/#view/Microsoft_Intune_DeviceSettings/DevicesMenu/~/allDevices).** Search for the device name prefix
   (for example `LoadTest`), select the devices, then click **Delete**. For a lot of devices,
   use **Bulk device actions → Delete** (up to 100 at a time).
2. **[Entra → All devices](https://entra.microsoft.com/#view/Microsoft_AAD_Devices/DevicesMenuBlade/~/Devices/menuId/Devices).** Select the same devices and click
   **Delete**. Deleting in Intune alone leaves the Entra device object behind, and it still
   counts toward Entra's per-user device limit.
3. Optional: delete the matching `.pfx` files in `devices\`.

The slot is free as soon as the device is deleted in Intune. Enroll new devices on that same user.

### Delete old test users (frees license seats)

Delete the user's devices first (see above), so no orphaned devices are left behind. Then:
open [Entra → All users](https://entra.microsoft.com/#view/Microsoft_AAD_UsersAndTenants/UserManagementMenuBlade/~/AllUsers), filter **Department** = `pytune-loadtest`,
select the users and click **Delete**. Their license seat is freed.

---

## Step 3: Add devices

### Example: new batch of users

This is the usual flow. Pick a `--start-index` one higher than the highest existing
`loadtestNNN` (check the Entra user list), and write the new users to their own CSV.

```powershell
# 1. check free license seats (sign in as admin@M365EDU241947.onmicrosoft.com)
python provision_users.py --list-skus

# 2. create 10 new users: loadtest074..loadtest083 (--skip-auth reuses the sign-in from step 1)
python provision_users.py --count 10 --start-index 74 --out users-74-83.csv --skip-auth

# 3. enroll 15 devices on each of them
python bulk_enroll.py --users-file users-74-83.csv --per-user 15 --continue-on-error --profile profiles/android16.json
```

Don't create more users than there are free seats. Any extra users are created
**without a license** and can't enroll devices.

### Example: top up existing users

If some users still have free slots, enroll on just those users. Put them in their own CSV
and set `--per-user` to how many slots they have left. `--per-user` is how many devices to add
*this run*, not a target total.

```powershell
python bulk_enroll.py --users-file users-53-73.csv --per-user 5 --continue-on-error --profile profiles/windows11.json
```

### Picking a device type

The `--profile` flag sets the OS and model. The OS is taken from the profile, so you don't need `--os`.

| Profile | Device |
|---|---|
| `profiles/android16.json` | Android 16, Pixel 9 Pro |
| `profiles/android15.json` | Android 15, Pixel 9 |
| `profiles/android14-galaxy.json` | Android 14, Galaxy S24 |
| `profiles/windows11.json` | Windows 11, Dell Latitude |
| `profiles/windows10-vm.json` | Windows 10 VM |

---

## After the run

- Check the summary table at the end, or the CSV in `bulk-reports\`.
- New devices can take a few minutes to show up in the Intune console.
- If something failed, see [Troubleshooting in USAGE.md](USAGE.md#troubleshooting).
  A user that fails on its **first** device is usually already full (15 devices), or it has no license.
- Keep your `users-*.csv` file safe and don't commit it. It contains passwords.
