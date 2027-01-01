"""Une photo tiree du film : l'image choisie, debarrassee de son grain et de ses poussieres
grace aux images voisines recalees sur elle, en taille double. Rien n'est invente : chaque
point est une moyenne de ce que la pellicule a vraiment enregistre.
"""
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import cv2
import numpy as np

import moteur

VOISINES = 8      # de chaque cote de l'image choisie
ECHELLE = 2


def _fenetre(an, k):
    """Images voisines de k dans la meme scene, sans images parasites."""
    a = b = k
    while k - a < VOISINES and a > 0 and a not in an.coupes and not an.rebut[a - 1]:
        a -= 1
    while b - k < VOISINES and b + 1 < an.n and (b + 1) not in an.coupes and not an.rebut[b + 1]:
        b += 1
    return a, b


def _mediane(pile):
    """Mediane (basse) de (n, h, w) sur n, par bandes et sur plusieurs coeurs."""
    k, h = (len(pile) - 1) // 2, pile.shape[1]
    with ThreadPoolExecutor(min(8, os.cpu_count() or 1)) as ex:
        return np.concatenate(list(ex.map(
            lambda y: np.partition(pile[:, y:y + 64], k, axis=0)[k], range(0, h, 64))))


def _fusion(images, c):
    """Images de la fenetre, c = position de l'image choisie -> image BGR agrandie (uint8)."""
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
    gris = [cv2.cvtColor(i, cv2.COLOR_BGR2GRAY) for i in images]
    h, w = gris[c].shape
    H, W = h * ECHELLE, w * ECHELLE
    xs = np.broadcast_to((np.arange(W, dtype=np.float32) + .5) / ECHELLE - .5, (H, W))
    ys = np.broadcast_to(((np.arange(H, dtype=np.float32) + .5) / ECHELLE - .5)[:, None], (H, W))

    def recaler(img, flot):
        gx, gy = xs, ys
        if flot is not None:
            fl = cv2.resize(flot, (W, H), interpolation=cv2.INTER_LINEAR)
            gx, gy = xs + fl[..., 0], ys + fl[..., 1]
        dedans = (gx >= -.5) & (gx <= w - .5) & (gy >= -.5) & (gy <= h - .5)
        return cv2.remap(img, np.ascontiguousarray(gx), np.ascontiguousarray(gy), cv2.INTER_CUBIC,
                         borderMode=cv2.BORDER_REPLICATE), dedans

    def boite(x, r):
        return cv2.blur(x, (2 * r + 1, 2 * r + 1), borderType=cv2.BORDER_REPLICATE)

    def lum(img):
        return img.mean(2, dtype=np.float32)

    ref = recaler(images[c], None)[0].astype(np.float32)
    vois = [recaler(im, dis.calc(gris[c], g, None))       # (image recalee, zone ou elle existe)
            for k, (im, g) in enumerate(zip(images, gris)) if k != c]
    if len(vois) >= 2:
        # poussiere ou rayure : l'image choisie s'ecarte de la mediane, alors que
        # les voisines sont d'accord entre elles
        L = np.stack([lum(v) for v, _ in vois])
        med = _mediane(L)
        desaccord = _mediane(np.abs(L - med))
        bord = np.mean([d for _, d in vois], axis=0, dtype=np.float32) > .9
        ecart = boite(np.abs(lum(ref) - med), 1)
        m = ((ecart > 16) & (boite(desaccord, 2) < 7) & bord).astype(np.float32)
        m = boite(cv2.dilate(m, np.ones((7, 7), np.uint8)), 2)[..., None]
        somme, poids = np.zeros_like(ref), np.full((H, W, 1), 1e-3, np.float32)
        for (v, dedans), l in zip(vois, L):
            p = ((np.abs(l - med) < 14) & dedans).astype(np.float32)[..., None] + 1e-3
            somme += v * p
            poids += p
        ref = ref * (1 - m) + somme / poids * m
    acc, poids, lref = ref.copy(), np.ones((H, W, 1), np.float32), lum(ref)
    for v, dedans in vois:
        d = lum(v) - lref
        p = np.clip(1 - (np.abs(boite(d, 7)) - 5) / 5, 0, 1) * ((np.abs(d) < 40) & dedans)
        p = p.astype(np.float32)[..., None]
        acc += v * p
        poids += p
    x = np.clip(np.rint(acc / poids), 0, 255).astype(np.uint8)
    # couleur lissee en suivant les contours (elle est plus granuleuse que la luminance).
    # Pas de renforcement de nettete : le scanner en a deja trop mis (liseres clairs).
    L, a, b = cv2.split(cv2.cvtColor(x, cv2.COLOR_BGR2LAB))
    a, b = (cv2.bilateralFilter(v, 11, 14, 6) for v in (a, b))
    return cv2.cvtColor(cv2.merge([L, a, b]), cv2.COLOR_LAB2BGR)


def _couleurs_cadre(img, k, an, opt, teinte):
    """Couleurs du film restaure et cadre sans les traits noirs (sans reechantillonner)."""
    img = moteur.couleurs_image(img, k, an, opt, teinte)
    e = img.shape[1] / an.w
    z, (cx, cy) = an.cadre_fixe
    lw, lh = an.w / z, an.h / z
    x0 = int(round(min(max(cx - lw / 2, 0), an.w - lw) * e))
    y0 = int(round(min(max(cy - lh / 2, 0), an.h - lh) * e))
    return img[y0:y0 + int(lh * e), x0:x0 + int(lw * e)]


def extraire(path, i, sortie, opt, brute=False):
    """Photo de l'image i du fichier. brute=True : l'image seule agrandie (comparaison)."""
    fps, n, _, _ = moteur.infos(path)
    i = int(min(max(i, 0), n - 1))
    an = moteur.analyse(path, replace(opt, debut=max(0, i - 20) / fps, duree=41.5 / fps))
    k = i - an.offset
    if not 0 <= k < an.n:
        raise RuntimeError("Cette image est illisible.")
    teintes = moteur._teinte_par_image(an, opt.teintes)
    a, b = _fenetre(an, k)
    images = list(moteur._lire(path, an.offset + a, b - a + 1))
    if len(images) <= k - a:
        raise RuntimeError("Cette image est illisible.")
    if brute:
        h, w = images[k - a].shape[:2]
        img = cv2.resize(images[k - a], (w * ECHELLE, h * ECHELLE), interpolation=cv2.INTER_CUBIC)
    else:
        img = _fusion(images, k - a)
    img = _couleurs_cadre(img, k, an, opt, int(teintes[k]) if teintes is not None else 0)
    ok, octets = cv2.imencode(os.path.splitext(sortie)[1], img, [cv2.IMWRITE_JPEG_QUALITY, 96])
    if not ok:
        raise RuntimeError("La photo n'a pas pu être enregistrée.")
    with open(sortie, "wb") as fh:       # (cv2.imwrite refuse les accents sous Windows)
        fh.write(octets.tobytes())
    return sortie
