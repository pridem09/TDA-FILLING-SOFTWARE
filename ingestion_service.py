import hashlib
import json
import uuid
from datetime import date
from decimal import Decimal
from typing import List

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field, field_validator
import redis.asyncio as redis

redis_client = redis.from_url("redis://localhost:6379/0", decode_responses=True)
router = APIRouter(prefix="/api/v1/ingestion", tags=["Bulk Ingestion"])

IDEMPOTENCY_TTL_SECONDS = 86400  # 24 hours


class DeducteeRecordSchema(BaseModel):
    pan: str = Field(..., min_length=10, max_length=10, description="10-character alphanumeric PAN")
    deductee_name: str = Field(..., min_length=2, max_length=150)
    section_code: str = Field(..., pattern=r"^(192|194A|194C|194H|194I|194J|194Q)$")
    payment_date: date
    amount_paid: Decimal = Field(..., gt=0, max_digits=14, decimal_places=2)
    tds_deducted: Decimal = Field(..., ge=0, max_digits=14, decimal_places=2)
    challan_id: int = Field(..., gt=0)

    @field_validator("pan")
    @classmethod
    def validate_pan_format(cls, value: str) -> str:
        pan = value.strip().upper()
        if not (pan[:5].isalpha() and pan[5:9].isdigit() and pan[9].isalpha()):
            raise ValueError(f"Invalid PAN format: {value}")
        return pan

    @field_validator("tds_deducted")
    @classmethod
    def validate_tds_not_exceeding_amount(cls, tds: Decimal, info) -> Decimal:
        amount_paid = info.data.get("amount_paid")
        if amount_paid is not None and tds > amount_paid:
            raise ValueError("TDS deducted cannot exceed total amount paid")
        return tds


class BulkIngestionRequest(BaseModel):
    deductor_id: int = Field(..., gt=0)
    financial_year: str = Field(..., pattern=r"^\d{4}-\d{2}$", examples=["2026-27"])
    quarter: str = Field(..., pattern=r"^Q[1-4]$")
    records: List[DeducteeRecordSchema] = Field(..., min_length=1, max_length=10000)


class IngestionResponse(BaseModel):
    batch_id: str
    status: str
    record_count: int
    message: str


class BulkIngestionService:
    def __init__(self, cache: redis.Redis):
        self.cache = cache

    def _compute_payload_fingerprint(self, payload: BulkIngestionRequest) -> str:
        canonical_json = json.dumps(payload.model_dump(mode="json"), sort_keys=True)
        return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

    async def process_bulk_batch(
        self,
        payload: BulkIngestionRequest,
        idempotency_key: str,
    ) -> IngestionResponse:
        fingerprint = self._compute_payload_fingerprint(payload)
        redis_key = f"idempotency:tds_ingest:{payload.deductor_id}:{idempotency_key}"

        existing_record = await self.cache.get(redis_key)
        if existing_record:
            cached_data = json.loads(existing_record)
            if cached_data["fingerprint"] != fingerprint:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency-Key reused with a different request payload.",
                )
            return IngestionResponse(
                batch_id=cached_data["batch_id"],
                status="DUPLICATE_IGNORED",
                record_count=len(payload.records),
                message="Batch already accepted and queued.",
            )

        batch_id = str(uuid.uuid4())
        await self._stage_records_in_db(batch_id, payload)

        lock_value = json.dumps({"batch_id": batch_id, "fingerprint": fingerprint})
        was_set = await self.cache.set(redis_key, lock_value, ex=IDEMPOTENCY_TTL_SECONDS, nx=True)

        if not was_set:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Concurrent duplicate request detected.",
            )

        return IngestionResponse(
            batch_id=batch_id,
            status="ACCEPTED",
            record_count=len(payload.records),
            message="Bulk ingestion validated and staged successfully.",
        )

    async def _stage_records_in_db(self, batch_id: str, payload: BulkIngestionRequest) -> None:
        pass


def get_ingestion_service() -> BulkIngestionService:
    return BulkIngestionService(cache=redis_client)


@router.post("/bulk", response_model=IngestionResponse, status_code=status.HTTP_202_ACCEPTED)
async def ingest_bulk_deductees(
    payload: BulkIngestionRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=16, max_length=128),
    service: BulkIngestionService = Depends(get_ingestion_service),
):
    return await service.process_bulk_batch(payload=payload, idempotency_key=idempotency_key)
