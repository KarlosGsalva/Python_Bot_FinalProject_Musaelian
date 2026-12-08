# Local development

These commands set up the uv workspace, run Marketplace tests and verify the independent Marketplace installation. Verification used Linux x86-64, uv 0.13.13 and uv-managed CPython 3.14.10.

## Prerequisites

Start in the repository root with `uvx` available. Use a temporary directory for the uv cache, tool environment and project environments. With a fresh cache, the launcher and locked dependencies require package index access. Cached offline verification reused an already populated cache and an installed managed interpreter.

```bash
workspace_env=$(mktemp -d /tmp/marketplace-workspace.XXXXXXXX)
export UV_CACHE_DIR="$workspace_env/cache"
export UV_TOOL_DIR="$workspace_env/tools"

uvx --from uv==0.13.13 uv --version
```

If the managed interpreter is missing, install it before disabling automatic downloads. This command downloads CPython 3.14.10 when needed and keeps the executable in uv's managed Python directory.

```bash
uvx --offline --from uv==0.13.13 uv python install 3.14.10 --no-bin
```

```bash
export UV_PYTHON_DOWNLOADS=never
uvx --offline --from uv==0.13.13 uv python find --managed-python --system 3.14.10
```

Check that the version command reports `uv 0.13.13` and the interpreter lookup returns the managed CPython 3.14.10 path. In the following commands, `--offline` tells `uvx` to reuse the cached uv launcher. The `uv sync` commands can fetch locked packages from the package index.

## Development environment

The root project manages the lockfile and development tools. Marketplace is the workspace member and owns its package metadata. [Workspace configuration](../../pyproject.toml) · [Marketplace package configuration](../../services/marketplace/pyproject.toml)

From the repository root, synchronize Marketplace and the root `dev` group into the temporary development environment. The absolute environment path keeps this setup separate from the repository's `.venv`.

```bash
UV_PROJECT_ENVIRONMENT="$workspace_env/dev" \
  uvx --offline --from uv==0.13.13 uv sync --locked --all-packages --group dev
```

## Marketplace tests

From the repository root, collect and run the Marketplace suite in the development environment. The tests use the installed editable workspace package and run without external infrastructure.

```bash
"$workspace_env/dev/bin/python" -I -B -m pytest -o "cache_dir=$workspace_env/pytest-cache" \
  --collect-only services/marketplace/tests

"$workspace_env/dev/bin/python" -I -B -m pytest -o "cache_dir=$workspace_env/pytest-cache" \
  services/marketplace/tests
```

Pytest also discovers Marketplace tests by default through the root `testpaths` setting. Keep the service path explicit when verifying Marketplace independently. The current smoke test verifies package import. Marketplace has no executable domain or application code yet, so run the coverage commands starting with the first executable core in the initial identity implementation.

### Marketplace core coverage

Coverage.py discovers Python files under `services/marketplace/src/marketplace/`, including unimported files. The report selects feature-local `domain.py` and `application.py` modules and Python modules inside `domain/` and `application/` packages, including nested packages. These path names are reserved for Marketplace core. The report excludes package initializers. Keep those files for package scaffolding and put executable core behavior in the measured modules. A task introducing core outside these paths must update the root coverage patterns and verify report membership in the same change. [Coverage and quality gates](../engineering/TESTING_STRATEGY.md#4-coverage-and-quality-gates)

Run the mandatory statement-only gate from the repository root. Coverage below 90% fails the command.

```bash
COVERAGE_FILE="$workspace_env/.coverage.marketplace-line" \
  "$workspace_env/dev/bin/python" -I -B -m pytest -o "cache_dir=$workspace_env/pytest-cache" \
  services/marketplace/tests --cov --cov-config=pyproject.toml \
  --cov-report=term-missing --cov-fail-under=90
```

Collect the branch diagnostic separately over the same files. Test failures and coverage report errors fail the command. The diagnostic has no numerical threshold.

```bash
COVERAGE_FILE="$workspace_env/.coverage.marketplace-branch" \
  "$workspace_env/dev/bin/python" -I -B -m pytest -o "cache_dir=$workspace_env/pytest-cache" \
  services/marketplace/tests --cov --cov-config=pyproject.toml \
  --cov-branch --cov-report=term-missing -W error::pytest_cov.PytestCovWarning
```

Pytest stores its cache under `$workspace_env/pytest-cache`. The coverage commands print separate terminal reports and save their data to `.coverage.marketplace-line` and `.coverage.marketplace-branch` under `$workspace_env`. The `-B` flag keeps Python from writing bytecode into the checkout.

## Marketplace runtime environment

From the repository root, install Marketplace into a separate environment with the root lockfile. The command excludes development tools and installs a regular wheel. Marketplace currently declares no runtime dependencies.

```bash
UV_PROJECT_ENVIRONMENT="$workspace_env/runtime" \
  uvx --offline --from uv==0.13.13 uv sync --locked --package marketplace --no-default-groups --no-editable
```

Run the import check from the temporary directory using the runtime interpreter in isolated mode. The check prints the package path under the runtime environment's `site-packages` directory.

```bash
(
  cd "$workspace_env" || exit
  "$workspace_env/runtime/bin/python" -I - <<'PY'
import platform
import sysconfig
from pathlib import Path

import marketplace

assert platform.python_implementation() == "CPython"
assert platform.python_version() == "3.14.10"
package_path = Path(marketplace.__file__).resolve()
site_packages = Path(sysconfig.get_path("purelib")).resolve()
assert package_path == site_packages / "marketplace" / "__init__.py"
print(package_path)
PY
)
```
