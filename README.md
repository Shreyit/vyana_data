# vyana_data

Data platform work for Vyana, kept separate from the app repo.

| Folder | What it is |
| --- | --- |
| `docs/WORKFLOW.md` | The real-time workflow, stage by stage, with the reasoning for each choice |
| `crypto_poc/` | Encryption proof of concept: phone side (Dart) and server side (Python), dev keys and tests |
| `realtime/` | The local test of the whole pipeline: simulated phones → NATS → decrypt → QuestDB/Grafana → Parquet/dbt |
