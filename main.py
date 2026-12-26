"""
Bansos API — Wrapper REST (GET) autour de FreeModel (https://freemodel.in/v1)

Remplace l'ancien upstream Bansos/Malibu : tous les appels partent maintenant
chez FreeModel, avec rotation multi-clés FREEMODEL_API_KEYS.
Les routes publiques restent /api/bansos* pour compatibilité avec les clients.

Endpoints principaux :
  GET /api/bansos?chat=...&model=...&uid=123
  GET /api/bansos?chat=...&model=...&image_url=URL&uid=123
  GET /api/models                  (tous les modèles chat FreeModel)
  GET /api/models/images           (modèles qui répondent aux images = vision)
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
FREEMODEL_API_KEY = os.getenv("FREEMODEL_API_KEY", "")
# --- DEUX FOURNISSEURS, DEUX JEUX DE CLÉS -----------------------------------
# Bansos (existant, inchangé) : BANSOS_API_KEYS / BANSOS_API_KEY
# FreeModel (ajouté)          : FREEMODEL_API_KEYS / FREEMODEL_API_KEY
# Les deux variables peuvent coexister dans l'environnement (ex. Vercel) :
# chaque requête choisit son fournisseur via le paramètre `provider`
# ("bansos" par défaut — comportement historique —, ou "freemodel").
# La rotation (round-robin + failover) est propre à CHAQUE fournisseur :
# les clés Bansos ne sont jamais envoyées à FreeModel, et inversement.
def _parse_api_keys(primary: str, single: str) -> List[str]:
    out: List[str] = []
    seen: set = set()
    for k in (primary or single or "").split(","):
        k = k.strip()
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out


BANSOS_KEYS = _parse_api_keys(os.getenv("BANSOS_API_KEYS", ""), BANSOS_API_KEY)
FREEMODEL_KEYS = _parse_api_keys(os.getenv("FREEMODEL_API_KEYS", ""), FREEMODEL_API_KEY)
API_KEYS = BANSOS_KEYS  # alias de compatibilité : jeu Bansos (défaut historique)
KEY_COOLDOWN_SECONDS = int(os.getenv("KEY_COOLDOWN_SECONDS", "60"))  # pause d'une clé limitée (429)
KEY_QUOTA_COOLDOWN_SECONDS = int(os.getenv("KEY_QUOTA_COOLDOWN_SECONDS", "3600"))  # clé sans quota (402)
BANSOS_BASE_URL = os.getenv("BANSOS_BASE_URL", "https://bansos.gratis/v1").rstrip("/")
FREEMODEL_BASE_URL = os.getenv("FREEMODEL_BASE_URL", "https://freemodel.in/v1").rstrip("/")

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
# Modèle par défaut Bansos (historique, inchangé) et défaut FreeModel
# (plan gratuit, vision, rapide — vérifié en réel).
DEFAULT_MODEL = os.getenv("DEFAULT_MODEL", "deepseek-v4.1-flash-1214")
DEFAULT_FREEMODEL_MODEL = os.getenv("DEFAULT_FREEMODEL_MODEL", "deepseek-v4.1-flash-1017")
MAX_IMAGES = int(os.getenv("MAX_IMAGES", "6"))  # nombre max d'images par message
MAX_HISTORY_MESSAGES = int(os.getenv("MAX_HISTORY_MESSAGES", "20"))  # 10 allers-retours
UPSTREAM_TIMEOUT = float(os.getenv("UPSTREAM_TIMEOUT", "120"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "4"))

# Modèles Bansos (liste historique du wrapper — inchangée).
BANSOS_ALLOWED_MODELS = [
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

# Catalogue FreeModel (statique, vérifié le 26/12/2026 — voir models_catalog.py) :
# - FREEMODEL_ALLOWED_MODELS : les 31 modèles chat acceptés par la validation locale.
#   Les modèles payants passent la validation puis FreeModel répond
#   403 upgrade_required si la clé est sur le plan gratuit.
# - FREEMODEL_VISION_MODELS : les 19 modèles qui ACCEPTENT des images en entrée
#   (dont 5 du plan gratuit) — exposés via GET /api/models/images.
# - FREE_PLAN_MODELS : les 6 modèles inclus dans le plan gratuit FreeModel.
import sys as _sys  # noqa: E402
_sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from models_catalog import (  # noqa: E402
    ALLOWED_MODELS as FREEMODEL_ALLOWED_MODELS,
    FREE_PLAN_MODELS,
    MODEL_DETAILS as FREEMODEL_MODEL_DETAILS,
    VISION_MODELS as FREEMODEL_VISION_MODELS,
)

# Alias historiques (défaut = Bansos, compatibilité avec l'ancien code/clients)
ALLOWED_MODELS = BANSOS_ALLOWED_MODELS
VISION_MODELS = FREEMODEL_VISION_MODELS
MODEL_DETAILS = FREEMODEL_MODEL_DETAILS
MODEL_BY_ID: Dict[str, Dict[str, Any]] = {m["id"]: m for m in FREEMODEL_MODEL_DETAILS}

# Les deux fournisseurs côte à côte : mêmes routes, clés et modèles séparés.
PROVIDERS_INFO: Dict[str, Dict[str, Any]] = {
    "bansos": {
        "label": "Bansos", "base_url": BANSOS_BASE_URL, "keys": BANSOS_KEYS,
        "models": BANSOS_ALLOWED_MODELS, "default_model": DEFAULT_MODEL,
        "key_env": "BANSOS_API_KEYS",
    },
    "freemodel": {
        "label": "FreeModel", "base_url": FREEMODEL_BASE_URL, "keys": FREEMODEL_KEYS,
        "models": FREEMODEL_ALLOWED_MODELS, "default_model": DEFAULT_FREEMODEL_MODEL,
        "key_env": "FREEMODEL_API_KEYS",
    },
}
PROVIDER_NAMES = tuple(PROVIDERS_INFO)


def _provider_or_400(provider: str) -> Dict[str, Any]:
    cfg = PROVIDERS_INFO.get(provider)
    if cfg is None:
        raise HTTPException(
            status_code=400,
            detail=f"Fournisseur invalide '{provider}'. Valeurs acceptées : bansos, freemodel.",
        )
    return cfg


def _resolve_model(model: Optional[str], provider: str) -> str:
    """Modèle effectif : celui demandé, sinon le défaut DU FOURNISSEUR choisi."""
    return model or PROVIDERS_INFO[provider]["default_model"]


def _validate_model_provider(model: str, has_images: bool, provider: str = "bansos") -> None:
    """400 si modèle inconnu pour ce fournisseur ; 400 clair si image jointe
    à un modèle FreeModel sans vision (Bansos : comportement historique,
    pas de restriction vision côté wrapper)."""
    cfg = _provider_or_400(provider)
    allowed = cfg["models"]
    if model not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Modèle invalide '{model}' pour {provider}. "
                   f"Modèles valides : {', '.join(allowed)}",
        )
    if provider == "freemodel" and has_images and model not in FREEMODEL_VISION_MODELS:
        free_vision = [m for m in FREE_PLAN_MODELS if m in FREEMODEL_VISION_MODELS]
        raise HTTPException(
            status_code=400,
            detail=(
                f"Le modèle '{model}' ne supporte pas les images. "
                f"Modèles vision du plan gratuit : {', '.join(free_vision)}. "
                f"Liste complète : GET /api/models/images"
            ),
        )


def _validate_model_images(model: str, has_images: bool) -> None:
    """Compatibilité : ancien helper, désormais limité au cas FreeModel."""
    _validate_model_provider(model, has_images, "freemodel")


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
# Appel vers FreeModel — ROTATION MULTI-CLÉS (round-robin + failover)
# ---------------------------------------------------------------------------
# - Round-robin : chaque requête démarre avec la clé suivante → charge répartie
#   entre les clés (utile si une clé a son propre plafond/pauses dans le dashboard).
# - Failover : clé saturée (429 → cooldown, durée = Retry-After si fourni),
#   invalide (401 → retirée), en pause/scope (403 key_paused/insufficient_scope
#   → retirée), quota épuisé (402 → cooldown long) → l'appel continue avec la
#   clé suivante.
# - 403 upgrade_required (modèle payant avec une clé du plan gratuit) : la clé
#   n'est PAS tuée — erreur claire et immédiate à l'utilisateur.
# - Erreurs transitoires (503 modèle indisponible, timeout) → retries sur la
#   même clé, puis clé suivante si la panne persiste.
# Note : chez FreeModel les limites du PLAN (30 RPM, 1M tokens/mois sur le plan
# gratuit) sont au niveau du compte — plusieurs clés du même compte ne les
# multiplient pas ; la rotation protège contre les clés mortes/plafonnées.

_keys_state_lock = threading.Lock()


class _ProviderKeyState:
    """État de rotation propre à UN fournisseur (pointeur RR, cooldowns, stats).
    Bansos et FreeModel tournent chacun dans leur propre état."""

    def __init__(self) -> None:
        self.rr_index = 0
        self.cooldown: Dict[str, float] = {}   # clé → timestamp de fin de cooldown
        self.dead: Dict[str, str] = {}         # clé → raison (401/403)
        self.stats: Dict[str, Dict[str, Any]] = {}


_PROVIDER_STATES: Dict[str, _ProviderKeyState] = {
    name: _ProviderKeyState() for name in PROVIDERS_INFO
}


def _mask_key(key: str) -> str:
    return f"{key[:8]}…{key[-4:]}" if len(key) > 14 else "clé"


def _record_key_event(state: _ProviderKeyState, key: str, event: str, detail: str = "") -> None:
    with _keys_state_lock:
        st = state.stats.setdefault(key, {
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


def _advance_rr(state: _ProviderKeyState, keys: List[str], key: str) -> None:
    with _keys_state_lock:
        if key in keys:
            state.rr_index = (keys.index(key) + 1) % len(keys)


def _set_cooldown(state: _ProviderKeyState, key: str, seconds: Optional[int] = None) -> None:
    with _keys_state_lock:
        state.cooldown[key] = time.time() + (
            seconds if seconds is not None else KEY_COOLDOWN_SECONDS
        )


def _mark_dead(state: _ProviderKeyState, key: str, reason: str) -> None:
    with _keys_state_lock:
        state.dead[key] = reason
        state.cooldown.pop(key, None)


def _ordered_candidates(keys: List[str], state: _ProviderKeyState) -> List[str]:
    """Clés utilisables ordonnées round-robin. Les clés en cooldown passent en
    DERNIER (elles restent tentées si aucune clé saine n'est disponible)."""
    now = time.time()
    with _keys_state_lock:
        ready: List[str] = []
        cooling: List[str] = []
        if not keys:
            return []
        for i in range(len(keys)):
            k = keys[(state.rr_index + i) % len(keys)]
            if k in state.dead:
                continue
            (cooling if state.cooldown.get(k, 0) > now else ready).append(k)
        return ready + cooling


def _provider_keys_status(provider: str) -> Dict[str, Any]:
    """État des clés d'UN fournisseur (clés masquées)."""
    cfg = PROVIDERS_INFO[provider]
    state = _PROVIDER_STATES[provider]
    keys = cfg["keys"]
    now = time.time()
    with _keys_state_lock:
        out_keys = []
        for k in keys:
            st = state.stats.get(k, {})
            cd = state.cooldown.get(k, 0)
            out_keys.append({
                "key": _mask_key(k),
                "status": "dead" if k in state.dead
                          else ("cooldown" if cd > now else "active"),
                "reason": state.dead.get(k) or "",
                "cooldown_seconds_left": max(0, int(cd - now)) if cd > now else 0,
                "requests": st.get("requests", 0),
                "success": st.get("success", 0),
                "failures": st.get("failures", 0),
                "last_error": st.get("last_error", ""),
            })
        return {
            "provider": provider,
            "base_url": cfg["base_url"],
            "rotation": "round-robin + failover",
            "count": len(keys),
            "active": sum(1 for x in out_keys if x["status"] == "active"),
            "cooldown": sum(1 for x in out_keys if x["status"] == "cooldown"),
            "dead": sum(1 for x in out_keys if x["status"] == "dead"),
            "cooldown_seconds": KEY_COOLDOWN_SECONDS,
            "keys": out_keys,
        }


def keys_status(provider: str = "bansos") -> Dict[str, Any]:
    """État des clés d'un fournisseur (défaut : bansos, compatibilité historique)."""
    return _provider_keys_status(provider)


def keys_status_all() -> Dict[str, Any]:
    """Vue combinée : champs historiques (= Bansos, pour les anciens clients)
    + bloc `providers` avec le détail des deux fournisseurs."""
    providers = {name: _provider_keys_status(name) for name in PROVIDERS_INFO}
    combined = dict(providers["bansos"])
    combined["providers"] = providers
    return combined


async def call_upstream(provider: str, model: str, messages: List[Dict[str, Any]],
                        temperature: float = 0.7,
                        max_tokens: Optional[int] = None,
                        timeout: Optional[float] = None,
                        retries: Optional[int] = None) -> Dict[str, Any]:
    """Appel chat chez le fournisseur choisi, avec SA rotation de clés.

    - provider="bansos"    : comportement historique (clés BANSOS_*, 401/403
                             → clé retirée, 402 → longue pause, 429 → pause).
    - provider="freemodel" : mêmes principes sur les clés FREEMODEL_*,
                             plus Retry-After respecté et 403 upgrade_required
                             (modèle payant) qui ne pénalise pas la clé.
    """
    cfg = _provider_or_400(provider)
    keys = cfg["keys"]
    state = _PROVIDER_STATES[provider]
    label = cfg["label"]
    if not keys:
        raise HTTPException(
            status_code=500,
            detail=f"Aucune clé API {label} configurée. Ajoutez {cfg['key_env']} "
                   f"(clés séparées par des virgules) dans .env (local) ou dans "
                   f"les variables d'environnement (Vercel).",
        )
    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens

    url = f"{cfg['base_url']}/chat/completions"
    eff_timeout = float(timeout) if timeout else UPSTREAM_TIMEOUT
    eff_retries = int(retries) if retries else MAX_RETRIES
    last_error: Optional[str] = None
    only_rate_limited = True
    candidates: List[str] = []

    async with httpx.AsyncClient(timeout=eff_timeout) as client:
        for round_no in range(2):  # 2e passe uniquement si tout a été rate-limité
            candidates = _ordered_candidates(keys, state)
            if not candidates:
                raise HTTPException(
                    status_code=502,
                    detail=f"Aucune clé API {label} disponible (toutes rejetées : invalides). "
                           f"Mettez à jour {cfg['key_env']} puis redéployez.",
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
                            _record_key_event(state, key, "success")
                            _advance_rr(state, keys, key)
                            return resp.json()
                        try:
                            detail = resp.json()
                        except Exception:
                            detail = resp.text[:500]
                        err_obj = detail.get("error") if isinstance(detail, dict) else None
                        err_code = str(err_obj.get("code") or "") if isinstance(err_obj, dict) else ""
                        err_msg = str(err_obj.get("message") or detail) if isinstance(err_obj, dict) else str(detail)
                        # FreeModel uniquement : modèle payant avec une clé gratuite
                        # (403 upgrade_required) → la clé n'est PAS en cause.
                        if provider == "freemodel" and resp.status_code == 403 and err_code == "upgrade_required":
                            _record_key_event(state, key, "plan_error", err_code)
                            raise HTTPException(
                                status_code=403,
                                detail=f"Modèle payant chez FreeModel — plan insuffisant "
                                       f"pour cette clé. {err_msg[:400]}",
                            )
                        # Clé invalide/bannie/en pause → retirée définitivement, clé suivante
                        if resp.status_code in (401, 403):
                            reason = f"HTTP {resp.status_code} {err_code}".strip()
                            _mark_dead(state, key, reason)
                            _record_key_event(state, key, "auth", reason)
                            last_error = f"{reason}: {str(detail)[:300]}"
                            only_rate_limited = False
                            break
                        # Quota épuisé → longue pause pour cette clé, clé suivante
                        if resp.status_code == 402:
                            _set_cooldown(state, key, KEY_QUOTA_COOLDOWN_SECONDS)
                            _record_key_event(state, key, "quota", f"HTTP 402 {err_code}".strip())
                            last_error = f"HTTP 402 (quota épuisé {err_code}): {str(detail)[:300]}"
                            only_rate_limited = False
                            break
                        # Rate limit → cooldown (Retry-After si fourni) puis CLÉ SUIVANTE
                        if resp.status_code == 429:
                            _retry_after = resp.headers.get("Retry-After", "")
                            _set_cooldown(state, key, int(_retry_after) if _retry_after.isdigit() else None)
                            _record_key_event(state, key, "rate_limit", "HTTP 429")
                            last_error = f"HTTP 429 (rate limit): {str(detail)[:300]}"
                            break
                        # Erreurs transitoires (file saturée, modèle indispo, 5xx) → retry même clé
                        if resp.status_code in (500, 502, 503, 504):
                            _record_key_event(state, key, "transient", f"HTTP {resp.status_code}")
                            last_error = f"HTTP {resp.status_code}: {str(detail)[:300]}"
                            only_rate_limited = False
                            if attempt < eff_retries:
                                await _sleep(backoff)
                                backoff *= 2
                                continue
                            break  # clé suivante
                        # Erreur non transitoire (400, 404…) : la requête est en cause
                        if provider == "freemodel" and resp.status_code == 404 and err_code == "model_not_found":
                            raise HTTPException(
                                status_code=404,
                                detail=f"Modèle '{model}' introuvable chez FreeModel. "
                                       f"Liste des modèles valides : GET /api/models?provider=freemodel",
                            )
                        raise HTTPException(status_code=resp.status_code,
                                            detail=f"Erreur {label}: {detail}")
                    except HTTPException:
                        raise
                    except httpx.TimeoutException:
                        _record_key_event(state, key, "timeout", "timeout")
                        last_error = f"Timeout vers {label} (réponse trop lente)"
                        only_rate_limited = False
                        if attempt < eff_retries:
                            await _sleep(backoff)
                            backoff *= 2
                            continue
                        break  # clé suivante
                    except Exception as e:
                        _record_key_event(state, key, "network", str(e)[:120])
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
        detail=(f"{label} rate limit atteint sur {len(keys)} clé(s). Attendez quelques secondes."
                if only_rate_limited else
                f"Échec {label} après rotation sur {len(candidates)} clé(s). {last_error}"),
    )


async def call_bansos(model: str, messages: List[Dict[str, Any]], **kwargs) -> Dict[str, Any]:
    """Compatibilité : appel Bansos (clés BANSOS_*)."""
    return await call_upstream("bansos", model, messages, **kwargs)


async def call_freemodel(model: str, messages: List[Dict[str, Any]], **kwargs) -> Dict[str, Any]:
    """Appel FreeModel (clés FREEMODEL_*)."""
    return await call_upstream("freemodel", model, messages, **kwargs)



async def _sleep(seconds: float) -> None:
    import asyncio
    await asyncio.sleep(seconds)


# ---------------------------------------------------------------------------
# FastAPI
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Bansos API Wrapper (Bansos + FreeModel)",
    description="API REST (GET) multi-fournisseurs — Bansos (défaut) ou FreeModel via "
                "provider=freemodel : prompt seul ou prompt + images (modèles vision), "
                "conversation continue par uid, rotation multi-clés par fournisseur.",
    version="2.1.0",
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
        "name": "Bansos API Wrapper (Bansos + FreeModel)",
        "version": "2.1.0",
        "providers": {
            "bansos": {
                "base_url": BANSOS_BASE_URL, "default_model": DEFAULT_MODEL,
                "models_count": len(BANSOS_ALLOWED_MODELS), "api_keys": len(BANSOS_KEYS),
            },
            "freemodel": {
                "base_url": FREEMODEL_BASE_URL, "default_model": DEFAULT_FREEMODEL_MODEL,
                "models_count": len(FREEMODEL_ALLOWED_MODELS),
                "vision_models_count": len(FREEMODEL_VISION_MODELS),
                "free_plan_models": FREE_PLAN_MODELS, "api_keys": len(FREEMODEL_KEYS),
            },
        },
        # Compatibilité : champs historiques = fournisseur par défaut (Bansos)
        "base_url": BANSOS_BASE_URL,
        "default_model": DEFAULT_MODEL,
        "models_count": len(BANSOS_ALLOWED_MODELS),
        "storage": storage_backend(),
        "api_keys": len(BANSOS_KEYS),
        "endpoints": {
            "prompt_seul": "GET /api/bansos?chat=Bonjour&model=deepseek-v4.1-flash-1214&uid=123",
            "prompt_freemodel": "GET /api/freemodel?chat=Bonjour&model=deepseek-v4.1-flash-1017&uid=123 (ou /api/bansos?provider=freemodel&...)",
            "prompt_image": "GET /api/bansos?chat=Décrivez cette photo&model=deepseek-v4.1-flash-1017&image_url=URL_IMAGE&uid=123 (provider=freemodel pour les modèles vision FreeModel)",
        "multi_images_decoupees": "POST /api/bansos/chunked {provider, chat, model, uid, images:[URL1, URL2]} — une réponse par image puis recombinaison (flux NDJSON)",
            "liste_modeles": "GET /api/models (défaut bansos) ; ?provider=freemodel ; ?provider=all",
            "modeles_images": "GET /api/models/images (modèles vision FreeModel — répondent aux images)",
            "historique": "GET /api/bansos/history?uid=123",
            "effacer": "DELETE /api/bansos?uid=123",
            "sante": "GET /api/health",
            "cles": "GET /api/keys (les deux fournisseurs) ; ?provider=bansos|freemodel",
            "docs": "GET /docs",
        },
    }

@app.get("/api/health")
def health():
    bs = _provider_keys_status("bansos")
    fs = _provider_keys_status("freemodel")
    return {
        "status": "ok",
        "time": datetime.now(timezone.utc).isoformat(),
        "storage": storage_backend(),
        "api_keys": {
            # Compatibilité : champs historiques = Bansos (fournisseur par défaut)
            "count": bs["count"], "active": bs["active"],
            "cooldown": bs["cooldown"], "dead": bs["dead"], "rotation": bs["rotation"],
            "providers": {
                name: {"count": x["count"], "active": x["active"],
                       "cooldown": x["cooldown"], "dead": x["dead"]}
                for name, x in (("bansos", bs), ("freemodel", fs))
            },
        },
    }

@app.get("/api/keys")
def api_keys(provider: Optional[str] = Query(None, pattern="^(bansos|freemodel|all)$",
                                             description="bansos, freemodel ou all (défaut : vue combinée, historique Bansos au top-level)")):
    """État de la rotation des clés (clés masquées) — par fournisseur ou combiné."""
    if provider in PROVIDERS_INFO:
        return _provider_keys_status(provider)
    return keys_status_all()

async def _models_for_provider(provider: str, live: bool) -> Dict[str, Any]:
    cfg = PROVIDERS_INFO[provider]
    if live:
        candidates = _ordered_candidates(cfg["keys"], _PROVIDER_STATES[provider])
        if candidates:
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    r = await client.get(
                        f"{cfg['base_url']}/models",
                        headers={"Authorization": f"Bearer {candidates[0]}"},
                    )
                    if r.status_code == 200:
                        raw_all = r.json().get("data", [])
                        if provider == "freemodel":
                            raw = [m for m in raw_all if m.get("type", "chat") == "chat"]
                            details = []
                            for m in raw:
                                pp = m.get("pricing") or {}
                                details.append({
                                    "id": m.get("id"),
                                    "vision": bool(m.get("supports_vision")),
                                    "context_window": m.get("context_window") or None,
                                    "free_plan": m.get("id") in FREE_PLAN_MODELS,
                                    "pricing_per_1m": {
                                        "input": round(pp.get("input_per_1k", 0) * 1000, 6),
                                        "output": round(pp.get("output_per_1k", 0) * 1000, 6),
                                    },
                                })
                            return {
                                "provider": provider,
                                "source": "live (FreeModel, modèles accessibles avec vos clés)",
                                "count": len(details),
                                "models": [d["id"] for d in details],
                                "details": details,
                                "vision_models": [d["id"] for d in details if d["vision"]],
                                "free_plan_models": FREE_PLAN_MODELS,
                                "default_model": DEFAULT_FREEMODEL_MODEL,
                            }
                        live_ids = [m["id"] for m in raw_all]
                        return {
                            "provider": provider, "source": "live",
                            "count": len(live_ids), "models": live_ids,
                            "default_model": cfg["default_model"],
                        }
            except Exception:
                pass
    if provider == "freemodel":
        return {
            "provider": provider,
            "source": "static (catalogue FreeModel vérifié le 26/12/2026)",
            "count": len(FREEMODEL_ALLOWED_MODELS),
            "models": FREEMODEL_ALLOWED_MODELS,
            "details": FREEMODEL_MODEL_DETAILS,
            "vision_models": FREEMODEL_VISION_MODELS,
            "free_plan_models": FREE_PLAN_MODELS,
            "default_model": DEFAULT_FREEMODEL_MODEL,
        }
    return {
        "provider": provider,
        "source": "static (vérifié le 24/12/2026)",
        "count": len(BANSOS_ALLOWED_MODELS),
        "models": BANSOS_ALLOWED_MODELS,
        "default_model": DEFAULT_MODEL,
    }


@app.get("/api/models")
async def list_models(provider: str = Query("bansos", pattern="^(bansos|freemodel|all)$",
                                            description="Fournisseur : bansos (défaut), freemodel ou all"),
                      live: bool = Query(False, description="Interroger le fournisseur en direct")):
    if provider == "all":
        b = await _models_for_provider("bansos", live)
        f = await _models_for_provider("freemodel", live)
        return {"provider": "all", "providers": {"bansos": b, "freemodel": f},
                "default_model": DEFAULT_MODEL}
    return await _models_for_provider(provider, live)

@app.get("/api/models/images")
def list_image_models():
    """Modèles FreeModel qui RÉPONDENT AUX IMAGES (vision : image en entrée).

    FreeModel ne propose pas de modèle de génération d'image dans son
    catalogue chat : ces modèles analysent une image jointe (image_url)
    et y répondent en texte. Le plan gratuit en inclut 5.
    """
    return {
        "provider": "freemodel",
        "count": len(VISION_MODELS),
        "models": VISION_MODELS,
        "free_plan_models": [m for m in FREE_PLAN_MODELS if m in VISION_MODELS],
        "details": [d for d in MODEL_DETAILS if d["vision"]],
        "note": "Joignez une image via image_url (GET) ou images (POST) avec "
                "l'un de ces modèles. Un modèle sans vision renvoie HTTP 400.",
    }


@app.get("/api/bansos")
async def bansos_get(
    chat: str = Query(..., description="Votre prompt / message", min_length=1),
    model: Optional[str] = Query(None, description="Modèle à utiliser (défaut : selon fournisseur)"),
    provider: str = Query("bansos", pattern="^(bansos|freemodel)$",
                          description="Fournisseur : bansos (défaut) ou freemodel"),
    uid: str = Query("default", description="Identifiant de conversation (continuité)"),
    image_url: Optional[List[str]] = Query(None, description="URL(s) d'image (optionnel — répétable pour plusieurs images : &image_url=A&image_url=B)"),
    temperature: float = Query(0.7, ge=0.0, le=2.0),
    max_tokens: Optional[int] = Query(None, ge=1, le=8192),
):
    """
    Route principale (GET).

    Exemples :
      /api/bansos?chat=Bonjour comment ça va ?&model=deepseek-v4.1-flash-1214&uid=123
      /api/bansos?provider=freemodel&chat=Bonjour&model=deepseek-v4.1-flash-1017&uid=123
      /api/bansos?chat=Décrivez cette photo&model=deepseek-v4.1-flash-1017&image_url=https://...&uid=123
      /api/bansos?chat=Compare ces deux pages d'exercices&model=claude-haiku-5.5&image_url=https://.../page1.jpg&image_url=https://.../page2.jpg&uid=123
    """
    if not chat or not chat.strip():
        raise HTTPException(status_code=400, detail="Paramètre 'chat' vide.")

    uid = (uid or "default").strip()[:100] or "default"

    # Construire le message utilisateur (texte seul ou texte + N images).
    # URLs http(s) et data:URL (base64) acceptées — format vision OpenAI.
    imgs = [u.strip() for u in (image_url or []) if u and u.strip()][:MAX_IMAGES]

    # Modèle effectif (défaut propre au fournisseur) + validation :
    # - les deux fournisseurs : modèle présent dans LEUR catalogue
    # - FreeModel uniquement : image jointe à un modèle sans vision → 400 clair
    #   (liste des modèles image : GET /api/models/images)
    model = _resolve_model(model, provider)
    _validate_model_provider(model, bool(imgs), provider)

    history = get_history(uid)
    if imgs:
        user_content: Any = [{"type": "text", "text": chat}]
        for u in imgs:
            user_content.append({"type": "image_url", "image_url": {"url": u}})
    else:
        user_content = chat

    user_msg = {"role": "user", "content": user_content}
    messages = history + [user_msg]

    result = await call_upstream(provider, model, messages, temperature=temperature, max_tokens=max_tokens)

    try:
        reply = result["choices"][0]["message"]["content"]
    except Exception:
        raise HTTPException(status_code=502, detail=f"Réponse inattendue de FreeModel: {str(result)[:500]}")

    assistant_msg = {"role": "assistant", "content": reply}
    turns = append_history(uid, user_msg, assistant_msg)

    return {
        "success": True,
        "provider": provider,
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
@app.get("/api/freemodel/history")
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
@app.delete("/api/freemodel")
def bansos_delete(uid: str = Query("default")):
    existed = clear_history(uid)
    return {"success": True, "uid": uid, "cleared": existed}


# --- Bonus : même chose en POST (utile pour les prompts très longs) ---

class BansosPostBody(BaseModel):
    chat: str
    provider: str = "bansos"  # "bansos" (défaut, historique) ou "freemodel"
    model: Optional[str] = None  # défaut selon le fournisseur si absent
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
        provider=body.provider,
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
    if not body.chat or not body.chat.strip():
        raise HTTPException(status_code=400, detail="Paramètre 'chat' vide.")
    cfg = _provider_or_400(body.provider)
    if not cfg["keys"]:
        raise HTTPException(
            status_code=500,
            detail=f"Aucune clé API {cfg['label']} configurée ({cfg['key_env']}).",
        )

    uid = (body.uid or "default").strip()[:100] or "default"
    imgs = [u for u in (body.images or []) if u and str(u).strip()]
    if body.image_url and body.image_url.strip() and body.image_url not in imgs:
        imgs.insert(0, body.image_url)
    imgs = imgs[:MAX_IMAGES]

    model = _resolve_model(body.model, body.provider)
    _validate_model_provider(model, bool(imgs), body.provider)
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
            "type": "meta", "provider": body.provider, "parts": n, "strategy": strategy,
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
                    r = await call_upstream(body.provider, model,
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
                    rm = await call_upstream(body.provider, model,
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
                    "type": "merged", "provider": body.provider, "reply": merged, "merge_used": merge_used,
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


# --- Alias explicites FreeModel : mêmes routes, fournisseur fixé -------------
# Équivalent à /api/bansos?provider=freemodel (historique uid partagé).

@app.get("/api/freemodel")
async def freemodel_get(
    chat: str = Query(..., description="Votre prompt / message", min_length=1),
    model: Optional[str] = Query(None, description="Modèle FreeModel (défaut : deepseek-v4.1-flash-1017)"),
    uid: str = Query("default", description="Identifiant de conversation (continuité)"),
    image_url: Optional[List[str]] = Query(None, description="URL(s) d'image — modèles vision uniquement"),
    temperature: float = Query(0.7, ge=0.0, le=2.0),
    max_tokens: Optional[int] = Query(None, ge=1, le=8192),
):
    return await bansos_get(chat=chat, model=model, uid=uid, image_url=image_url,
                            temperature=temperature, max_tokens=max_tokens,
                            provider="freemodel")


@app.post("/api/freemodel")
async def freemodel_post(body: BansosPostBody):
    body.provider = "freemodel"
    return await bansos_post(body)


@app.post("/api/freemodel/chunked")
async def freemodel_chunked(body: BansosPostBody):
    body.provider = "freemodel"
    return await bansos_chunked(body)


@app.exception_handler(HTTPException)
async def http_exc_handler(request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"success": False, "error": exc.detail})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
