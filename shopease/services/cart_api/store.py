"""Cart storage: in-memory (local) or DynamoDB on-demand (AWS, when CART_TABLE is set).

A cart is {product_id: {"product_id", "name", "price_cents", "quantity"}}.
DynamoDB layout: partition key session_id (S); items_json (S); expires_at (N, TTL epoch).
"""
import json
import threading
import time
from typing import Protocol

CART_TTL_SECONDS = 7 * 24 * 3600


class CartStore(Protocol):
    def get(self, session_id: str) -> dict[str, dict]: ...
    def put(self, session_id: str, items: dict[str, dict]) -> None: ...
    def delete(self, session_id: str) -> None: ...
    def ping(self) -> str | None: ...  # None if healthy, else a reason


class MemoryCartStore:
    def __init__(self):
        self._carts: dict[str, dict[str, dict]] = {}
        self._lock = threading.Lock()

    def get(self, session_id):
        with self._lock:
            return {k: dict(v) for k, v in self._carts.get(session_id, {}).items()}

    def put(self, session_id, items):
        with self._lock:
            self._carts[session_id] = {k: dict(v) for k, v in items.items()}

    def delete(self, session_id):
        with self._lock:
            self._carts.pop(session_id, None)

    def ping(self):
        return None


class DynamoCartStore:
    def __init__(self, table: str, client):
        self.table = table
        self.client = client

    def get(self, session_id):
        response = self.client.get_item(
            TableName=self.table,
            Key={"session_id": {"S": session_id}},
            ConsistentRead=True,
        )
        item = response.get("Item")
        return json.loads(item["items_json"]["S"]) if item else {}

    def put(self, session_id, items):
        self.client.put_item(
            TableName=self.table,
            Item={
                "session_id": {"S": session_id},
                "items_json": {"S": json.dumps(items, separators=(",", ":"))},
                "expires_at": {"N": str(int(time.time()) + CART_TTL_SECONDS)},
            },
        )

    def delete(self, session_id):
        self.client.delete_item(TableName=self.table, Key={"session_id": {"S": session_id}})

    def ping(self):
        try:
            status = self.client.describe_table(TableName=self.table)["Table"]["TableStatus"]
        except Exception as exc:  # noqa: BLE001 - any failure means unhealthy
            return f"{type(exc).__name__}: {exc}"
        return None if status == "ACTIVE" else f"table status {status}"


def make_dynamo_client(region: str | None, timeout_s: float):
    import boto3
    from botocore.config import Config

    return boto3.client(
        "dynamodb",
        region_name=region,
        config=Config(
            connect_timeout=timeout_s,
            read_timeout=timeout_s,
            retries={"mode": "standard", "max_attempts": 2},
        ),
    )
