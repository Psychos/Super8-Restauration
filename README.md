# Restauration Super 8

Outil Windows pour restaurer des films Super 8 numérisés : nettoyage des poussières et du grain,
couleurs, stabilisation, 60 images/s, coupe des amorces. Aucun détail n'est inventé.

- `interface.py` : la fenêtre (liste de films, options, aperçu, teintes par scène).
- `moteur.py` : l'analyse et le rendu.
- `rife/` : interpolation RIFE 4.25 pour le 60 i/s (licence MIT, Practical-RIFE).

Il faut Python 3.11 dans `.venv`, une carte graphique compatible DirectX 12 (sans elle, très lent), `ffmpeg` dans le PATH et `requirements.txt`.
Lancement : `Restauration Super 8.bat`.

- `photo.py` : une photo nette tirée de plusieurs images voisines du film.
- `envoi.py` : version allégée et envoi vers un serveur personnel (bouton visible seulement si
  `%APPDATA%\Super8\site.json` existe).
