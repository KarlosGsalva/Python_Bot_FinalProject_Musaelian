# Code Standards

**Project:** `Python_Bot_FinalProject_Musaelian`\
**Version:** 0.1\
**Status:** Section 3's size and complexity review triggers are owner-approved. Existing approved constraints remain in force. Other proposed conventions and tooling details require separate approval.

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

## 3. Size and complexity

The preferred sizes guide maintainability. Exceeding a review trigger requires a maintainability review. Reviewers may accept larger or more complex code with a documented rationale.

| Metric | Preferred size | Review trigger |
|---|---:|---:|
| Handwritten production Python module | Up to 200 physical lines | Above 300 physical lines |
| Function or method | Up to 30 physical lines | Above 50 physical lines |
| Cyclomatic complexity per callable | — | Above 10 |

Count physical source lines, including comments, docstrings and blank lines, for module size. For callable length, count its definition through the end of its body, including comments, docstrings and blank lines within that span. Use a consistent static-analysis rule when configured. Tool selection and configuration remain under [OQ-040](../product/OPEN_QUESTIONS.md).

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
- Use the selected project type checker once approved and configured. Type checking supports design correctness but does not replace runtime validation at trust boundaries.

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
