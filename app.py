"""
Excel Agent — Talk to your financial models in plain English.

Streamlit UI over a Neo4j knowledge graph of Excel financial models.
All agent logic lives in agent_core.py; this file is just the UI + wiring.

Credentials come from st.secrets (Streamlit Cloud) or environment variables —
nothing is hard-coded, so the app is safe to share / deploy.
"""

import os

import streamlit as st
from neo4j import GraphDatabase
from openai import OpenAI

import agent_core as core

# ============================================================================
# CONFIG / SECRETS
# ============================================================================

def secret(key: str, default=None):
    try:
        if key in st.secrets:
            return st.secrets[key]
    except Exception:
        pass
    return os.environ.get(key, default)


OPENAI_API_KEY = secret("OPENAI_API_KEY")
# Optional: point the OpenAI-compatible client at another provider
# (e.g. Gemini's endpoint https://generativelanguage.googleapis.com/v1beta/openai/).
OPENAI_BASE_URL = secret("OPENAI_BASE_URL")
NEO4J_URI = secret("NEO4J_URI")
NEO4J_USERNAME = secret("NEO4J_USERNAME")
NEO4J_PASSWORD = secret("NEO4J_PASSWORD")
NEO4J_DATABASE = secret("NEO4J_DATABASE", "")  # blank = use the home/default DB
DEFAULT_MODEL = secret("OPENAI_MODEL", "gpt-4o-mini")


@st.cache_resource(show_spinner=False)
def get_driver():
    return GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD))


@st.cache_resource(show_spinner=False)
def get_llm():
    kwargs = {"api_key": OPENAI_API_KEY}
    if OPENAI_BASE_URL:
        kwargs["base_url"] = OPENAI_BASE_URL
    return OpenAI(**kwargs)


@st.cache_data(ttl=300, show_spinner=False)
def cached_catalog():
    return core.get_catalog(get_driver(), NEO4J_DATABASE)


@st.cache_data(ttl=300, show_spinner=False)
def cached_stats():
    return core.get_graph_stats(get_driver(), NEO4J_DATABASE)


@st.cache_data(ttl=300, show_spinner=False)
def cached_workbook_map(workbook: str):
    return core.get_workbook_map(get_driver(), NEO4J_DATABASE, workbook)


# ============================================================================
# UI
# ============================================================================

st.set_page_config(page_title="Excel Agent — Talk to your financial models",
                   page_icon="📊", layout="wide")

EXAMPLES = [
    "What is Microsoft's projected revenue in 2025?",
    "Show EBITDA for every year in the income statement.",
    "What WACC and terminal growth rate are assumed?",
    "What is the implied price per share in the valuation?",
    "Compare Q1 to Q4 2024 revenue.",
    "Which product had the highest FY2024 revenue by region?",
]

st.title("📊 Excel Agent")
st.caption("Talk to your financial models in plain English — powered by a Neo4j knowledge graph + GPT.")

missing = [n for n, v in {
    "OPENAI_API_KEY": OPENAI_API_KEY,
    "NEO4J_URI": NEO4J_URI,
    "NEO4J_USERNAME": NEO4J_USERNAME,
    "NEO4J_PASSWORD": NEO4J_PASSWORD,
}.items() if not v]

if missing:
    st.error(
        "Missing configuration: " + ", ".join(missing)
        + ".\n\nAdd them to `.streamlit/secrets.toml` (local) or the app's Secrets "
        "(Streamlit Cloud). See `secrets.toml.example`."
    )
    st.stop()


def render_explanation(meta: dict):
    route = meta.get("route", {})
    with st.expander("🧭 How I answered this"):
        if route:
            st.markdown(
                f"**Routed to:** `{route.get('workbook_name', '?')}` › "
                f"`{route.get('relevant_sheet', '?')}`  \n"
                f"_{route.get('reason', '')}_"
            )
        st.markdown("**Generated Cypher**")
        st.code(meta.get("cypher", ""), language="cypher")
        st.markdown(f"**Rows returned:** {len(meta.get('records', []))}")
        if meta.get("records"):
            st.dataframe(meta["records"], use_container_width=True)


# ---- sidebar ---------------------------------------------------------------
with st.sidebar:
    st.header("⚙️ Settings")
    model = st.selectbox(
        "Model", core.MODEL_CHOICES,
        index=core.MODEL_CHOICES.index(DEFAULT_MODEL) if DEFAULT_MODEL in core.MODEL_CHOICES else 0,
    )

    st.divider()
    st.header("🗂️ Data in the graph")
    try:
        stats = cached_stats()
        c1, c2, c3 = st.columns(3)
        c1.metric("Workbooks", stats["workbooks"])
        c2.metric("Sheets", stats["sheets"])
        c3.metric("Cells", stats["cells"])
        for c in cached_catalog():
            wb_map = cached_workbook_map(c["workbook"])
            with st.expander(f"📁 {c['workbook']}", expanded=True):
                for sheet, ctx in wb_map.items():
                    metrics = ", ".join(ctx["row_labels"][:8]) or "—"
                    st.markdown(f"**{sheet}** — {metrics}")
    except Exception as e:
        st.error(f"Neo4j connection failed: {e}")

    st.divider()
    st.header("💡 Try asking")
    for q in EXAMPLES:
        if st.button(q, use_container_width=True, key="ex_" + q):
            st.session_state.queued = q
            st.rerun()

# ---- chat history ----------------------------------------------------------
if "messages" not in st.session_state:
    st.session_state.messages = []

for m in st.session_state.messages:
    with st.chat_message(m["role"]):
        st.markdown(m["content"])
        if m["role"] == "assistant" and m.get("meta"):
            render_explanation(m["meta"])

# ---- handle input ----------------------------------------------------------
typed = st.chat_input("Ask a question about your financial model…")
queued = st.session_state.pop("queued", None)
question = typed or queued

if question:
    st.session_state.messages.append({"role": "user", "content": question})
    with st.chat_message("user"):
        st.markdown(question)

    with st.chat_message("assistant"):
        with st.spinner("Routing → writing Cypher → querying graph → summarising…"):
            try:
                result = core.answer_question(
                    get_driver(), get_llm(), model, NEO4J_DATABASE, question
                )
            except Exception as e:
                msg = str(e)
                if "insufficient_quota" in msg or "429" in msg:
                    answer = ("⚠️ The LLM call failed: this OpenAI API key has no remaining "
                              "quota/credits. Add billing at platform.openai.com, or put a "
                              "funded key (or an `OPENAI_BASE_URL` for another provider) in Secrets.")
                elif "401" in msg or "invalid_api_key" in msg:
                    answer = "⚠️ The LLM call failed: the API key was rejected (check `OPENAI_API_KEY`)."
                else:
                    answer = f"Something went wrong: {e}"
                result = {"answer": answer, "route": {}, "cypher": "",
                          "records": [], "error": msg}
        st.markdown(result["answer"])
        render_explanation(result)

    st.session_state.messages.append(
        {"role": "assistant", "content": result["answer"], "meta": result}
    )
