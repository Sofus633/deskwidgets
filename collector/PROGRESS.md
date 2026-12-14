[Task State]
- Overall goal: cross-device usage collector (slim scope: per-account % used, reset time, raw buckets, and estimated local token counts)
- Branch: collector (pushed to origin Sofus633/deskwidgets only; never upstream, never merged into main)
- Sub-tasks:
  [1] [researcher] [completed] - repo inspection and official CLI login/refresh flows documented
  [2] [orchestrator] [completed] - created collector branch, .gitignore, and progress tracker
  [3] [core-dev] [completed] - core package, CLI, token store, OAuth helpers, redacting HTTP, normaliser, webhook sender (17/17 tests)
  [4] [provider-dev codex] [completed] - codex OAuth/device login, wham usage, auth/sessions fallback, local token estimate, fixtures (19/19 tests)
  [5] [provider-dev claude] [completed] - claude OAuth/copy-paste login, oauth usage, credentials fallback, local token estimate, fixtures (20/20 tests)
  [6] [provider-dev agy] [completed] - google/antigravity OAuth login, retrieveUserQuota (all raw buckets + gemini-4-neon alias), fallback, local token estimate, fixtures (21/21 tests)
  [7] [provider-dev opencode] [completed] - read-only SQLite v1/v2 + legacy JSON totals and token estimate, fixtures (11/11 tests)
  [8] [provider-dev grok] [completed] - unsupported stub with short note and fixture test (6/6 tests)
  [9] [platform-dev] [completed] - install.sh, systemd/crontab/Termux schedulers, collector/README.md, 4 device docs
  [10] [tester] [completed] - full offline unit + integration test suite + run-tests.sh (103/103 tests passing)
  [11] [security-reviewer] [completed] - secret-scan.sh (74 files, 0 findings; 15/15 self-test cases caught), CI workflow template (collector/ci/collector-ci.yml), permissions/redaction audit, Noctalia widget untouched
  [12] [orchestrator] [completed] - final verification, commits on collector branch, pushed to origin (Sofus633/deskwidgets)
- Blockers: none (GitHub OAuth token lacks workflow scope, so CI YAML is stored at collector/ci/collector-ci.yml for Sofus to enable under .github/workflows/)
- Next action: ready for Sofus to install and run live logins on his devices
