# ShopEase

A small, fake e-commerce shop: the stage that Chaos-Pilot v2 investigates. Five tiny FastAPI
services plus simulated customers. Nothing is for sale and no real payment is taken.

> **Cost warning (AWS only).** Running ShopEase on AWS costs real money: per environment,
> 1 ALB, 5 Fargate Spot tasks, CloudWatch Logs, a DynamoDB table and ECR storage. With both
> `prod` and `staging` up this can come to a few dollars a day. The shared NAT instance from
> `terraform/` adds its own hourly cost. Create the $5 budget alarm, and run
> `terraform destroy` at the end of every session. Local mode (Docker) is free.

## Services

| Service | Port (container) | Does | Calls |
|---|---|---|---|
| `frontend` | 8000, published on `127.0.0.1:8080` | Server-rendered pages: home, products, product, cart, checkout, order confirmation. Friendly error pages. | catalog-api, cart-api, checkout-api |
| `catalog-api` | 8000 | 12 products from `services/catalog_api/products.json` | none |
| `cart-api` | 8000 | Cart per session id. In memory locally; DynamoDB when `CART_TABLE` is set | DynamoDB (AWS only) |
| `checkout-api` | 8000 | Creates an order: reads the cart, charges payment, clears the cart | cart-api, payments-api |
| `payments-api` | 8000 | Simulated payment provider, 50–150 ms latency | `PAYMENT_PROVIDER_URL` if set |

API routes live under `/api/<name>/` (for example `GET /api/catalog/products`), so one ALB
can route them by path. Every service has:

- `GET /health/live`: the process is up. Compose and the ALB use it.
- `GET /api/<name>/health/live`: the same answer, reachable through the ALB path rule.
- `GET /health`: real dependency checks. It returns 503 with per-dependency detail when
  something is down.

Shared code lives in `common/` and is copied into every image:
- JSON logs on stdout with `ts`, `level`, `service`, `version`, `request_id`, `route`,
  `method`, `status`, `latency_ms`, `error` and `msg`.
- `X-Request-ID` propagation across services.
- Env-only config that fails fast.
- Harmless background log lines: deprecation warnings, and crawler 404s in the frontend.

## Run locally (Ubuntu, Docker)

```bash
cd shopease
make up        # = docker compose up -d --build --wait   (first build takes a minute or two)
# open http://localhost:8080
make smoke     # places one real order through the frontend, prints the order id
make logs      # follow the JSON logs
make down      # stop everything (carts and orders are in memory and are lost)
```

To pay, use any card number that passes the Luhn check, for example `4242 4242 4242 4242`.
A card ending in `0002` (such as `4000 0000 0000 0002`) is always declined, which shows the
"payment declined" message.

## Environment variables

Config comes only from env vars. A missing required variable logs one JSON error line and
the service exits at startup.

| Variable | Used by | Default |
|---|---|---|
| `CATALOG_URL`, `CART_URL`, `CHECKOUT_URL` | frontend | **required** |
| `CART_URL`, `PAYMENTS_URL` | checkout-api | **required** |
| `SERVICE_VERSION` | all | `v1.4.2` |
| `TIMEOUT_MS` | all (outgoing calls) | `2000` |
| `NOISE_INTERVAL_S` | all (background log lines; `0` = off) | `45` |
| `FEATURE_*` | all; `FEATURE_RECOMMENDATIONS=true` shows related products | off |
| `CART_TABLE`, `AWS_REGION` | cart-api | unset = in memory |
| `PAYMENT_PROVIDER_URL` | payments-api | unset = built-in simulated provider |
| `PAYMENT_LATENCY_MS_MIN` / `_MAX` | payments-api | `50` / `150` |
| `PAYMENT_MAX_AMOUNT_CENTS` | payments-api | `500000` |
| `CATALOG_DATA` | catalog-api | bundled `products.json` |

## Simulated customers (Locust)

`loadgen/locustfile.py` runs this journey: home → product list → product → add to cart →
checkout (60% of shoppers) → place order. 5% of shoppers use a card that gets declined.
A low-weight crawler user probes paths that don't exist, which produces harmless 404s.

```bash
make up
make loadgen-steady              # 3 shoppers, ~5 requests/s, 60 s (DURATION=5m to change)
make loadgen-peak                # 30 fast shoppers
# or directly:
LOADGEN_MODE=steady LOADGEN_DURATION=60s \
  docker compose --profile loadgen run --rm --no-deps --user "$(id -u):$(id -g)" loadgen
cat loadgen/results/summary.json
```

`--no-deps` matters: without it, Compose would restart any service you stopped on purpose.

The summary counts **customer-visible failures**: a 5xx, a timeout or connection error, or
the shop's error page. A declined card is not a failure. Counts are kept per step, next to
orders placed and failed checkouts, for example:
`{"requests": 288, "orders_placed": 29, "failed_checkouts": 0, ...}`.

## Tests

The tests live in `tests/shopease/` and run with the main suite from the repo root:

```bash
env -u PYTHONPATH PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest -q tests/shopease
```

They wire the five real apps together in-process; no network or Docker is needed. They
also include a static check that no service file, image name, env value, log line or
Terraform file contains words that would hint at an injected problem (Chaos-Pilot rule 14).

## Deploy to AWS (owner only; costs money)

The Terraform module `terraform/shopease/` runs once per environment, and the root
configuration calls it only for the environments you list. Each environment gets:
- an ECR repository per service;
- an ECS Fargate Spot cluster with one 256 CPU / 512 MB task per service;
- an ALB that sends `/api/<name>/*` to each API (only from the NAT instance's IP) and
  everything else to the frontend;
- target groups with health checks;
- a CloudWatch log group per service (7 days), with every task logging through `awslogs`;
- a DynamoDB on-demand cart table.

All of it is tagged `env`, `app=shopease` and `chaos-pilot:managed=true`.

```bash
cd terraform
terraform init
terraform apply -var 'shopease_envs=["staging"]' -var 'budget_alert_email=you@example.com'
cd ../shopease && ./scripts/push_images.sh staging          # build + push the 5 images
aws ecs update-service --cluster shopease-staging --service frontend --force-new-deployment
# ...repeat for the other services, or wait: ECS retries until the images exist
terraform -chdir=../terraform output shopease_urls          # open the URL
# when done:
terraform -chdir=../terraform destroy -var 'shopease_envs=["staging"]'
```

Notes:
- Services call each other through the ALB, and that traffic leaves via the NAT instance.
  If the NAT instance is replaced, its public IP changes. Apply again so the `/api/*` rules
  allow the new IP.
- The deployment circuit breaker is deliberately off, so a failed deployment stays visible
  instead of being rolled back silently.
- ECR repositories are per environment and `force_delete` is on, so `destroy` removes the
  images too.
