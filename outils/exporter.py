"""Fabrique les modeles de calcul du dossier modeles/ (a lancer seulement si un calcul change).

Seul ce script a besoin de PyTorch et du paquet onnx ; le logiciel n'utilise qu'ONNX Runtime.
"""
import os
import sys

import torch
import torch.nn as nn
import torch.nn.functional as F

RACINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RACINE)
from rife.ifnet import IFNet, Head  # noqa: E402

DEV = torch.device("cuda" if torch.cuda.is_available() else "cpu")


def exporter(module, exemples, nom, entrees, sorties, dynamiques):
    axes = {k: {2: "h" + g, 3: "w" + g} for k, g in dynamiques.items()}
    torch.onnx.export(module.eval(), exemples, os.path.join(RACINE, "modeles", nom + ".onnx"),
                      input_names=entrees, output_names=sorties, opset_version=17,
                      dynamo=False, dynamic_axes=axes)
    print(nom, os.path.getsize(os.path.join(RACINE, "modeles", nom + ".onnx")) // 1000, "Ko")


# ------------------------------------------------------------ 60 images/s (RIFE 4.25)

class Encoder(nn.Module):
    def __init__(self, enc):
        super().__init__()
        self.enc = enc

    def forward(self, img):          # (h, w, 3) octets, dimensions deja multiples de 64
        x = img.permute(2, 0, 1)[None].half() / 255.0
        return x, self.enc(x)


class Milieu(nn.Module):
    def __init__(self, net):
        super().__init__()
        self.net = net

    def forward(self, a, b, t, div, grille, fa, fb):
        ts = torch.ones_like(a[:, :1]) * t
        o = self.net(a, b, ts, div, grille, fa, fb)
        return (o[0].float() * 255.0).clamp(0, 255).round().to(torch.uint8).permute(1, 2, 0)


def rife():
    sd = torch.load(os.path.join(RACINE, "rife", "flownet_v4.25.pkl"), map_location="cpu")
    sd = {k.replace("module.", ""): v for k, v in sd.items() if "module." in k}
    enc = Head()
    enc.load_state_dict({k.replace("encode.", ""): v for k, v in sd.items() if "encode." in k})
    enc = enc.eval().to(DEV).half()
    h, w = 256, 384
    img = torch.zeros(h, w, 3, dtype=torch.uint8, device=DEV)
    x, f = Encoder(enc)(img)
    t = torch.tensor(0.5, device=DEV, dtype=torch.half)
    div = torch.tensor([(w - 1) / 2, (h - 1) / 2], device=DEV, dtype=torch.float)
    grille = torch.zeros(1, 2, h, w, device=DEV)
    # deux echelles : normale, et reduite pour les sorties plus hautes que 1440 (4K)
    for nom, echelle in (("rife_1", 1.0), ("rife_05", 0.5)):
        net = IFNet(echelle, False)
        net.load_state_dict(sd, strict=False)
        net = net.eval().to(DEV).half()
        exporter(Milieu(net), (x, x, t, div, grille, f, f), nom,
                 ["a", "b", "t", "div", "grille", "fa", "fb"], ["out"],
                 dict(a="", b="", grille="", fa="f", fb="f", out=""))
    # l'encodeur accepte toutes les tailles
    torch.onnx.export(Encoder(enc), (img,), os.path.join(RACINE, "modeles", "rife_enc.onnx"),
                      input_names=["img"], output_names=["x", "f"], opset_version=17, dynamo=False,
                      dynamic_axes={"img": {0: "h", 1: "w"}, "x": {2: "h", 3: "w"}, "f": {2: "hf", 3: "wf"}})


# ------------------------------------------------------------ nettoyage (poussieres et grain)

class Plan(nn.Module):               # image (h, w, 3) octets -> (1, 3, h, w) flottants
    def forward(self, img):
        return img.permute(2, 0, 1)[None].float()


class Aligner(nn.Module):            # image voisine recalee selon le flot (calcule a mi-resolution)
    def forward(self, voisin, flot):
        v = voisin.permute(2, 0, 1)[None].float()
        un = torch.ones_like(v[:, 0])
        h = un[:, :, 0].sum()
        w = un[:, 0, :].sum()
        fl = F.interpolate(flot, size=(v.shape[2], v.shape[3]), mode="bilinear", align_corners=False)
        hh = torch.ones_like(flot[:, 0, :, 0]).sum()
        wf = torch.ones_like(flot[:, 0, 0, :]).sum()
        gx = torch.cumsum(un, 2) - 1 + fl[:, 0] * (w / wf)
        gy = torch.cumsum(un, 1) - 1 + fl[:, 1] * (h / hh)
        g = torch.stack([gx / (w - 1) * 2 - 1, gy / (h - 1) * 2 - 1], -1)
        return F.grid_sample(v, g, mode="bilinear", padding_mode="border", align_corners=True)


class Taches(nn.Module):             # differe de l'avant ET de l'apres, qui sont d'accord
    def forward(self, c, p, q, seuil, accord):
        cl, pl, ql = c.mean(1), p.mean(1), q.mean(1)
        ok = (pl - ql).abs() < accord
        sombre = (torch.minimum(pl, ql) - cl) > seuil
        clair = (cl - torch.maximum(pl, ql)) > seuil + 10
        return ((sombre | clair) & ok)[0].to(torch.uint8)


class Boucher(nn.Module):
    def forward(self, c, p, q, masque):
        m = masque[None, None]
        return c * (1 - m) + (p + q) / 2 * m


class Cumuler(nn.Module):            # ajoute une voisine, avec un poids selon son accord avec ref
    def forward(self, somme, poids, v, ref, tol, gain, limite):
        d = (v - ref).mean(1, keepdim=True)
        lisse = F.avg_pool2d(d, 7, stride=1, padding=3, count_include_pad=False).abs()
        p = (1 - (lisse - tol) / tol).clamp(0, 1) * gain * (d.abs() < limite).float()
        return somme + v * p, poids + p


class Depart(nn.Module):
    def forward(self, ref):
        return ref * 1.0, torch.ones_like(ref[:, :1])


class Moyenne(nn.Module):
    def forward(self, somme, poids):
        return somme / poids


class Octets(nn.Module):
    def forward(self, c):
        return c.clamp(0, 255).round().to(torch.uint8)[0].permute(1, 2, 0)


def nettoyage():
    h, w = 96, 128
    img = torch.zeros(h, w, 3, dtype=torch.uint8)
    c = torch.zeros(1, 3, h, w)
    un = torch.zeros(1, 1, h, w)
    flot = torch.zeros(1, 2, h // 2, w // 2)
    s = torch.tensor(1.0)
    hwc = {0: "h", 1: "w"}
    torch.onnx.export(Plan(), (img,), os.path.join(RACINE, "modeles", "plan.onnx"), input_names=["img"],
                      output_names=["c"], opset_version=17, dynamo=False,
                      dynamic_axes={"img": hwc, "c": {2: "h", 3: "w"}})
    torch.onnx.export(Aligner(), (img, flot), os.path.join(RACINE, "modeles", "aligner.onnx"),
                      input_names=["voisin", "flot"], output_names=["v"], opset_version=17, dynamo=False,
                      dynamic_axes={"voisin": hwc, "flot": {2: "hf", 3: "wf"}, "v": {2: "h", 3: "w"}})
    torch.onnx.export(Taches(), (c, c, c, s, s), os.path.join(RACINE, "modeles", "taches.onnx"),
                      input_names=["c", "p", "q", "seuil", "accord"], output_names=["m"], opset_version=17,
                      dynamo=False, dynamic_axes={"c": {2: "h", 3: "w"}, "p": {2: "h", 3: "w"},
                                                  "q": {2: "h", 3: "w"}, "m": {0: "h", 1: "w"}})
    torch.onnx.export(Boucher(), (c, c, c, un[0, 0]), os.path.join(RACINE, "modeles", "boucher.onnx"),
                      input_names=["c", "p", "q", "masque"], output_names=["o"], opset_version=17, dynamo=False,
                      dynamic_axes={"c": {2: "h", 3: "w"}, "p": {2: "h", 3: "w"}, "q": {2: "h", 3: "w"},
                                    "masque": {0: "h", 1: "w"}, "o": {2: "h", 3: "w"}})
    exporter(Depart(), (c,), "depart", ["ref"], ["somme", "poids"], dict(ref="", somme="", poids=""))
    exporter(Cumuler(), (c, un, c, c, s, s, s), "cumuler",
             ["somme", "poids", "v", "ref", "tol", "gain", "limite"], ["somme2", "poids2"],
             dict(somme="", poids="", v="", ref="", somme2="", poids2=""))
    exporter(Moyenne(), (c, un), "moyenne", ["somme", "poids"], ["o"], dict(somme="", poids="", o=""))
    torch.onnx.export(Octets(), (c,), os.path.join(RACINE, "modeles", "octets.onnx"), input_names=["c"],
                      output_names=["o"], opset_version=17, dynamo=False,
                      dynamic_axes={"c": {2: "h", 3: "w"}, "o": hwc})


if __name__ == "__main__":
    with torch.no_grad():
        rife()
        nettoyage()
