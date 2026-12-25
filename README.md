# Virtualisation and Industrial Control on the Cloud — Homework

An industrial spare-parts management API demonstrating containerisation, network isolation,
service orchestration, idempotent reservations, object storage, and BOM query amplification.

## Architecture

```
Client
  │
  ▼
Nginx (:8080)  ──reverse proxy──▶  FastAPI (:8000)
                                      │
                    ┌─────────────────┼─────────────────┐
                    ▼                 ▼                 ▼
             PostgreSQL (:5432)  Redis (:6379)    MinIO (:9000/:9001)
             parts & assemblies  idempotency      PDF datasheet objects
             BOM data           keys + BOM cache
```

All services run on an internal Docker bridge network (`virtualization_network`).
Only Nginx, PostgreSQL, Redis, MinIO, and the API ports are published to the host.

## Project Structure

```
.
├── app/
│   ├── main.py              # FastAPI application
│   ├── benchmark.py         # CPU parallelism benchmark (multiprocessing)
│   └── create_test_pdf.py   # Generates a 23 MB test PDF for upload testing
├── docs/                    # Assignment PDFs
├── nginx/
│   └── nginx.conf           # Reverse proxy configuration (100 MB upload limit)
├── schema/
│   ├── 01-schema.sql        # Database tables (auto-applied on first start)
│   └── 02-seed.sql          # Demo assembly with 36 sub-parts
├── screenshots/             # Evidence screenshots for the report
├── docker-compose.yml
├── requirements.txt
├── .env.example
└── .gitignore
```

## Quick Start

1. Create your environment file and set your own passwords:

   ```bash
   cp .env.example .env
   ```

   | Variable | Used by |
   | --- | --- |
   | `POSTGRES_PASSWORD` | PostgreSQL and API connection string |
   | `REDIS_PASSWORD` | Redis and API connection string |
   | `MINIO_ROOT_USER` | MinIO and API access key |
   | `MINIO_ROOT_PASSWORD` | MinIO and API secret key |

2. Start all services:

   ```bash
   docker compose up -d
   ```

   On the first start, `schema/01-schema.sql` and `schema/02-seed.sql` are applied
   automatically. Existing `postgres_data` volumes are left untouched; if you already
   created the tables manually, nothing is overwritten.

3. Open the API documentation:

   | Service | URL |
   | --- | --- |
   | Swagger UI (via Nginx) | http://localhost:8080/docs |
   | Swagger UI (direct) | http://localhost:8000/docs |
   | MinIO Console | http://localhost:9001 |

## API Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/` | Service info and group parameters (`K=3, S1=8, S2=4`) |
| `GET` | `/health` | Health check |
| `POST` | `/parts` | Create a part (`201 Created`, `Location` header) |
| `GET` | `/parts` | List all parts |
| `GET` | `/parts/{part_id}` | Get one part |
| `PUT` | `/parts/{part_id}/stock` | Set stock level |
| `DELETE` | `/parts` | Not allowed (`405 Method Not Allowed`) |
| `PATCH` | `/parts/{part_id}/reserve` | Reserve stock — requires `Idempotency-Key` header |
| `POST` | `/parts/{part_id}/datasheet` | Upload a PDF datasheet to MinIO, metadata to PostgreSQL |
| `GET` | `/assemblies/{assembly_id}/bom` | Retrieve a BOM using `strategy=n_plus_one`, `join`, or `cache` |

### Idempotent reservations

`PATCH /parts/{part_id}/reserve` requires an `Idempotency-Key` header.

- The request body hash is stored in Redis with the key for 24 hours.
- Replaying the same key with the same payload returns the cached response without
  reserving twice.
- Reusing the key with a different payload returns `422`.
- Concurrent identical requests wait for the in-flight result instead of double-reserving.
- The PostgreSQL row is locked with `SELECT ... FOR UPDATE` inside the transaction.

### Datasheet uploads

- Only non-empty `.pdf` files are accepted (`415` otherwise).
- Files are stored in MinIO under `parts/{part_id}/{filename}` with a SHA-256 metadata hash.
- PostgreSQL stores only `datasheet_key` and `datasheet_sha256`.
- Generate a sample 23 MB PDF:

  ```bash
  python app/create_test_pdf.py
  # or inside the container:
  docker compose exec api python create_test_pdf.py
  ```

### BOM strategies

Parameters assigned for the exercise: `K=3`, `S1=8`, `S2=4`.

| Parameter | Value |
| --- | --- |
| Sub-parts | `30 + 2K = 36` |
| Database RTT | `19.5 ms` |
| DB processing per query | `1.0 ms` |
| Server processing | `25 ms` |
| Payload | `1.5 + 0.1*S1 = 2.3 MB` |
| Bandwidth | `10 + S2 = 14 Mbit/s` |
| BOM cache TTL | `300 s` |

- `n_plus_one` — 1 assembly query + 36 sequential part queries (37 total).
- `join` — 1 query using a single SQL `JOIN`.
- `cache` — Redis lookup with 300 s TTL; on a miss it loads via the single `JOIN`.

Example:

```bash
curl "http://localhost:8080/assemblies/1/bom?strategy=n_plus_one"
curl "http://localhost:8080/assemblies/1/bom?strategy=join"
curl "http://localhost:8080/assemblies/1/bom?strategy=cache"
```

## CPU Benchmark

`app/benchmark.py` measures CPU-bound throughput with multiple processes.

```bash
# Inside the running API container:
docker compose exec api python benchmark.py --workers 1
docker compose exec api python benchmark.py --workers 2
docker compose exec api python benchmark.py --workers 4
```

Options: `--workers` (required), `--work` (default `40,000,000`), `--repeats` (default `3`).

## Screenshots

Evidence screenshots are in [`screenshots/`](screenshots) and cover:

- Container stack and resource isolation
- PostgreSQL schema and seeded assembly data
- Parts CRUD, stock update, `405` on collection delete
- Idempotent reservation, replay, payload mismatch, insufficient stock `409`
- Datasheet upload to MinIO and PostgreSQL metadata
- BOM strategies: N+1, SQL JOIN, Redis cache miss/hit
- CPU topology and multiprocessing benchmarks

## Notes

- Assignment PDFs are in [`docs/`](docs).
- `.env` is intentionally ignored by Git. Never commit real credentials.
- The generated 23 MB test PDF and `__pycache__` are also ignored.
