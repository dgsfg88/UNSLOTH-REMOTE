# P2-6 — Core platform verification (raw evidence)

- Task: P2-6, owner `qa-engineer`
- Date: 2026-12-12
- Host: Windows, CPython 3.13.12, project venv `.venv`, `ruff` 0.17.7, `pytest` 8.4.2
- Constraint: no `src/`, `pyproject.toml`, `.opencode/` or other-owner doc was edited.
  `git status --porcelain` reported only:

  ```text
  ?? tests/conftest.py
  ?? tests/integration/
  ```

- New artifacts: `tests/conftest.py`, `tests/integration/core/{conftest,core_support}.py`
  and eight `test_*.py` modules (69 tests); `docs/TESTING.md`, `docs/TEST_REPORT.md`,
  this file.

## 1. Baseline before adding tests

```text
$ .\.venv\Scripts\python.exe -m pytest -q
1029 passed in 13.86s

$ .\.venv\Scripts\python.exe -m pytest --cov=unsloth_remote --cov-report=term-missing -q
1029 passed in 15.86s
TOTAL  5123  392  960  135  91%

$ .\.venv\Scripts\python.exe -m ruff check .
All checks passed!

$ .\.venv\Scripts\python.exe -m ruff format --check .
2 files would be reformatted, 124 files already formatted    (exit 1)

$ .\.venv\Scripts\python.exe -m mypy src
Success: no issues found in 45 source files
```

The `ruff format` failure existed before this task; see D-1 below.

## 2. Collection

```text
$ .\.venv\Scripts\python.exe -m pytest tests/integration/core --collect-only -q
69 tests collected in 0.06s
```

Per file: lifecycle 10, restart 6, approvals 16, audit 6, events 7, monitoring 4,
concurrency 7, config 13.

## 3. Full suite

```text
$ .\.venv\Scripts\python.exe -m pytest -q
1098 passed in 23.46s
```

Delta: +69 integration tests, 0 failures, 0 warnings introduced.

## 4. Flakiness check (five consecutive integration runs)

```text
run 1: 69 passed in 5.86s
run 2: 69 passed in 5.86s
run 3: 69 passed in 5.84s
run 4: 69 passed in 5.72s
run 5: 69 passed in 6.30s
```

No failure, no skip, no warning. The run-1 wall time is import warm-up; the
shutdown-readiness test deliberately spends ≤1 s in a bounded drain.

## 5. Coverage (full table)

```text
$ .\.venv\Scripts\python.exe -m pytest --cov=unsloth_remote --cov-report=term-missing
1098 passed in 28.75s
=============================== tests coverage ================================
Name                                                       Stmts   Miss Branch BrPart  Cover   Missing
------------------------------------------------------------------------------------------------------
src\unsloth_remote\__init__.py                                 2      0      0      0   100%
src\unsloth_remote\config.py                                 728     44    218     28    92%   253, 318, 337, 357, 359, 361-364, 482, 514, 614-618, 720, 859, 862-864, 872, 874, 891, 941, 981, 1010-1011, 1037, 1125, 1163, 1167, 1169, 1178-1179, 1209, 1223, 1228, 1238, 1248, 1260, 1278, 1316, 1329
src\unsloth_remote\errors.py                                 139      0     34      0   100%
src\unsloth_remote\events\__init__.py                          9      0      0      0   100%
src\unsloth_remote\events\bus.py                             229      8     64      8    95%   251->250, 304->302, 382, 383->385, 385->379, 431, 436-437, 478, 577-578, 594
src\unsloth_remote\events\drops.py                            32      0      6      0   100%
src\unsloth_remote\events\factory.py                          35      1     10      0    98%   59
src\unsloth_remote\events\handlers.py                         15      0      0      0   100%
src\unsloth_remote\events\journal.py                         182     21     42      8    87%   125, 129, 142, 157, 235, 284, 368, 394-395, 410, 414-415, 433, 438-439, 449->exit, 526, 559-565, 568
src\unsloth_remote\events\latch.py                            84      2     22      1    97%   202-203
src\unsloth_remote\events\types.py                           237      0      2      0   100%
src\unsloth_remote\lifecycle.py                              287     34     36      4    88%   319, 493-498, 520, 539-544, 652-655, 658-661, 665-668, 677-682, 702-703, 754, 761-762, 771
src\unsloth_remote\main.py                                    70      8      8      2    87%   92-93, 99-100, 106->111, 111->105, 114-115, 147-148
src\unsloth_remote\monitoring\__init__.py                      5      0      0      0   100%
src\unsloth_remote\monitoring\clock.py                        60      1     10      1    97%   66
src\unsloth_remote\monitoring\health.py                      209      5     52      3    97%   120, 163, 187, 250, 266->268, 621
src\unsloth_remote\monitoring\ids.py                          54      0     10      0   100%
src\unsloth_remote\monitoring\logging.py                     345     38    108     16    87%   301-302, 325, 327, 328->330, 349, 381-382, 388, 435, 462-471, 537->539, 662, 674-675, 727-731, 758-759, 773, 836->exit, 863-864, 904, 909, 934, 951-952, 973, 1003-1004, 1005->993, 1088-1089
src\unsloth_remote\monitoring\redaction.py                   191     21     76     11    88%   219, 222, 250-252, 304, 306, 308, 318, 330, 351, 371-372, 440-441, 465, 479-480, 492, 501-502
src\unsloth_remote\ports.py                                  489     51      2      1    89%   826->exit, 849, 866, 879, 889, 903, 914, 922, 943, 957, 975, 989, 1009, 1020, 1029, 1039, 1051, 1062, 1092, 1096, 1105, 1123, 1133, 1145, 1154, 1163, 1190, 1213, 1229, 1238, 1246, 1254, 1280, 1290, 1298, 1315, 1322, 1333, 1340, 1350, 1365, 1378, 1386, 1394, 1403, 1411, 1422, 1430, 1439, 1456, 1464, 1472
src\unsloth_remote\storage\__init__.py                         8      0      0      0   100%
src\unsloth_remote\storage\backup.py                          78     14     18      4    81%   83-84, 104-105, 110, 127, 144, 171-172, 198-199, 203, 225-226
src\unsloth_remote\storage\database.py                       206     35     34     12    80%   80-81, 236->243, 239, 266, 284, 290, 341-342, 344, 373-377, 384, 402, 413, 415, 417, 427-428, 432-433, 443-445, 463-464, 488->493, 491-492, 494->499, 497-498, 499->501, 524-526
src\unsloth_remote\storage\engine.py                          24      0      2      0   100%
src\unsloth_remote\storage\faults.py                          47     11     18      5    66%   48, 123, 126-133, 149->147, 151
src\unsloth_remote\storage\identifiers.py                     22      0      6      0   100%
src\unsloth_remote\storage\migrations\__init__.py              3      0      0      0   100%
src\unsloth_remote\storage\migrations\runner.py              111      6     42      5    93%   158, 182, 207->202, 270, 274, 284-285
src\unsloth_remote\storage\models.py                          27      0      0      0   100%
src\unsloth_remote\storage\reconcile.py                       43      1      6      1    96%   91
src\unsloth_remote\storage\records.py                        261      3      0      0    99%   131, 136, 515
src\unsloth_remote\storage\repositories\__init__.py           14      0      0      0   100%
src\unsloth_remote\storage\repositories\approvals.py         139      6     34      5    94%   119, 141->149, 186-187, 227, 360, 584
src\unsloth_remote\storage\repositories\audit.py              44      3      2      1    91%   101-102, 177
src\unsloth_remote\storage\repositories\base.py               16      0      0      0   100%
src\unsloth_remote\storage\repositories\events.py             39      0      8      0   100%
src\unsloth_remote\storage\repositories\media.py             154      8     20      7    91%   235-243, 398, 481, 494->506, 524, 537->546, 580->586, 652
src\unsloth_remote\storage\repositories\notifications.py      52      5      6      1    90%   79, 127-128, 234-240
src\unsloth_remote\storage\repositories\personas.py           77      4      8      0    95%   110-111, 225-226
src\unsloth_remote\storage\repositories\questions.py         126     11     28      5    90%   93, 134-135, 167, 316, 362-378, 385, 493
src\unsloth_remote\storage\repositories\sessions.py           69      0      6      0   100%
src\unsloth_remote\storage\repositories\settings.py           56      0     10      0   100%
src\unsloth_remote\storage\repositories\tokens.py             57      2      6      1    95%   71->80, 102-103
src\unsloth_remote\storage\repositories\users.py              39      0      4      1    98%   91->93
src\unsloth_remote\storage\timeutil.py                         9      2      2      1    73%   29, 45
------------------------------------------------------------------------------------------------------
TOTAL                                                       5123    345    960    132    92%
```

Delta vs baseline: 392 → 345 missed statements; 91 % → 92 % total; `main.py`
45 % → 87 %; `notifications.py` 64 % → 90 %; `approvals.py` 92 % → 94 %.

## 6. Quality gates (final)

```text
$ .\.venv\Scripts\python.exe -m ruff check .
All checks passed!

$ .\.venv\Scripts\python.exe -m ruff format --check .
2 files would be reformatted, 135 files already formatted    (exit 1)

$ .\.venv\Scripts\python.exe -m mypy src
Success: no issues found in 45 source files
```

`ruff check .` also passes on the new test tree (`ruff check tests` → All checks
passed; `ruff format --check tests` → 40 files already formatted after formatting the
new files).

## 7. Defect D-1 reproduction

```text
$ .\.venv\Scripts\python.exe -m ruff format --check . --diff
--- docs\INTERFACES.md
+++ docs\INTERFACES.md
@@ -1233,31 +1233,42 @@
... (several hunks; code fences reformatted)
---
--- docs\MCP_TOOLS.md
+++ docs\MCP_TOOLS.md
@@ -183,7 +183,9 @@
...
exit code 1
```

- Cause: `ruff format` 0.17.x also formats Python fenced code blocks inside Markdown;
  those snippets are not canonical.
- Owner split: `architecture-engineer` (`docs/INTERFACES.md`),
  `unsloth-integration-engineer` (`docs/MCP_TOOLS.md`).
- Pre-existing: reproduced before any P2-6 change; the same two files failed at
  baseline.
- QA action: reported only; the files were not edited (ownership rule).

## 8. Other observations (no defect raised)

- `Runtime.start()` is serialised by its lock: three concurrent starts produced one
  startup trace and one database; three concurrent stops produced one shutdown trace.
- Startup reconciliation with `rotation_grace_s = 0` revoked a pre-existing pending
  approval with `expired_reason = "token_rotated"` before the events step.
- A queued notification was repaired to `failed/restart` on the next start while a
  still-valid approval stayed `pending`; a stored message row survived.
- Approval replay semantics verified: a stale pending record is expired first, then
  reported as `replayed` inside the replay window (H-1), and a fresh record is only
  created outside it.
- Audit UPDATE/DELETE are refused by SQLite triggers and surface as
  `storage_constraint`; the export marker moved once and could not be cleared.
- Configured fake secrets (bot token, Studio key, gateway token) never appeared in the
  JSONL log or in a rendered exception; a `Bearer <token>` message was masked whole.
- No `src/`, `pyproject.toml`, `.opencode/` or other-owner document was modified.
