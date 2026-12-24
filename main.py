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
import asyncio
import threading
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

import httpx
from fastapi import FastAPI, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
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
# --- ROTATION MULTI-CLÉS ---------------------------------------------------
# BANSOS_API_KEYS = liste de clés séparées par des virgules (prioritaire sur
# BANSOS_API_KEY, conservée pour compatibilité). Chaque requête part avec la
# clé suivante (round-robin) ; en cas de clé saturée (429), invalide (401/403)
# ou sans quota (402), l'appel bascule automatiquement sur la clé suivante.
_raw_keys = os.getenv("BANSOS_API_KEYS", "") or BANSOS_API_KEY
_seen_keys: set = set()
API_KEYS: List[str] = []
for _k in _raw_keys.split(","):
    _k = _k.strip()
    if _k and _k not in _seen_keys:
        _seen_keys.add(_k)
        API_KEYS.append(_k)
KEY_COOLDOWN_SECONDS = int(os.getenv("KEY_COOLDOWN_SECONDS", "60"))  # pause d'une clé limitée (429)
KEY_QUOTA_COOLDOWN_SECONDS = int(os.getenv("KEY_QUOTA_COOLDOWN_SECONDS", "3600"))  # clé sans quota (402)
BANSOS_BASE_URL = os.getenv("BANSOS_BASE_URL", "https://bansos.gratis/v1").rstrip("/")

# --- MODE DÉCOUPE (chunked) -------------------------------------------------
# Les gros contenus (plusieurs pages d'exercices) rendent la réponse upstream
# très longue → risque de dépasser maxDuration de Vercel. Ce mode fait UNE
# requête upstream PAR IMAGE (en parallèle, concurrence limitée), puis
# recombine toutes les réponses partielles en une réponse finale.
CHUNK_CONCURRENCY = int(os.getenv("CHUNK_CONCURRENCY", "2"))       # appels upstream simultanés
CHUNK_UPSTREAM_TIMEOUT = float(os.getenv("CHUNK_UPSTREAM_TIMEOUT", "90"))  # timeout par partie
CHUNK_MAX_RETRIES = int(os.getenv("CHUNK_MAX_RETRIES", "2"))       # retries par partie
PART_MAX_TOKENS = int(os.getenv("PART_MAX_TOKENS", "2500"))        # longueur max d'une partie
MERGE_MAX_TOKENS = int(os.getenv("MERGE_MAX_TOKENS", "3000"))      # longueur max de la fusion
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
# Appel vers l'API Bansos — ROTATION MULTI-CLÉS (round-robin + failover)
# ---------------------------------------------------------------------------
# - Round-robin : chaque requête démarre avec la clé suivante → débit réparti
#   (N clés = ~N × 20 RPM au lieu de 20 RPM avec une seule clé).
# - Failover : clé saturée (429 → cooldown court), invalide (401/403 → retirée),
#   quota épuisé (402 → cooldown long) → l'appel continue avec la clé suivante.
# - Erreurs transitoires (503 file saturée, timeout) → retries sur la même clé,
#   puis clé suivante si la panne persiste.

_keys_state_lock = threading.Lock()
_rr_index = 0                          # pointeur round-robin
_key_cooldown: Dict[str, float] = {}   # clé → timestamp de fin de cooldown
_key_dead: Dict[str, str] = {}         # clé → raison (401/403)
_key_stats: Dict[str, Dict[str, Any]] = {}


def _mask_key(key: str) -> str:
    return f"{key[:8]}…{key[-4:]}" if len(key) > 14 else "clé"


def _record_key_event(key: str, event: str, detail: str = "") -> None:
    with _keys_state_lock:
        st = _key_stats.setdefault(key, {
            "requests": 0, "success": 0, "failures": 0,
            "last_used": None, "last_error": "",
        })
        st["requests"] += 1
        if event == "success":
            st["success"] += 1
            st["last_used"] = time.time()
            st["last_error"] = ""
        else:
            st["failures"] += 1
            st["last_error"] = f"{event}: {detail}" if detail else event


def _advance_rr(key: str) -> None:
    global _rr_index
    with _keys_state_lock:
        if key in API_KEYS:
            _rr_index = (API_KEYS.index(key) + 1) % len(API_KEYS)


def _set_cooldown(key: str, seconds: Optional[int] = None) -> None:
    with _keys_state_lock:
        _key_cooldown[key] = time.time() + (
            seconds if seconds is not None else KEY_COOLDOWN_SECONDS
        )


def _mark_dead(key: str, reason: str) -> None:
    with _keys_state_lock:
        _key_dead[key] = reason
        _key_cooldown.pop(key, None)


def _ordered_candidates() -> List[str]:
    """Clés utilisables ordonnées round-robin. Les clés en cooldown passent en
    DERNIER (elles restent tentées si aucune clé saine n'est disponible)."""
    now = time.time()
    with _keys_state_lock:
        ready: List[str] = []
        cooling: List[str] = []
        for i in range(len(API_KEYS)):
            k = API_KEYS[(_rr_index + i) % len(API_KEYS)]
            if k in _key_dead:
                continue
            (cooling if _key_cooldown.get(k, 0) > now else ready).append(k)
        return ready + cooling


def keys_status() -> Dict[str, Any]:
    """État de chaque clé (clés masquées) — exposé via GET /api/keys."""
    now = time.time()
    with _keys_state_lock:
        keys = []
        for k in API_KEYS:
            st = _key_stats.get(k, {})
            cd = _key_cooldown.get(k, 0)
            keys.append({
                "key": _mask_key(k),
                "status": "dead" if k in _key_dead
                          else ("cooldown" if cd > now else "active"),
                "reason": _key_dead.get(k) or "",
                "cooldown_seconds_left": max(0, int(cd - now)) if cd > now else 0,
                "requests": st.get("requests", 0),
                "success": st.get("success", 0),
                "failures": st.get("failures", 0),
                "last_error": st.get("last_error", ""),
            })
        return {
            "rotation": "round-robin + failover",
            "count": len(API_KEYS),
            "active": sum(1 for x in keys if x["status"] == "active"),
            "cooldown": sum(1 for x in keys if x["status"] == "cooldown"),
            "dead": sum(1 for x in keys if x["status"] == "dead"),
            "cooldown_seconds": KEY_COOLDOWN_SECONDS,
            "keys": keys,
        }


async def call_bansos(model: str, messages: List[Dict[str, Any]],
                      temperature: float = 0.7,
                      max_tokens: Optional[int] = None,
                      timeout: Optional[float] = None,
                      retries: Optional[int] = None) -> Dict[str, Any]:
    if not API_KEYS:
        raise HTTPException(
            status_code=500,
            detail="Aucune clé API configurée. Ajoutez BANSOS_API_KEYS (clés séparées par des "
                   "virgules) dans .env (local) ou dans les variables d'environnement (Vercel).",
        )
    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens

    url = f"{BANSOS_BASE_URL}/chat/completions"
    eff_timeout = float(timeout) if timeout else UPSTREAM_TIMEOUT
    eff_retries = int(retries) if retries else MAX_RETRIES
    last_error: Optional[str] = None
    only_rate_limited = True
    candidates: List[str] = []

    async with httpx.AsyncClient(timeout=eff_timeout) as client:
        for round_no in range(2):  # 2e passe uniquement si tout a été rate-limité
            candidates = _ordered_candidates()
            if not candidates:
                raise HTTPException(
                    status_code=502,
                    detail="Aucune clé API disponible (toutes rejetées : invalides). "
                           "Mettez à jour BANSOS_API_KEYS puis redéployez.",
                )
            for key in candidates:
                headers = {
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                }
                backoff = 2.0
                for attempt in range(1, eff_retries + 1):
                    try:
                        resp = await client.post(url, headers=headers, json=payload)
                        if resp.status_code == 200:
                            _record_key_event(key, "success")
                            _advance_rr(key)
                            return resp.json()
                        try:
                            detail = resp.json()
                        except Exception:
                            detail = resp.text[:500]
                        # Clé invalide/bannie → retirée définitivement, clé suivante
                        if resp.status_code in (401, 403):
                            _mark_dead(key, f"HTTP {resp.status_code}")
                            _record_key_event(key, "auth", f"HTTP {resp.status_code}")
                            last_error = f"HTTP {resp.status_code}: {str(detail)[:300]}"
                            only_rate_limited = False
                            break
                        # Quota épuisé → longue pause pour cette clé, clé suivante
                        if resp.status_code == 402:
                            _set_cooldown(key, KEY_QUOTA_COOLDOWN_SECONDS)
                            _record_key_event(key, "quota", "HTTP 402")
                            last_error = f"HTTP 402 (quota épuisé): {str(detail)[:300]}"
                            only_rate_limited = False
                            break
                        # Rate limit → cooldown court puis CLÉ SUIVANTE immédiatement
                        if resp.status_code == 429:
                            _set_cooldown(key)
                            _record_key_event(key, "rate_limit", "HTTP 429")
                            last_error = f"HTTP 429 (rate limit): {str(detail)[:300]}"
                            break
                        # Erreurs transitoires (file saturée, 5xx) → retry même clé
                        if resp.status_code in (500, 502, 503, 504):
                            _record_key_event(key, "transient", f"HTTP {resp.status_code}")
                            last_error = f"HTTP {resp.status_code}: {str(detail)[:300]}"
                            only_rate_limited = False
                            if attempt < eff_retries:
                                await _sleep(backoff)
                                backoff *= 2
                                continue
                            break  # clé suivante
                        # Erreur non transitoire (400, 404…) : la requête est en cause
                        raise HTTPException(status_code=resp.status_code,
                                            detail=f"Erreur Bansos: {detail}")
                    except HTTPException:
                        raise
                    except httpx.TimeoutException:
                        _record_key_event(key, "timeout", "timeout")
                        last_error = "Timeout vers Bansos (réponse trop lente)"
                        only_rate_limited = False
                        if attempt < eff_retries:
                            await _sleep(backoff)
                            backoff *= 2
                            continue
                        break  # clé suivante
                    except Exception as e:
                        _record_key_event(key, "network", str(e)[:120])
                        last_error = str(e)
                        only_rate_limited = False
                        if attempt < eff_retries:
                            await _sleep(backoff)
                            backoff *= 2
                            continue
                        break  # clé suivante
            if round_no == 0 and only_rate_limited and last_error:
                await _sleep(5)  # toutes les clés limitées : courte pause puis 2e passe
                continue
            break

    raise HTTPException(
        status_code=429 if only_rate_limited else 502,
        detail=(f"Bansos rate limit atteint sur {len(API_KEYS)} clé(s). Attendez quelques secondes."
                if only_rate_limited else
                f"Échec Bansos après rotation sur {len(candidates)} clé(s). {last_error}"),
    )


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
        "api_keys": len(API_KEYS),
        "endpoints": {
            "prompt_seul": "GET /api/bansos?chat=Bonjour&model=gpt-6.2-sol&uid=123",
            "prompt_image": "GET /api/bansos?chat=Décrivez cette photo&model=gpt-6.2-sol&image_url=URL_IMAGE&uid=123",
        "multi_images_decoupees": "POST /api/bansos/chunked {chat, model, uid, images:[URL1, URL2]} — une réponse par image puis recombinaison (flux NDJSON)",
            "liste_modeles": "GET /api/models",
            "historique": "GET /api/bansos/history?uid=123",
            "effacer": "DELETE /api/bansos?uid=123",
            "sante": "GET /api/health",
            "docs": "GET /docs",
        },
    }


@app.get("/api/health")
def health():
    ks = keys_status()
    return {
        "status": "ok",
        "time": datetime.now(timezone.utc).isoformat(),
        "storage": storage_backend(),
        "api_keys": {
            "count": ks["count"],
            "active": ks["active"],
            "cooldown": ks["cooldown"],
            "dead": ks["dead"],
            "rotation": ks["rotation"],
        },
    }


@app.get("/api/keys")
def api_keys():
    """État de la rotation des clés API (clés masquées : début…fin)."""
    return keys_status()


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


# --- Mode DÉCOUPE (chunked) : évite de dépasser maxDuration de Vercel -------
#
# Problème : avec plusieurs images volumineuses (ex. pages d'exercices), la
# réponse upstream peut durer plus longtemps que la limite Vercel → la fonction
# est tuée avant la fin.
#
# Solution : UNE requête upstream PAR IMAGE (envoyées EN PARALLÈLE avec une
# concurrence limitée — la rotation de clés absorbe les appels simultanés),
# puis une recombinaison finale en une seule réponse cohérente.
#
# Réponse : flux NDJSON (une ligne = un événement JSON) :
#   {"type":"meta","parts":N,"images_count":N}
#   {"type":"part","index":i,"total":N,"reply":"..."}          (dès qu'elle arrive)
#   {"type":"part_error","index":i,"error":"..."}              (une partie échoue)
#   {"type":"merged","reply":"réponse finale recombinée","usage":{...},"history_turns":T}
# Le client lit le flux ligne par ligne ; la ligne "merged" porte le résultat final.


def _ndjson(obj: Dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False) + "\n"


@app.post("/api/bansos/chunked")
async def bansos_chunked(body: BansosPostBody):
    if body.model not in ALLOWED_MODELS:
        raise HTTPException(
            status_code=400,
            detail=f"Modèle invalide '{body.model}'. Modèles valides : {', '.join(ALLOWED_MODELS)}",
        )
    if not body.chat or not body.chat.strip():
        raise HTTPException(status_code=400, detail="Paramètre 'chat' vide.")
    if not API_KEYS:
        raise HTTPException(
            status_code=500,
            detail="Aucune clé API configurée (BANSOS_API_KEYS).",
        )

    uid = (body.uid or "default").strip()[:100] or "default"
    imgs = [u for u in (body.images or []) if u and str(u).strip()]
    if body.image_url and body.image_url.strip() and body.image_url not in imgs:
        imgs.insert(0, body.image_url)
    imgs = imgs[:MAX_IMAGES]
    chat = body.chat.strip()

    async def event_stream():
        queue: asyncio.Queue = asyncio.Queue()

        # Découpe : une partie par image (≥2 images) ; sinon une seule partie.
        if len(imgs) >= 2:
            parts: List[Dict[str, Any]] = [
                {
                    "prompt": (
                        f"{chat}\n\n[IMPORTANT — Traite UNIQUEMENT l'image {i + 1}/{len(imgs)} "
                        "jointe à cette requête. Ne parle pas des autres images, une autre "
                        "requête s'en charge.]"
                    ),
                    "image": u,
                }
                for i, u in enumerate(imgs)
            ]
            strategy = "per-image"
        else:
            parts = [{"prompt": chat, "image": imgs[0] if imgs else None}]
            strategy = "single"
        n = len(parts)
        await queue.put({
            "type": "meta", "parts": n, "strategy": strategy,
            "images_count": len(imgs), "concurrency": max(1, CHUNK_CONCURRENCY),
        })

        sem = asyncio.Semaphore(max(1, CHUNK_CONCURRENCY))
        results: List[Optional[str]] = [None] * n
        usages: List[Optional[Dict[str, Any]]] = [None] * n

        async def worker(i: int) -> None:
            async with sem:
                p = parts[i]
                content: Any = [{"type": "text", "text": p["prompt"]}]
                if p["image"]:
                    content.append({"type": "image_url", "image_url": {"url": p["image"]}})
                try:
                    r = await call_bansos(
                        body.model,
                        [{"role": "user", "content": content}],
                        temperature=body.temperature,
                        max_tokens=body.max_tokens or PART_MAX_TOKENS,
                        timeout=CHUNK_UPSTREAM_TIMEOUT,
                        retries=CHUNK_MAX_RETRIES,
                    )
                    reply = r["choices"][0]["message"]["content"]
                    results[i] = reply
                    usages[i] = r.get("usage") or None
                    await queue.put({"type": "part", "index": i, "total": n, "reply": reply})
                except Exception as e:
                    detail = e.detail if isinstance(e, HTTPException) else str(e)
                    await queue.put({
                        "type": "part_error", "index": i, "total": n,
                        "error": str(detail)[:300],
                    })

        async def finisher() -> None:
            await asyncio.gather(*[asyncio.create_task(worker(i)) for i in range(n)])
            good = [r for r in results if r]
            merged: Optional[str] = None
            merge_used = False
            if len(good) == 1:
                merged = good[0]
            elif good:
                merge_prompt = (
                    "Fusionne les réponses partielles ci-dessous en UNE seule réponse finale, "
                    "cohérente et bien structurée (titres, listes), sans répétitions et sans "
                    "perdre aucune information. Donne directement la réponse finale, sans "
                    "commenter la fusion.\n\n"
                )
                for i, r in enumerate(results):
                    if r:
                        merge_prompt += f"--- Réponse partielle {i + 1} ---\n{r}\n\n"
                try:
                    rm = await call_bansos(
                        body.model,
                        [{"role": "user", "content": merge_prompt}],
                        temperature=0.3,
                        max_tokens=body.max_tokens or MERGE_MAX_TOKENS,
                        timeout=CHUNK_UPSTREAM_TIMEOUT,
                        retries=CHUNK_MAX_RETRIES,
                    )
                    merged = rm["choices"][0]["message"]["content"]
                    merge_used = True
                except Exception as e:
                    detail = e.detail if isinstance(e, HTTPException) else str(e)
                    merged = "\n\n———\n\n".join(
                        f"【Partie {i + 1}】\n{r}" for i, r in enumerate(results) if r
                    )
                    await queue.put({
                        "type": "merge_fallback",
                        "error": f"Fusion impossible ({str(detail)[:200]}) — parties concaténées.",
                    })
            if merged:
                # Historique : 1 message user (texte + toutes les images) +
                # 1 réponse finale → la conversation continue normalement via uid.
                user_content: Any = [{"type": "text", "text": chat}]
                for u in imgs:
                    user_content.append({"type": "image_url", "image_url": {"url": u}})
                turns = append_history(uid, {"role": "user", "content": user_content},
                                       {"role": "assistant", "content": merged})
                summed = {
                    "prompt_tokens": sum((u or {}).get("prompt_tokens", 0) for u in usages),
                    "completion_tokens": sum((u or {}).get("completion_tokens", 0) for u in usages),
                    "total_tokens": sum((u or {}).get("total_tokens", 0) for u in usages),
                }
                await queue.put({
                    "type": "merged", "reply": merged, "merge_used": merge_used,
                    "parts_ok": len(good), "parts_total": n,
                    "uid": uid, "history_turns": turns, "usage": summed,
                })
            else:
                await queue.put({"type": "fatal", "error": "Toutes les parties ont échoué."})
            await queue.put(None)

        asyncio.create_task(finisher())
        while True:
            item = await queue.get()
            if item is None:
                break
            yield _ndjson(item)

    return StreamingResponse(
        event_stream(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.exception_handler(HTTPException)
async def http_exc_handler(request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"success": False, "error": exc.detail})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
