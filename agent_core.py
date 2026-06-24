"""
Core agent logic for Excel Agent — no Streamlit dependency, so it is unit-testable.

The Streamlit UI (app.py) builds a Neo4j driver and an OpenAI client once and
passes them into these functions. Everything here is pure logic + I/O.

Pipeline: route -> ground -> generate Cypher -> read-only guard/run -> summarize.
"""

import json
import re

MODEL_CHOICES = ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1"]

WRITE_CLAUSE = re.compile(
    r"\b(CREATE|MERGE|DELETE|DETACH|SET|REMOVE|DROP|FOREACH|LOAD\s+CSV)\b",
    re.IGNORECASE,
)

SCHEMA_DOC = """\
GRAPH SCHEMA
============
Nodes:
  (:Workbook   {name, workbook_id})
  (:Worksheet  {name, worksheet_id, index})
  (:cell       {name, address, columnLetter, row, col, formula, header, row_label, isHeader, isRowLabel})

Relationships:
  (:Workbook)-[:HAS_SHEET]->(:Worksheet)
  (:Worksheet)-[:HAS_CELL]->(:cell)
  (:cell)-[:DEPENDS_ON]->(:cell)

CRITICAL NOTES:
  * The cell node label is lowercase: `cell`.
  * A cell's VALUE is stored in property `name` (can be a number or text).
  * `header`    is a LIST of strings = the column header(s), e.g. ['2025'].
  * `row_label` is a LIST of strings = the row label(s),  e.g. ['Revenue'].
  * Real data cells have isHeader=false AND isRowLabel=false.
  * `formula` holds the Excel formula text (e.g. '=E2*(1+Assumptions!B3)') or null.
  * Match metrics/periods fuzzily over list elements, for example:
      any(r IN c.row_label WHERE toLower(r) CONTAINS 'revenue')
      and any(h IN c.header WHERE toLower(toString(h)) CONTAINS '2025')

EXAMPLE
-------
Q: What is the 2025 revenue?
MATCH (:Workbook {name:'microsoft.xlsx'})-[:HAS_SHEET]->(:Worksheet {name:'IncomeStmt'})-[:HAS_CELL]->(c:cell)
WHERE any(r IN c.row_label WHERE toLower(r) CONTAINS 'revenue')
  AND any(h IN c.header   WHERE toLower(toString(h)) CONTAINS '2025')
RETURN c.row_label AS metric, c.header AS period, c.name AS value
"""


# ---------------------------------------------------------------------------
# Neo4j (read-only)
# ---------------------------------------------------------------------------

def run_read(driver, database: str, cypher: str, params: dict | None = None) -> list[dict]:
    """Execute Cypher inside a READ transaction (server-enforced read-only).

    If `database` is blank, the connection's home/default database is used
    (some instances do not expose a database literally named 'neo4j').
    """
    session_kwargs = {"database": database} if database else {}
    with driver.session(**session_kwargs) as session:
        return session.execute_read(
            lambda tx: [r.data() for r in tx.run(cypher, params or {})]
        )


def get_catalog(driver, database: str) -> list[dict]:
    return run_read(
        driver, database,
        """
        MATCH (w:Workbook)
        OPTIONAL MATCH (w)-[:HAS_SHEET]->(ws:Worksheet)
        WITH w, ws ORDER BY ws.index
        RETURN w.name AS workbook,
               w.workbook_id AS workbook_id,
               collect(ws.name) AS sheets
        ORDER BY workbook
        """,
    )


def get_graph_stats(driver, database: str) -> dict:
    rows = run_read(
        driver, database,
        """
        MATCH (w:Workbook)
        OPTIONAL MATCH (w)-[:HAS_SHEET]->(ws:Worksheet)
        OPTIONAL MATCH (ws)-[:HAS_CELL]->(c:cell)
        RETURN count(DISTINCT w) AS workbooks,
               count(DISTINCT ws) AS sheets,
               count(c) AS cells
        """,
    )
    return rows[0] if rows else {"workbooks": 0, "sheets": 0, "cells": 0}


def _flatten_labels(list_of_lists) -> list[str]:
    seen, out = set(), []
    for item in list_of_lists:
        label = " > ".join(str(p) for p in item) if isinstance(item, list) else str(item)
        if label not in seen:
            seen.add(label)
            out.append(label)
    return out


def get_workbook_map(driver, database: str, workbook: str) -> dict:
    """Map of every sheet in a workbook -> its metrics (row_labels) and periods (headers).

    This full map grounds the Cypher generator so it picks the right sheet and
    matches the user's wording to real labels — far more reliable than routing
    to a single sheet up front.
    """
    rows = run_read(
        driver, database,
        """
        MATCH (:Workbook {name:$wb})-[:HAS_SHEET]->(ws:Worksheet)-[:HAS_CELL]->(c:cell)
        WITH ws,
             [x IN collect(DISTINCT c.row_label) WHERE x IS NOT NULL] AS row_labels,
             [x IN collect(DISTINCT c.header)    WHERE x IS NOT NULL] AS headers
        RETURN ws.name AS sheet, ws.index AS idx, row_labels, headers
        ORDER BY idx
        """,
        {"wb": workbook},
    )
    return {
        r["sheet"]: {
            "row_labels": _flatten_labels(r["row_labels"]),
            "headers": _flatten_labels(r["headers"]),
        }
        for r in rows
    }


# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------

def llm_text(client, model: str, prompt: str, json_mode: bool = False) -> str:
    kwargs = {}
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        temperature=0,
        **kwargs,
    )
    return resp.choices[0].message.content.strip()


def route_question(client, model: str, question: str, catalog: list[dict]) -> dict:
    catalog_str = "\n".join(
        f"- {c['workbook']}  | sheets: {', '.join(s for s in c['sheets'] if s)}"
        for c in catalog
    )
    prompt = (
        "You route a user question to the most relevant Excel workbook and sheet.\n\n"
        "Available workbooks and sheets:\n" + catalog_str + "\n\n"
        "User question:\n" + question + "\n\n"
        'Return ONLY JSON with this shape: '
        '{"workbook_name": "<exact workbook>", "relevant_sheet": "<exact sheet>", "reason": "<short>"}'
    )
    try:
        data = json.loads(llm_text(client, model, prompt, json_mode=True))
    except Exception:
        data = {}
    if not data.get("workbook_name") and catalog:
        data["workbook_name"] = catalog[0]["workbook"]
    if not data.get("relevant_sheet") and catalog:
        sheets = [s for s in catalog[0]["sheets"] if s]
        data["relevant_sheet"] = sheets[0] if sheets else ""
    return data


def clean_cypher(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _render_workbook_map(wb_map: dict) -> str:
    lines = []
    for sheet, ctx in wb_map.items():
        metrics = ", ".join(ctx["row_labels"]) or "(none)"
        periods = ", ".join(ctx["headers"]) or "(none)"
        lines.append(f"Sheet '{sheet}':")
        lines.append(f"    metrics (row_label): {metrics}")
        lines.append(f"    periods (header):    {periods}")
    return "\n".join(lines)


def generate_cypher(client, model: str, question: str, workbook: str,
                    primary_sheet: str, wb_map: dict) -> str:
    prompt = (
        "You are an expert Neo4j Cypher engineer.\n\n"
        + SCHEMA_DOC + "\n\n"
        + f"Target workbook: '{workbook}'.\n"
        + f"A router suggested sheet '{primary_sheet}', but choose the correct sheet "
        + "yourself using the map below.\n\n"
        + "WORKBOOK MAP (each sheet, its metrics and its periods):\n"
        + _render_workbook_map(wb_map) + "\n\n"
        + "RULES:\n"
        + "- Produce exactly ONE read-only Cypher query.\n"
        + "- Allowed clauses only: MATCH, OPTIONAL MATCH, WHERE, WITH, RETURN, ORDER BY, LIMIT.\n"
        + "- NEVER use CREATE, MERGE, SET, DELETE, REMOVE, DROP or LOAD CSV.\n"
        + f"- Always scope the query to the workbook by name = '{workbook}'.\n"
        + "- Pick the sheet whose metrics match the question, using the map.\n"
        + "- Map the user's wording to the actual metrics (row_label) and periods (header).\n"
        + "- Only add a period/header filter when the question names a specific period "
        + "(a year or quarter). Many metrics (rates, prices, totals, assumptions) are single "
        + "values with header ['Value'] or no period — do NOT force a year filter on them.\n"
        + "- Return the value via c.name, plus metric (c.row_label) and period (c.header) for "
        + "context. When returning a time series, add ORDER BY c.col.\n"
        + "- Output ONLY the Cypher query. No prose, no code fences.\n\n"
        + "User question:\n" + question
    )
    return clean_cypher(llm_text(client, model, prompt))


def summarize(client, model: str, question: str, records: list[dict]) -> str:
    prompt = (
        "You are a financial analyst assistant.\n\n"
        "Question:\n" + question + "\n\n"
        "Data returned from the knowledge graph (JSON):\n"
        + json.dumps(records, default=str)[:6000] + "\n\n"
        "Write a concise, direct business answer based ONLY on this data. "
        "Use numbers where available and keep it to a few sentences. "
        "If the data is empty, say no relevant data was found and suggest rephrasing."
    )
    return llm_text(client, model, prompt)


def answer_question(driver, client, model: str, database: str, question: str) -> dict:
    catalog = get_catalog(driver, database)
    route = route_question(client, model, question, catalog)
    workbook = route.get("workbook_name", "") or (catalog[0]["workbook"] if catalog else "")
    sheet = route.get("relevant_sheet", "")
    wb_map = get_workbook_map(driver, database, workbook) if workbook else {}

    cypher = generate_cypher(client, model, question, workbook, sheet, wb_map)

    error, records = None, []
    if WRITE_CLAUSE.search(cypher):
        error = "The generated query was blocked because it tried to modify the graph (read-only mode)."
    else:
        try:
            records = run_read(driver, database, cypher)
        except Exception as e:
            error = f"Query execution failed: {e}"

    answer = (summarize(client, model, question, records)
              if not error else "I couldn't run a safe query for that. " + error)
    return {"answer": answer, "route": route, "cypher": cypher,
            "records": records, "error": error}
