# Foreman

Foreman is a multi-agent orchestration system. A LangGraph supervisor delegates work to specialist agents, with Ollama for local inference, PostgreSQL and pgvector for memory, and Valkey for Celery and event delivery. The FastAPI backend will serve a React and Vite frontend.

## Repository layout

```text
Foreman/
├── backend/
│   ├── src/foreman/   # Python 3.11 backend package
│   └── tests/         # Backend unit tests
├── frontend/          # React and Vite application
├── .env.example       # Local connection settings
├── .gitignore
├── compose.yaml       # PostgreSQL, Valkey, and Ollama
├── LICENSE
└── README.md
```

## Local development

Start Docker Desktop with Linux containers on Windows, then run these commands from the repository root in PowerShell.

```powershell
Copy-Item .env.example .env
docker compose up -d --wait
```

Compose publishes PostgreSQL on `127.0.0.1:5432`, Valkey on `127.0.0.1:6379`, and Ollama on `127.0.0.1:11434`. Update the port setting and corresponding connection URLs in `.env` if you need a different host port. The PostgreSQL image ships with pgvector. The `init_db_schema` step will enable the extension and create Foreman's schema.

Compose starts Ollama in CPU mode. When you're ready to use the LLM, pull the model into the Ollama volume. The download is about 14 GB. [Ollama Docker guide](https://docs.ollama.com/docker) · [Ollama model catalog](https://ollama.com/library/gpt-oss)

```powershell
docker compose exec ollama ollama pull gpt-oss:20b
```

If you already run Ollama on your host, use `docker compose up -d --wait postgres valkey` and point `OLLAMA_BASE_URL` at that instance. If you only need the database for schema work, use `docker compose up -d --wait postgres`.

Use `docker compose down` to stop the stack while keeping its named volumes.

## Aiven connections

To use Aiven, replace the application URLs in your local `.env` with the service URLs. For PostgreSQL, use `sslmode=verify-full` and set `sslrootcert` to the path of your Aiven project CA. For Valkey, use `rediss://` and set `ssl_cert_reqs=required` on both Celery URLs. Keep credentials in your local `.env`. [Aiven TLS documentation](https://aiven.io/docs/platform/concepts/tls-ssl-certificates) · [Celery configuration](https://docs.celeryq.dev/en/stable/userguide/configuration.html)

When both data services run on Aiven, start just the local model server with `docker compose up -d --wait ollama`.
