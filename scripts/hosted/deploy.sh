#!/usr/bin/env bash
# Ship a release to the hosted service (docs/runbooks/deploy.md): build, push, migrate as the schema owner, roll out.
#   deploy.sh <image tag>        needs: aws cli (logged in), docker, terraform outputs in deploy/terraform
set -euo pipefail
TAG="${1:?usage: deploy.sh <image tag>}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TF="$ROOT/deploy/terraform"
out() { terraform -chdir="$TF" output -raw "$1"; }
REPO="$(out image_repository)"; CLUSTER="${RL_CLUSTER:-receipt-ledger}"; REGION="${AWS_REGION:-$(aws configure get region)}"
NET="awsvpcConfiguration={subnets=[${RL_SUBNETS:?set RL_SUBNETS=subnet-a,subnet-b}],securityGroups=[${RL_APP_SG:?set RL_APP_SG}],assignPublicIp=DISABLED}"

echo "== build and push $REPO:$TAG"
aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "${REPO%%/*}"
docker buildx build --platform linux/arm64 -t "$REPO:$TAG" --push "$ROOT"

echo "== point the task definitions at the new image"
terraform -chdir="$TF" apply -auto-approve -var "image_tag=$TAG"

echo "== migrate (schema owner), and wait for it"
TASK=$(aws ecs run-task --cluster "$CLUSTER" --launch-type FARGATE --task-definition "$(out migrate_task_definition)" \
  --network-configuration "$NET" --query 'tasks[0].taskArn' --output text)
aws ecs wait tasks-stopped --cluster "$CLUSTER" --tasks "$TASK"
CODE=$(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$TASK" --query 'tasks[0].containers[0].exitCode' --output text)
[ "$CODE" = "0" ] || { echo "migration failed (exit $CODE); nothing rolled out"; exit 1; }

echo "== roll out (tasks only take traffic once /readyz is green)"
aws ecs wait services-stable --cluster "$CLUSTER" --services web worker
echo "Deployed $TAG."
