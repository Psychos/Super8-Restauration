"""Fenetre de l'outil Super 8 : une liste de films, quelques options, apercu, restauration.

La liste continue toute seule apres une coupure : elle est enregistree, Windows la relance
a l'ouverture de session (cle RunOnce) et chaque film reprend au dernier morceau termine.
"""
import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
import traceback
import tkinter as tk
from dataclasses import asdict, replace
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

import envoi
import moteur

try:   # glisser-deposer des fichiers depuis l'Explorateur
    from tkinterdnd2 import DND_FILES, TkinterDnD
    _Racine = TkinterDnD.Tk
except Exception:
    DND_FILES, _Racine = None, tk.Tk

VIDEOS = (".mp4", ".mov", ".avi", ".mkv", ".m4v")

ICI = os.path.dirname(os.path.abspath(__file__))
DOSSIER_DEFAUT = os.path.expanduser(r"~\Videos")
REGLAGES = os.path.join(moteur.dossier_app(), "reglages.json")
LISTE = os.path.join(moteur.dossier_app(), "file.json")
SANS_FENETRE = getattr(subprocess, "CREATE_NO_WINDOW", 0)

ATTENTE, EN_COURS, TERMINE, ERREUR, ARRETE = "En attente", "En cours", "Terminé", "Erreur", "Arrêté"


class Annule(Exception):
    pass


def _lire_json(f, defaut):
    try:
        with open(f, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return defaut


def _ecrire_json(f, d):
    tmp = f + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(d, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, f)


journal = moteur.journal


def sortie_de(src):
    return os.path.splitext(src)[0] + " - Restauré.mp4"


def restaure_de(src):
    """Le film restaure le plus recent : a cote de l'original ou range dans un sous-dossier."""
    dossier, nom = os.path.split(sortie_de(src))
    try:
        lieux = [dossier] + [e.path for e in os.scandir(dossier) if e.is_dir()]
    except OSError:
        return None
    fs = [f for d in lieux if os.path.isfile(f := os.path.join(d, nom))]
    return max(fs, key=os.path.getmtime) if fs else None


def mmss(t):
    m, s = divmod(int(t), 60)
    return f"{m} min {s:02d} s"


def duree_txt(t):
    t = int(t)
    if t >= 3600:
        return f"{t // 3600} h {t % 3600 // 60:02d} min"
    return f"{t // 60} min {t % 60:02d} s"


def reprise_auto(active):
    """Relance automatique de la liste a la prochaine ouverture de session."""
    import winreg
    cle = r"Software\Microsoft\Windows\CurrentVersion\RunOnce"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, cle, 0, winreg.KEY_SET_VALUE) as k:
            if active:
                exe = sys.executable
                if not exe.lower().endswith("pythonw.exe"):
                    w = os.path.join(os.path.dirname(exe), "pythonw.exe")
                    exe = w if os.path.exists(w) else exe
                winreg.SetValueEx(k, "Super8", 0, winreg.REG_SZ,
                                  f'"{exe}" "{os.path.join(ICI, "interface.py")}" --reprendre')
            else:
                try:
                    winreg.DeleteValue(k, "Super8")
                except FileNotFoundError:
                    pass
    except OSError:
        pass


def rester_eveille(actif):
    """Empeche la mise en veille pendant le travail (appele dans le fil de travail)."""
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | (0x1 if actif else 0))
    except Exception:
        pass


def photo(img_bgr):
    return ImageTk.PhotoImage(Image.fromarray(img_bgr[..., ::-1].copy()))


class Fenetre(_Racine):
    def __init__(self, reprendre=False):
        super().__init__()
        self.title("Restauration Super 8")
        self.resizable(False, False)
        self.msgs = queue.Queue()
        self.items = []            # {"src", "etat"}
        self.travail = None        # fil de restauration (liste ou apercu)
        self.analyse_en_cours = False
        self.stop = False
        self.pause = False
        self.en_liste = False
        self.opts_liste = None
        self.t_pause = None
        self.estim = None          # (temps de depart, avancement de depart)
        self.etape = None
        self._apercu_job = None
        self._miniature = None

        r = _lire_json(REGLAGES, {})
        self.dossier = r.get("dossier", DOSSIER_DEFAUT)
        pad = dict(padx=6, pady=3)
        f = ttk.Frame(self, padding=12)
        f.grid()

        # --- liste des films
        ttk.Label(f, text="Films à restaurer :").grid(row=0, column=0, sticky="w", **pad)
        self.arbre = ttk.Treeview(f, columns=("etat",), height=6, selectmode="browse")
        self.arbre.heading("#0", text="Film")
        self.arbre.heading("etat", text="État")
        self.arbre.column("#0", width=400)
        self.arbre.column("etat", width=190)
        self.arbre.grid(row=1, column=0, rowspan=4, sticky="nsew", **pad)
        self.arbre.bind("<<TreeviewSelect>>", lambda e: self.selection())
        self.arbre.bind("<Delete>", lambda e: self.retirer())
        # changer l'ordre : cliquer sur un film et le faire glisser plus haut ou plus bas
        self.arbre.bind("<B1-Motion>", self._glisser)
        self.arbre.bind("<ButtonRelease-1>", lambda e: self.arbre.config(cursor=""))
        if DND_FILES:
            for w in (self, self.arbre):
                w.drop_target_register(DND_FILES)
                w.dnd_bind("<<Drop>>", self._deposer)
        self.b_ajout = ttk.Button(f, text="Ajouter…", command=self.ajouter)
        self.b_ajout.grid(row=1, column=1, sticky="we", **pad)
        self.b_retirer = ttk.Button(f, text="Retirer", command=self.retirer)
        self.b_retirer.grid(row=2, column=1, sticky="we", **pad)
        self.b_teintes = ttk.Button(f, text="Teintes des scènes…", command=lambda: self.analyse_puis("teintes"))
        self.b_teintes.grid(row=3, column=1, sticky="we", **pad)
        self.b_planche = ttk.Button(f, text="Planche des scènes", command=lambda: self.analyse_puis("planche"))
        self.b_planche.grid(row=4, column=1, sticky="we", **pad)
        self.info = ttk.Label(f, text="", foreground="#555")
        self.site = envoi.config()     # serveur personnel (facultatif) : sinon pas de bouton
        self.info.grid(row=5, column=0, columnspan=1 if self.site else 2, sticky="w", **pad)
        self.b_envoi = ttk.Button(f, text="Envoyer sur le site…", command=self.envoyer)
        if self.site:
            self.b_envoi.grid(row=5, column=1, sticky="we", **pad)

        # --- options
        opts = ttk.LabelFrame(f, text="Options", padding=8)
        opts.grid(row=6, column=0, columnspan=2, sticky="we", pady=6)
        self.res = tk.StringVar(value=r.get("resolution", "Originale"))
        self.net = tk.StringVar(value=r.get("nettoyage", "Normal"))
        self.fmt = tk.StringVar(value=r.get("format", "Standard (conseillé)"))
        if self.fmt.get() not in moteur.FORMATS:
            self.fmt.set("Standard (conseillé)")
        self.widgets_opts = []
        for ligne, (txt, var, vals, larg) in enumerate((
                ("Résolution", self.res, list(moteur.RESOLUTIONS), 14),
                ("Nettoyage", self.net, list(moteur.NETTOYAGE), 14),
                ("Fichier vidéo", self.fmt, list(moteur.FORMATS), 30))):
            ttk.Label(opts, text=txt).grid(row=ligne, column=0, sticky="w", padx=6, pady=3)
            cb = ttk.Combobox(opts, textvariable=var, values=vals, state="readonly", width=larg)
            cb.grid(row=ligne, column=1, sticky="w", padx=6)
            self.widgets_opts.append(cb)
        self.couleurs = tk.BooleanVar(value=r.get("couleurs", True))
        self.stab = tk.BooleanVar(value=r.get("stabiliser", True))
        self.rebuts = tk.BooleanVar(value=r.get("rebuts", True))
        self.v18 = tk.BooleanVar(value=r.get("vitesse_origine", False))
        self.fps60 = tk.BooleanVar(value=r.get("fps60", False))
        cases = (("Raviver les couleurs", self.couleurs), ("Stabiliser l'image", self.stab),
                 ("Couper amorces, flashs et images blanches", self.rebuts),
                 ("Vitesse d'origine (18 i/s)", self.v18), ("Fluide 60 i/s", self.fps60))
        for k, (txt, var) in enumerate(cases):
            c = ttk.Checkbutton(opts, text=txt, variable=var, command=self.memoriser)
            c.grid(row=k if k < 3 else k - 3, column=2 if k < 3 else 3, sticky="w", padx=14)
            self.widgets_opts.append(c)
        for v in (self.res, self.net, self.fmt):
            v.trace_add("write", lambda *a: self.memoriser())

        # --- apercu a l'endroit choisi
        ap = ttk.LabelFrame(f, text="Aperçu", padding=8)
        ap.grid(row=7, column=0, columnspan=2, sticky="we", pady=6)
        self.vue = ttk.Label(ap, text="(choisis un film dans la liste)", width=40, anchor="center")
        self.vue.grid(row=0, column=0, rowspan=4, padx=6)
        self.pos = tk.DoubleVar(value=0)
        self.curseur = ttk.Scale(ap, from_=0, to=1, variable=self.pos, length=300,
                                 command=lambda v: self.deplacer())
        self.curseur.grid(row=0, column=1, sticky="we", padx=8)
        self.pos_txt = ttk.Label(ap, text="")
        self.pos_txt.grid(row=1, column=1, padx=8)
        self.b_apercu = ttk.Button(ap, text="Aperçu 10 s ici (avant / après)", command=self.apercu)
        self.b_apercu.grid(row=2, column=1, padx=8, pady=4)
        ttk.Button(ap, text="Extraire une photo…", command=self.photo).grid(row=3, column=1, padx=8, pady=(0, 4))

        # --- actions
        b = ttk.Frame(f)
        b.grid(row=8, column=0, columnspan=2, pady=4)
        self.b_go = ttk.Button(b, text="Restaurer la liste", command=self.lancer_liste)
        self.b_go.grid(row=0, column=0, padx=6)
        self.b_pause = ttk.Button(b, text="Pause", command=self.basculer_pause, state="disabled")
        self.b_pause.grid(row=0, column=1, padx=6)
        self.b_stop = ttk.Button(b, text="Arrêter", command=self.arreter, state="disabled")
        self.b_stop.grid(row=0, column=2, padx=6)
        self.eteindre = tk.BooleanVar(value=False)
        ttk.Checkbutton(b, text="Éteindre le PC à la fin", variable=self.eteindre,
                        command=self.enregistrer_liste).grid(row=0, column=3, padx=14)

        self.barre = ttk.Progressbar(f, length=600, maximum=1.0)
        self.barre.grid(row=9, column=0, columnspan=2, **pad)
        self.etat = ttk.Label(f, text="Ajoute un ou plusieurs films pour commencer.")
        self.etat.grid(row=10, column=0, columnspan=2, sticky="w", **pad)

        self.protocol("WM_DELETE_WINDOW", self.quitter)
        self.charger_liste(reprendre)
        self.after(150, self.ecouter)

    # ------------------------------------------------------------------ liste
    def charger_liste(self, reprendre):
        d = _lire_json(LISTE, {})
        for it in d.get("films", []):
            if os.path.isfile(it.get("src", "")):
                etat = it.get("etat", ATTENTE)
                if etat == EN_COURS:
                    etat = ATTENTE
                self._inserer(it["src"], etat)
        if self.items:
            self.arbre.selection_set(self.items[0]["src"])
        restant = [it for it in self.items if it["etat"] == ATTENTE]
        if d.get("en_cours") and restant:
            self.eteindre.set(bool(d.get("eteindre")))
            self.opts_liste = d.get("options")
            if reprendre or messagebox.askyesno(
                    "Reprendre", f"La restauration de la liste a été interrompue "
                                 f"({len(restant)} film(s) restant(s)).\nLa reprendre maintenant ?"):
                self.after(800 if not reprendre else 4000, lambda: self.lancer_liste(reprise=True))
            else:
                self.enregistrer_liste(en_cours=False)
        elif reprendre:
            reprise_auto(False)

    def enregistrer_liste(self, en_cours=None):
        if en_cours is None:
            en_cours = self.en_liste
        try:
            _ecrire_json(LISTE, {"en_cours": en_cours, "eteindre": self.eteindre.get(),
                                 "options": self.opts_liste,
                                 "films": [{"src": it["src"], "etat": it["etat"]} for it in self.items]})
        except OSError:
            pass

    def report_callback_exception(self, *exc):
        """Sans console (pythonw), une erreur de la fenetre passerait inapercue."""
        journal("Fenêtre : " + "".join(traceback.format_exception(*exc)))

    def film(self, src):
        return next((it for it in self.items
                     if os.path.normcase(it["src"]) == os.path.normcase(src)), None)

    def _inserer(self, src, etat=ATTENTE):
        if self.film(src):
            return
        self.items.append({"src": src, "etat": etat})
        self.arbre.insert("", "end", iid=src, text=os.path.basename(src), values=(etat,))

    def rafraichir(self):
        for it in self.items:
            if self.arbre.exists(it["src"]):
                self.arbre.set(it["src"], "etat", it["etat"])

    def ajouter(self):
        ps = filedialog.askopenfilenames(
            title="Choisir les films", initialdir=self.dossier,
            filetypes=[("Vidéos", "*.mp4 *.mov *.avi *.mkv *.m4v"), ("Tous", "*.*")])
        if ps:
            self._ajouter_fichiers(ps)

    def _ajouter_fichiers(self, ps, du_dossier=False):
        ajoutes = []
        for p in ps:
            p = os.path.normpath(p)
            if os.path.isdir(p):   # un dossier depose : ses videos
                try:
                    noms = sorted(os.listdir(p))
                except OSError:
                    continue
                ajoutes += self._ajouter_fichiers(
                    [os.path.join(p, n) for n in noms if n.lower().endswith(VIDEOS)], True)
                continue
            n = os.path.basename(p)
            if not os.path.isfile(p) or any(x in n for x in (" - Restauré", " - Aperçu", " - Léger")):
                continue
            it = self.film(p)
            if it is None:
                # liste en marche : elle prendra ce film sans repasser par « Déjà restauré »
                if self.en_liste and not self._refaire(p):
                    continue
                self._inserer(p)
            else:                      # deja dans la liste : le remettre en attente
                p = it["src"]
                if not du_dossier and it["etat"] not in (ATTENTE, EN_COURS) \
                        and not (self.en_liste and not self._refaire(p)):
                    it["etat"] = ATTENTE
                    self.rafraichir()
            ajoutes.append(p)
        if ajoutes:
            self.dossier = os.path.dirname(ajoutes[0])
            self.memoriser()
            self.enregistrer_liste()
            self.arbre.selection_set(ajoutes[-1])
            self.arbre.see(ajoutes[-1])
        return ajoutes

    def _refaire(self, src):
        return not os.path.exists(sortie_de(src)) or messagebox.askyesno(
            "Déjà restauré", f"{os.path.basename(src)} a déjà une version restaurée.\n"
                             "La refaire (le fichier sera remplacé) ?")

    def _deposer(self, e):
        ps = [p for p in self.tk.splitlist(e.data)
              if os.path.isdir(p) or p.lower().endswith(VIDEOS)]
        if not ps or not self._ajouter_fichiers(ps):
            self.etat.config(text="Seules les vidéos (mp4, mov, avi, mkv…) peuvent être ajoutées.")
        return e.action

    def _glisser(self, e):
        src = self.choisi()
        cible = self.arbre.identify_row(e.y)
        if not src or not cible or cible == src:
            return
        self.arbre.config(cursor="sb_v_double_arrow")
        idx = self.arbre.index(cible)
        self.arbre.move(src, "", idx)
        it = next(x for x in self.items if x["src"] == src)
        ordre = [x for x in self.items if x is not it]
        ordre.insert(idx, it)
        self.items[:] = ordre          # meme liste : la restauration en cours suit le nouvel ordre
        self.enregistrer_liste()

    def retirer(self):
        src = self.choisi()
        if not src:
            return
        it = next(x for x in self.items if x["src"] == src)
        if it["etat"] == EN_COURS:
            messagebox.showinfo("Retirer", "Ce film est en cours de restauration.")
            return
        self.items.remove(it)
        self.arbre.delete(src)
        self.enregistrer_liste()
        self.selection()

    def choisi(self):
        s = self.arbre.selection()
        return s[0] if s else None

    def selection(self):
        src = self.choisi()
        if not src:
            self.info.config(text="")
            return
        try:
            fps, n, w, h = moteur.infos(src)
            self.duree = n / fps
            it = self.film(src)
            if it and it["etat"] == ERREUR and it.get("msg"):
                self.info.config(text="Erreur : " + it["msg"][:110])
            else:
                self.info.config(text=f"{os.path.basename(src)} : {w}×{h}, {fps:g} images/s, {mmss(self.duree)}")
            self.curseur.config(to=max(self.duree - 10, 0.1))
            self.pos.set(min(self.pos.get(), max(self.duree - 10, 0)) if self.pos.get() else
                         max(0.0, self.duree / 3 - 5))
            self.deplacer()
        except Exception:
            self.info.config(text="Impossible de lire cette vidéo.")

    # ------------------------------------------------------------------ reglages
    def options(self, **kw):
        return moteur.Options(resolution=self.res.get(), nettoyage=self.net.get(),
                              format=self.fmt.get(), couleurs=self.couleurs.get(),
                              stabiliser=self.stab.get(), rebuts=self.rebuts.get(),
                              vitesse_origine=self.v18.get(), fps60=self.fps60.get(), **kw)

    def memoriser(self):
        try:
            _ecrire_json(REGLAGES, {"resolution": self.res.get(), "nettoyage": self.net.get(),
                                    "format": self.fmt.get(), "couleurs": self.couleurs.get(),
                                    "stabiliser": self.stab.get(), "rebuts": self.rebuts.get(),
                                    "vitesse_origine": self.v18.get(), "fps60": self.fps60.get(),
                                    "dossier": self.dossier})
        except OSError:
            pass

    def verrouiller(self, oui):
        for w in self.widgets_opts:
            if isinstance(w, ttk.Combobox):
                w.config(state="disabled" if oui else "readonly")
            else:
                w.config(state="disabled" if oui else "normal")

    # ------------------------------------------------------------------ apercu
    def deplacer(self):
        t = self.pos.get()
        self.pos_txt.config(text=f"à {mmss(t)}")
        if self._apercu_job:
            self.after_cancel(self._apercu_job)
        self._apercu_job = self.after(200, self.miniature)

    def miniature(self):
        src = self.choisi()
        if not src:
            return
        img = moteur.image_a(src, self.pos.get(), 300)
        if img is not None:
            self._miniature = photo(img)
            self.vue.config(image=self._miniature, text="")

    def apercu(self):
        src = self.choisi()
        if not src or self.occupe():
            return
        t = float(self.pos.get())
        opt = self.options(debut=t, duree=10)
        opt.teintes = sorted(moteur.lire_teintes(src).items()) or None
        sortie = moteur.nom_libre(os.path.splitext(src)[0] + " - Aperçu.mp4")
        provisoire = not moteur.analyse_en_cache(src)
        self.debut_travail()
        self.etat.config(text=f"Aperçu à {mmss(t)}…")

        def tache():
            rester_eveille(True)
            try:
                moteur.restaurer(src, sortie, opt, self.progres, avant_apres=True)
                self.msgs.put(("apercu_fini", sortie, provisoire))
            except Annule:
                self.msgs.put(("apercu_annule",))
            except Exception as e:
                journal(f"Aperçu {src} : {traceback.format_exc()}")
                self.msgs.put(("erreur", str(e)))
            finally:
                rester_eveille(False)

        self.travail = threading.Thread(target=tache, daemon=True)
        self.travail.start()

    def photo(self):
        src = self.choisi()
        if src:
            opt = self.options()
            opt.teintes = sorted(moteur.lire_teintes(src).items()) or None
            FenetrePhoto(self, src, float(self.pos.get()), opt)

    # ------------------------------------------------------------------ envoi sur le site
    def envoyer(self):
        src = self.choisi()
        if not src or self.occupe():
            return
        film = restaure_de(src)
        if not film:
            messagebox.showinfo("Envoyer", "Ce film n'a pas encore de version restaurée.")
            return
        leger = "" if os.path.exists(envoi.nom_leger(film)) else \
            "\nUne version allégée sera d'abord fabriquée (quelques minutes)."
        if not messagebox.askyesno(
                "Envoyer sur le site", f"Envoyer « {os.path.basename(film)} » "
                f"({os.path.getsize(film) / 1e9:.1f} Go), ses planches et ses scènes ?{leger}\n\n"
                "S'il est déjà sur le site, il sera remplacé."):
            return
        self.debut_travail()
        self.etat.config(text="Préparation de l'envoi…")

        def tache():
            rester_eveille(True)
            try:
                envoi.envoyer(film, self.site, self.progres)
                journal(f"Envoyé : {film}")
                self.msgs.put(("envoi_fini", film))
            except Annule:
                self.msgs.put(("envoi_arrete",))
            except Exception as e:
                journal(f"Envoi de {film} : {traceback.format_exc()}")
                self.msgs.put(("erreur", str(e)))
            finally:
                rester_eveille(False)

        self.travail = threading.Thread(target=tache, daemon=True)
        self.travail.start()

    def _m_envoi_fini(self, film):
        self.fin_travail()
        self.barre["value"] = 1.0
        self.etat.config(text=f"Envoyé sur le site : {os.path.basename(film)}")

    def _m_envoi_arrete(self):
        self.fin_travail()
        self.barre["value"] = 0
        self.etat.config(text="Envoi arrêté. Il reprendra où il en était.")

    # ------------------------------------------------------------------ teintes / planche
    def analyse_puis(self, quoi):
        src = self.choisi()
        if not src:
            messagebox.showinfo("Film", "Choisis d'abord un film dans la liste.")
            return
        if self.analyse_en_cours:
            return
        self.analyse_en_cours = True
        for w in (self.b_teintes, self.b_planche):
            w.config(state="disabled")
        if not moteur.analyse_en_cache(src):
            self.info.config(text="Analyse du film (une seule fois par film)…")
        opt = self.options()
        opt.teintes = sorted(moteur.lire_teintes(src).items()) or None

        def cb(etape, x):
            self.msgs.put(("analyse", x))

        def tache():
            try:
                an = moteur.analyse(src, moteur.Options(), cb)
                if quoi == "planche":
                    # le fichier des chapitres suit le film deja restaure : ne pas l'ecraser
                    json_f = os.path.splitext(src)[0] + " - Scènes.json"
                    fichiers = moteur.planche_scenes(src, an, opt, chapitres=not (
                        os.path.exists(json_f) and os.path.exists(sortie_de(src))))
                    self.msgs.put(("planche", fichiers))
                else:
                    self.msgs.put(("teintes", src, an, opt))
            except Exception as e:
                journal(f"Analyse {src} : {traceback.format_exc()}")
                self.msgs.put(("analyse_erreur", str(e)))

        threading.Thread(target=tache, daemon=True).start()

    # ------------------------------------------------------------------ restauration
    def occupe(self):
        return self.travail is not None and self.travail.is_alive()

    def debut_travail(self):
        self.stop = False
        self.pause = False
        self.estim = None
        self.b_pause.config(state="normal", text="Pause")
        self.b_stop.config(state="normal")
        self.b_go.config(state="disabled")
        self.b_apercu.config(state="disabled")
        self.b_envoi.config(state="disabled")

    def fin_travail(self):
        self.b_pause.config(state="disabled", text="Pause")
        self.b_stop.config(state="disabled")
        self.b_go.config(state="normal")
        self.b_apercu.config(state="normal")
        self.b_envoi.config(state="normal")
        self.verrouiller(False)
        self.pause = False

    def progres(self, etape, x):
        while self.pause and not self.stop:
            time.sleep(0.3)
        if self.stop:
            raise Annule()
        self.msgs.put(("progres", etape, x))

    def lancer_liste(self, reprise=False):
        if self.occupe():
            return
        if not reprise or not self.opts_liste:
            for it in self.items:
                if it["etat"] in (ERREUR, ARRETE):
                    it["etat"] = ATTENTE
            a_faire = [it for it in self.items if it["etat"] == ATTENTE]
            if not a_faire:
                messagebox.showinfo("Liste", "Aucun film à restaurer dans la liste.")
                return
            deja = [it for it in a_faire if os.path.exists(sortie_de(it["src"]))]
            if deja and not messagebox.askyesno(
                    "Déjà restauré", "Ces films ont déjà une version restaurée :\n\n"
                    + "\n".join(os.path.basename(it["src"]) for it in deja)
                    + "\n\nLes refaire (les fichiers seront remplacés) ?"):
                for it in deja:
                    it["etat"] = TERMINE
            if not any(it["etat"] == ATTENTE for it in self.items):
                self.rafraichir()
                return
            self.opts_liste = asdict(self.options())
        self.rafraichir()
        self.en_liste = True
        self.verrouiller(True)
        self.debut_travail()
        self.enregistrer_liste(en_cours=True)
        reprise_auto(True)
        self.travail = threading.Thread(target=self.boucle_liste, daemon=True)
        self.travail.start()

    def boucle_liste(self):
        rester_eveille(True)
        try:
            while not self.stop:
                it = next((x for x in self.items if x["etat"] == ATTENTE), None)
                if it is None:
                    break
                src = it["src"]
                it["etat"] = EN_COURS
                self.msgs.put(("film", src))
                try:
                    opt = replace(moteur.options_depuis(self.opts_liste), debut=0.0, duree=None,
                                  teintes=sorted(moteur.lire_teintes(src).items()) or None)
                    deja = moteur.avancement_partiel(src, sortie_de(src), opt)
                    if deja:
                        journal(f"Reprise de {src} à {deja * 100:.0f} %")
                    moteur.restaurer(src, sortie_de(src), opt, self.progres)
                    it["etat"] = TERMINE
                    journal(f"Terminé : {src}")
                except Annule:
                    it["etat"] = ARRETE
                    break
                except Exception as e:
                    it["etat"], it["msg"] = ERREUR, str(e)
                    journal(f"Erreur sur {src} : {traceback.format_exc()}")
                    self.msgs.put(("erreur_film", src, str(e)))
                self.msgs.put(("maj",))
        finally:
            rester_eveille(False)
            self.msgs.put(("liste_finie", self.stop))

    def basculer_pause(self):
        self.pause = not self.pause
        if self.pause:
            self.t_pause = time.time()
            self.b_pause.config(text="Reprendre")
            self.etat.config(text="En pause. « Reprendre » pour continuer.")
        else:
            if self.estim and self.t_pause:
                t0, x0 = self.estim
                self.estim = (t0 + time.time() - self.t_pause, x0)
            self.b_pause.config(text="Pause")

    def arreter(self):
        self.stop = True
        self.pause = False
        self.etat.config(text="Arrêt en cours…")

    def quitter(self):
        if self.occupe():
            if not messagebox.askyesno("Quitter", "Un travail est en cours.\n"
                                       "L'arrêter et quitter ? Elle pourra reprendre plus tard, "
                                       "là où elle s'est arrêtée."):
                return
            self.stop = True
            self.pause = False
            self.travail.join(timeout=20)
        self.en_liste = False
        reprise_auto(False)
        for it in self.items:
            if it["etat"] == EN_COURS:
                it["etat"] = ARRETE
        self.enregistrer_liste(en_cours=False)
        self.memoriser()
        self.destroy()

    def fin_liste(self, arrete):
        self.en_liste = False
        self.fin_travail()
        reprise_auto(False)
        self.enregistrer_liste(en_cours=False)
        self.rafraichir()
        if arrete:
            self.barre["value"] = 0
            self.etat.config(text="Arrêté. « Restaurer la liste » reprendra là où ça s'est arrêté.")
            return
        faits = sum(it["etat"] == TERMINE for it in self.items)
        erreurs = [it for it in self.items if it["etat"] == ERREUR]
        self.barre["value"] = 1.0
        self.etat.config(text=f"Liste terminée : {faits} film(s) restauré(s)"
                              + (f", {len(erreurs)} en erreur." if erreurs else "."))
        try:
            import winsound
            winsound.PlaySound("SystemExclamation", winsound.SND_ALIAS | winsound.SND_ASYNC)
        except Exception:
            pass
        self.deiconify()
        self.lift()
        self.attributes("-topmost", True)
        self.after(1500, lambda: self.attributes("-topmost", False))
        if self.eteindre.get():
            self.extinction()
        else:
            messagebox.showinfo("Terminé", self.etat.cget("text"))

    def extinction(self):
        subprocess.run(["shutdown", "/s", "/t", "120", "/c",
                        "Restauration Super 8 terminée : le PC s'éteint dans 2 minutes."],
                       creationflags=SANS_FENETRE)
        top = tk.Toplevel(self)
        top.title("Extinction")
        top.attributes("-topmost", True)
        ttk.Label(top, text="La liste est terminée.\nLe PC va s'éteindre dans 2 minutes.",
                  padding=16, justify="center").pack()

        def annuler():
            subprocess.run(["shutdown", "/a"], creationflags=SANS_FENETRE)
            top.destroy()
            self.etat.config(text=self.etat.cget("text") + " Extinction annulée.")

        ttk.Button(top, text="Annuler l'extinction", command=annuler).pack(pady=(0, 14))

    # ------------------------------------------------------------------ messages du travail
    def ecouter(self):
        try:
            while True:
                m = self.msgs.get_nowait()
                getattr(self, "_m_" + m[0])(*m[1:])
        except queue.Empty:
            pass
        except Exception:                # une erreur d'affichage ne doit pas figer la fenetre
            journal(f"Fenêtre : {traceback.format_exc()}")
        try:
            self.after(150, self.ecouter)
        except tk.TclError:              # fenetre fermee entre-temps
            pass

    def _m_progres(self, etape, x):
        if self.pause:
            return
        self.barre["value"] = x
        prefixe = ""
        if self.en_liste:
            n_tot = len(self.items)
            cours = next((k for k, it in enumerate(self.items) if it["etat"] == EN_COURS), None)
            if cours is not None:
                prefixe = f"Film {cours + 1}/{n_tot} — "
        txt = f"{prefixe}{etape} : {x * 100:.0f} %"
        if etape in ("Restauration", "Version allégée", "Envoi"):
            if self.estim is None or self.etape != etape:
                self.etape = etape
                self.estim = (time.time(), x)
            t0, x0 = self.estim
            if x - x0 > 0.01:
                reste = (time.time() - t0) * (1 - x) / (x - x0)
                txt += f" (encore environ {duree_txt(reste)})"
        self.etat.config(text=txt)

    def _m_film(self, src):
        self.estim = None
        self.rafraichir()
        self.enregistrer_liste()

    def _m_maj(self):
        self.rafraichir()
        self.enregistrer_liste()

    def _m_liste_finie(self, arrete):
        self.fin_liste(arrete)

    def _m_erreur_film(self, src, txt):
        self.etat.config(text=f"Erreur sur {os.path.basename(src)} : {txt[:120]}")

    def _m_erreur(self, txt):
        self.fin_travail()
        self.etat.config(text="Erreur.")
        messagebox.showerror("Erreur", txt)

    def _m_apercu_fini(self, sortie, provisoire=False):
        self.fin_travail()
        self.barre["value"] = 1.0
        self.etat.config(text=f"Aperçu prêt : {os.path.basename(sortie)}"
                              + (" (cadrage provisoire : film pas encore analysé)" if provisoire else ""))
        try:
            os.startfile(sortie)
        except OSError:
            pass

    def _m_apercu_annule(self):
        self.fin_travail()
        self.barre["value"] = 0
        self.etat.config(text="Aperçu arrêté.")

    def _m_analyse(self, x):
        self.info.config(text=f"Analyse du film (une seule fois par film) : {x * 100:.0f} %")

    def _fin_analyse(self):
        self.analyse_en_cours = False
        for w in (self.b_teintes, self.b_planche):
            w.config(state="normal")
        self.selection()

    def _m_analyse_erreur(self, txt):
        self._fin_analyse()
        messagebox.showerror("Erreur", txt)

    def _m_planche(self, fichiers):
        self._fin_analyse()
        if not fichiers:
            messagebox.showinfo("Planche", "Aucune scène trouvée.")
            return
        self.info.config(text=f"Planche enregistrée : {os.path.basename(fichiers[0])}")
        try:
            os.startfile(fichiers[0])
        except OSError:
            pass

    def _m_photo(self, fen, sortie, erreur):
        if fen.winfo_exists():
            fen.b_ok.config(state="normal")
            fen.etat.config(text=f"Enregistrée : {os.path.basename(sortie)}" if sortie else "Erreur : " + erreur[:90])
        if sortie:
            try:
                os.startfile(sortie)
            except OSError:
                pass

    def _m_teintes(self, src, an, opt):
        self._fin_analyse()
        FenetreTeintes(self, src, an, opt)


class FenetrePhoto(tk.Toplevel):
    """Choisir une image au plus juste, puis en tirer une photo sans grain."""

    def __init__(self, parent, src, t, opt):
        super().__init__(parent)
        import cv2
        self.title("Photo — " + os.path.basename(src))
        self.resizable(False, False)
        self.src, self.opt, self.cap = src, opt, cv2.VideoCapture(src)
        self.fps, self.n, _, _ = moteur.infos(src)
        self.i, self.img = int(round(t * self.fps)), None
        self.vue = ttk.Label(self)
        self.vue.pack(padx=10, pady=(10, 4))
        b = ttk.Frame(self, padding=8)
        b.pack()
        s = int(round(self.fps))
        for k, (txt, d) in enumerate((("◀◀ 1 s", -s), ("◀ 1 image", -1), ("1 image ▶", 1), ("1 s ▶▶", s))):
            ttk.Button(b, text=txt, command=lambda d=d: self.aller(d)).grid(row=0, column=k, padx=4)
        self.b_ok = ttk.Button(b, text="Extraire cette photo", command=self.extraire)
        self.b_ok.grid(row=0, column=4, padx=(24, 4))
        self.etat = ttk.Label(self, text="Choisis l'image la plus nette (flèches gauche et droite).")
        self.etat.pack(pady=(0, 10))
        self.bind("<Left>", lambda e: self.aller(-1))
        self.bind("<Right>", lambda e: self.aller(1))
        self.bind("<Destroy>", lambda e: self.cap.release() if e.widget is self else None)
        self.transient(parent)
        self.focus_set()
        self.aller(0)

    def aller(self, d):
        import cv2
        i = max(0, min(self.n - 1, self.i + d))
        if d != 1 or i != self.i + 1:          # image suivante : lecture directe, sinon on se place
            self.cap.set(cv2.CAP_PROP_POS_FRAMES, i)
        ok, f = self.cap.read()
        if not ok:
            return
        self.i = i
        self.img = photo(cv2.resize(f, (800, int(f.shape[0] * 800 / f.shape[1])), interpolation=cv2.INTER_AREA))
        self.vue.config(image=self.img)

    def extraire(self):
        import photo as ph
        i, s = self.i, self.i / self.fps
        sortie = moteur.nom_libre(f"{os.path.splitext(self.src)[0]} - Photo {int(s // 60)}min"
                                  f"{int(s % 60):02d}s{i % int(round(self.fps)):02d}.jpg")
        self.b_ok.config(state="disabled")
        self.etat.config(text="Extraction…")
        msgs = self.master.msgs

        def tache():
            try:
                ph.extraire(self.src, i, sortie, self.opt)
                msgs.put(("photo", self, sortie, None))
            except Exception as e:
                journal(f"Photo de {self.src} : {traceback.format_exc()}")
                msgs.put(("photo", self, None, str(e)))

        threading.Thread(target=tache, daemon=True).start()


class FenetreTeintes(tk.Toplevel):
    """Une vignette par scene ; deux boutons pour la rendre plus froide ou plus chaude."""

    COLS = 4

    def __init__(self, parent, src, an, opt):
        super().__init__(parent)
        self.title("Teintes des scènes — " + os.path.basename(src))
        self.src, self.an, self.opt = src, an, opt
        self.valeurs = moteur.lire_teintes(src)
        self.photos = {}
        ttk.Label(self, padding=(12, 10, 12, 4),
                  text="Si une scène est trop bleue, clique « Plus chaud » ; trop jaune ou orange, "
                       "« Plus froid ».\nLa vignette montre le résultat.").pack(anchor="w")
        cadre = ttk.Frame(self)
        cadre.pack(fill="both", expand=True)
        self.toile = tk.Canvas(cadre, width=self.COLS * 262, height=620, highlightthickness=0)
        barre = ttk.Scrollbar(cadre, orient="vertical", command=self.toile.yview)
        self.toile.configure(yscrollcommand=barre.set)
        self.toile.pack(side="left", fill="both", expand=True)
        barre.pack(side="right", fill="y")
        grille = ttk.Frame(self.toile, padding=6)
        self.toile.create_window((0, 0), window=grille, anchor="nw")
        grille.bind("<Configure>", lambda e: self.toile.configure(scrollregion=self.toile.bbox("all")))
        self.bind("<MouseWheel>", lambda e: self.toile.yview_scroll(int(-e.delta / 120) * 2, "units"))

        fps = an.fps
        garde = moteur._garde(an, opt)
        self.cases = {}
        for k, sc in enumerate(an.scenes or []):
            debut = sc["debut"] + an.offset
            t = int(garde.searchsorted(sc["debut"])) / (18.0 if opt.vitesse_origine else fps)
            c = ttk.Frame(grille, padding=4)
            c.grid(row=k // self.COLS, column=k % self.COLS, padx=3, pady=3)
            img = ttk.Label(c)
            img.grid(row=0, column=0, columnspan=3)
            ttk.Label(c, text=f"Scène {k + 1} — {mmss(t)}").grid(row=1, column=0, columnspan=3)
            ttk.Button(c, text="Plus froid", width=10,
                       command=lambda d=debut: self.changer(d, -1)).grid(row=2, column=0)
            val = ttk.Label(c, width=9, anchor="center")
            val.grid(row=2, column=1)
            ttk.Button(c, text="Plus chaud", width=10,
                       command=lambda d=debut: self.changer(d, +1)).grid(row=2, column=2)
            self.cases[debut] = (sc, img, val)
            self.dessiner(debut)

        bas = ttk.Frame(self, padding=10)
        bas.pack(fill="x")
        ttk.Button(bas, text="Tout remettre à zéro", command=self.zero).pack(side="left")
        ttk.Button(bas, text="Enregistrer", command=self.enregistrer).pack(side="right")
        ttk.Button(bas, text="Annuler", command=self.destroy).pack(side="right", padx=8)
        self.transient(parent)
        self.focus_set()

    def dessiner(self, debut):
        sc, img, val = self.cases[debut]
        v = self.valeurs.get(debut, 0)
        b = moteur.vignette_scene(self.an, sc, self.opt, v, 240)
        if b is not None:
            self.photos[debut] = photo(b)
            img.config(image=self.photos[debut])
        val.config(text="normal" if v == 0 else (f"chaud +{v}" if v > 0 else f"froid {v}"))

    def changer(self, debut, d):
        self.valeurs[debut] = max(-5, min(5, self.valeurs.get(debut, 0) + d))
        self.dessiner(debut)

    def zero(self):
        self.valeurs = {}
        for d in self.cases:
            self.dessiner(d)

    def enregistrer(self):
        avant = moteur.lire_teintes(self.src)
        moteur.ecrire_teintes(self.src, self.valeurs)
        change = avant != moteur.lire_teintes(self.src)
        parent = self.master
        self.destroy()
        it = parent.film(self.src)
        if change and it and it["etat"] == TERMINE and messagebox.askyesno(
                "Teintes", "Ce film est déjà restauré : les nouvelles teintes n'y seront que s'il "
                           "est refait.\nLe remettre en attente ?"):
            it["etat"] = ATTENTE
            parent.rafraichir()
            parent.enregistrer_liste()


def deja_ouvert():
    """Deux fenetres travailleraient sur la meme liste et les memes fichiers : on n'en garde
    qu'une, ramenee devant. Le verrou disparait tout seul avec le programme."""
    try:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateMutexW.restype = ctypes.c_void_p
        deja_ouvert.verrou = k.CreateMutexW(None, False, "RestaurationSuper8")
        if ctypes.get_last_error() != 183:      # ERROR_ALREADY_EXISTS
            return False
        u = ctypes.windll.user32
        u.FindWindowW.restype = ctypes.c_void_p
        h = u.FindWindowW(None, "Restauration Super 8")
        if h:
            u.ShowWindow(ctypes.c_void_p(h), 9)
            u.SetForegroundWindow(ctypes.c_void_p(h))
        return True
    except Exception:
        return False


if __name__ == "__main__":
    if deja_ouvert():
        sys.exit(0)
    Fenetre(reprendre="--reprendre" in sys.argv).mainloop()
