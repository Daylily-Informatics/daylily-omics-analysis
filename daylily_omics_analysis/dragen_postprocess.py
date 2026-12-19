"""Explicit native DRAGEN assets for caller-free downstream analysis."""

from pathlib import PurePosixPath


def enabled(config):
    section = config.get("dragen_postprocess")
    if section is None:
        return False
    if not isinstance(section, dict) or type(section.get("enabled")) is not bool:
        raise ValueError("dragen_postprocess requires an explicit enabled boolean")
    return section["enabled"]


def asset(config, sample, role):
    if not enabled(config):
        raise ValueError("Native DRAGEN postprocessing is not enabled")
    samples = config["dragen_postprocess"].get("samples")
    if not isinstance(samples, dict) or not isinstance(samples.get(str(sample)), dict):
        raise ValueError(f"Missing explicit DRAGEN assets for analysis unit {sample!r}")
    value = samples[str(sample)].get(role)
    if not isinstance(value, str) or not PurePosixPath(value).is_absolute():
        raise ValueError(f"DRAGEN {sample!r} asset {role!r} must be an absolute path")
    return value
