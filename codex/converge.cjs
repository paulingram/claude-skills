// Resume the original workflow by replaying observed outputs. A missing round
// yields the actual prompts to dispatch. No API credentials or nested CLI.
const fs = require('node:fs')
const path = require('node:path')
const source = fs.readFileSync(path.join(__dirname, 'workflows/ct6-converge.js'), 'utf8')
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor
const workflow = new AsyncFunction('args', 'agent', 'parallel', 'log',
  source.replace(/^export const meta =/, 'const meta ='))
const {args, rounds = []} = JSON.parse(fs.readFileSync(0, 'utf8'))
const count = args.reviewers ?? 3
if (!Number.isInteger(count) || count <= 0) throw Error('invalid reviewer count')
let round = 0
let briefs = []
function agent(prompt, options) {
  const brief = {prompt, ...options}
  if (options.phase === 'Review') {
    briefs.push(brief)
    return null
  }
  const current = rounds[round - 1]
  if (!Object.hasOwn(current, 'fix')) throw {pending: [brief], round}
  return current.fix
}
async function parallel(jobs) {
  briefs = []
  jobs.forEach(job => job())
  const current = rounds[round++]
  if (!current) throw {pending: briefs, round}
  const votes = current.verdicts
  if (!Array.isArray(votes) || votes.length !== count) throw Error('one verdict or null per reviewer required')
  for (const v of votes) {
    if (v === null) continue
    if (!['ok', 'deficient'].includes(v.status) || !Array.isArray(v.deficiencies) ||
        (v.status === 'ok' && v.deficiencies.length) ||
        v.deficiencies.some(d => typeof d.where !== 'string' || typeof d.what !== 'string'))
      throw Error('invalid verdict')
  }
  return votes
}
workflow(args, agent, parallel, console.error).then(result => {
  if (round !== rounds.length) throw Error('unexpected trailing rounds')
  console.log(JSON.stringify(result))
}).catch(error => {
  if (error.pending) console.log(JSON.stringify(error))
  else { console.error(error); process.exitCode = 1 }
})
