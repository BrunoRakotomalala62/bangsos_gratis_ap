"""
Serveur de TEST LOCAL imitant l'API REST Upstash Redis (Vercel KV).

Permet de tester la persistance Redis de main.py sans compte Upstash/Vercel :

    1) python mock_upstash.py                # écoute sur le port 9001
    2) UPSTASH_REDIS_REST_URL=http://localhost:9001 \
       UPSTASH_REDIS_REST_TOKEN=local-mock-token \
       uvicorn main:app --host 0.0.0.0 --port 8000

⚠️  Uniquement pour les tests : stockage en mémoire, pas de TTL, aucune auth réelle.
    Ne jamais exposer publiquement.
"""
import os
import threading
from typing import Optional

import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request

MOCK_TOKEN = os.getenv("MOCK_UPSTASH_TOKEN", "local-mock-token")

store: dict = {}
_lock = threading.Lock()

app = FastAPI(title="Mock Upstash REST (test local uniquement)")


def _auth(authorization: Optional[str]) -> None:
    if authorization != f"Bearer {MOCK_TOKEN}":
        raise HTTPException(status_code=401, detail={"error": "Invalid mock token"})


@app.get("/")
def root():
    return {"mock": "upstash-rest", "keys": sorted(store.keys())}


@app.get("/get/{key}")
def get_key(key: str, authorization: Optional[str] = Header(None)):
    _auth(authorization)
    with _lock:
        return {"result": store.get(key)}


@app.post("/pipeline")
async def pipeline(request: Request, authorization: Optional[str] = Header(None)):
    _auth(authorization)
    commands = await request.json()
    results = []
    with _lock:
        for cmd in commands:
            name = str(cmd[0]).lower()
            if name == "set":
                store[cmd[1]] = cmd[2]
                results.append({"result": "OK"})
            elif name == "get":
                results.append({"result": store.get(cmd[1])})
            elif name == "del":
                n = 0
                for k in cmd[1:]:
                    if k in store:
                        del store[k]
                        n += 1
                results.append({"result": n})
            else:
                results.append({"error": f"unknown command '{cmd[0]}'"})
    return results


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "9001")))
