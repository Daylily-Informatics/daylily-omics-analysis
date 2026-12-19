"""Persist native MultiQC DEBUG events independently of its temporary data tree."""

from contextlib import contextmanager
import logging
from pathlib import Path


@contextmanager
def durable_multiqc_log(path):
    """Use MultiQC's before_config hook after it initializes its log handlers.

    MultiQC retains its normal data/multiqc.log member and native cleanup. This
    additional native event sink stays on FSx on success, failure and node loss.
    The caller redirects stdout/stderr separately for early startup errors.
    """
    from multiqc.core import plugin_hooks

    destination = Path(path)
    if not destination.is_absolute() or not destination.is_relative_to('/fsx'):
        raise ValueError('MultiQC native log must be an absolute FSx path')
    destination.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(destination, mode='w', encoding='utf-8')
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(logging.Formatter(
        '[%(asctime)s] %(name)-50s [%(levelname)-7s]  %(message)s'
    ))
    logger = logging.getLogger()

    def attach():
        logger.addHandler(handler)

    hooks = plugin_hooks.hook_functions.setdefault('before_config', [])
    hooks.append(attach)
    try:
        yield
    finally:
        hooks.remove(attach)
        logger.removeHandler(handler)
        handler.close()
