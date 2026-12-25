import hashlib
import io
import json
import os
import time

import psycopg
import redis
from fastapi import (
    FastAPI,
    File,
    Header,
    HTTPException,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import JSONResponse
from minio import Minio
from pydantic import BaseModel, Field


# ------------------------------------------------------------
# Configuration
# ------------------------------------------------------------

DATABASE_URL = os.environ["DATABASE_URL"]
REDIS_URL = os.environ["REDIS_URL"]

MINIO_ENDPOINT = os.environ["MINIO_ENDPOINT"]
MINIO_ACCESS_KEY = os.environ["MINIO_ACCESS_KEY"]
MINIO_SECRET_KEY = os.environ["MINIO_SECRET_KEY"]

BUCKET_NAME = "datasheets"
IDEMPOTENCY_TTL = 86_400

# Phase 3 - Exercise 1: BOM query amplification.
# Assigned network parameters: K=3, S1=8, S2=4.
BOM_QUERY_COUNT = 30 + (2 * 3)       # 36 sub-parts
BOM_RTT_MS = 19.5                    # Remote database RTT
BOM_DB_PROCESSING_MS = 1.0           # Processing per DB query
BOM_SERVER_PROCESSING_MS = 25.0
BOM_PAYLOAD_MB = 1.5 + (0.1 * 8)     # 2.3 MB
BOM_BANDWIDTH_MBPS = 10 + 4          # 14 Mbit/s
BOM_CACHE_TTL = 300

# Three RTTs per remote database query, plus DB processing.
BOM_REMOTE_QUERY_DELAY = (
    (3 * BOM_RTT_MS + BOM_DB_PROCESSING_MS) / 1000
)
BOM_PAYLOAD_MS = (
    BOM_PAYLOAD_MB * 8 * 1000 / BOM_BANDWIDTH_MBPS
)

redis_client = redis.Redis.from_url(
    REDIS_URL,
    decode_responses=True,
)

minio_client = Minio(
    MINIO_ENDPOINT,
    access_key=MINIO_ACCESS_KEY,
    secret_key=MINIO_SECRET_KEY,
    secure=False,
)

app = FastAPI(
    title="Virtualization Homework API",
    description="Industrial spare parts management API",
    version="1.0.0",
)


# ------------------------------------------------------------
# Models
# ------------------------------------------------------------

class PartCreate(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    description: str | None = None
    stock: int = Field(default=0, ge=0)


class StockUpdate(BaseModel):
    stock: int = Field(ge=0)


class ReservationRequest(BaseModel):
    qty: int = Field(gt=0)


# ------------------------------------------------------------
# Helpers
# ------------------------------------------------------------

def get_connection():
    return psycopg.connect(DATABASE_URL)


def ensure_bucket_exists():
    if not minio_client.bucket_exists(BUCKET_NAME):
        minio_client.make_bucket(BUCKET_NAME)


def part_to_dict(row):
    return {
        "id": row[0],
        "name": row[1],
        "description": row[2],
        "stock": row[3],
        "created_at": row[4],
    }


# Redis atomically claims an idempotency key.
CLAIM_SCRIPT = """
local existing = redis.call('GET', KEYS[1])

if not existing then
    redis.call('SET', KEYS[1], ARGV[1] .. '|P', 'EX', ARGV[2])
    return {'NEW', ''}
end

local stored_hash = string.sub(existing, 1, 64)

if stored_hash ~= ARGV[1] then
    return {'MISMATCH', ''}
end

if string.sub(existing, 66, 66) == 'D' then
    return {'DONE', string.sub(existing, 68)}
end

return {'PROCESSING', ''}
"""

CACHE_SCRIPT = """
local existing = redis.call('GET', KEYS[1])

if existing == ARGV[1] .. '|P' then
    redis.call('SET', KEYS[1], ARGV[1] .. '|D|' .. ARGV[2],
               'EX', ARGV[3])
    return 1
end

return 0
"""

RELEASE_SCRIPT = """
local existing = redis.call('GET', KEYS[1])

if existing == ARGV[1] .. '|P' then
    return redis.call('DEL', KEYS[1])
end

return 0
"""


# ------------------------------------------------------------
# Basic endpoints
# ------------------------------------------------------------

@app.get("/")
def root():
    return {
        "message": "Virtualization Homework API is running",
        "group": {"K": 3, "S1": 8, "S2": 4},
    }


@app.get("/health")
def health():
    return {"status": "healthy"}


# ------------------------------------------------------------
# Parts
# ------------------------------------------------------------

@app.post("/parts", status_code=status.HTTP_201_CREATED)
def create_part(part: PartCreate, response: Response):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO parts (name, description, stock)
                VALUES (%s, %s, %s)
                RETURNING id, name, description, stock, created_at
                """,
                (part.name, part.description, part.stock),
            )
            row = cur.fetchone()

    response.headers["Location"] = f"/parts/{row[0]}"
    return part_to_dict(row)


@app.get("/parts")
def list_parts():
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name, description, stock, created_at
                FROM parts
                ORDER BY id
                """
            )
            rows = cur.fetchall()

    return [part_to_dict(row) for row in rows]


@app.get("/parts/{part_id}")
def get_part(part_id: int):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name, description, stock, created_at
                FROM parts
                WHERE id = %s
                """,
                (part_id,),
            )
            row = cur.fetchone()

    if row is None:
        raise HTTPException(404, "Part not found")

    return part_to_dict(row)


@app.put("/parts/{part_id}/stock")
def update_stock(part_id: int, update: StockUpdate):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE parts
                SET stock = %s
                WHERE id = %s
                RETURNING id, name, stock
                """,
                (update.stock, part_id),
            )
            row = cur.fetchone()

    if row is None:
        raise HTTPException(404, "Part not found")

    return {"id": row[0], "name": row[1], "stock": row[2]}


@app.delete("/parts")
def delete_parts():
    raise HTTPException(
        status_code=405,
        detail="Deleting the entire parts collection is not allowed",
        headers={"Allow": "GET, POST"},
    )


# ------------------------------------------------------------
# Reservations (idempotent, row-locked)
# ------------------------------------------------------------

@app.patch("/parts/{part_id}/reserve")
def reserve_part(
    part_id: int,
    request: ReservationRequest,
    idempotency_key: str = Header(
        ...,
        alias="Idempotency-Key",
        min_length=1,
    ),
):
    # Hash the normalized JSON request body.
    payload = json.dumps(
        request.model_dump(),
        sort_keys=True,
        separators=(",", ":"),
    )
    payload_hash = hashlib.sha256(payload.encode()).hexdigest()

    redis_key = f"idempotency:reserve:{idempotency_key}"

    # Atomically claim the key or retrieve a previous result.
    result = redis_client.eval(
        CLAIM_SCRIPT,
        1,
        redis_key,
        payload_hash,
        IDEMPOTENCY_TTL,
    )

    state, cached_body = result

    if state == "MISMATCH":
        raise HTTPException(
            status_code=422,
            detail="Idempotency-Key was already used with a different payload",
        )

    if state == "DONE":
        cached = json.loads(cached_body)
        return JSONResponse(
            status_code=cached["status"],
            content=cached["body"],
        )

    # If another identical request is currently processing, wait for its
    # cached response rather than reserving again.
    if state == "PROCESSING":
        for _ in range(100):
            time.sleep(0.1)

            cached_value = redis_client.get(redis_key)

            if cached_value is None:
                raise HTTPException(
                    status_code=503,
                    detail="Reservation processing expired; retry the request",
                )

            if cached_value.startswith(payload_hash + "|D|"):
                cached = json.loads(cached_value[67:])
                return JSONResponse(
                    status_code=cached["status"],
                    content=cached["body"],
                )

        raise HTTPException(
            status_code=503,
            detail="Reservation is still processing; retry with the same key",
        )

    try:
        # PostgreSQL transaction with row-level locking.
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, name, stock
                    FROM parts
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (part_id,),
                )

                part = cur.fetchone()

                if part is None:
                    result_body = {"detail": "Part not found"}
                    result_status = 404

                elif part[2] < request.qty:
                    result_body = {
                        "detail": "Insufficient stock",
                        "available": part[2],
                        "requested": request.qty,
                    }
                    result_status = 409

                else:
                    new_stock = part[2] - request.qty

                    cur.execute(
                        """
                        UPDATE parts
                        SET stock = %s
                        WHERE id = %s
                        """,
                        (new_stock, part_id),
                    )

                    result_body = {
                        "message": "Reservation successful",
                        "id": part[0],
                        "name": part[1],
                        "reserved": request.qty,
                        "remaining_stock": new_stock,
                    }
                    result_status = 200

        # Cache the final response after the DB transaction commits.
        cached_response = json.dumps({
            "status": result_status,
            "body": result_body,
        })

        redis_client.eval(
            CACHE_SCRIPT,
            1,
            redis_key,
            payload_hash,
            cached_response,
            IDEMPOTENCY_TTL,
        )

        return JSONResponse(
            status_code=result_status,
            content=result_body,
        )

    except Exception:
        redis_client.eval(
            RELEASE_SCRIPT,
            1,
            redis_key,
            payload_hash,
        )
        raise


# ------------------------------------------------------------
# Datasheets (PostgreSQL metadata + MinIO object storage)
# ------------------------------------------------------------

@app.post("/parts/{part_id}/datasheet")
def upload_datasheet(
    part_id: int,
    file: UploadFile = File(...),
):
    file_data = file.file.read()

    if not file_data:
        raise HTTPException(400, "Uploaded file is empty")

    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(415, "Only PDF files are accepted")

    sha256_hash = hashlib.sha256(file_data).hexdigest()
    object_key = f"parts/{part_id}/{file.filename}"

    # Verify that the part exists.
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM parts WHERE id = %s",
                (part_id,),
            )

            if cur.fetchone() is None:
                raise HTTPException(404, "Part not found")

    ensure_bucket_exists()

    minio_client.put_object(
        bucket_name=BUCKET_NAME,
        object_name=object_key,
        data=io.BytesIO(file_data),
        length=len(file_data),
        content_type="application/pdf",
        metadata={"sha256": sha256_hash},
    )

    # Store only the object key and hash in PostgreSQL.
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE parts
                SET datasheet_key = %s,
                    datasheet_sha256 = %s
                WHERE id = %s
                """,
                (object_key, sha256_hash, part_id),
            )

    return {
        "message": "Datasheet uploaded successfully",
        "part_id": part_id,
        "object_key": object_key,
        "sha256": sha256_hash,
        "file_size_bytes": len(file_data),
    }


# ------------------------------------------------------------
# Phase 3 - Exercise 1: BOM query amplification
# ------------------------------------------------------------

BOM_JOIN_QUERY = """
    SELECT
        a.id,
        a.name,
        a.description,
        ai.line_number,
        ai.quantity,
        p.id,
        p.name,
        p.description,
        p.stock
    FROM assemblies a
             LEFT JOIN assembly_items ai
                       ON ai.assembly_id = a.id
             LEFT JOIN parts p
                       ON p.id = ai.part_id
    WHERE a.id = %s
    ORDER BY ai.line_number
"""


def simulate_remote_query():
    """Simulate the latency of one remote database query."""
    time.sleep(BOM_REMOTE_QUERY_DELAY)


def bom_latency_estimate(query_count: int):
    """Calculate the theoretical end-to-end latency budget."""
    database_ms = query_count * (
        3 * BOM_RTT_MS + BOM_DB_PROCESSING_MS
    )

    return round(
        database_ms
        + BOM_SERVER_PROCESSING_MS
        + BOM_PAYLOAD_MS,
        2,
    )


def fetch_bom_via_join(assembly_id: int):
    """Retrieve a complete BOM with a single SQL JOIN."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(BOM_JOIN_QUERY, (assembly_id,))
            rows = cur.fetchall()

    if not rows:
        return None

    return {
        "assembly_id": rows[0][0],
        "assembly_name": rows[0][1],
        "description": rows[0][2],
        "parts": [
            {
                "line_number": row[3],
                "quantity": row[4],
                "part_id": row[5],
                "part_name": row[6],
                "part_description": row[7],
                "stock": row[8],
            }
            for row in rows
            if row[5] is not None
        ],
    }


@app.get("/assemblies/{assembly_id}/bom")
def get_assembly_bom(
    assembly_id: int,
    strategy: str = "n_plus_one",
):
    if strategy not in ("n_plus_one", "join", "cache"):
        raise HTTPException(
            status_code=400,
            detail="Strategy must be n_plus_one, join, or cache",
        )

    start_time = time.perf_counter()
    cache_status = "not_used"
    query_count = 0

    cache_key = f"bom:assembly:{assembly_id}"

    # --------------------------------------------------------
    # Strategy 1: Redis cache
    # --------------------------------------------------------
    if strategy == "cache":
        cached_bom = redis_client.get(cache_key)

        if cached_bom is not None:
            bom = json.loads(cached_bom)
            cache_status = "hit"
            query_count = 0
        else:
            cache_status = "miss"
            simulate_remote_query()

            bom = fetch_bom_via_join(assembly_id)
            query_count = 1

            if bom is None:
                raise HTTPException(404, "Assembly not found")

            redis_client.setex(
                cache_key,
                BOM_CACHE_TTL,
                json.dumps(bom),
            )

    # --------------------------------------------------------
    # Strategy 2: N+1 queries
    # --------------------------------------------------------
    elif strategy == "n_plus_one":
        # Query 1: retrieve the assembly header and its item IDs.
        simulate_remote_query()

        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        id,
                        name,
                        description,
                        ARRAY(
                            SELECT json_build_array(
                                part_id, line_number, quantity
                            )::text
                            FROM assembly_items
                            WHERE assembly_id = assemblies.id
                            ORDER BY line_number
                        )
                    FROM assemblies
                    WHERE id = %s
                    """,
                    (assembly_id,),
                )

                assembly = cur.fetchone()

        query_count = 1

        if assembly is None:
            raise HTTPException(404, "Assembly not found")

        parts = []

        # 36 sequential queries: one for each sub-part.
        for item_json in assembly[3]:
            part_id, line_number, quantity = json.loads(item_json)

            simulate_remote_query()

            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT id, name, description, stock
                        FROM parts
                        WHERE id = %s
                        """,
                        (part_id,),
                    )

                    part = cur.fetchone()

            query_count += 1

            if part is not None:
                parts.append({
                    "line_number": line_number,
                    "quantity": quantity,
                    "part_id": part[0],
                    "part_name": part[1],
                    "part_description": part[2],
                    "stock": part[3],
                })

        bom = {
            "assembly_id": assembly[0],
            "assembly_name": assembly[1],
            "description": assembly[2],
            "parts": parts,
        }

    # --------------------------------------------------------
    # Strategy 3: Single SQL JOIN
    # --------------------------------------------------------
    else:
        simulate_remote_query()

        bom = fetch_bom_via_join(assembly_id)
        query_count = 1

        if bom is None:
            raise HTTPException(404, "Assembly not found")

    # Simulate server-side processing time.
    time.sleep(BOM_SERVER_PROCESSING_MS / 1000)

    measured_server_ms = round(
        (time.perf_counter() - start_time) * 1000,
        2,
    )

    estimated_total_ms = bom_latency_estimate(query_count)

    return {
        "strategy": strategy,
        "cache_status": cache_status,
        "assembly": bom,
        "sub_parts_returned": len(bom["parts"]),
        "database_queries": query_count,
        "measured_server_ms": measured_server_ms,
        "estimated_database_and_network_ms": estimated_total_ms,
        "payload_transmission_ms": round(BOM_PAYLOAD_MS, 2),
    }
