# Bansos API — Wrapper REST (GET) multi-fournisseurs

API REST qui encapsule **deux fournisseurs** — **Bansos** (`https://bansos.gratis/v1`, défaut historique) et **FreeModel** (`https://freemodel.in/v1`, ajouté) — choisis par requête via `?provider=bansos|freemodel` (défaut : `bansos`), avec :
- ✅ Route **GET** unique `/api/bansos`
- ✅ **Les deux catalogues** : Bansos (12 modèles, défaut) + FreeModel (31 modèles chat, dont **19 vision** et **6 gratuits**)
- ✅ **Modèles images** : `GET /api/models/images` + validation vision (400 clair si modèle texte seul)
- ✅ **Conversation continue** via `uid` (historique sauvegardé)
- ✅ Support **prompt + image** via `image_url`
- ✅ Retry automatique sur `503` / rate-limit + **rotation multi-clés par fournisseur** (`BANSOS_API_KEYS` **et** `FREEMODEL_API_KEYS`)
- ✅ CORS activé (utilisable depuis un site / une app)

---

## 🚀 Installation & lancement

```bash
cd bansos-api
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```

Puis ouvrez : http://localhost:8000/docs (documentation interactive Swagger)

> Configuration dans `.env` : `BANSOS_API_KEYS` (existant) **et** `FREEMODEL_API_KEYS` (ajouté), `BANSOS_BASE_URL`, `FREEMODEL_BASE_URL`, `DEFAULT_MODEL`, `DEFAULT_FREEMODEL_MODEL`, etc. — sur Vercel, les deux variables cohabitent.

---

## 📌 Route principale : `GET /api/bansos`

### 1) Prompt seulement

```
GET /api/bansos?chat=Bonjour comment ça va ?&model=deepseek-v4.1-flash-1017&uid=123
```

**Exemple curl :**
```bash
curl "http://localhost:8000/api/bansos?chat=Bonjour%20comment%20%C3%A7a%20va%20%3F&model=deepseek-v4.1-flash-1017&uid=123"
```

**Réponse :**
```json
{
  "success": true,
  "uid": "123",
  "model": "deepseek-v4.1-flash-1017",
  "reply": "Bonjour ! Je vais très bien, merci. Et vous ?",
  "usage": { "prompt_tokens": 6268, "completion_tokens": 12, "total_tokens": 6280 },
  "history_turns": 1,
  "has_image": false,
  "timestamp": "2026-12-24T10:30:00+00:00"
}
```

### 2) Prompt + image

```
GET /api/bansos?chat=Décrivez bien cette photo&model=deepseek-v4.1-flash-1017&image_url=URL_IMAGE_ICI&uid=123
```

**Exemple curl :**
```bash
curl "http://localhost:8000/api/bansos?chat=D%C3%A9crivez%20bien%20cette%20photo&model=deepseek-v4.1-flash-1017&image_url=https://picsum.photos/id/1015/400/300&uid=123"
```

### 2bis) Prompt + PLUSIEURS images (multi-pages, exercices…)

Le paramètre `image_url` est **répétable** (jusqu'à 6 images par message) :

```
GET /api/bansos?chat=Résous les exercices des deux pages&model=deepseek-v4.1-flash-1017&image_url=URL_PAGE_1&image_url=URL_PAGE_2&uid=123
```

En POST, utilisez le tableau `images` (URLs http(s) **ou** data URLs base64 —
images locales) :

```bash
curl -X POST http://localhost:8000/api/bansos -H "Content-Type: application/json" -d '{
  "chat": "Corrige les exercices des deux pages",
  "model": "deepseek-v4.1-flash-1017",
  "images": ["https://exemple.com/page1.jpg", "https://exemple.com/page2.jpg"],
  "uid": "123"
}'
```

Les images sont envoyées au modèle au format vision OpenAI (une part
`image_url` par image). La réponse inclut `images_count`. Toutes les images du
message restent dans l'historique : la conversation basée sur les images
continue via le même `uid`. Limite configurable : `MAX_IMAGES` (défaut 6).

### 3) Conversation continue avec `uid`

Le paramètre `uid` identifie la conversation. Chaque appel avec le même `uid` **ajoute** au contexte précédent (jusqu'à 10 allers-retours par défaut, configurable via `MAX_HISTORY_MESSAGES`).

```
# Tour 1
GET /api/bansos?chat=Je m'appelle Bruno&model=deepseek-v4.1-flash-1017&uid=123

# Tour 2 (le modèle se souvient du prénom)
GET /api/bansos?chat=Quel est mon prénom ?&model=deepseek-v4.1-flash-1017&uid=123
→ "Votre prénom est Bruno."
```

- `uid` différent = conversation différente
- Sans `uid` → conversation `default`
- Historique sauvegardé dans `sessions.json` (survit aux redémarrages)

---

## 📋 Paramètres

| Paramètre | Requis | Défaut | Description |
|-----------|--------|--------|-------------|
| `chat` | ✅ oui | — | Votre prompt / message |
| `model` | non | selon fournisseur | Modèle à utiliser (défauts : Bansos `deepseek-v4.1-flash-1214` ; FreeModel `deepseek-v4.1-flash-1017`) |
| `provider` | non | `bansos` | Fournisseur : `bansos` (défaut, historique) ou `freemodel` — alias direct : `/api/freemodel` |
| `uid` | non | `default` | Identifiant de conversation |
| `image_url` | non | — | URL d'image — **répétable** (multi-pages) ; http(s) ou data URL |
| `temperature` | non | `0.7` | Créativité (0.0 – 2.0) |
| `max_tokens` | non | — | Longueur max de la réponse |

### Modèles disponibles

**Bansos (fournisseur par défaut — 12 modèles) :**

```
claude-fable-5.2          claude-opus-5.5
gpt-6.3-astra             gpt-6.2-sol
gemini-4-carbon           gemini-4-neon
qwen4-max                 kimi-k3.1-pro
glm-5.4                   minimax-m4
deepseek-v4.1-flash-1017  deepseek-v4.1-flash-1214   ← défaut Bansos
```

**FreeModel — plan gratuit (6 modèles inclus — vérifiés avec une clé `fm_...`) :**

```
claude-haiku-5.5          gpt-6.2-astra
gpt-6-luna                grok-4.7
glm-5.3-flash             deepseek-v4.1-flash-1017   ← défaut (vision, rapide)
```

**Modèles qui répondent aux images (vision — 19 modèles)** dont les 5 gratuits
ci-dessus (sauf `glm-5.3-flash`, texte seul) :
`GET /api/models/images` donne la liste complète avec contexte et prix.
Si vous joignez une image à un modèle sans vision, l'API répond **400** avec la
liste des modèles vision gratuits au lieu d'appeler l'upstream.

**Tous les modèles chat FreeModel (31)** : la validation locale les accepte tous ;
avec une clé du plan gratuit, les modèles payants répondent **403**
`upgrade_required` (la clé n'est pas pénalisée). Liste complète + métadonnées :
`GET /api/models`, en direct avec vos clés : `GET /api/models?live=true`.
`GET /api/models?provider=all` combine les deux catalogues ; sans paramètre, `GET /api/models` renvoie Bansos (comportement historique).

---

## 🔧 Autres endpoints

| Endpoint | Description |
|----------|-------------|
| `GET /` | Infos + exemples |
| `GET /api/health` | Santé du service |
| `GET /api/models` | Liste des modèles (défaut : Bansos) ; `?provider=freemodel` ou `?provider=all` |
| `GET /api/models/images` | Modèles **vision** FreeModel — ceux qui répondent aux images |
| `GET /api/models?live=true` | Liste interrogée en direct chez le fournisseur choisi (`?provider=bansos|freemodel|all`) |
| `GET /api/bansos/history?uid=123` | Voir l'historique d'une conversation |
| `DELETE /api/bansos?uid=123` | Effacer l'historique d'une conversation |
| `POST /api/bansos` | Même chose en POST JSON (prompts très longs) ; champ `provider` pour choisir le fournisseur |
| `GET`/`POST /api/freemodel` | Même API avec FreeModel fixé (alias de `?provider=freemodel`) |
| `POST /api/freemodel/chunked` | Mode découpé chez FreeModel |
| `GET /docs` | Documentation Swagger interactive |

**Exemple POST (bonus) :**
```bash
curl -X POST http://localhost:8000/api/bansos \
  -H "Content-Type: application/json" \
  -d '{"chat":"Bonjour","model":"deepseek-v4.1-flash-1017","uid":"123"}'
```

---

## 🗄️ Stockage externe — Vercel KV / Upstash Redis (historique persistant)

Sur Vercel, la mémoire et le filesystem sont **éphémères** (l'historique par `uid` peut être perdu au cold start). La solution : brancher **Vercel KV** ou **Upstash Redis**. **Aucun code à écrire, aucun package à installer** — `main.py` détecte automatiquement les variables d'environnement et bascule sur Redis.

### Option A — Vercel KV (le plus simple si vous déployez sur Vercel)

> Vercel KV est propulsé par Upstash : c'est la même API REST, le code fonctionne sans changement.

1. Dashboard Vercel → votre projet → onglet **Storage** → **Create Database** → **KV**
2. Choisissez la région (ex. `eu-west-1` / `eu-central-1`) → **Create**
3. Cliquez **Connect to Project** → Vercel ajoute automatiquement les variables :
   - `KV_REST_API_URL`
   - `KV_REST_API_TOKEN`
4. Redéployez. Vérifiez : `GET /api/health` → `"storage": "redis (Vercel KV / Upstash)"`

### Option B — Upstash Redis direct (offre gratuite, marche aussi hors Vercel)

1. Créez un compte sur [upstash.com](https://upstash.com) → Console → **Create Database**
2. Région proche de vos utilisateurs (ex. `eu-west-1`) → create
3. Onglet **REST API** → copiez les deux valeurs :
   - `UPSTASH_REDIS_REST_URL`
   - `UPSTASH_REDIS_REST_TOKEN`
4. Sur Vercel : **Settings → Environment Variables** → ajoutez-les → redéployez

### Ce qui change avec Redis

| | Sans Redis (défaut) | Avec Redis |
|---|---|---|
| Persistance cold start Vercel | ❌ perdue | ✅ conservée |
| Partage entre instances serverless | ❌ | ✅ |
| Expiration des sessions | jamais | `SESSION_TTL_SECONDS` (7 jours par défaut, 0 = jamais) |
| Clé Redis | — | `bansos:session:<uid>` |

- **Panne Redis** : bascule automatique et silencieuse sur mémoire + fichier (avertissement dans les logs, aucune requête n'échoue).
- **Vérification** : `GET /api/health` affiche le backend actif ; la conversation survit à un redémarrage.
- **Effacement** : `DELETE /api/bansos?uid=123` supprime aussi la clé Redis.

### Tester Redis en local sans compte

Un mock de l'API REST Upstash est inclus (`mock_upstash.py`, test uniquement) :

```bash
python mock_upstash.py                                        # port 9001
UPSTASH_REDIS_REST_URL=http://localhost:9001 \
UPSTASH_REDIS_REST_TOKEN=local-mock-token \
uvicorn main:app --host 0.0.0.0 --port 8000
```

Puis `GET /api/health` → `"storage": "redis (Vercel KV / Upstash)"`.

### Variables d'environnement du stockage

| Variable | Requis | Description |
|----------|--------|-------------|
| `KV_REST_API_URL` + `KV_REST_API_TOKEN` | non | Vercel KV (ajoutées automatiquement par Vercel) |
| `UPSTASH_REDIS_REST_URL` + `UPSTASH_REDIS_REST_TOKEN` | non | Upstash direct (Vercel KV prend la priorité si les deux sont définis) |
| `SESSION_TTL_SECONDS` | non | Expiration des sessions Redis (défaut `604800` = 7 jours, `0` = jamais) |
| `REDIS_TIMEOUT` | non | Timeout des appels REST Redis en secondes (défaut `5`) |
| `REDIS_KEY_PREFIX` | non | Préfixe des clés (défaut `bansos:session:`) |

---

## 🔑 Rotation de clés API (multi-clés)

Deux jeux de clés cohabitent dans l'environnement — **on ne remplace pas** `BANSOS_API_KEYS`, on **ajoute** `FREEMODEL_API_KEYS` :

```bash
BANSOS_API_KEYS=sk-cle-1,sk-cle-2,sk-cle-3      # Bansos (existant, inchangé)
FREEMODEL_API_KEYS=fm-cle-1,fm-cle-2,fm-cle-3   # FreeModel (ajouté)
```

Chaque fournisseur tourne dans **son propre pool** : une clé Bansos n'est jamais envoyée à FreeModel et inversement. Si une clé est invalide, en pause ou plafonnée, l'appel bascule sur la suivante **du même fournisseur**. (`BANSOS_API_KEY` / `FREEMODEL_API_KEY` pour une seule clé de chaque côté.)

Limites : côté Bansos, la rotation répartit ≈20 RPM par clé. Côté FreeModel (plan gratuit), les limites du plan (30 RPM, 1M tokens/mois) sont au niveau du **compte** — plusieurs clés du même compte ne les multiplient pas, mais la rotation protège des clés mortes/plafonnées.

### Comportement

| Stratégie | Détail |
|-----------|--------|
| **Round-robin** | Chaque requête démarre avec la clé suivante → charge répartie entre les clés **du fournisseur choisi** |
| **Failover 429** | Clé limitée → mise en pause (durée `Retry-After` si fournie, sinon `KEY_COOLDOWN_SECONDS`, déf. 60 s) → l'appel **continue avec la clé suivante** sans erreur |
| **Failover 401/403** | Clé invalide (401), en pause ou mauvais scope (403 `key_paused`/`insufficient_scope`) → retirée du tour → l'appel continue. **403 `upgrade_required` (FreeModel)** (modèle payant avec une clé gratuite) → erreur claire immédiate, **la clé n'est pas pénalisée** |
| **Failover 402** | Clé sans quota → longue pause (`KEY_QUOTA_COOLDOWN_SECONDS`, déf. 1 h) → l'appel continue |
| **Erreurs transitoires** (503 modèle indisponible, timeout) | Retries sur la même clé (backoff), puis clé suivante si la panne persiste |
| **Toutes les clés limitées** | Pause de 5 s puis une 2e passe avant d'admettre l'échec (HTTP 429 clair) |

La continuité des conversations (`uid`) est **indépendante de la clé utilisée** :
l'historique est stocké côté wrapper, pas chez FreeModel.

### Surveillance

- `GET /api/keys` — état détaillé de chaque clé (masquée `sk-xxxx…xxxx` (Bansos) / `fm_xxxx…xxxx` (FreeModel)) :
  statut `active` / `cooldown` / `dead`, requêtes, succès, échecs, dernière erreur
- `GET /api/health` — résumé : `{"api_keys": {"count": 2, "active": 2, "cooldown": 0, "dead": 0}}`

### Sur Vercel

Ajoutez la variable **`FREEMODEL_API_KEYS`** **en plus de** `BANSOS_API_KEYS` (toutes les clés, séparées par des
virgules) dans **Settings → Environment Variables**, puis redéployez. Vérifiez
avec `GET /api/keys` (vue combinée par défaut, ou `?provider=bansos|freemodel`).

---

## ✂️ Mode DÉCOUPE — images volumineuses (anti-timeout Vercel)

Avec plusieurs images lourdes (pages d'exercices…), une seule requête upstream
peut dépasser `maxDuration` de Vercel. L'endpoint **`POST /api/bansos/chunked`**
résout cela :

1. **Une requête upstream par image** (jusqu'à 6), envoyées **en parallèle**
   (concurrence `CHUNK_CONCURRENCY`, défaut 2 — la rotation de clés absorbe)
2. Chaque partie répond plus vite (une seule image à analyser, `PART_MAX_TOKENS`)
3. **Recombinaison finale** : une requête de fusion produit UNE réponse
   cohérente et structurée (repli : concaténation si la fusion échoue)
4. Réponse en **flux NDJSON** : `meta` → `part` (dès qu'elle arrive) → `merged`

```bash
curl -N -X POST https://votre-api.vercel.app/api/bansos/chunked \
  -H "Content-Type: application/json" \
  -d '{"chat":"Résous les exercices","model":"deepseek-v4.1-flash-1017","uid":"123",
       "images":["https://…/page1.jpg","https://…/page2.jpg"]}'
```

Événements : `meta` (nb de parties) · `part` (réponse partielle) ·
`part_error` (une partie échoue — les autres continuent) · `merged`
(réponse finale + usage cumulé) · `fatal` (tout a échoué).

L'historique `uid` reçoit le texte + toutes les images + la réponse finale :
la conversation continue normalement après. `maxDuration` Vercel relevé à
**300 s** (Fluid compute) ; chaque partie a son propre timeout/retry
(`CHUNK_UPSTREAM_TIMEOUT=90`, `CHUNK_MAX_RETRIES=2`).

---

## ▲ Déploiement sur Vercel

Le projet est prêt pour Vercel (`vercel.json` + `api/index.py`).

### Méthode 1 — CLI (rapide)

```bash
cd bansos-api
npm i -g vercel
vercel          # déploiement preview
vercel --prod   # déploiement production
```

### Méthode 2 — GitHub (recommandé)

1. Poussez le dossier sur GitHub (`.gitignore` exclut `.env` et `sessions.json`)
2. Sur [vercel.com](https://vercel.com) → **Add New Project** → importez le repo
3. Dans **Settings → Environment Variables**, ajoutez :
   - `BANSOS_API_KEY`/`BANSOS_API_KEYS` = vos clés Bansos (existant)
   - `FREEMODEL_API_KEY`/`FREEMODEL_API_KEYS` = vos clés FreeModel `fm_...` (ajouté — les deux cohabitent)
   - (optionnel) `BANSOS_BASE_URL`, `FREEMODEL_BASE_URL`, `DEFAULT_MODEL`, `DEFAULT_FREEMODEL_MODEL`, `MAX_HISTORY_MESSAGES`, `UPSTREAM_TIMEOUT`, `MAX_RETRIES`
4. Déployez

### Ce que fait `vercel.json`

| Clé | Rôle |
|-----|------|
| `functions.api/index.py.maxDuration = 300` | Jusqu'à 300 s par requête (Fluid compute) |
| `rewrites: /(.)` → `/api/index` | Toutes les URLs (`/api/bansos`, `/docs`, …) sont servies par l'app FastAPI |
| `headers` | `Cache-Control: no-store` sur `/api/*` (pas de cache des réponses de chat) |

### Notes Vercel importantes

- **`api/index.py`** est le point d'entrée : il importe simplement `app` depuis `main.py`. Modifiez toujours la logique dans `main.py`.
- **Historique** : sur Vercel le filesystem est éphémère. Pour une continuité de conversation garantie, branchez **Vercel KV ou Upstash Redis** — voir la section [🗄️ Stockage externe](#️-stockage-externe--vercel-kv--upstash-redis-historique-persistant) ci-dessus (détection automatique, aucun code à écrire).
- **`.env` n'est pas déployé** : configurez `BANSOS_API_KEYS` **et** `FREEMODEL_API_KEYS` dans le dashboard Vercel (**Settings → Environment Variables**). Sans clé pour le fournisseur demandé, l'API répond avec une erreur explicite. La clé n'est jamais codée en dur dans le code.
- **L'URL finale** sera `https://votre-projet.vercel.app/api/bansos?chat=...&model=...&uid=123`

---

## 🐍 Exemple Python

```python
import requests

r = requests.get("http://localhost:8000/api/bansos", params={
    "chat": "Bonjour comment ça va ?",
    "model": "deepseek-v4.1-flash-1017",
    "uid": "123",
}, timeout=120)
print(r.json()["reply"])

# Même chose chez FreeModel (2e fournisseur, même endpoint via provider=)
r = requests.get("http://localhost:8000/api/bansos", params={
    "chat": "Bonjour comment ça va ?",
    "provider": "freemodel",
    "model": "deepseek-v4.1-flash-1017",
    "uid": "123",
}, timeout=120)
print(r.json()["reply"])

# Avec image
r = requests.get("http://localhost:8000/api/bansos", params={
    "chat": "Décrivez bien cette photo",
    "model": "deepseek-v4.1-flash-1017",
    "image_url": "https://picsum.photos/id/1015/400/300",
    "uid": "123",
}, timeout=120)
print(r.json()["reply"])
```

---

## ⚠️ Notes importantes

1. **Lenteur variable selon le fournisseur** : de quelques secondes à quelques dizaines de secondes selon le modèle (les modèles raisonnement sont plus lents). Timeout client recommandé : **120 s**.
2. **Erreurs 503 transitoires** : gérées automatiquement par retry (4 tentatives, backoff 2s → 4s → 8s → 16s), puis clé suivante.
3. **Rate limits** : Bansos ≈ 20 RPM par clé (la rotation répartit). FreeModel (plan gratuit) = 30 RPM et 3 requêtes simultanées au niveau du **compte** — gardez un parallélisme modéré (mode découpé : défaut 2). Les 429 sont absorbés par le cooldown + la rotation des deux côtés.
4. **Overhead tokens** : variable selon le modèle (scaffold système injecté, souvent en cache prompt) — surveillez le champ `usage` des réponses et `GET /api/keys`.
5. **GET + URL longue** : pour des prompts très longs (> ~2000 caractères), utilisez le `POST /api/bansos`.
6. **Sécurité** : ne publiez jamais vos `BANSOS_API_KEYS` ni `FREEMODEL_API_KEYS`. Si une fuit, révoquez-la/régénérez-la (FreeModel : Dashboard → API keys, révocation immédiate ; Bansos : via votre fournisseur).
7. **Encodage** : les accents (`é`, `ç`, `?`) doivent être encodés en URL (`%C3%A9`, `%C3%A7`, `%3F`) — `curl` et `requests` le font automatiquement si vous passez les paramètres en `params`.

---

## 🧪 Tester les endpoints

Suite de tests complète (santé, clés, modèles des deux fournisseurs, chat Bansos/FreeModel, historique, images, validations, mode découpé) — aucun secret côté client, les clés restent dans l'environnement du serveur :

```bash
# Serveur local :
uvicorn main:app --host 0.0.0.0 --port 8000
python3 test_endpoints.py

# API déployée :
BASE_URL=https://votre-api.vercel.app python3 test_endpoints.py

# Variantes : --skip-live / --skip-chunked / --skip-paid
```

Résultat attendu : une ligne par endpoint (`[PASS]`/`[FAIL]`/`[SKIP]` si un fournisseur n'a pas de clé configurée) et un résumé final ; code de sortie 1 si au moins un échec.

Tests rapides en `curl` :

```bash
API=https://votre-api.vercel.app   # ou http://localhost:8000 en local

curl -s $API/api/health
curl -s "$API/api/models?provider=freemodel"
curl -s "$API/api/models/images"
curl -s "$API/api/keys"
curl -s "$API/api/bansos?chat=Bonjour&model=deepseek-v4.1-flash-1214&uid=123"
curl -s "$API/api/freemodel?chat=Bonjour&model=deepseek-v4.1-flash-1017&uid=123"
curl -s "$API/api/bansos?provider=freemodel&chat=Décris cette photo&model=deepseek-v4.1-flash-1017&image_url=https://exemple.com/photo.jpg&uid=123"
```

---

## 📁 Structure

```
bansos-api/
├── main.py           # Application FastAPI (Bansos + FreeModel)
├── models_catalog.py # Catalogue FreeModel (31 chat, 19 vision, 6 gratuits)
├── test_endpoints.py # Suite de tests des endpoints (Bansos + FreeModel)
├── api/index.py      # Point d'entrée Vercel
├── vercel.json       # Config de déploiement Vercel
├── requirements.txt
├── .env              # Votre clé API (ne pas partager)
├── .env.example
├── mock_upstash.py   # Mock Upstash REST — tests locaux uniquement
├── sessions.json     # Historique local (généré)
└── README.md
```
