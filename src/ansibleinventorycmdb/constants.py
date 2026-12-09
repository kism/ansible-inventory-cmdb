"""Version tracking within the package."""

import os
from importlib.metadata import PackageNotFoundError, version

PROGRAM_NAME = "ansibleinventorycmdb"  # The package name; test__meta.py checks it against pyproject.toml
PROGRAM_REPO_URL = "https://github.com/kism/ansible-inventory-cmdb"

# The Worker bundles this package as plain files with no dist-info alongside, so there the lookup fails and
# version_string() takes the version from VERSION_ENV_VAR instead, which entry.py sets from a wrangler var.
try:
    PROGRAM_VERSION = version(PROGRAM_NAME)
except PackageNotFoundError:  # pragma: no cover
    PROGRAM_VERSION = "<unknown, please run uv sync>"

PROGRAM_NAME_WITH_VERSION = f"{PROGRAM_NAME} v{PROGRAM_VERSION}"
VERSION_ENV_VAR = "AIC_VERSION"

# Supplied at build time, because neither of the two places the version is actually read from ships a .git to
# look in: an installed wheel and the Worker bundle are both just the package's files. Set it in the environment
# for the server; the Worker gets it from a wrangler var, see entry.py.
COMMIT_SHA_ENV_VAR = "AIC_COMMIT_SHA"


def version_string() -> str:
    """Program name, version, and the build's commit sha if one was supplied. Shown in the page footer."""
    name = f"{PROGRAM_NAME} v{os.environ.get(VERSION_ENV_VAR) or PROGRAM_VERSION}"
    sha = os.environ.get(COMMIT_SHA_ENV_VAR, "")[:7]
    return f"{name}/{sha}" if sha else name
