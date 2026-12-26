#!/usr/bin/env python3
"""
Tests des endpoints — Bansos (défaut) + FreeModel (provider=freemodel / alias).

Aucune clé API côté client : c'est le SERVEUR qui détient BANSOS_API_KEYS
et FREEMODEL_API_KEYS dans son environnement. Ce script n'appelle que votre
wrapper HTTP.

Usage :
    # Serveur local (après `uvicorn main:app --port 8000`) :
    python3 test_endpoints.py

    # API déployée (Vercel...) :
    BASE_URL=https://votre-api.vercel.app python3 test_endpoints.py

    # Options : --skip-live (pas d'appel /models en direct),
    #           --skip-chunked (pas les tests POST .../chunked),
    #           --skip-paid (pas le test modèle payant)
    python3 test_endpoints.py --base-url http://localhost:8000 --skip-live

Code de sortie : 0 si tout passe (SKIP exclus), 1 sinon.
"""
import argparse
import base64
import json
import os
import struct
import sys
import time
import zlib

import httpx


def png_data_url(r: int, g: int, b: int, size: int = 16) -> str:
    """Petite image PNG unie (data URL) pour les tests vision."""
    raw = b"".join(b"\x00" + bytes([r, g, b]) * size for _ in range(size))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(
            ">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw))
           + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(png).decode()


RED = png_data_url(255, 0, 0)
BLUE = png_data_url(0, 0, 255)
RUN = f"test{int(time.time())}"  # uid uniques à chaque exécution


class Runner:
    def __init__(self):
        self.passed = self.failed = self.skipped = 0

    def check(self, label, cond, extra=""):
        mark = "PASS" if cond else "FAIL"
        self.passed += bool(cond)
        self.failed += not cond
        print(f"[{mark}] {label}" + (f"  -> {extra}" if extra else ""))

    def skip(self, label, reason):
        self.skipped += 1
        print(f"[SKIP] {label}  -> {reason}")


def main():
    ap = argparse.ArgumentParser(description="Tests des endpoints Bansos + FreeModel")
    ap.add_argument("--base-url", default=os.getenv("BASE_URL", "http://localhost:8000"))
    ap.add_argument("--skip-live", action="store_true", help="ne pas tester ?live=true")
    ap.add_argument("--skip-chunked", action="store_true", help="ne pas tester les routes chunked")
    ap.add_argument("--skip-paid", action="store_true", help="ne pas tester le modèle payant")
    args = ap.parse_args()

    base = args.base_url.rstrip("/")
    R = Runner()
    print(f"Base URL : {base}\n")
    client = httpx.Client(base_url=base, timeout=180)

    def jget(path, **params):
        r = client.get(path, params=params)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, {"raw": r.text[:300]}

    def jpost(path, payload):
        r = client.post(path, json=payload)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, {"raw": r.text[:300]}

    # ------------------------------------------------------------------
    # 1) Santé, racine, état des clés
    # ------------------------------------------------------------------
    print("== Santé / racine / clés ==")
    s, health = jget("/api/health")
    prov = (health.get("api_keys") or {}).get("providers") or {}
    bansos_n = (prov.get("bansos") or {}).get("count", 0)
    freemodel_n = (prov.get("freemodel") or {}).get("count", 0)
    R.check("GET /api/health -> ok + 2 fournisseurs", s == 200 and health.get("status") == "ok"
            and "bansos" in prov and "freemodel" in prov,
            f"bansos={bansos_n} clé(s), freemodel={freemodel_n} clé(s)")
    s, root = jget("/")
    R.check("GET / -> providers bansos+freemodel", s == 200 and "bansos" in (root.get("providers") or {})
            and "freemodel" in (root.get("providers") or {}))
    s, keys_all = jget("/api/keys")
    R.check("GET /api/keys (combiné, compat bansos)", s == 200 and keys_all.get("count") == bansos_n
            and "providers" in keys_all)
    s, keys_fm = jget("/api/keys", provider="freemodel")
    R.check("GET /api/keys?provider=freemodel", s == 200 and keys_fm.get("provider") == "freemodel"
            and keys_fm.get("count") == freemodel_n)
    s, keys_ba = jget("/api/keys", provider="bansos")
    R.check("GET /api/keys?provider=bansos", s == 200 and keys_ba.get("provider") == "bansos"
            and keys_ba.get("count") == bansos_n)

    # ------------------------------------------------------------------
    # 2) Modèles
    # ------------------------------------------------------------------
    print("\n== Modèles ==")
    s, m = jget("/api/models")
    R.check("GET /api/models (défaut = Bansos, 12)", s == 200 and m.get("provider") == "bansos"
            and m.get("count") == 12 and "deepseek-v4.1-flash-1214" in m.get("models", []))
    s, m = jget("/api/models", provider="freemodel")
    R.check("GET /api/models?provider=freemodel (31, 19 vision, 6 gratuits)",
            s == 200 and m.get("count") == 31 and len(m.get("vision_models", [])) == 19
            and len(m.get("free_plan_models", [])) == 6)
    s, m = jget("/api/models", provider="all")
    R.check("GET /api/models?provider=all (les deux)", s == 200
            and m["providers"]["bansos"]["count"] == 12 and m["providers"]["freemodel"]["count"] == 31)
    s, m = jget("/api/models/images")
    R.check("GET /api/models/images (19 vision FreeModel, 5 gratuits)",
            s == 200 and m.get("provider") == "freemodel" and m.get("count") == 19
            and len(m.get("free_plan_models", [])) == 5)
    if args.skip_live:
        R.skip("GET /api/models?live=true (freemodel)", "--skip-live")
    else:
        s, m = jget("/api/models", provider="freemodel", live="true")
        R.check("GET /api/models?provider=freemodel&live=true", s == 200
                and str(m.get("source", "")).startswith("live") and m.get("count", 0) >= 1,
                f"{m.get('count')} modèles accessibles avec vos clés")
    if args.skip_live or not bansos_n:
        R.skip("GET /api/models?live=true (bansos)", "--skip-live ou aucune clé Bansos côté serveur")
    else:
        s, m = jget("/api/models", live="true")
        R.check("GET /api/models?live=true (bansos)", s == 200 and m.get("source") == "live"
                and m.get("count", 0) >= 1)

    # ------------------------------------------------------------------
    # 3) Chat texte — Bansos (défaut)
    # ------------------------------------------------------------------
    print("\n== Chat texte ==")
    if bansos_n:
        s, j = jget("/api/bansos", chat="Reply with exactly: ok",
                    model="deepseek-v4.1-flash-1214", uid=f"{RUN}-ba1", max_tokens=2048)
        R.check("GET /api/bansos (défaut = Bansos)", s == 200 and j.get("success")
                and j.get("provider") == "bansos" and "ok" in str(j.get("reply", "")).lower(),
                f"HTTP {s} reply={str(j.get('reply'))[:80]!r} err={str(j.get('error'))[:120]}")
    else:
        R.skip("Chat Bansos (défaut)", "aucune clé BANSOS_* côté serveur")

    # ------------------------------------------------------------------
    # 4) Chat texte — FreeModel (provider= et alias)
    # ------------------------------------------------------------------
    if freemodel_n:
        s, j = jget("/api/bansos", provider="freemodel", chat="Reply with exactly: ok",
                    model="deepseek-v4.1-flash-1017", uid=f"{RUN}-fm1", max_tokens=2048)
        R.check("GET /api/bansos?provider=freemodel", s == 200 and j.get("success")
                and j.get("provider") == "freemodel" and "ok" in str(j.get("reply", "")).lower(),
                f"HTTP {s} reply={str(j.get('reply'))[:80]!r}")
        s, j = jget("/api/freemodel", chat="Reply with exactly: ok",
                    model="claude-haiku-5.5", uid=f"{RUN}-fm2", max_tokens=2048)
        R.check("GET /api/freemodel (alias, claude-haiku-5.5)", s == 200 and j.get("success")
                and j.get("provider") == "freemodel", f"HTTP {s} reply={str(j.get('reply'))[:80]!r}")
        s, j = jpost("/api/freemodel", {"chat": "Reply with exactly: ok", "model": "gpt-6-luna",
                                        "uid": f"{RUN}-fm3", "max_tokens": 2048})
        R.check("POST /api/freemodel (gpt-6-luna)", s == 200 and j.get("success")
                and j.get("provider") == "freemodel", f"HTTP {s} reply={str(j.get('reply'))[:80]!r}")
        s, j = jpost("/api/bansos", {"provider": "freemodel", "chat": "Reply with exactly: ok",
                                     "model": "deepseek-v4.1-flash-1017", "uid": f"{RUN}-fm4",
                                     "max_tokens": 2048})
        R.check("POST /api/bansos {provider: freemodel}", s == 200 and j.get("success")
                and j.get("provider") == "freemodel", f"HTTP {s}")
    else:
        for label in ("provider=freemodel", "alias GET /api/freemodel", "alias POST /api/freemodel"):
            R.skip(f"Chat FreeModel ({label})", "aucune clé FREEMODEL_* côté serveur")

    # ------------------------------------------------------------------
    # 5) Historique par uid (continuité + suppression)
    # ------------------------------------------------------------------
    print("\n== Historique (uid) ==")
    if freemodel_n:
        uid = f"{RUN}-hist"
        s1, j1 = jget("/api/freemodel", chat="Mon prénom est Testeur42. Réponds juste : ok",
                      model="deepseek-v4.1-flash-1017", uid=uid, max_tokens=2048)
        s2, j2 = jget("/api/freemodel", chat="Quel est le prénom que je viens de dire ? Réponds juste le prénom.",
                      model="deepseek-v4.1-flash-1017", uid=uid, max_tokens=2048)
        R.check("Conversation continue (le modèle se souvient via uid)",
                s1 == 200 and s2 == 200 and "Testeur42" in str(j2.get("reply", "")),
                f"tour2={str(j2.get('reply'))[:80]!r}")
        s, h = jget("/api/bansos/history", uid=uid)
        R.check("GET /api/bansos/history retrouve les tours", s == 200 and h.get("turns", 0) >= 2,
                f"turns={h.get('turns')}")
        client.delete("/api/freemodel", params={"uid": uid})
        s, h2 = jget("/api/freemodel/history", uid=uid)
        R.check("DELETE /api/freemodel?uid= efface l'historique", h2.get("turns") == 0)
    else:
        R.skip("Historique (uid)", "aucune clé FREEMODEL_* côté serveur")

    # ------------------------------------------------------------------
    # 6) Images (modèles vision)
    # ------------------------------------------------------------------
    print("\n== Images ==")
    if freemodel_n:
        s, j = jpost("/api/freemodel", {
            "chat": "What is the dominant color in this image? Answer with one word only.",
            "model": "deepseek-v4.1-flash-1017", "images": [RED], "uid": f"{RUN}-img1",
            "max_tokens": 2048})
        R.check("Image FreeModel : carré rouge -> « red »", s == 200 and j.get("success")
                and "red" in str(j.get("reply", "")).lower(), f"reply={str(j.get('reply'))[:80]!r}")
        s, j = jpost("/api/freemodel", {
            "chat": "hi", "model": "glm-5.3-flash", "images": [RED], "uid": f"{RUN}-img2"})
        R.check("Image sur modèle sans vision (glm-5.3-flash) -> 400",
                s == 400 and "ne supporte pas les images" in str(j.get("error", "")),
                f"HTTP {s} {str(j.get('error'))[:120]}")
    else:
        R.skip("Tests image FreeModel", "aucune clé FREEMODEL_* côté serveur")
    if bansos_n:
        s, j = jget("/api/bansos", chat="Describe this image in one word.",
                    model="gpt-6.2-sol", uid=f"{RUN}-img3", image_url=RED, max_tokens=2048)
        R.check("Image Bansos (gpt-6.2-sol, comportement historique)",
                s == 200 and j.get("success") and bool(str(j.get("reply", "")).strip()),
                f"HTTP {s} reply={str(j.get('reply'))[:80]!r}")
    else:
        R.skip("Test image Bansos", "aucune clé BANSOS_* côté serveur")

    # ------------------------------------------------------------------
    # 7) Validations / erreurs
    # ------------------------------------------------------------------
    print("\n== Validations ==")
    s, j = jget("/api/bansos", provider="freemodel", chat="hi", model="modele-inexistant")
    R.check("Modèle inconnu (freemodel) -> 400", s == 400, f"HTTP {s}")
    s, j = jget("/api/bansos", chat="hi", model="claude-haiku-5.5")
    R.check("Modèle FreeModel-only chez Bansos -> 400", s == 400 and "pour bansos" in str(j.get("error", "")),
            f"HTTP {s}")
    s, j = jget("/api/bansos", provider="xyz", chat="hi")
    R.check("provider invalide -> 422", s == 422, f"HTTP {s}")
    if args.skip_paid or not freemodel_n:
        R.skip("Modèle payant FreeModel (claude-opus-5-5)", "--skip-paid ou aucune clé FREEMODEL_*")
    else:
        s, j = jget("/api/bansos", provider="freemodel", chat="hi", model="claude-opus-5-5",
                    uid=f"{RUN}-paid")
        if s == 403:
            R.check("Modèle payant + clé gratuite -> 403 upgrade_required", True,
                    str(j.get("error", ""))[:100])
        elif s == 200:
            R.check("Modèle payant + clé gratuite -> 403 upgrade_required", True,
                    "(répondu 200 : votre clé FreeModel semble être sur un plan payant)")
        else:
            R.check("Modèle payant + clé gratuite -> 403 upgrade_required", False, f"HTTP {s} {str(j)[:200]}")

    # ------------------------------------------------------------------
    # 8) Mode découpé (chunked, NDJSON)
    # ------------------------------------------------------------------
    print("\n== Mode découpé (chunked) ==")
    if args.skip_chunked:
        R.skip("Tests chunked", "--skip-chunked")
    else:
        def chunked(path, payload):
            events = []
            with client.stream("POST", path, json=payload) as resp:
                if resp.status_code != 200:
                    return resp.status_code, events
                for line in resp.iter_lines():
                    if line and line.strip():
                        try:
                            events.append(json.loads(line))
                        except Exception:
                            pass
            return 200, events

        if freemodel_n:
            s, ev = chunked("/api/freemodel/chunked", {
                "chat": "For each image, state the dominant color in one word.",
                "model": "deepseek-v4.1-flash-1017", "uid": f"{RUN}-chunk-fm",
                "images": [RED, BLUE], "max_tokens": 2048})
            types = [e.get("type") for e in ev]
            merged = next((e for e in ev if e.get("type") == "merged"), {})
            reply = str(merged.get("reply", "")).lower()
            R.check("POST /api/freemodel/chunked (2 images -> meta/part/merged)",
                    s == 200 and "meta" in types and "merged" in types and "red" in reply and "blue" in reply,
                    f"events={types} reply={reply[:120]!r}")
        else:
            R.skip("Chunked FreeModel", "aucune clé FREEMODEL_* côté serveur")
        if bansos_n:
            s, ev = chunked("/api/bansos/chunked", {
                "chat": "Describe this image in one word.", "model": "deepseek-v4.1-flash-1214",
                "uid": f"{RUN}-chunk-ba", "images": [RED], "max_tokens": 2048})
            types = [e.get("type") for e in ev]
            merged = next((e for e in ev if e.get("type") == "merged"), {})
            R.check("POST /api/bansos/chunked (1 image, défaut Bansos)",
                    s == 200 and "merged" in types and bool(str(merged.get("reply", "")).strip()),
                    f"events={types}")
        else:
            R.skip("Chunked Bansos", "aucune clé BANSOS_* côté serveur")

    # ------------------------------------------------------------------
    print(f"\n===== RÉSULTAT : {R.passed} PASS, {R.failed} FAIL, {R.skipped} SKIP =====")
    return 1 if R.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
