# Terminal-classifier evidence taxonomy

Source of truth for the worker classifier in
`cascade.py`: what counts as
**markers** (live work), **bullets** (finished or dual-use), and **chrome**
(rendered framing to ignore). WO-AUTO-007 keeps this doc and the fixture
corpus in `test_magic.py`
in sync with live harness output.

## Three evidence classes

| Class | Meaning | Examples |
|---|---|---|
| Markers | Substrings that prove the agent is executing *right now*. Strong markers always win, even above a bare prompt. | `esc to interrupt`, `Thinking (`, `ctrl+o`, `Running command` |
| Bullets | Glyphs/prefixes shared by live rows and finished text. Dual-use bullets (`◆`/`◇`) count as active **only** when their two-line window also carries live evidence (second timer, ellipsis, `esc to …`, `Thinking (`, `running`, `ctrl+o`). Pure spinners (braille, quadrants, `✻`) always count. | `◆ Worked for …` (done), `◇/◆` + `(3s` (live), `⠹ Working…` (live) |
| Chrome | Framing lines the harness renders around the composer: statuslines, rules, watcher rows. Skipped when locating the input line; never a prompt or busy signal. | `muse-spark-1.3 · max · …`, `? for shortcuts …`, `─…`, `watching  9h 58m 17s` |

## Captured harness states (2026-10-21, live probes)

Probes ran each harness briefly on a scratch tmux server and captured the
pane at idle, busy, and completed states. All probes used `timeout` guards
and were quit + `kill-server`ed after capture; no strays left.

| Harness | Idle shape | Busy shape | Complete shape | Classifier today |
|---|---|---|---|---|
| muse (existing corpus) | `❯` over `muse-spark-… · YOLO` statusline | `Thinking (…`, `esc to interrupt`, spinners | `◆ Worked for …` + bare `❯` | `prompt_empty`, running/completed per markers |
| pi 1.x (real) | footer `~/pixos (detached)` + `(openrouter) … · medium` + `search[…]`; **no prompt glyph** | `⠹ Working…` braille spinner over footer | answer text, then idle footer; transcript shows `$ cmd (timeout …)` / `Took 0.1s` rows | busy → running (spinner); idle → `no_prompt` → running/wait, stillness-downgraded to `idle` upstream |
| agy 1.4.4 (real) | `>` between rules, `? for shortcuts …` statusline under | unobservable on this box (AI credits exhausted; prompt rejected with `⚠ … balance too low`) | unobservable (same) | idle `>` → `prompt_empty`; busy unknown |
| claude (mock) | `claude-code >` prompt, banner `Claude Code (v0.2.9-beta)` | `Thinking...` transient row | `Completed: <cmd>` + fresh prompt; approval flow prints `Do you want…? [y/N]` | prompt → `prompt_empty`; `Thinking...` contains no classified marker — gap, mock-only |

Fixture suites: `TestPiHarnessShapes`, `TestAgyHarnessShapes`,
`TestClaudeMockShapes` in
`test_magic.py`. The claude
suite is explicitly mock-derived: re-capture against the real Anthropic CLI
before trusting those rows in production.

## Triage loop (spec 2)

1. List per-agent steering logs: `~/.config/pixos/steering/*.jsonl`
   (consultations only exist when a classifier tiebreak fired; model-routing
   lines in `classifier_routing.jsonl` are spend records, not pane evidence).
2. For each consultation, diff the recorded choice list against
   `CHROME_LINE_PATTERNS` / marker constants: a repeat miss becomes a new
   pattern or marker plus a fixture test.
3. Document the run here: date range, files seen, promotes vs no-ops.

### Triage 2026-10-21 (one-week window)

- Seen: only `classifier_routing.jsonl` (12 spend lines),
  `classifier_failover.json`, `gen_leases.json`, `progress_overrides.json`.
  No per-agent `*.jsonl` consultation logs exist yet — no tiebreak has fired.
- Actioned: zero repeats (nothing to promote). Live-probe gaps below are
  recorded as candidates, not consult-driven promotes.

## Pending promotion candidates (not yet rules)

1. **pi idle footing.** Idle pi has no prompt glyph, so it classifies
   `no_prompt` → `running`/`wait` and relies on the upstream stillness
   downgrade. Options: a pi-footer anchor (e.g. the
   `~/… (branch)` + `(provider) model · effort` pair) treated as
   `prompt_empty`, or a `harness == "pi"` + footer-present terminal rule.
   Blocked on: distinguishing the footer from mid-stream frames — a draft
   renders as bare text between rules (`draft text not submitted`), and any
   footer-as-prompt rule must keep that `prompt_buffered`-equivalent hold.
2. **pi `Took 0.1s` tool rows.** Finished-tool evidence, same family as muse
   `✓` rows. Candidate for `_COMPLETED_LINE_RES` if a pi row ever carries a
   spinner glyph or execution word that false-busy-pins.
3. **agy busy markers.** Recapture when credits allow; expected candidates
   are spinner glyphs and `esc to interrupt` in the live region.
4. **claude real chrome.** Replace the mock suite rows with real-CLI
   captures; promote its statusline/prompt shapes to chrome/prompt rules.
