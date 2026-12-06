# Redis admission control

## Context
AgentCOGS must attribute LLM cost per customer under retries and shared caches.

## Constraints
Integer micros. Fail-open default. No ORM.

## Alternatives
Alternatives that were real are listed in the plan paper notes.

## Decision
Redis admission control as implemented in this repository.

## Consequences
See tests linked from WALKTHROUGH.md claims.

## Test
See docs/engineering/claims.yaml.

## Reopen when
A second resource, a scheduler energy log, or a requirement to enforce by default.
