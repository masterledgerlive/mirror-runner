# The Mirror — STACK-1 paper trigger runner

A pre-built trigger that lives somewhere always-on, pulls the one
slot that matters — Terry's first call, UP or DOWN — and lets the
math do the rest. Nobody watches it. It survives any single machine,
any single network, dying.

Three layers (full design: the `MIRROR-DESIGN.md` in the Walrus blob
package, blob record in the house mirror folder):

1. **Signal** — Terry's first call per 5-minute BTC window, from the
   public history feed (the portable transport).
2. **Brain** — `mirror/model-manifest.stack-v3.json`: the STACK-1
   model (growth solve, dip ladder + RIDGE band boost, EXIT-30,
   bottom-catch layers), sha256
   `af5f83aacbb306c5e38b6677157656ca8105071b6f8b4990d380babd31dd7be4`,
   also stored as a Walrus testnet blob. Fetch it, verify the hash,
   and you ARE the model.
3. **Hands** — `mirror/mirror_runner.py` (stdlib-only Python):
   polls on a 20-second tick inside each Actions run, claims each
   window before deciding it (two runners can never double-fire a
   window), runs the pure math, and writes a would-fire paper
   record per window.

**Paper phase.** This runner never places an order — the order
function is a logging stub. It shadows the house VM lane
round-for-round and is graded against it field by field
(`mirror/grade_mirror.py`): played/side/stake must match exactly;
the path watchers (dip, EXIT-30, catches) are graded with every
mismatch classified. Promotion to live money happens only on
proof, and only on the operator's word.

Records live on the `mirror-records` branch (`mirror_state.json`,
`mirror_records.jsonl`, `mirror_claims.jsonl`) — main stays clean.

Run it yourself, anywhere:

```bash
python3 mirror/mirror_runner.py \
  --manifest mirror/model-manifest.stack-v3.json \
  --live-paper --state mirror_state.json \
  --records mirror_records.jsonl --claims mirror_claims.jsonl \
  --duration 330 --tick 20 --runner-id my-runner
```

No API key is read or needed in paper mode. Live operation (a
later, separately approved phase) holds the operator's own venue
key in the runner host's secret store only — never in this repo,
never in the blob, never in a log.
