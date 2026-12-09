import logging
import os
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

load_dotenv()

logger = logging.getLogger(__name__)

DATABASE_URL = os.getenv("DATABASE_URL", "")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

engine = create_engine(DATABASE_URL, pool_pre_ping=True) if DATABASE_URL else None
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine) if engine else None

app = FastAPI(title="TDS Filing System API")

try:
    from ingestion_service import router as ingestion_router

    app.include_router(ingestion_router)
except ImportError:
    logger.warning("ingestion_service could not be imported; skipping router registration.")


class ChallanAllocateRequest(BaseModel):
    tenant_id: UUID
    challan_id: UUID
    deduction_id: UUID
    amount: Decimal = Field(..., gt=0, decimal_places=2)


class ChallanAllocateResponse(BaseModel):
    status: str
    challan_id: UUID
    deduction_id: UUID
    allocated_amount: Decimal
    remaining_challan_balance: Decimal


@app.on_event("startup")
def apply_database_schema() -> None:
    if engine is None:
        logger.warning("DATABASE_URL is not configured; skipping schema.sql initialization.")
        return

    schema_path = Path(__file__).resolve().parent / "schema.sql"
    if not schema_path.exists():
        logger.warning("schema.sql not found at %s; skipping schema initialization.", schema_path)
        return

    schema_sql = schema_path.read_text(encoding="utf-8")
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql(schema_sql)


@app.get("/")
def root():
    return {"status": "ok", "service": "TDS Filing System API"}


@app.get("/health")
def health_check():
    if engine is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="DATABASE_URL is not configured",
        )
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database health check failed: {exc}",
        ) from exc
    return {"status": "healthy", "database": "connected"}


@app.post("/challans/allocate", response_model=ChallanAllocateResponse)
def allocate_challan(payload: ChallanAllocateRequest):
    if SessionLocal is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database is not configured",
        )

    db = SessionLocal()
    try:
        with db.begin():
            db.execute(
                text("SET LOCAL app.current_tenant_id = :tid"),
                {"tid": str(payload.tenant_id)},
            )

            challan = db.execute(
                text(
                    "SELECT challan_id, total_deposit_amount, allocated_amount "
                    "FROM challans WHERE challan_id = :cid FOR UPDATE"
                ),
                {"cid": str(payload.challan_id)},
            ).mappings().first()

            if challan is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Challan not found",
                )

            total_deposit = Decimal(str(challan["total_deposit_amount"]))
            current_allocated = Decimal(str(challan["allocated_amount"]))
            available_balance = total_deposit - current_allocated

            if payload.amount > available_balance:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Insufficient challan balance: requested {payload.amount}, "
                        f"available {available_balance}"
                    ),
                )

            deduction = db.execute(
                text(
                    "UPDATE deductions "
                    "SET challan_id = :cid, challan_allocated_amount = :amt, updated_at = NOW() "
                    "WHERE deduction_id = :did "
                    "RETURNING deduction_id"
                ),
                {
                    "cid": str(payload.challan_id),
                    "amt": payload.amount,
                    "did": str(payload.deduction_id),
                },
            ).mappings().first()

            if deduction is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Deduction not found",
                )

            new_allocated = current_allocated + payload.amount
            db.execute(
                text(
                    "UPDATE challans "
                    "SET allocated_amount = :new_alloc, version = version + 1, updated_at = NOW() "
                    "WHERE challan_id = :cid"
                ),
                {
                    "new_alloc": new_allocated,
                    "cid": str(payload.challan_id),
                },
            )

        return ChallanAllocateResponse(
            status="allocated",
            challan_id=payload.challan_id,
            deduction_id=payload.deduction_id,
            allocated_amount=payload.amount,
            remaining_challan_balance=available_balance - payload.amount,
        )
    except HTTPException:
        raise
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Integrity error during challan allocation: {exc.orig}",
        ) from exc
    finally:
        db.close()
