"""One-off proof check. Creates nothing.

1. Shows the exact setup every normal run sends to Oracle (shape, size, image,
   subnet, availability domains), using the same code as the normal runs.
2. Asks Oracle's own capacity report whether 2 OCPU / 12 GB (and, for
   comparison only, 1 OCPU / 6 GB) is free right now, per availability domain and
   fault domain. This is a read-only Oracle API call.
3. Sends two launch requests with a deliberately wrong value (a shape that
   doesn't exist, an image id that doesn't exist). Oracle must refuse both with a
   400 or 404, which shows that a real settings problem would come back as a
   different error, not as "out of capacity". Neither request can create anything.
"""
import os
import sys
import time
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import oci  # noqa: E402
import oci_a1_claim as m  # noqa: E402

out = []


def say(line=""):
    print(line)
    out.append(line)


def raw(e):
    return (f"HTTP {e.status} {e.code}: {(e.message or '-').strip()} "
            f"(opc-request-id: {getattr(e, 'request_id', None) or '-'})")


def bad_launch(o, plan, ad, shape, image):
    details = oci.core.models.LaunchInstanceDetails(
        availability_domain=ad, compartment_id=plan["compartment"], display_name="proof-check-never-created",
        shape=shape,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=2, memory_in_gbs=12),
        source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=image, boot_volume_size_in_gbs=50),
        create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=plan["subnet"], assign_public_ip=True),
        metadata={"ssh_authorized_keys": plan["ssh_key"]})
    try:
        inst = o.compute.launch_instance(details, opc_retry_token=uuid.uuid4().hex,
                                         retry_strategy=m.NO_RETRY).data
    except oci.exceptions.ServiceError as e:
        return raw(e)
    # Should be impossible. If it ever happens, remove it at once.
    o.compute.terminate_instance(inst.id, preserve_boot_volume=False)
    return "UNEXPECTED: Oracle accepted it, so it was terminated straight away."


def main():
    s = m.load_settings(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "settings.ini"))
    m.setup_logging(s["data_dir"])
    o = m.Oci(s)
    plan = m.prepare(o, s, check=True)
    who = s.get("label") or "Account"
    say(f"## {who}: proof check (nothing was created)")
    say()
    say("### 1. What every normal run sends to Oracle")
    say(f"- Shape: {m.SHAPE}, sizes: " + ", ".join(f"{a:g} OCPU / {b:g} GB" for a, b in s["shapes"]))
    say(f"- Image: {plan['image_name']} (found by Oracle's image list just now)")
    say(f"- Subnet: {plan['subnet_name']} (found in your account just now)")
    say(f"- Availability domains in your home region: {len(plan['ads'])} "
        f"({', '.join(m.ad_short(a) for a in plan['ads'])}); every try uses all of them")
    say(f"- Boot disk: {plan['boot_gb']} GB; A1 servers you already have: "
        f"{len(m.existing_a1(o, plan['compartment']))}")
    say()
    say("### 2. Oracle's own capacity report (read-only)")
    sizes = [(2, 12, "your size")] + [(1, 6, "for comparison only")]
    for ad in plan["ads"]:
        fds = [f.name for f in o.identity.list_fault_domains(o.tenancy, ad).data]
        for ocpus, mem, note in sizes:
            shapes = [oci.core.models.CreateCapacityReportShapeAvailabilityDetails(
                instance_shape=m.SHAPE, fault_domain=fd,
                instance_shape_config=oci.core.models.CapacityReportInstanceShapeConfig(
                    ocpus=ocpus, memory_in_gbs=mem)) for fd in fds]
            try:
                rep = o.compute.create_compute_capacity_report(
                    oci.core.models.CreateComputeCapacityReportDetails(
                        compartment_id=o.tenancy, availability_domain=ad, shape_availabilities=shapes)).data
                for a in rep.shape_availabilities:
                    say(f"- {m.ad_short(ad)} {a.fault_domain}, {ocpus} OCPU / {mem} GB ({note}): "
                        f"**{a.availability_status}**, available count {a.available_count}")
            except oci.exceptions.ServiceError as e:
                say(f"- {m.ad_short(ad)} {ocpus} OCPU / {mem} GB: report not available: {raw(e)}")
    say()
    say("### 3. Deliberately wrong requests (Oracle must refuse them)")
    ad = plan["ads"][0]
    say(f"- Shape that doesn't exist (VM.Standard.A1.DoesNotExist): "
        f"{bad_launch(o, plan, ad, 'VM.Standard.A1.DoesNotExist', plan['image'])}")
    fake_image = "ocid1.image.oc1..aaaaaaaa" + "doesnotexist" * 4
    time.sleep(60)  # Oracle limits launch requests per tenant; space them out
    say(f"- Image id that doesn't exist: {bad_launch(o, plan, ad, m.SHAPE, fake_image)}")
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
