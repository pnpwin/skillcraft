# Published outcomes and library maintenance

Learning uses captured task outcomes to audit published skill versions. The existing
Periodic Review schedule runs the audit and Curator. Use `learning.py status PROJECT`
to see the current counters and `learning.py work PROJECT --periodic-review-now` to request a review.
The periodic JSON report includes version comparisons, signals, and Curator findings.

## Instruction attribution

When the exact loaded version is available, Reflect can return an instruction
quote and a matching excerpt of the outcome in the same model response. A
multi-step procedure can be quoted in full from the complete catalog entry
when the outcome supports every step. The outcome excerpt is limited to 350
characters. The lesson records only hashes of matching excerpts in
`inferred_instruction_use`, with the source ID, skill and version. This is a model inference. It cannot
certify a result, qualify a publication or turn a load into a measured success.

## First-pass success

A skill load is counted when the native capture records the exact skill snapshot hash
on a completed turn with a matching user request. A measured outcome additionally
requires a version-bound deterministic artifact check, a verified native task receipt,
or explicit user feedback linked to that turn. A later captured correction or failure
overrides a positive verdict. A task whose receipt records corrective work also fails
the first-pass measure. An ambiguous skill binding can count as a load for each
observed skill and has no attributed outcome.

The first-pass rate divides successful measured repeat tasks by all measured repeat
tasks. A task family comes from an approved case, the verifier's task class, or the
same normalized request key. Checked replays of the same input within one version
count once. For feedback-only tasks with the same normalized request, a session
contributes one result to a version. The report includes the numerator, denominator,
and count of loads with missing outcome evidence. Unknown outcomes are excluded from
the rate. An empty denominator has a null rate. Captured observations cover only
the visible tasks and known feedback. The rates describe the checked sample and cannot
establish the causal effect of the skill or how often the skill is used outside capture.

## Review and rollback

Periodic Review compares the exact deployed snapshot with its saved predecessor and
reports the first-pass trend for task families measured on both versions. A confirmed
failure from a local check or repeated problems in formerly passing families can
prioritize an approved A/B audit. Existing separately configured audits run according
to their approved policy. Managed reviews otherwise use the local evidence report
and can pass eligible corrections to the Reflect queue. A/B stages use the existing
consent and runner checks against approved train and independent holdout inputs.
Automatic A/B stages, including audits and consolidation, require
`ab_before_apply: true`. A local signal can prioritize analysis. Publication still needs the applicable
qualification and publication checks.

The automatic Learning preset enables `automation.continuous_learning.rollback_on_regression`.
When enabled, improve mode and the approved publication policy allow restoring the
immediate predecessor of a local automatic revision. A protected deterministic check
must pass on all predecessor repeats and fail on all active repeats, the required
A/B comparisons must be complete, and the active version must have no measured
advantage in those comparisons. The candidate must still match the approved
revision, preserve the saved rollback snapshot, and have no owner pin.
The report records a recommended rollback when the evidence qualifies and the
automatic route is unavailable. A completed rollback verifies the restored tree hash.

## Library review

Curator reports local duplicates, catalog name conflicts, frequently shared blocks
that could move into a reference, and overlapping procedures that could merge. The
grouping uses local text overlap with no model calls. Usage reasons distinguish absent
capture, skills outside Learning's selection, observed loads without verified results,
and version-bound corrections or failures that warrant an instruction review.
Missing loads alone leave the reason for non-selection uncertain.

The automatic Learning preset sets `automation.continuous_learning.archive_unused_after_days`
to 90 and enables `merge_covered_skills`. An explicit number of days in an
approved policy takes precedence. Set the days to `null` to disable automatic
archival. Set `merge_covered_skills: false` to limit automatic archival to exact
duplicates. These settings require project improve mode and approved automatic
improvement and publication for both enrolled skills.

Add a `skills` entry to protect a specific skill. For an authored policy, merge
this example into `.skillcraft/learning.json` and re-run
`learning.py enable PROJECT`. With explicit selection, keep the skill's existing
`source`. With `selection: all`, a skill can override
`defaults.protect_from_archive` with `true` or `false`. For built-in managed
enrollments, add the same `skills` entries to
`~/.config/skillcraft/learning-defaults.json`.

```json
{
  "skills": {
    "release-checklist": {"protect_from_archive": true},
    "report-format": {"protect_from_archive": false}
  }
}
```

Protection covers both the explicit `archive` command and automatic removal
during consolidation. Curator reports a `protected_from_archive` blocker
and checks current protection immediately before moving the package.
Learning updates and retention as the replacement remain available.

Curator can archive an unused, unpinned SkillCraft-created package after the
observation window for its catalog-verified, automatically published current
version. Its replacement needs a checked first-pass result and the same
activation metadata and supporting files. For a covered procedure, the replacement
must start with the entire retiring procedure verbatim, followed by a separate
Markdown section. A checked first pass must coincide with an instruction-use
receipt covering that procedure on the same turn and version. Partial overlap
or different activation metadata produces a recommendation.

Before either automatic action, Curator requires `ab_before_apply: true` and approved independent train and
holdout cases for both skills. Each split needs deterministic quality checks and
approved close-negative selection prompts. Run quality A/B on the retained
snapshot, each original role's snapshot, and a clean no-skill baseline, with at
least three repeats per case. Curator verifies quality using the text-only
evaluator and observes native skill loads in separate, isolated single-skill
catalogs on the same positive and negative probes. The native runner receives
only the header and a fixed message after it. This measures each role's
selection coverage. Multi-skill competition is outside the measurement.

The retained snapshot must pass every quality check and every selection probe
for both roles on the approved evaluation harnesses. A complete failed training
comparison permits checking one other structurally eligible replacement on train.
Curator evaluates the first passing replacement on the independent holdout.
A failed holdout, incomplete comparison, or changed approval, package, or evidence
blocks the move. The periodic report records the evaluations and their resource
usage. The archive entry binds the two package hashes to the approved inputs and
the evaluation report hashes. Curator moves the archived package as a whole,
verifies its bytes and modes, and checks the retained package again around the
move. Use `learning.py restore PROJECT ARCHIVE_ID` to recover an archived skill.
Restoring a version protects it from another automatic archive.

The following controls default to `true` in continuous learning. `track_reuse_after_patch`
enables the version-bound metrics. `detect_regressions` enables the field-evidence
signals for prioritizing publication reviews. `reconsider_on_new_evidence` opens an
already reviewed version when its observed evidence changes. `curator` runs library
maintenance within the scheduled review. `semantic_grouping` enables the text-overlap
recommendations for library maintenance.
