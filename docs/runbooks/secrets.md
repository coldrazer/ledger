# Rotating a secret

All secrets live in AWS Secrets Manager (deploy/terraform/secrets.tf) and reach tasks as environment variables; a
rotation takes effect when tasks restart (`aws ecs update-service --force-new-deployment`).

| Secret | How |
|---|---|
| App database password | Change the `rl_app` password, update the secret, redeploy. |
| Schema owner password | Same, for `rl_owner`; only migration and drill tasks use it. |
| Gemini key (`GEMINI_API_KEY`) | Create a new key, update the secret, redeploy, then delete the old key. |
| Download-link key (`RL_DOWNLOAD_SECRET`) | Update and redeploy; links already handed out stop working (they last 5 minutes). |
| Metrics token (`RL_METRICS_TOKEN`) | Update the secret and the scraper's config together. |
| An organization's inbound signing secret | Their owner: Settings → Inbound email → Rotate. |
