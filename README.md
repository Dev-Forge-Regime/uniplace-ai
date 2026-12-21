# uniplace-ai

UniPlace's AI service: a FastAPI app for the general and agent chatbots, the voice assistant, RAG search, community
search and moderation, contract and room recommendations, payment summaries and operations monitoring. It was split out
of [IBM-1st-Project](https://github.com/Dev-Forge-Regime/IBM-1st-Project) (`AI/`) with its history.

The UniPlace backend (Spring) is its only caller. The endpoints and the contract version are in
[docs/AI_API_CONTRACT.md](docs/AI_API_CONTRACT.md), which this repository owns; change it here, together with the
service. The service does not connect to UniPlace's MySQL: what it needs from business data goes through the backend's
`AiDataContract`.

## Run locally

Use Python 3.11, which the container image and CI also use. For local vector search, set
`MILVUS_URI=http://127.0.0.1:19530` in `.env` and configure the embedding provider there.

```bash
test -f .env || cp .env.example .env    # then fill in the keys
```

Generate the local object store credentials once per checkout. The file is private to the local account.

```bash
(umask 077; set -C; printf 'MINIO_ROOT_PASSWORD=%s\nMILVUS_STORAGE_PASSWORD=%s\n' \
  "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" > .env.compose)
docker compose --env-file .env.compose up -d --wait
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

Milvus accepts client requests on loopback. Set `MILVUS_HOST_PORT` in `.env.compose` to select a different local port
and update `MILVUS_URI` to match. MinIO and etcd share a private Docker network with Milvus. Milvus uses the
`uniplace-milvus` account to read and write its `a-bucket` objects. For service health, run
`docker compose --env-file .env.compose ps` or `docker compose --env-file .env.compose exec etcd etcdctl endpoint health`.

For an existing checkout, run `docker compose down` **before updating the checkout** and back up
the `etcd-data`, `minio-data` and `milvus-data` volumes together. Use the same Compose project name and directory
when starting the updated stack so it reuses the three volumes. Generate `.env.compose` on the first upgrade.
Startup provisions the bucket account and keeps the existing bucket, vector collection names and data paths.
To rotate either password later, run `docker compose --env-file .env.compose down`, update the corresponding value in
`.env.compose`, then run `docker compose --env-file .env.compose up -d --wait`. Both commands preserve the volumes.

With the Python environment active, run `bash tests/check_local_vector_store.sh` to verify port bindings, bucket
permissions, credential rotation and policy indexing in a temporary Compose project.

The container image runs the same app (`uvicorn app.main:app` on port 8000).

Daily stock alerts stay in memory by default. To share one daily result across Linux workers
and restarts, provision the [private state directory](docs/AI_API_CONTRACT.md#daily-stock-alerts)
and set `STOCK_ALERT_STATE_DIR` on every worker.

### Choose a runtime

The default `requirements.txt` and Docker build retain the full service, including local BGE
embeddings and speech. The search profile runs the same text and document APIs with file-based
policy search and optional Milvus using OpenAI or WatsonX embeddings. It omits PyTorch,
SentenceTransformers, Whisper, MeloTTS, the speech dictionaries and FFmpeg. Use a fresh Python
3.11 environment for this profile so previous speech packages cannot mask missing dependencies.

```bash
python -m pip install -r requirements/search.txt
python -m pip check
python -m unittest discover -s tests -p check_search_runtime.py
uvicorn app.main:app --port 8000
```

Build and check the search image locally with the same isolated test used on pull requests.

```bash
docker build --build-arg INSTALL_PROFILE=search -t uniplace-search:test .
docker run --rm --network none -v "$PWD/tests:/app/tests:ro" uniplace-search:test \
  python -m unittest discover -s tests -p check_search_runtime.py
```

The image published by the existing release job continues to use the full profile. Keep the
full install for `EMBEDDING_PROVIDER=bge`. Speech pins live in `requirements/speech.txt`.
For a local full installation, provision FFmpeg and libsndfile, install `requirements.txt`,
then run `python -m unidic download`. Provision the MeloTTS tokenizers, Korean model and
the configured Whisper model before running the explicit Korean round trip.

```bash
python -m unittest discover -s tests -p check_korean_voice.py
```

This check sends a Korean phrase through synthesis, validates the WAV and posts the result to
recognition. It requires model access or a populated local model cache. The ordinary test suite
uses synthetic inference responses so it can run offline.

### Measure HTTP latency

Run `python tests/benchmark_http.py` on Linux with either Python 3.11 installation. The script
starts a private loopback server over a passed TCP socket and uses a temporary policy directory.
The four cases cover recommendations with 5 and 50 spaces, file search across 50 synthetic
policies under a tenant role and opening a verified policy revision. The benchmark disables
startup tasks, Milvus and external model calls. No existing policy files or accounts are needed.

To compare the current checkout with a trusted local revision, run the following from this
repository. The two servers share the same fixtures and alternate first place each round.

```bash
baseline=$(mktemp -d)
git archive 30e1997 app data | tar -x -C "$baseline"
python tests/benchmark_http.py --baseline "$baseline" --batch-size 80 > "$baseline/latency.json"
```

Each case runs four rounds with one client and four rounds with eight concurrent clients.
`--batch-size` sets requests per round across all clients and must be divisible by eight.
The JSON reports median and nearest-rank p95 in milliseconds from sending the request through
receiving the full body, excluding warm-up. It also records response SHA-256 hashes. The run
fails on a wrong recommendation, unexpected source, changed response bytes or incorrect access
after losing a role, revising a document or withdrawing it. These measurements describe the
local fixture workload and will vary with host load.

## Image

The Image workflow checks REST and search on pull requests and pushes to `dev` and `main`. It publishes
`uniplace-ai:<commit>` and `uniplace-ai:main` to Amazon ECR on
each push to `main`. It needs the `AWS_ROLE_ARN`, `AWS_REGION` and `AWS_ACCOUNT_ID` secrets, and the AWS role must trust
this repository (`repo:Dev-Forge-Regime/uniplace-ai:*`).

The cluster runs `uniplace-ai:latest` (IBM-1st-Project `deploy/k8s/ai`), which IBM-1st-Project's `dev` pipeline still
pushes. Move `latest` here only by running the Image workflow by hand with "promote to latest", once the UniPlace
backend deployed with it matches this service.
