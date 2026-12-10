"""ShopEase-shaped AWS responses for the evidence tests (neutral names and versions)."""
from datetime import timedelta

from tests.evidence.conftest import CLUSTER, END, REGION

ACCOUNT = "123456789012"
CLUSTER_ARN = f"arn:aws:ecs:{REGION}:{ACCOUNT}:cluster/{CLUSTER}"
TASKS_SG = "sg-0tasks0000000001"
ALB_SG = "sg-0alb000000000001"
LB_ARN = f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:loadbalancer/app/{CLUSTER}/50dc6c495c0c9188"


def family(service: str) -> str:
    return f"{CLUSTER}-{service}"


def td_arn(service: str, rev: int) -> str:
    return f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{family(service)}:{rev}"


def tg_arn(service: str) -> str:
    return (f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:targetgroup/"
            f"{CLUSTER}-{service}/73e2d6bc24d8a067")


def service_record(name: str, *, rev: int = 7, running: int = 2, desired: int = 2,
                   events=(), deployments=None, sgs=(TASKS_SG,), with_lb: bool = True) -> dict:
    record = {
        "serviceArn": f"arn:aws:ecs:{REGION}:{ACCOUNT}:service/{CLUSTER}/{name}",
        "serviceName": name,
        "clusterArn": CLUSTER_ARN,
        "status": "ACTIVE",
        "desiredCount": desired,
        "runningCount": running,
        "pendingCount": 0,
        "launchType": "FARGATE",
        "taskDefinition": td_arn(name, rev),
        "deployments": deployments if deployments is not None else [{
            "id": "ecs-svc/1111111111111111111", "status": "PRIMARY",
            "taskDefinition": td_arn(name, rev), "desiredCount": desired,
            "runningCount": running, "pendingCount": 0, "failedTasks": 0,
            "createdAt": END - timedelta(hours=5), "updatedAt": END - timedelta(hours=5),
            "rolloutState": "COMPLETED", "rolloutStateReason": "ECS deployment completed.",
        }],
        "events": [{"id": f"e{i}", "createdAt": t, "message": m} for i, (t, m) in enumerate(events)],
        "networkConfiguration": {"awsvpcConfiguration": {
            "subnets": ["subnet-0aaa"], "securityGroups": list(sgs), "assignPublicIp": "DISABLED"}},
    }
    if with_lb:
        record["loadBalancers"] = [{"targetGroupArn": tg_arn(name), "containerName": name,
                                    "containerPort": 8000}]
    return record


def services_response(*records) -> dict:
    return {"services": list(records), "failures": []}


def container(name: str, *, image: str = None, env: dict | None = None, memory: int | None = None,
              health: dict | None = None, ports=(8000,), log_group: str | None = "default",
              secrets=()) -> dict:
    c = {
        "name": name,
        "image": image or f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/{CLUSTER}/{name}:v1.4.2",
        "essential": True,
        "portMappings": [{"containerPort": p, "protocol": "tcp"} for p in ports],
        "environment": [{"name": k, "value": v} for k, v in (env or {}).items()],
        "secrets": [{"name": s, "valueFrom": f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter/{s}"}
                    for s in secrets],
    }
    if memory is not None:
        c["memory"] = memory
    if health is not None:
        c["healthCheck"] = health
    if log_group is not None:
        c["logConfiguration"] = {"logDriver": "awslogs", "options": {
            "awslogs-group": f"/shopease/staging/{name}" if log_group == "default" else log_group,
            "awslogs-region": REGION, "awslogs-stream-prefix": name}}
    return c


def task_def(service: str, rev: int, *, cpu="256", memory="512", **container_kwargs) -> dict:
    return {"taskDefinition": {
        "taskDefinitionArn": td_arn(service, rev),
        "family": family(service),
        "revision": rev,
        "cpu": cpu,
        "memory": memory,
        "networkMode": "awsvpc",
        "containerDefinitions": [container(service, **container_kwargs)],
    }}
