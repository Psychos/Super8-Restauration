"""Moteur de restauration Super 8.

Deux passes :
  1. analyse (rapide, basse résolution) : mouvement image a image, coupes de scene,
     images parasites (amorces, flashs, images blanches), statistiques de couleur et
     de luminosite. Le resultat est garde en cache (une seule analyse par film).
  2. rendu : poussieres + grain (temporel, compense en mouvement), couleurs, teinte
     par scene, stabilisation, redimensionnement, encodage.

Le film complet est encode en morceaux d'environ 3 minutes dans un dossier
« <nom> - Restauré.partiel » : apres une coupure (mise a jour Windows, arret), la
restauration reprend au dernier morceau termine. A la fin, les morceaux sont
assembles sans reencodage.
"""
import hashlib
import json
import os
import pickle
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, fields, replace

import cv2
import numpy as np

VERSION_ANALYSE = 9
VERSION_RENDU = 7

# Les noms sont ceux affiches dans la fenetre (hauteur de sortie, None = originale).
RESOLUTIONS = {
    "Originale": None,
    "1440p (2K)": 1440,
    "2160p (4K)": 2160,
}
NETTOYAGE = {"Doux": 0, "Normal": 1, "Fort": 2}
RAYON = 4   # debruitage : images prises de chaque cote de la courante (fenetre de 9)
FORMATS = {
    "Standard (conseillé)": ["-c:v", "libx264", "-preset", "slow", "-crf", "15"],
    "Qualité maximale (gros fichier)": ["-c:v", "libx264", "-preset", "slow", "-crf", "10"],
    "Compacte": ["-c:v", "libx264", "-preset", "slow", "-crf", "20"],
    "Compacte H.265 (petit fichier)": ["-c:v", "libx265", "-preset", "medium", "-crf", "20",
                                       "-x265-params", "log-level=error", "-tag:v", "hvc1"],
}
# Poids du fichier de sortie, en bits par pixel et par image source (mesure sur les 8 films : 0,35 a 0,5)
POIDS = {"Qualité maximale (gros fichier)": 1.2, "Compacte": 0.3, "Compacte H.265 (petit fichier)": 0.25}
DUREE_MORCEAU = 180   # secondes de film source par morceau


@dataclass
class Options:
    resolution: str = "Originale"
    nettoyage: str = "Normal"
    couleurs: bool = True
    stabiliser: bool = True
    vitesse_origine: bool = False   # 18 i/s au lieu des 20 du scanner
    fps60: bool = False
    rebuts: bool = True             # couper amorces, flashs, images blanches
    format: str = "Standard (conseillé)"
    teintes: list = None            # [(image de debut de scene, -5..+5)], froid <-> chaud
    debut: float = 0.0              # secondes
    duree: float | None = None      # None = tout le film


@dataclass
class Analyse:
    fps: float
    w: int
    h: int
    n: int
    offset: int = 0                            # index (dans le fichier) de la 1re image analysee
    coupes: set = field(default_factory=set)   # indices i ou un nouveau segment commence
    correction: np.ndarray = None              # (n, 2) decalage a appliquer pour stabiliser
    cadre_stab: tuple = None                   # (zoom, centre) avec stabilisation
    cadre_fixe: tuple = None                   # (zoom, centre) sans stabilisation
    lut: np.ndarray = None                     # (n, 3, 256) uint8
    gain: np.ndarray = None                    # deflicker par image
    rebut: np.ndarray = None                   # (n,) bool : image parasite
    scenes: list = None                        # [{"debut": i, "img": i, "jpeg": bytes}] (indices relatifs)


def options_depuis(d):
    """Options relues d'un fichier : un champ inconnu (autre version du logiciel) est ignore."""
    connus = {f.name for f in fields(Options)}
    return Options(**{k: v for k, v in (d or {}).items() if k in connus})


def _ffmpeg():
    """Version installee avec le logiciel (dossier voisin), sinon celle du systeme."""
    local = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ffmpeg", "ffmpeg.exe")
    return local if os.path.exists(local) else "ffmpeg"


_SANS_FENETRE = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def dossier_app(*sous):
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    d = os.path.join(base, "Super8", *sous)
    os.makedirs(d, exist_ok=True)
    return d


def journal(txt):
    try:
        with open(os.path.join(dossier_app(), "journal.txt"), "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + txt + "\n")
    except OSError:
        pass


def nom_libre(sortie):
    """sortie, ou « sortie (2) »… si le fichier existant est ouvert dans un lecteur video."""
    base, ext = os.path.splitext(sortie)
    for k in range(1, 20):
        f = sortie if k == 1 else f"{base} ({k}){ext}"
        try:
            if os.path.exists(f):
                os.rename(f, f)          # refuse par Windows si le fichier est ouvert
            return f
        except OSError:
            continue
    return sortie


def _lire(path, debut_img, n_max):
    cap = cv2.VideoCapture(path)
    if debut_img > 0:
        cap.set(cv2.CAP_PROP_POS_FRAMES, debut_img)
    i = 0
    while n_max is None or i < n_max:
        ok, f = cap.read()
        if not ok:
            break
        yield f
        i += 1
    cap.release()


def infos(path):
    cap = cv2.VideoCapture(path)
    fps = cap.get(cv2.CAP_PROP_FPS) or 20.0
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    cap.release()
    return fps, n, w, h


def image_a(path, t, largeur=320):
    """Une image du film a l'instant t (s), reduite, pour l'apercu de la fenetre."""
    cap = cv2.VideoCapture(path)
    fps = cap.get(cv2.CAP_PROP_FPS) or 20.0
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(round(t * fps)))
    ok, f = cap.read()
    cap.release()
    if not ok:
        return None
    return cv2.resize(f, (largeur, int(f.shape[0] * largeur / f.shape[1])), interpolation=cv2.INTER_AREA)


# ---------------------------------------------------------------- passe 1

def _lisser(x, sigma):
    if len(x) < 3:
        return x.copy()
    r = int(3 * sigma)
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    k /= k.sum()
    return np.convolve(np.pad(x, r, mode="edge"), k, "valid")


def _par_scene(valeurs, coupes, fn):
    """Applique fn sur chaque segment entre deux coupes."""
    out = np.empty_like(valeurs)
    bornes = sorted(set([0, len(valeurs)]) | {c for c in coupes if 0 < c < len(valeurs)})
    for a, b in zip(bornes[:-1], bornes[1:]):
        out[a:b] = fn(valeurs[a:b])
    return out


def _lut_couleur(stats, force=1.0):
    """stats : (3, 3) percentiles bas / median / haut par canal BGR -> LUT (3, 256)."""
    lo, med, hi = stats[:, 0], stats[:, 1], stats[:, 2]
    x = np.arange(256, dtype=np.float32)
    luts = []
    # mediane cible commune : on neutralise la dominante (en partie seulement,
    # pour ne pas tuer une lumiere de coucher de soleil ou une tente orange)
    norm = (med - lo) / np.maximum(hi - lo, 1)
    cible = float(np.clip(np.mean(norm), 0.05, 0.95))   # scene noire : pas de log(0)
    for c in range(3):
        y = np.clip((x - lo[c]) / max(hi[c] - lo[c], 1), 0, 1)
        # gamma qui amene la mediane du canal vers la cible commune
        m = float(np.clip(norm[c], 0.05, 0.95))
        g = np.log(cible) / np.log(m)
        g = 1 + (np.clip(g, 0.7, 1.4) - 1) * 0.35 * force
        y = y ** g
        y = 6 + y * (249 - 6)
        luts.append(np.clip(y, 0, 255).astype(np.uint8))
    return np.stack(luts)


def _mouvement(a, b, masque):
    """Decalage (dx, dy) de b par rapport a a, par suivi de points + RANSAC ; None si peu fiable.
    Plus sur que la correlation de phase : un motif fixe du scanner ne l'attire pas vers 0."""
    pts = cv2.goodFeaturesToTrack(a, 300, 0.01, 8, mask=masque, blockSize=7)
    if pts is None or len(pts) < 20:
        return None
    p2, st, _ = cv2.calcOpticalFlowPyrLK(a, b, pts, None, winSize=(21, 21), maxLevel=3)
    ok = st.ravel() == 1
    if ok.sum() < 20:
        return None
    M, inl = cv2.estimateAffinePartial2D(pts[ok], p2[ok], method=cv2.RANSAC,
                                         ransacReprojThreshold=1.5)
    if M is None or inl.sum() < 20:
        return None
    return float(M[0, 2]), float(M[1, 2])


def _barres(g):
    """Traits noirs entre deux images de la pellicule, visibles en haut et/ou en bas du scan.
    Renvoie (derniere ligne du trait du haut, premiere ligne du trait du bas), None si absent."""
    sh, sw = g.shape
    prof = np.median(g[:, sw // 10:-sw // 10], axis=1)
    ref = float(np.median(prof))
    if ref < 40:                      # scene sombre : on ne devine pas
        return None, None
    s = prof < ref * 0.35
    haut = bas = None
    for y in range(int(sh * 0.8), sh):
        if s[y] and s[min(y + 1, sh - 1)] and not s[y - 3] and prof[y - 3] > ref * 0.5:
            bas = y
            break
    for y in range(int(sh * 0.2), 0, -1):
        if s[y] and s[y - 1] and not s[y + 3] and prof[y + 3] > ref * 0.5:
            haut = y
            break
    return haut, bas


def _suites(masque):
    """Plages (debut, fin incluse) des valeurs vraies."""
    idx = np.where(masque)[0]
    out = []
    if not len(idx):
        return out
    a = p = int(idx[0])
    for i in idx[1:]:
        i = int(i)
        if i != p + 1:
            out.append((a, p))
            a = i
        p = i
    out.append((a, p))
    return out


def _rebuts(m, s, fps, bord_debut=True, bord_fin=True):
    """Images parasites d'apres la luminosite (m) et le contraste (s) de chaque image
    (gris 160x120, bords exclus) : amorce et fin de bobine, images blanches ou noires,
    flash isole, image de transition collee a un rebut.
    Un ciel gris est peu contraste lui aussi : une image unie n'est retiree que si elle
    tranche avec ses voisines, touche le debut / la fin du film, ou prolonge un rebut
    (et alors seulement si elle est franchement unie : contraste moyen < 5)."""
    n = len(m)
    r = np.zeros(n, bool)
    bord = int(2 * fps)
    unie = (s < 4.5) | ((m < 20) & (s < 10))
    for a, b in _suites(unie):
        v = np.concatenate([m[max(0, a - 5):a], m[b + 1:b + 6]])
        au_bord = (bord_debut and a < bord) or (bord_fin and b >= n - bord)
        if au_bord or not len(v) or abs(m[a:b + 1].mean() - np.median(v)) > 25:
            r[a:b + 1] = True
    for a, b in _suites(s < 9):      # amorce grise tachee qui ouvre ou ferme la bobine
        if (bord_debut and a == 0) or (bord_fin and b == n - 1):
            r[a:b + 1] = True
    for i in range(1, n - 1):        # flash isole (surexposition d'une image)
        if m[i] - m[i - 1] > 40 and m[i] - np.median(m[i + 1:i + 4]) > 40:
            r[i] = True
    for _ in range(2):               # image de transition a cote d'un rebut
        e = r.copy()
        for i in np.where(r)[0]:
            for j, k in ((i - 1, i - 2), (i + 1, i + 2)):
                if 0 <= j < n and 0 <= k < n and not r[j] and abs(m[j] - m[k]) > 30:
                    e[j] = True
        r = e
    base = r.copy()                  # image unie grise (amorce vide) collee a un rebut :
    for a, b in _suites((s < 6) & (m >= 20)):   # un ciel gris reste plus contraste (s ~5,5)
        if s[a:b + 1].mean() < 5 and base[max(0, a - 3):min(n, b + 4)].any():
            r[a:b + 1] = True
    for a, b in _suites(~r):         # petits trous dans une amorce
        if a > 0 and b < n - 1 and b - a < 8 and ((s[a:b + 1] < 9).all()
                or b - a < 2
                or (r[max(0, a - 10):a].all() and r[b + 1:b + 11].all() and b + 10 < n and a >= 10)):
            r[a:b + 1] = True               # (ou bribe de < 0,4 s entre deux longs rebuts)
    return r


def analyser(path, opt: Options, progres=None):
    fps, n_total, w, h = infos(path)
    offset = int(round(opt.debut * fps))
    n = n_total - offset
    if opt.duree:
        n = min(n, int(opt.duree * fps))
    if n <= 0 or w <= 0 or h <= 0:
        raise RuntimeError("Impossible de lire cette vidéo (fichier abîmé ou format inconnu).")
    sw = 480
    sh = int(h * sw / w)
    win = cv2.createHanningWindow((sw, sh), cv2.CV_32F)

    dep = np.zeros((n, 2), np.float32)
    b_haut = np.full(n, np.nan, np.float32)
    b_bas = np.full(n, np.nan, np.float32)
    # suivi de points hors des bords (traits entre images, bords du scan)
    masque = np.zeros((sh, sw), np.uint8)
    masque[int(sh * .06):int(sh * .86), int(sw * .04):int(sw * .96)] = 255
    hist_prev, g_prev, u_prev, petit_prev = None, None, None, None
    coupes = {0}
    stats = np.zeros((n, 3, 3), np.float32)
    lum = np.zeros(n, np.float32)
    lm = np.zeros((n, 2), np.float32)            # luminosite / contraste pour les rebuts
    vign = {}                                    # coupe -> (index image, jpeg)
    attente = 0                                  # coupe qui attend sa vignette
    k = 0
    for i, f in enumerate(_lire(path, offset, n)):
        petit = cv2.resize(f, (sw, sh), interpolation=cv2.INTER_AREA)
        u = cv2.cvtColor(petit, cv2.COLOR_BGR2GRAY)
        g = u.astype(np.float32)
        t = cv2.resize(u, (160, 120), interpolation=cv2.INTER_AREA)[10:-10, 10:-10].astype(np.float32)
        lm[i] = (t.mean(), t.std())
        hist = cv2.calcHist([petit], [0, 1, 2], None, [8, 8, 8], [0, 256] * 3)
        cv2.normalize(hist, hist)
        hb = _barres(u)
        b_haut[i] = np.nan if hb[0] is None else hb[0]
        b_bas[i] = np.nan if hb[1] is None else hb[1]
        if g_prev is not None:
            (dx, dy), rep = cv2.phaseCorrelate(g_prev, g, win)
            diff = cv2.compareHist(hist_prev, hist, cv2.HISTCMP_BHATTACHARYYA)
            if diff > 0.45 or (rep < 0.03 and diff > 0.25):
                coupes.add(i)
                if attente is not None:          # scene tres courte : sa derniere image
                    vign[attente] = (i - 1, _jpeg(petit_prev))
                attente = i
            else:
                m = _mouvement(u_prev, u, masque)
                if m is not None:
                    dx, dy = m
                elif rep < 0.1:          # ni points fiables ni correlation nette : on ne bouge pas
                    dx = dy = 0.0
                dep[i] = (dx * w / sw, dy * h / sh)
        if attente is not None and i == attente + 15:
            vign[attente] = (i, _jpeg(petit))
            attente = None
        hist_prev, g_prev, u_prev, petit_prev = hist, g, u, petit
        # couleur : on ignore 4 % de bord (vignettage, bords du scan)
        b = int(sw * 0.04)
        zone = petit[b:-b, b:-b].reshape(-1, 3).astype(np.float32)
        stats[i] = np.percentile(zone, [0.7, 50, 99.6], axis=0).T
        lum[i] = g.mean()
        k = i + 1
        if progres and i % 25 == 0:
            progres("Analyse", i / n)
    if attente is not None and petit_prev is not None:
        vign[attente] = (k - 1, _jpeg(petit_prev))
    # lecture interrompue (disque debranche, fichier tronque) : surtout ne pas garder en
    # cache l'analyse d'un bout de film, il serait ensuite restaure incomplet sans un mot
    if k < n * 0.98 - 5:
        raise RuntimeError(f"La lecture de la vidéo s'est arrêtée à l'image {k} sur {n}.")
    n = k
    dep, stats, lum, lm = dep[:n], stats[:n], lum[:n], lm[:n]
    b_haut, b_bas = b_haut[:n], b_bas[:n]
    coupes = {c for c in coupes if c < n}
    vraies_coupes = set(coupes)

    # --- images parasites : chaque plage devient un segment a part (elle ne pollue
    # ni le lissage des couleurs ni la stabilisation des images voisines)
    rebut = _rebuts(lm[:, 0], lm[:, 1], fps, bord_debut=offset == 0,
                    bord_fin=offset + n >= n_total - 1)
    for a, b in _suites(rebut):
        coupes.add(a)
        if b + 1 < n:
            coupes.add(b + 1)

    # --- stabilisation : trajectoire cumulee, lissee par scene, on corrige l'ecart
    traj = np.cumsum(dep, axis=0)
    corr = np.zeros_like(traj)
    for j in range(2):
        lisse = _par_scene(traj[:, j], coupes, lambda s: _lisser(s, sigma=fps * 0.35))
        corr[:, j] = lisse - traj[:, j]
    # un ecart enorme = analyse ratee (image sans texture) : on ne force pas
    corr = np.clip(corr, -0.05 * w, 0.05 * w)
    ok = ~rebut if (~rebut).sum() > 10 else np.ones(n, bool)
    cadre_stab = _cadre(corr[ok], b_haut[ok], b_bas[ok], w, h, h / sh)
    cadre_fixe = _cadre(np.zeros_like(corr[ok]), b_haut[ok], b_bas[ok], w, h, h / sh)

    # --- couleurs : statistiques lissees par scene (pas de scintillement de teinte)
    st = stats.copy()
    for a in range(3):
        for b in range(3):
            st[:, a, b] = _par_scene(st[:, a, b], coupes, lambda s: _lisser(s, fps * 1.5))
    # bornes de chaque canal rapprochees a moitie des bornes communes : le colorant
    # passe (rouge) est repare, sans pousser le ciel et la mer vers le violet
    for j in (0, 2):
        st[:, :, j] = 0.5 * st[:, :, j] + 0.5 * st[:, :, j].mean(1, keepdims=True)
    luts = np.stack([_lut_couleur(st[i]) for i in range(n)]) if n else None
    # --- deflicker : la luminosite moyenne suit sa version lissee
    lum_l = _par_scene(lum, coupes, lambda s: _lisser(s, fps * 0.5))
    gain = np.clip(lum_l / np.maximum(lum, 1), 0.85, 1.18)

    scenes = _scenes(vraies_coupes, rebut, vign, n, fps)
    _vignettes_propres(path, offset, scenes, rebut, n, (sw, sh))
    return Analyse(fps=fps, w=w, h=h, n=n, offset=offset, coupes=coupes, correction=corr,
                   cadre_stab=cadre_stab, cadre_fixe=cadre_fixe, lut=luts, gain=gain,
                   rebut=rebut, scenes=scenes)


def _scenes(coupes, rebut, vign, n, fps):
    """Scenes montrees a l'utilisateur : une par vraie coupe, debutant a la premiere image
    gardee ; les scenes de moins d'une seconde rejoignent la precedente."""
    garde = np.where(~rebut)[0]
    if not len(garde):
        garde = np.arange(n)
    brut = []
    for c in sorted(coupes):
        p = int(np.searchsorted(garde, c))
        if p >= len(garde):
            continue
        d = int(garde[p])
        if brut and d <= brut[-1][0]:
            continue
        brut.append((d, c))
    out = []
    for idx, (d, c) in enumerate(brut):
        fin = brut[idx + 1][0] if idx + 1 < len(brut) else n
        if out and (fin - d) < fps:
            continue
        img_i, jpeg = vign.get(c, (min(d + 15, fin - 1), None))
        out.append({"debut": d, "img": int(img_i), "jpeg": jpeg})
    return out


def _vignettes_propres(path, offset, scenes, rebut, n, taille):
    """Une vignette prise pendant l'analyse peut tomber sur un rebut (flash, amorce) ou
    avant le debut de la scene : on relit alors une image gardee de la scene dans le film."""
    cap = None
    for k, sc in enumerate(scenes):
        fin = scenes[k + 1]["debut"] if k + 1 < len(scenes) else n
        i = sc["img"]
        if sc["jpeg"] is not None and sc["debut"] <= i < fin and not rebut[i]:
            continue
        g = [j for j in range(sc["debut"], fin) if not rebut[j]] or [sc["debut"]]
        j = g[min(15, len(g) - 1)]
        if cap is None:
            cap = cv2.VideoCapture(path)
        cap.set(cv2.CAP_PROP_POS_FRAMES, offset + j)
        ok, f = cap.read()
        if ok:
            sc["img"], sc["jpeg"] = int(j), _jpeg(cv2.resize(f, taille, interpolation=cv2.INTER_AREA))
    if cap is not None:
        cap.release()


def _jpeg(img):
    return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tobytes()


def _cadre(corr, b_haut, b_bas, w, h, echelle):
    """Plus grand cadre au format de l'image, sans bord vide malgre la stabilisation
    et sans les traits noirs entre images. Renvoie (zoom, centre)."""
    g = float(np.percentile(np.maximum(corr[:, 0], 0), 98))
    d = w + float(np.percentile(np.minimum(corr[:, 0], 0), 2))
    t = float(np.percentile(np.maximum(corr[:, 1], 0), 98))
    b = h + float(np.percentile(np.minimum(corr[:, 1], 0), 2))
    pad = 0.006 * h
    v = ~np.isnan(b_bas)
    if v.mean() > 0.15:     # trait du bas : sa position, une fois stabilisee, est presque fixe
        b = min(b, float(np.percentile(b_bas[v] * echelle + corr[v, 1], 4)) - pad)
    v = ~np.isnan(b_haut)
    if v.mean() > 0.15:
        t = max(t, float(np.percentile((b_haut[v] + 1) * echelle + corr[v, 1], 96)) + pad)
    zoom = max(w / max(d - g, 1), h / max(b - t, 1), 1.0)
    zoom = min(zoom + 0.004, 1.2)
    return zoom, ((g + d) / 2, (t + b) / 2)


def _cle_source(path):
    st = os.stat(path)
    return f"{os.path.abspath(path).lower()}|{st.st_size}|{int(st.st_mtime)}"


def analyse(path, opt: Options, progres=None):
    """Analyse du film ; celle du film complet est gardee en cache."""
    complet = opt.debut == 0 and not opt.duree
    fichier = _fichier_analyse(path)
    try:
        with open(fichier, "rb") as fh:
            an = pickle.load(fh)
    except Exception:
        an = None
    if not complet:
        # apercu : un extrait de l'analyse du film donne le meme cadrage, les memes couleurs
        # et les memes teintes que le film fini
        ext = _extrait(an, opt) if an is not None else None
        return ext if ext is not None else analyser(path, opt, progres)
    if an is not None:
        return an
    an = analyser(path, opt, progres)
    tmp = f"{fichier}.{os.getpid()}_{threading.get_ident()}.tmp"
    try:
        with open(tmp, "wb") as fh:
            pickle.dump(an, fh, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, fichier)
    except OSError:
        pass
    return an


def _fichier_analyse(path):
    cle = hashlib.sha1(f"{VERSION_ANALYSE}|{_cle_source(path)}".encode()).hexdigest()[:20]
    return os.path.join(dossier_app("analyses"), cle + ".pkl")


def _extrait(an: Analyse, opt: Options):
    """Partie de l'analyse du film complet qui couvre l'apercu (None si hors du film)."""
    a = int(round(opt.debut * an.fps))
    b = min(an.n, a + int(opt.duree * an.fps)) if opt.duree else an.n
    if b <= a:
        return None
    return replace(an, n=b - a, offset=an.offset + a,
                   coupes={0} | {c - a for c in an.coupes if a < c < b},
                   correction=an.correction[a:b], lut=an.lut[a:b], gain=an.gain[a:b],
                   rebut=an.rebut[a:b],
                   scenes=[{**s, "debut": s["debut"] - a, "img": s["img"] - a} for s in an.scenes])


def analyse_en_cache(path):
    """True si l'analyse du film complet est deja faite."""
    return os.path.exists(_fichier_analyse(path))


# ---------------------------------------------------------------- teintes

def fichier_teintes(path):
    nom = re.sub(r"[^\w\- ]", "_", os.path.splitext(os.path.basename(path))[0])
    return os.path.join(dossier_app("teintes"), f"{nom}_{os.path.getsize(path)}.json")


def lire_teintes(path):
    """{image de debut de scene (index dans le fichier): valeur -5..+5}"""
    try:
        with open(fichier_teintes(path), encoding="utf-8") as fh:
            return {int(k): int(v) for k, v in json.load(fh).items() if int(v) != 0}
    except Exception:
        return {}


def ecrire_teintes(path, teintes):
    with open(fichier_teintes(path), "w", encoding="utf-8") as fh:
        json.dump({str(k): v for k, v in teintes.items() if v}, fh)


def _lut_teinte(v):
    """Froid (-) / chaud (+) : rouge et bleu en sens oppose, vert inchange."""
    x = np.arange(256, dtype=np.float32)
    r = np.clip(x * (1 + 0.04 * v), 0, 255).astype(np.uint8)
    b = np.clip(x * (1 - 0.04 * v), 0, 255).astype(np.uint8)
    return b, r


def _teinte_par_image(an: Analyse, teintes):
    """Valeur de teinte de chaque image analysee. Seules les scenes reglees figurent dans
    teintes : la teinte s'arrete donc a la fin de SA scene (an.scenes), pas a la suivante reglee."""
    if not teintes:
        return None
    val = {int(d): int(v) for d, v in teintes}
    debuts = [s["debut"] for s in an.scenes or []]
    out = np.zeros(an.n, np.int8)
    for a, b in zip(debuts, debuts[1:] + [an.n]):
        if b > 0:
            out[max(a, 0):b] = val.get(a + an.offset, 0)
    return out if out.any() else None


# ---------------------------------------------------------------- passe 2

class Nettoyeur:
    """Poussieres et grain par comparaison avec l'image d'avant et d'apres,
    realignees par flot optique (ce qui bouge vraiment n'est pas pris pour une tache)."""

    def __init__(self, niveau):
        import calc
        self.calc = calc
        self.niveau = niveau
        self._local = threading.local()    # un calculateur de flot par fil d'execution
        # fenetre longue : jusqu'a RAYON images de chaque cote (rayon reduit en Doux)
        self.rayon = (2, RAYON, RAYON)[niveau]
        self.long = (0.6, 1.0, 1.0)[niveau]
        # seuils par niveau : ecart minimal d'une tache, accord voisins, force du grain
        self.seuil = (34, 26, 20)[niveau]
        self.accord = (14, 18, 22)[niveau]
        self.grain = (0.6, 0.85, 1.0)[niveau]
        self.tol = (5.0, 7.0, 9.0)[niveau]   # ecart lisse toléré avant de baisser le poids

    @staticmethod
    def petit(img):
        g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        return cv2.resize(g, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)

    def flot(self, cur_small, voisin_small):
        """Flot DIS a mi-resolution (processeur). Les petites images sont des taches en cours."""
        dis = getattr(self._local, "dis", None)
        if dis is None:
            dis = self._local.dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
        return dis.calc(cur_small.result(), voisin_small.result(), None)

    def _aligner(self, voisin, flot):
        """Recale l'image voisine sur l'image courante (calcul sur la carte)."""
        return self.calc.lancer("aligner", voisin=voisin, flot=flot.result().transpose(2, 0, 1)[None])

    def traiter(self, cur, proches, loin):
        """proches : [(image, flot)] avant/apres ; loin : [(distance, image, flot)] de 2 a rayon
        (meme scene). La chroma reste a lisser (finition)."""
        if not proches and not loin:
            return cur
        calc = self.calc
        c = calc.lancer("plan", img=cur)
        vs = [self._aligner(v, f) for v, f in proches]
        if len(vs) == 2:
            p, q = vs
            # tache = la meme zone differe beaucoup de l'image d'avant ET d'apres,
            # alors que avant et apres sont d'accord entre eux
            m = calc.lancer("taches", c=c, p=p, q=q, seuil=calc.nombre(self.seuil),
                            accord=calc.nombre(self.accord)).numpy()
            m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
            # on ecarte les grandes zones : c'est un rate de flot, pas une poussiere
            nb, lab, st, _ = cv2.connectedComponentsWithStats(m, connectivity=8)
            gros = np.where(st[1:, cv2.CC_STAT_AREA] > 2500)[0] + 1
            if len(gros):
                m[np.isin(lab, gros)] = 0
            m = cv2.dilate(m, np.ones((5, 5), np.uint8))
            mf = cv2.GaussianBlur(m.astype(np.float32), (5, 5), 0)
            c = calc.lancer("boucher", c=c, p=p, q=q, masque=mf)

        # Moyenne ponderee : l'accord se juge sur l'ecart LISSE, le grain s'y annule, seul un
        # vrai desaccord (mouvement mal suivi) fait baisser le poids. Rien n'est invente.
        def moyenne(ref, voisines):
            somme, poids = calc.lancer("depart", ref=ref)
            tol = calc.nombre(self.tol)
            for v, gain, limite in voisines:
                somme, poids = calc.lancer("cumuler", somme=somme, poids=poids, v=v, ref=ref, tol=tol,
                                           gain=calc.nombre(gain), limite=calc.nombre(limite))
            return calc.lancer("moyenne", somme=somme, poids=poids)

        # grain, 1re passe : moyenne avec les voisines immediates recalees
        c = moyenne(c, [(v, self.grain, 1e9) for v in vs])
        # 2e passe : fenetre longue (jusqu'a 9 images), les lointaines comptent moins ;
        # un ecart local fort (poussiere sur la voisine) est ignore
        vl = [(dist, self._aligner(v, f)) for dist, v, f in loin]
        if vl or vs:
            c = moyenne(c, [(v, (1.0 if dist <= 2 else 0.7) * self.long, 40)
                            for dist, v in [(1, v) for v in vs] + vl])
        return calc.lancer("octets", c=c).numpy()

    @staticmethod
    def finition(out):
        # chroma lissee en suivant les contours de la luminance (la couleur du film
        # est plus granuleuse que sa luminance) ; la luminance n'est pas touchee
        lab = cv2.cvtColor(out, cv2.COLOR_BGR2LAB)
        L, a, b = cv2.split(lab)
        a = cv2.bilateralFilter(a, 7, 12, 5)
        b = cv2.bilateralFilter(b, 7, 12, 5)
        return cv2.cvtColor(cv2.merge([L, a, b]), cv2.COLOR_LAB2BGR)


def _netteté(img, force=0.35):
    flou = cv2.GaussianBlur(img, (0, 0), 1.4)
    return cv2.addWeighted(img, 1 + force, flou, -force, 0)


def _saturation(img, f=1.28):
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV).astype(np.float32)
    hsv[..., 1] = np.clip(hsv[..., 1] * f, 0, 255)
    return cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)


def taille_sortie(an: Analyse, opt: Options):
    hc = RESOLUTIONS.get(opt.resolution)
    if hc is None:
        return an.w, an.h
    wc = int(round(an.w * hc / an.h / 2)) * 2
    return wc, hc


def couleurs_image(f, i, an: Analyse, opt: Options, teinte=0):
    """Deflicker, couleurs, teinte de la scene (sans geometrie)."""
    if an.gain is not None:
        f = cv2.convertScaleAbs(f, alpha=float(an.gain[i]))
    if opt.couleurs and an.lut is not None:
        lut = an.lut[i]
        f = cv2.merge([cv2.LUT(f[..., c], lut[c]) for c in range(3)])
    if teinte:
        lb, lr = _lut_teinte(teinte)
        f = cv2.merge([cv2.LUT(f[..., 0], lb), f[..., 1], cv2.LUT(f[..., 2], lr)])
    if opt.couleurs and an.lut is not None:
        f = _ombres(f)
        f = _saturation(f, 1.12)
    return f


_LUT_OMBRES = None


def _ombres(img, force=0.5):
    """Releve doux des ombres et demi-tons, sur la luminance seule (teintes intactes)."""
    global _LUT_OMBRES
    if _LUT_OMBRES is None:
        x = np.arange(256, dtype=np.float32) / 255
        y = x + 0.4 * force * x * (1 - x) ** 2
        _LUT_OMBRES = np.clip(y * 255, 0, 255).astype(np.uint8)
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    lab[..., 0] = cv2.LUT(lab[..., 0], _LUT_OMBRES)
    return cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)


def rendre_image(f, i, an: Analyse, opt: Options, ws, hs, teinte=0):
    f = couleurs_image(f, i, an, opt, teinte)
    # stabilisation + recadrage + redimensionnement en une seule interpolation
    if opt.stabiliser:
        dx, dy = an.correction[i]
        z, (cx, cy) = an.cadre_stab
    else:
        dx = dy = 0.0
        z, (cx, cy) = an.cadre_fixe
    sx, sy = ws / an.w * z, hs / an.h * z
    M = np.float32([[sx, 0, ws / 2 - sx * (cx - dx)],
                    [0, sy, hs / 2 - sy * (cy - dy)]])
    interp = cv2.INTER_LANCZOS4 if ws > an.w else cv2.INTER_CUBIC
    f = cv2.warpAffine(f, M, (ws, hs), flags=interp, borderMode=cv2.BORDER_REFLECT)
    return _netteté(f, 0.12 if ws <= an.w else 0.25)


def vignette_scene(an: Analyse, scene, opt: Options, teinte=0, largeur=240):
    """Image de la scene, avec les couleurs du rendu, pour la fenetre des teintes
    et la planche des scenes (BGR)."""
    if not scene.get("jpeg"):
        return None
    img = cv2.imdecode(np.frombuffer(scene["jpeg"], np.uint8), cv2.IMREAD_COLOR)
    img = couleurs_image(img, scene["img"], an, opt, teinte)
    h = int(img.shape[0] * largeur / img.shape[1])
    return cv2.resize(img, (largeur, h), interpolation=cv2.INTER_AREA)


def _garde(an: Analyse, opt: Options):
    """Index (relatifs) des images rendues."""
    if opt.rebuts and an.rebut is not None and (~an.rebut).sum() > 0:
        return np.where(~an.rebut)[0]
    return np.arange(an.n)


def _coupes_gardees(an: Analyse, g):
    """Positions (dans les images gardees) ou commence un segment : coupe, ou images retirees."""
    s = {0}
    for q in range(1, len(g)):
        if g[q] != g[q - 1] + 1 or int(g[q]) in an.coupes:
            s.add(q)
    return s


def _cmd_encodage(W, H, fps_out, opt, sortie, faststart=False):
    fmt = FORMATS.get(opt.format, FORMATS["Standard (conseillé)"])
    cmd = [_ffmpeg(), "-v", "error", "-y",
           "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}", "-r", str(fps_out), "-i", "-",
           *fmt, "-pix_fmt", "yuv420p",
           "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"]
    if faststart:
        cmd += ["-movflags", "+faststart"]
    return cmd + [sortie]


class _Encodeur:
    """ffmpeg qui recoit les images ; en cas d'echec, son message est montre (disque plein…)."""

    def __init__(self, cmd):
        self.err = tempfile.TemporaryFile()
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=self.err,
                                  creationflags=_SANS_FENETRE)

    def _echec(self):
        self.p.wait()
        self.err.seek(0)
        txt = self.err.read().decode("utf-8", "replace").strip()[-400:]
        return RuntimeError("L'encodage de la vidéo a échoué." + (" " + txt if txt else ""))

    def ecrire(self, img):
        try:
            self.p.stdin.write(img.tobytes())
        except OSError:                  # ffmpeg s'est arrete
            raise self._echec() from None

    def fermer(self):
        try:
            self.p.stdin.close()
        except OSError:
            pass
        if self.p.wait() != 0:
            raise self._echec()
        self.err.close()

    def tuer(self):
        self.p.kill()
        try:
            self.p.stdin.close()
        except OSError:
            pass
        self.p.wait()
        self.err.close()


class _Fichier:
    """Sortie dans un seul fichier (apercu)."""

    def __init__(self, cmd, sortie):
        self.sortie = sortie
        self.enc = _Encodeur(cmd)

    def ecrire(self, img, q):
        self.enc.ecrire(img)

    def finir(self):
        self.enc.fermer()

    def annuler(self):
        self.enc.tuer()
        try:
            os.remove(self.sortie)
        except OSError:
            pass


class _Morceaux:
    """Sortie en morceaux (film complet) : chaque morceau couvre DUREE_MORCEAU s de source.
    Un morceau n'apparait sous son nom definitif qu'une fois entierement encode."""

    def __init__(self, dossier, g, taille, p_min, cmd_fn):
        self.dossier, self.g, self.taille, self.p_min, self.cmd_fn = dossier, g, taille, p_min, cmd_fn
        self.num = None
        self.enc = None

    def _nom(self, num, tmp=False):
        return os.path.join(self.dossier, f"morceau_{num:04d}{'.encours' if tmp else ''}.mp4")

    def ecrire(self, img, q):
        if q < self.p_min:
            return
        num = int(self.g[q]) // self.taille
        if num != self.num:
            self._fermer()
            self.num = num
            self.enc = _Encodeur(self.cmd_fn(self._nom(num, True)))
        self.enc.ecrire(img)

    def _fermer(self):
        if self.enc is None:
            return
        self.enc.fermer()
        os.replace(self._nom(self.num, True), self._nom(self.num))
        self.enc = None

    def finir(self):
        self._fermer()

    def annuler(self):
        if self.enc is not None:
            self.enc.tuer()
            try:
                os.remove(self._nom(self.num, True))
            except OSError:
                pass
            self.enc = None


def dossier_partiel(sortie):
    return os.path.splitext(sortie)[0] + ".partiel"


def _cle_rendu(path, opt: Options):
    d = asdict(opt)
    d.pop("debut", None)
    d.pop("duree", None)
    return hashlib.sha1(json.dumps([VERSION_RENDU, VERSION_ANALYSE, _cle_source(path), d],
                                   sort_keys=True, default=str).encode()).hexdigest()


def _morceaux_faits(dossier):
    return sorted(int(m.group(1)) for f in os.listdir(dossier)
                  if (m := re.fullmatch(r"morceau_(\d{4})\.mp4", f)))


def avancement_partiel(path, sortie, opt: Options):
    """Part deja restauree (0-1) d'une restauration interrompue avec ces reglages, sinon None."""
    d = dossier_partiel(sortie)
    try:
        with open(os.path.join(d, "etat.json"), encoding="utf-8") as fh:
            etat = json.load(fh)
        if etat.get("cle") != _cle_rendu(path, opt):
            return None
        faits = _morceaux_faits(d)
        if not faits:
            return 0.0
        fps, n, _, _ = infos(path)
        return min(1.0, (faits[-1] + 1) * etat["taille"] / max(n, 1))
    except Exception:
        return None


def _verifier_place(dossier, W, H, n_restant, n_total, opt: Options):
    """Morceaux restants + assemblage final : mieux vaut refuser tout de suite que
    s'arreter en pleine nuit sur un disque plein."""
    octets = W * H * POIDS.get(opt.format, 0.5) / 8
    besoin = (n_restant + n_total) * octets
    libre = shutil.disk_usage(dossier).free
    if libre < besoin:
        raise RuntimeError(f"Pas assez de place sur le disque : environ {besoin / 1e9:.0f} Go "
                           f"nécessaires, {libre / 1e9:.0f} Go libres.")


def restaurer(path, sortie, opt: Options, progres=None, avant_apres=False):
    an = analyse(path, opt, progres)
    ws, hs = taille_sortie(an, opt)
    fps_src = 18.0 if opt.vitesse_origine else an.fps
    fps_out = 60.0 if opt.fps60 else fps_src
    g = _garde(an, opt)
    teinte = _teinte_par_image(an, opt.teintes)

    if avant_apres:
        sortie_v = _Fichier(_cmd_encodage(ws * 2, hs, fps_out, opt, sortie, True), sortie)
        try:
            _rendre_tout(path, an, opt, g, 0, ws, hs, sortie_v, teinte, progres, True, fps_src, fps_out)
        except BaseException:
            sortie_v.annuler()
            raise
        sortie_v.finir()
        if progres:
            progres("Terminé", 1.0)
        return sortie

    # --- film complet : morceaux + reprise
    d = dossier_partiel(sortie)
    os.makedirs(d, exist_ok=True)
    cle = _cle_rendu(path, opt)
    taille = int(round(DUREE_MORCEAU * an.fps))
    etat_f = os.path.join(d, "etat.json")
    try:
        with open(etat_f, encoding="utf-8") as fh:
            etat = json.load(fh)
    except Exception:
        etat = {}
    if etat.get("cle") != cle or etat.get("taille") != taille:
        for f in os.listdir(d):          # (pas glob : un nom de film avec [ ] le tromperait)
            os.remove(os.path.join(d, f))
        with open(etat_f, "w", encoding="utf-8") as fh:
            json.dump({"cle": cle, "taille": taille, "source": path}, fh)
    for f in os.listdir(d):
        if f.endswith(".encours.mp4"):
            os.remove(os.path.join(d, f))
    faits = _morceaux_faits(d)
    suivant = faits[-1] + 1 if faits else 0
    P = int(np.searchsorted(g, suivant * taille))       # premiere position a encoder

    _verifier_place(d, ws, hs, len(g) - P, len(g), opt)
    if P < len(g):
        sortie_v = _Morceaux(d, g, taille, P,
                             lambda f: _cmd_encodage(ws, hs, fps_out, opt, f))
        try:
            _rendre_tout(path, an, opt, g, P, ws, hs, sortie_v, teinte, progres, False, fps_src, fps_out)
        except BaseException:
            sortie_v.annuler()
            raise
        sortie_v.finir()

    # --- assemblage sans reencodage
    if progres:
        progres("Assemblage", 0.99)
    faits = _morceaux_faits(d)
    liste = os.path.join(d, "liste.txt")
    with open(liste, "w", encoding="utf-8") as fh:
        for num in faits:
            fh.write(f"file 'morceau_{num:04d}.mp4'\n")
    tmp = os.path.join(d, "assemblage.mp4")
    cmd = [_ffmpeg(), "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", liste, "-c", "copy"]
    if "libx265" in FORMATS.get(opt.format, []):
        cmd += ["-tag:v", "hvc1"]
    cmd += ["-movflags", "+faststart", tmp]
    r = subprocess.run(cmd, creationflags=_SANS_FENETRE, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("L'assemblage des morceaux a échoué : " + (r.stderr or "")[-400:])
    try:
        os.replace(tmp, sortie)
    except PermissionError:
        raise RuntimeError(f"« {os.path.basename(sortie)} » est ouvert dans un autre programme. "
                           "Ferme-le puis relance la liste : seul l'assemblage sera refait.") from None
    shutil.rmtree(d, ignore_errors=True)
    try:
        planche_scenes(path, an, opt)
    except Exception:
        journal(f"Planche des scènes de {path} : {traceback.format_exc()}")
    if progres:
        progres("Terminé", 1.0)
    return sortie


class _Avance:
    """Execute un generateur dans un autre fil, avec quelques elements d'avance."""
    _FIN = object()

    def __init__(self, gen, avance):
        self.file = queue.Queue(avance)
        self.stop = threading.Event()
        self.fil = threading.Thread(target=self._tourner, args=(gen,), daemon=True)
        self.fil.start()

    def _poser(self, x):
        while not self.stop.is_set():
            try:
                self.file.put(x, timeout=0.2)
                return True
            except queue.Full:
                pass
        return False

    def _tourner(self, gen):
        fin = (self._FIN, None)
        try:
            for x in gen:
                if not self._poser((None, x)):
                    break
        except BaseException as e:
            fin = (self._FIN, e)
        finally:
            gen.close()
        self._poser(fin)

    def __iter__(self):
        while True:
            fin, x = self.file.get()
            if fin is self._FIN:
                if x is not None:
                    raise x
                return
            yield x

    def fermer(self):
        self.stop.set()
        self.fil.join()


class _Ecriture:
    """Envoie les images a l'encodeur dans un autre fil (la carte n'attend pas l'encodage)."""

    def __init__(self, sortie_v, avance=6):
        self.sortie_v = sortie_v
        self.file = queue.Queue(avance)
        self.erreur = None
        self.abandon = False
        self.fil = threading.Thread(target=self._tourner, daemon=True)
        self.fil.start()

    def _tourner(self):
        while (x := self.file.get()) is not None:
            if self.erreur is None and not self.abandon:      # sinon on vide la file
                try:
                    self.sortie_v.ecrire(*x)
                except BaseException as e:
                    self.erreur = e

    def ecrire(self, img, q):
        if self.erreur is not None:
            raise self.erreur
        self.file.put((img, q))

    def fermer(self, abandon=False):
        self.abandon = self.abandon or abandon
        self.file.put(None)
        self.fil.join()
        if self.erreur is not None and not abandon:
            raise self.erreur


def _fenetres(path, an, g, cp, s, net, pool):
    """Lecture du film : pour chaque position q a partir de s, l'image, ses voisines
    (jamais a travers une coupe) et leurs flots, calcules d'avance par le processeur."""
    N, R = len(g), net.rayon
    lu = max(s - R, 0)
    lecteur = _lire_gardees(path, an.offset, g, lu)
    cache = {}          # position -> (image, petite image)
    epuise = False

    def obtenir(q):
        nonlocal epuise
        if q < lu or q >= N:
            return None
        while q not in cache and not epuise:
            try:
                pq, f = next(lecteur)
                cache[pq] = f, pool.submit(net.petit, f)
            except StopIteration:
                epuise = True
        return cache.get(q)

    try:
        for q in range(s, N):
            cur = obtenir(q)
            if cur is None:
                if q < N - 5:        # sinon on livrerait un film incomplet sans prevenir
                    raise RuntimeError(f"La lecture de la vidéo s'est arrêtée à l'image {q} sur {N}.")
                break
            # fenetre de 2R+1 images (q in cp : coupe entre q-1 et q)
            avant, apres = [], []
            for d in range(1, R + 1):
                if (q - d + 1) in cp:
                    break
                avant.append((d, obtenir(q - d)))
            for d in range(1, R + 1):
                if (q + d) in cp:
                    break
                apres.append((d, obtenir(q + d)))
            voisines = [(d, v[0], pool.submit(net.flot, cur[1], v[1]))
                        for d, v in avant + apres if v is not None]
            yield (q, cur[0], [(v, f) for d, v, f in voisines if d == 1],
                   [(d, v, f) for d, v, f in voisines if d > 1])
            for k in [k for k in cache if k < q - R]:
                del cache[k]
    finally:
        lecteur.close()


def _rendre_tout(path, an, opt, g, P, ws, hs, sortie_v, teinte, progres, avant_apres, fps_src, fps_out):
    """Rend les images gardees a partir de la position P (0 = debut).

    Les etapes avancent en meme temps, chacune sur une image differente : lecture et flots
    (processeur), puis nettoyage et 60 i/s (carte, toujours depuis CE fil), couleurs et cadrage
    (processeur), encodage. L'ordre et les calculs sont ceux d'un rendu image par image."""
    N = len(g)
    cp = _coupes_gardees(an, g)
    net = Nettoyeur(NETTOYAGE[opt.nettoyage])
    interp = Interpolateur(fps_src, fps_out, ws, hs) if fps_out > fps_src else None
    # Avec le 60 i/s, la sortie autour de P depend de l'image P-1 : on la rend aussi
    # (ses images de sortie appartiennent au morceau precedent et sont jetees).
    s = max(P - 1, 0) if interp else P
    if interp:
        interp.caler(s)
    originaux = {}

    def finir_image(brut, seul, cur, q):
        i = int(g[q])
        f = brut if seul else net.finition(brut)
        f = rendre_image(f, i, an, opt, ws, hs, int(teinte[i]) if teinte is not None else 0)
        org = None
        if avant_apres:
            org = cv2.resize(cur, (ws, hs), interpolation=cv2.INTER_CUBIC)
            cv2.putText(org, "AVANT", (30, 70), cv2.FONT_HERSHEY_SIMPLEX, 2, (255, 255, 255), 4)
        return f, org

    def ecrire(img, q):
        if avant_apres:
            img = np.hstack([originaux[q], _etiquette(img)])
        ecriture.ecrire(img, q)

    def sortir(q, tache):
        f, org = tache.result()
        if avant_apres:
            originaux[q] = org
            originaux.pop(q - 3, None)
        if interp is None:
            ecrire(f, q)
        else:
            for img, qj in interp.pousser(f, coupe=q in cp):
                ecrire(img, qj)

    fils = max(2, min(8, (os.cpu_count() or 4) // 2))
    flots = ThreadPoolExecutor(fils)
    finitions = ThreadPoolExecutor(max(2, fils // 2))
    ecriture = _Ecriture(sortie_v)
    avance = _Avance(_fenetres(path, an, g, cp, s, net, flots), 3)
    en_cours = []           # [(q, tache de finition)], dans l'ordre
    propre = False
    try:
        for q, cur, proches, loin in avance:
            brut = net.traiter(cur, proches, loin)
            en_cours.append((q, finitions.submit(finir_image, brut, not proches and not loin, cur, q)))
            while en_cours and (len(en_cours) > 4 or en_cours[0][1].done()):
                sortir(*en_cours.pop(0))
            if progres and q % 10 == 0:
                progres("Restauration", q / N)
        for x in en_cours:
            sortir(*x)
        if interp is not None:
            for img, qj in interp.finir():
                ecrire(img, qj)
        propre = True
    finally:
        avance.fermer()
        flots.shutdown(cancel_futures=True)
        finitions.shutdown(cancel_futures=True)
        ecriture.fermer(abandon=not propre)


def _lire_gardees(path, offset, g, p0):
    """(position, image) des images gardees, a partir de la position p0."""
    if p0 >= len(g):
        return
    cap = cv2.VideoCapture(path)
    src = int(g[p0])
    cap.set(cv2.CAP_PROP_POS_FRAMES, offset + src)
    q = p0
    while q < len(g):
        ok, f = cap.read()
        if not ok:
            break
        if src == g[q]:
            yield q, f
            q += 1
        src += 1
    cap.release()


def _etiquette(img):
    img = img.copy()
    cv2.putText(img, "APRES", (30, 70), cv2.FONT_HERSHEY_SIMPLEX, 2, (255, 255, 255), 4)
    return img


# ---------------------------------------------------------------- planche des scenes

def planche_scenes(path, an: Analyse, opt: Options, par_page=40, chapitres=True):
    """Planche-contact des scenes, a cote du film : « <nom> - Scènes.jpg »
    (plusieurs pages si besoin). Renvoie la liste des fichiers.
    chapitres=False : ne pas toucher au « - Scènes.json » (il decrit le film deja restaure,
    dont les options peuvent differer de celles de la fenetre)."""
    from PIL import Image, ImageDraw, ImageFont
    fps_src = 18.0 if opt.vitesse_origine else an.fps
    g = _garde(an, opt)
    teintes = dict((int(d), int(v)) for d, v in (opt.teintes or []))
    cols, lw = 5, 360
    try:
        police = ImageFont.truetype(r"C:\Windows\Fonts\segoeui.ttf", 20)
        titre_p = ImageFont.truetype(r"C:\Windows\Fonts\segoeui.ttf", 30)
    except OSError:
        police = titre_p = ImageFont.load_default()
    vign = []
    for k, sc in enumerate(an.scenes or []):
        img = vignette_scene(an, sc, opt, teintes.get(sc["debut"] + an.offset, 0), lw)
        if img is None:
            continue
        t = int(np.searchsorted(g, sc["debut"])) / fps_src
        m, s = divmod(int(t), 60)
        vign.append((Image.fromarray(img[..., ::-1]), f"Scène {k + 1} — {m} min {s:02d} s", k + 1, t))
    if not vign:
        return []
    base = os.path.splitext(path)[0]
    nom = os.path.basename(base)
    pages = [vign[i:i + par_page] for i in range(0, len(vign), par_page)]
    lh = vign[0][0].height
    marge, legende, haut = 16, 34, 60
    fichiers, index = [], []
    for p, page in enumerate(pages):
        lignes = (len(page) + cols - 1) // cols
        W = cols * (lw + marge) + marge
        H = haut + lignes * (lh + legende + marge) + marge
        feuille = Image.new("RGB", (W, H), (30, 30, 30))
        d = ImageDraw.Draw(feuille)
        titre = nom + (f"  ({p + 1}/{len(pages)})" if len(pages) > 1 else "")
        d.text((marge, 12), titre, fill=(235, 235, 235), font=titre_p)
        f = f"{base} - Scènes.jpg" if len(pages) == 1 else f"{base} - Scènes ({p + 1}).jpg"
        for k, (im, txt, num, t) in enumerate(page):
            x = marge + (k % cols) * (lw + marge)
            y = haut + (k // cols) * (lh + legende + marge)
            feuille.paste(im, (x, y))
            d.text((x + 2, y + lh + 4), txt, fill=(220, 220, 220), font=police)
            index.append({"n": num, "t": round(t, 3), "planche": os.path.basename(f),
                          "x": x, "y": y, "w": im.width, "h": im.height})
        feuille.save(f, quality=90)
        fichiers.append(f)
    # pages en trop d'une planche precedente plus longue
    motif = re.compile(re.escape(nom) + r" - Scènes( \(\d+\))?\.jpg")
    for f in os.listdir(os.path.dirname(base) or "."):
        if motif.fullmatch(f) and f not in {os.path.basename(x) for x in fichiers}:
            os.remove(os.path.join(os.path.dirname(base), f))
    if not chapitres:
        return fichiers
    # Index lisible par le site Super 8 (chapitres) : temps exacts, en secondes du film restauré
    try:
        with open(f"{base} - Scènes.json", "w", encoding="utf-8") as fh:
            json.dump({"format": "super8-scenes", "version": 1, "film": nom,
                       "video": nom + " - Restauré.mp4", "scenes": index},
                      fh, ensure_ascii=False, indent=1)
        fichiers.append(f"{base} - Scènes.json")
    except OSError:
        pass
    return fichiers


# ---------------------------------------------------------------- 60 i/s (RIFE)
class Interpolateur:
    """Fabrique les images intermediaires avec RIFE 4.25 pour passer a 60 i/s.

    On lui pousse les images restaurees une par une ; il rend, pour chaque intervalle
    entre deux images, les images de sortie qui tombent dedans. Jamais d'interpolation
    a travers une coupe de scene : on repete alors l'image la plus proche.
    """

    def __init__(self, fps_src, fps_out, w, h):
        import math
        import calc
        self.calc = calc
        self.ratio = fps_src / fps_out          # avance dans la source par image de sortie
        self.k = 0                              # index de la prochaine image de sortie
        self.j = -1                             # position de la derniere image source recue
        scale = 1.0 if h <= 1440 else 0.5
        self.modele = "rife_1" if scale == 1.0 else "rife_05"
        m = max(64, int(64 / scale))
        self.w, self.h = w, h
        self.pw, self.ph = math.ceil(w / m) * m, math.ceil(h / m) * m
        pw, ph = self.pw, self.ph
        gx = np.broadcast_to(np.linspace(-1.0, 1.0, pw, dtype=np.float32), (ph, pw))
        gy = np.broadcast_to(np.linspace(-1.0, 1.0, ph, dtype=np.float32)[:, None], (ph, pw))
        self.grille = calc.envoyer(np.stack([gx, gy])[None])
        self.div = calc.envoyer(np.array([(pw - 1.0) / 2.0, (ph - 1.0) / 2.0], np.float32))
        self.prec = None   # (image numpy, tenseur, features)

    def caler(self, s):
        """La prochaine image poussee sera celle de la position s (reprise en cours de film) :
        on reprend exactement la numerotation des images de sortie d'un rendu complet."""
        self.j = s - 1
        self.prec = None
        k = max(int(s / self.ratio) - 2, 0)
        while k * self.ratio < s:
            k += 1
        self.k = k

    def _prep(self, img):
        bord = cv2.copyMakeBorder(img, 0, self.ph - self.h, 0, self.pw - self.w, cv2.BORDER_CONSTANT)
        return self.calc.lancer("rife_enc", img=bord)

    def _milieu(self, a, b, t):
        out = self.calc.lancer(self.modele, a=a[0], b=b[0], t=self.calc.nombre(t, np.float16),
                               div=self.div, grille=self.grille, fa=a[1], fb=b[1]).numpy()
        return np.ascontiguousarray(out[:self.h, :self.w])

    def pousser(self, img, coupe=False):
        """Recoit l'image source suivante ; renvoie [(image, position source la plus proche)]."""
        sorties = []
        cur = self._prep(img)
        self.j += 1
        if self.prec is not None:
            a_img, a_t, a_f = self.prec
            while self.k * self.ratio < self.j:
                pos = self.k * self.ratio
                t = pos - (self.j - 1)
                if t < 1e-3:
                    sorties.append((a_img, self.j - 1))
                elif coupe:
                    sorties.append((a_img, self.j - 1) if t < 0.5 else (img, self.j))
                else:
                    sorties.append((self._milieu((a_t, a_f), cur, t),
                                    self.j - 1 if t < 0.5 else self.j))
                self.k += 1
        self.prec = (img, cur[0], cur[1])
        return sorties

    def finir(self):
        """Dernieres images : on couvre la duree de la derniere image source."""
        sorties = []
        if self.prec is not None:
            while self.k * self.ratio < self.j + 1:
                sorties.append((self.prec[0], self.j))
                self.k += 1
        return sorties
