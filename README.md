[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/vaibhav11123/agentcogs/blob/main/LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![CI](https://github.com/vaibhav11123/agentcogs/actions/workflows/ci.yml/badge.svg)](https://github.com/vaibhav11123/agentcogs/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/agentcogs.svg)](https://pypi.org/project/agentcogs/)
[![PyPI Downloads](https://static.pepy.tech/personalized-badge/agentcogs?period=total&units=NONE&left_color=BLUE&right_color=GREEN&left_text=downloads)](https://pepy.tech/projects/agentcogs)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/vaibhav11123/agentcogs/main/docs/assets/brand/10-agentcogs-lockup-white.png">
    <img alt="AgentCOGS" src="https://raw.githubusercontent.com/vaibhav11123/agentcogs/main/docs/assets/brand/1-agentcogs-lockup-primary.png" width="420">
  </picture>
</p>

The unit economics platform for AI SaaS.

Reading order: [WALKTHROUGH.md](WALKTHROUGH.md) · [ARCHITECTURE.md](ARCHITECTURE.md) · [docs/accounting-bench.md](docs/accounting-bench.md) · claims and counterexamples in the walkthrough index.

**Know which AI customers make you money, and which ones are eating your margins.**

AgentCOGS connects each customer's AI usage cost to the monthly fee, so a B2B company can see that contribution margin before the month ends.

**Which customer stops making money this month.** The blended total can look fine while one fee no longer covers the AI cost.

```bash
pip install agentcogs
```

**The ledger survives a crash.** Kill Redis in the middle of an ingest and crash a budget hold mid-flight; the ledger still matches what the client sent, to the micro-USD.

```bash
bash scripts/fault_injection.sh   # Postgres and redis-server, no Docker, about five seconds
```

```text
checkpoint                    runs  ledger  receipts  redis   held   holds  reserved  ready
----------------------------  ----  ------  --------  ------  -----  -----  --------  -----
start                         0     0       0         0       0      0      0         yes
api killed with hold open     0     0       0         0       60000  1      1         yes
api restarted, hold rebuilt   0     0       0         0       60000  1      1         yes
before redis kill             313   101307  101307    101307  60000  1      1         yes
load finished, redis dead     1000  323937  101970    down    down   down   1         no
redis restarted empty         1000  323937  101970    0       0      0      1         no
api restarted, holds rebuilt  1000  323937  323937    323937  60000  1      1         yes
converged                     1001  365937  365937    365937  0      0      0         yes
ZERO DRIFT: ledger = receipts = redis spent = 365937 micro-USD, 1001 runs, 0 holds open
```

<a href="docs/media/fault-injection.mp4"><img src="docs/media/fault-injection-poster.png" alt="The harness output: the checkpoint table ends at converged, with ledger = receipts = redis spent = 365937 micro-USD, 1001 runs and 0 holds open." width="880"></a>

*The harness run above, replayed at reading speed: 1,001 runs, 0 micro-USD of drift, 0 holds open. `bash scripts/fault_injection.sh` reproduces it in about five seconds.*

**Reproduced 18 December 2026, four consecutive runs from a clean clone of `main` at `8ead02b`:** 1,001 runs each, client total 365,937 micro-USD, **0 micro-USD of drift in every run**, ledger = receipts = Redis spent = 365,937, 0 open holds, recovery 0.74–0.80 s from the Redis restart. Environment Python 3.10.12, PostgreSQL 16.2, Redis 7.2.5. What it holds under, what it does not cover, and the three things a clean machine needs before the one command works: [docs/fault-injection-reproduction.md](docs/fault-injection-reproduction.md).


Money columns are micro-USD, and `down` means Redis was not reachable. The harness kills the API with SIGKILL while a hold is open, kills Redis with SIGKILL while ingest is in flight, and fails if either kill did not land. Every number in the table is checked against the client's own total: [docs/fault-injection.md](docs/fault-injection.md) has the sequence, the drift checks, and what this does not prove.

Open-source Python SDK. Self-hosted dashboard. Customer-level AI margin.

The package is the SDK. The customer list is the dashboard, and you run it yourself. A hosted API is not serving. Demo: [agentcogs.vercel.app](https://agentcogs.vercel.app).

A run can include per-call token lanes and cache-write segments. The server prices those in integer micro-USD and splits a nested cache write across the calls that used it. The same run with a different bill is rejected. Budget enforcement stays off until a workspace turns it on. On the self-hosted API, `POST /v1/admissions` reserves under `run_id` so concurrent estimates past the cap cannot both return `ok`; `GET /v1/budget` only reads. `agentcogs compare` checks cost per successful task against a baseline. Details: [docs/budget-semantics.md](docs/budget-semantics.md) · [WALKTHROUGH.md](WALKTHROUGH.md).

On this computer, with no Docker and no separate database:

```bash
pip install agentcogs
agentcogs init
agentcogs doctor
agentcogs start
```

`init` creates a local ledger, prices one sample OpenAI call for `customer_001` at $0.0246, and leaves enforcement off. It does not call a model. With no API key, a later call inside `run(customer_id=...)` is priced from the response and stored in that same file. `examples/own_customer.py` does this for customer `acme`. `start` serves the ledger at `http://127.0.0.1:3000`. An existing ledger is kept unless you pass `--yes`. Production still uses Postgres and Redis, as in [docs/DEPLOY.md](docs/DEPLOY.md). The local commands are described in [docs/LOCAL.md](docs/LOCAL.md).

<img src="docs/assets/screenshots/terminal-own-customer.png" alt="Local init records the sample at 24600 micros. A stand-in call for customer acme is then stored at 27750 micros. status shows 2 events and enforcement still false." width="560">

<img src="docs/assets/priced-usage.gif" alt="Local init records 24600 micros with enforcement off. A stand-in OpenAI and Anthropic call then posts total_usd 0.03288, including cache reads and cache writes." width="720">

| | |
| --- | --- |
| Look at the sample | [agentcogs.vercel.app](https://agentcogs.vercel.app) → **Open Patternstack**. Fictional data, as of 14 Nov 2026. Nothing to type. |
| Run your own customers | Self-host, choose **Create my workspace**, then point the SDK at `http://localhost:8000`. |
| Hosted | Not serving. |

<img src="docs/assets/patternstack.gif" alt="Opening the fictional Patternstack sample. AI margin is 74.6%. Vellum Research is 29.0% so far and the month ends near −52.2%." width="840">

---

## What does the number mean?

AI margin is `(monthly fee − attributed AI cost) / monthly fee`. It is the contribution of the fee after attributed AI cost. It is not total customer profitability, and it is not accounting gross margin. The full rules are in [docs/cost-methodology.md](https://github.com/vaibhav11123/agentcogs/blob/main/docs/cost-methodology.md). People, infrastructure, support, payment processing, refunds, discounts, credits, and proration are outside it. Pace is a straight line from the cost so far. It does not forecast a change in behavior. The fee is the monthly amount on the account. You type it, or you pull that customer's Stripe subscription. The SDK does not invent it.

---

## Where does the cost come from?

The SDK does not call a model. Inside `agentcogs.run()`, an OpenAI or Anthropic call you make in the block is read from the response. A chat completion reports `prompt_tokens`. Cached tokens and cache writes on that object are part of the bill. The SDK prices those lanes with the book shipped in this package and posts that total. The server prices the same lanes and rejects the event if the two totals disagree by more than one micro-USD. Read a stream inside the block. The usage arrives when the stream ends. If the block makes no instrumented call, the posted cost is zero. If no customer is set, `run()` raises before the block.

```python
import os
from openai import OpenAI
import agentcogs

agentcogs.init()  # AGENTCOGS_API_KEY, AGENTCOGS_WORKSPACE_ID, AGENTCOGS_ENDPOINT
print(agentcogs.ping())
agentcogs.set_customer("acme")  # your tenant id, once per request

with agentcogs.run(workflow_id="support") as ctx:
    if os.environ.get("OPENAI_API_KEY"):
        OpenAI().chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "Say hi in one word."}],
            max_tokens=5,
        )

print(ctx.wait_for_ingest().accepted, ctx.run_id)
```

`python examples/hello_agentcogs.py` is that path. Set `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` and it makes one short call. With neither key, it posts a zero-cost run so you can see the row. Open that customer and type the monthly fee.

`python examples/one_run.py` posts one recorded cost of USD 0.84 for Vellum Research. It does not call a model.

`AGENTCOGS_ENDPOINT` defaults to `http://localhost:8000`.

---

## What does the fictional sample show?

Patternstack, as of 14 Nov 2026. Forty customers. The month so far looks healthy.

| | So far | If the calls continue |
| --- | ---: | ---: |
| AI cost | $39,613.25 | $84,885.54 |
| Fees | $155,918.00 | $155,918.00 |
| AI margin | 74.6% | 45.6% |

Vellum Research has spent USD 5,822.84 against a fee of USD 8,200: **29.0%** so far, 2,724 runs, and the largest node is `synthesize`. If that spend continues, the month ends near **−52.2%**. Pinnacle Claims is 35.0% so far and ends near −39.3%. The blended 74.6% does not show either of those.

<img src="docs/assets/screenshots/vellum-research.png" alt="Vellum Research customer detail. AI margin 29.0%, AI cost USD 5,822.84, fee USD 8,200, and the set_customer call that posts each run." width="880">

<img src="docs/assets/screenshots/patternstack-customers.png" alt="Patternstack customer list, fictional. AI margin 74.6%. Vellum Research is 29.0% and the month ends near −52.2%." width="880">

---

## How do you run your own customers?

From this repo:

```bash
cp .env.selfhost.example .env
secret=$(openssl rand -hex 32)
sed -i.bak "s/^JWT_SECRET=.*/JWT_SECRET=${secret}/" .env && rm -f .env.bak
docker compose up -d --build
```

Compose binds to `127.0.0.1` and requires `JWT_SECRET`. Open http://localhost:3000 and choose **Create my workspace**. No email. The next screen has the install command with your key in it.

```bash
pip install agentcogs
```

Point `AGENTCOGS_ENDPOINT` at `http://localhost:8000` if you have not already. Send one call, open that customer, and type the monthly fee.

Full steps: [docs/quickstart.md](https://github.com/vaibhav11123/agentcogs/blob/main/docs/quickstart.md). Self-host notes: [docs/DEPLOY.md](https://github.com/vaibhav11123/agentcogs/blob/main/docs/DEPLOY.md).

The FastAPI middleware is a separate extra: `pip install "agentcogs[integrations]"`.

---

## Who is it for?

Founders and the engineers who run a B2B product that sells one agent to many companies, priced as a monthly fee, with the model bill arriving as a single invoice. Support, research, claims, intake, document pipelines.

The category is customer-level AI unit economics. The same product is per-customer LLM cost tracking, multi-tenant attribution, and a budget check before the next call. Observability, a gateway, and billing answer different questions.

| Tool | The question it answers |
| --- | --- |
| LLM observability | Why did this call fail, or cost this much? |
| An LLM gateway | How do we route and manage model requests? |
| Billing | How much should we charge the customer? |
| AgentCOGS | Does this customer's fee still cover their AI cost? |

| You already have | AgentCOGS adds |
| --- | --- |
| Langfuse or LangSmith | The fee next to the cost, and whether that fee still covers it |
| LiteLLM | A callback you register. LiteLLM does not ship it. The proxy stays |
| Stripe | The subscription as the fee, and an optional meter for usage you already attributed |
| The provider invoice | A customer list to set against that one number. It does not reconcile the invoice |

---

## What can you connect?

| | |
| --- | --- |
| [FastAPI](https://github.com/vaibhav11123/agentcogs/blob/main/docs/integrations/fastapi.md) | Set the tenant from the request. Needs `agentcogs[integrations]` |
| [LangGraph](https://github.com/vaibhav11123/agentcogs/blob/main/docs/integrations/langgraph.md) | Wrap the graph |
| [LiteLLM](https://github.com/vaibhav11123/agentcogs/blob/main/docs/integrations/litellm.md) | A callback you copy in. It posts after the proxy call |
| [Customer import](https://github.com/vaibhav11123/agentcogs/blob/main/docs/integrations/customer-import.md) | Load names and fees before the first run |
| [Slack](https://github.com/vaibhav11123/agentcogs/blob/main/docs/integrations/slack.md) | A spike opens that customer |
| Stripe | Pull subscription fees. Push a daily usage meter |

Terminal proof for the SDK, the outbox, and a live call: [docs/demo-paths.md](https://github.com/vaibhav11123/agentcogs/blob/main/docs/demo-paths.md).

---

## What does the budget check do?

Before the block, the SDK asks whether this customer is already over `monthly_budget_usd`. Enforcement stays off until the workspace turns it on. While it is off, an exceeded budget does not stop the block. When the workspace turns enforcement on, `run()` raises `CustomerBudgetExceededError` and does not enter the block. A proxy callback records cost after the provider has already answered.

For a hard concurrent bound, use `POST /v1/admissions` (run-scoped reserve). Two callers that only hit the old pre-check can both pass; the admissions route will not give both `ok` past the cap. After a Redis restart, enforcing admission waits until holds are rebuilt from Postgres (`admissions:ready`). Full rules: [docs/budget-semantics.md](docs/budget-semantics.md).

---

## What is tested, and what is not?

Tested in this repo: a duplicate `run_id` is accepted as a duplicate and is not stored twice, and a retry that names another tenant keeps the customer stored on the first commit. Replay settles the stored event month. The outbox is written before the ingest POST. [`./scripts/accounting_bench.sh`](scripts/accounting_bench.sh) posted 10,000 unique runs, two tenants, and a 20% replay, at concurrency 1, 10, and 50, across five seeds. The ledger total was $3.239922 and the overshoot was 0. A naive spent-so-far add charged $0.648 extra. After a kill between the database commit and Redis settlement, recovery took 14.92 s with writers paused and 15.50 s with writers continuing. The chart is in [docs/accounting-bench.md](docs/accounting-bench.md). [`bash scripts/fault_injection.sh`](scripts/fault_injection.sh) kills Redis mid-ingest and crashes a hold mid-flight, then checks the ledger, the receipts, and the rebuilt Redis counter against the client's total: 1,001 runs, 0 micro-USD of drift, 0 holds left open ([docs/fault-injection.md](docs/fault-injection.md)). While enforcement is off, an exceeded budget does not stop the block, and when enforcement is on the check raises before the block. `agentcogs compare` checks cost per successful task against a baseline fixture.

Not a guarantee: linearizability, exactly-once delivery, a match against the provider invoice, refunds, credits, discounts, currency conversion, or a hard spend cap unless the estimate is an upper bound and holds survived Redis loss. `ping()` checks that your key and endpoint answer. `python -m agentcogs outbox status` shows what has not been delivered yet. Hostile Q&A: [WALKTHROUGH.md](WALKTHROUGH.md).

---

## Repo

| Path | |
| --- | --- |
| `src/agentcogs/` | The SDK. Required dependencies are shekel (OpenAI and Anthropic extras) and httpx |
| `backend/` | Ingest, admissions, margin, pace, budgets |
| `dashboard/` | The customer list |
| `examples/hello_agentcogs.py` | Ping, one run, and `wait_for_ingest()` |
| `examples/one_run.py` | One recorded cost of USD 0.84, no model call |
| `WALKTHROUGH.md` | Claims, counterexamples, hostile questions |
| `ARCHITECTURE.md` | Components and data plane |
| `docs/cost-methodology.md` | What the fee and the cost include |
| `docs/` | [Index](https://github.com/vaibhav11123/agentcogs/blob/main/docs/README.md) |

- Sample: https://agentcogs.vercel.app
- Package: https://pypi.org/project/agentcogs/
- Source: https://github.com/vaibhav11123/agentcogs

Python SDK, FastAPI, Postgres, Redis, React. [MIT](https://github.com/vaibhav11123/agentcogs/blob/main/LICENSE). [Contributing](https://github.com/vaibhav11123/agentcogs/blob/main/CONTRIBUTING.md). [Security](https://github.com/vaibhav11123/agentcogs/blob/main/SECURITY.md).
