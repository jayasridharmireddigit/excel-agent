# 📊 Excel Agent — Talk to your financial models in plain English

An AI agent that answers natural-language questions over Excel **financial
models** stored as a **Neo4j knowledge graph**. Ask *"What is the implied price
per share?"* and get a business answer — no Excel hunting, no Cypher knowledge
required.

**AI Catalyst use case:** the FP&A / financial-analysis function. Analysts spend
hours tracing numbers across model tabs. Excel Agent turns a workbook into a graph
you can interrogate conversationally, cutting "find-the-number" time from minutes
to seconds and making models self-service for non-modellers.

---

## How it works

Each question runs a small agent pipeline:

1. **Route** — an LLM picks the most relevant workbook + sheet. The catalog is
   read **live from Neo4j**, never hard-coded.
2. **Ground** — the app pulls the real row-labels and headers of that sheet, so
   the model writes Cypher that actually matches the data.
3. **Generate** — the LLM writes one **read-only** Cypher query.
4. **Guard** — any query containing a write clause is rejected, and queries run
   inside a Neo4j **read transaction** (server-enforced read-only).
5. **Answer** — the LLM summarises the returned rows into a concise answer.

The graph schema (produced by the ingestion pipeline):

```
(:Workbook)-[:HAS_SHEET]->(:Worksheet)-[:HAS_CELL]->(:cell)
(:cell)-[:DEPENDS_ON]->(:cell)
# cell value lives in property `name`; `header` & `row_label` are lists
```

---

## Run locally

```bash
cd excel_graph_agent
pip install -r requirements.txt

# add your keys
cp .streamlit/secrets.toml.example .streamlit/secrets.toml
#   then edit .streamlit/secrets.toml

streamlit run app.py
```

Open http://localhost:8501.

---

## Deploy & share (Streamlit Community Cloud — free)

1. Push **this `excel_graph_agent/` folder** to a GitHub repo
   (the real `.streamlit/secrets.toml` is gitignored — it will *not* be pushed).
2. Go to https://share.streamlit.io → **New app** → pick the repo and `app.py`.
3. Open **Advanced settings → Secrets** and paste the contents of your
   `secrets.toml` (the keys from `secrets.toml.example`).
4. **Deploy.** You get a public `https://<your-app>.streamlit.app` URL to share.

Your Neo4j Aura instance is already in the cloud, so the deployed app reaches it
with no extra setup.

---

## Configuration (secrets / env vars)

| Key | Purpose | Default |
|-----|---------|---------|
| `OPENAI_API_KEY` | OpenAI key | — (required) |
| `OPENAI_MODEL` | Model id | `gpt-4o-mini` |
| `NEO4J_URI` | Bolt URI | — (required) |
| `NEO4J_USERNAME` | Neo4j user | — (required) |
| `NEO4J_PASSWORD` | Neo4j password | — (required) |
| `NEO4J_DATABASE` | Database name | `neo4j` |

---

## Security notes

- No credentials are hard-coded; they come from `st.secrets` or env vars.
- All graph access is **read-only** (read transaction + write-clause filter).
- If any API key was ever shared in plain text, **rotate it**.
