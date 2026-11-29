# Account email isn't arriving

People sign up, reset passwords and accept invitations through emailed links, so when mail stops, nobody new can
get in. Existing sessions keep working.

## Look

Every message is written to the `outbox` table before it is sent; a failure is recorded on its row.

```sql
-- the last hour: how many went, how many failed and why (schema owner's connection)
SELECT count(*) FILTER (WHERE sent_at IS NOT NULL) AS sent, count(*) FILTER (WHERE error IS NOT NULL) AS failed,
       max(error) AS an_error
FROM outbox WHERE created_at > to_char(now() - interval '1 hour', 'YYYY-MM-DD"T"HH24:MI:SS');
```

## Common causes

| The error says | Do |
|---|---|
| `MessageRejected ... not verified` | The SES identity isn't verified yet, or the account is still in the SES sandbox (it only delivers to verified addresses). Add the `mail_dkim_records` Terraform output to DNS; request SES production access. |
| `AccessDenied ... ses:SendEmail` | `RL_MAIL_FROM` doesn't match the identity the task role may send from (`no-reply@<mail_domain>`). Fix the variable or `mail_domain`, then deploy. |
| `Throttling` / `MaxSendRate` | Raise the SES sending quota; nothing is lost, people can ask for a new link. |
| nothing: rows have neither `sent_at` nor `error` | `RL_MAIL` is `log` on this service. Set it to `ses` (deploy/terraform/ecs.tf does). |

## After a fix

Links are one-use and expire (confirmation 24 hours, reset 1 hour, invitation 3 days). Nothing needs replaying:
someone who missed a confirmation gets a new one by signing in (the app sends it), and anyone can ask for a reset.
