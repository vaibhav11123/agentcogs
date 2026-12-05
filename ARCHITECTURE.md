# Architecture

Context, containers, and components for AgentCOGS.

## Context

Callers are SDK clients that wrap LLM work. AgentCOGS attributes cost per customer, admits against a budget hold, and stores a Postgres ledger. Redis holds in-flight reservations. MCP Watchdog is out of scope.

Figures: [docs/diagrams/context.svg](docs/diagrams/context.svg).

## Containers

- **SDK** (`src/agentcogs`) — `run()`, outbox, pricing lanes
- **API** (`backend/app`) — ingest, admissions, budget read, reconcile
- **Postgres** — `cost_events`, `ledger_facts`, `reservations`, receipts
- **Redis** — spent, holds hash, `{tag}:held`, fencing markers

Figures: [docs/diagrams/containers.svg](docs/diagrams/containers.svg).

## Components

Ingest commits the fact then settles Redis. Pricing maps provider usage to lanes. Admission reserves under `run_id`. Reconcile compare-and-sets spent from receipts.

Figures: [docs/diagrams/components.svg](docs/diagrams/components.svg), [docs/diagrams/dollar-sequence.svg](docs/diagrams/dollar-sequence.svg), [docs/diagrams/crash-sequence.svg](docs/diagrams/crash-sequence.svg), [docs/diagrams/admission-states.svg](docs/diagrams/admission-states.svg), [docs/diagrams/outbox-states.svg](docs/diagrams/outbox-states.svg), [docs/diagrams/segment.svg](docs/diagrams/segment.svg).
