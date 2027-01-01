"""Calculs sur la carte graphique (ONNX Runtime + DirectML : NVIDIA, AMD, Intel),
ou sur le processeur a defaut. Les modeles sont dans le dossier modeles/."""
import os

import numpy as np
import onnxruntime as ort

_DOSSIER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "modeles")
CARTE = "DmlExecutionProvider" in ort.get_available_providers() and not os.environ.get("SUPER8_CPU")
_APPAREIL = "dml" if CARTE else "cpu"
_sessions = {}


def _session(nom):
    if nom not in _sessions:
        o = ort.SessionOptions()
        o.log_severity_level = 3
        o.enable_mem_pattern = False       # exige par DirectML
        fournisseurs = (["DmlExecutionProvider"] if CARTE else []) + ["CPUExecutionProvider"]
        _sessions[nom] = ort.InferenceSession(os.path.join(_DOSSIER, nom + ".onnx"), o,
                                              providers=fournisseurs)
    return _sessions[nom]


def envoyer(a):
    """Tableau numpy -> memoire de la carte."""
    return ort.OrtValue.ortvalue_from_numpy(np.ascontiguousarray(a), _APPAREIL, 0)


def nombre(x, type_=np.float32):
    return envoyer(np.array(x, type_))


def lancer(nom, **entrees):
    """Execute un modele ; les sorties restent sur la carte (.numpy() pour les relire)."""
    s = _session(nom)
    io = s.io_binding()
    for k, v in entrees.items():
        if isinstance(v, np.ndarray):
            v = envoyer(v)
        io.bind_ortvalue_input(k, v)
    for o in s.get_outputs():
        io.bind_output(o.name, _APPAREIL)
    s.run_with_iobinding(io)
    r = io.get_outputs()
    return r[0] if len(r) == 1 else r
