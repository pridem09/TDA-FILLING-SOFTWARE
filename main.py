from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List, Optional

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
