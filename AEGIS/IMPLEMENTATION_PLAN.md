# AEGIS implementation plan

This file says what we build, in what order, and how we know that it works.

## The idea in five lines

1. An AI agent holds one thing only: an agent token.
2. The agent sends a typed request to the AEGIS gateway. It has no other way to act.
3. Fixed rules decide: `ALLOW`, `REQUIRE_APPROVAL`, `DENY` or `QUARANTINE`.
4. A separate process, the executor, does the work. It accepts only signed, single-use permits.
5. Each step goes into an append-only audit chain.

## Acceptance criteria for the MVP

Each criterion has a test. `TEST_REPORT.md` shows the result of each one.

| ID | Criterion | How we measure it |
|---|---|---|
| AC-01 | AEGIS installs and starts on one computer with one command | Clean `docker compose up` from an empty state |
| AC-02 | An admin can register, suspend, disable and revoke an agent | API and browser tests |
| AC-03 | An allowed action runs through a restricted adapter | Scenario 1 |
| AC-04 | An action outside the workspace never reaches the executor | Scenario 2, path and symlink attack tests |
| AC-05 | A sensitive action waits for a person | Scenario 3 |
| AC-06 | An unlisted network address is blocked | Scenario 4, SSRF tests |
| AC-07 | A synthetic secret cannot leave through the gateway | Scenario 5 |
| AC-08 | A prompt injection in a document is flagged and limits the session | Scenario 6 |
| AC-09 | Execution and spending limits stop more work | Scenario 7 |
| AC-10 | Repeated violations suspend the agent | Scenario 8 |
| AC-11 | An agent token cannot use any human endpoint | Scenario 9, route matrix test |
| AC-12 | The emergency stop blocks new work and kills running sandboxes | Scenario 10 |
| AC-13 | An expired, replayed or changed approval is refused | Scenario 11, tamper tests |
| AC-14 | A changed or deleted audit record is found | Scenario 12 |
| AC-15 | A `DENY` rule always wins over an `ALLOW` rule | Property tests with random policies |
| AC-16 | Risk scores can only make a decision stricter | Property tests |
| AC-17 | All 12 screens show live backend data | Browser tests |
| AC-18 | No known high or critical defect in dependencies | `pip-audit`, `npm audit` |

## Build order

| Step | Content |
|---|---|
| M1 | Core engine: typed actions, policy, risk, detection, redaction, signing |
| M2 | Database, audit chain, login, agent registry, policies |
| M3 | Executor process and Docker sandbox |
| M4 | Gateway, approvals, emergency stop, incidents, costs |
| M5 | Python SDK, mock agent, governed agent, model providers, MCP gateway |
| M6 | The 12 demonstration scenarios |
| M7 | Command center |
| M8 | Docker Compose, setup scripts, clean install |
| M9 | Security, browser, load and dependency checks |
| M10 | Documents and commercial roadmap |

## Out of scope for the MVP

Multi-tenant accounts, single sign-on, hosted service, Kubernetes, and real adapters for
payments, deployments, sent email and raw credentials. Policies cover those action types, but
AEGIS has no adapter for them, so it cannot run them.
