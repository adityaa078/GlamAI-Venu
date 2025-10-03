
# main.py
import os
import time
import urllib.parse
from typing import Dict, Any, Literal, Optional

from fastapi import FastAPI, File, UploadFile, HTTPException, Body, Request, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel
from dotenv import load_dotenv
import requests

# ---------------------------
# Config
# ---------------------------
load_dotenv()
GLAM_API_KEY = os.getenv("GLAM_API_KEY")
GLAM_BASE = "https://api.glam.ai/api/v1"
TIMEOUT = 60

app = FastAPI(
    title="Glam Virtual Try-on Tester",
    version="1.3.0",
    description="Upload model & garment → get final try-on image + download link + preview page",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------
# Models
# ---------------------------
class WaitParams(BaseModel):
    poll_seconds: int = 3
    max_wait_seconds: int = 90

# ---------------------------
# Helpers
# ---------------------------
def glam_headers(json: bool = False) -> Dict[str, str]:
    if not GLAM_API_KEY:
        raise HTTPException(500, "GLAM_API_KEY not configured. Set it in environment or .env")
    h = {"X-API-Key": GLAM_API_KEY, "accept": "application/json"}
    if json:
        h["content-type"] = "application/json"
    return h

def upload_to_glam(file: UploadFile) -> Dict[str, Any]:
    url = f"{GLAM_BASE}/upload"
    files = {"file": (file.filename, file.file, file.content_type or "application/octet-stream")}
    r = requests.post(url, files=files, headers=glam_headers(), timeout=TIMEOUT)
    if r.status_code >= 400:
        raise HTTPException(r.status_code, r.text)
    return r.json()

def start_tryon(mask_type: str, media_url: str, garment_url: str) -> Dict[str, Any]:
    url = f"{GLAM_BASE}/tryon"
    payload = {"mask_type": mask_type, "media_url": media_url, "garment_url": garment_url}
    r = requests.post(url, json=payload, headers=glam_headers(json=True), timeout=TIMEOUT)
    if r.status_code >= 400:
        raise HTTPException(r.status_code, r.text)
    return r.json()

def get_result(event_id: str) -> Dict[str, Any]:
    url = f"{GLAM_BASE}/result/{event_id}"
    r = requests.get(url, headers=glam_headers(), timeout=TIMEOUT)
    if r.status_code >= 400:
        raise HTTPException(r.status_code, r.text)
    return r.json()

def pick_upload_url(obj: Dict[str, Any]) -> Optional[str]:
    """Pick a usable URL from /upload response across shapes."""
    for k in ("media_url", "garment_url", "url", "file_url"):
        v = obj.get(k)
        if isinstance(v, str) and v.startswith("http"):
            return v
    data = obj.get("data")
    if isinstance(data, dict):
        for k in ("media_url", "garment_url", "url", "file_url"):
            v = data.get(k)
            if isinstance(v, str) and v.startswith("http"):
                return v
    return None

def extract_result_image_url(obj: Dict[str, Any]) -> Optional[str]:
    """Find final image URL from /result response (supports media_urls)."""
    media_urls = obj.get("media_urls")
    if isinstance(media_urls, list) and media_urls and isinstance(media_urls[0], str):
        return media_urls[0]

    for k in ("result_url", "image_url", "url", "file_url"):
        v = obj.get(k)
        if isinstance(v, str) and v.startswith("http"):
            return v

    data = obj.get("data")
    if isinstance(data, dict):
        mus = data.get("media_urls")
        if isinstance(mus, list) and mus and isinstance(mus[0], str):
            return mus[0]
        for k in ("result_url", "image_url", "url", "file_url"):
            v = data.get(k)
            if isinstance(v, str) and v.startswith("http"):
                return v

    results = obj.get("results")
    if isinstance(results, list) and results and isinstance(results[0], dict):
        r0 = results[0]
        mus = r0.get("media_urls")
        if isinstance(mus, list) and mus and isinstance(mus[0], str):
            return mus[0]
        for k in ("result_url", "image_url", "url", "file_url"):
            v = r0.get(k)
            if isinstance(v, str) and v.startswith("http"):
                return v

    return None

# ---------------------------
# Single-shot endpoint
# ---------------------------
@app.post(
    "/tryon",
    summary="Upload two files, run try-on, and return final image URL + download link + preview page",
)
def tryon_single(
    request: Request,
    model_image: UploadFile = File(..., description="PNG/JPG of the person/model"),
    garment_image: UploadFile = File(..., description="PNG/JPG of the garment"),
    mask_type: Literal["overall", "top", "bottom", "upper_body", "lower_body"] = Body("overall"),
    wait: WaitParams = Body(WaitParams()),
):
    # 1) Upload
    m = upload_to_glam(model_image)
    g = upload_to_glam(garment_image)

    media_url = pick_upload_url(m)
    garment_url = pick_upload_url(g)
    if not media_url or not garment_url:
        raise HTTPException(502, f"Upload response missing URLs. model_json={m}, garment_json={g}")

    # 2) Start try-on
    start = start_tryon(mask_type, media_url, garment_url)
    event_id = start.get("event_id")
    if not event_id:
        raise HTTPException(502, f"No event_id in try-on start response: {start}")

    # 3) Poll
    deadline = time.time() + max(5, wait.max_wait_seconds)
    last = start
    while time.time() < deadline:
        time.sleep(max(1, wait.poll_seconds))
        last = get_result(event_id)
        status = (last.get("status") or last.get("state") or "").lower()
        if status in {"completed", "complete", "finished", "succeeded", "success", "done", "ready"}:
            break
        if status in {"failed", "error"}:
            raise HTTPException(502, f"Try-on failed: {last}")

    # 4) Extract final URL
    result_image_url = extract_result_image_url(last)
    if not result_image_url:
        raise HTTPException(502, f"Could not locate final image URL in response: {last}")

    # 5) Build helper links
    dl_url = str(request.url_for("download").include_query_params(url=result_image_url))
    page_url = str(request.url_for("result_page").include_query_params(url=result_image_url))

    return {
        "status": "completed",
        "event_id": event_id,
        "result_image_url": result_image_url,
        "download_url": dl_url,
        "result_page": page_url,
    }

# ---------------------------
# Download proxy
# ---------------------------
@app.get("/download", name="download", summary="Download the final image via this API")
def download(url: str = Query(..., description="Direct image URL from Glam")):
    try:
        r = requests.get(url, stream=True, timeout=TIMEOUT)
        r.raise_for_status()
    except Exception as e:
        raise HTTPException(502, f"Failed to fetch image: {e}")

    filename = os.path.basename(urllib.parse.urlparse(url).path) or "result.jpg"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return StreamingResponse(r.iter_content(chunk_size=8192),
                             media_type=r.headers.get("content-type", "image/jpeg"),
                             headers=headers)

# ---------------------------
# Result page
# ---------------------------
@app.get("/tryon/result-page", name="result_page", response_class=HTMLResponse, include_in_schema=True,
         summary="Simple HTML page showing the image and a Download button")
def result_page(url: str = Query(..., description="Direct image URL from Glam")):
    safe_url = urllib.parse.quote_plus(url)
    html = f"""
    <!doctype html>
    <html>
      <head>
        <meta charset="utf-8" />
        <title>Try-on Result</title>
        <style>
          body {{ font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; padding: 24px; }}
          img {{ max-width: 100%; height: auto; border-radius: 12px; box-shadow: 0 6px 24px rgba(0,0,0,.15); }}
          .actions {{ margin-top: 16px; }}
          a.button {{ display: inline-block; padding: 10px 16px; border-radius: 10px; text-decoration: none; background: #111827; color: #fff; }}
        </style>
      </head>
      <body>
        <h2>Final Output</h2>
        <img src="{url}" alt="Try-on result"/>
        <div class="actions">
          <a class="button" href="/download?url={safe_url}">Download</a>
        </div>
      </body>
    </html>
    """
    return HTMLResponse(content=html)

@app.get("/", include_in_schema=False)
def root():
    return {"ok": True, "message": "Open /docs for Swagger UI. Use POST /tryon."}
