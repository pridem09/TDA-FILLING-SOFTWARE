from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List, Optional
import logging
import os
from decimal import Decimal
from typing import List, Optional

import psycopg2
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

logger = logging.getLogger(__name__)

app = FastAPI(
    title="TDS Filing Software API",
    description="Backend API for TDS deductor and challan management",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def init_db_schema() -> None:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        logger.warning("DATABASE_URL not set; skipping schema.sql execution on startup.")
        return

    schema_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")
    if not os.path.exists(schema_path):
        logger.warning("schema.sql not found at %s; skipping.", schema_path)
        return

    with open(schema_path, "r", encoding="utf-8") as f:
        schema_sql = f.read()

    conn = psycopg2.connect(database_url)
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(schema_sql)
        logger.info("Database schema initialized successfully from schema.sql.")
    except psycopg2.Error as exc:
        conn.rollback()
        if "already exists" in str(exc).lower():
            logger.info("Schema objects already exist; continuing startup: %s", exc)
        else:
            logger.error("Failed to execute schema.sql on startup: %s", exc)
            raise
    finally:
        conn.close()


@app.on_event("startup")
def on_startup() -> None:
    init_db_schema()


class DeductorCreate(BaseModel):
    tan: str
    name: str
    category: str = "Company"


class Deductor(DeductorCreate):
    id: int


class ChallanCreate(BaseModel):
    deductor_id: int
    bsr_code: str
    deposit_date: str
    challan_serial_no: str
    section_code: str
    amount: float


class Challan(ChallanCreate):
    id: int


class ChallanAllocationRequest(BaseModel):
    tenant_id: str
    challan_id: str
    deduction_id: str
    allocation_amount: float


deductors_db: List[Deductor] = []
challans_db: List[Challan] = []


@app.get("/")
def health_check():
    return {"status": "healthy", "service": "TDS Filing Software API"}


@app.get("/deductors", response_model=List[Deductor])
def list_deductors():
    return deductors_db


@app.post("/deductors", response_model=Deductor, status_code=201)
def create_deductor(payload: DeductorCreate):
    deductor = Deductor(id=len(deductors_db) + 1, **payload.model_dump())
    deductors_db.append(deductor)
    return deductor


@app.get("/deductors/{deductor_id}", response_model=Deductor)
def get_deductor(deductor_id: int):
    for deductor in deductors_db:
        if deductor.id == deductor_id:
            return deductor
    raise HTTPException(status_code=404, detail="Deductor not found")


@app.get("/challans", response_model=List[Challan])
def list_challans(deductor_id: Optional[int] = None):
    if deductor_id is not None:
        return [c for c in challans_db if c.deductor_id == deductor_id]
    return challans_db


@app.post("/challans", response_model=Challan, status_code=201)
def create_challan(payload: ChallanCreate):
    challan = Challan(id=len(challans_db) + 1, **payload.model_dump())
    challans_db.append(challan)
    return challan


@app.get("/challans/{challan_id}", response_model=Challan)
def get_challan(challan_id: int):
    for challan in challans_db:
        if challan.id == challan_id:
            return challan
    raise HTTPException(status_code=404, detail="Challan not found")


@app.post("/challans/allocate")
def allocate_challan_to_deduction(payload: ChallanAllocationRequest):
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise HTTPException(status_code=500, detail="DATABASE_URL is not configured")

    alloc_amount = Decimal(str(payload.allocation_amount))
    if alloc_amount <= Decimal("0"):
        raise HTTPException(status_code=400, detail="allocation_amount must be greater than zero")

    conn = psycopg2.connect(database_url)
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SET LOCAL app.current_tenant_id = %s",
                    (payload.tenant_id,),
                )

                cur.execute(
                    """
                    SELECT total_deposit_amount, allocated_amount, version
                    FROM challans
                    WHERE challan_id = %s AND tenant_id = %s
                    FOR UPDATE
                    """,
                    (payload.challan_id, payload.tenant_id),
                )
                challan_row = cur.fetchone()
                if not challan_row:
                    raise HTTPException(status_code=404, detail="Challan not found")

                total_deposit, allocated_amount, _version = challan_row
                available_balance = total_deposit - allocated_amount
                if alloc_amount > available_balance:
                    raise HTTPException(
                        status_code=409,
                        detail="Insufficient unallocated balance in challan",
                    )

                cur.execute(
                    """
                    SELECT total_tax_deducted, challan_id
                    FROM deductions
                    WHERE deduction_id = %s AND tenant_id = %s
                    FOR UPDATE
                    """,
                    (payload.deduction_id, payload.tenant_id),
                )
                deduction_row = cur.fetchone()
                if not deduction_row:
                    raise HTTPException(status_code=404, detail="Deduction not found")

                total_tax_deducted, existing_challan_id = deduction_row
                if existing_challan_id is not None:
                    raise HTTPException(
                        status_code=409,
                        detail="Deduction is already allocated to a challan",
                    )
                if alloc_amount > total_tax_deducted:
                    raise HTTPException(
                        status_code=400,
                        detail="Allocation amount exceeds total tax deducted",
                    )

                cur.execute(
                    """
                    UPDATE challans
                    SET allocated_amount = allocated_amount + %s,
                        version = version + 1,
                        updated_at = NOW()
                    WHERE challan_id = %s AND tenant_id = %s
                    """,
                    (alloc_amount, payload.challan_id, payload.tenant_id),
                )

                cur.execute(
                    """
                    UPDATE deductions
                    SET challan_id = %s,
                        challan_allocated_amount = %s,
                        updated_at = NOW()
                    WHERE deduction_id = %s AND tenant_id = %s
                    """,
                    (
                        payload.challan_id,
                        alloc_amount,
                        payload.deduction_id,
                        payload.tenant_id,
                    ),
                )

        return {
            "status": "allocated",
            "tenant_id": payload.tenant_id,
            "challan_id": payload.challan_id,
            "deduction_id": payload.deduction_id,
            "allocated_amount": float(alloc_amount),
        }
    except HTTPException:
        raise
    except psycopg2.Error as exc:
        conn.rollback()
        raise HTTPException(status_code=400, detail=f"Database error: {exc}")
    finally:
        conn.close()
app = FastAPI(
    title="TDS Filing Software API",
    description="Backend API for TDS deductor and challan management",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class DeductorCreate(BaseModel):
    tan: str
    name: str
    category: str = "Company"


class Deductor(DeductorCreate):
    id: int


class ChallanCreate(BaseModel):
    deductor_id: int
    bsr_code: str
    deposit_date: str
    challan_serial_no: str
    section_code: str
    amount: float


class Challan(ChallanCreate):
    id: int


deductors_db: List[Deductor] = []
challans_db: List[Challan] = []


@app.get("/")
def health_check():
    return {"status": "ok", "service": "TDS Filing Software API"}


@app.get("/deductors", response_model=List[Deductor])
def list_deductors():
    return deductors_db


@app.post("/deductors", response_model=Deductor, status_code=201)
def create_deductor(payload: DeductorCreate):
    deductor = Deductor(id=len(deductors_db) + 1, **payload.model_dump())
    deductors_db.append(deductor)
    return deductor


@app.get("/deductors/{deductor_id}", response_model=Deductor)
def get_deductor(deductor_id: int):
    for deductor in deductors_db:
        if deductor.id == deductor_id:
            return deductor
    raise HTTPException(status_code=404, detail="Deductor not found")


@app.get("/challans", response_model=List[Challan])
def list_challans(deductor_id: Optional[int] = None):
    if deductor_id is not None:
        return [c for c in challans_db if c.deductor_id == deductor_id]
    return challans_dbimport logging
import os
from decimal import Decimal
from typing import List, Optional

import psycopg2
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

logger = logging.getLogger(__name__)

app = FastAPI(
    title="TDS Filing Software API",
    description="Backend API for TDS deductor and challan management",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def init_db_schema() -> None:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        logger.warning("DATABASE_URL not set; skipping schema.sql execution on startup.")
        return

    schema_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")
    if not os.path.exists(schema_path):
        logger.warning("schema.sql not found at %s; skipping.", schema_path)
        return

    with open(schema_path, "r", encoding="utf-8") as f:
        schema_sql = f.read()

    conn = psycopg2.connect(database_url)
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(schema_sql)
        logger.info("Database schema initialized successfully from schema.sql.")
    except psycopg2.Error as exc:
        conn.rollback()
        if "already exists" in str(exc).lower():
            logger.info("Schema objects already exist; continuing startup: %s", exc)
        else:
            logger.error("Failed to execute schema.sql on startup: %s", exc)
            raise
    finally:
        conn.close()


@app.on_event("startup")
def on_startup() -> None:
    init_db_schema()


class DeductorCreate(BaseModel):
    tan: str
    name: str
    category: str = "Company"


class Deductor(DeductorCreate):
    id: int


class ChallanCreate(BaseModel):
    deductor_id: int
    bsr_code: str
    deposit_date: str
    challan_serial_no: str
    section_code: str
    amount: float


class Challan(ChallanCreate):
    id: int


class ChallanAllocationRequest(BaseModel):
    tenant_id: str
    challan_id: str
    deduction_id: str
    allocation_amount: float


deductors_db: List[Deductor] = []
challans_db: List[Challan] = []


@app.get("/")
def health_check():
    return {"status": "healthy", "service": "TDS Filing Software API"}


@app.get("/deductors", response_model=List[Deductor])
def list_deductors():
    return deductors_db


@app.post("/deductors", response_model=Deductor, status_code=201)
def create_deductor(payload: DeductorCreate):
    deductor = Deductor(id=len(deductors_db) + 1, **payload.model_dump())
    deductors_db.append(deductor)
    return deductor


@app.get("/deductors/{deductor_id}", response_model=Deductor)
def get_deductor(deductor_id: int):
    for deductor in deductors_db:
        if deductor.id == deductor_id:
            return deductor
    raise HTTPException(status_code=404, detail="Deductor not found")


@app.get("/challans", response_model=List[Challan])
def list_challans(deductor_id: Optional[int] = None):
    if deductor_id is not None:
        return [c for c in challans_db if c.deductor_id == deductor_id]
    return challans_db


@app.post("/challans", response_model=Challan, status_code=201)
def create_challan(payload: ChallanCreate):
    challan = Challan(id=len(challans_db) + 1, **payload.model_dump())
    challans_db.append(challan)
    return challan


@app.get("/challans/{challan_id}", response_model=Challan)
def get_challan(challan_id: int):
    for challan in challans_db:
        if challan.id == challan_id:
            return challan
    raise HTTPException(status_code=404, detail="Challan not found")


@app.post("/challans/allocate")
def allocate_challan_to_deduction(payload: ChallanAllocationRequest):
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise HTTPException(status_code=500, detail="DATABASE_URL is not configured")

    alloc_amount = Decimal(str(payload.allocation_amount))
    if alloc_amount <= Decimal("0"):
        raise HTTPException(status_code=400, detail="allocation_amount must be greater than zero")

    conn = psycopg2.connect(database_url)
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SET LOCAL app.current_tenant_id = %s",
                    (payload.tenant_id,),
                )

                cur.execute(
                    """
                    SELECT total_deposit_amount, allocated_amount, version
                    FROM challans
                    WHERE challan_id = %s AND tenant_id = %s
                    FOR UPDATE
                    """,
                    (payload.challan_id, payload.tenant_id),
                )
                challan_row = cur.fetchone()
                if not challan_row:
                    raise HTTPException(status_code=404, detail="Challan not found")

                total_deposit, allocated_amount, _version = challan_row
                available_balance = total_deposit - allocated_amount
                if alloc_amount > available_balance:
                    raise HTTPException(
                        status_code=409,
                        detail="Insufficient unallocated balance in challan",
                    )

                cur.execute(
                    """
                    SELECT total_tax_deducted, challan_id
                    FROM deductions
                    WHERE deduction_id = %s AND tenant_id = %s
                    FOR UPDATE
                    """,
                    (payload.deduction_id, payload.tenant_id),
                )
                deduction_row = cur.fetchone()
                if not deduction_row:
                    raise HTTPException(status_code=404, detail="Deduction not found")

                total_tax_deducted, existing_challan_id = deduction_row
                if existing_challan_id is not None:
                    raise HTTPException(
                        status_code=409,
                        detail="Deduction is already allocated to a challan",
                    )
                if alloc_amount > total_tax_deducted:
                    raise HTTPException(
                        status_code=400,
                        detail="Allocation amount exceeds total tax deducted",
                    )

                cur.execute(
                    """
                    UPDATE challans
                    SET allocated_amount = allocated_amount + %s,
                        version = version + 1,
                        updated_at = NOW()
                    WHERE challan_id = %s AND tenant_id = %s
                    """,
                    (alloc_amount, payload.challan_id, payload.tenant_id),
                )

                cur.execute(
                    """
                    UPDATE deductions
                    SET challan_id = %s,
                        challan_allocated_amount = %s,
                        updated_at = NOW()
                    WHERE deduction_id = %s AND tenant_id = %s
                    """,
                    (
                        payload.challan_id,
                        alloc_amount,
                        payload.deduction_id,
                        payload.tenant_id,
                    ),
                )

        return {
            "status": "allocated",
            "tenant_id": payload.tenant_id,
            "challan_id": payload.challan_id,
            "deduction_id": payload.deduction_id,
            "allocated_amount": float(alloc_amount),
        }
    except HTTPException:
        raise
    except psycopg2.Error as exc:
        conn.rollback()
        raise HTTPException(status_code=400, detail=f"Database error: {exc}")
    finally:
        conn.close()


@app.post("/challans", response_model=Challan, status_code=201)
def create_challan(payload: ChallanCreate):
    challan = Challan(id=len(challans_db) + 1, **payload.model_dump())
    challans_db.append(challan)
    return challan


@app.get("/challans/{challan_id}", response_model=Challan)
def get_challan(challan_id: int):
    for challan in challans_db:
        if challan.id == challan_id:
            return challan
    raise HTTPException(status_code=404, detail="Challan not found")
