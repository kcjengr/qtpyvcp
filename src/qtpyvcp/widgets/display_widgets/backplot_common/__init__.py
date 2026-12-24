"""Renderer-independent backplot data layer.

This package turns a G-code program plus LinuxCNC machine state into plain
geometry (NumPy arrays and small dataclasses) with no rendering dependency.
The Qt Quick 3D backplot consumes this layer, so coordinate handling,
work-offset math, and rotary/kinematics shaping live in exactly one place.
"""

from .canon import DEFAULT_ROLE_COLORS, BackplotCanon
from .geometry import BackplotGeometry, OffsetTransition, PathGeometry

__all__ = [
    "DEFAULT_ROLE_COLORS",
    "BackplotCanon",
    "BackplotGeometry",
    "OffsetTransition",
    "PathGeometry",
    "load_geometry",
    "program_setup",
    "tool_offset_in_effect",
]


def load_geometry(*args, **kwargs):
    """Lazy re-export so importing the package does not pull in ``gcode``."""
    from .loader import load_geometry as _load_geometry

    return _load_geometry(*args, **kwargs)


def program_setup(datasource):
    """Lazy re-export, like :func:`load_geometry`."""
    from .loader import program_setup as _program_setup

    return _program_setup(datasource)


def tool_offset_in_effect(datasource):
    """Lazy re-export, like :func:`load_geometry`."""
    from .loader import tool_offset_in_effect as _tool_offset_in_effect

    return _tool_offset_in_effect(datasource)
