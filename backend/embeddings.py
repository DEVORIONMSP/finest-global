"""
Recherche sémantique : fonctions Gemini partagées.

- describe_image()   : décrit une photo de produit en texte (Gemini vision)
- embed_text()       : transforme un texte en vecteur (768 dimensions)
- index_product()    : calcule et enregistre le vecteur d'un produit
- index_missing_products() : indexe tous les produits qui n'ont pas encore de vecteur

Le vecteur d'un produit est calculé à partir de son nom, sa description,
sa catégorie, sa couleur ET d'une description de sa photo. Ainsi, une
recherche par image compare « description de la photo cherchée » avec
« description de la photo du produit ».
"""
import logging
import os
import threading
import urllib.request
from pathlib import Path
from typing import List, Optional

from google import genai
from google.genai import types
from sqlalchemy import text

# Enfant du logger d’uvicorn : les messages apparaissent dans les logs Render
logger = logging.getLogger("uvicorn.error").getChild("embeddings")

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

# Modèles essayés dans l'ordre pour décrire une image.
# Le premier qui répond est mémorisé : les recherches suivantes ne perdent
# plus de temps à réessayer un modèle indisponible.
GEMINI_VISION_MODELS = [
    m.strip()
    for m in os.environ.get(
        "GEMINI_VISION_MODEL", "gemini-3.8-flash,gemini-2.5-flash"
    ).split(",")
    if m.strip()
]
_working_vision_model: Optional[str] = None

# Modèle d'embedding : le même pour les produits et pour les recherches.
GEMINI_EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIM = 768

# Taille maximale d'une photo téléchargée pour l'indexation (10 Mo)
MAX_PHOTO_BYTES = 10 * 1024 * 1024

BACKEND_DIR = Path(__file__).resolve().parent

_index_lock = threading.Lock()


def is_enabled() -> bool:
    return gemini_client is not None


# ============================================================
# GEMINI : DESCRIPTION D'IMAGE ET VECTORISATION
# ============================================================

def describe_image(image_bytes: bytes, mime_type: str, user_hint: str = "") -> str:
    """Décrit le produit visible sur une image en 1 à 2 phrases (synchrone)."""
    global _working_vision_model

    prompt = (
        "Tu aides à retrouver des produits dans une marketplace. "
        "Décris précisément le produit principal visible sur cette image en 1 à 2 phrases courtes, "
        "en français : nom du produit, catégorie, couleur, matière, style. "
        "Réponds uniquement avec la description, sans introduction."
    )
    if user_hint:
        prompt += f" Indication supplémentaire de l'utilisateur : {user_hint}"

    models = GEMINI_VISION_MODELS
    if _working_vision_model:
        models = [_working_vision_model] + [m for m in models if m != _working_vision_model]

    last_error = None
    for model_name in models:
        try:
            response = gemini_client.models.generate_content(
                model=model_name,
                contents=[
                    types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                    prompt,
                ],
            )
            _working_vision_model = model_name
            return (response.text or "").strip()
        except Exception as e:
            message = str(e)
            # Modèle retiré / introuvable → on essaie le suivant
            if "404" in message or "NOT_FOUND" in message:
                last_error = e
                continue
            raise

    raise last_error or RuntimeError("Aucun modèle de description d'image disponible.")


def embed_text(content: str, task_type: str = "RETRIEVAL_QUERY") -> List[float]:
    """Vectorise un texte (synchrone)."""
    result = gemini_client.models.embed_content(
        model=GEMINI_EMBEDDING_MODEL,
        contents=content,
        config=types.EmbedContentConfig(
            task_type=task_type,
            output_dimensionality=EMBEDDING_DIM,
        ),
    )
    return result.embeddings[0].values


def to_pgvector(vector: List[float]) -> str:
    return "[" + ",".join(str(x) for x in vector) + "]"


# ============================================================
# INDEXATION D'UN PRODUIT
# ============================================================

def _guess_mime(path: str) -> str:
    ext = path.lower().rsplit(".", 1)[-1] if "." in path else ""
    return {
        "png": "image/png",
        "webp": "image/webp",
        "gif": "image/gif",
        "heic": "image/heic",
    }.get(ext, "image/jpeg")


def _load_photo(photo_url: str):
    """Renvoie (octets, type MIME) de la photo d'un produit, ou None."""
    if not photo_url:
        return None
    try:
        if photo_url.startswith(("http://", "https://")):
            req = urllib.request.Request(photo_url, headers={"User-Agent": "finest-global-indexer"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read(MAX_PHOTO_BYTES + 1)
                if len(data) > MAX_PHOTO_BYTES:
                    return None
                mime = resp.headers.get_content_type()
                if not mime.startswith("image/"):
                    mime = _guess_mime(photo_url)
                return data, mime
        # Fichier local (ex : /uploads/products/xxx.jpg)
        local = (BACKEND_DIR / photo_url.lstrip("/")).resolve()
        if BACKEND_DIR in local.parents and local.is_file():
            return local.read_bytes(), _guess_mime(str(local))
    except Exception as e:
        logger.warning("Photo illisible (%s) : %s", photo_url, e)
    return None


def build_product_text(product, photo_description: Optional[str] = None) -> str:
    parts = [
        f"Produit: {product.name}.",
        f"Description: {product.description or 'aucune'}.",
        f"Catégorie: {product.category or 'non classé'}.",
        f"Couleur: {product.color or 'non spécifiée'}.",
    ]
    if photo_description:
        parts.append(f"Photo: {photo_description}")
    return " ".join(parts)


def compute_product_embedding(product) -> List[float]:
    """Calcule le vecteur d'un produit (texte + description de sa photo)."""
    photo_description = None
    photo = _load_photo(product.photo_url)
    if photo:
        try:
            photo_description = describe_image(*photo)
        except Exception as e:
            # Sans description de photo, on indexe quand même le texte
            logger.warning("Description de la photo impossible (produit %s) : %s", product.id, e)
    return embed_text(build_product_text(product, photo_description), task_type="RETRIEVAL_DOCUMENT")


def index_product(product_id: int) -> bool:
    """
    Calcule et enregistre le vecteur d'un produit.
    Ouvre sa propre session : peut tourner en tâche de fond après la réponse HTTP.
    """
    if not is_enabled():
        return False

    from database import SessionLocal
    from models import Product

    db = SessionLocal()
    try:
        product = db.query(Product).filter(Product.id == product_id).first()
        if not product:
            return False
        vector = compute_product_embedding(product)
        db.execute(
            text("UPDATE products SET embedding = CAST(:vec AS vector) WHERE id = :id"),
            {"vec": to_pgvector(vector), "id": product_id},
        )
        db.commit()
        logger.info("Produit %s indexé pour la recherche sémantique.", product_id)
        return True
    except Exception as e:
        db.rollback()
        logger.error("Indexation du produit %s impossible : %s", product_id, e)
        return False
    finally:
        db.close()


def index_missing_products(all_products: bool = False) -> int:
    """Indexe les produits sans vecteur (ou tous si all_products=True)."""
    if not is_enabled():
        logger.warning("GEMINI_API_KEY absente : indexation sémantique désactivée.")
        return 0

    # Un seul passage à la fois (démarrage + script manuel)
    if not _index_lock.acquire(blocking=False):
        return 0
    try:
        from database import SessionLocal

        db = SessionLocal()
        try:
            where = "" if all_products else "WHERE embedding IS NULL"
            ids = [row[0] for row in db.execute(text(f"SELECT id FROM products {where} ORDER BY id"))]
        finally:
            db.close()

        count = sum(1 for pid in ids if index_product(pid))
        if ids:
            logger.info("%d/%d produit(s) indexé(s).", count, len(ids))
        return count
    finally:
        _index_lock.release()


def start_background_indexing() -> None:
    """
    Lance l'indexation sans bloquer le démarrage.
    Par défaut : seulement les produits sans vecteur.
    Avec SEMANTIC_REINDEX_ALL=1 : tous les produits (à retirer ensuite,
    sinon chaque redémarrage refait tous les appels Gemini).
    """
    reindex_all = os.environ.get("SEMANTIC_REINDEX_ALL", "").lower() in ("1", "true", "yes")
    threading.Thread(
        target=index_missing_products,
        kwargs={"all_products": reindex_all},
        daemon=True,
        name="embedding-indexer",
    ).start()
