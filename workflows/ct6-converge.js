export const meta = {
  name: 'ct6-converge',
  description: 'CT6 reviewer convergence: N independent reviewers in parallel, a fixer on their deficiencies, loop until every reviewer returns ok',
  whenToUse: 'Any CT6 gate that needs independent reviewers to converge (codebase map, integration map, editability, interaction completeness, master review). Replaces the ralph-loop plugin (v4.0.0).',
  phases: [
    { title: 'Review', detail: 'independent reviewers, each blind to the others' },
    { title: 'Fix', detail: 'one fixer per round, briefed with every deficiency' },
  ],
}

// args (all optional except artifacts):
//   kind           label for logs, e.g. "codebase-map"
//   promise        the completion promise text, e.g. "CODEBASE MAP COMPLETE"
//   artifacts      repo-relative paths the reviewers audit
//   reviewerAgent  subagent type for reviewers, e.g. "architect-team:codebase-map-reviewer"
//   reviewerPrompt extra instructions for reviewers (the role file already carries the method)
//   fixerAgent     subagent type for the fixer, e.g. "architect-team:route-mapper"
//   fixerPrompt    extra instructions for the fixer
//   reviewers      how many independent reviewers per round (tier 3 => 3; tier 2 => 1)
//   maxRounds      HUMAN-set ceiling only; absent means no cap (the no-self-imposed-limits rule)
//   engineeringReviewContract  1 for the new-run master review contract
// The result (with its `record` block) is handed to scripts/converge/record.py, which
// writes it under .architect-team/converge/ and satisfies the declared gate ONLY when
// converged is true and every reviewer returned ok in the final round. Declare the
// gate BEFORE running this workflow (record.py declare); the Stop audit holds the run
// until the record exists.
const a = args || {}
const kind = a.kind || 'artifact'
const promise = a.promise || `${kind.toUpperCase()} COMPLETE`
const artifacts = Array.isArray(a.artifacts) ? a.artifacts : []
const reviewers = Number.isInteger(a.reviewers) && a.reviewers > 0 ? a.reviewers : 3
const maxRounds = Number.isInteger(a.maxRounds) && a.maxRounds > 0 ? a.maxRounds : null
if (a.engineeringReviewContract !== undefined && a.engineeringReviewContract !== 1) {
  throw new Error('unsupported engineeringReviewContract')
}
const engineeringRequired = a.engineeringReviewContract === 1

const REVIEW_SCHEMA = {
  type: 'object',
  properties: {
    status: { type: 'string', enum: ['ok', 'deficient'] },
    deficiencies: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          where: { type: 'string' },
          what: { type: 'string' },
          evidence: { type: 'string' },
        },
        required: ['where', 'what'],
      },
    },
  },
  required: ['status', 'deficiencies'],
}
if (engineeringRequired) {
  REVIEW_SCHEMA.properties.engineering_review = {
    type: 'object',
    required: ['version', 'reviewer', 'producers', 'artifacts', 'objectives', 'quality', 'platform', 'performance'],
  }
  REVIEW_SCHEMA.required.push('engineering_review')
}

const FIX_SCHEMA = {
  type: 'object',
  properties: {
    changed: { type: 'array', items: { type: 'string' } },
    notes: { type: 'string' },
  },
  required: ['changed'],
}

const history = []
let finalVerdicts = []
let round = 0
while (true) {
  round += 1
  if (maxRounds && round > maxRounds) {
    log(`${kind}: human-set ceiling of ${maxRounds} rounds reached without convergence`)
    return { converged: false, promise, rounds: round - 1, history, reason: 'human-set round ceiling',
      ...(engineeringRequired ? { engineering_review_contract: 1 } : {}),
      verdicts: finalVerdicts,
      record: { schema: 'ct6-converge/v1', kind, promise, reviewers, converged: false, rounds: round - 1, history, verdicts: finalVerdicts } }
  }
  const verdicts = (await parallel(Array.from({ length: reviewers }, (_, i) => () =>
    agent(
      [
        `You are reviewer ${i + 1} of ${reviewers} for the ${kind} convergence gate (round ${round}).`,
        `Audit these artifacts independently; do not assume the other reviewers exist: ${artifacts.join(', ') || '(see your brief)'}.`,
        a.reviewerPrompt || '',
        engineeringRequired ? 'Read the platform-engineering policy and the shared engineering_review contract in hooks/review_evidence_schema.py. Independently verify objectives, engineering quality, platform fit and performance tradeoffs. Include your distinct reviewer identity, every producer including the lead session, current artifact hashes, platform skill reads and current version-compatible sources. Return engineering_review; never trade correctness or maintainability for speed.' : '',
        engineeringRequired ? 'Inspect the integrated diff and staged changes, including deletions and new paths. Bind executable mode 100755 and symlink mode 120000 explicitly. Reject any disagreement between staged objects and reviewed bytes.' : '',
        `Return status "ok" only when you found nothing to fix; otherwise "deficient" with every deficiency (where, what, evidence).`,
      ].join('\n'),
      Object.assign({ label: `${kind} review ${round}.${i + 1}`, phase: 'Review', schema: REVIEW_SCHEMA },
        a.reviewerAgent ? { agentType: a.reviewerAgent } : {})
    )
  ))).filter(Boolean)

  finalVerdicts = verdicts
  const deficiencies = []
  const identities = new Set()
  let okCount = 0
  for (const v of verdicts) {
    let ok = v.status === 'ok' && Array.isArray(v.deficiencies) && v.deficiencies.length === 0
    if (Array.isArray(v.deficiencies)) deficiencies.push(...v.deficiencies)
    if (engineeringRequired) {
      const r = v.engineering_review
      const identity = typeof r?.reviewer === 'string' ? r.reviewer.trim().toLowerCase() : ''
      const complete = r && r.version === 1 && typeof r.reviewer === 'string' && r.reviewer.trim() &&
        Array.isArray(r.producers) && r.producers.length && !r.producers.some(p => String(p).trim().toLowerCase() === identity) &&
        Array.isArray(r.artifacts) && r.artifacts.length && Array.isArray(r.objectives) && r.objectives.length &&
        r.quality?.verdict === 'pass' && r.platform?.verdict === 'pass' && r.performance?.quality_preserved === true
      if (!complete || identities.has(identity)) {
        ok = false
        deficiencies.push({where: 'engineering_review', what: 'Return a complete independent engineering review with a unique reviewer identity; the shared recorder validates its evidence and current artifact hashes.'})
      }
      if (complete) identities.add(identity)
    }
    if (ok) okCount += 1
  }
  // Keep every returned review and the actual feedback given to the fixer.
  // Counts alone would erase rejected judgments when a later round converges.
  const roundRecord = {
    round, reviewers_returned: verdicts.length, ok: okCount,
    deficiencies: deficiencies.length, verdicts, feedback: deficiencies,
  }
  history.push(roundRecord)
  log(`${kind} round ${round}: ${okCount}/${reviewers} ok, ${deficiencies.length} deficiencies`)

  if (verdicts.length === reviewers && okCount === reviewers) {
    log(promise)
    return { converged: true, promise, rounds: round, history, verdicts,
      ...(engineeringRequired ? { engineering_review_contract: 1 } : {}),
      record: { schema: 'ct6-converge/v1', kind, promise, reviewers, converged: true, rounds: round, history, verdicts } }
  }

  const fix = await agent(
    [
      `You are the fixer for the ${kind} convergence gate (round ${round}).`,
      `Artifacts: ${artifacts.join(', ') || '(see your brief)'}.`,
      a.fixerPrompt || '',
      verdicts.length < reviewers ? `${reviewers - verdicts.length} reviewer(s) returned nothing this round; treat their silence as "not yet verified", never as ok.` : '',
      `Resolve EVERY deficiency below with a targeted update (never a rewrite of what already passes), then list what you changed:`,
      JSON.stringify(deficiencies, null, 2),
    ].join('\n'),
    Object.assign({ label: `${kind} fix ${round}`, phase: 'Fix', schema: FIX_SCHEMA },
      a.fixerAgent ? { agentType: a.fixerAgent } : {})
  )
  roundRecord.fix_result = fix || null
  if (!fix) {
    log(`${kind} round ${round}: the fixer returned nothing; re-reviewing`)
  }
}
