# Reading spend: a spike, or a model with no price

## A model with no price

Alert: `UnpricedModelInUse`. Someone switched to a model that isn't in the app's price list
(`receipt_ledger/pricing.py`, Google's published prices with the date each applies from), so those calls are counted
but not costed. Set its price in Settings → AI → Usage (per million input and output tokens), or add it to
`pricing.PUBLISHED` with its source and ship it. Costs recorded while it was unpriced stay uncounted; the usage rows
show them as "—".

## One organization's spend jumps

Alert: `TenantOcrSpendSpike` (its hourly spend is over $2 and five times its own average for the past week).

1. Find out what is being read: `rl usage --days 1 --org <id>` and `rl jobs list --kind read --org <id>`. A big
   import is normal; a loop is not: look for the same lines read again and again, or a mail rule forwarding
   everything to their address.
2. If it's runaway, slow only them: set their daily page cap (`ai_daily_page_cap`, Settings → AI as their owner, or
   ask them), which defers further reads to the next day without failing anything. If email is the source:
   `rl flags set inbound_email off --org <id>` (mail providers retry later, nothing is lost).
3. Tell the customer what happened and when reading resumes. Lift the cap or clear the flag afterwards
   (`rl flags clear inbound_email --org <id>`).
