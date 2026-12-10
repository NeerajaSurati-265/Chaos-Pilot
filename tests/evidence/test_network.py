"""describe_security_group_rules and check_path (security-group level only)."""
from tests.evidence.conftest import CLUSTER
from tests.evidence.data import (
    ALB_SG,
    LB_ARN,
    TASKS_SG,
    service_record,
    services_response,
    task_def,
    tg_arn,
)

FRONT_SG, CART_SG = "sg-0front00000000001", "sg-0cart000000000001"
TASK = "arn:aws:ecs:ap-south-1:123456789012:task/shopease-staging/{}"


def _perm(port=8000, groups=(), cidrs=(), proto="tcp", to_port=None):
    perm = {"IpProtocol": proto, "UserIdGroupPairs": [{"GroupId": g} for g in groups],
            "IpRanges": [{"CidrIp": c} for c in cidrs], "Ipv6Ranges": [], "PrefixListIds": []}
    if proto != "-1":
        perm.update(FromPort=port, ToPort=to_port or port)
    return perm


ALL_OUT = _perm(proto="-1", cidrs=("0.0.0.0/0",))


def _sg(gid, ingress=(), egress=(ALL_OUT,)):
    return {"GroupId": gid, "GroupName": gid.replace("sg-0", ""), "OwnerId": "123456789012",
            "VpcId": "vpc-0abc", "Description": "test",
            "IpPermissions": list(ingress), "IpPermissionsEgress": list(egress)}


def _running(stubs, ips):
    if not ips:
        stubs.add("ecs", "list_tasks", {"taskArns": []})
        return
    arns = [TASK.format(f"t{i}") for i in range(len(ips))]
    stubs.add("ecs", "list_tasks", {"taskArns": arns})
    stubs.add("ecs", "describe_tasks", {"tasks": [{
        "taskArn": a, "lastStatus": "RUNNING",
        "attachments": [{"id": "x", "type": "ElasticNetworkInterface", "status": "ATTACHED",
                         "details": [{"name": "privateIPv4Address", "value": ip}]}]}
        for a, ip in zip(arns, ips)], "failures": []})


def _check(run, stubs, *, groups, front_ips=("10.0.1.25",), cart_ips=("10.0.2.40",),
           front_sgs=(FRONT_SG,), cart_sgs=(CART_SG,), port=None, cart_lb=False, lb=None):
    """Queue check_path's calls: services, (task def for the port), task IPs, (LB), SGs."""
    stubs.add("ecs", "describe_services", services_response(
        service_record("frontend", sgs=front_sgs, with_lb=False)))
    stubs.add("ecs", "describe_services", services_response(
        service_record("cart-api", sgs=cart_sgs, with_lb=cart_lb)))
    if port is None and not cart_lb:
        stubs.add("ecs", "describe_task_definition", task_def("cart-api", 7))
    _running(stubs, front_ips)
    _running(stubs, cart_ips)
    if cart_lb:
        stubs.add("elbv2", "describe_target_groups", {"TargetGroups": [{
            "TargetGroupArn": tg_arn("cart-api"), "TargetGroupName": f"{CLUSTER}-cart-api",
            "Port": 8000, "Protocol": "HTTP", "LoadBalancerArns": [LB_ARN]}]})
        stubs.add("elbv2", "describe_load_balancers", {"LoadBalancers": [{
            "LoadBalancerArn": LB_ARN, "LoadBalancerName": CLUSTER, "Scheme": lb or "internet-facing",
            "SecurityGroups": [ALB_SG]}]})
        stubs.add("elbv2", "describe_listeners", {"Listeners": [{"Port": 80, "Protocol": "HTTP"}]})
    stubs.add("ec2", "describe_security_groups", {"SecurityGroups": groups})
    args = {"from_service": "frontend", "to_service": "cart-api"}
    if port:
        args["port"] = port
    return run("check_path", args)


def test_allowed_via_security_group_reference(run, stubs):
    r = _check(run, stubs, groups=[_sg(FRONT_SG), _sg(CART_SG, ingress=[_perm(groups=[FRONT_SG])])])
    d = r["data"]
    assert d["verdict"] == "allowed" and d["port"] == 8000
    inbound = d["paths"]["direct"]["inbound"]
    assert inbound["allowed"] is True and inbound["rule"]["matched"] == "security group reference"
    assert any("Security groups only" in n for n in r["notes"])


def test_allowed_via_cidr_containing_a_task_ip(run, stubs):
    r = _check(run, stubs, groups=[_sg(FRONT_SG), _sg(CART_SG, ingress=[_perm(cidrs=["10.0.1.0/24"])])])
    inbound = r["data"]["paths"]["direct"]["inbound"]
    assert r["data"]["verdict"] == "allowed"
    assert "10.0.1.0/24 contains a peer task IP" in inbound["rule"]["matched"]


def test_cidr_not_containing_the_source_is_blocked(run, stubs):
    r = _check(run, stubs, groups=[_sg(FRONT_SG), _sg(CART_SG, ingress=[_perm(cidrs=["10.9.0.0/16"])])])
    assert r["data"]["verdict"] == "blocked"


def test_blocked_when_no_rule_allows(run, stubs):
    r = _check(run, stubs, groups=[_sg(FRONT_SG), _sg(CART_SG, ingress=[_perm(groups=[ALB_SG])])])
    direct = r["data"]["paths"]["direct"]
    assert r["data"]["verdict"] == "blocked"
    assert direct["inbound"]["allowed"] is False and direct["outbound"]["allowed"] is True


def test_wrong_port_is_blocked(run, stubs):
    r = _check(run, stubs, port=9000,
               groups=[_sg(FRONT_SG), _sg(CART_SG, ingress=[_perm(port=8000, groups=[FRONT_SG])])])
    assert r["data"]["verdict"] == "blocked" and r["data"]["port"] == 9000


def test_egress_can_block(run, stubs):
    r = _check(run, stubs, groups=[
        _sg(FRONT_SG, egress=[_perm(port=443, cidrs=["0.0.0.0/0"])]),
        _sg(CART_SG, ingress=[_perm(groups=[FRONT_SG])])])
    assert r["data"]["paths"]["direct"]["outbound"]["allowed"] is False
    assert r["data"]["verdict"] == "blocked"


def test_cidr_rule_without_running_tasks_is_unknown(run, stubs):
    r = _check(run, stubs, front_ips=(),
               groups=[_sg(FRONT_SG), _sg(CART_SG, ingress=[_perm(cidrs=["10.0.1.0/24"])])])
    assert r["data"]["verdict"] == "unknown"
    assert any("no running tasks" in n for n in r["notes"])


def test_shopease_shape_direct_blocked_via_internet_facing_lb_unknown(run, stubs):
    """ShopEase: one shared tasks SG, inbound only from the ALB SG; calls go through the
    internet-facing ALB, so they arrive from the NAT's public IP."""
    tasks = _sg(TASKS_SG, ingress=[_perm(groups=[ALB_SG])])
    alb = _sg(ALB_SG, ingress=[_perm(port=80, cidrs=["203.0.113.0/24"])])
    r = _check(run, stubs, front_sgs=(TASKS_SG,), cart_sgs=(TASKS_SG,), cart_lb=True,
               groups=[tasks, alb])
    d = r["data"]
    assert d["paths"]["direct"]["verdict"] == "blocked"
    via = d["paths"]["via_load_balancer"]
    assert via["load_balancer"]["scheme"] == "internet-facing"
    assert via["legs"][0]["verdict"] == "unknown" and "NAT" in via["legs"][0]["detail"]
    assert via["legs"][1]["verdict"] == "allowed"   # ALB SG -> tasks SG on 8000
    assert d["verdict"] == "unknown"


def test_internal_lb_path_allowed(run, stubs):
    tasks = _sg(TASKS_SG, ingress=[_perm(groups=[ALB_SG])])
    alb = _sg(ALB_SG, ingress=[_perm(port=80, groups=[TASKS_SG])])
    r = _check(run, stubs, front_sgs=(TASKS_SG,), cart_sgs=(TASKS_SG,), cart_lb=True,
               lb="internal", groups=[tasks, alb])
    assert r["data"]["paths"]["via_load_balancer"]["verdict"] == "allowed"
    assert r["data"]["verdict"] == "allowed"


def test_describe_security_group_rules(run, stubs):
    stubs.add("ecs", "describe_services", services_response(service_record("cart-api", sgs=[CART_SG])))
    stubs.add("ec2", "describe_security_groups", {"SecurityGroups": [
        _sg(CART_SG, ingress=[_perm(groups=[ALB_SG]), _perm(port=22, cidrs=["10.0.0.0/8"])])]},
        {"GroupIds": [CART_SG]})
    r = run("describe_security_group_rules", {"service": "cart-api"})
    assert [(i["direction"], i["protocol"], i["from_port"]) for i in r["items"]] == [
        ("inbound", "tcp", 8000), ("inbound", "tcp", 22), ("outbound", "all", None)]
    assert r["items"][0]["security_groups"] == [ALB_SG]
    assert r["data"]["security_groups"] == [CART_SG]


def test_describe_rules_no_security_groups(run, stubs):
    stubs.add("ecs", "describe_services", services_response(service_record("cart-api", sgs=())))
    r = run("describe_security_group_rules", {"service": "cart-api"})
    assert r["items"] == [] and "no awsvpc security groups" in r["notes"][0]


def test_check_path_port_clamped(run, stubs):
    r = _check(run, stubs, port=70000,
               groups=[_sg(FRONT_SG), _sg(CART_SG, ingress=[_perm(port=65535, groups=[FRONT_SG])])])
    assert "port clamped from 70000 to 65535" in r["notes"] and r["data"]["verdict"] == "allowed"
