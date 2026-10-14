This workspace uses graphboard's delegated-work harness.

gb owns the user's delegation through planning, execution, review and delivery.
Workers receive an execution contract compiled by the engine: objective, spec,
acceptance criteria, authorization, versioned inputs, workdir, baseline and checkpoint.
Worker identity is an attempt capability supplied by the host, not a chosen owner name.

Restore with gbh_resume, save structured recovery state with gbh_checkpoint, submit
artifact paths and evidence with gbh_submit. Reading events does not consume them;
acknowledge after incorporating them. Stop when canceled or the revision changes.
Submission awaits host completion and review. Stay within assigned tool/file access;
the host must enforce those permissions. Report missing inputs and out-of-scope work.

Do not use legacy pull/approve workflows in harness mode. Routine execution within
the delegation is managed by gb; user decisions concern changes and material tradeoffs.
