"""Static checks on ShopEase: blindness words (rule 14), Dockerfiles, docker-compose."""
import re
from pathlib import Path

import pytest
import yaml

from shopease.common.config import MissingConfig
from shopease.services.cart_api.app import create_app as cart_app
from shopease.services.catalog_api.app import create_app as catalog_app
from shopease.services.checkout_api.app import create_app as checkout_app
from shopease.services.frontend.app import create_app as frontend_app
from shopease.services.payments_api.app import create_app as payments_app
from tests.shopease.conftest import APPROVE_CARD, DECLINE_CARD, Shop

ROOT = Path(__file__).resolve().parents[2]
SHOP = ROOT / "shopease"
SERVICES = {
    "frontend": ("frontend", frontend_app),
    "catalog-api": ("catalog_api", catalog_app),
    "cart-api": ("cart_api", cart_app),
    "checkout-api": ("checkout_api", checkout_app),
    "payments-api": ("payments_api", payments_app),
}

# Rule 14: nothing the agent can see may hint at an injected problem.
FORBIDDEN = {"bad", "badly", "broken", "chaos", "fault", "faults", "faulty",
             "test", "tests", "tested", "testing"}
ALLOWED_PHRASES = (
    # Required by the remediate IAM role's tag condition (PROJECT_CONTEXT_V2 section 7).
    "chaos-pilot:managed",
    # Docker Compose's own healthcheck key, not a name we chose.
    'test: ["CMD"',
)
TOKEN = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])")


def forbidden_words(text: str) -> set[str]:
    for phrase in ALLOWED_PHRASES:
        text = text.replace(phrase, "")
    return {t.lower() for t in TOKEN.findall(text)} & FORBIDDEN


def test_the_word_check_itself():
    assert forbidden_words("TestClient") == {"test"}
    assert forbidden_words("chaos_pilot BAD_THING faulty") == {"chaos", "bad", "faulty"}
    assert forbidden_words("default latest contest fastest attestation") == set()
    assert forbidden_words('tags = {"chaos-pilot:managed" = "true"}') == set()


def scanned_files():
    patterns = ["__init__.py", "common/**/*", "services/**/*", "loadgen/*", "scripts/*",
                "docker-compose.yml", "Makefile", ".dockerignore"]
    files = {p for pattern in patterns for p in SHOP.glob(pattern)
             if p.is_file() and "__pycache__" not in p.parts and "results" not in p.parts}
    files |= set((ROOT / "terraform" / "shopease").glob("*.tf"))
    files |= set((ROOT / "terraform" / "budget").glob("*.tf"))
    return sorted(files)


def test_scan_covers_every_service_and_infra_file():
    names = {p.relative_to(ROOT).as_posix() for p in scanned_files()}
    for _, (pkg, _) in SERVICES.items():
        assert f"shopease/services/{pkg}/app.py" in names
        assert f"shopease/services/{pkg}/Dockerfile" in names
    assert "shopease/docker-compose.yml" in names
    assert "shopease/loadgen/locustfile.py" in names
    assert "terraform/shopease/main.tf" in names


@pytest.mark.parametrize("path", scanned_files(), ids=lambda p: p.relative_to(ROOT).as_posix())
def test_no_forbidden_words_in_service_infra_or_config_files(path):
    text = path.read_text(encoding="utf-8")
    assert forbidden_words(text) == set(), path.relative_to(ROOT).as_posix()


def test_no_forbidden_words_in_paths():
    for path in scanned_files():
        assert forbidden_words(path.relative_to(SHOP.parent).as_posix()) == set(), path


def test_no_forbidden_words_in_runtime_logs_or_pages():
    shop = Shop()
    browser = shop.browser()
    pages = [browser.get(p).text for p in ("/", "/products", "/products/p-1001", "/nope")]
    browser.post("/cart/add", data={"product_id": "p-1001"})
    pages.append(browser.post("/checkout", data={"card_number": DECLINE_CARD}).text)
    pages.append(browser.post("/checkout", data={"card_number": APPROVE_CARD},
                              follow_redirects=True).text)
    shop.transport.routes["checkout"] = "down"
    browser.post("/cart/add", data={"product_id": "p-1001"})
    pages.append(browser.post("/checkout", data={"card_number": APPROVE_CARD}).text)
    logs = "".join(stream.getvalue() for stream in shop.logs.values())
    assert logs.count("\n") > 10
    assert forbidden_words(logs) == set()
    assert forbidden_words("".join(pages)) == set()


# ------------------------------------------------------------------ docker-compose

def compose():
    return yaml.safe_load((SHOP / "docker-compose.yml").read_text())


def test_compose_has_five_services_plus_optional_loadgen():
    services = compose()["services"]
    assert set(services) == set(SERVICES) | {"loadgen"}
    assert services["loadgen"]["profiles"] == ["loadgen"]
    for name in SERVICES:
        assert "profiles" not in services[name]


def test_compose_frontend_is_on_localhost_8080_only():
    services = compose()["services"]
    assert services["frontend"]["ports"] == ["127.0.0.1:8080:8000"]
    for name in set(SERVICES) - {"frontend"}:
        assert "ports" not in services[name]


@pytest.mark.parametrize("name", sorted(SERVICES))
def test_compose_service_has_healthcheck_image_and_version(name):
    service = compose()["services"][name]
    assert "/health/live" in " ".join(service["healthcheck"]["test"])
    assert service["image"] == f"shopease/{name}:v1.4.2"
    assert re.fullmatch(r"v\d+\.\d+\.\d+", service["environment"]["SERVICE_VERSION"])
    assert service["build"]["dockerfile"] == f"services/{SERVICES[name][0]}/Dockerfile"


def test_compose_depends_on_waits_for_healthy_dependencies():
    services = compose()["services"]
    assert services["frontend"]["depends_on"] == {
        dep: {"condition": "service_healthy"} for dep in ("catalog-api", "cart-api",
                                                         "checkout-api")
    }
    assert services["checkout-api"]["depends_on"] == {
        dep: {"condition": "service_healthy"} for dep in ("cart-api", "payments-api")
    }
    assert services["loadgen"]["depends_on"] == {"frontend": {"condition": "service_healthy"}}


@pytest.mark.parametrize("name", sorted(SERVICES))
def test_compose_env_is_enough_for_each_service_to_start(name):
    service_env = {k: str(v) for k, v in compose()["services"][name]["environment"].items()}
    service_env["NOISE_INTERVAL_S"] = "0"
    _, factory = SERVICES[name]
    factory(service_env)  # raises MissingConfig if a required variable is missing
    for key, value in service_env.items():
        if key.endswith("_URL"):
            host = re.match(r"http://([a-z-]+):8000$", value).group(1)
            assert host in SERVICES


def test_missing_compose_variable_would_fail_fast():
    service_env = {k: str(v) for k, v in compose()["services"]["frontend"]["environment"].items()}
    del service_env["CHECKOUT_URL"]
    with pytest.raises(MissingConfig):
        frontend_app({**service_env, "NOISE_INTERVAL_S": "0"})


# ------------------------------------------------------------------ Dockerfiles

@pytest.mark.parametrize("name", sorted(SERVICES))
def test_dockerfile_is_slim_python_non_root_and_runs_the_service(name):
    pkg = SERVICES[name][0]
    text = (SHOP / "services" / pkg / "Dockerfile").read_text()
    assert "ARG BASE_IMAGE=python:3.11-slim" in text
    assert "FROM ${BASE_IMAGE}" in text
    user = re.findall(r"^USER (\S+)$", text, re.M)
    assert user == ["shop"]
    assert text.index("USER shop") < text.index("CMD")
    assert "useradd --create-home --uid 10001 shop" in text
    assert "COPY common shopease/common" in text
    assert f"shopease.services.{pkg}.app:create_app" in text and '"--factory"' in text
    assert (SHOP / "services" / pkg / "requirements.txt").exists()


def test_loadgen_dockerfile_is_non_root():
    text = (SHOP / "loadgen" / "Dockerfile").read_text()
    assert "ARG BASE_IMAGE=python:3.11-slim" in text
    assert "USER shopper" in text
    assert "locust==" in (SHOP / "loadgen" / "requirements.txt").read_text()


@pytest.mark.parametrize("name", sorted(SERVICES))
def test_service_requirements_match_the_repo_pins(name):
    repo = dict(line.split("==") for line in (ROOT / "requirements.txt").read_text().split()
                if "==" in line and not line.startswith("#"))
    repo = {k.split("[")[0].lower(): v for k, v in repo.items()}
    pkg = SERVICES[name][0]
    for line in (SHOP / "services" / pkg / "requirements.txt").read_text().splitlines():
        if "==" in line:
            dist, version = line.split("==")
            if dist.lower() in repo:
                assert repo[dist.lower()] == version, (pkg, dist)
