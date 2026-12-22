# Get free Oracle ARM servers (2 OCPU / 12 GB) automatically, for two accounts

This repo keeps asking Oracle for one **Always Free Ampere A1** server per account
(VM.Standard.A1.Flex, 2 OCPU, 12 GB RAM, up to 200 GB disk) until Oracle has
room, then sends you an alert and switches itself off. It runs in GitHub's cloud,
so your laptop can be off.

**Why the old script kept failing:** it depended on a login session that
expires. This one signs each request with an **API key**, which does not expire,
so there is nothing to log out of. It also tries every availability domain (AD)
in your home region, waits politely when Oracle says "too many requests",
survives network errors, and checks before every try so it never makes two servers.

> Oracle's free ARM limit is now **2 OCPU and 12 GB RAM in total** per account
> (changed in 2026, see Oracle's "Always Free Resources" page), plus **200 GB**
> of disk in total. No script can force Oracle to have capacity; this one just
> keeps asking about every 90 seconds, day and night, which is what usually works.

---

## What you need

- Your own Oracle Cloud Free Tier account (you sign in to its **home region**).
- A free GitHub account.
- 10 minutes.

**You add only two secrets per account.** Everything else is found or made
automatically on each run: the root compartment, every availability domain, the
newest Ubuntu 24.04 ARM image, a free public network (if you don't have one),
and an SSH key (if you don't give one).

## Step 1: Make an API key in Oracle

1. Sign in at cloud.oracle.com.
2. Click the profile icon (top right), then **My profile**.
3. Open **API keys** (newer consoles put it under the **Tokens and keys** tab),
   then **Add API key**.
4. Pick **Generate API key pair**, click **Download private key** (a `.pem`
   file), then **Add**. Keep this `.pem` safe: you also need it later to unlock
   your SSH key.
5. Oracle now shows a **Configuration file preview**. Copy all of it. It looks like:

   ```ini
   [DEFAULT]
   user=ocid1.user.oc1..xxxx
   fingerprint=12:34:...
   tenancy=ocid1.tenancy.oc1..xxxx
   region=ap-mumbai-1
   key_file=<path to your private keyfile> # TODO
   ```

   Leave the `key_file` line as it is; the workflow fixes it. The `region` must be
   your home region (the script checks this and tells you if it is wrong).

## Step 2: Add two secrets per account

In the repo: **Settings > Secrets and variables > Actions > New repository secret**.
Add each name exactly as written.

| Secret | What to paste |
|---|---|
| `OCI_CONFIG_1` | Account 1's Configuration file preview, whole, as Oracle shows it |
| `OCI_KEY_1` | Account 1's private key: open the `.pem` in Notepad and paste everything, including the BEGIN and END lines |
| `OCI_CONFIG_2` | Account 2's Configuration file preview |
| `OCI_KEY_2` | Account 2's private key `.pem` text |

Optional extras:

| Secret | What it does |
|---|---|
| `SSH_PUBLIC_KEY_1`, `SSH_PUBLIC_KEY_2` | Your own SSH public key (`ssh-ed25519 ...`). Leave out and the run makes one for you (see "Log in to your server"). |
| `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`, or `NTFY_TOPIC` | Alerts on your phone. Each starts with [Account 1] or [Account 2]. |

**Make sure each config preview and `.pem` come from the same API key.** The
fingerprint in the preview must match the key you downloaded with it.

**Two accounts, two separate workflows.** `claim-account1` uses only the `_1`
secrets and `claim-account2` only the `_2` secrets. Each asks about every 90 seconds in
its own home region and asks for exactly **2 OCPU / 12 GB on Ubuntu 24.04 (ARM)**,
nothing smaller. When one gets its server, only that workflow switches off; the
other keeps going. Using just one account? Leave the other's secrets out and
switch its workflow off (Actions > the workflow > ... > Disable workflow).

**About your friend's account:** GitHub only lets the repo owner add secrets to a
personal repo, so their private key would have to reach you, and whoever controls
this repo could use it. Ask them first, and never send a private key through a
chat. The cleaner way: your friend makes their own copy of this repo in their own
GitHub account (**Fork**, then open its Actions tab and enable workflows), adds their own `OCI_CONFIG_1`
and `OCI_KEY_1` there, and disables `claim-account2` in their copy.

## Step 3: Turn it on and check it

1. Open the **Actions** tab. If GitHub asks, click to enable workflows.
2. First check the settings without creating anything: click
   **claim-account1 > Run workflow**, tick **Only check the settings**, and run it.
   Do the same for **claim-account2**. A green run means the key, region and
   Ubuntu image are fine (a missing network is fine too: the first normal run
   creates it). A red run names the exact secret or
   setting to fix.
3. Then click **Run workflow** again on each, without the tick. From now on both
   run by themselves. Each run keeps asking Oracle for about 50 minutes, a try
   about every 90 seconds, then starts the next run. If Oracle says "too many
   requests", the next try waits 90 seconds, then 120, 180, 240 and at most 300
   if it keeps happening; the first normal answer goes straight back to 90.

## How to tell it's working

You never have to guess. Open **Actions**, click the newest run of an account,
and look at its **Summary** page. It shows a small table like this:

| | This run | Since first run |
|---|---|---|
| Launch attempts | 3 | 412 |
| Out of host capacity | 3 | 405 |
| Rate limited (429) | 0 | 6 |
| Last Oracle message | Out of host capacity. | |

- **Green run, "still trying (normal)":** everything is set up right. Oracle simply has
  no free A1 space yet. It keeps going on its own.
- **Red run, "needs a fix":** the summary says exactly what to fix (a secret, the
  region, the network). After the same problem three runs in a row, it checks
  every 30 minutes instead of every few, until you fix it. GitHub also emails you
  about failed runs.
- **"server being set up":** Oracle accepted the request. The next run checks that
  the server is really running before anything switches off.
- **"server ready":** the server is confirmed running (or stopped by you). The
  summary says so, you get one alert with the IP, and that account's workflow
  switches itself off. The other account keeps going.
- **Daily "still trying" alert:** if you set up Telegram or ntfy, each account
  sends one short message a day (about 8:30 AM India time) with its total tries,
  so you know it's alive even when nothing changes.

The run log never prints your OCIDs, fingerprint, region, IP or private key. GitHub
hides them as `***`, because this repo's logs are public.

## Check that it's real (proof check)

Actions > **proof-check** > Run workflow, pick the account. It creates nothing.
Its Summary shows the exact shape, size, image, subnet and availability domains
every run uses, Oracle's own capacity report for 2 OCPU / 12 GB in each fault
domain, and Oracle's answers to two deliberately wrong requests (a shape and an
image that don't exist), which come back as errors other than "out of capacity".
It sends two launch requests a minute apart, so the next normal try may get a
"too many requests" answer and wait a little longer. Use it now and then, not
on a schedule.

## It keeps going on its own

Each account works toward one goal: one free 2 OCPU / 12 GB Ubuntu server that
Oracle shows as running. Until it sees that, it keeps going. These keep it running
without you:

- **An hourly timer** on each account's workflow, as a backup only. GitHub's timer
  is sometimes late, and on some new repos it takes hours to start.
- **A self-restart:** each run keeps trying for about 50 minutes, then starts the
  next run itself, unless another run of that account is already waiting or
  running. Only one run per account can run at a time, and a new run waits until
  at least 70 seconds have passed since the last ask (longer after "too many
  requests"), so the pace holds across runs.
- **The watchdog** (`watchdog.yml`, every hour) checks both accounts. It starts a
  run for an account only when none of its runs is going or waiting and the last
  one ended more than 15 minutes ago, and switches an account
  back on if GitHub paused it for inactivity. It leaves alone an account that
  switched itself off because its server exists. If the repo has had no commit
  for 45 days, it makes one tiny "keep-alive" commit, because GitHub pauses
  timers in public repos after 60 quiet days. Once both servers exist, it
  switches itself off.
- **The accounts watch each other:** every run also checks the other account and
  the watchdog. If the other account has had no run for 70 minutes, or the
  watchdog none for 90 minutes, it starts them. It only starts runs; the two
  accounts never share secrets or settings.

A failed run never switches anything off. Only a created server does, and only
for its own account. Each account's runs queue one at a time, every run has a
time limit so nothing can hang, and the counters are saved even when a run fails.

## Log in to your server

When a server is created you get the alert (if set up), the run's Summary says
**server ready**, and that account's workflow switches itself off. The public IP
is in the alert and in the Oracle console (**Compute > Instances**).

- **If you added `SSH_PUBLIC_KEY_N`:** `ssh -i ~/.ssh/id_ed25519 ubuntu@<public-ip>`
- **If you didn't:** the run that created the server made an SSH key for you
  and saved two locked copies:
  - in your **Oracle account**: **Storage > Buckets > a1-claim-keys** (a private
    bucket, kept until you delete it; tiny, inside the free 20 GB), and
  - under **Artifacts** at the bottom of that run's page (`oracle-ssh-key-accountN`,
    kept 90 days).

  Both are locked with your Oracle API key, so only your `.pem` can open them.
  That is why they're safe even though this repo is public. Download either one
  next to this repo's `key_box.py` (unzip the artifact first), then:

  ```bash
  python3 -m pip install cryptography
  python3 key_box.py unlock the-file-you-downloaded.locked path/to/your-oracle-key.pem > oracle_ssh_key
  chmod 600 oracle_ssh_key
  ssh -i oracle_ssh_key ubuntu@<public-ip>
  ```

  On Windows use `python` instead of `python3`, and skip the `chmod` line.
  Keep `oracle_ssh_key` private. Oracle can't add a new key to a server you
  can't log in to, so don't delete the bucket copy until you've saved the key.
- Keep the server in use. Oracle can reclaim an Always Free instance that stays
  idle for 7 days (CPU, network and memory all under 20%).

---

## Alerts (optional)

**Telegram:** in Telegram, message **@BotFather**, send `/newbot`, and follow the
steps to get a bot token. Send your new bot any message (it can't message you
first). Then message **@userinfobot** to get your chat id. Save both as secrets.

**ntfy (no account needed):** install the ntfy app, subscribe to a long random
topic name (like `a1-hitesh-7f3k9q2x`), and save that name as `NTFY_TOPIC`.
Anyone who guesses the topic can read it, so make it hard to guess.

To test alerts on your own computer: fill the alert lines in `settings.ini`
and run `python3 oci_a1_claim.py --test-alert`. (Don't commit them to a public repo.)

## Option B: an always-on Linux machine (tries about every 90 seconds)

Same pace as GitHub, but it needs a Linux machine that stays on
(for example a free AMD micro instance you already have in Oracle). Run only
one option at a time.

```bash
sudo apt update && sudo apt install -y python3-venv
mkdir -p ~/oracle-a1-claim && cd ~/oracle-a1-claim   # copy this repo's files here
python3 -m venv venv && venv/bin/pip install -r requirements.txt

mkdir -p ~/.oci
nano ~/.oci/config              # paste the preview, set key_file=~/.oci/oci_api_key.pem
nano ~/.oci/oci_api_key.pem     # paste the private key
chmod 600 ~/.oci/config ~/.oci/oci_api_key.pem
nano settings.ini               # set ssh_public_key_file, and an alert if you like

venv/bin/python oci_a1_claim.py --check      # validates everything, creates nothing

sudo cp extras/oci-a1-claim.service /etc/systemd/system/
sudo sed -i "s/REPLACE_WITH_YOUR_USERNAME/$USER/g" /etc/systemd/system/oci-a1-claim.service
sudo systemctl daemon-reload
sudo systemctl enable --now oci-a1-claim
journalctl -u oci-a1-claim -f   # watch the log (Ctrl+C to stop watching)
```

systemd restarts it after a crash or reboot and stops it once the server exists.
Status is also in `a1-claim-data/state.json` and `a1-claim-data/claim.log`.

**Cron instead of systemd:** `*/5 * * * * cd ~/oracle-a1-claim && venv/bin/python oci_a1_claim.py --once`

---

## If something goes wrong

| Log says | What to do |
|---|---|
| `OCI config problem ... fingerprint malformed` or a key error | `OCI_CONFIG` or `OCI_KEY` was pasted wrong. Paste them again in full. |
| `Oracle rejected the API key (401)` | The key isn't added in Oracle, or the .pem doesn't match. Wait a minute after adding a key. |
| `region ... but your home region is ...` | Change the `region=` line in `OCI_CONFIG` to your home region. |
| `Could not create a public network automatically` | Your account hit its network limit or lacks permission. In Oracle: Networking > Virtual cloud networks > Start VCN Wizard > Create VCN with Internet Connectivity. |
| `LimitExceeded ... Retrying anyway` | An A1 server may already exist in another compartment, or be stopped or still deleting. Check Compute > Instances; it keeps retrying meanwhile. |
| `rate limited (429)` | Normal. It waits longer and carries on. |
| `Secret OCI_KEY_1 is missing` or `is not a private key` | Paste the whole `.pem` private key (with the BEGIN and END lines) into that secret. |
| `OCI_CONFIG_1 has no 'tenancy=' line` | Copy the Configuration file preview again so each setting is on its own line. |
| A run is marked failed (red) | That account has a settings problem. It keeps checking, and the alert repeats about once an hour, until you fix the secret the log names. GitHub also emails you about failed runs. |
| Scheduled runs stopped after weeks | The watchdog handles this. If the watchdog itself was paused, open Actions > watchdog > Enable workflow. |

## Settings you can change (`settings.ini`)

- `shapes = 2:12` creates exactly 2 OCPU / 12 GB (the full free allowance).
- `boot_volume_gb = 200` uses the whole free 200 GB for the boot disk. The script
  lowers it automatically if other disks already use part of the 200 GB.
- `image_os_version = 24.04`: each run looks up the newest Canonical Ubuntu 24.04
  aarch64 image in that account's own region, so no image OCID is hard-coded.
- `interval_seconds = 90` is the pause between tries, with up to 10% random extra.
  `rate_limit_steps = 90, 120, 180, 240, 300` are the waits after the 1st, 2nd,
  3rd, 4th and later "too many requests" in a row; the first normal answer goes
  straight back to `interval_seconds`. `min_gap_seconds = 70` is the shortest gap
  between two asks, also across runs.

---

## How it handles problems

| Situation | What it does |
|---|---|
| Out of host capacity (500) | Normal. Tries every AD, then again next pass. |
| Too many requests (429) | Waits 90 seconds, then 120, 180, 240 and at most 300 if it keeps happening, across GitHub runs too. The first normal answer goes straight back to 90 seconds. |
| 5xx or "internal error" | Treated like no capacity: tries again on the next AD. |
| Missing or wrongly pasted secret | Caught before Oracle is even called, with the secret's name and a plain fix. |
| Network drop or timeout | Re-checks whether the server got created anyway, then retries. |
| Oracle accepts, then deletes the new server | Notices and keeps trying. |
| Oracle accepts, but the server is still being set up | Saves the new SSH key at once, then the next run checks it is running before switching off. Never launches a second one meanwhile. |
| LimitExceeded | Re-checks for an existing server; if none, keeps retrying. |
| No public network | Creates one free network (VCN, internet gateway, route, public subnet) once, named `a1-claim-...`, and reuses it on every later run. |
| Oracle busy (429 or 5xx) before trying | Counts as "still trying", not as a fault. |
| Bad key, wrong region | Logs exactly what to fix, alerts about once an hour, keeps retrying: about once an hour at first, then every 30 minutes after three runs in a row with the same problem. |
| A server already exists | Never creates a second one; reports it and switches that account off once it is past "being set up". |
| Two copies start at once | A lock file lets only one run (Option B). GitHub's concurrency setting does the same. |

## Good to know

- **GitHub's rules:** GitHub says Actions are meant for building and testing the
  code in the repo, and the well-known hitrov project warns that scheduled jobs
  like this can break GitHub's terms. Each run here is one short ask, but
  GitHub could still pause Actions on the repo. Option B on a free
  Oracle AMD micro server avoids that.
- **Free limits:** 2 OCPU / 12 GB of A1 and 200 GB of disk per Oracle account,
  in its home region only (Oracle's "Always Free Resources" page, December 2026).

## Why some popular ideas aren't used

- **A Reserved Public IP:** Oracle's "Always Free Resources" page doesn't list
  reserved IPs, so one could cost money. The normal public IP the server gets
  stays the same while the server exists, including through stop and start.
- **A small boot disk plus a separate 150 GB data disk:** this repo gives the
  whole free 200 GB to the boot disk instead, so there's nothing to attach or
  mount. If you want a separate data disk later, lower `boot_volume_gb`.
- **Ubuntu "Minimal":** it leaves out many everyday tools and the free disk
  limit is the same either way, so the full Ubuntu 24.04 ARM image is used.
- **Checking by server name:** this repo checks for *any* running or stopped A1
  server in the account before every try, which is stricter than checking one
  name, so it can never make a second one.

## Credits

Ideas checked against these open-source projects (no code copied):

- [hitrov/oci-arm-host-capacity](https://github.com/hitrov/oci-arm-host-capacity): count
  existing instances of the shape before launching, so it never makes duplicates.
- [Alex Pua's write-up](https://dev.to/alexpua/how-i-stopped-fighting-oracles-out-of-host-capacity-and-let-a-script-catch-a-free-arm-server-for-41a6):
  split errors into "retry" and "needs a fix", rotate ADs, and a read-only config check.
