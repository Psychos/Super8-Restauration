"""Une photo tiree du film : l'image choisie, debarrassee de son grain et de ses poussieres
grace aux images voisines recalees sur elle, en taille double. Rien n'est invente : chaque
point est une moyenne de ce que la pellicule a vraiment enregistre.
"""
import os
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


def _fusion(images, c):
    """Images de la fenetre, c = position de l'image choisie -> image BGR agrandie (uint8)."""
    import torch
    import torch.nn.functional as F
    dev = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
    gris = [cv2.cvtColor(i, cv2.COLOR_BGR2GRAY) for i in images]
    h, w = gris[c].shape
    H, W = h * ECHELLE, w * ECHELLE

    def t(img):
        return torch.from_numpy(img).to(dev).permute(2, 0, 1)[None].float()

    def boite(x, r):
        return F.avg_pool2d(x, 2 * r + 1, stride=1, padding=r, count_include_pad=False)

    with torch.no_grad():
        ys, xs = torch.meshgrid((torch.arange(H, device=dev, dtype=torch.float32) + .5) / ECHELLE - .5,
                                (torch.arange(W, device=dev, dtype=torch.float32) + .5) / ECHELLE - .5,
                                indexing="ij")

        def recaler(img, flot):
            gx, gy = xs, ys
            if flot is not None:
                fl = F.interpolate(torch.from_numpy(flot).to(dev).permute(2, 0, 1)[None], size=(H, W),
                                   mode="bilinear", align_corners=False)[0]
                gx, gy = xs + fl[0], ys + fl[1]
            g = torch.stack([(gx + .5) / w * 2 - 1, (gy + .5) / h * 2 - 1], -1)[None]
            dedans = (g.abs() <= 1).all(-1, keepdim=True).permute(0, 3, 1, 2)
            return F.grid_sample(t(img), g, mode="bicubic", padding_mode="border",
                                 align_corners=False), dedans

        ref, _ = recaler(images[c], None)
        vois = []                        # (image recalee, zone ou elle existe vraiment)
        for k, (im, g) in enumerate(zip(images, gris)):
            if k != c:
                v, dedans = recaler(im, dis.calc(gris[c], g, None))
                vois.append((v.half(), dedans))
        if len(vois) >= 2:
            # poussiere ou rayure : l'image choisie s'ecarte de la mediane, alors que
            # les voisines sont d'accord entre elles
            lum = torch.cat([v.mean(1, keepdim=True) for v, _ in vois]).float()
            med = lum.median(0, keepdim=True).values
            desaccord = (lum - med).abs().median(0, keepdim=True).values
            bord = torch.stack([d for _, d in vois]).float().mean(0) > .9
            ecart = boite((ref.mean(1, keepdim=True) - med).abs(), 1)
            m = ((ecart > 16) & (boite(desaccord, 2) < 7) & bord).float()
            m = boite(F.max_pool2d(m, 7, stride=1, padding=3), 2)
            somme = torch.zeros_like(ref)
            poids = torch.full_like(med, 1e-3)
            for v, dedans in vois:
                v = v.float()
                p = ((v.mean(1, keepdim=True) - med).abs() < 14).float() * dedans + 1e-3
                somme += v * p
                poids += p
            ref = ref * (1 - m) + somme / poids * m
        acc, poids = ref.clone(), torch.ones_like(ref[:, :1])
        for v, dedans in vois:
            v = v.float()
            d = (v - ref).mean(1, keepdim=True)
            p = (1 - (boite(d, 7).abs() - 5) / 5).clamp(0, 1) * (d.abs() < 40).float() * dedans
            acc += v * p
            poids += p
        x = acc / poids
        x = x.clamp(0, 255).round().to(torch.uint8)[0].permute(1, 2, 0).contiguous().cpu().numpy()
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
