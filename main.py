from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from catalog import CATALOG, find_service
from scraper import check_service_on_demand

app = FastAPI(title="GamsGo Reseller On-Demand API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
async def health():
    return {"status": "ok"}


@app.get("/api/catalog")
async def get_catalog():
    return {"categories": CATALOG}


@app.get("/api/check/{service_id}")
async def check_service(
    service_id: str,
    min_warranty: int = Query(default=30, ge=1, le=365),
):
    service = find_service(service_id)
    if not service:
        raise HTTPException(status_code=404, detail="Servicio no encontrado")
    return await check_service_on_demand(service, min_warranty_days=min_warranty)
