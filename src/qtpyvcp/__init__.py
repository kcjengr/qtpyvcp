# import sys;sys.path.append(r'~/.p2/pool/plugins/org.python.pydev.core_12.0.0.202402010911/pysrc')
# import pydevd; pydevd.settrace()

import os

from qtpyvcp.lib.types import DotDict

def _get_version():
    """Return the version number shown in the About window.

    Run from a git checkout, the number comes from git: the one stored when the
    checkout was installed does not change when it is updated. An installed
    package has no checkout around it and uses the number of the package.
    """
    import re
    import subprocess
    from importlib.metadata import version, PackageNotFoundError

    checkout = os.path.realpath(__file__)
    for _ in range(3):
        checkout = os.path.dirname(checkout)

    if os.path.exists(os.path.join(checkout, '.git')):
        try:
            described = subprocess.run(
                ['git', 'describe', '--tags', '--long',
                 '--match', 'v[0-9]*', '--match', '[0-9]*'],
                cwd=checkout, capture_output=True, text=True, timeout=5, check=True).stdout
        except (OSError, subprocess.SubprocessError):
            return "0.0.0+unknown"
        # release tag, changes since then, commit: v1.0.4-19-g4d5b6ebc
        parts = re.match(r'v?(\d+\.\d+\.\d+)\S*?-(\d+)-g(\w+)$', described.strip())
        if parts is None:
            return "0.0.0+unknown"
        base, distance, commit = parts.groups()
        return base if distance == '0' else f"{base}+{distance}.g{commit}"

    try:
        return version("qtpyvcp")
    except PackageNotFoundError:
        return "0.0.0+unknown"


__version__ = _get_version()

QTPYVCP_DIR = os.path.abspath(os.path.dirname(__file__))
TOP_DIR = os.path.dirname(QTPYVCP_DIR)

DEFAULT_CONFIG_FILE = os.path.join(QTPYVCP_DIR, 'yaml_lib/default_config.yml')

# globals
CONFIG = {}
OPTIONS = DotDict()
DIALOGS = {}
WINDOWS = {}
SETTINGS = {}

# for backward compatibility
from qtpyvcp.app import run
def run_vcp(*args, **kwargs):
    run(*args, **kwargs)
