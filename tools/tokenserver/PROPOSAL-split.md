# Later proposal: split tokenserver.py

This is a later-stage proposal, not part of this change. Extract Claude
quota probing and statusLine arbitration, Codex quota reading, snapshot
assembly, and HTTP handling into separate modules. Keep argument parsing,
service construction and shutdown in the entry point. Move shared state
behind explicit interfaces before moving code. Preserve the wire contract,
locking and background refresh behavior; imports and test patch points are
risks. Migrate one boundary at a time with the full suite and platform
checks, without changing runtime behavior in the same step.
