# AgentCOGS documentation

AgentCOGS is customer-level AI unit economics for a B2B product: each LLM call attributed to the customer who caused it, set against that customer's monthly fee. AI margin is `(monthly fee − attributed AI cost) / monthly fee`. It is not total customer profitability.

Start with the handbook: [../WALKTHROUGH.md](../WALKTHROUGH.md) · [../ARCHITECTURE.md](../ARCHITECTURE.md)

**Open source:** [OPEN_SOURCE.md](OPEN_SOURCE.md) · **Contributing:** [../CONTRIBUTING.md](../CONTRIBUTING.md)

## Deploy

Production (Railway + Vercel + DNS): **[DEPLOY.md](DEPLOY.md)** — 0.3.x needs migrations `006`/`007`; `/health/ready` reports if `reservations` is missing.

## SDK integration (start here)

| Doc | Audience |
|-----|----------|
| [LOCAL.md](LOCAL.md) | One machine. No Docker, no Postgres, one priced sample |
| [quickstart.md](quickstart.md) | First event. Path A is a recorded cost. Path B is a real model call |
| [cost-methodology.md](cost-methodology.md) | Fee minus attributed AI cost, and what that leaves out |
| [budget-semantics.md](budget-semantics.md) | Pre-check vs `POST /v1/admissions`, and what is not a hard cap |
| [concepts/customer-id.md](concepts/customer-id.md) | Tenant mapping and rules |
| [troubleshooting.md](troubleshooting.md) | Empty dashboard, config errors, outbox, JWT/migrate |
| [accounting-bench.md](accounting-bench.md) | Duplicates, crashes, and concurrency |
| [fault-injection.md](fault-injection.md) | Redis dies mid-ingest, a hold crashes mid-flight, zero ledger drift |
| [integrations/fastapi.md](integrations/fastapi.md) | `AgentCOGSMiddleware` |
| [integrations/langgraph.md](integrations/langgraph.md) | `agentcogs_run()` helper |
| [integrations/litellm.md](integrations/litellm.md) | Optional LiteLLM proxy callback |
| [integrations/customer-import.md](integrations/customer-import.md) | Pre-seed customers (optional) |
| [integrations/slack.md](integrations/slack.md) | Cost spike alerts via Incoming Webhook |

**Canonical script:** `examples/hello_agentcogs.py` (repo root). `agentcogs compare` checks cost per successful task.

## Local development

Scripts, smoke tests, and terminal captures: **[demo-paths.md](demo-paths.md)** (contributor reference).
