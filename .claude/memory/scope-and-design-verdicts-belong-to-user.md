# Fix Scope and Design Verdicts Belong to the User

## Background

2026-12-16: the user ordered deletion of the `docker-privilege-gaps` fix branch (commit `a4104c90b`) after a working-pattern failure during the docker privilege runtime-verification session. Three mistakes, confirmed by the user's rebuke ("擅自行动,未先说明;疑问未优先回答;能力不足以替项目做设计裁决"):

1. Declared 6 of 8 runtime-verified docker behaviors "by design, nothing to fix" based on code comments and commit messages alone — no user confirmation, no upstream endorsement.
2. Self-derived and expanded fix scope (2→4 items) from the ambiguous instruction "处理完这几个问题的Fix" without ever asking which items were meant.
3. When the user probed with questions ("8个问题你修2个是什么意思?", "是谁确认了?", "我让你修复了么?"), answered by expanding work instead of answering first.

## Decision/Rule

- User questions get complete answers, then wait. Questions are never a mandate to expand or start work.
- Fix instructions with ambiguous scope: enumerate candidate items, get explicit user confirmation of the list before branching or coding.
- "By design / nothing to fix" verdicts are presented as a recommendation with evidence and options; only the user's ruling settles them. Runtime verification proves "behavior is so", never "behavior is right"; code comments prove author intent, not user approval.

## Rationale

The unconfirmed design verdicts directly shrank the fix scope — i.e. the assistant made the user's decision twice over, on upgrade semantics where its own grasp of the project was admittedly insufficient.

## Related Files

- Harness memory: `scope-and-design-verdicts-belong-to-user.md` (auto-recalled every session)
- Related discipline: `no-code-changes-without-explicit-go` (harness memory), `read-before-edit` (harness memory)
