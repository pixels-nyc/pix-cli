"""
TypeSafe System One Python Protocol & Fast Classifier Evaluator.

Provides Python parity with the TypeSafe System One TypeScript client:
1. Nested state path validation (e.g., `support.tickets[0].message`).
2. Structured classifier requests (`noul`, `choice`, `score`).
3. Single-turn hybrid gating (Pattern A) and agentic tool trace verification (Pattern B).
4. Standalone fast model resolution for agent holdups (bypassing heavy multi-turn agent harnesses).

The implementation lives in magic/classify.py, telemetry.py, cache.py,
gate.py, steering.py, and cascade.py. Those fragments are loaded into
this module's own namespace (not imported as submodules) so the import
surface, shared globals, and `system_one.*` mock patch-points stay
exactly as before. Tracebacks still point at the fragment files.
"""
import os
import sys

_src_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _src_dir not in sys.path:
    sys.path.insert(0, _src_dir)


def _load_system_one_part(name):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".py")
    with open(path, "r", encoding="utf-8") as handle:
        src = handle.read()
    code = compile(src, path, "exec")
    exec(code, globals())


# Sibling fragments import each other as modules (classify ->
# telemetry/cache, steering -> classify). Those helpers live in this
# shared namespace, so importing the fragment files as modules would
# rebind them to *different* objects and break the `system_one.*` mock
# patch-points the tests rely on. Seed sys.modules aliases so the
# fragment's own import statements resolve to this shared module.
sys.modules.setdefault("system_one", sys.modules[__name__])
# Fragment cross-imports (classify -> cache/telemetry, steering ->
# classify) must bind the shared-namespace objects, not fresh duplicate
# modules, or `system_one.*` mock patch-points split. Alias every
# fragment name to this module before loading; dependencies exec first
# (telemetry, cache) so their names exist when later fragments import
# them through the alias.
for _alias in ("telemetry", "cache", "classify", "gate", "steering",
               "cascade", "magic.telemetry", "magic.cache",
               "magic.classify", "magic.gate", "magic.steering",
               "magic.cascade"):
    sys.modules.setdefault(_alias, sys.modules[__name__])

for _part in ("telemetry", "cache", "classify", "gate", "steering", "cascade"):
    _load_system_one_part(_part)

del _load_system_one_part
del _part
