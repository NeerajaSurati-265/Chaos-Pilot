import boto3
from botocore.config import Config

# Bounded so a hung AWS call fails the step instead of blocking the pipeline.
AWS_CONFIG = Config(
    connect_timeout=5, read_timeout=15, retries={"max_attempts": 3, "mode": "standard"}
)

# Same default as terraform/variables.tf, so a machine with no AWS config still starts.
DEFAULT_REGION = "ap-south-1"


def resolved_region() -> str:
    """Region from AWS_REGION / AWS_DEFAULT_REGION / the AWS profile, else DEFAULT_REGION."""
    return boto3.Session().region_name or DEFAULT_REGION


def make_client(service_name: str, region_name: str | None = None):
    """The only place the app creates boto3 clients."""
    return boto3.client(
        service_name, region_name=region_name or resolved_region(), config=AWS_CONFIG
    )
