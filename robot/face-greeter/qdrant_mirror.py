"""Best-effort mirror of Reachy face embeddings into Qdrant (for the SUSE AI
→ Vector Databases dashboard). Pure stdlib (urllib) + Qdrant REST so it adds
NO dependency to the robot's daemon venv (which only has cv2/onnxruntime/numpy).

Authoritative store stays known_faces.npz on the robot; this is a shadow copy
so the demo dashboard has live collection size + query metrics. Every call is
wrapped and returns quietly on any failure — it must NEVER break the local
recognition path (offline-safe).

Config (env):
  FACE_QDRANT_ENABLED   "1" to enable (default off → all calls are no-ops)
  QDRANT_URL            e.g. http://10.0.0.12:31089   (robot → NodePort)
  QDRANT_API_KEY        optional; sent as api-key header if set
  FACE_QDRANT_COLLECTION  default "face_embeddings"

Canonical source is dgx-spark/qdrant/qdrant_mirror.py in the cluster repo; keep
the two copies in sync.
"""
from __future__ import annotations
import json
import logging
import os
import time
import urllib.request
import urllib.error
import uuid

log = logging.getLogger("face.qdrant_mirror")

ENABLED = os.environ.get("FACE_QDRANT_ENABLED", "0") == "1"
QDRANT_URL = os.environ.get("QDRANT_URL", "http://localhost:6333").rstrip("/")
API_KEY = os.environ.get("QDRANT_API_KEY", "")
COLLECTION = os.environ.get("FACE_QDRANT_COLLECTION", "face_embeddings")
DIM = 128  # SFace embedding dimension
TIMEOUT_S = float(os.environ.get("FACE_QDRANT_TIMEOUT_S", "3"))

_ensured = False


def enabled() -> bool:
    return ENABLED


def _req(method: str, path: str, body: dict | None = None):
    url = f"{QDRANT_URL}{path}"
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if API_KEY:
        headers["api-key"] = API_KEY
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        raw = r.read()
    return json.loads(raw) if raw else {}


def ensure_collection() -> bool:
    """Create the collection if missing (idempotent). Returns True if usable."""
    global _ensured
    if not ENABLED:
        return False
    if _ensured:
        return True
    try:
        try:
            _req("GET", f"/collections/{COLLECTION}")
            _ensured = True
            return True
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
        _req("PUT", f"/collections/{COLLECTION}", {
            "vectors": {"size": DIM, "distance": "Cosine"},
        })
        _ensured = True
        log.info("qdrant: created collection %s", COLLECTION)
        return True
    except Exception as e:
        log.debug("qdrant ensure_collection failed: %s", e)
        return False


def upsert_many(name: str, embeddings) -> int:
    """Upsert one point per embedding. Returns count upserted (0 on any failure)."""
    if not ENABLED or not ensure_collection():
        return 0
    try:
        points = []
        now = int(time.time())
        for e in embeddings:
            vec = [float(x) for x in list(e)]
            points.append({
                "id": str(uuid.uuid4()),
                "vector": vec,
                "payload": {"name": name, "enrolled_at": now, "source": "reachy-face"},
            })
        if not points:
            return 0
        _req("PUT", f"/collections/{COLLECTION}/points?wait=true", {"points": points})
        log.info("qdrant: upserted %d point(s) for %s", len(points), name)
        return len(points)
    except Exception as e:
        log.debug("qdrant upsert_many failed: %s", e)
        return 0


def rename(old: str, new: str) -> bool:
    """Overwrite the ``name`` payload of every point named ``old`` to ``new``.

    Best-effort (dashboard-only). Uses Qdrant's set-payload-by-filter so it also
    serves as a merge (points named ``old`` join whatever ``new`` already has).
    """
    if not ENABLED or not ensure_collection():
        return False
    try:
        _req("POST", f"/collections/{COLLECTION}/points/payload?wait=true", {
            "payload": {"name": new},
            "filter": {"must": [{"key": "name", "match": {"value": old}}]},
        })
        log.info("qdrant: renamed points %s -> %s", old, new)
        return True
    except Exception as e:
        log.debug("qdrant rename failed: %s", e)
        return False


def search(embedding, limit: int = 1):
    """Shadow query for dashboard metrics. Returns (name, score) or None.

    The LOCAL match stays authoritative — this result is only logged/compared so
    the vector DB shows real query throughput/latency in SUSE AI.
    """
    if not ENABLED or not ensure_collection():
        return None
    try:
        vec = [float(x) for x in list(embedding)]
        res = _req("POST", f"/collections/{COLLECTION}/points/search", {
            "vector": vec, "limit": limit, "with_payload": True,
        })
        hits = res.get("result") or []
        if not hits:
            return None
        top = hits[0]
        return (top.get("payload", {}).get("name"), float(top.get("score", 0.0)))
    except Exception as e:
        log.debug("qdrant search failed: %s", e)
        return None
