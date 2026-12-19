"""Resolve explicit YAML selectors to already-published prodv3 environments."""

import re


PRODV3_ENV_ROOT = "/fsx/references/runtime_assets/prodv3/environments"
PRODV3_ENV_ACTIVATE = "bin/util/activate_prodv3_env.bash"


def prodv3_env_prefix(env_yaml):
    """Resolve a repository environment YAML basename or rule-relative selector."""
    if not isinstance(env_yaml, str):
        raise ValueError("prodv3 env_yaml must select a versioned workflow environment")
    basename = env_yaml.removeprefix("../envs/")
    if not re.fullmatch(r"[A-Za-z0-9_]+_v[0-9]+(?:\.[0-9]+)+\.yaml", basename):
        raise ValueError(f"Invalid prodv3 environment YAML selector: {env_yaml!r}")
    return f"{PRODV3_ENV_ROOT}/{basename.removesuffix('.yaml')}"


def prodv3_env_inputs(env_yaml, *entrypoints):
    prefix = prodv3_env_prefix(env_yaml)
    basename = prefix.rsplit("/", 1)[1]
    return [
        f"workflow/envs/{basename}.yaml",
        f"{prefix}/conda-meta/history",
        *(f"{prefix}/{entrypoint}" for entrypoint in entrypoints),
    ]
