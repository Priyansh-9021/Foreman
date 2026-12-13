# Foreman

Foreman is a multi-agent orchestration system. A LangGraph supervisor delegates work to specialist agents. The React frontend connects to FastAPI, with PostgreSQL and pgvector for memory and Valkey for Celery and event delivery. Chat runs through Groq or a local Ollama instance.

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
Copy-Item .env.example .env  # Skip this if you already configured .env.
docker compose up -d --wait
```

Compose publishes PostgreSQL on `127.0.0.1:5432`, Valkey on `127.0.0.1:6379`, and Ollama on `127.0.0.1:11434`. Update the port setting and corresponding connection URLs in `.env` if you need a different host port. The PostgreSQL image ships with pgvector.

Compose starts Ollama in CPU mode. When you're ready to use the LLM, pull the model into the Ollama volume. The download is about 14 GB. [Ollama Docker guide](https://docs.ollama.com/docker) · [Ollama model catalog](https://ollama.com/library/gpt-oss)

```powershell
docker compose exec ollama ollama pull gpt-oss:20b
```

If you already run Ollama on your host, use `docker compose up -d --wait postgres valkey` and point `OLLAMA_BASE_URL` at that instance. If you only need the database for schema work, use `docker compose up -d --wait postgres`.

Use `docker compose down` to stop the stack while keeping its named volumes.

## Initialize the database

Run from the repository root in PowerShell. Use your configured `DATABASE_URL` if your connection settings differ from the local defaults below. The database role needs permission to enable pgvector and create the `foreman` schema.

```powershell
docker compose up -d --wait postgres
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ./backend
$env:DATABASE_URL = 'postgresql://foreman:foreman_local_dev@127.0.0.1:5432/foreman'
.\.venv\Scripts\python.exe -c "import os; from foreman.db import init_db_schema; init_db_schema(os.environ['DATABASE_URL'])"
.\.venv\Scripts\python.exe -m unittest discover -s backend/tests -v
```

`init_db_schema` enables pgvector and creates `foreman.tasks`, `foreman.approvals`, and `foreman.memories`. Re-running it preserves records. `memories.embedding` supports different vector dimensions, and `embedding_model` identifies how each stored embedding was generated.

## Use the local chat model

With the virtual environment set up, start Ollama and pull `gpt-oss:20b` as shown above. From the repository root, reinstall the backend to pick up the Ollama integration and try a local response.

```powershell
.\.venv\Scripts\python.exe -m pip install -e ./backend
.\.venv\Scripts\python.exe -c "from foreman.llm import llm_client; print(llm_client().invoke('Reply with the word ready.').text)"
```

Without a provider setting or Groq key, `llm_client()` uses `gpt-oss:20b` at `http://127.0.0.1:11434`. Set `OLLAMA_BASE_URL` and `OLLAMA_MODEL` in the process environment to use other values, or pass them as `base_url` and `model`. Use `timeout` to override the default HTTP timeout of 120 seconds. [LangChain Ollama integration](https://docs.langchain.com/oss/python/integrations/chat/ollama)

## Use Groq on AWS

Install the backend with `python -m pip install "./backend[aws]"` in both the FastAPI and Celery runtimes. Set these variables in both processes.

```dotenv
FOREMAN_LLM_PROVIDER=groq
GROQ_MODEL=openai/gpt-oss-20b
FOREMAN_EMBEDDING_PROVIDER=fastembed
```

Inject `GROQ_API_KEY` through your AWS runtime's secret configuration. Leave it out of the frontend and build artifacts. Prompts, recalled memory excerpts, and tool results used by the model go to Groq. The workers execute registered tools, and approval-required calls still pause in Foreman. Configure [Aiven connections](#aiven-connections) and [shared deployment authorization](#authorize-a-shared-deployment) in the same application. [Groq GPT-OSS 20B documentation](https://console.groq.com/docs/model/openai/gpt-oss-20b)

FastEmbed generates memory vectors on CPU with `BAAI/bge-small-en-v1.5`. Set `FASTEMBED_CACHE_PATH` to a writable directory. The first embedding call downloads the model. Warm the cache before serving requests with `python -c 'from foreman.embeddings import memory_embeddings; memory_embeddings().embed_query("warmup")'`. The FastAPI and Celery processes can reuse a cache prepared in their image or mounted at that path. [FastEmbed supported models](https://qdrant.github.io/fastembed/examples/Supported_Models/)

## Store and search memory

After `init_db_schema`, pass a `SaveMemory` or `SearchMemories` request to `memory_store`. Omitting `task_id` uses shared memory. Passing a task ID limits the operation to that task. Reuse the same `memory_id` when retrying a write so the first saved record is preserved.

```python
import os

from foreman.memory import SaveMemory, SearchMemories, memory_store

database_url = os.environ["DATABASE_URL"]
memory_id = memory_store(database_url, SaveMemory("Remember this handoff."))
recent = memory_store(database_url, SearchMemories(limit=5))
```

Supply both `embedding` and `embedding_model` to save or search vectors produced by your embedding model. Semantic search ranks vectors of the same model and dimension by Euclidean distance, with the closest first. Searches without a vector return the most recent records. [pgvector querying](https://github.com/pgvector/pgvector#querying)

### Use memory during runs

Pass `memory=agent_memory(database_url)` to `supervisor_route`. The supervisor retrieves relevant shared and current-task excerpts for planning. Each specialist retrieves context for its assignment and saves its completed output as the run proceeds, so later specialists can recall it. Results are task-scoped by default. Set `share_results=True` on the memory configuration to make new results available to future tasks through shared memory.

Retrieval uses the same configured embedding provider as the Memory Explorer and includes at most three excerpts by default. If embeddings are unavailable, the run continues and completed outputs can still be saved as text. Approval resumes reuse the saved worker transcript for the approved batch and use live retrieval for any subsequent assignments. Use the same supervisor and embedding configuration on the worker and API.

## Register agent tools

Pass `ToolSpec` entries to `tool_registry` to build a read-only mapping by tool name. Duplicate names fail during registration. Each entry carries a `requires_approval` flag for the worker to check before invoking a tool. The flag defaults to `True`.

```python
from langchain_core.tools import tool

from foreman.llm import llm_client
from foreman.tools import ToolSpec, tool_registry


@tool
def count_words(text: str) -> int:
    """Count whitespace-delimited words in text."""
    return len(text.split())


registry = tool_registry([ToolSpec(count_words, requires_approval=False)])
model = llm_client().bind_tools([entry.tool for entry in registry.values()])
```

## Run a worker

Reinstall the backend with `pip install -e ./backend` in the virtual environment to pick up LangGraph. Build a worker with a chat model, the tool registry for its role, and optional specialist instructions. Each invocation starts with a fresh transcript.

```python
from foreman.llm import llm_client
from foreman.worker import worker_agent

worker = worker_agent(llm_client(), registry, instructions="Analyze the assigned text.")
result = worker.invoke({"task": "Count the words in 'ready to begin'."})
outcome = result["outcome"]
```

The worker executes allowed calls and passes their results back to the model. A batch containing an approval-required call returns `approval_required` before running any calls in that batch. The outcome contains the calls requiring approval, and `result["messages"]` preserves the full request. Invalid calls and exhausted tool budgets return `blocked` with a reason. The default budget is eight tool calls per task.

Tool execution uses LangChain's synchronous `invoke` interface. Tool failures raised by the tool propagate to the caller.

## Route a task to specialists

Give `supervisor_route` a planning model and a map of worker names to agents and capability descriptions. The supervisor validates the model's structured plan, then invokes each specialist in order with its own task.

```python
from foreman.supervisor import WorkerSpec, supervisor_route

supervisor = supervisor_route(llm_client(), {
    "text_analyst": WorkerSpec(worker, "Analyze text and count words."),
})
result = supervisor.invoke({"task": "Count the words in 'ready to begin'."})
print(result["outcome"].status)
```

The defaults allow four subtasks with a minimum model-reported routing confidence of `0.7`. `result["assignments"]` contains the validated plan. `result["subtasks"]` contains each attempted assignment and its full worker result. The supervisor stops on `approval_required` or `escalation_required` and preserves the plan and results collected so far. Approval calls and their transcript are available in the affected worker's result. [LangGraph control flow](https://docs.langchain.com/oss/python/langgraph/graph-api#command)

## Queue a task

Start Valkey and reinstall the backend from the repository root in PowerShell.

```powershell
docker compose up -d --wait valkey
.\.venv\Scripts\python.exe -m pip install -e ./backend
```

Create a worker entry point such as `foreman_worker.py` that supplies its configured supervisor. For example, this worker uses one specialist to summarize text.

```python
import os

from foreman.agent_memory import agent_memory
from foreman.llm import llm_client
from foreman.queue import task_queue
from foreman.supervisor import WorkerSpec, supervisor_route
from foreman.tools import tool_registry
from foreman.worker import worker_agent

model = llm_client()
summarizer = worker_agent(model, tool_registry(), instructions="Summarize the supplied text.")
database_url = os.getenv("DATABASE_URL")
supervisor = supervisor_route(
    model,
    {"summarizer": WorkerSpec(summarizer, "Summarizes supplied text.")},
    memory=agent_memory(database_url) if database_url else None,
)
app = task_queue(supervisor, database_url=database_url)
```

For a local smoke test, start a single-process worker in another terminal. Use a Linux runtime for deployment. [Celery worker guide](https://docs.celeryq.dev/en/stable/userguide/workers.html) · [Celery platform support](https://docs.celeryq.dev/en/stable/faq.html#does-celery-support-windows)

```powershell
.\.venv\Scripts\python.exe -m celery -A foreman_worker:app worker --pool=solo --loglevel=INFO
```

The producer publishes a task through the same queue. Celery assigns a job ID and stores its result in Valkey.

```python
from foreman.queue import RUN_TASK, task_queue

job = task_queue().send_task(RUN_TASK, args=["Summarize this note. The handoff is ready for review."])
print(job.id)
payload = job.get(timeout=120)
print(payload["outcome"]["status"])
```

Both processes read `CELERY_BROKER_URL` and `CELERY_RESULT_BACKEND` from the process environment. The defaults use local Valkey databases `0` and `1`. The queue accepts JSON and returns the supervisor outcome, assignments, and worker transcripts as JSON. This includes pending approval calls. A worker acknowledges a job before running the supervisor, and supervisor exceptions become failed Celery jobs. [Celery Redis transport](https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/redis.html) · [Celery task acknowledgements](https://docs.celeryq.dev/en/stable/userguide/tasks.html)

If PostgreSQL is temporarily unreachable when a worker claims a browser task, Celery retries the claim after 2, 4, and 8 seconds. If those attempts are exhausted, the worker reports Failed. If PostgreSQL is still unavailable, a separate worker job saves the status once the database returns. The monitor shows the saved failure when you watch the task again.

Browser submissions already have a persistent task ID for memory capture. To capture results for a task queued from Python, use `foreman.submission.submit_task(database_url, task_queue(), task_id=task_id, prompt=prompt)` with a UUID you generated. Direct supervisor calls can pass `task_id` for an existing task row. Calls without a persistent task ID can still read shared memory.

## Persist a human review request

After initializing PostgreSQL, pass the database URL to the Celery worker entry point above. Use Celery's default UUID job IDs so the same ID can identify the task in PostgreSQL.

```python
import os

app = task_queue(supervisor, database_url=os.environ["DATABASE_URL"])
```

When the supervisor returns `approval_required` or `escalation_required`, the worker calls `escalate_to_human` and adds the approval ID to the Celery result. PostgreSQL saves the pending approval and the `awaiting_approval` task snapshot in one transaction. The reason describes the handoff. For tool review, the action includes the paused worker and its gated calls, while the task snapshot holds the full plan and transcripts. A handoff for low confidence or a blocked worker has no action.

You can also call the function with a serialized supervisor result and a UUID for the approval. Reuse the approval ID to recover the original request without changing its action, task snapshot, or decision. Use a new approval ID when the task is running and reaches a later handoff. Celery reports a failed job if approval storage raises an error.

## Resume after a human decision

Pass the approval UUID from the Celery result to `resume_after_approval` in a trusted backend process. Use the same supervisor and worker configuration that produced the handoff.

```python
from uuid import UUID

from foreman.approvals import resume_after_approval

receipt = resume_after_approval(
    database_url,
    approval_id=UUID(payload["approval_id"]),
    decision="approved",
    supervisor=supervisor,
)
print(receipt.status, receipt.pending_approval_id)
```

Tool approval resumes the saved worker transcript, runs the approved batch, and continues the remaining assignments. If another action needs approval, the receipt includes its new ID. Pass `decision="rejected"` to end the task, or pass `human_resolution="…"` with `decision="approved"` to close a handoff with no tool action. PostgreSQL records the decision before execution. Repeating the same decision reads the current task state. A process crash during execution can leave the task marked `running` for inspection.

## Stream task events

Start Valkey and install the backend dependencies. Set the same `VALKEY_URL` in the API, Celery worker, and approval-resume processes to enable publication.

```powershell
docker compose up -d --wait valkey
.\.venv\Scripts\python.exe -m pip install -e ./backend
$env:VALKEY_URL = 'redis://127.0.0.1:6379/0'
.\.venv\Scripts\python.exe -m uvicorn foreman.api:app --host 127.0.0.1 --port 8000
```

Generate a UUID and subscribe before sending the job. Use `GET /tasks/{task_id}/events` for server-sent events or `/tasks/{task_id}/events/ws` for WebSocket. This example opens the SSE connection in another PowerShell terminal.

```powershell
$taskId = [guid]::NewGuid().ToString()
Write-Output $taskId
curl.exe -N "http://127.0.0.1:8000/tasks/$taskId/events"
```

After `stream.ready`, use that UUID as the Celery job ID with `task_queue().send_task(RUN_TASK, args=[prompt], task_id=task_id)`. Each event carries its type, task UUID, UTC timestamp, optional worker name, and data. Event types cover task status, supervisor routing and plans, worker progress and output, tool names and result status, and approval IDs and decisions. SSE uses named events. WebSocket sends the same events as JSON.

Both transports send an idle heartbeat. On a Valkey subscription failure, SSE sends `stream.error` and ends the response, while WebSocket closes with code `1013`. Valkey Pub/Sub delivers events only to connected subscribers. Read stored task and approval state separately when reconnecting. [Valkey delivery semantics](https://valkey.io/topics/pubsub/#delivery-semantics)

The development API accepts loopback requests. Use [shared deployment authorization](#authorize-a-shared-deployment) to serve Foreman to other users.

## Watch task activity

Use Node.js 24.15 or newer on the Node 24 line, or Node.js 26 or newer. Start the FastAPI server and the Celery worker with Valkey events enabled as shown above, then start the React app.

```powershell
Set-Location frontend
npm ci
npm run dev
```

To run prompts from the browser, initialize PostgreSQL and start the API and Celery worker with the same `DATABASE_URL`, `CELERY_BROKER_URL`, and `VALKEY_URL`. Use the [worker configuration with PostgreSQL](#persist-a-human-review-request). Rerun schema initialization after upgrading an existing database to add the queue acknowledgement field.

Open [Foreman on localhost](http://localhost:5173), enter a prompt, and select **Run task**. Foreman reserves the task UUID, opens the live stream, then sends `POST /tasks` with the prompt and task UUID. The API returns HTTP 202 with the task ID once Celery accepts the request. If the browser cannot confirm submission, **Retry task** uses the original ID and prompt. The graph discovers specialists from the supervisor's plan and highlights each worker and its edge while it runs.

To follow a task submitted elsewhere, open **Watch task** in the top bar and enter its UUID, or open `?task=<uuid>`. If the connection drops, active agents show **Awaiting update** until a new event confirms their state. Vite proxies task requests to FastAPI on port 8000 by default. Set `FOREMAN_API_URL` to use a different backend address during development.

The **Event timeline** uses the same connection as the graph. It shows the last 100 received updates for the selected task in arrival order, including tool success or failure and expandable worker output. Scroll up to read earlier events and select **Jump to latest** to follow new ones again. Events published while you were disconnected are unavailable in the timeline.

Use **Dark mode** in the sidebar to switch between light and dark olive. The menu button in the top bar opens and closes the sidebar. Foreman remembers the theme in this browser and restores it when you return.

From the frontend directory, run `npm test` for the unit tests and `npm run build` for type checking and a production build.

## Review approvals in the task monitor

Set `DATABASE_URL` for the API to review pending requests, reject them, and resolve human-only handoffs. To approve tool batches, put the API and Celery worker on the same supervisor configuration. For example, create a local `foreman_web.py` entry point that imports the supervisor from the worker example above.

```python
import os

from foreman.api import create_app
from foreman_worker import supervisor

app = create_app(database_url=os.environ["DATABASE_URL"], supervisor=supervisor)
```

```powershell
.\.venv\Scripts\python.exe -m uvicorn foreman_web:app --host 127.0.0.1 --port 8000
```

Watch the task UUID in the browser. **Approval required** opens when a request arrives, including a request already pending when you connect. Review the reason and the full tool batch, then choose **Approve & resume** or **Reject**. A human-only handoff needs a written resolution to complete. Closing the dialog leaves the request pending and you can reopen it with **Review pending approval**.

## Explore stored memory

Set `DATABASE_URL` on the API and open **Memories** in the task monitor. Browse shared memories with **Load more**, or select **Watched task** after starting to watch a task. Recent memories appear newest first and include text saved without an embedding.

For semantic search with local Ollama, pull `all-minilm` or set `OLLAMA_EMBEDDING_MODEL` to another installed model.

```powershell
docker compose exec ollama ollama pull all-minilm
```

With Groq, Foreman defaults to FastEmbed for semantic search. Save memories with the same embedding model and dimension used for search. If you switch models or providers, existing memories remain browsable. Regenerate their vectors with the new model to include them in semantic results. Search displays up to 20 matches ranked by distance. [Ollama embeddings](https://docs.ollama.com/capabilities/embeddings)

```python
import os

from foreman.embeddings import memory_embeddings
from foreman.memory import SaveMemory, memory_store

embeddings = memory_embeddings()
text = "The approved draft goes to the editorial workspace."
vector = embeddings.embed_documents([text])[0]
memory_store(os.environ["DATABASE_URL"], SaveMemory(text, embedding=vector, embedding_model=embeddings.model))
```

## Authorize a shared deployment

For built-in JWT sessions, Google sign-in, and Gmail verification and recovery, see [Authentication and account recovery](docs/authentication.md).

### Use an identity proxy

Run the database initializer again to add task ownership. Keep FastAPI on loopback behind an HTTPS reverse proxy that authenticates every request. Set `FOREMAN_PUBLIC_ORIGIN` to the public HTTPS origin without a trailing slash. Generate a secret using Python's `secrets.token_urlsafe(32)` and set it as `FOREMAN_AUTH_PROXY_KEY` on FastAPI and the proxy. Keep that value server-side. Without proxy configuration, the API only accepts local requests.

The example [Caddyfile](deploy/Caddyfile) serves the frontend and the API on one origin. Build the frontend with `npm run build`, set `FOREMAN_PUBLIC_HOST` to the site's hostname, and set `FOREMAN_CADDY_USERS_FILE` to a file outside the public web root. Put one username and password hash per line, using `caddy hash-password` to generate each hash. Usernames are stable owner IDs and may contain letters, digits, dots, underscores, hyphens, and `@`, starting with a letter or digit. Run `caddy run --config deploy/Caddyfile` from the repository root. [Caddy authentication](https://caddyserver.com/docs/caddyfile/directives/basic_auth)

An alternative identity proxy must replace `X-Foreman-User` with the verified account ID and `X-Foreman-Proxy-Key` with the server-side secret on every request, including WebSocket upgrades. FastAPI checks those headers and rejects browser origins outside the configured site. Each user can watch, approve, and search task-scoped memories for tasks they own. All authenticated users can browse and search the explicitly shared memory library. Review its contents and any `share_results=True` settings before sharing the deployment.

Tasks created before authorization have no owner and are hidden in shared mode. An operator can assign a verified owner through PostgreSQL. A trusted Python producer can pass an `owner_id` to `submit_task` when queueing on behalf of a known account.

## Aiven connections

To use Aiven, replace the application URLs in your local `.env` with the service URLs. Set `sslmode=verify-full` on `DATABASE_URL`. Download the project CA from the PostgreSQL service's **Overview** page and set `PGSSLROOTCERT` to its absolute path in the runtime, or pass `sslrootcert` in the URL. Set `VALKEY_URL`, `CELERY_BROKER_URL`, and `CELERY_RESULT_BACKEND` to Aiven Valkey URLs using `rediss://` and `ssl_cert_reqs=required`. All three can use the same URL. `POSTGRES_PORT` and `VALKEY_PORT` configure Docker Compose's local port mappings. [Aiven TLS documentation](https://aiven.io/docs/platform/concepts/tls-ssl-certificates) · [Celery configuration](https://docs.celeryq.dev/en/stable/userguide/configuration.html)

For a local run, load `.env` into the Python processes. Pass `--env-file .env` to Uvicorn. To launch Celery from `.env`, use `python -m dotenv run -- python -m celery -A foreman_worker:app worker --pool=solo --loglevel=INFO`. On AWS, inject the same settings into both processes.
