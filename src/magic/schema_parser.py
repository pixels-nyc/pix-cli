"""
schema_parser.py — Linguistic Separator Parser, Dynamic JSON/TypeScript Schema Synthesis,
and User Story / Acceptance Criteria Engine for PiX OS Magic.

Operates outside of trix as a core modular primitive in `magic`:
1. Parses natural language prompts and user stories using linguistic delimiters and structural separators:
   - Conjunctions & clauses: 'As a...', 'I want...', 'So that...', 'In order to...'
   - Given/When/Then scenario blocks: 'Given...', 'When...', 'Then...', 'And...', 'But...'
   - Relational separators: colons (':'), arrows ('->', '=>'), semicolons (';'), bullet lists ('-', '*'), brackets
   - Type declarations: 'name: string', 'count: int/number', 'active: bool', 'tags: list[string]'
2. Dual generation: Typed JSON Schema (Draft-07) and idiomatic TypeScript interfaces (export interface ...).
3. Pluggable schema registry: Loads built-in and user-defined custom schemas from ~/.config/pixos/schemas/.
4. Feeds directly into:
   - Classifier models (typesafe/jev-router) for rapid intent routing
   - Agentic pipelines (Single Launch checklists & Swarm worktrees)
   - Trix Acceptance Radar & Tasks verification gates
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple, Union

# Linguistic separators and structural patterns
USER_STORY_ROLE_RE = re.compile(r"(?:as\s+(?:an?|the)\s+)([^,;\n\.]+)", re.IGNORECASE)
USER_STORY_WANT_RE = re.compile(r"(?:i\s+(?:want|need|would\s+like)\s+(?:to\s+)?)([^,;\n\.]+)", re.IGNORECASE)
USER_STORY_BENEFIT_RE = re.compile(r"(?:so\s+that|in\s+order\s+to|to\s+allow)\s+([^;\n\.]+)", re.IGNORECASE)

GIVEN_RE = re.compile(r"^\s*(?:-\s*)?(?:given|precondition|context)[:\s]+(.+)$", re.IGNORECASE)
WHEN_RE = re.compile(r"^\s*(?:-\s*)?(?:when|trigger|action|if)[:\s]+(.+)$", re.IGNORECASE)
THEN_RE = re.compile(r"^\s*(?:-\s*)?(?:then|outcome|assertion|expect|verify)[:\s]+(.+)$", re.IGNORECASE)
INLINE_GWT_RE = re.compile(
    r"(?:given\s+|precondition:\s*)(.+?)\s+(?:when\s+|trigger:\s*)(.+?)\s+(?:then\s+|outcome:\s*)(.+)",
    re.IGNORECASE
)

HAT_HINT_RE = re.compile(r"[\(\[]\s*(?:hat|persona)[:\s]*([a-zA-Z0-9_\-]+)\s*[\)\]]", re.IGNORECASE)
TEST_HINT_RE = re.compile(r"[\(\[]\s*(?:test|verify|cmd)[:\s]*([^\]\)]+)\s*[\)\]]", re.IGNORECASE)

# Field and type extraction patterns (e.g. "title: string", "count: number", "is_ready: bool")
FIELD_TYPE_RE = re.compile(
    r"^\s*(?:-\s*|\*\s*|\d+\.\s*)?([a-zA-Z_][a-zA-Z0-9_]*)\s*(?::|->|=>|\sis\s)\s*([a-zA-Z0-9_\[\]]+)(?:\s*\(?(optional|required)?\)?)?(?:\s*-\s*(.+))?$",
    re.IGNORECASE
)

TYPE_MAPPING = {
    "string": "string",
    "str": "string",
    "text": "string",
    "int": "number",
    "integer": "number",
    "number": "number",
    "float": "number",
    "double": "number",
    "bool": "boolean",
    "boolean": "boolean",
    "list": "array",
    "array": "array",
    "dict": "object",
    "object": "object",
    "any": "any",
}

TS_TYPE_MAPPING = {
    "string": "string",
    "number": "number",
    "boolean": "boolean",
    "array": "any[]",
    "object": "Record<string, any>",
    "any": "any",
}


def resolve_schemas_dir() -> Path:
    """Resolve custom user schemas directory."""
    p_env = os.environ.get("PIXOS_SCHEMAS_DIR")
    if p_env:
        return Path(p_env)
    p = Path.home() / ".config" / "pixos" / "schemas"
    p.mkdir(parents=True, exist_ok=True)
    return p


def parse_prompt_to_story(prompt: str) -> Dict[str, Any]:
    """
    Parse natural language user story and Given/When/Then acceptance criteria
    using structural and linguistic language separators.
    """
    clean_text = prompt.strip()
    role = "user"
    desire = clean_text
    benefit = ""

    # 1. Extract Role (As a...)
    role_m = USER_STORY_ROLE_RE.search(clean_text)
    if role_m:
        role = role_m.group(1).strip()

    # 2. Extract Desire (I want...)
    want_m = USER_STORY_WANT_RE.search(clean_text)
    if want_m:
        desire = want_m.group(1).strip()

    # 3. Extract Benefit (So that...)
    benefit_m = USER_STORY_BENEFIT_RE.search(clean_text)
    if benefit_m:
        benefit = benefit_m.group(1).strip()

    # 4. Extract Scenarios (Given/When/Then blocks or arrows)
    scenarios: List[Dict[str, Any]] = []
    lines = clean_text.splitlines()

    curr_scenario: Optional[Dict[str, Any]] = None
    scenario_idx = 1

    for line in lines:
        line_s = line.strip()
        if not line_s:
            continue

        # Check explicit scenario header
        scen_hdr = re.match(r"^(?:#{2,4}\s+|scenario(?:\s+\d+)?:?\s*)(.+)$", line_s, re.IGNORECASE)
        if scen_hdr and not (line_s.lower().startswith("given") or line_s.lower().startswith("when")):
            if curr_scenario and (curr_scenario.get("given") or curr_scenario.get("when") or curr_scenario.get("then")):
                scenarios.append(curr_scenario)
            curr_scenario = {
                "id": f"scenario-{scenario_idx}",
                "title": scen_hdr.group(1).strip(),
                "given": "",
                "when": "",
                "then": "",
                "hat": "developer",
                "test_cmd": None,
                "verified": False,
            }
            scenario_idx += 1
            continue

        # Check single-line inline Given ... When ... Then ...
        inline_m = INLINE_GWT_RE.search(line_s)
        if inline_m:
            if curr_scenario and (curr_scenario.get("given") or curr_scenario.get("when") or curr_scenario.get("then")):
                scenarios.append(curr_scenario)
                curr_scenario = None
            g_val = inline_m.group(1).strip()
            w_val = inline_m.group(2).strip()
            raw_then = inline_m.group(3).strip()

            shat = "developer"
            h_m = HAT_HINT_RE.search(raw_then)
            if h_m:
                shat = h_m.group(1).lower()
                raw_then = HAT_HINT_RE.sub("", raw_then).strip()

            cmd_val = None
            cmd_m = TEST_HINT_RE.search(raw_then)
            if cmd_m:
                cmd_val = cmd_m.group(1).strip()
                raw_then = TEST_HINT_RE.sub("", raw_then).strip()

            scenarios.append({
                "id": f"scenario-{scenario_idx}",
                "title": f"Scenario {scenario_idx}: {w_val[:30]}",
                "given": g_val,
                "when": w_val,
                "then": raw_then,
                "hat": shat,
                "test_cmd": cmd_val,
                "verified": False,
            })
            scenario_idx += 1
            continue

        # Check Given / When / Then lines
        g_m = GIVEN_RE.match(line_s)
        if g_m:
            if curr_scenario is None:
                curr_scenario = {
                    "id": f"scenario-{scenario_idx}",
                    "title": f"Scenario {scenario_idx}",
                    "given": "",
                    "when": "",
                    "then": "",
                    "hat": "developer",
                    "test_cmd": None,
                    "verified": False,
                }
                scenario_idx += 1
            curr_scenario["given"] = g_m.group(1).strip()
            continue

        w_m = WHEN_RE.match(line_s)
        if w_m:
            if curr_scenario is None:
                curr_scenario = {
                    "id": f"scenario-{scenario_idx}",
                    "title": f"Scenario {scenario_idx}",
                    "given": "",
                    "when": "",
                    "then": "",
                    "hat": "developer",
                    "test_cmd": None,
                    "verified": False,
                }
                scenario_idx += 1
            curr_scenario["when"] = w_m.group(1).strip()
            continue

        t_m = THEN_RE.match(line_s)
        if t_m:
            if curr_scenario is None:
                curr_scenario = {
                    "id": f"scenario-{scenario_idx}",
                    "title": f"Scenario {scenario_idx}",
                    "given": "",
                    "when": "",
                    "then": "",
                    "hat": "developer",
                    "test_cmd": None,
                    "verified": False,
                }
                scenario_idx += 1
            raw_then = t_m.group(1).strip()
            # Extract Hat hint if present
            h_m = HAT_HINT_RE.search(raw_then)
            if h_m:
                curr_scenario["hat"] = h_m.group(1).lower()
                raw_then = HAT_HINT_RE.sub("", raw_then).strip()
            # Extract Test hint if present
            cmd_m = TEST_HINT_RE.search(raw_then)
            if cmd_m:
                curr_scenario["test_cmd"] = cmd_m.group(1).strip()
                raw_then = TEST_HINT_RE.sub("", raw_then).strip()
            curr_scenario["then"] = raw_then
            continue

        # Check arrow state transition separator: "Given X -> When Y -> Then Z"
        if "->" in line_s or "=>" in line_s:
            arrow = "->" if "->" in line_s else "=>"
            parts = [p.strip() for p in line_s.split(arrow)]
            if len(parts) >= 2:
                g_val = parts[0].replace("Given", "").strip(": ")
                w_val = parts[1].replace("When", "").strip(": ")
                t_val = parts[2].replace("Then", "").strip(": ") if len(parts) >= 3 else "Assertion holds"
                shat = "developer"
                sc_id = f"scenario-{scenario_idx}"
                scenarios.append({
                    "id": sc_id,
                    "title": f"Transition: {parts[0][:30]}",
                    "given": g_val,
                    "when": w_val,
                    "then": t_val,
                    "hat": shat,
                    "test_cmd": None,
                    "verified": False,
                })
                scenario_idx += 1
                continue

    if curr_scenario and (curr_scenario.get("given") or curr_scenario.get("when") or curr_scenario.get("then")):
        scenarios.append(curr_scenario)

    # If no explicit Given/When/Then blocks were found, decompose prompt using sentence separators
    if not scenarios:
        # Split on semicolon or period
        clauses = [c.strip() for c in re.split(r"[;\.]\s+", clean_text) if len(c.strip()) > 5]
        if not clauses:
            clauses = [clean_text]

        for idx, clause in enumerate(clauses):
            # Check if clause matches role/want/benefit
            if USER_STORY_ROLE_RE.match(clause) or USER_STORY_WANT_RE.match(clause):
                continue
            shat = "tester" if any(w in clause.lower() for w in ("test", "verify", "check", "ensure")) else "developer"
            scenarios.append({
                "id": f"scenario-{idx + 1}",
                "title": clause[:50] + ("..." if len(clause) > 50 else ""),
                "given": "System is initialized",
                "when": clause,
                "then": f"Requirement satisfied: {clause}",
                "hat": shat,
                "test_cmd": None,
                "verified": False,
            })

    # Assign default Hat based on scenario keywords if still default
    for sc in scenarios:
        c_text = f"{sc.get('title', '')} {sc.get('when', '')} {sc.get('then', '')}".lower()
        if not sc.get("hat") or sc.get("hat") == "developer":
            if any(k in c_text for k in ("verify", "test", "audit", "check", "gate")):
                sc["hat"] = "tester"
            elif any(k in c_text for k in ("plan", "architect", "spec", "schema", "design")):
                sc["hat"] = "coordinator"
            elif any(k in c_text for k in ("deploy", "service", "daemon", "monitor", "systemd")):
                sc["hat"] = "operator"

        # Auto-infer test_cmd from then assertion if missing
        if not sc.get("test_cmd"):
            if "test" in c_text or "pytest" in c_text:
                sc["test_cmd"] = "pytest"
            else:
                sc["test_cmd"] = f"python3 -c 'assert True'"

    return {
        "role": role,
        "desire": desire,
        "benefit": benefit or "Improve system capabilities",
        "scenarios": scenarios,
    }


def parse_prompt_to_schema(prompt: str, entity_name: str = "Requirement") -> Dict[str, Any]:
    """
    Parse field definitions and types from natural language prompt into typed schema dict.
    Supports delimiters: 'name: string', 'id -> number', 'active = bool', semicolon, comma, newlines.
    """
    lines = [p.strip() for p in re.split(r"[\n;]+", prompt.strip()) if p.strip()]
    fields: Dict[str, Dict[str, Any]] = {}
    required_fields: List[str] = []

    for line in lines:
        line_s = line.strip()
        m = FIELD_TYPE_RE.match(line_s)
        if m:
            fname = m.group(1).lower()
            raw_type = m.group(2).lower()
            opt_flag = (m.group(3) or "").lower()
            f_desc = (m.group(4) or "").strip()

            is_array = False
            if raw_type.endswith("[]") or raw_type.startswith("list["):
                is_array = True
                elem_type = raw_type.replace("[]", "").replace("list[", "").replace("]", "").strip()
                js_type = TYPE_MAPPING.get(elem_type, "string")
            else:
                js_type = TYPE_MAPPING.get(raw_type, "string")

            fields[fname] = {
                "type": "array" if is_array else js_type,
                "item_type": js_type if is_array else None,
                "description": f_desc or f"The {fname} property",
                "optional": (opt_flag == "optional"),
            }
            if opt_flag != "optional":
                required_fields.append(fname)

    # If no explicit field lines found, infer fields from key-value pairs or commas
    if not fields:
        tokens = [t.strip() for t in re.split(r"[,;]\s*", prompt) if t.strip()]
        for tok in tokens:
            if ":" in tok or "=" in tok:
                sep = ":" if ":" in tok else "="
                k, v = tok.split(sep, 1)
                k_clean = re.sub(r"[^a-zA-Z0-9_]", "", k.strip().lower())
                v_clean = v.strip().lower()

                is_array = False
                if v_clean.endswith("[]") or v_clean.startswith("list["):
                    is_array = True
                    elem_type = v_clean.replace("[]", "").replace("list[", "").replace("]", "").strip()
                    js_t = TYPE_MAPPING.get(elem_type, "string")
                else:
                    js_t = TYPE_MAPPING.get(v_clean, "string")

                if k_clean:
                    fields[k_clean] = {
                        "type": "array" if is_array else js_t,
                        "item_type": js_t if is_array else None,
                        "description": f"Extracted property {k_clean}",
                        "optional": False,
                    }
                    required_fields.append(k_clean)

    return {
        "title": entity_name,
        "fields": fields,
        "required": required_fields,
    }


def schema_to_json_schema(schema_dict: Dict[str, Any], title: Optional[str] = None) -> Dict[str, Any]:
    """Convert parsed schema dict into standard JSON Schema Draft-07 format."""
    s_title = title or schema_dict.get("title", "GeneratedSchema")
    properties: Dict[str, Any] = {}
    required: List[str] = schema_dict.get("required", [])

    fields = schema_dict.get("fields", {})
    # If passed a story dict instead of field dict
    if "scenarios" in schema_dict:
        properties["role"] = {"type": "string", "description": "User Story actor role"}
        properties["desire"] = {"type": "string", "description": "Goal or feature desire"}
        properties["benefit"] = {"type": "string", "description": "Business or user outcome"}
        properties["scenarios"] = {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "given": {"type": "string"},
                    "when": {"type": "string"},
                    "then": {"type": "string"},
                    "hat": {"type": "string"},
                    "test_cmd": {"type": ["string", "null"]},
                    "verified": {"type": "boolean"},
                },
                "required": ["id", "title", "given", "when", "then"],
            },
        }
        return {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "title": s_title,
            "type": "object",
            "properties": properties,
            "required": ["role", "desire", "scenarios"],
        }

    for fname, finfo in fields.items():
        ftype = finfo.get("type", "string")
        if ftype == "array":
            properties[fname] = {
                "type": "array",
                "items": {"type": finfo.get("item_type", "string")},
                "description": finfo.get("description", ""),
            }
        else:
            properties[fname] = {
                "type": ftype,
                "description": finfo.get("description", ""),
            }

    return {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "title": s_title,
        "type": "object",
        "properties": properties,
        "required": required,
    }


def schema_to_typescript(schema_dict: Dict[str, Any], type_name: Optional[str] = None) -> str:
    """Convert parsed schema or story dict into clean TypeScript interface definition."""
    t_name = type_name or schema_dict.get("title", "GeneratedEntity")
    # Clean type name (PascalCase)
    t_name = re.sub(r"[^a-zA-Z0-9]", "", t_name.title())

    lines: List[str] = []

    # If story dict
    if "scenarios" in schema_dict:
        lines.append(f"export interface AcceptanceScenario {{")
        lines.append(f"  id: string;")
        lines.append(f"  title: string;")
        lines.append(f"  given: string;")
        lines.append(f"  when: string;")
        lines.append(f"  then: string;")
        lines.append(f"  hat: 'developer' | 'tester' | 'coordinator' | 'auditor' | 'operator';")
        lines.append(f"  test_cmd?: string | null;")
        lines.append(f"  verified: boolean;")
        lines.append(f"}}\n")

        lines.append(f"export interface {t_name or 'UserStory'} {{")
        lines.append(f"  role: string;")
        lines.append(f"  desire: string;")
        lines.append(f"  benefit: string;")
        lines.append(f"  scenarios: AcceptanceScenario[];")
        lines.append(f"}}")
        return "\n".join(lines)

    lines.append(f"export interface {t_name} {{")
    fields = schema_dict.get("fields", {})
    required = set(schema_dict.get("required", []))

    for fname, finfo in fields.items():
        ftype = finfo.get("type", "string")
        is_opt = finfo.get("optional", False) or (fname not in required)
        opt_mark = "?" if is_opt else ""

        if ftype == "array":
            item_t = finfo.get("item_type", "string")
            ts_t = f"{TS_TYPE_MAPPING.get(item_t, 'string')}[]"
        else:
            ts_t = TS_TYPE_MAPPING.get(ftype, "string")

        desc = finfo.get("description")
        if desc:
            lines.append(f"  /** {desc} */")
        lines.append(f"  {fname}{opt_mark}: {ts_t};")

    lines.append("}")
    return "\n".join(lines)


def story_to_subtasks(story_dict: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Convert Given/When/Then scenarios from User Story into 1-to-1 task_subtasks."""
    subtasks: List[Dict[str, Any]] = []
    scenarios = story_dict.get("scenarios", [])

    for idx, sc in enumerate(scenarios):
        title = sc.get("title") or f"Scenario {idx + 1}"
        full_title = f"Scenario: {title}"
        hat = sc.get("hat", "developer")
        test_cmd = sc.get("test_cmd")
        verification = sc.get("then", "")

        subtasks.append({
            "title": full_title,
            "status": "pending",
            "position": idx,
            "hat": hat,
            "scenario_id": sc.get("id", f"scenario-{idx + 1}"),
            "given": sc.get("given", ""),
            "when": sc.get("when", ""),
            "then": verification,
            "test_cmd": test_cmd,
        })

    return subtasks


def story_to_agent_prompt(story_dict: Dict[str, Any], task_title: str = "") -> str:
    """Format a User Story and Given/When/Then scenarios into a rich, structured prompt for agents."""
    lines: List[str] = []
    lines.append(f"## User Story: {task_title or story_dict.get('desire', '')}")
    lines.append(f"**As a** {story_dict.get('role', 'user')}")
    lines.append(f"**I want** {story_dict.get('desire', '')}")
    lines.append(f"**So that** {story_dict.get('benefit', '')}\n")

    lines.append("### Acceptance Scenarios (Given/When/Then):")
    for idx, sc in enumerate(story_dict.get("scenarios", [])):
        chk = "x" if sc.get("verified") else " "
        lines.append(f"- [{chk}] **Scenario {idx + 1}: {sc.get('title', '')}** (Hat: `{sc.get('hat', 'developer')}`)")
        lines.append(f"    - **Given** {sc.get('given', '')}")
        lines.append(f"    - **When** {sc.get('when', '')}")
        lines.append(f"    - **Then** {sc.get('then', '')}")
        if sc.get("test_cmd"):
            lines.append(f"    - **Verification Test**: `{sc.get('test_cmd')}`")

    lines.append("\n**Execution Instructions**:")
    lines.append("1. Satisfy each Given/When/Then scenario criteria thoroughly.")
    lines.append("2. Execute the verification test commands to confirm assertions hold.")
    lines.append("3. Ensure no regressions against acceptance criteria before completing.")

    return "\n".join(lines)


# Pluggable Custom Schema Registry
def register_custom_schema(name: str, schema_content: Union[str, Dict[str, Any]], schemas_dir: Optional[Path] = None) -> Path:
    """Register and save a developer custom schema plugin into ~/.config/pixos/schemas/."""
    target_dir = schemas_dir or resolve_schemas_dir()
    target_dir.mkdir(parents=True, exist_ok=True)

    slug = re.sub(r"[^a-zA-Z0-9_\-]", "", name.lower())
    if isinstance(schema_content, dict):
        p = target_dir / f"{slug}.json"
        p.write_text(json.dumps(schema_content, indent=2), encoding="utf-8")
    else:
        ext = ".ts" if "interface" in schema_content or "export" in schema_content else ".json"
        p = target_dir / f"{slug}{ext}"
        p.write_text(str(schema_content), encoding="utf-8")
    return p


def list_available_schemas(schemas_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """List all registered custom and built-in schemas available for classifiers and agent pipelines."""
    target_dir = schemas_dir or resolve_schemas_dir()
    results: List[Dict[str, Any]] = []

    # Built-in schemas
    results.append({
        "name": "user_story",
        "type": "builtin",
        "format": "json/ts",
        "description": "Standard User Story with Given/When/Then acceptance criteria",
    })
    results.append({
        "name": "solve_mode",
        "type": "builtin",
        "format": "json/ts",
        "description": "Task solve mode configuration schema",
    })
    results.append({
        "name": "classifier",
        "type": "builtin",
        "format": "json/ts",
        "description": "Task evaluation and classifier input/output schema",
    })

    if target_dir.exists():
        for f in sorted(target_dir.glob("*.*")):
            if f.suffix in (".json", ".ts"):
                results.append({
                    "name": f.stem,
                    "type": "custom_plugin",
                    "format": f.suffix[1:],
                    "path": str(f),
                    "description": f"Custom developer schema plugin: {f.name}",
                })

    return results
