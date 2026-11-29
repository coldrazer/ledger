# Reading (Gemini) failing or slow

Alerts: `OcrErrorRateHigh`, often with `FastLaneLagging` or `UploadToReadySlow`.

1. **Confirm it's the provider.** `rl jobs list --status dead` shows the errors; check the Gemini status page. If the
   errors are `API key` errors, it's our key: rotate it ([secrets.md](secrets.md)).
Switching a flag or pausing for everyone (`--all`) writes shared settings only the schema owner may change: run those
commands in the migrate task (it carries the owner's connection), with the command overridden.

2. **Fail over to the fallback model** (operator switch, takes effect within seconds):
   `rl flags set ocr_fallback on --all`. Reads use `ai_model_fallback`, and `RL_AI_FALLBACK_BASE_URL` if the
   service sets one (e.g. another region or endpoint). Watch `rl_ai_requests_total{outcome="error"}` fall.
3. **If the fallback fails too, stop reading without failing anything:** `rl flags set ai_reading off --all`. New
   files are filed and wait, marked "Reading is paused"; their jobs are deferred, not dead.
4. **Recovery:** `rl flags clear ocr_fallback --all` and `rl flags clear ai_reading --all`. Deferred reads resume on
   their own within five minutes. Replay what died during the outage: `rl jobs replay --all --kind read`.
5. Note the window in the incident log; readings made on the fallback model are tagged with its name in each line's
   history (extractions.model), so they can be re-read later if needed.
