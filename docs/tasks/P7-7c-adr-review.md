# Task P7-7c — Security review of ADR-004 workspace ingress

- ID: P7-7c
- Phase: 7 (security gate)
- Owner: `security-engineer`
- Depends on: P7-7/P7-7b/P5-10
- Status: in_progress
- Output: PASS/conditions for ADR-004; evidence file.

## Review

Read ADR-004 (Proposed), INTERFACES §3.7.7/§4.5.3, P5-10 resolver, P7-7b config
guardrails/error registry. Assess and report with concrete conditions:

1. path containment: full path input, multiple roots, normcase/commonpath, symlink/
   junction/reparse/ADS/UNC/drive-relative/hardlink, Windows short names/network
   filesystems, TOCTOU single descriptor;
2. root guardrails: max 16, no filesystem/home, no overlap with data/secrets/logs/
   audit/config; are they sufficient? Missing root, broad sandbox parent, owner
   misconfiguration;
3. 7th tool: rate limit sharing send_file, 60 s block, caption scan, audit, no path
   leakage, error table retryable/terminal and `artifact_id` on egress failure;
4. approval question: should sending a workspace file require Telegram approval? If
   not, state the residual exfiltration risk and mitigating root policy;
5. hardlink residual and memory read cap (≤50 MiB);
6. any condition that must be applied before ADR-004/INTERFACES v1.1 are accepted.

Do not edit ADR/INTERFACES; write `docs/progress/P7-7C_ADR_REVIEW.md` (allowed) and report
PASS or numbered conditions with owner. Run secret scan of the new docs/tests.
