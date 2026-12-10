# v2 M2 report: ShopEase workload

Date: 2026-12-05. Branch `v2/m2-shopease`. Nothing has been committed. Nothing touched AWS or
an LLM. `chaos_pilot/` and `app/` were not changed.

## 1. Tests

| | Count |
|---|---|
| Baseline (before M2) | **552 passed** |
| Final | **741 passed**, 0 failed (189 new, in `tests/shopease/`) |

Command: `env -u PYTHONPATH PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest -q`

What the new tests cover:
- One unit-test file per service. Dependencies are wired in-process through an httpx
  transport, and a dependency can be made down or slow.
- Checkout: an approved payment, a declined payment (the cart is kept), an empty cart, and
  cart or payments being down.
- JSON log fields, and the request id carried across all hops.
- Fail-fast when a required env var is missing, for every service.
- `/health` returns 503 when each dependency is down.
- The frontend shows the friendly error page when checkout-api is down.
- Rule 14: a static scan of every service, loadgen, compose, Makefile and Terraform file
  for forbidden words, plus a scan of the logs and pages produced at runtime.
- Compose structure, Dockerfiles (non-root, slim base) and requirement pins.
- The Terraform module (static): every task definition uses `awslogs`, 7-day retention, tags
  on every resource, ALB rules, smallest Spot tasks, nothing created by default in root.

## 2. Docker (Docker was available; all run on this machine)

- `docker compose up -d --build --wait`: all 5 services healthy; containers run as
  `uid=10001(shop)`.
- `make smoke`: `OK order placed: ord_29c4f0fdfea9 (p-1001)`. An earlier run placed
  `ord_358b3bed3d8a`.
- Deep health: frontend → catalog/cart/checkout ok; checkout → cart/payments ok.
- **Loadgen, 60 s steady** (`make loadgen-steady DURATION=60s`):
  - 59.8 s, 50 journeys, **274 requests (4.59/s)**;
  - checkouts: 24 attempted, **23 approved**, 1 declined (expected), **0 failed**;
  - **0 customer-visible failures**;
  - p50 12 ms overall, `place_order` p50 110 ms (it includes the 50–150 ms payment delay).
  - An earlier 60 s run had 288 requests, 29 orders, 2 declines and 0 failures.
- **Failure check** (extra): with checkout-api stopped, a 20 s run counted 9/9
  `place_order` attempts as customer-visible failures. The frontend showed the friendly
  503 page, and its `/health` returned 503 while `/health/live` returned 200.
  - The first attempt was invalid: `compose run` restarted the stopped service as a
    dependency. The loadgen targets now use `--no-deps`.
- Background log lines (deprecation warnings) appeared in the logs as intended.
- `docker compose down`: all containers and the network are removed. The local images
  `shopease/*:v1.4.2` (~215–273 MB each) are kept in the Docker cache.

## 3. Terraform (fmt / init -backend=false / validate only)

| Directory | fmt -check | init -backend=false | validate |
|---|---|---|---|
| `terraform/shopease` | ok | ok | `Success! The configuration is valid.` |
| `terraform/budget` | ok | ok | `Success! The configuration is valid.` |
| `terraform/` (root, with both modules wired) | ok (`-recursive`) | ok | `Success! The configuration is valid.` |

- No plan and no apply were run.
- The child-module `.terraform/` folders and lock files from init were deleted.
- The root lock file is unchanged; it already pinned the aws provider.

## 4. Files

**Changed:**
- `.gitignore`: adds `shopease/loadgen/results/`.
- `requirements-dev.txt`: adds `jinja2==3.1.6`.
- `decisions.txt`: new top entry.
- `progress.md`: M2 section and test count.

**New:**
- `shopease/`:
  - `__init__.py`, `README.md`, `Makefile`, `docker-compose.yml`, `.dockerignore`
  - `common/`: `__init__.py`, `config.py`, `logs.py`, `http.py`, `health.py`, `noise.py`,
    `service.py`
  - `services/__init__.py`
  - `services/catalog_api/`: `__init__.py`, `app.py`, `products.json`, `requirements.txt`,
    `Dockerfile`
  - `services/cart_api/`: `__init__.py`, `app.py`, `store.py`, `requirements.txt`,
    `Dockerfile`
  - `services/checkout_api/`: `__init__.py`, `app.py`, `requirements.txt`, `Dockerfile`
  - `services/payments_api/`: `__init__.py`, `app.py`, `requirements.txt`, `Dockerfile`
  - `services/frontend/`: `__init__.py`, `app.py`, `requirements.txt`, `Dockerfile`, and
    `templates/` (`base`, `home`, `products`, `product`, `cart`, `checkout`, `order`,
    `error`, `not_found` `.html`)
  - `loadgen/`: `journey.py`, `locustfile.py`, `entrypoint.sh`, `requirements.txt`,
    `Dockerfile`
  - `scripts/`: `smoke_order.py`, `push_images.sh`
- `terraform/shopease/`: `versions.tf`, `variables.tf`, `main.tf`, `iam.tf`, `alb.tf`,
  `ecs.tf`, `outputs.tf`
- `terraform/budget/main.tf`, `terraform/shopease.tf`, `terraform/budget.tf`
- `tests/shopease/`: `__init__.py`, `conftest.py`, `test_common.py`, `test_services.py`,
  `test_frontend.py`, `test_loadgen.py`, `test_static.py`, `test_terraform.py`
- `docs/v2/M2_REPORT.md` (this file)

## 5. Choices I made on my own

1. **Target group health check uses `/health/live`, not `/health`.** With the deep check,
   one dependency outage would mark every caller unhealthy and ECS would replace healthy
   tasks, which turns one failure into a cascade. `/health` still exists as the deep check,
   and the `health_check_path` variable can switch to it.
2. **Services call each other through the ALB**, so there is no Cloud Map or service
   discovery to build. The `/api/<name>/*` rules require `source_ip = <NAT instance public
   IP>/32`. Anyone else who hits `/api/...` gets the frontend's 404 page, so the APIs are
   not public. To make that work, each API also answers `/api/<name>/health/live`, and the
   dependency checks use that path. **If the NAT instance is replaced, re-apply.**
3. **API routes live under `/api/<name>/`**, so a single ALB can route by path.
4. **ECR repositories are per environment** (`shopease-<env>/<svc>`) with `force_delete`,
   so `destroy` cleans them up. A lifecycle rule keeps 5 images.
5. **Each environment gets its own ECS cluster**, with FARGATE and FARGATE_SPOT providers.
   Spot is the default.
6. **The deployment circuit breaker is off**, so a failed deployment stays visible instead
   of being rolled back silently.
7. **Container Insights is off** to save cost.
8. **Nothing is created by default in root.** `shopease_envs` defaults to `[]`. The budget is
   created only when `budget_alert_email` is set, because a Budgets alarm needs a
   destination. The budget name is `aws-monthly-limit`.
9. **cart-api has its own task role**, with Get/Put/Delete/DescribeTable on its table only.
   The other services have no task role.
10. **Version and tags.** Image tag and `SERVICE_VERSION` are `v1.4.2`.
    `NOISE_INTERVAL_S=45` controls the background log lines (0 turns them off).
11. **Rule 14 scan.** The only allowed phrases are the `chaos-pilot:managed` tag and the
    Compose healthcheck key `test: ["CMD"`. To stay inside the scan, the Locust hooks use
    `events.init`/`events.quitting` instead of `test_start`/`test_stop`. "Chaos-Pilot"
    was removed from ShopEase comments and the budget name.
12. **Templates.** Jinja2 was installed into `.venv` and pinned in `requirements-dev.txt`.
    There is no `python-multipart`; the frontend parses its two small forms itself.
13. **Payments.** Card numbers are Luhn-checked. A card ending in `0002` is always
    declined. Amounts over $5,000 are declined. Card numbers are never logged.
14. **Loadgen.** Make targets run with `--no-deps` and as your uid, so results files are not
    owned by root. 60% of shoppers check out and 5% of them use the decline card.
15. **Image pushing.** `scripts/push_images.sh` exists for you to use. I did not run it.

## 6. Skipped or uncertain

- **AWS path never exercised.** That covers ALB routing, the `source_ip` rule, the DynamoDB
  store against the real service (it is unit-tested with a stubbed client), the awslogs
  output and Spot placement. All of it is validated only, never planned.
- **NAT instance capacity.** All service-to-service traffic loops out through the NAT
  instance and back in through the ALB. This is fine at demo load, but it costs a little
  latency and NAT data.
- **ECS can start before the images exist.** If `apply` runs before images are pushed,
  tasks fail to pull until the push. Run `force-new-deployment`, or simply wait.
- **Orders are kept in checkout-api memory.** A restart loses order pages; the carts are
  durable in DynamoDB.
- **Destroy was not tested.** `destroy` of a fresh apply is expected to be clean
  (`force_delete`, no deletion protection), but it was not run.
- **The brief says target groups should check `/health`.** I used `/health/live`, as
  described in choice 1 above. Easy to flip.

### Restructure plan for root Terraform (later, not done)

Today the root holds the existing test workload, VPC, NAT instance and other resources
side by side, and ShopEase is added alongside them. A later milestone could:
1. Move the VPC, subnets and NAT into a `network` module, using `moved {}` blocks so
   nothing is recreated.
2. Move the old test workload into its own module, or delete it once ShopEase replaces it.
3. Have `shopease` and `budget` consume the `network` module's outputs.
4. Split state, or use workspaces, per env so `staging` can be destroyed without touching
   `prod`.
5. Optionally replace the ALB loop-back with Service Connect or Cloud Map, which would let
   the `source_ip` rule go away.

## 7. Open the shop in a browser on Ubuntu and place an order

```bash
cd ~/chaos-pilot/shopease
make up                       # builds and starts the 5 services, waits until healthy
xdg-open http://localhost:8080   # or open it in any browser
```
1. Click a product, for example **Ceramic Pour-Over Set**, then **Add to cart**.
2. Open the **Cart** and click **Go to checkout**.
3. Enter any email and card **4242 4242 4242 4242**, then click **Pay $38.00**.
4. You should see "Thank you! Your order is confirmed." with an order id.
5. Optional: card **4000 0000 0000 0002** shows the payment-declined message.
6. Optional: `docker compose stop checkout-api` and try to pay. You get the friendly error
   page. Then run `docker compose start checkout-api`.

Afterwards: `make smoke` places an order from the terminal, `make loadgen-steady` runs the
simulated customers, and `make down` stops everything.

## 8. Suggested commits (not run)

1. `feat(shopease): add shared service library (config, JSON logs, request ids, health)`
   - `shopease/__init__.py`, `shopease/common/`, `shopease/services/__init__.py`,
     `tests/shopease/__init__.py`, `tests/shopease/conftest.py`,
     `tests/shopease/test_common.py`, `requirements-dev.txt`
2. `feat(shopease): add frontend, catalog, cart, checkout and payments services`
   - `shopease/services/*/` (app, store, templates, products.json, requirements,
     Dockerfiles), `shopease/.dockerignore`, `tests/shopease/test_services.py`,
     `tests/shopease/test_frontend.py`
3. `feat(shopease): add Locust loadgen, docker compose, Makefile and smoke order`
   - `shopease/loadgen/`, `shopease/docker-compose.yml`, `shopease/Makefile`,
     `shopease/scripts/`, `.gitignore`, `tests/shopease/test_loadgen.py`,
     `tests/shopease/test_static.py`
4. `feat(terraform): add per-env ShopEase module and $5 budget alarm`
   - `terraform/shopease/`, `terraform/budget/`, `terraform/shopease.tf`,
     `terraform/budget.tf`, `tests/shopease/test_terraform.py`
5. `docs(v2): ShopEase README, M2 report, decisions and progress`
   - `shopease/README.md`, `docs/v2/M2_REPORT.md`, `decisions.txt`, `progress.md`

Commits 1–3 depend on each other for the tests to pass, and the static test in commit 3 also
scans the Terraform files. Run the suite after commit 4, or squash 1–4 into one commit if you
want every commit green.
