#!/usr/bin/env bash
# Build the 5 ShopEase images and push them to one environment's ECR repositories.
# Run AFTER `terraform apply -var 'shopease_envs=["staging"]'` has created the repositories.
#   ./scripts/push_images.sh staging            # tag defaults to v1.4.2
#   ./scripts/push_images.sh prod v1.4.2
# Needs: aws CLI with credentials, docker, terraform (reads the repository URLs from state).
set -euo pipefail

ENV_NAME="${1:?usage: push_images.sh <prod|staging> [tag]}"
TAG="${2:-v1.4.2}"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
TF_DIR="$HERE/../terraform"

REPOS_JSON="$(terraform -chdir="$TF_DIR" output -json shopease_ecr_repository_urls)"
REGISTRY="$(echo "$REPOS_JSON" | python3 -c "import json,sys; d=json.load(sys.stdin)['$ENV_NAME']; print(next(iter(d.values())).split('/')[0])")"
REGION="$(echo "$REGISTRY" | cut -d. -f4)"

aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$REGISTRY"

declare -A DIRS=(
  [frontend]=frontend [catalog-api]=catalog_api [cart-api]=cart_api
  [checkout-api]=checkout_api [payments-api]=payments_api
)
for SERVICE in "${!DIRS[@]}"; do
  REPO="$(echo "$REPOS_JSON" | python3 -c "import json,sys; print(json.load(sys.stdin)['$ENV_NAME']['$SERVICE'])")"
  echo "==> $SERVICE -> $REPO:$TAG"
  docker build --platform linux/amd64 -f "$HERE/services/${DIRS[$SERVICE]}/Dockerfile" \
    -t "$REPO:$TAG" "$HERE"
  docker push "$REPO:$TAG"
done
echo "Pushed. ECS services pick the images up on their next deployment:"
echo "  aws ecs update-service --cluster shopease-$ENV_NAME --service <name> --force-new-deployment"
