#!/usr/bin/env python3
"""
oci_a1_claim.py

Keeps trying to create ONE Oracle Cloud "Always Free" Ampere A1 (ARM) instance
until it succeeds, then sends an alert and stops.

Why this works better than a browser-based retry:
  * It signs every request with an API signing key (~/.oci/config).
    API keys do not expire and there is no login session, so it never logs out.
  * It cycles through every availability domain (AD) in your home region and
    through a list of sizes (default 2 OCPU/12 GB, then 1 OCPU/6 GB).
  * It retries every ~60 s with random jitter, backs off on rate limits (429),
    survives network errors, and re-checks before every attempt so it never
    creates two instances.

Exit codes (used by systemd to decide whether to restart):
  0  an A1 instance exists (created now or found), or --once finished a pass
  2  configuration / permission problem that a restart will not fix
  1  anything else unexpected (systemd restarts it)

Run:  python3 oci_a1_claim.py --settings settings.ini
      python3 oci_a1_claim.py --settings settings.ini --check   (validate only)
      python3 oci_a1_claim.py --settings settings.ini --once    (one pass, for cron)
"""

import argparse
import configparser
import json
import logging
import logging.handlers
import os
import random
import signal
import smtplib
import ssl
import sys
import time
import urllib.parse
import urllib.request
import uuid
from email.message import EmailMessage

try:
    import oci
except ImportError:  # pragma: no cover
    print("The 'oci' package is missing. Install it with:  python3 -m pip install oci")
    sys.exit(2)

SHAPE = "VM.Standard.A1.Flex"
FREE_A1_OCPUS = 2        # Always Free A1 allowance (Oracle docs, checked Dec 2026)
FREE_A1_MEMORY_GB = 12
FREE_STORAGE_GB = 200    # boot + block volumes combined
MIN_BOOT_GB = 50
ALIVE_STATES = {"PROVISIONING", "STARTING", "RUNNING", "STOPPING", "STOPPED",
                "CREATING_IMAGE", "MOVING"}
NO_RETRY = oci.retry.NoneRetryStrategy()

log = logging.getLogger("a1claim")
_stop = False


class ConfigError(Exception):
    """A problem a restart will not fix (bad key, wrong region, missing subnet)."""


# ----------------------------------------------------------------- settings --

def load_settings(path):
    if not os.path.exists(path):
        raise ConfigError(f"Settings file not found: {path} (copy settings.example.ini)")
    cp = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
    cp.read(path, encoding="utf-8")

    def get(section, key, default=""):
        return cp.get(section, key, fallback=default).strip()

    shapes = []
    for part in get("instance", "shapes", "2:12").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            o, m = part.split(":")
            shapes.append((float(o), float(m)))
        except ValueError:
            raise ConfigError(f"Bad entry in shapes: '{part}'. Use OCPU:GB, e.g. 2:12, 1:6")
    for o, m in shapes:
        if o > FREE_A1_OCPUS or m > FREE_A1_MEMORY_GB:
            raise ConfigError(f"Size {o:g}:{m:g} is above the Always Free limit "
                              f"({FREE_A1_OCPUS} OCPU / {FREE_A1_MEMORY_GB} GB).")
    if not shapes:
        raise ConfigError("No sizes listed in [instance] shapes.")

    base = os.path.dirname(os.path.abspath(path))
    data_dir = os.path.expanduser(get("general", "data_dir", "")) or os.path.join(base, "a1-claim-data")

    out = {
        "oci_config_file": os.path.expanduser(get("oci", "config_file", "~/.oci/config")),
        "oci_profile": get("oci", "profile", "DEFAULT"),
        "compartment_id": get("oci", "compartment_id"),
        "subnet_id": get("oci", "subnet_id"),
        "image_id": get("oci", "image_id"),
        "image_os": get("oci", "image_os", "Canonical Ubuntu"),
        "image_os_version": get("oci", "image_os_version", "24.04"),
        "ssh_key_file": os.path.expanduser(get("oci", "ssh_public_key_file", "~/.ssh/id_ed25519.pub")),
        "display_name": get("instance", "display_name", "free-arm"),
        "label": get("general", "label"),
        "shapes": shapes,
        "boot_gb": int(get("instance", "boot_volume_gb", "50") or 50),
        "ads": [a.strip() for a in get("instance", "availability_domains").split(",") if a.strip()],
        "interval": float(get("retry", "interval_seconds", "60") or 60),
        "jitter": float(get("retry", "jitter", "0.25") or 0.25),
        "gap": float(get("retry", "seconds_between_attempts", "5") or 5),
        "max_backoff": float(get("retry", "max_backoff_seconds", "900") or 900),
        "tg_token": get("alert", "telegram_bot_token"),
        "tg_chat": get("alert", "telegram_chat_id"),
        "ntfy_topic": get("alert", "ntfy_topic"),
        "ntfy_server": get("alert", "ntfy_server", "https://ntfy.sh"),
        "smtp_host": get("alert", "smtp_host"),
        "smtp_port": int(get("alert", "smtp_port", "465") or 465),
        "smtp_user": get("alert", "smtp_user"),
        "smtp_password": get("alert", "smtp_password"),
        "email_to": get("alert", "email_to"),
        "data_dir": data_dir,
        "error_alerts": get("alert", "error_alerts", "yes"),
    }
    # Any text setting can also come from an environment variable named
    # A1_<NAME>, e.g. A1_TG_TOKEN or A1_NTFY_TOPIC. GitHub Actions uses this to
    # pass secrets without writing them into settings.ini.
    for key, val in list(out.items()):
        env = os.environ.get("A1_" + key.upper(), "").strip()
        if env and isinstance(val, str):
            out[key] = os.path.expanduser(env) if key.endswith(("_file", "_dir")) else env
    return out


def setup_logging(data_dir):
    os.makedirs(data_dir, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    log.setLevel(logging.INFO)
    log.handlers.clear()
    out = logging.StreamHandler(sys.stdout)
    out.setFormatter(fmt)
    log.addHandler(out)
    fh = logging.handlers.RotatingFileHandler(os.path.join(data_dir, "claim.log"),
                                              maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)


# ------------------------------------------------------------------- alerts --

def send_alert(s, title, body):
    """Best effort: an alert failing must never stop the script."""
    if s.get("label"):
        title = f"[{s['label']}] {title}"
    text = f"{title}\n\n{body}"
    if s["tg_token"] and s["tg_chat"]:
        try:
            data = urllib.parse.urlencode({"chat_id": s["tg_chat"], "text": text}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{s['tg_token']}/sendMessage",
                                   data=data, timeout=20).read()
            log.info("Telegram alert sent.")
        except Exception as e:
            log.warning("Telegram alert failed: %s", e)
    if s["ntfy_topic"]:
        try:
            req = urllib.request.Request(f"{s['ntfy_server'].rstrip('/')}/{s['ntfy_topic']}",
                                         data=body.encode(), headers={"Title": title})
            urllib.request.urlopen(req, timeout=20).read()
            log.info("ntfy alert sent.")
        except Exception as e:
            log.warning("ntfy alert failed: %s", e)
    if s["smtp_host"] and s["email_to"]:
        try:
            msg = EmailMessage()
            msg["Subject"], msg["From"], msg["To"] = title, s["smtp_user"], s["email_to"]
            msg.set_content(body)
            with smtplib.SMTP_SSL(s["smtp_host"], s["smtp_port"],
                                  context=ssl.create_default_context(), timeout=30) as smtp:
                smtp.login(s["smtp_user"], s["smtp_password"])
                smtp.send_message(msg)
            log.info("Email alert sent.")
        except Exception as e:
            log.warning("Email alert failed: %s", e)


# -------------------------------------------------------------- state / lock --

def write_state(s, **fields):
    path = os.path.join(s["data_dir"], "state.json")
    state = {}
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        pass
    state.update(fields)
    state["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, path)
    return state


def take_lock(data_dir):
    """Stop two copies running at once (e.g. cron overlapping with systemd)."""
    path = os.path.join(data_dir, "claim.lock")
    f = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    return f  # keep the handle open for the life of the process


# --------------------------------------------------------------- OCI helpers --

class Oci:
    def __init__(self, s):
        try:
            self.cfg = oci.config.from_file(s["oci_config_file"], s["oci_profile"])
            oci.config.validate_config(self.cfg)
        except Exception as e:
            raise ConfigError(f"OCI config problem ({s['oci_config_file']} [{s['oci_profile']}]): {e}")
        timeout = (10, 60)  # connect, read
        self.identity = oci.identity.IdentityClient(self.cfg, timeout=timeout)
        self.compute = oci.core.ComputeClient(self.cfg, timeout=timeout)
        self.network = oci.core.VirtualNetworkClient(self.cfg, timeout=timeout)
        self.storage = oci.core.BlockstorageClient(self.cfg, timeout=timeout)
        self.tenancy = self.cfg["tenancy"]
        self.region = self.cfg["region"]


def all_pages(fn, *args, **kwargs):
    return oci.pagination.list_call_get_all_results(fn, *args, **kwargs).data


def existing_a1(o, comp):
    insts = all_pages(o.compute.list_instances, comp)
    return [i for i in insts if i.shape == SHAPE and i.lifecycle_state in ALIVE_STATES]


def used_storage_gb(o, comp, ads):
    total = 0
    for v in all_pages(o.storage.list_volumes, compartment_id=comp):
        if v.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            total += v.size_in_gbs or 0
    for ad in ads:
        for b in all_pages(o.storage.list_boot_volumes, availability_domain=ad, compartment_id=comp):
            if b.lifecycle_state not in ("TERMINATED", "TERMINATING"):
                total += b.size_in_gbs or 0
    return total


def pick_image(o, s, comp):
    if s["image_id"]:
        return s["image_id"], s["image_id"]
    kw = {"operating_system": s["image_os"], "shape": SHAPE,
          "sort_by": "TIMECREATED", "sort_order": "DESC", "lifecycle_state": "AVAILABLE"}
    if s["image_os_version"]:
        kw["operating_system_version"] = s["image_os_version"]
    images = all_pages(o.compute.list_images, comp, **kw)
    if not images:
        raise ConfigError(f"No ARM image found for '{s['image_os']} {s['image_os_version']}'. "
                          "Set image_id in settings.ini instead.")
    names = lambda i: (i.display_name or "").lower()
    best = ([i for i in images if "aarch64" in names(i) and "minimal" not in names(i)]
            or [i for i in images if "minimal" not in names(i)] or images)
    img = best[0]
    return img.id, img.display_name


def pick_subnet(o, s, comp):
    if s["subnet_id"]:
        sn = o.network.get_subnet(s["subnet_id"]).data
    else:
        subs = [x for x in all_pages(o.network.list_subnets, comp)
                if x.lifecycle_state == "AVAILABLE" and not x.prohibit_public_ip_on_vnic]
        if not subs:
            raise ConfigError("No public subnet found in the compartment. In the Oracle console open "
                              "Networking > Virtual cloud networks > Start VCN Wizard > "
                              "'Create VCN with Internet Connectivity', then run again.")
        subs.sort(key=lambda x: x.availability_domain is not None)  # regional subnets first
        sn = subs[0]
    if sn.prohibit_public_ip_on_vnic:
        log.warning("Subnet %s is private: the new server will get no public IP.", sn.display_name)
    return sn


def public_ip(o, comp, instance_id):
    try:
        for att in all_pages(o.compute.list_vnic_attachments, comp, instance_id=instance_id):
            if att.lifecycle_state == "ATTACHED":
                vnic = o.network.get_vnic(att.vnic_id).data
                if vnic.public_ip:
                    return vnic.public_ip
    except Exception as e:
        log.warning("Could not read the public IP yet: %s", e)
    return None


# -------------------------------------------------------------- preparation --

def prepare(o, s):
    """Validate everything once. Raises ConfigError for things a restart won't fix."""
    try:
        subs = o.identity.list_region_subscriptions(o.tenancy).data
    except oci.exceptions.ServiceError as e:
        if e.status in (401, 403, 404):
            raise ConfigError(f"Oracle rejected the API key ({e.status} {e.code}). Check user/tenancy "
                              "OCIDs, fingerprint and key_file in ~/.oci/config.")
        raise
    home = next((r.region_name for r in subs if r.is_home_region), None)
    if home and home != o.region:
        raise ConfigError(f"region in ~/.oci/config is {o.region}, but your home region is {home}. "
                          "Always Free instances can only be created in the home region.")

    comp = s["compartment_id"] or o.tenancy
    ads = [a.name for a in o.identity.list_availability_domains(o.tenancy).data]
    if s["ads"]:
        ads = [a for a in ads if any(a.endswith(x) or a == x for x in s["ads"])] or ads

    subnet = pick_subnet(o, s, comp)
    if subnet.availability_domain:  # AD-specific subnet only works in its own AD
        log.warning("Subnet %s only covers %s; other ADs will be skipped. A regional subnet "
                    "lets the script try every AD.", subnet.display_name, subnet.availability_domain)
        ads = [subnet.availability_domain]

    image_id, image_name = pick_image(o, s, comp)

    try:
        with open(s["ssh_key_file"], encoding="utf-8") as f:
            ssh_key = f.read().strip()
    except OSError:
        raise ConfigError(f"SSH public key not found: {s['ssh_key_file']}")
    if not ssh_key.startswith(("ssh-", "ecdsa-")):
        raise ConfigError(f"{s['ssh_key_file']} does not look like a public key (.pub file).")

    boot = max(MIN_BOOT_GB, s["boot_gb"])
    try:
        used = used_storage_gb(o, comp, ads)
        room = FREE_STORAGE_GB - used
        if boot > room:
            if room < MIN_BOOT_GB:
                raise ConfigError(f"Free storage left is {room} GB (you already use {used} GB of "
                                  f"{FREE_STORAGE_GB}); a server needs at least {MIN_BOOT_GB} GB. "
                                  "Delete unused volumes first.")
            log.warning("Lowering boot volume from %s GB to %s GB to stay inside the free %s GB "
                        "(you already use %s GB).", boot, room, FREE_STORAGE_GB, used)
            boot = room
    except oci.exceptions.ServiceError as e:
        log.warning("Could not check storage use (%s); using %s GB boot volume.", e.code, boot)

    plan = {"compartment": comp, "ads": ads, "subnet": subnet.id, "subnet_name": subnet.display_name,
            "image": image_id, "image_name": image_name, "ssh_key": ssh_key, "boot_gb": boot}
    log.info("Home region %s | ADs: %s", o.region, ", ".join(ads))
    log.info("Subnet: %s | Image: %s | Boot volume: %s GB", subnet.display_name, image_name, boot)
    log.info("Sizes to try: %s", ", ".join(f"{a:g} OCPU/{b:g} GB" for a, b in s["shapes"]))
    return plan


# ------------------------------------------------------------------ claiming --

def report_existing(o, s, plan, insts, newly_created):
    i = insts[0]
    ip = public_ip(o, plan["compartment"], i.id)
    cfg = i.shape_config
    size = f"{cfg.ocpus:g} OCPU / {cfg.memory_in_gbs:g} GB" if cfg else "?"
    body = (f"Name: {i.display_name}\nState: {i.lifecycle_state}\nSize: {size}\n"
            f"AD: {i.availability_domain}\nPublic IP: {ip or 'not assigned yet'}\n"
            f"SSH: ssh ubuntu@{ip or '<ip>'}\nInstance OCID: {i.id}")
    log.info("A1 instance %s:\n%s", "CREATED" if newly_created else "already exists", body)
    write_state(s, claimed=True, instance_id=i.id, public_ip=ip, size=size)
    if newly_created:
        send_alert(s, "Oracle free ARM server created", body)


def wait_until_running(o, instance_id, limit=600):
    end = time.time() + limit
    while time.time() < end and not _stop:
        try:
            st = o.compute.get_instance(instance_id).data.lifecycle_state
        except Exception as e:
            log.warning("Status check failed (%s); retrying.", e)
            st = None
        if st == "RUNNING":
            return "RUNNING"
        if st in ("TERMINATING", "TERMINATED"):
            return st
        time.sleep(10)
    return "UNKNOWN"


def try_launch(o, s, plan, ad, ocpus, mem):
    details = oci.core.models.LaunchInstanceDetails(
        availability_domain=ad,
        compartment_id=plan["compartment"],
        display_name=s["display_name"],
        shape=SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=ocpus, memory_in_gbs=mem),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=plan["image"], boot_volume_size_in_gbs=plan["boot_gb"]),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=plan["subnet"], assign_public_ip=True),
        metadata={"ssh_authorized_keys": plan["ssh_key"]},
    )
    return o.compute.launch_instance(details, opc_retry_token=uuid.uuid4().hex,
                                     retry_strategy=NO_RETRY).data


def one_pass(o, s, plan, stats):
    """Try every AD x size once. Returns 'claimed', 'capacity', 'ratelimited' or 'error'."""
    # Never create a second one: check right before trying.
    insts = existing_a1(o, plan["compartment"])
    if insts:
        report_existing(o, s, plan, insts, newly_created=False)
        return "claimed"

    ads = plan["ads"][:]
    random.shuffle(ads)
    result = "capacity"
    for ocpus, mem in s["shapes"]:
        for ad in ads:
            if _stop:
                return result
            stats["attempts"] += 1
            label = f"{ad.split(':')[-1]} {ocpus:g}/{mem:g}GB"
            try:
                inst = try_launch(o, s, plan, ad, ocpus, mem)
                log.info("Launch accepted in %s (%s). Waiting for RUNNING...", label, inst.id)
                state = wait_until_running(o, inst.id)
                if state in ("TERMINATING", "TERMINATED"):
                    log.warning("Oracle accepted the launch but then terminated it (capacity). Continuing.")
                    continue
                insts = existing_a1(o, plan["compartment"]) or [o.compute.get_instance(inst.id).data]
                report_existing(o, s, plan, insts, newly_created=True)
                return "claimed"
            except oci.exceptions.ServiceError as e:
                msg = (e.message or "").strip()
                if e.status == 429 or e.code == "TooManyRequests":
                    log.warning("[%s] rate limited (429). Backing off.", label)
                    return "ratelimited"
                if e.status in (500, 502, 503, 504) or "capacity" in msg.lower():
                    log.info("[%s] %s", label, msg or e.code)
                    stats["last_error"] = msg or e.code
                elif e.code == "LimitExceeded" or "limit" in msg.lower():
                    # Can happen while an old instance is still terminating, or if an
                    # instance exists somewhere this script can't see. Never create a
                    # second one: re-check, then keep retrying instead of giving up.
                    log.warning("[%s] LimitExceeded: %s", label, msg)
                    insts = existing_a1(o, plan["compartment"])
                    if insts:
                        report_existing(o, s, plan, insts, newly_created=True)
                        return "claimed"
                    log.warning("No A1 instance visible in this compartment. If you have one in "
                                "another compartment (or a stopped one), this will keep failing; "
                                "check Compute > Instances. Retrying anyway.")
                    stats["last_error"] = msg or e.code
                    result = "error"
                elif e.status in (401, 403) or e.code in ("NotAuthenticated", "NotAuthorizedOrNotFound"):
                    raise ConfigError(f"Not allowed ({e.status} {e.code}): {msg}. Check the API key, "
                                      "and that compartment/subnet/image OCIDs are right.")
                elif e.status == 400 or e.status == 404:
                    raise ConfigError(f"Oracle rejected the request ({e.status} {e.code}): {msg}")
                else:
                    log.warning("[%s] %s %s: %s", label, e.status, e.code, msg)
                    result = "error"
            except (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout,
                    ConnectionError, TimeoutError, OSError) as e:
                # The request may or may not have reached Oracle: re-check before going on.
                log.warning("[%s] network problem: %s", label, e)
                result = "error"
                try:
                    insts = existing_a1(o, plan["compartment"])
                    if insts:
                        report_existing(o, s, plan, insts, newly_created=True)
                        return "claimed"
                except Exception:
                    pass
                return result
            time.sleep(s["gap"] * random.uniform(0.7, 1.3))
    return result


def run(s, once=False, check=False):
    o = Oci(s)
    plan = prepare(o, s)
    if check:
        insts = existing_a1(o, plan["compartment"])
        log.info("Settings look good. Existing A1 instances: %d", len(insts))
        return 0

    stats = {"attempts": 0, "last_error": ""}
    backoff = 0.0
    passes = 0
    started = time.time()
    while not _stop:
        passes += 1
        try:
            result = one_pass(o, s, plan, stats)
        except ConfigError:
            raise
        except oci.exceptions.ServiceError as e:
            if e.status == 429:
                result = "ratelimited"
            else:
                log.warning("Oracle error while checking: %s %s %s", e.status, e.code, e.message)
                result = "error"
        except Exception as e:  # network blips during the pre-check etc.
            log.warning("Temporary problem: %s", e)
            result = "error"

        if result == "claimed":
            return 0

        write_state(s, claimed=False, attempts=stats["attempts"], passes=passes,
                    last_error=stats["last_error"], last_result=result,
                    running_hours=round((time.time() - started) / 3600, 2))
        if once:
            log.info("Single pass finished (%s).", result)
            return 0

        if result == "ratelimited":
            backoff = min(s["max_backoff"], max(120.0, backoff * 2 or 120.0))
            wait = backoff
        elif result == "error":
            wait = min(s["max_backoff"], max(s["interval"], backoff or s["interval"]) * 1.5)
            backoff = wait
        else:
            backoff = 0.0
            wait = s["interval"]
        wait *= random.uniform(1 - s["jitter"], 1 + s["jitter"])
        if passes % 10 == 0:
            log.info("Still trying: %d attempts in %.1f h. Next pass in %.0f s.",
                     stats["attempts"], (time.time() - started) / 3600, wait)
        sleep_until = time.time() + wait
        while time.time() < sleep_until and not _stop:
            time.sleep(1)
    log.info("Stopped by signal.")
    return 0


def _handle_stop(signum, frame):
    global _stop
    _stop = True


def main():
    ap = argparse.ArgumentParser(description="Claim an Oracle Always Free A1 instance.")
    ap.add_argument("--settings", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                       "settings.ini"))
    ap.add_argument("--once", action="store_true", help="one pass over all ADs, then exit (cron)")
    ap.add_argument("--check", action="store_true", help="validate settings and exit")
    ap.add_argument("--test-alert", action="store_true", help="send a test alert and exit")
    args = ap.parse_args()

    signal.signal(signal.SIGINT, _handle_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_stop)

    try:
        s = load_settings(args.settings)
    except ConfigError as e:
        print(f"CONFIG ERROR: {e}")
        return 2
    setup_logging(s["data_dir"])

    if args.test_alert:
        send_alert(s, "Test alert from oci_a1_claim", "If you can read this, alerts work.")
        return 0

    lock = take_lock(s["data_dir"])
    if lock is None:
        log.info("Another copy is already running; exiting.")
        return 0

    try:
        return run(s, once=args.once, check=args.check)
    except ConfigError as e:
        log.error("CONFIG ERROR: %s", e)
        write_state(s, claimed=False, stopped_reason=str(e))
        if s["error_alerts"].lower() in ("yes", "true", "1"):
            send_alert(s, "Oracle A1 claimer needs a fix", f"It keeps retrying, but this must be fixed first:\n{e}")
        return 2
    except Exception as e:
        log.exception("Unexpected error: %s", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
