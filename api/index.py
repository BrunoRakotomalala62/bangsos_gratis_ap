"""Point d'entrée Vercel — expose l'app FastAPI définie dans main.py.

Vercel (@vercel/python) recherche la variable ASGI `app` dans ce fichier.
"""

import os
import sys

# Ajoute la racine du projet au sys.path pour que `import main` fonctionne
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from main import app  # noqa: E402, F401

# Alias optionnel (compatibilité certains runtimes)
handler = app  # noqa: F841
