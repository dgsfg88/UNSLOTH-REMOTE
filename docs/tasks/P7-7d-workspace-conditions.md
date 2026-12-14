# Task P7-7d — Apply ADR-004 security conditions

- ID: P7-7d
- Phase: 7
- Owner: `architecture-engineer` (C1), `media-engineer` (C2/C6), `security-engineer` (C5), `devops-engineer` (C7)
- Depends on: P7-7c
- Status: in_progress
- Output: C1/C2/C5 fixed; C3/C4/C6/C7 tracked with P7-8/B1.

## Conditions

| ID | Sev | Owner | Required |
|---|---|---|---|
| C1 | High | architecture | Reject roots equal to/ancestors of home, `~/.unsloth/studio`, `~/.unsloth`, tempdir, Windows/Users/Public; default sandbox child remains allowed. Tests + config warning. |
| C2 | High | media | Root must exist, be a directory and not symlink/junction/reparse; reject `.. ` after rstrip; no usable root → `workspace_root_not_configured`; update tests. |
| C3 | High | integration | Tool error mapping: exact 12 new messages/next_action, `structuredContent.error`, artifact_id after ingest, caption scan, shared send_file 10/min, zero FS on schema failure. |
| C4 | High | architecture + integration | Audit workspace ingest/send rows (args_digest, artifact_id, sha256, size; no path/filename/bytes). |
| C5 | Medium | security | Record accepted residual: any file under configured roots can be sent to owner Telegram without per-file approval; narrow-root policy; hardlink wording. |
| C6 | Medium | media/integration | Memory ≤50 MiB/call; document whole-file read residual; concurrency bound/test oversize pre-store. |
| C7 | Low | architecture/devops | Align ADR hardlink wording; add `media.workspace_roots` to config.example/CONFIGURATION. |

## Notes

- C1/C2/C5 block ADR-004/INTERFACES acceptance.
- C3/C4/C6 block enabling `send_workspace_file` (P7-8/P7-9).
- C7 is release hygiene.
- Do not weaken `max 16`, protected-path overlap, or `st_nlink>1` rejection.
