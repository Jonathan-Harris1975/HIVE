"""Reproducibly derive a bounded named D1 operation registry from exact HIVE SQL.

Run from the HIVE root. The client sends only operation IDs and bind values;
the companion SAGE registry contains canonical SQL, never caller SQL.
Administrative reset and caller-selected whole-lane purge are excluded; the
fixed ops-event inbox action is constrained to its own lane and ID prefix.
"""
from __future__ import annotations

import argparse
import ast
import itertools
import hashlib
import json
import re
from pathlib import Path

SOURCES = {
    "storage/d1.py": "metadata",
    "storage/sql_store.py": "sql",
    "api/recovery.py": "recovery",
    "services/monthly_governance_jobs.py": "metadata",
    "services/ops_workflow_reconciliation.py": "metadata",
    "services/autonomous_recovery_coordinator.py": "recovery",
    "services/autonomous_recovery_sql.py": "recovery",
    "services/repository_refresh.py": "metadata",
    "services/sage_ops_correlation.py": "metadata",
    "services/workflow_graphs.py": "metadata",
    "services/execution_reviews.py": "metadata",
}
SQL = re.compile(r"^(SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|WITH|PRAGMA)\s")
TABLES = ["hive_conversations", "hive_messages", "hive_files", "hive_file_chunks", "hive_cost_events"]
COUNT_PAIRS = [("hive_messages", "conversation_id"), ("hive_cost_events", "conversation_id"),
               ("hive_conversations", "id"), ("hive_file_chunks", "object_key"), ("hive_files", "object_key")]
CONTENT = ["content", "SUBSTR(content, 1, 360) AS content_preview"]
PARAMS = {"parameter_counts": 100}


def variants(text: str) -> list[list[object]] | None:
    if "__CONTENT_COLUMN__" in text:
        if "__PLACEHOLDERS__" in text:
            return [["__CONTENT_COLUMN__", CONTENT], ["__PLACEHOLDERS__", PARAMS],
                    ["__WHERE_OBJECT__", ["", " AND object_key=?"]]]
        return [["__CONTENT_COLUMN__", CONTENT]]
    if "__WHERE_SQL__" in text:
        if "FROM hive_file_chunks" in text:
            where = []
            for include_obj, count in itertools.product((False, True), range(9)):
                parts = ["object_key=?"] if include_obj else []
                if count:
                    parts.append("(" + " OR ".join("LOWER(content) LIKE ?" for _ in range(count)) + ")")
                where.append("WHERE " + " AND ".join(parts) if parts else "")
        else:
            where = []
            for since, until in itertools.product((False, True), repeat=2):
                parts = ["created_at >= ?"] if since else []
                if until:
                    parts.append("created_at < ?")
                if "FROM hive_messages" in text:
                    where.append(" AND ".join(["role = ?", *parts]))
                else:
                    where.append("WHERE " + " AND ".join(parts) if parts else "")
        return [["__WHERE_SQL__", where]]
    if "__TABLE__" in text:
        if text.startswith("DELETE"):
            return None  # destructive test cleanup remains separately authorised
        if "__COLUMN__" in text:
            # Use a paired replacement, not every possible table and column.
            return [["__TABLE__ WHERE __COLUMN__", [f"{t} WHERE {c}" for t, c in COUNT_PAIRS]],
                    ["__PLACEHOLDERS__", PARAMS]]
        return [["__TABLE__", TABLES]]
    return []


def records() -> list[dict[str, object]]:
    result = []
    seen = set()
    for source, scope in SOURCES.items():
        tree = ast.parse((Path("backend/app") / source).read_text())
        parents = {id(child): parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        for n in sorted(ast.walk(tree), key=lambda node: getattr(node, "lineno", 0)):
            if not isinstance(n, ast.Constant) or not isinstance(n.value, str):
                continue
            raw = n.value.strip()
            if not SQL.match(raw):
                continue
            method = "schema"
            ancestor = parents.get(id(n))
            while ancestor:
                if isinstance(ancestor, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    method = ancestor.name.strip("_")
                    break
                ancestor = parents.get(id(ancestor))
            if method in {"preview_database", "reset_configured_databases", "purge_database", "reset_all_data"}:
                continue
            if source == "services/autonomous_recovery_sql.py" and raw.startswith("CREATE"):
                statements = [s.strip() for s in raw.split(";") if s.strip()]
            else:
                statements = [raw.replace("__PARAM__", "?")]
            for statement in statements:
                if statement.startswith("ALTER") and "ADD COLUMN IF NOT EXISTS" in statement:
                    continue  # PostgreSQL-only branch
                if statement.startswith("DELETE") and " WHERE " not in statement:
                    continue
                if ";" in statement:
                    raise ValueError(f"Unexpected multiple SQL statements at {source}:{n.lineno}")
                axes = variants(statement)
                if axes is None:
                    continue
                if (scope, statement) in seen:
                    continue
                seen.add((scope, statement))
                result.append({"scope": scope, "id": f"{scope}.{Path(source).stem}.{method}.{hashlib.sha256(statement.encode()).hexdigest()[:24]}",
                               "sql": statement, "axes": axes,
                               "schema": statement.startswith(("CREATE ", "ALTER ", "PRAGMA ")) or method == "ensure_message_order_column"})
    return result


PY_BODY = '''
def _values(values):
    if isinstance(values, dict):
        return [", ".join("?" for _ in range(n)) for n in range(1, values["parameter_counts"] + 1)]
    return values


OPERATIONS: dict[tuple[str, str], tuple[str, int]] = {}
for record in RECORDS:
    axes = record["axes"]
    for i, replacements in enumerate(itertools.product(*(_values(values) for _, values in axes))):
        sql = record["sql"]
        for (placeholder, _), value in zip(axes, replacements):
            sql = sql.replace(placeholder, value)
        sql = sql.strip()
        if "__" in sql or sql.count("?") > 100:
            continue
        key = (record["scope"], hashlib.sha256(sql.encode("utf-8")).hexdigest())
        OPERATIONS.setdefault(key, (record["id"] + "." + str(i), sql.count("?")))


def operation(scope: str, sql: str, params: list) -> str | None:
    key = (scope, hashlib.sha256(sql.strip().encode("utf-8")).hexdigest())
    match = OPERATIONS.get(key)
    return match[0] if match and match[1] == len(params) else None
'''
JS_BODY = '''
export const HIVE_D1_OPERATIONS = new Map();
function combinations(axes, index=0, previous=[]){
  if(index===axes.length)return [previous];
  const raw=axes[index][1];
  const values=Array.isArray(raw)?raw:Array.from({length:raw.parameter_counts},(_,i)=>Array(i+1).fill("?").join(", "));
  return values.flatMap(value=>combinations(axes,index+1,[...previous,value]));
}
for(const record of RECORDS){
  combinations(record.axes).forEach((replacements,i)=>{
    let sql=record.sql;
    for(let j=0;j<record.axes.length;j++)sql=sql.replaceAll(record.axes[j][0],replacements[j]);
    sql=sql.trim();
    const params=(sql.match(/\\?/g)||[]).length;
    if(sql.includes("__")||params>100)return;
    HIVE_D1_OPERATIONS.set(record.id+"."+i,{scope:record.scope,sql,params,schema:record.schema});
  });
}
'''

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--python", default="backend/app/storage/sage_d1_registry.py")
    parser.add_argument("--javascript", required=True)
    args = parser.parse_args()
    rs = records()
    # Python copies templates solely to derive exact local query IDs; only the
    # server executes canonical SQL and the transport never sends SQL text.
    Path(args.python).write_text('"""Generated by scripts/generate_sage_d1_registry.py."""\nimport hashlib\nimport itertools\nfrom typing import Any\n\nRECORDS: list[dict[str, Any]] = '+repr(rs)+"\n"+PY_BODY)
    Path(args.javascript).write_text("// Generated by HIVE scripts/generate_sage_d1_registry.py.\nconst RECORDS = "+json.dumps(rs,separators=(",",":"))+";\n"+JS_BODY)
    print(f"registry templates: {len(rs)}")

if __name__ == "__main__":
    main()
