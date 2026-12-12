"""Unsloth Remote - a loopback MCP gateway and Telegram bridge for Unsloth Studio.

The package is deliberately import-light: importing it performs no I/O, loads no
configuration and imports no optional or not-yet-existing module, so ``import
unsloth_remote`` is always safe (installer health checks rely on this).

Layout is frozen in ``docs/INTERFACES.md`` section 4.1.1; module owners are listed
in ``docs/TEAM.md``. ASCII-only on purpose: this docstring is printed by the
install and health scripts, which must not depend on the console code page.
"""

__version__ = "0.1.0a0"

__all__ = ["__version__"]
