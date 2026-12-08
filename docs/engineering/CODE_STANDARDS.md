# Code Standards

**Project:** `Python_Bot_FinalProject_Musaelian`\
**Version:** 0.1\
**Status:** Section 2's workspace convention, Section 3's size and complexity review triggers and Section 5's initial Marketplace core tooling are owner-approved. Existing approved constraints remain in force. Other proposed conventions and tooling details require separate approval.

## 1. Scope

This standard governs production code organization, dependency direction, naming, typing, readability and maintainability. It applies to all three services, with appropriate conventions for tests, migrations and generated files.

The [main specification](../product/REQUIREMENTS.md) owns mandatory technical constraints (Section 5) and maintainability requirements (NFR-05). Feature specifications own business behavior. Follow the relevant architecture and engineering documents as they are adopted. Do not duplicate business rules or introduce architecture changes through code conventions.

## 2. Code organization and modularity

- Apply strategic and tactical DDD, Clean Architecture, Ports and Adapters, SOLID, Separation of Concerns, high cohesion and low coupling. Model behavior and business invariants rather than organizing the system around frameworks or database tables.
- Organize code by business feature or bounded context first, then by responsibility within that boundary. Keep each service independently deployable and its core independent of the other services' internal models.
- Create a directory or package only for an existing responsibility, a meaningful architectural boundary or a required tooling convention. Give it a descriptive name. Keep the structure as shallow as the actual responsibilities permit.
- Do not create empty packages, speculative layers, placeholder modules or one-file wrapper packages merely to match a target directory tree. A cohesive feature may start with a small number of modules and grow as needed.
- Split modules when responsibilities, change drivers, dependency direction or testability justify it. Do not create one file per class by default or split cohesive behavior solely to satisfy a metric.
- Avoid generic dumping grounds such as `utils`, `helpers`, `common` and `misc`. Name reusable code after its purpose. Extract shared behavior only when a genuine common responsibility exists; similar-looking code in different bounded contexts does not necessarily represent the same concept.
- Keep package initialization minimal. Avoid wildcard re-exports, import-time I/O and hidden initialization. Keep tests discoverable by service and feature, with test-specific helpers separated from production code.
- Do not introduce a new service, bounded context, architectural layer or cross-service shared library merely to organize files. Follow approved boundaries and obtain approval for material architecture changes.
- Apply YAGNI and KISS. Implement only code necessary to satisfy approved requirements and acceptance criteria. Do not introduce unused functionality, speculative abstractions, unnecessary wrappers, premature generalization or hypothetical extension points. Prefer the simplest correct implementation that preserves security, correctness and maintainability.

### Workspace and service packages

Use a uv workspace in this monorepo. The non-distributable root coordinates workspace membership and centralizes initial Ruff, ty, pytest and coverage tooling. Commit a single `uv.lock` for all members at the workspace root and keep one root `.python-version` interpreter pin. Each service is an independent Python package with a `src` layout, its own `pyproject.toml` declaring its runtime dependencies, and service-local tests.

#### Target layout

```text
Python_Bot_FinalProject_Musaelian/
├── pyproject.toml
├── uv.lock
├── .python-version
├── services/
│   ├── marketplace/
│   │   ├── pyproject.toml
│   │   ├── src/marketplace/
│   │   └── tests/
│   ├── telegram_gateway/
│   │   ├── pyproject.toml
│   │   ├── src/telegram_gateway/
│   │   └── tests/
│   └── notification/
│       ├── pyproject.toml
│       ├── src/notification/
│       └── tests/
└── docs/
```

Start with the workspace root and Marketplace package. Add Telegram Gateway and Notification Service packages when their respective implementation begins. List only introduced services as explicit workspace members and create their directories when needed. Select the build backend and exact executable workspace configuration when introducing the root and Marketplace package.

uv resolves requirements across the workspace into the single lockfile. Raise dependency conflicts that block independent service operation for architectural review and preserve service isolation while resolving them. Verify each service's installation and imports in isolation during packaging and deployment. The isolated production installation and image must contain only the selected service and its required runtime dependencies. Use this isolated check to verify dependency declarations, since a shared development environment can make undeclared dependencies available.

As each executable core is introduced, run its own applicable Ruff lint and format checks, ty checks, and infrastructure-free domain and application unit tests. Measure line coverage for each service's core separately and enforce the 90% minimum per service, even when a workspace-wide report is available. Collect branch coverage separately as a diagnostic. Keep C901 separate from mandatory lint enforcement at the review threshold of 10. [Testing Strategy](TESTING_STRATEGY.md#4-coverage-and-quality-gates)

## 3. Size and complexity

The preferred sizes guide maintainability. Exceeding a review trigger requires a maintainability review. Reviewers may accept larger or more complex code with a documented rationale.

| Metric | Preferred size | Review trigger |
|---|---:|---:|
| Handwritten production Python module | Up to 200 physical lines | Above 300 physical lines |
| Function or method | Up to 30 physical lines | Above 50 physical lines |
| Cyclomatic complexity per callable | — | Above 10 |

Count physical source lines, including comments, docstrings and blank lines, for module size. For callable length, count its definition through the end of its body, including comments, docstrings and blank lines within that span. Use a consistent static-analysis rule when configured. Remaining tooling decisions are tracked under [OQ-040](../product/OPEN_QUESTIONS.md).

When a changed module or callable exceeds a review trigger, examine responsibility, branching, dependencies and testability. Extract cohesive behavior when it improves the design. Document a brief rationale in the review when retaining the implementation. Do not add wrappers, compress formatting, suppress checks or fragment cohesive code to manipulate metrics.

Prefer guard clauses, named intermediate values and small focused operations over deep nesting or long conditional chains. Avoid boolean flags that select unrelated behaviors; use explicit operations where appropriate.

Generated code and handwritten migrations are not subject to ordinary module-length thresholds when their structure is dictated by their purpose. Tests should remain readable and focused, without imposing production size thresholds mechanically. These exceptions do not exempt handwritten production changes from the separately approved iteration budget.

The separate hard limit of 300 changed production lines per iteration still counts additions plus deletions across the task. An accepted maintainability exception does not change this limit.

## 4. Dependency direction and interfaces

- Domain code uses pure Python and expresses business invariants without importing Telegram, HTTP, ORM, database, cache or broker frameworks. Application use cases depend on domain behavior and explicit ports, not production adapters.
- Adapters implement ports and translate transport or persistence representations. Keep framework validation, ORM mappings, network I/O and serialization at the appropriate boundaries. Wire concrete dependencies at a service composition root.
- Use cases own authorization, orchestration and transaction intent. Do not put business decisions in Telegram handlers, HTTP endpoints, ORM hooks or generic repositories.
- Make dependencies explicit through constructor or function parameters. Avoid service locators, mutable global service state and circular imports. Do not introduce interfaces or abstract base classes for every concrete implementation without a useful boundary.
- Do not share domain entities, ORM models or database queries across services. Use versioned contracts for service communication; do not expose internal domain or persistence objects as public contracts by default.
- Use approved dependencies only. The mandatory stack, compatibility requirements and forbidden packages are defined in the main specification. Add dependencies for concrete needs, not speculative convenience.

## 5. Naming, formatting and typing

- Use English for identifiers, code, comments, docstrings and logs. Apply NFR-08 to Russian Telegram interaction for users and administrators. Use the domain glossary for business terminology.
- Use `snake_case` for modules, packages, functions and variables; `PascalCase` for classes; `UPPER_CASE` for constants. Use descriptive names, affirmative boolean names where practical and a leading underscore for non-public implementation details.
- Prefer names that express intent and units, such as `rental_price`, `distance_meters` and `expires_at`. Avoid ambiguous abbreviations and unnecessary prefixes. Follow Python naming conventions and project terminology rather than inventing synonyms.
- Use Ruff for formatting, linting and import organization once configured. Keep executable tool configuration authoritative; do not maintain a separate duplicate rule list in this document. Do not add blanket suppressions or change quality thresholds to make a task pass.
- Prefer explicit absolute imports within service packages. Group standard-library, third-party and local imports consistently. Avoid wildcard imports and `sys.path` manipulation.
- Type function parameters and return values in domain/application code and public interfaces. Use precise types, value objects and enums where they express domain distinctions. Prefer modern Python typing syntax; avoid unnecessary `Any`, unchecked casts and unscoped type-checking suppressions.
- Use the selected project type checker once configured. Keep runtime validation at trust boundaries.

### Initial Marketplace core tooling

Use uv 0.13.13 and uv-managed CPython 3.14.10. Set the supported Python range to `>=3.14,<3.15`, pin `3.14.10` in `.python-version`, and set `tool.uv.python-preference` to `only-managed`.

Pin `pytest==9.2.0`, `pytest-cov==7.1.0`, `ruff==0.17.6` and `ty==1.3.0` as direct dependencies in the `dev` dependency group. pytest-cov supplies coverage.py transitively. The compatibility lock resolved coverage.py 7.18.0.

- **Ruff.** Target `py314` at 88 columns. Select `E4`, `E7`, `E9`, `F`, `I`, `UP`, `B`, `ANN` and `PGH003` for normal linting. Use Ruff for formatting and run `ruff check --select C901` separately with `lint.mccabe.max-complexity = 10`. A finding triggers the maintainability review in Section 3. Either correct the design or document why it should be retained.
- **ty.** Use ty 1.3.0 as the sole mandatory type checker. Set `tool.ty.environment.python-version` to `3.14`. In `tool.ty.rules`, set `missing-type-argument` and `blanket-ignore-comment` to `error` and `possibly-unresolved-reference` to `warn`. A warning-only run exited 1 under the default policy, which remains in effect. Address warnings on their merits. Unreachable code remains a code-review concern because ty 1.3.0 has no `unreachable` rule.
- **Annotations and ignores.** Require typed domain and application functions and typed public interfaces, protocols and generics. The unannotated fixture passed ty and triggered Ruff `ANN001` and `ANN201`. Ruff `PGH003` rejected blanket `# type: ignore` and accepted the code-specific fixture. ty's `blanket-ignore-comment` rejected blanket `# ty: ignore`.
- **Tests and coverage.** Use pytest and pytest-cov. Set source paths when the service package layout exists. Apply the 90% line-coverage minimum to each relevant service's domain and application core separately, and collect branch coverage as a diagnostic. [Testing Strategy](TESTING_STRATEGY.md#4-coverage-and-quality-gates)

On Linux x86-64, a temporary project locked and synchronized all four development tools together with the pinned Python and uv. Smoke tests exercised passing and failing lint, formatting, typing and coverage checks. Separate fixture runs passed at 100% line coverage and failed at 75% against the 90% minimum. The branch diagnostic recorded one of two branches covered with all lines covered. These measurements apply to the temporary fixtures.

Use this baseline to introduce executable configuration and `uv.lock` in the relevant foundation tasks. Once present, those files are authoritative for exact installed dependency versions and enforced checks. Keep configuration details in their executable source as the tooling evolves.

## 6. Behavior, errors and readability

- Keep functions and methods focused on a single coherent operation. Prefer explicit control flow, early validation and clear state transitions. Avoid clever expressions, hidden side effects and mutable default arguments.
- Keep invariants close to the domain objects or policies that own them. Centralize each rule in its owning context instead of reproducing it in multiple entry points. Reuse behavior without coupling unrelated contexts.
- Represent expected business failures explicitly through consistent domain/application errors or result types. Translate them to transport-specific responses in adapters. Catch specific exceptions; preserve causes when translating failures. Never silently swallow failures. Handle broad exceptions only at deliberate boundaries with defined recovery or reporting.
- Follow approved monetary and UTC timestamp conventions. Do not introduce floating-point money, naive timestamps or implicit transaction boundaries.
- Use asynchronous interfaces where actual asynchronous I/O is required. Keep pure calculations synchronous unless an approved design requires otherwise. Do not block an event loop with synchronous I/O or prolonged CPU work.
- Write comments for rationale, constraints and non-obvious trade-offs, not obvious syntax. Document public interfaces and non-obvious invariants, side effects or error contracts when names and types alone are insufficient. Keep comments and docstrings consistent with behavior.
- Never embed credentials or sensitive user data in source, examples or logs. Follow the approved standard-library logging restriction and applicable security policies.

## 7. Verification and review

Apply this standard to new and changed code. Review affected neighboring code where needed to preserve invariants and dependencies; do not turn a bounded task into unrelated cleanup.

For applicable code changes, verify:

- New packages and modules have justified responsibilities and obey service and layer boundaries.
- Size and complexity review triggers are assessed. Record the review outcome and a concise rationale for any retained exceedance.
- Names, types, imports, errors and public interfaces are clear and consistent.
- Relevant configured Ruff, type-checking and test checks pass without weakened rules or unrelated suppressions.
- Business behavior remains covered by the approved TDD and testing strategy; domain/application unit tests do not require external infrastructure.

Report material deviations and verification results. Configure enforceable checks incrementally with the relevant tooling task; do not claim a metric is enforced by CI until that configuration exists and has been verified.
