# A packet failed to build, or its files are missing

Alerts: `PacketBuildsFailing`, `PacketSuccessBelowTarget`.

1. Read the error: Settings → Jobs (that organization), or `rl jobs list --status dead --kind packet --org <id>`.
   A packet is built from the frozen version, so a retry rebuilds exactly what was submitted.
2. If the cause is fixed (storage was down, a worker died): `rl jobs replay --all --kind packet`.
3. To rebuild one by hand: `rl packets rebuild <project id> --org <organization id>` (the latest version; add
   `--version N` for another). If a **ready** packet's stored files are missing or damaged, add `--force`: the old
   packet is set aside and a new one built. It warns if the seal comes out different, which would mean the frozen
   version itself changed — stop and investigate, don't send it.
4. Check it: the packet's seal and SHA-256 are on its page; `/api/verify` (the "Verify" screen) confirms a file.
