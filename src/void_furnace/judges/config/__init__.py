"""Judge-config markdown files (front-matter + taxonomy + output schema).

Packaged as a resource subpackage so callers + tests can locate the
``.md`` files via ``importlib.resources.files("void_furnace.judges.config")``
from any cwd -- mirroring how prompt templates live under
``void_furnace.prompts``.
"""
