import os
import time

import pytest

from virtwho import HYPERVISOR, REGISTER, RHEL_COMPOSE, FailException, logger
from virtwho.base import hostname_get
from virtwho.configure import (
    RHSMConf,
    VirtwhoGlobalConfig,
    VirtwhoSysConfig,
    get_hypervisor_handler,
    get_register_handler,
    hypervisor_create,
    virtwho_ssh_connect,
)
from virtwho.register import RHSM, Satellite, SubscriptionManager
from virtwho.runner import VirtwhoRunner
from virtwho.settings import config
from virtwho.ssh import SSHConnect

hypervisor_handler = get_hypervisor_handler(HYPERVISOR)
register_handler = get_register_handler(REGISTER)


def wait_for_consumer(rhsm, hostname, retries=5, delay=3):
    """Poll stage until the consumer appears (eventual consistency)."""
    for _ in range(retries):
        detail = rhsm.consumers(hostname)
        if detail:
            return detail
        time.sleep(delay)
    return None


def candlepin_destination_absent():
    """Why the containerized Candlepin destination is unusable, or None.

    The destination tier is recorded in [job] destination by
    generate-virtwho-ini.sh (container is the default there). When
    that tier is selected but prepare-candlepin.sh could not deploy
    the pod (no podman, unreachable registry, bootc container-build
    prepare context), the marker file it writes on success is
    missing: the destination-coupled tests must then SKIP LOUDLY
    instead of failing confusingly against an absent server (or, far
    worse, passing vacuously). A missing [job] destination option
    (a hand-written local ini) means the old contract: no skip.
    """
    if REGISTER != "rhsm":
        return None
    if getattr(config.job, "destination", "") != "container":
        return None
    marker = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        ".virtwho-candlepin-ready",
    )
    if os.path.exists(marker):
        return None
    return (
        "the containerized Candlepin destination was not deployed "
        "(prepare-candlepin.sh skipped or failed -- see the prepare "
        "phase logs; no podman, an unreachable registry or a bootc "
        "container-build prepare context are the usual causes)"
    )


def candlepin_guest_unreachable(sm):
    """Why the containerized destination cannot be used FROM THE GUEST
    context, or None when it can (or the question does not apply).

    prepare-candlepin.sh configures ONLY the pod host (the TF guest):
    the destination name resolves there via /etc/hosts and the pod CA
    is trusted there. A remote guest registering against the same
    serverurl (the sm_guest flow) has neither -- and a kubevirt
    cluster guest may have no direct egress route to the pod host at
    all. Until trust is distributed to routable guests (a documented
    follow-up), the guest-coupled tests SKIP with this reason instead
    of failing on an unresolvable serverurl.

    The probe is TWO-STAGE: first WITHOUT -k (the exact TLS shape
    subscription-manager uses -- the register's connection must
    verify, not just route); when that fails, a bounded -k retry
    distinguishes the two failure classes so the skip reason names
    the actual limitation: "reachable but its CA is
    not trusted on the guest" vs "not reachable from the guest at
    all" (routing/egress).
    """
    if REGISTER != "rhsm":
        return None
    if getattr(config.job, "destination", "") != "container":
        return None
    # The probe runs ON the guest over the fixture's own SSH channel,
    # against the exact serverurl subscription-manager would use.
    from virtwho.destination import (
        PROBE_TRUSTED,
        PROBE_UNTRUSTED_CA,
        guest_probe_command,
        probe_outcome,
        probe_reachable,
        status_url,
    )

    def _run(command):
        try:
            return sm.ssh.runcmd(
                command, if_stdout=True, timeout=30)
        except (OSError, FailException):
            return 1, ""

    url = status_url(sm.server, sm.port, sm.prefix)
    # bypass_proxy (the build-#179 class, guest-side): the guest's
    # environment may carry the pipeline's HTTPS_PROXY, and the probe
    # target is the per-run pod -- the bypass is scoped to the
    # destination host only, so the guest keeps the proxy for its
    # other egress.
    verified = _run(guest_probe_command(url, bypass_proxy=True))
    # Stage two only runs when the verified probe failed: a guest
    # that already verifies needs no -k retry.
    insecure = (1, "")
    if not probe_reachable(*verified):
        insecure = _run(
            guest_probe_command(url, insecure=True, bypass_proxy=True))
    outcome = probe_outcome(verified, insecure)
    if outcome == PROBE_TRUSTED:
        return None
    if outcome == PROBE_UNTRUSTED_CA:
        return (
            f"the containerized Candlepin destination {url} is "
            "reachable from the guest but its CA is not trusted on the guest "
            "(trust distribution is the documented follow-up -- see the "
            "PR caveats)"
        )
    return (
        f"the containerized Candlepin destination {url} is not reachable "
        "from the guest: the destination name and its CA are configured "
        "on the pod host only, and a cluster guest may have no route to "
        "it at all (distributing trust to routable guests is a documented "
        "follow-up -- see the PR caveats)"
    )


@pytest.fixture(scope="session", autouse=True)
def log_virtwho_version(ssh_host):
    """Log the installed virt-who RPM version at the start of each session."""
    _, nvr = ssh_host.runcmd("rpm -q virt-who 2>/dev/null || echo 'not installed'")
    nvr = nvr.strip()
    logger.info(f"========== virt-who RPM: {nvr} ==========")
    logger.info(f"========== Compose: {RHEL_COMPOSE} ==========")
    print(f"\n{'=' * 60}")
    print(f"  virt-who RPM : {nvr}")
    print(f"  RHEL Compose : {RHEL_COMPOSE}")
    print(f"{'=' * 60}\n", flush=True)


def pytest_runtest_logstart(nodeid):
    logger.info(f"Started Test: {nodeid}")


def pytest_runtest_logfinish(nodeid):
    logger.info(f"Finished Test: {nodeid}")


def pytest_addoption(parser):
    parser.addoption(
        "--rhelver",
        action="store",
        metavar="NAME",
        help="Only run tests for this RHEL version: rhel8, rhel9, rhel10",
    )


def pytest_collection_modifyitems(session, config, items):
    logger.info(f"collection modifyitems is run, {session}, {config}, {items}")
    rhelver = config.getoption("--rhelver")
    if not rhelver:
        return
    deselected_items = []
    selected_items = []
    for item in items:
        release = item.get_closest_marker("release")
        if not release:
            continue
        release_conf = release.kwargs
        if rhelver not in release_conf:
            continue
        if not release_conf[rhelver]:
            deselected_items += [item]
            item.add_marker(
                pytest.mark.skip(
                    reason=f"skipped due to required rhel (should be {rhelver})"
                )
            )
        else:
            selected_items += [item]

    logger.info("pytest_collection_modifyitems was run")
    if deselected_items:
        logger.info(f"a few items to deselect: {deselected_items}")
        logger.info(f"remaining tests to run {selected_items}")
        config.hook.pytest_deselected(deselected_items)
        items[:] = selected_items


@pytest.fixture(scope="class")
def class_hypervisor():
    """Instantication of class VirtwhoHypervisorConfig()"""
    return hypervisor_create(HYPERVISOR, REGISTER)


@pytest.fixture(scope="function")
def function_hypervisor():
    """Create virt-who hypervisor test file with all rhsm options"""
    return hypervisor_create(HYPERVISOR, REGISTER)


@pytest.fixture(scope="session")
def globalconf():
    """Instantication of class VirtwhoGlobalConfig()"""
    return VirtwhoGlobalConfig(HYPERVISOR)


@pytest.fixture(scope="class")
def class_globalconf_clean(globalconf):
    """
    Clean all the settings in /etc/virt-who.conf and /etc/sysconfig/virt-who
    """
    globalconf.clean()
    if "RHEL-8" in RHEL_COMPOSE:
        sysconfig = VirtwhoSysConfig(HYPERVISOR)
        sysconfig.clean()


@pytest.fixture(scope="function")
def function_globalconf_clean(globalconf):
    """
    Clean all the settings in /etc/virt-who.conf and /etc/sysconfig/virt-who
    """
    globalconf.clean()
    if "RHEL-8" in RHEL_COMPOSE:
        sysconfig = VirtwhoSysConfig(HYPERVISOR)
        sysconfig.clean()


@pytest.fixture(scope="function")
def function_virtwho_d_conf_clean(ssh_host):
    """Clean all config files in /etc/virt-who.d/ folder"""
    cmd = "rm -rf /etc/virt-who.d/*"
    ssh_host.runcmd(cmd)


@pytest.fixture(scope="class")
def class_virtwho_d_conf_clean(ssh_host):
    """Clean all config files in /etc/virt-who.d/ folder"""
    cmd = "rm -rf /etc/virt-who.d/*"
    ssh_host.runcmd(cmd)


@pytest.fixture(scope="function")
def function_sysconfig():
    return VirtwhoSysConfig(HYPERVISOR)


@pytest.fixture(scope="class")
def class_debug_true(globalconf):
    """Set the debug=True in /etc/virt-who.conf"""
    globalconf.update("global", "debug", "true")


@pytest.fixture(scope="function")
def function_debug_true(globalconf):
    """Set the debug=True in /etc/virt-who.conf"""
    globalconf.update("global", "debug", "true")


@pytest.fixture(scope="function")
def function_debug_false(globalconf):
    """Set the debug=False in /etc/virt-who.conf"""
    globalconf.update("global", "debug", "false")


@pytest.fixture(scope="session")
def virtwho():
    """Instantication of class VirtwhoRunner()"""
    return VirtwhoRunner(HYPERVISOR, REGISTER)


@pytest.fixture(scope="session")
def ssh_host():
    """ssh connect access to virt-who host"""
    return virtwho_ssh_connect(HYPERVISOR)


@pytest.fixture(scope="session")
def ssh_guest():
    """ssh connect access to hypervisor guest"""
    port = 22
    if HYPERVISOR == "kubevirt":
        port = hypervisor_handler.guest_port
    return SSHConnect(
        host=hypervisor_handler.guest_ip,
        user=hypervisor_handler.guest_username,
        pwd=hypervisor_handler.guest_password,
        port=port,
    )


@pytest.fixture(scope="session")
def sm_host():
    """
    Instantication of class SubscriptionManager() for virt-who host
    with default org
    """
    vw_server = config.virtwho.server
    vw_username = config.virtwho.username
    vw_password = config.virtwho.password
    vw_port = config.virtwho.port or 22
    if HYPERVISOR == "local":
        vw_server = config.local.server
        vw_username = config.local.username
        vw_password = config.local.password
        vw_port = config.local.port or 22
    return SubscriptionManager(
        host=vw_server,
        username=vw_username,
        password=vw_password,
        port=vw_port,
        register_type=REGISTER,
        org=register_handler.default_org,
    )


@pytest.fixture(scope="session")
def sm_guest():
    """
    Instantication of class SubscriptionManager() for hypervisor guest
    with default org
    """
    port = 22
    if HYPERVISOR == "kubevirt":
        port = hypervisor_handler.guest_port
    sm = SubscriptionManager(
        host=hypervisor_handler.guest_ip,
        username=hypervisor_handler.guest_username,
        password=hypervisor_handler.guest_password,
        port=port,
        register_type=REGISTER,
        org=register_handler.default_org,
    )
    # Before any guest-registering test runs, prove
    # the destination is reachable FROM the guest; a guest that cannot
    # resolve/route the pod skips loudly here (mirroring the
    # candlepin_destination_absent() pattern) instead of failing its
    # registrations against an unreachable serverurl. Distributing
    # trust (CA + hosts entry) to routable guests is the follow-up.
    unreachable = candlepin_guest_unreachable(sm)
    if unreachable:
        pytest.skip(unreachable)
    return sm


@pytest.fixture(scope="function")
def function_host_register(sm_host):
    """register the virt-who host"""
    sm_host.register()


@pytest.fixture(scope="function")
def function_host_register_for_local_mode(sm_host):
    """register the virt-who host only when run for local mode"""
    if HYPERVISOR == "local":
        sm_host.register()


@pytest.fixture(scope="class")
def class_host_unregister(sm_host):
    """unregister the virt-who host"""
    sm_host.unregister()


@pytest.fixture(scope="function")
def function_guest_register(sm_guest):
    """register the guest"""
    sm_guest.register()


@pytest.fixture(scope="class")
def class_guest_register(sm_guest):
    """register the guest"""
    sm_guest.register()


@pytest.fixture(scope="class")
def class_guest_unregister(sm_guest):
    """unregister the guest"""
    sm_guest.unregister()


@pytest.fixture(scope="session")
def satellite():
    """Instantication of class Satellite() with default org"""
    if REGISTER == "satellite":
        return Satellite(
            server=config.satellite.server,
            org=config.satellite.default_org,
            activation_key=config.satellite.activation_key,
        )
    return None


@pytest.fixture(scope="session")
def rhsm():
    """Instantication of class RHSM()"""
    if REGISTER == "rhsm":
        # Loud, honest skip when the container tier was selected but
        # the pod is absent: the server-side verification this class
        # performs would only produce confusing connection errors.
        absent = candlepin_destination_absent()
        if absent:
            pytest.skip(absent)
        return RHSM()
    return None


@pytest.fixture(scope="session")
def rhsmconf():
    """Instantication of class RHSMConf()"""
    return RHSMConf(HYPERVISOR)


@pytest.fixture(scope="function")
def function_rhsmconf_recovery(rhsmconf):
    """Recover the rhsm.conf to default one."""
    rhsmconf.recovery()


def _kubevirt_discover(data):
    """Query the KubeVirt API to populate hypervisor identity fields that are
    left blank in virtwho.ini.  This allows the test suite to run without
    pre-populating uuid/hostname/version/cpu in the INI.

    When the Nodes API is forbidden (ITUP), ``get_host_info`` only returns a
    derived ``hostname`` -- no ``uuid``, ``cpu``, or ``version``.  In that
    case, virt-who's runtime-patched ``getHostGuestMapping`` uses the raw
    ``nodeName`` as the hypervisorId, so we mirror that here."""
    from hypervisor.virt.kubevirt.kubevirtapi import KubevirtApi

    namespace = getattr(hypervisor_handler, "namespace", None) or None
    api = KubevirtApi(
        hypervisor_handler.endpoint,
        hypervisor_handler.token,
        namespace=namespace,
    )
    guest_name = hypervisor_handler.guest_name

    vm_info = api.get_vm_info(guest_name)
    node_name = vm_info.get("hostname", "")
    host_info = api.get_host_info(node_name) if node_name else {}
    logger.info(
        f"KubeVirt auto-discovery for {guest_name}: "
        f"vm_info={vm_info}, host_info={host_info}"
    )

    nodes_api_available = "uuid" in host_info

    if nodes_api_available:
        data["hypervisor_uuid"] = host_info["uuid"]
        data["hypervisor_hostname"] = host_info["hostname"]
        data["version"] = host_info.get("version", "")
        data["cpu"] = host_info.get("cpu", "")
    elif node_name:
        data["hypervisor_uuid"] = node_name
        data["hypervisor_hostname"] = node_name
    if vm_info.get("guest_uuid") and not data.get("guest_uuid"):
        data["guest_uuid"] = vm_info["guest_uuid"]


def _parse_oneshot_json(output, hyp_type):
    """Extract the JSON mapping dict from raw ``virt-who -p`` output.

    Returns the parsed dict or ``None`` if no valid JSON is found."""
    import json as json_mod

    raw = output.strip()
    json_start = raw.find("{")
    if json_start == -1:
        logger.warning(f"{hyp_type} oneshot-discover: no JSON found in output")
        return None
    raw = raw[json_start:]
    try:
        mapping = json_mod.loads(raw)
    except json_mod.JSONDecodeError as exc:
        logger.warning(
            f"{hyp_type} oneshot-discover: malformed JSON (truncated?): {exc}"
        )
        return None
    hypervisors = mapping.get("hypervisors", [])
    if not hypervisors:
        logger.warning(f"{hyp_type} oneshot-discover: no hypervisors in mapping")
        return None
    return mapping


def _extract_hv_facts(matched_hv, data):
    """Populate *data* with hypervisor identity and facts from a matched
    hypervisor entry returned by ``virt-who -p``."""
    hv_id = matched_hv.get("hypervisorId", {})
    if isinstance(hv_id, dict):
        data["hypervisor_uuid"] = hv_id.get("hypervisorId", "")
    else:
        data["hypervisor_uuid"] = str(hv_id)

    data["hypervisor_hostname"] = matched_hv.get("name", "")

    raw_facts = matched_hv.get("facts", [])
    facts = {}
    if isinstance(raw_facts, dict):
        facts = raw_facts
    elif isinstance(raw_facts, list):
        for f in raw_facts:
            if isinstance(f, dict):
                facts[f.get("name", "")] = f.get("value", "")
            elif isinstance(f, str) and "=" in f:
                k, _, v = f.partition("=")
                facts[k] = v
    if facts.get("cpu.cpu_socket(s)"):
        data["cpu"] = facts["cpu.cpu_socket(s)"]
    if facts.get("hypervisor.version"):
        data["version"] = facts["hypervisor.version"]
    if facts.get("hypervisor.cluster"):
        data["cluster"] = facts["hypervisor.cluster"]


def _resolve_guest_uuid(ssh, matched_hv, hyp_type, guest_uuid_ini):
    """Try to resolve a guest UUID when it is blank in virtwho.ini.

    Strategy:
      1. For libvirt, ask ``virsh domuuid`` on the hypervisor host.
      2. Fall back to the first guestId reported by virt-who.

    Returns the resolved UUID string, or empty string on failure."""
    import sys

    if not guest_uuid_ini:
        guest_name = hypervisor_handler.guest_name
        if guest_name and hyp_type == "libvirt":
            try:
                _, virsh_uuid = ssh.runcmd(
                    f"virsh -c qemu+ssh://{hypervisor_handler.username}"
                    f"@{hypervisor_handler.server}/system"
                    f" domuuid '{guest_name}' 2>/dev/null"
                )
                if virsh_uuid and virsh_uuid.strip():
                    guest_uuid_ini = virsh_uuid.strip()
                    sys.stderr.write(
                        f"[oneshot-discover] resolved guest_uuid via "
                        f"virsh domuuid: {guest_uuid_ini}\n"
                    )
                    sys.stderr.flush()
            except (OSError, FailException) as virsh_err:
                sys.stderr.write(
                    f"[oneshot-discover] virsh domuuid failed "
                    f"for {guest_name}: {virsh_err}\n"
                )
                sys.stderr.flush()

        if not guest_uuid_ini:
            all_guests = matched_hv.get("guestIds", [])
            if all_guests:
                guest_uuid_ini = all_guests[0].get("guestId", "")
                sys.stderr.write(
                    f"[oneshot-discover] using first guest from "
                    f"hypervisor list: {guest_uuid_ini}\n"
                )
                sys.stderr.flush()

    return guest_uuid_ini or ""


def _oneshot_discover(data):
    """Run ``virt-who -p -d`` on the test host to discover hypervisor identity
    fields at runtime.  This is the universal approach: the test host already
    has network access to the hypervisor, and parsing virt-who's own JSON
    output guarantees test expectations match its runtime behavior (handles
    byte-swapped UUIDs for Hyper-V, correct hostname formats, etc.).

    A temporary config file is written to ``/etc/virt-who.d/``, the oneshot
    is executed, and the file is cleaned up.  Existing configs in that
    directory are preserved."""
    import sys

    mode = hypervisor_handler.type
    hyp_type = HYPERVISOR
    if hyp_type == "ahv":
        mode = "ahv"
    elif hyp_type == "libvirt":
        mode = "libvirt"
    elif hyp_type == "hyperv":
        mode = "hyperv"

    try:
        vw_host = config.virtwho.server
        vw_user = config.virtwho.username
        vw_port = config.virtwho.port or 22
        sys.stderr.write(
            f"[oneshot-discover] connecting to virt-who host "
            f"{vw_user}@{vw_host}:{vw_port} for {hyp_type}\n"
        )
        sys.stderr.flush()
        ssh = SSHConnect(
            host=vw_host,
            user=vw_user,
            pwd=config.virtwho.password,
            port=vw_port,
        )

        conf_path = "/etc/virt-who.d/_oneshot_discover.conf"
        owner = register_handler.default_org
        server = hypervisor_handler.server
        if hyp_type == "libvirt" and "://" not in server:
            server = f"qemu+ssh://{hypervisor_handler.username}@{server}/system"
        conf_lines = [
            "[oneshot-discover]",
            f"type={mode}",
            "hypervisor_id=uuid",
            f"server={server}",
            f"username={hypervisor_handler.username}",
            f"password={hypervisor_handler.password}",
            f"owner={owner}",
        ]
        sys.stderr.write(
            f"[oneshot-discover] writing config: {conf_path}\n"
            + "\n".join(conf_lines)
            + "\n"
        )
        sys.stderr.flush()
        ssh.runcmd(
            f"cat > {conf_path} << 'EOCONF'\n" + "\n".join(conf_lines) + "\nEOCONF"
        )

        sys.stderr.write("[oneshot-discover] running virt-who -p -d ...\n")
        sys.stderr.flush()
        _, output = ssh.runcmd(
            f"virt-who -p -d -c {conf_path} 2>/tmp/_oneshot_discover.log"
        )
        ssh.runcmd(f"rm -f {conf_path}")
        sys.stderr.write(
            f"[oneshot-discover] raw output length: {len(output) if output else 0}\n"
        )
        sys.stderr.flush()

        if not output or not output.strip():
            _, stderr_log = ssh.runcmd(
                "tail -20 /tmp/_oneshot_discover.log 2>/dev/null"
            )
            logger.warning(
                f"{hyp_type} oneshot-discover: virt-who -p returned no output. "
                f"stderr: {(stderr_log or '').strip()[:500]}"
            )
            return

        mapping = _parse_oneshot_json(output, hyp_type)
        if not mapping:
            return

        hypervisors = mapping["hypervisors"]
        guest_uuid_ini = data.get("guest_uuid") or hypervisor_handler.guest_uuid
        matched_hv = None
        for hv in hypervisors:
            guests = hv.get("guestIds", [])
            guest_uuids = [g.get("guestId", "").lower() for g in guests]
            if guest_uuid_ini and guest_uuid_ini.lower() in guest_uuids:
                matched_hv = hv
                break
        if not matched_hv:
            matched_hv = hypervisors[0]

        _extract_hv_facts(matched_hv, data)

        guest_uuid_ini = _resolve_guest_uuid(ssh, matched_hv, hyp_type, guest_uuid_ini)

        for guest in matched_hv.get("guestIds", []):
            gid = guest.get("guestId", "")
            if guest_uuid_ini and gid.lower() == guest_uuid_ini.lower():
                data["guest_uuid"] = gid
                break

        logger.info(
            f"{hyp_type} oneshot-discover: "
            f"uuid={data.get('hypervisor_uuid')}, "
            f"hostname={data.get('hypervisor_hostname')}, "
            f"cpu={data.get('cpu')}, version={data.get('version')}, "
            f"cluster={data.get('cluster')}, "
            f"guest_uuid={data.get('guest_uuid')}"
        )

    except (OSError, KeyError, ValueError) as e:
        import traceback

        sys.stderr.write(
            f"[oneshot-discover] FAILED for {hyp_type}: {e}\n{traceback.format_exc()}\n"
        )
        sys.stderr.flush()
        logger.warning(f"{hyp_type} oneshot-discover failed, using INI values: {e}")


@pytest.fixture(scope="session")
def hypervisor_data(ssh_guest):
    """Hypervisor data for testing.

    Starts with values from virtwho.ini, then overrides identity fields
    (uuid, hostname, version, cpu, cluster, guest_uuid) with values
    discovered from the hypervisor's API at runtime.  This avoids stale
    or incorrect INI data causing false test failures."""
    data = {}
    data["guest_name"] = hypervisor_handler.guest_name
    data["guest_ip"] = hypervisor_handler.guest_ip
    data["guest_uuid"] = hypervisor_handler.guest_uuid
    data["guest_hostname"] = hostname_get(ssh_guest)
    data["hypervisor_hwuuid"] = ""
    data["cluster"] = ""
    if HYPERVISOR == "esx":
        data["hypervisor_uuid"] = hypervisor_handler.esx_uuid
        data["hypervisor_hostname"] = hypervisor_handler.esx_hostname
        data["hypervisor_hwuuid"] = hypervisor_handler.esx_hwuuid
        data["type"] = hypervisor_handler.esx_type
        data["version"] = hypervisor_handler.esx_version
        data["cpu"] = hypervisor_handler.esx_cpu
        data["cluster"] = hypervisor_handler.esx_cluster
        data["host_ip"] = hypervisor_handler.esx_ip
        data["ssh_ip"] = hypervisor_handler.ssh_ip
        data["ssh_username"] = hypervisor_handler.ssh_username
        data["ssh_password"] = hypervisor_handler.ssh_password
    elif HYPERVISOR == "rhevm":
        data["hypervisor_uuid"] = hypervisor_handler.vdsm_uuid
        data["hypervisor_hostname"] = hypervisor_handler.vdsm_hostname
        data["hypervisor_hwuuid"] = hypervisor_handler.vdsm_hwuuid
        data["type"] = hypervisor_handler.vdsm_type
        data["version"] = hypervisor_handler.vdsm_version
        data["cpu"] = hypervisor_handler.vdsm_cpu
        data["cluster"] = hypervisor_handler.vdsm_cluster
    elif HYPERVISOR == "local":
        data["hypervisor_hostname"] = hypervisor_handler.hostname
    elif HYPERVISOR == "kubevirt":
        data["hypervisor_uuid"] = hypervisor_handler.uuid
        data["hypervisor_hostname"] = hypervisor_handler.hostname
        data["type"] = hypervisor_handler.type
        data["version"] = hypervisor_handler.version
        data["cpu"] = hypervisor_handler.cpu
        if not data["hypervisor_uuid"]:
            _kubevirt_discover(data)
    else:
        data["hypervisor_uuid"] = hypervisor_handler.uuid
        data["hypervisor_hostname"] = hypervisor_handler.hostname
        data["type"] = hypervisor_handler.type
        data["version"] = hypervisor_handler.version
        data["cpu"] = hypervisor_handler.cpu

    if HYPERVISOR == "ahv":
        data["cluster"] = hypervisor_handler.cluster
        _oneshot_discover(data)
    elif HYPERVISOR in ("libvirt", "hyperv"):
        _oneshot_discover(data)

    if HYPERVISOR == "hyperv":
        data["kerberos_keytab_b64"] = getattr(hypervisor_handler, "kerberos_keytab_b64", "")
        data["kerberos_principal"] = getattr(hypervisor_handler, "kerberos_principal", "")

    if data.get("guest_uuid") and not hypervisor_handler.guest_uuid:
        hypervisor_handler.guest_uuid = data["guest_uuid"]

    if HYPERVISOR == "kubevirt":
        data["hypervisor_server"] = hypervisor_handler.endpoint
        data["hypervisor_config_file"] = hypervisor_handler.config_file
        data["hypervisor_config_file_no_cert"] = hypervisor_handler.config_file_no_cert
        data["hypervisor_config_url"] = hypervisor_handler.config_url
        data["hypervisor_config_url_no_cert"] = hypervisor_handler.config_url_no_cert
    else:
        data["hypervisor_password"] = hypervisor_handler.password
        data["hypervisor_server"] = hypervisor_handler.server
        data["hypervisor_username"] = hypervisor_handler.username
    return data


@pytest.fixture(scope="session")
def register_data():
    """Register data for testing from virtwho.ini file"""
    data = {}
    data["server"] = register_handler.server
    data["username"] = register_handler.username
    data["password"] = register_handler.password
    data["prefix"] = register_handler.prefix
    data["port"] = register_handler.port
    data["username"] = register_handler.username
    data["password"] = register_handler.password
    data["default_org"] = register_handler.default_org
    data["activation_key"] = register_handler.activation_key
    data["secondary_org"] = ""
    if REGISTER == "satellite":
        data["secondary_org"] = register_handler.secondary_org
    return data


def destination_tier():
    """The destination tier the run was built for: 'container' or 'stage'.

    Prefers the VIRTWHO_DESTINATION environment variable (the knob
    configure-proxy.sh and generate-virtwho-ini.sh read); when unset,
    falls back to the [job] destination record the generator writes
    into the ini (a hand-written ini with no record means the old
    contract: the container default, matching the rest of the suite).
    Any value other than container/stage is treated as container with
    a warning -- the generator hard-fails on bogus values before the
    suite ever runs, so this is only a local-run courtesy.
    """
    tier = os.environ.get("VIRTWHO_DESTINATION", "").strip().lower()
    if not tier:
        # Safe access: a hand-written ini without a [job] section
        # makes config.job itself missing; treat that as no record
        # (the documented hand-written-ini fallback: container).
        job = getattr(config, "job", None)
        destination = getattr(job, "destination", "") if job is not None else ""
        tier = destination.strip().lower()
    if tier not in ("container", "stage"):
        if tier:
            logger.warning(
                "Unrecognized destination tier %r; treating it as "
                "'container' (the generator validates this before the "
                "suite runs)",
                tier,
            )
        tier = "container"
    return tier


# The bad-proxy container image comes from the environment; there is
# no default (an internal registry literal does not belong in a
# public repo). Both CI pipelines deliver it as a plain request-time
# variable (rhsm-jobs !562, merged 2026-11-20); the live validation
# runs confirm the delivery end to end -- the bad-proxy fixture
# EXECUTED there (the #185/#186-era junits show
# test_http_proxy_in_virtwho_conf running ~165 s and skipping only
# via its unrelated RHEL-75641/RHEL-12391 xfail marker, never via
# this skip; zero "VIRTWHO_SQUID_IMAGE is not set" messages in any
# run log). The skip below therefore means the DELIVERY broke (or a
# local run without the internal registry image): its reason names
# the contract so a pipeline regression is self-describing in the
# skip table the run audits.
SQUID_IMAGE = os.environ.get("VIRTWHO_SQUID_IMAGE", "")
SQUID_CONTAINER = "squid-bad"
# Port of the noauth mode of the rhsm-squid container. When the
# destination tier is container (the default) the containerized
# Candlepin pod is reachable directly from the test host, but a
# corp "good proxy" (squid.corp.redhat.com:3128) refuses the CONNECT
# to the internal destination name -- the good proxy for the suite is
# therefore the noauth mode of this same container ('all' mode runs
# it alongside the bad modes), mirroring how the rhsm-qe
# subscription-manager tests wire candlepin-unofficial + rhsm-squid.
SQUID_NOAUTH_PORT = 3129
# One shared rhsm-squid container carries BOTH roles in the
# container destination tier: the bad proxies the negative tests aim
# at (unauth 3130, blocklist 3132) and the noauth 3129 that is the
# good proxy there. It runs with --network host and a hosts entry
# mapping the destination name to the host's loopback (the pod
# publishes its hostPort on the host, and /etc/hosts resolves the
# name to 127.0.0.1 only for the host's own netns -- a bridged
# container would neither see that hosts entry nor reach the pod via
# its own 127.0.0.1). Stage tier keeps the default bridge network
# with published ports, unchanged.
SQUID_PROXY_MODES = {
    "unauth": {
        "port": 3130,
        "description": "always returns 401 Unauthorized",
        "log_marker": "TCP_DENIED",
    },
    "blocklist": {
        "port": 3132,
        "description": "blocks target server domain",
        "log_marker": "TCP_DENIED",
    },
}


@pytest.fixture(scope="function")
def bad_proxy_container(ssh_host):
    """Start a local rhsm-squid container in 'all' mode (noauth + unauth
    + blocklist). Yields a dict with server, container name, and
    per-mode port details; the noauth entry (port 3129) doubles as the
    good proxy in the container destination tier (see proxy_data).
    Tears down the container on completion regardless of test outcome."""
    target_domain = register_handler.server
    if not SQUID_IMAGE:
        pytest.skip(
            "VIRTWHO_SQUID_IMAGE is not set; skipping the bad-proxy "
            "container tests (both CI pipelines deliver this variable "
            "via rhsm-jobs !562 -- if this is a pipeline run, the "
            "image delivery is broken)"
        )
    ssh_host.runcmd(f"podman rm -f {SQUID_CONTAINER} 2>/dev/null || true")
    if destination_tier() == "container":
        # Host netns + explicit hosts entry: the destination name
        # (candlepin) must resolve to the host loopback where the
        # pod publishes 8443, exactly as it does for the host itself.
        net_args = (
            "--network host "
            f"--add-host {register_handler.server}:127.0.0.1"
        )
    else:
        # Stage tier: the good proxy comes from the ini (corp
        # proxy), so only the bad modes need publishing -- keep the
        # previously published surface unchanged.
        net_args = " ".join(
            f"-p {m['port']}:{m['port']}" for m in SQUID_PROXY_MODES.values()
        )
    ret, output = ssh_host.runcmd(
        f"podman run -d --name {SQUID_CONTAINER} "
        f"{net_args} "
        f"-e BLOCKLIST_DOMAINS={target_domain} "
        f"{SQUID_IMAGE} all"
    )
    if ret != 0:
        pytest.skip(f"Could not start rhsm-squid container: {output}")
    ssh_host.runcmd("sleep 3")

    yield {
        "server": "localhost",
        "container": SQUID_CONTAINER,
        "noauth": {"port": str(SQUID_NOAUTH_PORT)},
        "modes": {
            name: {"port": str(m["port"]), "log_marker": m["log_marker"]}
            for name, m in SQUID_PROXY_MODES.items()
        },
    }

    ssh_host.runcmd(f"podman rm -f {SQUID_CONTAINER} 2>/dev/null || true")


def bad_proxy_was_used(ssh_host, container_name):
    """Check squid container access logs for denied requests.
    Squid writes access logs to files under /var/log/squid/ inside the
    container, not to stdout, so we read them via podman exec."""
    _, logs = ssh_host.runcmd(
        f"podman exec {container_name} "
        f"cat /var/log/squid/unauth-access.log "
        f"/var/log/squid/blocklist-access.log 2>/dev/null"
    )
    return "TCP_DENIED" in logs or "403" in logs or "407" in logs


@pytest.fixture(scope="session")
def proxy_data():
    """Proxy data for testing (good proxy only; bad proxy comes from
    the bad_proxy_container fixture).

    The good proxy depends on the destination tier:

    * container (the default): the containerized Candlepin pod is
      reachable directly from this host, and the corp proxy refuses
      the CONNECT to its internal name (503). The good proxy is the
      noauth mode (port 3129) of the rhsm-squid container started by
      bad_proxy_container -- the same containerized-proxy pattern the
      rhsm-qe subscription-manager tests use. Requires
      VIRTWHO_SQUID_IMAGE; without it these tests SKIP rather than
      fail confusingly.
    * stage: the good proxy is read from [virtwho]
      proxy_server/proxy_port in the ini. The served ini no longer
      carries those entries; the stage tier is expected to re-supply
      them via its stage-specific ini/overlay. Absent (or empty),
      these tests SKIP with the missing piece named instead of
      crashing on AttributeError.
    """
    if destination_tier() == "container":
        absent = candlepin_destination_absent()
        if absent:
            pytest.skip(absent)
        if not SQUID_IMAGE:
            pytest.skip(
                "VIRTWHO_DESTINATION=container: the good proxy is the "
                "noauth mode (port 3129) of the rhsm-squid container, "
                "but VIRTWHO_SQUID_IMAGE is not set; skipping the "
                "proxy tests (both CI pipelines deliver this variable "
                "via rhsm-jobs !562 -- if this is a pipeline run, the "
                "image delivery is broken)"
            )
        proxy_server, proxy_port = "localhost", str(SQUID_NOAUTH_PORT)
    else:
        # Safe access: an ini without a [virtwho] section makes
        # config.virtwho itself missing; treat that as the missing
        # entries the skip below names.
        virtwho = getattr(config, "virtwho", None)
        proxy_server = (getattr(virtwho, "proxy_server", "") or "").strip()
        proxy_port = (getattr(virtwho, "proxy_port", "") or "").strip()
        if not proxy_server or not proxy_port:
            pytest.skip(
                "VIRTWHO_DESTINATION=stage: the good proxy is read "
                "from [virtwho] proxy_server/proxy_port in the ini, "
                "which are absent (the served ini dropped them); the "
                "stage tier must re-supply them via the stage-specific "
                "ini/overlay"
            )
    proxy = {}
    good_proxy = f"{proxy_server}:{proxy_port}"
    proxy["server"] = proxy_server
    proxy["port"] = proxy_port
    proxy["http_proxy"] = f"http://{good_proxy}"
    proxy["https_proxy"] = f"https://{good_proxy}"
    proxy["connection_log"] = f"Connection built: http_proxy={good_proxy}"
    proxy["proxy_log"] = f"Using proxy: {good_proxy}"
    proxy["error"] = [
        "Connection refused",
        "Cannot connect to proxy",
        "Connection timed out",
        "Unable to connect",
        "Name or service not known",
        "Proxy error at",
        "ProxyError",
        "Tunnel connection failed",
        "407 Proxy Authentication Required",
        "403 Forbidden",
    ]
    return proxy


@pytest.fixture(scope="session")
def owner_data():
    """Owner data for testing"""
    owner = {}
    bad_owner = "bad_owner"
    owner["owner"] = register_handler.default_org
    owner["bad_owner"] = bad_owner
    owner["error"] = [
        f"Organization with id {bad_owner} could not be found",
        f"Couldn't find Organization '{bad_owner}'",
        f"[Owner] with ID(s) {bad_owner} could not be found",
        f"Owner with ID(s) {bad_owner} could not be found",
    ]
    # the errors for null are different when virt-who host registered and unreigstered.
    owner["null_error"] = [
        "Communication with subscription manager failed",
        "Unable to read certificate, system is not registered or you are not root",
    ]
    return owner


@pytest.fixture(scope="session")
def configs_data():
    """Configs data for testing"""
    configs = {}
    configs["wrong_configs"] = "xxxx"
    configs["error"] = [
        "Unable to read configuration file",
        "No valid configuration file provided using -c/--config",
    ]
    return configs
