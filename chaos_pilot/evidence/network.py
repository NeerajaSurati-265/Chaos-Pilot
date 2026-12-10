"""Network evidence from security groups: a service's rules, and whether one service's tasks
may reach another's on a port.

check_path looks at security groups only. It does not evaluate network ACLs, route tables,
NAT, DNS or the application's own configuration, and every result says so.

Two paths are evaluated:
- direct: source task SG egress + target task SG ingress, matched by SG reference or by a
  CIDR that contains a running task's private IP;
- via the load balancer (when the target sits behind one): source -> load balancer on the
  listener port, then load balancer -> target on the target port. For an internet-facing
  load balancer, traffic from private subnets arrives from the NAT's public IP, which
  security group data cannot show, so that leg is "unknown" with the rules that apply.
"""
import ipaddress

from chaos_pilot.evidence.common import describe_service, security_groups, target_group_arns
from chaos_pilot.evidence.common import service_container, task_definition
from chaos_pilot.evidence.registry import Output, evidence_tool

SG_ONLY = ("Security groups only: network ACLs, route tables, NAT and the application's own "
           "configuration are not checked.")
ANYWHERE = {"0.0.0.0/0", "::/0"}
SERVICE = {"type": "string", "description": "Service name, one of the services in scope."}


def _groups(aws, ids) -> dict[str, dict]:
    ids = sorted(set(ids))
    if not ids:
        return {}
    response = aws.call("ec2", "describe_security_groups", GroupIds=ids)
    return {g["GroupId"]: g for g in response.get("SecurityGroups", [])}


def _protocol(perm) -> str:
    proto = perm.get("IpProtocol")
    return {"-1": "all", "6": "tcp", "17": "udp"}.get(proto, proto)


def _rule(group: dict, direction: str, perm: dict) -> dict:
    return {
        "group_id": group.get("GroupId"),
        "group_name": group.get("GroupName"),
        "direction": direction,
        "protocol": _protocol(perm),
        "from_port": perm.get("FromPort"),
        "to_port": perm.get("ToPort"),
        "cidrs": [r.get("CidrIp") for r in perm.get("IpRanges", [])],
        "ipv6_cidrs": [r.get("CidrIpv6") for r in perm.get("Ipv6Ranges", [])],
        "security_groups": [p.get("GroupId") for p in perm.get("UserIdGroupPairs", [])],
        "prefix_lists": [p.get("PrefixListId") for p in perm.get("PrefixListIds", [])],
        "descriptions": sorted({d for d in
                                [r.get("Description") for r in perm.get("IpRanges", [])]
                                + [p.get("Description") for p in perm.get("UserIdGroupPairs", [])]
                                if d}),
    }


@evidence_tool(
    "describe_security_group_rules",
    "Inbound and outbound security group rules of the security groups attached to a "
    "service's tasks: protocol, ports, CIDR ranges and referenced security groups.",
    {"service": SERVICE},
    required=("service",), max_items=100,
)
def describe_security_group_rules(aws, scope, service: str) -> Output:
    record = describe_service(aws, scope, service)
    ids = security_groups(record)
    if not ids:
        return Output(items=[], notes=[f"{service} has no awsvpc security groups"])
    groups = _groups(aws, ids)
    items = []
    for gid in ids:
        group = groups.get(gid, {"GroupId": gid})
        items += [_rule(group, "inbound", p) for p in group.get("IpPermissions", [])]
        items += [_rule(group, "outbound", p) for p in group.get("IpPermissionsEgress", [])]
    return Output(items=items, data={"security_groups": ids})


# ---- path evaluation ---------------------------------------------------------------------------

def _port_ok(perm: dict, port: int) -> bool:
    proto = perm.get("IpProtocol")
    if proto == "-1":
        return True
    if proto not in ("tcp", "6"):
        return False
    low, high = perm.get("FromPort"), perm.get("ToPort")
    return low is not None and high is not None and low <= port <= high


def _contains(cidr: str, ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip) in ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return False


def _side(groups: list[dict], direction: str, port: int, peer_groups: set, peer_ips: list):
    """Does any rule on these groups allow `port` to/from the peer?
    Returns (True, rule) / (False, None) / (None, rule-that-might) when unknowable."""
    key = "IpPermissions" if direction == "inbound" else "IpPermissionsEgress"
    maybe = None
    for group in groups:
        for perm in group.get(key, []):
            if not _port_ok(perm, port):
                continue
            rule = _rule(group, direction, perm)
            if {p.get("GroupId") for p in perm.get("UserIdGroupPairs", [])} & peer_groups:
                return True, {**rule, "matched": "security group reference"}
            for cidr in rule["cidrs"] + rule["ipv6_cidrs"]:
                if cidr in ANYWHERE:
                    return True, {**rule, "matched": f"{cidr} (anywhere)"}
                if any(_contains(cidr, ip) for ip in peer_ips):
                    return True, {**rule, "matched": f"CIDR {cidr} contains a peer task IP"}
                if not peer_ips and maybe is None:
                    maybe = {**rule, "matched": f"CIDR {cidr}; peer IPs unknown"}
    if maybe is not None:
        return None, maybe
    return False, None


def _leg(name, src_groups, src_ips, dst_groups, dst_ips, port) -> dict:
    src_ids = {g["GroupId"] for g in src_groups}
    dst_ids = {g["GroupId"] for g in dst_groups}
    egress, egress_rule = _side(src_groups, "outbound", port, dst_ids, dst_ips)
    ingress, ingress_rule = _side(dst_groups, "inbound", port, src_ids, src_ips)
    if egress is False or ingress is False:
        verdict = "blocked"
    elif egress and ingress:
        verdict = "allowed"
    else:
        verdict = "unknown"
    return {
        "leg": name, "port": port, "verdict": verdict,
        "outbound": {"allowed": egress, "rule": egress_rule,
                     "checked_groups": sorted(src_ids)},
        "inbound": {"allowed": ingress, "rule": ingress_rule,
                    "checked_groups": sorted(dst_ids)},
    }


def _combine(verdicts: list[str]) -> str:
    if "blocked" in verdicts:
        return "blocked"
    if verdicts and all(v == "allowed" for v in verdicts):
        return "allowed"
    return "unknown"


def _task_ips(aws, scope, service: str) -> list[str]:
    arns = aws.call("ecs", "list_tasks", cluster=scope.cluster, serviceName=service,
                    desiredStatus="RUNNING", maxResults=10).get("taskArns", [])
    if not arns:
        return []
    tasks = aws.call("ecs", "describe_tasks", cluster=scope.cluster, tasks=arns).get("tasks", [])
    ips = []
    for task in tasks:
        for attachment in task.get("attachments", []):
            for detail in attachment.get("details", []):
                if detail.get("name") == "privateIPv4Address" and detail.get("value"):
                    ips.append(detail["value"])
    return ips


def _target_port(aws, record: dict) -> int | None:
    for lb in record.get("loadBalancers", []):
        if lb.get("containerPort"):
            return lb["containerPort"]
    container = service_container(task_definition(aws, record["taskDefinition"]), record)
    for mapping in container.get("portMappings", []):
        if mapping.get("containerPort"):
            return mapping["containerPort"]
    return None


@evidence_tool(
    "check_path",
    "Whether a service's tasks may open a TCP connection to another service's tasks on a "
    "port, according to security groups: directly, and through the target's load balancer "
    "if it has one. Answers allowed, blocked or unknown with the rules that decide it. "
    "Security groups only; network ACLs, routes and NAT are not checked.",
    {"from_service": SERVICE, "to_service": SERVICE,
     "port": {"type": "integer", "minimum": 1, "maximum": 65535,
              "description": "Target port (default: the target service's container port)."}},
    required=("from_service", "to_service"), max_items=0, max_chars=20_000,
)
def check_path(aws, scope, from_service: str, to_service: str, port: int | None = None) -> Output:
    scope.require_service(from_service)
    scope.require_service(to_service)  # both before any AWS call
    source = describe_service(aws, scope, from_service)
    target = describe_service(aws, scope, to_service)
    notes = [SG_ONLY]
    port = port or _target_port(aws, target)
    if port is None:
        port = 80
        notes.append("target port unknown; checked 80")
    src_ids, dst_ids = security_groups(source), security_groups(target)
    src_ips, dst_ips = _task_ips(aws, scope, from_service), _task_ips(aws, scope, to_service)

    lb_info = None
    tg_arns = target_group_arns(target)
    if tg_arns:
        group = aws.call("elbv2", "describe_target_groups", TargetGroupArns=tg_arns[:1])["TargetGroups"][0]
        lb_arns = group.get("LoadBalancerArns", [])
        if lb_arns:
            lb = aws.call("elbv2", "describe_load_balancers", LoadBalancerArns=lb_arns[:1])["LoadBalancers"][0]
            listeners = aws.call("elbv2", "describe_listeners", LoadBalancerArn=lb["LoadBalancerArn"])
            lb_info = {
                "name": lb.get("LoadBalancerName"),
                "scheme": lb.get("Scheme"),
                "security_groups": lb.get("SecurityGroups", []),
                "listener_ports": sorted({l.get("Port") for l in listeners.get("Listeners", [])}),
                "target_port": group.get("Port") or port,
            }

    groups = _groups(aws, src_ids + dst_ids + (lb_info["security_groups"] if lb_info else []))
    pick = lambda ids: [groups[i] for i in ids if i in groups]
    src_groups, dst_groups = pick(src_ids), pick(dst_ids)
    if not src_ips:
        notes.append(f"{from_service} has no running tasks; CIDR rules could not be matched")

    paths = {"direct": _leg("direct", src_groups, src_ips, dst_groups, dst_ips, port)}
    if lb_info:
        lb_groups = pick(lb_info["security_groups"])
        legs = []
        listener_port = lb_info["listener_ports"][0] if lb_info["listener_ports"] else 80
        if not lb_groups:
            legs.append({"leg": "source to load balancer", "port": listener_port,
                         "verdict": "unknown", "detail": "the load balancer has no security groups"})
        elif lb_info["scheme"] == "internet-facing":
            entry = _leg("source to load balancer", src_groups, [], lb_groups, [], listener_port)
            entry["verdict"] = "unknown"
            entry["detail"] = ("internet-facing load balancer: tasks in private subnets reach it "
                               "through NAT, from the NAT's public IP, which security groups "
                               "here cannot show; check the load balancer's inbound CIDRs "
                               "include that IP")
            legs.append(entry)
        else:
            legs.append(_leg("source to load balancer", src_groups, src_ips, lb_groups, [],
                             listener_port))
        legs.append(_leg("load balancer to target", lb_groups, [], dst_groups, dst_ips,
                         lb_info["target_port"]))
        paths["via_load_balancer"] = {"load_balancer": lb_info, "legs": legs,
                                      "verdict": _combine([l["verdict"] for l in legs])}

    candidates = [paths["direct"]["verdict"]]
    if "via_load_balancer" in paths:
        candidates.append(paths["via_load_balancer"]["verdict"])
    if "allowed" in candidates:
        verdict = "allowed"
    elif all(c == "blocked" for c in candidates):
        verdict = "blocked"
    else:
        verdict = "unknown"
    return Output(data={"from_service": from_service, "to_service": to_service, "port": port,
                        "protocol": "tcp", "verdict": verdict, "paths": paths}, notes=notes)
