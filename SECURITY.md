# Security and privacy

Do not put source, prompts, paths, tokens, pairing URLs or business data in task IDs, model names, capabilities, configuration, logs or reports. Use opaque identifiers. Only use configurations and presets explicitly trusted by the user. A skill is an instruction set, not a sandbox. Apply the host's permission controls and data policies before sharing context with any worker.

Remote leaderboard reads are on by default. Use --offline or set privacy.allow_remote_benchmarks to false. Cached public data lives in ~/.cache/multi-model-conductor. Jev is separately disabled by default. Enabling privacy.allow_external_decision_api allows the optional Jev CLI to send supplied state and questions to TypeSafe. Never send private content. Do not invoke it in offline workflows.

The local ledger at ~/.local/state/multi-model-conductor/ledger.sqlite3 stores operational IDs, roles, model labels, effort, status, timestamps and charges. This is separate from optional history samples. Local records persist until removed and are not encrypted by this tool. Exports retain model identifiers. Resetting samples does not erase runs or guarantee forensic deletion. Do not share the database. For complete removal, first settle all tasks, stop local clients and remove only the dedicated state and cache directories after verifying their contents.

Worktree commands are read-only. No automatic deletion, merge, push or release is performed by the scripts. Treat benchmark scores as untrusted estimates. Verify fees with the host.

Report security concerns privately to the maintainer through the distribution platform's private reporting channel where available. Omit real credentials, proprietary code and personal data. Do not publish sensitive reproductions in public issues.

Context packs contain user-provided plaintext, including contracts, paths and decisions. Keep them in a private temporary directory outside the checkout. Only send a task-specific slice to an authorized worker. Treat test commands as untrusted text. File hashes detect changes, not authorship. Do not share raw packs or include them in releases.
