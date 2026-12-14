"""
Script d'indexation : génère le vecteur Gemini (texte + photo) des produits
et le stocke dans la colonne `embedding` de la table `products`.

L'API le fait déjà toute seule (à la création / modification d'un produit
et au démarrage pour les produits manquants). Ce script sert à tout
recalculer à la main.

Usage :
    python index_embeddings.py          # seulement les produits sans vecteur
    python index_embeddings.py --all    # tous les produits
"""
import logging
import sys

import embeddings

if __name__ == "__main__":
    if not embeddings.is_enabled():
        raise SystemExit("La variable d'environnement GEMINI_API_KEY n'est pas définie.")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    count = embeddings.index_missing_products(all_products="--all" in sys.argv)
    print(f"✅ {count} produit(s) indexé(s).")
