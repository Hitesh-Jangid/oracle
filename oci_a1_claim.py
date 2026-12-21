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
  * It retries every ~90 s with a little jitter, waits longer after each rate limit (429),
    survives network errors, and re-checks before every attempt so it never
    creates two instances.

Exit codes (used by systemd to decide whether to restart):
  0  an A1 instance exists (created now or found), or --once finished a pass
  2  configuration / permission problem that a restart will not fix
  1  anything else unexpected (systemd restarts it)

Run:  python3 oci_a1_claim.py --settings settings.ini
      python3 oci_a1_claim.py --settings settings.ini --check   (validate only)
      python3 oci_a1_claim.py --settings settings.ini --once    (one pass, for cron)
      python3 oci_a1_claim.py --once --duration-minutes 3        (passes for 3 min, for GitHub)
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
IN_GHA = os.environ.get("GITHUB_ACTIONS") == "true"


def gha_mask(*values):
    """On GitHub Actions, hide these values in the (public) run logs."""
    if IN_GHA:
        for v in values:
            if v:
                print(f"::add-mask::{v}", flush=True)


def gha_note(level, msg):
    """Show a message on the GitHub run page (level: notice, warning, error)."""
    if IN_GHA:
        print(f"::{level}::{msg}", flush=True)


def ad_short(ad):
    return ad.split(":")[-1]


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
        "auto_network": get("oci", "auto_network", "yes"),
        "image_id": get("oci", "image_id"),
        "image_os": get("oci", "image_os", "Canonical Ubuntu"),
        "image_os_version": get("oci", "image_os_version", "24.04"),
        "ssh_key_file": os.path.expanduser(get("oci", "ssh_public_key_file", "~/.ssh/id_ed25519.pub")),
        "display_name": get("instance", "display_name", "free-arm"),
        "label": get("general", "label"),
        "shapes": shapes,
        "boot_gb": int(get("instance", "boot_volume_gb", "50") or 50),
        "ads": [a.strip() for a in get("instance", "availability_domains").split(",") if a.strip()],
        "interval": float(get("retry", "interval_seconds", "90") or 90),
        "min_gap": float(get("retry", "min_gap_seconds", "") or -1),
        "running_wait": float(get("retry", "running_wait_seconds", "240") or 240),
        "config_retry": float(get("retry", "settings_error_retry_seconds", "1800") or 1800),
        "jitter": float(get("retry", "jitter", "0.25") or 0.25),
        "gap": float(get("retry", "seconds_between_attempts", "5") or 5),
        "max_backoff": float(get("retry", "max_backoff_seconds", "900") or 900),
        "ratelimit_wait": float(get("retry", "rate_limit_wait_seconds", "480") or 480),
        "rl_steps": [float(x) for x in (get("retry", "rate_limit_steps", "") or "90,120,180,240,300")
                     .replace(" ", "").split(",") if x],
        "key_bucket": get("general", "key_bucket", "a1-claim-keys"),
        "ssh_private_key_file": os.path.expanduser(os.environ.get("A1_SSH_PRIVATE_KEY_FILE", "")),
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
        self.objects = oci.object_storage.ObjectStorageClient(self.cfg, timeout=timeout)
        self.tenancy = self.cfg["tenancy"]
        self.region = self.cfg["region"]
        gha_mask(self.cfg.get("user"), self.cfg.get("tenancy"), self.cfg.get("fingerprint"))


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


NET_VCN = "a1-claim-vcn"
NET_IGW = "a1-claim-internet"
NET_SUBNET = "a1-claim-public"


def wait_available(get_fn, ocid, what, timeout=180):
    """Poll until an Oracle network object is AVAILABLE."""
    end = time.time() + timeout
    while True:
        obj = get_fn(ocid).data
        if obj.lifecycle_state == "AVAILABLE":
            return obj
        if time.time() > end:
            raise ConfigError(f"Oracle took too long to make the {what}. It will try again next run.")
        time.sleep(3)


def create_network(o, comp):
    """Make (or finish making) a small public network inside the free limits.

    Idempotent: everything is found by name first, so re-running never makes a
    second VCN, gateway or subnet."""
    net = o.network
    try:
        vcns = [v for v in all_pages(net.list_vcns, comp, display_name=NET_VCN)
                if v.lifecycle_state in ("AVAILABLE", "PROVISIONING")]
        if vcns:
            vcn = wait_available(net.get_vcn, vcns[0].id, "network")
            log.info("Reusing the network %s made earlier.", NET_VCN)
        else:
            log.info("No public network found. Creating %s (free) ...", NET_VCN)
            vcn = net.create_vcn(oci.core.models.CreateVcnDetails(
                compartment_id=comp, cidr_blocks=["10.0.0.0/16"],
                display_name=NET_VCN, dns_label="a1claim")).data
            vcn = wait_available(net.get_vcn, vcn.id, "network")

        igws = [g for g in all_pages(net.list_internet_gateways, comp, vcn_id=vcn.id)
                if g.lifecycle_state in ("AVAILABLE", "PROVISIONING")]
        if igws:
            igw = igws[0]
        else:
            igw = net.create_internet_gateway(oci.core.models.CreateInternetGatewayDetails(
                compartment_id=comp, vcn_id=vcn.id, is_enabled=True, display_name=NET_IGW)).data
        igw = wait_available(net.get_internet_gateway, igw.id, "internet gateway")

        rt = net.get_route_table(vcn.default_route_table_id).data
        rules = list(rt.route_rules or [])
        if not any(r.destination == "0.0.0.0/0" for r in rules):
            rules.append(oci.core.models.RouteRule(destination="0.0.0.0/0",
                                                   destination_type="CIDR_BLOCK",
                                                   network_entity_id=igw.id))
            net.update_route_table(rt.id, oci.core.models.UpdateRouteTableDetails(route_rules=rules))

        subs = [x for x in all_pages(net.list_subnets, comp, vcn_id=vcn.id)
                if x.lifecycle_state in ("AVAILABLE", "PROVISIONING") and not x.prohibit_public_ip_on_vnic]
        if subs:
            sn = subs[0]
        else:
            # The VCN's default security list already allows SSH (port 22) in and all traffic out.
            sn = net.create_subnet(oci.core.models.CreateSubnetDetails(
                compartment_id=comp, vcn_id=vcn.id, cidr_block="10.0.0.0/24",
                display_name=NET_SUBNET, dns_label="public", prohibit_public_ip_on_vnic=False,
                route_table_id=vcn.default_route_table_id,
                security_list_ids=[vcn.default_security_list_id])).data
        sn = wait_available(net.get_subnet, sn.id, "public subnet")
    except oci.exceptions.ServiceError as e:
        if e.status in (401, 403, 404) or e.code == "LimitExceeded" or (e.status == 400 and e.code != "TooManyRequests"):
            raise ConfigError(f"Could not create a public network automatically ({e.status} {e.code}: "
                              f"{e.message}). In the Oracle console open Networking > Virtual cloud networks > "
                              "Start VCN Wizard > 'Create VCN with Internet Connectivity', then it carries on.")
        raise
    log.info("Public network ready: %s.", NET_SUBNET)
    return sn


def pick_subnet(o, s, comp, create=True):
    if s["subnet_id"]:
        sn = o.network.get_subnet(s["subnet_id"]).data
    else:
        subs = [x for x in all_pages(o.network.list_subnets, comp)
                if x.lifecycle_state == "AVAILABLE" and not x.prohibit_public_ip_on_vnic]
        if not subs:
            if s["auto_network"].lower() not in ("yes", "true", "1"):
                raise ConfigError("No public subnet found in the compartment. In the Oracle console open "
                                  "Networking > Virtual cloud networks > Start VCN Wizard > "
                                  "'Create VCN with Internet Connectivity', then run again.")
            if not create:
                log.info("No public network yet. A normal run creates one automatically.")
                return None
            return create_network(o, comp)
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

def prepare(o, s, check=False):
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

    subnet = pick_subnet(o, s, comp, create=not check)
    if subnet and subnet.availability_domain:  # AD-specific subnet only works in its own AD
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

    sn_id = subnet.id if subnet else None
    sn_name = subnet.display_name if subnet else "(created on the first normal run)"
    plan = {"compartment": comp, "ads": ads, "subnet": sn_id, "subnet_name": sn_name,
            "image": image_id, "image_name": image_name, "ssh_key": ssh_key, "boot_gb": boot}
    gha_mask(comp, sn_id, *{a.split(":")[0] for a in ads if ":" in a})
    log.info("Home region %s | ADs: %s", o.region, ", ".join(ad_short(a) for a in ads))
    log.info("Subnet: %s | Image: %s | Boot volume: %s GB", sn_name, image_name, boot)
    log.info("Sizes to try: %s", ", ".join(f"{a:g} OCPU/{b:g} GB" for a, b in s["shapes"]))
    return plan


def save_locked_ssh_key(o, s, inst):
    """Lock the SSH key this run made with the Oracle API key, keep a copy next to
    the logs (the workflow uploads it as a run artifact) and in a private bucket
    in the user's own Oracle account (Always Free Object Storage), so it doesn't
    expire. Returns where it was saved, in words."""
    src = s["ssh_private_key_file"]
    if not src or not os.path.exists(src):
        return "nowhere (no key file found)"
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import key_box
        out = os.path.join(s["data_dir"], "oracle-ssh-key.locked")
        key_box.lock(src, o.cfg["key_file"], out)
    except Exception as e:
        log.warning("Could not lock the SSH key: %s", e)
        return "nowhere (locking failed; see the log)"
    places = ["in this run's Artifacts"]
    name = f"{(inst.display_name or 'free-arm')}-{time.strftime('%Y%m%d-%H%M', time.gmtime())}-ssh-key.locked"
    try:
        ns = o.objects.get_namespace().data
        try:
            o.objects.create_bucket(ns, oci.object_storage.models.CreateBucketDetails(
                name=s["key_bucket"], compartment_id=o.tenancy, public_access_type="NoPublicAccess"))
        except oci.exceptions.ServiceError as e:
            if e.status != 409:  # 409 = bucket already exists
                raise
        with open(out, "rb") as f:
            o.objects.put_object(ns, s["key_bucket"], name, f.read())
        places.append(f"in your Oracle account (Storage > Buckets > {s['key_bucket']} > {name})")
        log.info("Locked SSH key saved in bucket %s as %s.", s["key_bucket"], name)
    except Exception as e:
        log.warning("Could not save the locked SSH key in Oracle Object Storage: %s", e)
    return " and ".join(places)


# ------------------------------------------------------------------ claiming --

_KEY_SAVED_WHERE = ""


def report_existing(o, s, plan, insts, newly_created):
    """Report a server that exists. Returns True only when Oracle shows it past
    PROVISIONING (running, starting or stopped), so the goal is really met; False
    while Oracle is still setting it up (it can still be terminated for lack of
    capacity, so the workflow stays on); None if it is gone after all."""
    global _KEY_SAVED_WHERE
    i = insts[0]
    try:
        i = o.compute.get_instance(i.id).data  # fresh state, not the list's copy
    except Exception as e:
        log.warning("Could not re-read the server's state (%s); using the listed one.", e)
    if i.lifecycle_state not in ALIVE_STATES:
        log.warning("The server is now %s, so the goal isn't met. Trying again.", i.lifecycle_state)
        return None
    confirmed = i.lifecycle_state != "PROVISIONING"
    ip = public_ip(o, plan["compartment"], i.id)
    for _ in range(6 if newly_created and not ip else 0):  # the IP can lag RUNNING a little
        time.sleep(10)
        ip = public_ip(o, plan["compartment"], i.id)
    gha_mask(ip, i.id)
    cfg = i.shape_config
    size = f"{cfg.ocpus:g} OCPU / {cfg.memory_in_gbs:g} GB" if cfg else "?"
    body = (f"Name: {i.display_name}\nState: {i.lifecycle_state}\nSize: {size}\n"
            f"AD: {ad_short(i.availability_domain)}\nPublic IP: {ip or 'not assigned yet'}\n"
            f"SSH: ssh ubuntu@{ip or '<ip>'}\nInstance OCID: {i.id}")
    if newly_created and os.environ.get("MADE_SSH_KEY") == "yes":
        where = _KEY_SAVED_WHERE or save_locked_ssh_key(o, s, i)
        _KEY_SAVED_WHERE = where
        body += ("\nSSH key: made for you and saved locked " + where +
                 ". Unlock it with your Oracle API key (see the README).")
    log.info("A1 instance %s:\n%s", "CREATED" if newly_created else "already exists", body)
    write_state(s, claimed=confirmed, created_now=bool(newly_created), instance_id=i.id,
                public_ip=ip, size=size, lifecycle=i.lifecycle_state)
    if not confirmed:
        log.info("The server is still being set up by Oracle. This workflow stays on, and the next "
                 "run checks again. It never launches a second one while this one exists.")
        gha_note("notice", f"Server is being set up ({size}). The next run confirms it is running.")
        return False
    gha_note("notice", f"Server {'created' if newly_created else 'already exists'}: {size}, "
                       f"state {i.lifecycle_state}. IP is in your alert and in the Oracle console.")
    # Alert once per server, even when an earlier run launched it.
    if load_counters(s).get("alerted_instance") != i.id:
        send_alert(s, "Oracle free ARM server created", body)
        save_counters(s, new_stats(), alerted_instance=i.id)
    return True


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


def rl_wait(s, streak):
    """Wait after the given number of "too many requests" answers in a row."""
    steps = s.get("rl_steps") or [s["ratelimit_wait"]]
    return steps[min(max(streak, 1), len(steps)) - 1]


def _goal(confirmed):
    """Map report_existing's answer to a pass result."""
    return {True: "claimed", False: "provisioning", None: "capacity"}[confirmed]


def one_pass(o, s, plan, stats):
    """Try every AD x size once. Returns 'claimed', 'capacity', 'ratelimited' or 'error'."""
    # Never create a second one: check right before trying.
    insts = existing_a1(o, plan["compartment"])
    if insts:
        r = report_existing(o, s, plan, insts, newly_created=False)
        if r is not None:
            return _goal(r)

    ads = plan["ads"][:]
    random.shuffle(ads)
    result = "capacity"
    for ocpus, mem in s["shapes"]:
        for ad in ads:
            if _stop:
                return result
            stats["attempts"] += 1
            stats["ads"].add(ad_short(ad))
            label = f"{ad_short(ad)} {ocpus:g}/{mem:g}GB"
            try:
                inst = try_launch(o, s, plan, ad, ocpus, mem)
                log.info("Launch accepted in %s (%s). Waiting for RUNNING...", label, inst.id)
                write_state(s, claimed=False, launched=inst.id, created_now=True)
                if os.environ.get("MADE_SSH_KEY") == "yes":
                    # Save the new SSH key right away, before waiting, so it's kept even
                    # if this run is cut short while Oracle sets the server up.
                    global _KEY_SAVED_WHERE
                    _KEY_SAVED_WHERE = save_locked_ssh_key(o, s, inst)
                state = wait_until_running(o, inst.id, limit=s["running_wait"])
                if state in ("TERMINATING", "TERMINATED"):
                    log.warning("Oracle accepted the launch but then terminated it (capacity). Continuing.")
                    continue
                r = report_existing(o, s, plan, [o.compute.get_instance(inst.id).data], newly_created=True)
                if r is None:
                    continue
                return _goal(r)
            except oci.exceptions.ServiceError as e:
                msg = (e.message or "").strip()
                # Oracle's own answer, word for word, with its request id (safe to share,
                # and what Oracle support asks for). No OCIDs or keys are in it.
                log.info("[%s] Oracle answered HTTP %s %s: %s (opc-request-id: %s)",
                         label, e.status, e.code, msg or "-", getattr(e, "request_id", None) or "-")
                if e.status == 429 or e.code == "TooManyRequests":
                    log.warning("[%s] rate limited (429). Backing off.", label)
                    stats["rate_limited"] += 1
                    stats["last_error"] = "TooManyRequests (rate limited)"
                    return "ratelimited"
                if e.status in (500, 502, 503, 504) or "capacity" in msg.lower():
                    stats["capacity" if "capacity" in msg.lower() else "other"] += 1
                    stats["last_error"] = f"HTTP {e.status} {e.code}: {msg or '-'}"
                elif e.code == "LimitExceeded" or "limit" in msg.lower():
                    # Can happen while an old instance is still terminating, or if an
                    # instance exists somewhere this script can't see. Never create a
                    # second one: re-check, then keep retrying instead of giving up.
                    log.warning("[%s] LimitExceeded: %s", label, msg)
                    insts = existing_a1(o, plan["compartment"])
                    if insts:
                        r = report_existing(o, s, plan, insts, newly_created=True)
                        if r is not None:
                            return _goal(r)
                    log.warning("No A1 instance visible in this compartment. If you have one in "
                                "another compartment (or a stopped one), this will keep failing; "
                                "check Compute > Instances. Retrying anyway.")
                    stats["last_error"] = msg or e.code
                    stats["other"] += 1
                    result = "error"
                elif e.status in (401, 403) or e.code in ("NotAuthenticated", "NotAuthorizedOrNotFound"):
                    raise ConfigError(f"Not allowed ({e.status} {e.code}): {msg}. Check the API key, "
                                      "and that compartment/subnet/image OCIDs are right.")
                elif e.status == 400 or e.status == 404:
                    raise ConfigError(f"Oracle rejected the request ({e.status} {e.code}): {msg}")
                else:
                    log.warning("[%s] %s %s: %s", label, e.status, e.code, msg)
                    stats["other"] += 1
                    stats["last_error"] = f"{e.status} {e.code}: {msg}"
                    result = "error"
            except (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout,
                    ConnectionError, TimeoutError, OSError) as e:
                # The request may or may not have reached Oracle: re-check before going on.
                log.warning("[%s] network problem: %s", label, e)
                stats["network"] += 1
                stats["last_error"] = f"network: {type(e).__name__}"
                result = "error"
                try:
                    insts = existing_a1(o, plan["compartment"])
                    if insts:
                        r = report_existing(o, s, plan, insts, newly_created=True)
                        if r is not None:
                            return _goal(r)
                except Exception:
                    pass
                return result
            time.sleep(s["gap"] * random.uniform(0.7, 1.3))
    return result


def load_counters(s):
    try:
        with open(os.path.join(s["data_dir"], "counters.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_counters(s, stats, **extra):
    """Running totals across runs. Holds counts and times only, nothing private."""
    c = load_counters(s)
    c.pop("cooldown_until", None)
    c.update(extra)
    now = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    c.setdefault("first_attempt", now)
    c["last_run"] = now
    for k in ("attempts", "capacity", "rate_limited", "network", "other"):
        c["total_" + k] = c.get("total_" + k, 0) + stats[k]
    if stats["last_error"]:
        c["last_error"] = stats["last_error"]
    if stats["attempts"]:
        c["last_ask_ts"] = time.time()
    try:  # write to a temp file, then swap, so a crash never leaves a half-written file
        path = os.path.join(s["data_dir"], "counters.json")
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(c, f, indent=2)
        os.replace(path + ".tmp", path)
    except OSError as e:
        log.warning("Could not save counters: %s", e)
    return c


def write_summary(s, outcome, stats=None, totals=None, plan_region="", fix=""):
    """A short status table on the GitHub run page, so you can see it working."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    who = s.get("label") or "Oracle A1"
    lines = [f"## {who}: " + {"trying": "still trying (normal)", "claimed": "server ready",
                                "needs_fix": "needs a fix", "checked": "settings OK",
                                "provisioning": "server being set up"}[outcome], "",
             "**Goal:** one Always Free server, 2 OCPU / 12 GB, Ubuntu 24.04 ARM. "
             + ("Met." if outcome == "claimed" else "Not met yet, so it keeps going."), ""]
    if outcome == "provisioning":
        lines += ["Oracle accepted the request and is setting the server up. The next run checks "
                  "that it is running before this workflow switches itself off."]
    if outcome == "checked":
        lines += ["The API key, home region, public subnet and Ubuntu 24.04 ARM image were all found. "
                  "Nothing was created. Run the workflow again without the tick to start trying."]
    if outcome == "needs_fix":
        lines += [f"**What to fix:** {fix}", "",
                  "It tries again on the next scheduled run (every 5 minutes)."]
    elif outcome == "claimed":
        lines += ["The free 2 OCPU / 12 GB server exists. Its public IP is in your alert and in "
                  "the Oracle console (Compute > Instances). This workflow now switches itself off."]
    if stats is not None:
        t = totals or {}
        lines += ["", "| | This run | Since first run |", "|---|---|---|",
                  f"| Region | {plan_region or '?'} | |",
                  f"| Availability domains tried | {', '.join(sorted(stats['ads'])) or '-'} | |",
                  f"| Launch attempts | {stats['attempts']} | {t.get('total_attempts', '-')} |",
                  f"| Out of host capacity | {stats['capacity']} | {t.get('total_capacity', '-')} |",
                  f"| Rate limited (429) | {stats['rate_limited']} | {t.get('total_rate_limited', '-')} |",
                  f"| Network problems | {stats['network']} | {t.get('total_network', '-')} |",
                  f"| Other errors | {stats['other']} | {t.get('total_other', '-')} |",
                  f"| Last Oracle message | {stats['last_error'] or '-'} | |",
                  f"| Counting since | | {t.get('first_attempt', '-')} |"]
        if outcome == "trying":
            lines += ["", "Next try: the next scheduled run, about 5 minutes from now."]
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError:
        pass


def new_stats():
    return {"attempts": 0, "capacity": 0, "rate_limited": 0, "network": 0, "other": 0,
            "last_error": "", "ads": set()}


def run(s, once=False, check=False, duration_min=0.0):
    o = Oci(s)
    if once and not check:
        until = load_counters(s).get("cooldown_until", 0)
        if time.time() < until:
            mins = (until - time.time()) / 60
            log.info("Oracle asked to slow down on an earlier run. Waiting about %.0f more minutes "
                     "before asking again, so the account isn't blocked.", mins)
            gha_note("notice", f"Pausing about {mins:.0f} min after a rate limit, then trying again.")
            write_summary(s, "trying", new_stats(), load_counters(s), o.region)
            return 0
        c = load_counters(s)
        streak = int(c.get("config_error_streak", 0) or 0)
        since = time.time() - float(c.get("last_config_error_ts", 0) or 0)
        if streak >= 3 and 0 <= since < s["config_retry"]:
            mins = (s["config_retry"] - since) / 60
            log.error("The same settings problem came up %d runs in a row. Checking again in about "
                      "%.0f minutes instead of every few minutes, so Oracle isn't asked needlessly. "
                      "Last problem: %s", streak, mins, c.get("last_config_error", "-"))
            write_summary(s, "needs_fix", fix=c.get("last_config_error", "see the log of an earlier run"))
            if duration_min > 0:
                # A looping run waits out the rest of that time here, so runs don't spin.
                end = time.time() + min(s["config_retry"] - since, duration_min * 60)
                while time.time() < end and not _stop:
                    time.sleep(1)
            return 2
        # Two runs can start close together (a late timed run plus a self-started one).
        # Keep the gap between asks to at least ~60% of the normal wait, so the pacing holds.
        c = load_counters(s)
        gap = time.time() - float(c.get("last_ask_ts", 0) or 0)
        streak0 = int(c.get("rl_streak", 0) or 0)
        min_gap = s["min_gap"] if s.get("min_gap", -1) >= 0 else s["interval"] * 0.6
        need = rl_wait(s, streak0) if streak0 > 0 else min_gap
        if 0 <= gap < need:
            if duration_min > 0:
                log.info("The last ask was %.0f seconds ago, so this run waits %.0f seconds before "
                         "its first try to keep the pace.", gap, need - gap)
                end = time.time() + (need - gap)
                while time.time() < end and not _stop:
                    time.sleep(1)
            else:
                log.info("The last ask was only %.0f seconds ago, so this run skips asking to keep the "
                         "normal pace. The next run will ask.", gap)
                write_summary(s, "trying", new_stats(), load_counters(s), o.region)
                return 0
    plan = prepare(o, s, check=check)
    if check:
        insts = existing_a1(o, plan["compartment"])
        log.info("Settings look good. Existing A1 instances: %d", len(insts))
        gha_note("notice", f"Preflight OK in {o.region}: key, region, subnet and Ubuntu image found.")
        write_summary(s, "checked")
        return 0

    stats = new_stats()
    backoff = 0.0
    rl_streak = int(load_counters(s).get("rl_streak", 0) or 0)
    passes = 0
    started = time.time()
    budget = duration_min * 60
    result = "capacity"
    while not _stop:
        passes += 1
        try:
            result = one_pass(o, s, plan, stats)
        except ConfigError:
            raise
        except oci.exceptions.ServiceError as e:
            if e.status == 429:
                stats["rate_limited"] += 1
                result = "ratelimited"
            else:
                log.warning("Oracle error while checking: %s %s %s", e.status, e.code, e.message)
                stats["other"] += 1
                stats["last_error"] = f"{e.status} {e.code}"
                result = "error"
        except Exception as e:  # network blips during the pre-check etc.
            log.warning("Temporary problem: %s", e)
            stats["network"] += 1
            stats["last_error"] = f"network: {type(e).__name__}"
            result = "error"

        if result not in ("ratelimited", "error"):
            rl_streak = 0   # a normal answer from Oracle ends a "too many requests" streak
        if result == "claimed":
            totals = save_counters(s, stats, config_error_streak=0, rl_streak=0)
            write_summary(s, "claimed", stats, totals, o.region)
            return 0
        if result == "provisioning" and once:
            totals = save_counters(s, stats, config_error_streak=0, rl_streak=0)
            write_summary(s, "provisioning", stats, totals, o.region)
            return 0

        write_state(s, claimed=False, attempts=stats["attempts"], passes=passes,
                    last_error=stats["last_error"], last_result=result,
                    running_hours=round((time.time() - started) / 3600, 2))

        if result == "ratelimited":
            # Each "too many requests" in a row waits a step longer (90, 120, 180, 240,
            # then 300 s at most); the first normal answer goes straight back to the normal pace.
            rl_streak += 1
            wait = rl_wait(s, rl_streak)
            log.info("Too many requests %d time(s) in a row. Next try in about %.0f s.",
                     rl_streak, wait)
        elif result == "error":
            wait = min(s["max_backoff"], max(s["interval"], backoff or s["interval"]) * 1.5)
            backoff = wait
        else:
            backoff = 0.0
            rl_streak = 0
            wait = s["interval"]
        wait *= random.uniform(1 - s["jitter"], 1 + s["jitter"])

        if once:
            elapsed = time.time() - started
            # One pass only, or the time budget is used up, or Oracle asked us to slow
            # down: end this run and let the next scheduled run carry on.
            if budget <= 0 or elapsed + wait > budget:
                totals = save_counters(s, stats, config_error_streak=0, rl_streak=rl_streak)
                log.info("Run finished (%s): %d attempts this run, %s in total.", result,
                         stats["attempts"], totals.get("total_attempts"))
                write_summary(s, "trying", stats, totals, o.region)
                if os.environ.get("A1_HEARTBEAT", "").lower() in ("yes", "true", "1"):
                    send_alert(s, "Still trying (daily update)",
                               f"Attempts since {totals.get('first_attempt')}: "
                               f"{totals.get('total_attempts')}\n"
                               f"Last Oracle message: {totals.get('last_error', '-')}\n"
                               "This is normal. You get another alert the moment it succeeds.")
                return 0

        if passes % 10 == 0:
            log.info("Still trying: %d attempts in %.1f h. Next pass in %.0f s.",
                     stats["attempts"], (time.time() - started) / 3600, wait)
        sleep_until = time.time() + wait
        while time.time() < sleep_until and not _stop:
            time.sleep(1)
    log.info("Stopped by signal.")
    if once:
        save_counters(s, stats, rl_streak=rl_streak)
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
    ap.add_argument("--duration-minutes", type=float, default=0.0,
                    help="with --once: keep making passes for this many minutes")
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
        return run(s, once=args.once, check=args.check, duration_min=args.duration_minutes)
    except ConfigError as e:
        log.error("CONFIG ERROR: %s", e)
        gha_note("error", f"Needs a fix: {e}")
        write_summary(s, "needs_fix", fix=str(e))
        write_state(s, claimed=False, stopped_reason=str(e))
        streak = 0
        if not args.check:
            c = load_counters(s)
            streak = int(c.get("config_error_streak", 0) or 0) + 1
            extra = {}
            # Alert at most about once an hour, however often runs start.
            due = time.time() - float(c.get("last_fix_alert_ts", 0) or 0) > 3000
            if due and s["error_alerts"].lower() in ("yes", "true", "1"):
                send_alert(s, "Oracle A1 claimer needs a fix",
                           f"It keeps retrying, but this must be fixed first:\n{e}")
                extra["last_fix_alert_ts"] = time.time()
            save_counters(s, new_stats(), config_error_streak=streak,
                          last_config_error_ts=time.time(), last_config_error=str(e)[:300], **extra)
        elif s["error_alerts"].lower() in ("yes", "true", "1"):
            send_alert(s, "Oracle A1 claimer needs a fix", f"It keeps retrying, but this must be fixed first:\n{e}")
        if args.once and args.duration_minutes > 0 and not args.check:
            # A looping run waits a while before ending, so failing runs don't spin.
            hold = min(args.duration_minutes * 60, 300 if streak < 3 else s["config_retry"])
            log.info("Waiting %.0f minutes before the next check.", hold / 60)
            end = time.time() + hold
            while time.time() < end and not _stop:
                time.sleep(1)
        return 2
    except oci.exceptions.ServiceError as e:
        if e.status == 429 or e.status >= 500:
            log.warning("Oracle is busy (%s %s). Trying again next run.", e.status, e.code)
            write_summary(s, "trying")
            return 0
        log.exception("Unexpected Oracle error: %s", e)
        return 1
    except (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout,
            ConnectionError, TimeoutError) as e:
        log.warning("Network problem talking to Oracle (%s). Trying again next run.", type(e).__name__)
        write_summary(s, "trying")
        return 0
    except Exception as e:
        log.exception("Unexpected error: %s", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
