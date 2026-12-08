# Local development

These commands set up the uv workspace and verify the installed Marketplace package. They were verified on Linux x86-64 with uv 0.13.13 and uv-managed CPython 3.14.10.

## Prerequisites

Start in the repository root with `uvx` available and CPython 3.14.10 installed through uv. Use a fresh temporary directory for the uv cache, tool environment and project environments. `uvx` obtains the pinned uv version for this setup and uses the temporary cache. Disabling Python downloads makes the commands use the existing managed interpreter.

```bash
workspace_env=$(mktemp -d /tmp/marketplace-workspace.XXXXXXXX)
export UV_CACHE_DIR="$workspace_env/cache"
export UV_TOOL_DIR="$workspace_env/tools"
export UV_PYTHON_DOWNLOADS=never

uvx --from uv==0.13.13 uv --version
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
