# vyana_data

Data platform work for Vyana, kept separate from the app repo.

| Folder | What it is |
| --- | --- |
| `docs/INSTALL.md` | Install your own server, at home or in the cloud |
| `docs/WORKFLOW.md` | The real-time workflow, stage by stage, with the reasoning for each choice |
| `crypto_poc/` | Encryption proof of concept: phone side (Dart) and server side (Python), dev keys and tests |
| `realtime/` | The self-hosted server: HTTPS ingest → NATS → QuestDB/Grafana → Parquet/dbt |
