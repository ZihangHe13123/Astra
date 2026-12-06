# Edit feedback and skill review

Python and TypeScript edits reuse the file tool's verified before and after snapshots.
The installed Pyright or TypeScript language server checks both versions in memory using
the trusted project's configuration and imports. The comparison keeps the locations
and multiplicity of new errors. Checks run asynchronously and have a deadline.
A result belongs to the editing turn and workspace. The next model request can see
it only while its file versions still match. An unavailable checker cannot affect
the success of a write. No source file needs to be temporarily rolled back.

Skill reads and explicitly reported problems are local evidence for maintenance.
`/skills health` reports that evidence and broken local references. `/learn review`
uses the same findings to prioritize visible learned skills, with use as a tie breaker.
Review keeps its existing read-only proposal, explicit application and undo contracts.
A review pass tracks the skills already covered so a popular skill cannot starve the rest.
Seasonal skills stay available. Health inspection does not execute a skill or contact a model.
