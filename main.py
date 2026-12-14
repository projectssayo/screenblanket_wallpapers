"""ScreenBlanket wallpaper API.

DB: screenblanket  ->  collection: wallpaper
Each document stores the Cloudinary url, its public_id (needed to delete it
permanently) and the upload time, plus some handy extra details.
"""
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional
from urllib.parse import unquote, urlparse

import cloudinary
import cloudinary.uploader
from bson import ObjectId
from bson.errors import InvalidId
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pymongo import DESCENDING, MongoClient

BASE_DIR = Path(__file__).parent
CLOUD_FOLDER = "screenblanket/wallpaper"
MAX_BYTES = 10 * 1024 * 1024  # Cloudinary free plan image limit

# Hard-coded credentials
CLOUDINARY_CLOUD_NAME = "dbiifyr5m"
CLOUDINARY_API_KEY = "931832746959244"
CLOUDINARY_API_SECRET = "W4-z0i5yUemucfL_uBPTFoDgH00"
MONGO_URI = (
    "mongodb+srv://suyognegi_global:Oj5eGphIUUud9YvY"
    "@cluster0.hzyekeb.mongodb.net/?appName=Cluster0"
)

cloudinary.config(
    cloud_name=CLOUDINARY_CLOUD_NAME,
    api_key=CLOUDINARY_API_KEY,
    api_secret=CLOUDINARY_API_SECRET,
    secure=True,
)

mongo = MongoClient(MONGO_URI)
db = mongo["screenblanket"]
wallpaper = db["wallpaper"]
wallpaper.create_index([("uploaded_at", DESCENDING)])
wallpaper.create_index("public_id", unique=True)

app = FastAPI(title="ScreenBlanket Wallpapers")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


# ---------------------------------------------------------------- helpers
def serialize(doc: dict) -> dict:
    return {
        "id": str(doc["_id"]),
        "url": doc["url"],
        "public_id": doc["public_id"],
        "uploaded_at": doc["uploaded_at"].replace(tzinfo=timezone.utc).isoformat(),
        "original_filename": doc.get("original_filename"),
        "format": doc.get("format"),
        "width": doc.get("width"),
        "height": doc.get("height"),
        "bytes": doc.get("bytes"),
    }


def object_id(value: str) -> ObjectId:
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        raise HTTPException(status_code=400, detail="Invalid id")


def public_id_from_url(url: str) -> Optional[str]:
    """Fallback: work out the Cloudinary public_id from a delivery URL."""
    path = unquote(urlparse(url).path)
    m = re.search(r"/upload/(?:[^/]+/)*?(?:v\d+/)?(.+?)(?:\.[A-Za-z0-9]+)?$", path)
    return m.group(1) if m else None


def destroy_on_cloudinary(public_id: str) -> str:
    """Delete the file permanently from Cloudinary (and purge the CDN cache)."""
    res = cloudinary.uploader.destroy(public_id, resource_type="image", invalidate=True)
    return res.get("result", "error")


# -------------------------------------------------------------------- UI
@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
def home():
    return FileResponse(BASE_DIR / "static" / "index.html")

# ---------------------------------------------------------------- 1. upload
@app.post("/api/wallpapers")
def upload(files: List[UploadFile] = File(...)):
    saved, errors = [], []
    for f in files:
        name = f.filename or "image"
        if not (f.content_type or "").startswith("image/"):
            errors.append({"file": name, "error": "Not an image"})
            continue
        data = f.file.read()
        if len(data) > MAX_BYTES:
            errors.append({"file": name, "error": "Larger than 10 MB"})
            continue
        try:
            res = cloudinary.uploader.upload(
                data, folder=CLOUD_FOLDER, resource_type="image", unique_filename=True
            )
        except Exception as exc:  # network / Cloudinary error
            errors.append({"file": name, "error": f"Cloudinary upload failed: {exc}"})
            continue

        doc = {
            "url": res["secure_url"],
            "public_id": res["public_id"],
            "asset_id": res.get("asset_id"),
            "uploaded_at": datetime.now(timezone.utc),
            "original_filename": name,
            "format": res.get("format"),
            "width": res.get("width"),
            "height": res.get("height"),
            "bytes": res.get("bytes"),
        }
        try:
            doc["_id"] = wallpaper.insert_one(doc).inserted_id
        except Exception as exc:
            # DB write failed: remove the file so no junk is left on Cloudinary
            destroy_on_cloudinary(res["public_id"])
            errors.append({"file": name, "error": f"Database save failed: {exc}"})
            continue
        saved.append(serialize(doc))
    if not saved and errors:
        raise HTTPException(status_code=400, detail=errors)
    return {"uploaded": saved, "errors": errors}


# ------------------------------------------------------------------ 2. see
@app.get("/api/wallpapers")
def list_wallpapers(limit: int = Query(200, ge=1, le=1000), skip: int = Query(0, ge=0)):
    docs = wallpaper.find().sort("uploaded_at", DESCENDING).skip(skip).limit(limit)
    items = [serialize(d) for d in docs]
    return {"count": len(items), "total": wallpaper.count_documents({}), "items": items}


# The simple JSON endpoint: only image url + upload date
@app.get("/api/wallpapers/links")
def links():
    docs = wallpaper.find({}, {"url": 1, "uploaded_at": 1}).sort("uploaded_at", DESCENDING)
    return [
        {"url": d["url"], "uploaded_at": d["uploaded_at"].replace(tzinfo=timezone.utc).isoformat()}
        for d in docs
    ]


# --------------------------------------------------------------- 3. delete
@app.delete("/api/wallpapers/{wallpaper_id}")
def delete_by_id(wallpaper_id: str):
    doc = wallpaper.find_one({"_id": object_id(wallpaper_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Wallpaper not found")
    result = destroy_on_cloudinary(doc["public_id"])
    if result not in ("ok", "not found"):
        # keep the DB record so the delete can be retried
        raise HTTPException(status_code=502, detail=f"Cloudinary delete failed: {result}")
    wallpaper.delete_one({"_id": doc["_id"]})
    return {"deleted": True, "id": wallpaper_id, "cloudinary": result}


@app.delete("/api/wallpapers")
def delete_by_url(url: str = Query(..., description="Cloudinary image link")):
    doc = wallpaper.find_one({"url": url})
    public_id = doc["public_id"] if doc else public_id_from_url(url)
    if not public_id:
        raise HTTPException(status_code=400, detail="Could not read a Cloudinary id from that link")
    result = destroy_on_cloudinary(public_id)
    if result not in ("ok", "not found"):
        raise HTTPException(status_code=502, detail=f"Cloudinary delete failed: {result}")
    wallpaper.delete_many({"public_id": public_id})
    return {"deleted": result == "ok" or doc is not None, "public_id": public_id, "cloudinary": result}
