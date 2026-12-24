"""
Bansos API — Wrapper REST (GET) autour de https://bansos.gratis/v1

Endpoints principaux :
  GET /api/bansos?chat=...&model=...&uid=123
  GET /api/bansos?chat=...&model=...&image_url=URL&uid=123
  GET /api/models
  GET /api/bansos/history?uid=123
  DELETE /api/bansos?uid=123

Lancement :
  uvicorn main:app --host 0.0.0.0 --port 8000
"""

import os
import json
import time
import threading
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

import httpx
from fastapi import FastAPI, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def _load_dotenv(path: str = ".env") -> None:
    """Charge un fichier .env simple sans dépendance externe."""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            os.environ.setdefault(k, v)


_load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

BANSOS_API_KEY = os.getenv("BANSOS_API_KEY", "")
BANSOS_BASE_URL = os.getenv("BANSOS_BASE_URL", "https://bansos.gratis/v1").rstrip("/")
DEFAULT_MODEL = os.getenv("DEFAULT_MODEL", "deepseek-v4.1-flash-1214")
MAX_IMAGES = int(os.getenv("MAX_IMAGES", "6"))  # nombre max d'images par message
MAX_HISTORY_MESSAGES = int(os.getenv("MAX_HISTORY_MESSAGES", "20"))  # 10 allers-retours
UPSTREAM_TIMEOUT = float(os.getenv("UPSTREAM_TIMEOUT", "120"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "4"))

ALLOWED_MODELS = [
    "claude-fable-5.2",
    "claude-opus-5.5",
    "gpt-6.3-astra",
    "gpt-6.2-sol",
    "gemini-4-carbon",
    "gemini-4-neon",
    "qwen4-max",
    "kimi-k3.1-pro",
    "glm-5.4",
    "minimax-m4",
    "deepseek-v4.1-flash-1017",
    "deepseek-v4.1-flash-1214",
]

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _resolve_sessions_file() -> str:
    """Chemin de l'historique : SESSIONS_PATH > dossier local > /tmp (Vercel, FS read-only)."""
    override = os.getenv("SESSIONS_PATH")
    if override:
        return override
    candidate = os.path.join(BASE_DIR, "sessions.json")
    if os.access(BASE_DIR, os.W_OK):
        return candidate
    import tempfile

    return os.path.join(tempfile.gettempdir(), "bansos_sessions.json")


SESSIONS_FILE = _resolve_sessions_file()

# ---------------------------------------------------------------------------
# Stockage des conversations (par uid) — mémoire + fichier JSON
# ---------------------------------------------------------------------------

_sessions_lock = threading.Lock()
_sessions: Dict[str, List[Dict[str, Any]]] = {}


def _load_sessions() -> None:
    global _sessions
    if os.path.exists(SESSIONS_FILE):
        try:
            with open(SESSIONS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    _sessions = data
        except Exception:
            _sessions = {}


def _save_sessions() -> None:
    try:
        tmp = SESSIONS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_sessions, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SESSIONS_FILE)
    except Exception:
        pass


_load_sessions()


# ---------------------------------------------------------------------------
# Stockage externe optionnel — Vercel KV / Upstash Redis (API REST)
# ---------------------------------------------------------------------------
# Vercel KV et Upstash Redis exposent la même API REST. Si les variables
# d'environnement ci-dessous sont définies, l'historique des conversations
# est stocké dans Redis et survit aux redémarrages / cold starts serverless.
# Sinon : bascule automatique sur mémoire + fichier JSON local.

REDIS_REST_URL = (
    os.getenv("KV_REST_API_URL")            # Vercel KV
    or os.getenv("UPSTASH_REDIS_REST_URL")  # Upstash direct
    or ""
).rstrip("/")
REDIS_REST_TOKEN = (
    os.getenv("KV_REST_API_TOKEN")
    or os.getenv("UPSTASH_REDIS_REST_TOKEN")
    or ""
)
REDIS_KEY_PREFIX = os.getenv("REDIS_KEY_PREFIX", "bansos:session:")
SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_SECONDS", "604800"))  # 7 jours ; 0 = sans expiration
REDIS_TIMEOUT = float(os.getenv("REDIS_TIMEOUT", "5"))

_redis_warned = False


def _redis_available() -> bool:
    return bool(REDIS_REST_URL and REDIS_REST_TOKEN)


def storage_backend() -> str:
    return "redis (Vercel KV / Upstash)" if _redis_available() else "mémoire + fichier JSON"


def _redis_command(commands: List[List[Any]]) -> Optional[List[Any]]:
    """Exécute un pipeline de commandes via l'API REST Upstash / Vercel KV.

    Retourne la liste des résultats, ou None si Redis est indisponible
    (bascule silencieuse sur le stockage mémoire + fichier).
    """
    global _redis_warned
    try:
        resp = httpx.post(
            f"{REDIS_REST_URL}/pipeline",
            json=commands,
            headers={"Authorization": f"Bearer {REDIS_REST_TOKEN}"},
            timeout=REDIS_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        return [item.get("result") if isinstance(item, dict) else None for item in data]
    except Exception as exc:
        if not _redis_warned:
            print(
                f"[storage] Redis indisponible ({type(exc).__name__}: {exc}) — bascule sur mémoire + fichier",
                flush=True,
            )
            _redis_warned = True
        return None


def _redis_load(uid: str) -> Optional[List[Dict[str, Any]]]:
    """Charge l'historique depuis Redis. None = Redis indisponible, [] = session inconnue."""
    if not _redis_available():
        return None
    result = _redis_command([["GET", f"{REDIS_KEY_PREFIX}{uid}"]])
    if result is None:
        return None
    raw = result[0] if result else None
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _redis_save(uid: str, messages: List[Dict[str, Any]]) -> bool:
    if not _redis_available():
        return False
    cmd: List[Any] = ["SET", f"{REDIS_KEY_PREFIX}{uid}", json.dumps(messages, ensure_ascii=False)]
    if SESSION_TTL_SECONDS > 0:
        cmd += ["EX", str(SESSION_TTL_SECONDS)]
    result = _redis_command([cmd])
    return result is not None


def _redis_delete(uid: str) -> bool:
    if not _redis_available():
        return False
    return _redis_command([["DEL", f"{REDIS_KEY_PREFIX}{uid}"]]) is not None


def get_history(uid: str) -> List[Dict[str, Any]]:
    # Redis (Vercel KV / Upstash) = source de vérité si configuré
    redis_hist = _redis_load(uid)
    if redis_hist is not None:
        with _sessions_lock:
            _sessions[uid] = list(redis_hist)  # synchronise le cache mémoire
        return list(redis_hist)
    with _sessions_lock:
        return list(_sessions.get(uid, []))


def append_history(uid: str, user_msg: Dict[str, Any], assistant_msg: Dict[str, Any]) -> int:
    with _sessions_lock:
        hist = _sessions.setdefault(uid, [])
        hist.append(user_msg)
        hist.append(assistant_msg)
        # Garder uniquement les derniers messages (fenêtre glissante)
        if len(hist) > MAX_HISTORY_MESSAGES:
            hist = hist[-MAX_HISTORY_MESSAGES:]
            _sessions[uid] = hist
        snapshot = list(hist)
        _save_sessions()
        turns = len(hist) // 2  # nombre de tours
    # Redis (Vercel KV / Upstash) — source de vérité partagée entre instances
    _redis_save(uid, snapshot)
    return turns


def clear_history(uid: str) -> bool:
    with _sessions_lock:
        existed = uid in _sessions
        _sessions.pop(uid, None)
        _save_sessions()
    _redis_delete(uid)
    return existed


# ---------------------------------------------------------------------------
# Appel vers l'API Bansos (avec retry sur 503/429)
# ---------------------------------------------------------------------------

async def call_bansos(model: str, messages: List[Dict[str, Any]],
                      temperature: float = 0.7,
                      max_tokens: Optional[int] = None) -> Dict[str, Any]:
    if not BANSOS_API_KEY:
        raise HTTPException(
            status_code=500,
            detail="BANSOS_API_KEY non configurée. Ajoutez-la dans .env (local) "
                   "ou dans les variables d'environnement (Vercel → Settings → Environment Variables).",
        )
    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens

    headers = {
        "Authorization": f"Bearer {BANSOS_API_KEY}",
        "Content-Type": "application/json",
    }
    url = f"{BANSOS_BASE_URL}/chat/completions"

    last_error: Optional[str] = None
    backoff = 2.0

    async with httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT) as client:
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                resp = await client.post(url, headers=headers, json=payload)
                if resp.status_code == 200:
                    return resp.json()
                # Erreurs transitoires : file pleine / rate limit -> retry
                if resp.status_code in (429, 500, 502, 503, 504):
                    try:
                        detail = resp.json()
                    except Exception:
                        detail = resp.text[:500]
                    last_error = f"HTTP {resp.status_code}: {detail}"
                    if attempt < MAX_RETRIES:
                        await _sleep(backoff)
                        backoff *= 2
                        continue
                    raise HTTPException(status_code=502, detail=f"Bansos occupé après {MAX_RETRIES} tentatives. {last_error}")
                # Erreur non transitoire (400, 401, 404...)
                try:
                    detail = resp.json()
                except Exception:
                    detail = resp.text[:500]
                raise HTTPException(status_code=resp.status_code,
                                    detail=f"Erreur Bansos: {detail}")
            except HTTPException:
                raise
            except httpx.TimeoutException:
                last_error = "Timeout vers Bansos (réponse trop lente)"
                if attempt < MAX_RETRIES:
                    await _sleep(backoff)
                    backoff *= 2
                    continue
                raise HTTPException(status_code=504, detail=last_error)
            except Exception as e:  # réseau, etc.
                last_error = str(e)
                if attempt < MAX_RETRIES:
                    await _sleep(backoff)
                    backoff *= 2
                    continue
                raise HTTPException(status_code=502, detail=f"Erreur réseau Bansos: {last_error}")

    raise HTTPException(status_code=502, detail=f"Échec Bansos: {last_error}")


async def _sleep(seconds: float) -> None:
    import asyncio
    await asyncio.sleep(seconds)


# ---------------------------------------------------------------------------
# FastAPI
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Bansos API Wrapper",
    description="API REST (GET) pour Bansos — prompt seul ou prompt + image, conversation continue par uid.",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
def root():
    return {
        "name": "Bansos API Wrapper",
        "version": "1.0.0",
        "base_url": BANSOS_BASE_URL,
        "default_model": DEFAULT_MODEL,
        "models_count": len(ALLOWED_MODELS),
        "storage": storage_backend(),
        "endpoints": {
            "prompt_seul": "GET /api/bansos?chat=Bonjour&model=gpt-6.2-sol&uid=123",
            "prompt_image": "GET /api/bansos?chat=Décrivez cette photo&model=gpt-6.2-sol&image_url=URL_IMAGE&uid=123",
            "liste_modeles": "GET /api/models",
            "historique": "GET /api/bansos/history?uid=123",
            "effacer": "DELETE /api/bansos?uid=123",
            "sante": "GET /api/health",
            "docs": "GET /docs",
        },
    }


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "time": datetime.now(timezone.utc).isoformat(),
        "storage": storage_backend(),
    }


@app.get("/api/models")
async def list_models(live: bool = Query(False, description="Interroger Bansos en direct")):
    if live:
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                r = await client.get(
                    f"{BANSOS_BASE_URL}/models",
                    headers={"Authorization": f"Bearer {BANSOS_API_KEY}"},
                )
                if r.status_code == 200:
                    data = r.json()
                    live_ids = [m["id"] for m in data.get("data", [])]
                    return {
                        "source": "live",
                        "count": len(live_ids),
                        "models": live_ids,
                        "default_model": DEFAULT_MODEL,
                    }
        except Exception:
            pass
    return {
        "source": "static (vérifié le 24/12/2026)",
        "count": len(ALLOWED_MODELS),
        "models": ALLOWED_MODELS,
        "default_model": DEFAULT_MODEL,
    }


@app.get("/api/bansos")
async def bansos_get(
    chat: str = Query(..., description="Votre prompt / message", min_length=1),
    model: str = Query(DEFAULT_MODEL, description="Modèle à utiliser"),
    uid: str = Query("default", description="Identifiant de conversation (continuité)"),
    image_url: Optional[List[str]] = Query(None, description="URL(s) d'image (optionnel — répétable pour plusieurs images : &image_url=A&image_url=B)"),
    temperature: float = Query(0.7, ge=0.0, le=2.0),
    max_tokens: Optional[int] = Query(None, ge=1, le=8192),
):
    """
    Route principale (GET).

    Exemples :
      /api/bansos?chat=Bonjour comment ça va ?&model=gpt-6.2-sol&uid=123
      /api/bansos?chat=Décrivez cette photo&model=gpt-6.2-sol&image_url=https://...&uid=123
      /api/bansos?chat=Compare ces deux pages d'exercices&model=gpt-6.2-sol&image_url=https://.../page1.jpg&image_url=https://.../page2.jpg&uid=123
    """
    if model not in ALLOWED_MODELS:
        raise HTTPException(
            status_code=400,
            detail=f"Modèle invalide '{model}'. Modèles valides : {', '.join(ALLOWED_MODELS)}",
        )
    if not chat or not chat.strip():
        raise HTTPException(status_code=400, detail="Paramètre 'chat' vide.")

    uid = (uid or "default").strip()[:100] or "default"

    history = get_history(uid)

    # Construire le message utilisateur (texte seul ou texte + N images).
    # URLs http(s) et data:URL (base64) acceptées — format vision OpenAI.
    imgs = [u.strip() for u in (image_url or []) if u and u.strip()][:MAX_IMAGES]
    if imgs:
        user_content: Any = [{"type": "text", "text": chat}]
        for u in imgs:
            user_content.append({"type": "image_url", "image_url": {"url": u}})
    else:
        user_content = chat

    user_msg = {"role": "user", "content": user_content}
    messages = history + [user_msg]

    result = await call_bansos(model, messages, temperature=temperature, max_tokens=max_tokens)

    try:
        reply = result["choices"][0]["message"]["content"]
    except Exception:
        raise HTTPException(status_code=502, detail=f"Réponse inattendue de Bansos: {str(result)[:500]}")

    assistant_msg = {"role": "assistant", "content": reply}
    turns = append_history(uid, user_msg, assistant_msg)

    return {
        "success": True,
        "uid": uid,
        "model": model,
        "reply": reply,
        "usage": result.get("usage"),
        "history_turns": turns,
        "has_image": bool(imgs),
        "images_count": len(imgs),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/bansos/history")
def bansos_history(uid: str = Query("default")):
    hist = get_history(uid)
    # Version lisible pour l'utilisateur
    readable = []
    for m in hist:
        content = m.get("content")
        if isinstance(content, list):
            parts = []
            for p in content:
                if p.get("type") == "text":
                    parts.append(p.get("text", ""))
                elif p.get("type") == "image_url":
                    parts.append(f"[image: {p.get('image_url', {}).get('url', '')}]")
            content = " ".join(parts)
        readable.append({"role": m.get("role"), "content": content})
    return {"uid": uid, "turns": len(readable) // 2, "messages": readable}


@app.delete("/api/bansos")
def bansos_delete(uid: str = Query("default")):
    existed = clear_history(uid)
    return {"success": True, "uid": uid, "cleared": existed}


# --- Bonus : même chose en POST (utile pour les prompts très longs) ---

class BansosPostBody(BaseModel):
    chat: str
    model: str = DEFAULT_MODEL
    uid: str = "default"
    image_url: Optional[str] = None        # compat : une seule image
    images: Optional[List[str]] = None     # multi-images (http(s) ou data:URL)
    temperature: float = 0.7
    max_tokens: Optional[int] = None


@app.post("/api/bansos")
async def bansos_post(body: BansosPostBody):
    # Fusion sans doublon : image_url (compat) + images (multi).
    imgs = [u for u in (body.images or []) if u and str(u).strip()]
    if body.image_url and body.image_url.strip() and body.image_url not in imgs:
        imgs.insert(0, body.image_url)
    return await bansos_get(
        chat=body.chat,
        model=body.model,
        uid=body.uid,
        image_url=imgs or None,
        temperature=body.temperature,
        max_tokens=body.max_tokens,
    )


@app.exception_handler(HTTPException)
async def http_exc_handler(request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"success": False, "error": exc.detail})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
