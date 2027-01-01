"""Version allegee d'un film restaure, et envoi sur un serveur personnel par SSH.

L'envoi n'est propose que si le fichier site.json existe dans le dossier de reglages
(%APPDATA%\\Super8) ; sans lui, le bouton n'apparait pas dans la fenetre :
  {"hote": "alias ssh", "dossier": "/chemin/library", "apres": "commande facultative"}
"""
import base64
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile

import moteur

BLOC = 1 << 20


def config():
    """Reglages du serveur, ou None si aucun n'est defini."""
    try:
        with open(os.path.join(moteur.dossier_app(), "site.json"), encoding="utf-8-sig") as fh:
            c = json.load(fh)
        return c if c.get("hote") and c.get("dossier") else None
    except Exception:
        return None


# ---------------------------------------------------------------- version allegee

def nom_leger(film):
    return re.sub(r" - Restauré$", "", os.path.splitext(film)[0]) + " - Léger.mp4"


def version_legere(film, progres=None):
    """960 lignes, environ 4 Mbit/s (5 fois moins que l'original), pour la lecture a distance.
    Refaite seulement si le film est plus recent. Renvoie le chemin du fichier."""
    sortie = nom_leger(film)
    if os.path.exists(sortie) and os.path.getmtime(sortie) >= os.path.getmtime(film):
        return sortie
    fps, n, _, h = moteur.infos(film)
    duree = n / fps
    tmp = sortie[:-4] + ".encours.mp4"
    cmd = [moteur._ffmpeg(), "-v", "error", "-nostats", "-progress", "pipe:1", "-y", "-i", film,
           "-vf", f"scale=-2:{min(960, h // 2 * 2)}:flags=lanczos",
           "-c:v", "libx264", "-preset", "medium", "-crf", "23", "-maxrate", "6M", "-bufsize", "12M",
           "-g", "120", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
           "-movflags", "+faststart", tmp]
    with tempfile.TemporaryFile() as err:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err, stdin=subprocess.DEVNULL,
                             creationflags=moteur._SANS_FENETRE)
        try:
            for ligne in p.stdout:
                m = re.match(rb"out_time_us=(\d+)", ligne)
                if m and progres:
                    progres("Version allégée", min(int(m.group(1)) / 1e6 / max(duree, 0.1), 1))
            if p.wait() != 0:
                err.seek(0)
                raise RuntimeError("La version allégée a échoué. "
                                   + err.read().decode("utf-8", "replace")[-300:])
        except BaseException:
            p.kill()
            p.wait()
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
    os.replace(tmp, sortie)
    return sortie


# ---------------------------------------------------------------- envoi

def _ssh(hote, script):
    """Commande ssh ; le script passe en base64 : ni accents ni apostrophes a proteger."""
    exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh.exe")
    if not os.path.exists(exe):
        exe = shutil.which("ssh") or "ssh"
    b64 = base64.b64encode(script.encode("utf-8")).decode()
    return [exe, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
            hote, f'sh -c "$(echo {b64} | base64 -d)"']


def _distant(hote, script):
    try:
        r = subprocess.run(_ssh(hote, script), capture_output=True, stdin=subprocess.DEVNULL,
                           creationflags=moteur._SANS_FENETRE, timeout=120)
    except subprocess.TimeoutExpired:
        raise RuntimeError("Le serveur ne répond pas. Relance l'envoi : il reprendra où il en était.")
    if r.returncode != 0:
        raise RuntimeError("Le serveur a refusé : "
                           + (r.stderr.decode("utf-8", "replace").strip()[-300:] or "connexion impossible."))
    return r.stdout.decode("utf-8", "replace").strip()


def fichiers_du_film(film):
    """Le film restaure, ses planches et son fichier de chapitres (s'ils existent)."""
    base = re.sub(r" - Restauré$", "", os.path.splitext(film)[0])
    dossier, nom = os.path.split(base)
    motif = re.compile(re.escape(nom) + r" - Scènes( \(\d+\))?\.(jpg|json)")
    return [os.path.join(dossier, f) for f in sorted(os.listdir(dossier)) if motif.fullmatch(f)]


def _partiel(f):
    """Nom cache du fichier en cours d'envoi, propre a CETTE version du fichier : une reprise
    ne peut pas coller la fin d'un film au debut d'un autre."""
    st = os.stat(f)
    return ".envoi-" + hashlib.sha1(
        f"{os.path.basename(f)}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:16] + ".part"


def envoyer(film, conf, progres=None):
    """Envoie film, version allegee, planches et chapitres. Un envoi coupe reprend ou il en
    etait ; rien n'est remplace sur le serveur tant que tout n'est pas arrive en entier."""
    hote, dossier = conf["hote"], conf["dossier"]
    leger = version_legere(film, progres)
    fichiers = [film, leger] + fichiers_du_film(film)
    tailles = {f: os.path.getsize(f) for f in fichiers}
    total = sum(tailles.values())
    q = shlex.quote
    parts = {f: f"{dossier}/{_partiel(f)}" for f in fichiers}
    # deja arrive (en tout ou partie) + place libre
    rep = _distant(hote, f"cd {q(dossier)} || exit 1\n" + "\n".join(
        f"stat -c %s {q(p)} 2>/dev/null || echo 0" for p in parts.values())
        + "\ndf -PB1 . | awk 'NR==2{print $4}'").split()
    la = {f: int(x) for f, x in zip(fichiers, rep)}
    reste = total - sum(min(la[f], tailles[f]) for f in fichiers)
    if int(rep[-1]) < reste + 2e9:
        raise RuntimeError(f"Pas assez de place sur le serveur : {reste / 1e9:.1f} Go à envoyer, "
                           f"{int(rep[-1]) / 1e9:.1f} Go libres.")
    fait = 0
    for f in fichiers:
        debut = la[f] if la[f] <= tailles[f] else 0
        fait += debut
        if debut < tailles[f] or tailles[f] == 0:
            _pousser(hote, f, parts[f], debut, fait, total, progres)
            fait += tailles[f] - debut
    # tout est la : controle des tailles, puis mise en place d'un coup
    verif = "\n".join(f'[ "$(stat -c %s {q(parts[f])})" = {tailles[f]} ] || exit 3' for f in fichiers)
    pose = "\n".join(f"mv -f {q(parts[f])} {q(dossier + '/' + os.path.basename(f))}" for f in fichiers)
    _distant(hote, f"set -e\n{verif}\nchmod 644 " + " ".join(q(p) for p in parts.values())
             + f"\n{pose}")
    if conf.get("apres"):                # ex. reindexer tout de suite ; le film est deja en place
        try:
            _distant(hote, conf["apres"])
        except RuntimeError as e:
            moteur.journal(f"Commande après envoi : {e}")
    if progres:
        progres("Envoi", 1.0)
    return fichiers


def _pousser(hote, f, part, debut, fait, total, progres):
    redir = ">>" if debut else ">"
    with tempfile.TemporaryFile() as err, open(f, "rb") as fh:
        fh.seek(debut)
        p = subprocess.Popen(_ssh(hote, f"cat {redir} {shlex.quote(part)}"), stdin=subprocess.PIPE,
                             stdout=subprocess.DEVNULL, stderr=err, creationflags=moteur._SANS_FENETRE)
        try:
            while bloc := fh.read(BLOC):
                p.stdin.write(bloc)
                fait += len(bloc)
                if progres:
                    progres("Envoi", fait / total)
            p.stdin.close()
            ok = p.wait() == 0
        except OSError:
            p.wait()
            ok = False
        except BaseException:            # arret demande : ce qui est arrive sera repris
            p.kill()
            p.wait()
            raise
        if not ok:
            err.seek(0)
            raise RuntimeError("L'envoi a été coupé. Relance-le : il reprendra où il en était. "
                               + err.read().decode("utf-8", "replace").strip()[-200:])
