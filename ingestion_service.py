import csv
import hashlib
import hmac
import io
import os
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional
from uuid import UUID

import openpyxl
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL", "")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

engine = create_engine(DATABASE_URL, pool_pre_ping=True) if DATABASE_URL else None
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine) if engine else None

router = APIRouter(prefix="/api/v1/ingestion", tags=["Bulk Ingestion"])

PAN_REGEX = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
VALID_SECTIONS = {
    "192", "194A", "194B", "194BB", "194C", "194D", "194DA", "194EE",
    "194F", "194G", "194H", "194I", "194IA", "194IB", "194IC", "194J",
    "194K", "194LA", "194LB", "194LBA", "194LBB", "194LBC", "194M",
    "194N", "194O", "194P", "194Q", "194R", "194S", "195", "206C",
}


def get_db():
    if SessionLocal is None:
        raise HTTPException(status_code=503, detail="Database is not configured.")
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _get_pan_secret() -> str:
    return os.getenv("PAN_ENCRYPTION_KEY") or DATABASE_URL or "default-dev-pan-key"


def _encrypt_pan(pan: str) -> bytes:
    aes_key = hashlib.sha256(_get_pan_secret().encode("utf-8")).digest()
    nonce = os.urandom(12)
    ciphertext = AESGCM(aes_key).encrypt(nonce, pan.encode("utf-8"), None)
    return nonce + ciphertext


def _hash_pan(pan: str) -> str:
    hmac_key = hashlib.sha256((_get_pan_secret() + "|pan-hmac").encode("utf-8")).digest()
    return hmac.new(hmac_key, pan.encode("utf-8"), hashlib.sha256).hexdigest()


def _parse_date(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _parse_decimal(value: Any, default: Optional[Decimal] = None) -> Optional[Decimal]:
    if value is None or str(value).strip() == "":
        return default
    try:
        return Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        return None


def _parse_file_rows(filename: str, file_bytes: bytes) -> List[Dict[str, Any]]:
    lower_name = (filename or "").lower()
    if lower_name.endswith(".csv"):
        decoded = file_bytes.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(decoded))
        return [
            {str(k).strip().lower(): v for k, v in row.items() if k is not None}
            for row in reader
        ]
    if lower_name.endswith(".xlsx"):
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
        ws = wb.active
        rows_iter = ws.iter_rows(values_only=True)
        headers = next(rows_iter, None)
        if not headers:
            return []
        norm_headers = [str(h).strip().lower() if h is not None else "" for h in headers]
        parsed: List[Dict[str, Any]] = []
        for row_vals in rows_iter:
            if all(v is None or str(v).strip() == "" for v in row_vals):
                continue
            row_dict = {
                norm_headers[i]: row_vals[i]
                for i in range(min(len(norm_headers), len(row_vals)))
                if norm_headers[i]
            }
            parsed.append(row_dict)
        return parsed
    raise HTTPException(status_code=400, detail="Unsupported file format. Upload .csv or .xlsx.")


@router.post("/upload")
async def ingest_bulk_deductions(
    file: UploadFile = File(...),
    tenant_id: UUID = Form(...),
    tan_id: UUID = Form(...),
    return_id: UUID = Form(...),
    db: Session = Depends(get_db),
):
    file_bytes = await file.read()
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    # Stage 1.1: Batch Hash & Idempotency Check
    batch_hash = hashlib.sha256(file_bytes).hexdigest()
    db.execute(text("SET LOCAL app.current_tenant_id = :tid"), {"tid": str(tenant_id)})

    ret_row = db.execute(
        text(
            """
            SELECT return_id, tan_id, status, last_ingestion_hash
            FROM tds_returns
            WHERE tenant_id = :tenant_id AND return_id = :return_id
            """
        ),
        {"tenant_id": str(tenant_id), "return_id": str(return_id)},
    ).mappings().first()

    if not ret_row:
        raise HTTPException(status_code=404, detail="TDS return not found.")
    if str(ret_row["tan_id"]) != str(tan_id):
        raise HTTPException(status_code=400, detail="tan_id does not match the specified return.")

    if ret_row["last_ingestion_hash"] == batch_hash:
        totals = db.execute(
            text(
                """
                SELECT
                    COUNT(*) AS total_rows,
                    COALESCE(SUM(amount_paid), 0) AS total_amount_paid,
                    COALESCE(SUM(total_tax_deducted), 0) AS total_tax_deducted
                FROM deductions
                WHERE tenant_id = :tenant_id AND return_id = :return_id
                """
            ),
            {"tenant_id": str(tenant_id), "return_id": str(return_id)},
        ).mappings().one()
        return {
            "status": "DUPLICATE_BATCH",
            "tenant_id": str(tenant_id),
            "tan_id": str(tan_id),
            "return_id": str(return_id),
            "batch_hash": batch_hash,
            "return_status": ret_row["status"],
            "total_rows": int(totals["total_rows"]),
            "total_amount_paid": float(totals["total_amount_paid"]),
            "total_tax_deducted": float(totals["total_tax_deducted"]),
            "validation_errors": [],
        }

    # Stage 1.2 & 2.1: Parse Rows, Compute Hashes/Keys, and Validate Structural/Section Rules
    raw_rows = _parse_file_rows(file.filename or "", file_bytes)
    validation_errors: List[Dict[str, Any]] = []
    deduped_rows: Dict[str, Dict[str, Any]] = {}

    for idx, row in enumerate(raw_rows, start=2):
        row_errors: List[str] = []

        deductee_name = str(row.get("deductee_name") or "").strip()
        if not deductee_name:
            row_errors.append("deductee_name is required.")

        pan = str(row.get("deductee_pan") or "").strip().upper()
        if not PAN_REGEX.match(pan):
            row_errors.append(f"Invalid PAN format: '{pan}'.")

        raw_code = str(row.get("deductee_code") or "").strip()
        if raw_code in ("1", "01"):
            deductee_code = "01"
        elif raw_code in ("2", "02"):
            deductee_code = "02"
        elif raw_code == "" and PAN_REGEX.match(pan):
            deductee_code = "01" if pan[3] == "C" else "02"
        else:
            deductee_code = ""
            row_errors.append(f"Invalid deductee_code: '{raw_code}'.")

        section_code = str(row.get("section_code") or "").strip().upper()
        if section_code not in VALID_SECTIONS:
            row_errors.append(f"Invalid section_code: '{section_code}'.")

        payment_date = _parse_date(row.get("payment_date"))
        if payment_date is None:
            row_errors.append("Invalid or missing payment_date.")

        raw_deduction_date = row.get("deduction_date")
        if raw_deduction_date is not None and str(raw_deduction_date).strip() != "":
            deduction_date = _parse_date(raw_deduction_date)
            if deduction_date is None:
                row_errors.append("Invalid deduction_date.")
        else:
            deduction_date = payment_date

        amount_paid = _parse_decimal(row.get("amount_paid"))
        if amount_paid is None or amount_paid <= Decimal("0"):
            row_errors.append("amount_paid must be greater than 0.")

        tds_deducted = _parse_decimal(row.get("tds_deducted"), Decimal("0.00"))
        if tds_deducted is None or tds_deducted < Decimal("0"):
            row_errors.append("tds_deducted must be non-negative.")

        surcharge_deducted = _parse_decimal(row.get("surcharge_deducted"), Decimal("0.00"))
        if surcharge_deducted is None or surcharge_deducted < Decimal("0"):
            row_errors.append("surcharge_deducted must be non-negative.")

        cess_deducted = _parse_decimal(row.get("cess_deducted"), Decimal("0.00"))
        if cess_deducted is None or cess_deducted < Decimal("0"):
            row_errors.append("cess_deducted must be non-negative.")

        if row_errors:
            validation_errors.append({"row": idx, "errors": row_errors})
            continue

        row_fingerprint = (
            f"{pan}|{section_code}|{payment_date.isoformat()}|"
            f"{amount_paid:.2f}|{tds_deducted:.2f}|{surcharge_deducted:.2f}|{cess_deducted:.2f}"
        )
        idempotency_key = hashlib.sha256(
            f"{tenant_id}|{return_id}|{row_fingerprint}".encode("utf-8")
        ).hexdigest()

        deduped_rows[idempotency_key] = {
            "tenant_id": str(tenant_id),
            "tan_id": str(tan_id),
            "return_id": str(return_id),
            "idempotency_key": idempotency_key,
            "deductee_name": deductee_name[:255],
            "deductee_pan_encrypted": _encrypt_pan(pan),
            "deductee_pan_hash": _hash_pan(pan),
            "deductee_code": deductee_code,
            "section_code": section_code,
            "payment_date": payment_date,
            "deduction_date": deduction_date,
            "amount_paid": amount_paid,
            "tds_deducted": tds_deducted,
            "surcharge_deducted": surcharge_deducted,
            "cess_deducted": cess_deducted,
        }

    # Stage 2.2: Deduplicate & Upsert into deductions (RLS + Lock Check)
    if deduped_rows:
        upsert_sql = text(
            """
            INSERT INTO deductions (
                tenant_id, tan_id, return_id, idempotency_key,
                deductee_name, deductee_pan_encrypted, deductee_pan_hash,
                deductee_code, section_code, payment_date, deduction_date,
                amount_paid, tds_deducted, surcharge_deducted, cess_deducted
            ) VALUES (
                :tenant_id, :tan_id, :return_id, :idempotency_key,
                :deductee_name, :deductee_pan_encrypted, :deductee_pan_hash,
                :deductee_code, :section_code, :payment_date, :deduction_date,
                :amount_paid, :tds_deducted, :surcharge_deducted, :cess_deducted
            )
            ON CONFLICT (tenant_id, return_id, idempotency_key) DO UPDATE SET
                deductee_name = EXCLUDED.deductee_name,
                deductee_pan_encrypted = EXCLUDED.deductee_pan_encrypted,
                deductee_pan_hash = EXCLUDED.deductee_pan_hash,
                deductee_code = EXCLUDED.deductee_code,
                section_code = EXCLUDED.section_code,
                payment_date = EXCLUDED.payment_date,
                deduction_date = EXCLUDED.deduction_date,
                amount_paid = EXCLUDED.amount_paid,
                tds_deducted = EXCLUDED.tds_deducted,
                surcharge_deducted = EXCLUDED.surcharge_deducted,
                cess_deducted = EXCLUDED.cess_deducted,
                updated_at = NOW()
            """
        )
        try:
            db.execute(upsert_sql, list(deduped_rows.values()))
        except SQLAlchemyError as exc:
            db.rollback()
            err_msg = str(exc)
            if "trg_lock_filed_deductions" in err_msg or "FILED" in err_msg or "REVISED" in err_msg:
                raise HTTPException(
                    status_code=409,
                    detail="Cannot modify deductions for a FILED or REVISED return.",
                )
            raise HTTPException(status_code=500, detail=f"Database error during upsert: {err_msg}")

    # Stage 2.3: Recompute Return Totals & Set Status = DRAFT / VALIDATED
    totals = db.execute(
        text(
            """
            SELECT
                COUNT(*) AS total_rows,
                COALESCE(SUM(amount_paid), 0) AS total_amount_paid,
                COALESCE(SUM(total_tax_deducted), 0) AS total_tax_deducted
            FROM deductions
            WHERE tenant_id = :tenant_id AND return_id = :return_id
            """
        ),
        {"tenant_id": str(tenant_id), "return_id": str(return_id)},
    ).mappings().one()

    new_status = "VALIDATED" if len(validation_errors) == 0 and len(deduped_rows) > 0 else "DRAFT"

    db.execute(
        text(
            """
            UPDATE tds_returns
            SET last_ingestion_hash = :batch_hash,
                status = :new_status,
                updated_at = NOW()
            WHERE tenant_id = :tenant_id AND return_id = :return_id
            """
        ),
        {
            "batch_hash": batch_hash,
            "new_status": new_status,
            "tenant_id": str(tenant_id),
            "return_id": str(return_id),
        },
    )
    db.commit()

    return {
        "status": "PROCESSED",
        "tenant_id": str(tenant_id),
        "tan_id": str(tan_id),
        "return_id": str(return_id),
        "batch_hash": batch_hash,
        "return_status": new_status,
        "rows_parsed": len(raw_rows),
        "rows_upserted": len(deduped_rows),
        "total_rows": int(totals["total_rows"]),
        "total_amount_paid": float(totals["total_amount_paid"]),
        "total_tax_deducted": float(totals["total_tax_deducted"]),
        "validation_errors": validation_errors,
    }
