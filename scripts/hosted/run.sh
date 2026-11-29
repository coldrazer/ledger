#!/usr/bin/env bash
# Run one `rl` command on the hosted service as a one-off task (docs/runbooks):
#   run.sh app   rl jobs replay --all --kind read        (the app's own connection)
#   run.sh owner rl flags set ocr_fallback on --all      (the schema owner's: --all switches, pauses for everyone)
set -euo pipefail
WHO="${1:?usage: run.sh app|owner rl <command...>}"; shift
[ "${1:-}" = "rl" ] && shift
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CLUSTER="${RL_CLUSTER:-receipt-ledger}"
case "$WHO" in
  owner) TD="$(terraform -chdir="$ROOT/deploy/terraform" output -raw migrate_task_definition)"; NAME=migrate ;;
  app)   TD="receipt-ledger-worker"; NAME=worker ;;
  *)     echo "app or owner"; exit 2 ;;
esac
CMD=$(python3 -c 'import json,sys; print(json.dumps(["python","-m","receipt_ledger"]+sys.argv[1:]))' "$@")
NET="awsvpcConfiguration={subnets=[${RL_SUBNETS:?set RL_SUBNETS}],securityGroups=[${RL_APP_SG:?set RL_APP_SG}],assignPublicIp=DISABLED}"
TASK=$(aws ecs run-task --cluster "$CLUSTER" --launch-type FARGATE --task-definition "$TD" --network-configuration "$NET" \
  --overrides "{\"containerOverrides\":[{\"name\":\"$NAME\",\"command\":$CMD}]}" --query 'tasks[0].taskArn' --output text)
echo "started $TASK; waiting"
aws ecs wait tasks-stopped --cluster "$CLUSTER" --tasks "$TASK"
aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$TASK" --query 'tasks[0].containers[0].exitCode' --output text
