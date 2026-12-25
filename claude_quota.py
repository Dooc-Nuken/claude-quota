"""Coupure quota Claude : à 85 % de la limite 5 h (--seuil), arrête les sessions Claude du PC.
Même coupure quand le quota hebdomadaire part trop vite (voir decision_hebdo).

Source du pourcentage : une sonde `claude -p` minimale (haiku, sans outils ni réglages, ~600 jetons) dont le flux
stream-json contient un `rate_limit_event` renvoyé par le serveur :
    {"type":"rate_limit_event","rate_limit_info":{..."unifiedWindows":{"five_hour":{"utilization":0.87,"resetsAt":...},
                                            "seven_day":{"utilization":0.32,"resetsAt":...}}}}
C'est le même chiffre que `rate_limits.five_hour.used_percentage` de la statusline (documentée), mais disponible
sans session interactive ouverte. Pas de chiffre lu = rien n'est coupé.

Arrêtés : Claude Desktop (avec ses sessions Code internes) et tous les `claude.exe` du CLI.
Épargnés : Jarvis, un assistant vocal local facultatif (le python qui exécute ~/.local/share/jarvis-pc/jarvis.py),
et tout ce qu'il a lancé. Sans Jarvis sur le PC, cette règle est sans effet.
Les autres processus lancés par une session arrêtée (shells, serveurs MCP, blender...) sont arrêtés avec elle.

Usage :
    python claude_quota.py            mode test : mesure, journalise, notifie « (test) », n'arrête rien
    python claude_quota.py --reel     coupure réelle
    python claude_quota.py --seuil 85 --pourcentage 90   (--pourcentage : forcer la valeur, pour tester sans sonde)
    python claude_quota.py --pourcentage-hebdo 70        (même chose pour le quota hebdo)
Une valeur forcée est refusée avec --reel : un test ne peut rien couper.

Après une coupure, rien n'est relancé tout seul :
    python claude_quota.py sessions         les sessions arrêtées par la coupure, et où elles en étaient
    python claude_quota.py annonce          pour Jarvis : le texte à dire si le quota est redescendu, sinon rien.
                                            Lue ici, l'annonce ne part pas en ntfy.
    python claude_quota.py relancer 2       ouvrir une session choisie (numéro de la liste, ou id)
    python claude_quota.py relancer --jusqua mardi-7h     tout relancer, sans surveillance : voir relance.py

Lever la coupure :
    --nuit 23h-9h                           (tâche planifiée) pas de coupure 5 h dans cette plage, toutes les nuits
    python claude_quota.py libre            aucune coupure, 5 h et semaine, jusqu'à la remise à zéro de la semaine
    python claude_quota.py libre --jusqua 9h     la même chose jusqu'à cette heure
    python claude_quota.py libre stop       surveiller à nouveau
Journal : ~/.local/share/claude-quota/journal.log. Sessions arrêtées : sessions_coupees.json, même dossier.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

MAISON = Path.home()
CLAUDE = MAISON / ".local" / "bin" / "claude.exe"
DONNEES = MAISON / ".local" / "share" / "claude-quota"
JOURNAL = DONNEES / "journal.log"
ETAT = DONNEES / "etat.json"
HISTORIQUE = DONNEES / "historique_hebdo.json"
COUPEES = DONNEES / "sessions_coupees.json"
QUOTA = DONNEES / "dernier_quota.json"  # lu par relance.py
REGISTRE = MAISON / ".claude" / "sessions"  # un <pid>.json par session Claude Code ouverte
TRANSCRIPTS = MAISON / ".claude" / "projects"
JARVIS = str(MAISON / ".local" / "share" / "jarvis-pc" / "jarvis.py").lower()
NTFY_URLS = MAISON / ".config" / "ntfy" / "urls"  # une adresse de sujet par ligne, essayées dans l'ordre
NTFY_JETON = MAISON / ".config" / "ntfy" / "token"  # facultatif
NOUVELLE_CONSOLE = 0x00000010  # CREATE_NEW_CONSOLE
SANS_FENETRE = 0x08000000  # CREATE_NO_WINDOW : pas de console qui clignote toutes les 2 min
HEURE, JOUR, SEMAINE = 3600, 86400, 7 * 86400
RESERVE = 3  # coupure levée : points gardés par relance.py, pour finir avant le blocage du serveur à 100 %


def log(msg):
    DONNEES.mkdir(parents=True, exist_ok=True)
    with open(JOURNAL, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} {msg}\n")


def env_propre():
    """Sans les variables d'une session Claude parente (comme Jarvis) : on utilise la connexion de l'utilisateur."""
    return {k: v for k, v in os.environ.items() if not k.upper().startswith(("CLAUDE", "ANTHROPIC"))}


def ecrire_json(chemin, donnees):
    """Écriture en une fois : Jarvis ou un autre passage ne lit jamais un fichier à moitié écrit."""
    provisoire = chemin.with_suffix(".tmp")
    provisoire.write_text(json.dumps(donnees, ensure_ascii=False, indent=2), encoding="utf-8")
    provisoire.replace(chemin)


def lire_quota():
    """{"five_hour": (pourcentage 0-100, resetsAt epoch), "seven_day": (...)}, ou None si la sonde n'a rien rendu.

    Une fenêtre absente de la réponse est absente du dictionnaire."""
    env = env_propre()
    env["VOIX_ABSENT_MIN"] = "1000000"  # lu par un crochet Stop d'appel vocal : pas d'appel pour la sonde
    cmd = [str(CLAUDE), "-p", "--model", "haiku", "--output-format", "stream-json", "--verbose",
           "--setting-sources", "", "--tools", "", "--system-prompt", ".", "--no-session-persistence",
           "--max-turns", "1", "ok"]
    try:
        sortie = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=90, env=env, cwd=str(DONNEES), creationflags=SANS_FENETRE).stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"sonde en échec : {e}")
        return None
    for ligne in sortie.splitlines():
        try:
            ev = json.loads(ligne)
        except ValueError:
            continue
        if ev.get("type") != "rate_limit_event":
            continue
        info = ev.get("rate_limit_info") or {}
        fenetres = dict(info.get("unifiedWindows") or {})
        if info.get("rateLimitType"):
            fenetres.setdefault(info["rateLimitType"], info)
        quotas = {nom: (float(f["utilization"]) * 100, f.get("resetsAt")) for nom, f in fenetres.items()
                  if nom in ("five_hour", "seven_day") and f and f.get("utilization") is not None}
        if quotas:
            return quotas
    log("sonde sans rate_limit_event : " + sortie[-300:].replace("\n", " "))
    return None


def lire_fin(nom, maintenant, duree_max):
    """Heure de fin écrite dans un fichier {"jusqua": epoch}, ou None.

    Au-delà de duree_max il est ignoré : un fichier oublié ou faux ne doit pas désactiver la coupure pour de bon."""
    try:
        jusqua = json.loads((DONNEES / nom).read_text(encoding="utf-8"))["jusqua"]
        return jusqua if maintenant < jusqua <= maintenant + duree_max else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def pause_5h(maintenant):
    """Fin de la pause de la coupure 5 h demandée par un autre programme (12 h au plus), ou None."""
    return lire_fin("pause_5h.json", maintenant, 12 * HEURE)


def fin_libre(maintenant):
    """Fin du mode libre demandé par l'utilisateur (commande libre, 7 jours au plus), ou None."""
    return lire_fin("libre.json", maintenant, SEMAINE)


def lire_plage(texte):
    """« 23h-9h » : (début, fin) en minutes depuis minuit, 12 h au plus. Une plage fausse est une erreur."""
    m = re.fullmatch(r"(\d{1,2})h(\d{2})?-(\d{1,2})h(\d{2})?", texte.strip().lower())
    if m:
        h1, m1, h2, m2 = (int(x or 0) for x in m.groups())
        debut, fin = h1 * 60 + m1, h2 * 60 + m2
        if h1 < 24 and h2 < 24 and m1 < 60 and m2 < 60 and 0 < (fin - debut) % 1440 <= 720:
            return debut, fin
    raise argparse.ArgumentTypeError(f"plage illisible ou de plus de 12 h : {texte} (exemple : 23h-9h)")


def fin_de_nuit(plage, maintenant):
    """Fin de la nuit en cours, ou None en dehors de la plage."""
    if not plage:
        return None
    debut, fin = plage
    d = datetime.fromtimestamp(maintenant)
    minute = d.hour * 60 + d.minute
    if not (debut <= minute < fin if debut < fin else minute >= debut or minute < fin):
        return None
    f = d.replace(hour=fin // 60, minute=fin % 60, second=0, microsecond=0)
    return (f if f > d else f + timedelta(days=1)).timestamp()


def suspension_5h(plage, maintenant):
    """(fin, raison) de ce qui lève la coupure 5 h en ce moment, ou None."""
    for fin, raison in ((fin_libre(maintenant), "mode libre"), (pause_5h(maintenant), "pause_5h.json"),
                        (fin_de_nuit(plage, maintenant), "nuit")):
        if fin:
            return fin, raison
    return None


def prochain_mardi_7h(maintenant):
    """Reset hebdo de secours, si le serveur ne donne pas resetsAt."""
    d = datetime.fromtimestamp(maintenant)
    mardi = (d + timedelta(days=(1 - d.weekday()) % 7)).replace(hour=7, minute=0, second=0, microsecond=0)
    return int((mardi if mardi > d else mardi + timedelta(days=7)).timestamp())


def meme_semaine(a, b):
    """Tolère un resetsAt qui bouge de quelques secondes : sinon, une coupure à chaque passage."""
    return a is not None and b is not None and abs(a - b) < HEURE


def part_ecoulee(reset, maintenant):
    return min(100.0, max(0.0, 100 * (1 - (reset - maintenant) / SEMAINE)))


def projeter(pct, reset, maintenant):
    """Enregistre la mesure, puis rend l'usage hebdo prévu au reset au rythme des dernières 24 h.

    None tant que la fenêtre n'a pas 24 h de mesures. Pas de moyenne depuis le début de semaine : 1 % une heure
    après le reset donnerait 168 %, et la marge sur la part écoulée ne servirait jamais."""
    try:
        mesures = json.loads(HISTORIQUE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        mesures = []
    mesures = [m for m in mesures if meme_semaine(m[2], reset)]
    if not mesures or maintenant - mesures[-1][0] >= HEURE / 2:
        mesures.append([int(maintenant), pct, reset])
    anciennes = [m for m in mesures if maintenant - m[0] >= JOUR]
    mesures = mesures[max(0, len(anciennes) - 1):]  # la plus récente de plus de 24 h sert de référence
    ecrire_json(HISTORIQUE, mesures)
    if not anciennes:
        return None
    t0, pct0, _ = anciennes[-1]
    return pct + max(0.0, pct - pct0) / (maintenant - t0) * max(0, reset - maintenant)


def decision_hebdo(pct, ecoule, projection, marge, plafond):
    """(motif, explication). Motif : "plafond", "rythme", ou None si on laisse tourner."""
    if pct > plafond:
        return "plafond", f"usage > {plafond:.0f} %"
    if pct > ecoule + marge:
        return "rythme", f"usage > part écoulée + {marge:.0f} points"
    if projection is not None and projection > plafond:
        return "rythme", f"projection au reset > {plafond:.0f} %"
    return None, "on laisse tourner"


def processus():
    """{pid: (ppid, chemin, ligne de commande)} de tout le PC."""
    ps = ("Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,ExecutablePath,CommandLine"
          " | ConvertTo-Json -Compress")
    sortie = subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=60, creationflags=SANS_FENETRE).stdout
    return {p["ProcessId"]: (p["ParentProcessId"], p.get("ExecutablePath") or "", p.get("CommandLine") or "")
            for p in json.loads(sortie)}


def descendants(racines, procs):
    enfants = {}
    for pid, (ppid, _, _) in procs.items():
        enfants.setdefault(ppid, []).append(pid)
    vus, pile = set(), list(racines)
    while pile:
        pid = pile.pop()
        if pid not in vus:
            vus.add(pid)
            pile.extend(enfants.get(pid, []))
    return vus


def est_desktop(chemin):
    c = chemin.lower()
    return c.endswith("\\claude.exe") and ("\\windowsapps\\claude_" in c or "\\anthropicclaude\\" in c)


def est_claude_code(chemin, cmd):
    c = chemin.lower()
    return (c.endswith("\\claude.exe") and not est_desktop(chemin)) or "@anthropic-ai\\claude-code" in cmd.lower()


def cibles(procs):
    """(PID à arrêter, PID protégés). Desktop : seulement le processus racine, ses enfants suivent dans la liste."""
    # Jarvis = le python qui exécute jarvis.py, et tout ce qu'il lance. Pas un simple « jarvis-pc » dans la ligne
    # de commande : un prompt de session qui cite le dossier suffirait à épargner cette session.
    protegés = descendants([pid for pid, (_, chemin, cmd) in procs.items()
                            if Path(chemin).name.lower().startswith("python") and JARVIS in cmd.lower()], procs)
    racines = []
    for pid, (ppid, chemin, cmd) in procs.items():
        parent = procs.get(ppid, (0, "", ""))[1]
        if est_desktop(chemin) and not est_desktop(parent):
            racines.append(pid)
        elif est_claude_code(chemin, cmd) and not est_desktop(parent) and not est_claude_code(parent, ""):
            racines.append(pid)
    # Pas de taskkill /T : un arbre qui contiendrait Jarvis le tuerait aussi. On liste les PID un par un.
    return sorted(descendants(racines, procs) - protegés - {os.getpid()}), protegés


def court(texte, n):
    texte = " ".join(re.sub(r"</?[a-z_-]+[^>]*>", " ", texte).split())
    return texte if len(texte) <= n else texte[:n - 1] + "…"


def ou_elle_en_etait(id_session):
    """Dernière demande, dernier message de Claude et outil en cours, lus dans le transcript."""
    demande = message = ""
    outils = {}
    for chemin in TRANSCRIPTS.glob(f"*/{id_session}.jsonl"):
        with open(chemin, encoding="utf-8", errors="replace") as f:
            for ligne in f:
                try:
                    ev = json.loads(ligne)
                except ValueError:
                    continue
                if ev.get("type") not in ("user", "assistant") or ev.get("isSidechain") or ev.get("isMeta"):
                    continue
                contenu = (ev.get("message") or {}).get("content") or []
                if isinstance(contenu, str):
                    contenu = [{"type": "text", "text": contenu}]
                for bloc in contenu:
                    if bloc.get("type") == "tool_use":
                        precision = (bloc.get("input") or {}).get("description") or ""
                        outils[bloc.get("id")] = f"{bloc.get('name')} {precision}".strip()
                    elif bloc.get("type") == "tool_result":
                        outils.pop(bloc.get("tool_use_id"), None)
                    elif bloc.get("type") == "text" and bloc["text"].strip():
                        if ev["type"] == "assistant":
                            message = bloc["text"]
                        elif not bloc["text"].startswith(("<system-reminder", "<command-", "<local-command",
                                                          "<task-notification")):
                            demande = bloc["text"]
                            outils = {}  # un outil interrompu avant cette demande n'est plus en cours
    return {"derniere_demande": court(demande, 300), "dernier_message": court(message, 300),
            "outil_en_cours": court(list(outils.values())[-1], 150) if outils else ""}


def sessions_ouvertes(pids, procs):
    """Fiches du registre pour ces PID. Une fiche survit à un arrêt forcé : on vérifie que le PID est bien Claude."""
    fiches = []
    for pid in pids:
        if pid not in procs or not est_claude_code(procs[pid][1], procs[pid][2]):
            continue
        try:
            fiche = json.loads((REGISTRE / f"{pid}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if fiche.get("sessionId"):
            fiches.append(fiche)
    return fiches


def lire_coupure():
    try:
        return json.loads(COUPEES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def reprise_depuis(s):
    """Le transcript a bougé après la coupure : l'utilisateur a rouvert la session. 2 min de marge pour l'arrêt."""
    limite = datetime.fromisoformat(s["coupee_le"]).timestamp() + 120
    return any(t.stat().st_mtime > limite for t in TRANSCRIPTS.glob(f"*/{s['id']}.jsonl"))


def retenir_sessions(tuer, procs, raison, reset_5h, maintenant):
    """Écrit COUPEES avant la coupure. Les sessions d'avant, pas encore relancées, restent 7 jours dans la liste."""
    sessions = []
    date = datetime.fromtimestamp(maintenant).isoformat(timespec="seconds")
    for fiche in sessions_ouvertes(tuer, procs):
        if not any(TRANSCRIPTS.glob(f"*/{fiche['sessionId']}.jsonl")):
            continue  # ouverte mais jamais utilisée : rien à reprendre
        s = {"id": fiche["sessionId"], "nom": fiche.get("name") or "sans nom", "dossier": fiche.get("cwd") or "",
             "type": "Desktop" if fiche.get("entrypoint") == "claude-desktop" else "CLI",
             "occupee": fiche.get("status") == "busy", "coupee_le": date, "relancee_le": None}
        try:
            s.update(ou_elle_en_etait(s["id"]))
        except OSError as e:
            log(f"transcript illisible pour {s['id']} : {e}")
        sessions.append(s)
    if not sessions:
        return
    ancienne = lire_coupure()
    if ancienne:
        ids = {s["id"] for s in sessions}
        semaine = datetime.fromtimestamp(maintenant - SEMAINE).isoformat(timespec="seconds")
        sessions = [s for s in ancienne["sessions"] if s["id"] not in ids and not s["relancee_le"]
                    and s["coupee_le"] > semaine and not reprise_depuis(s)] + sessions
    ecrire_json(COUPEES, {"coupee_le": date, "raison": raison, "reset_5h": reset_5h, "annonce_prete_le": None, "annoncee_par": None,
                          "sessions": sessions})
    log(f"sessions retenues : {', '.join(s['nom'] for s in sessions)}")


def decrire(s, n=100):
    if s.get("occupee"):
        etat = "en plein travail" + (f" ({court(s['outil_en_cours'], n)})" if s.get("outil_en_cours") else "")
    else:
        etat = "en attente de toi"
    if s.get("derniere_demande"):
        etat += f", dernière demande : {court(s['derniere_demande'], n)}"
    return f"{s['nom']} ({s['type']}, dossier {Path(s['dossier']).name}) : {etat}"


def texte_annonce(coupure):
    s = coupure["sessions"]
    liste = "\n".join(f"{i}. {decrire(x)}" for i, x in enumerate(s, 1))
    debut = "1 session Claude avait été coupée" if len(s) == 1 else f"{len(s)} sessions Claude avaient été coupées"
    return f"Le quota Claude est redescendu. {debut} :\n{liste}\nLesquelles veux-tu relancer ?"


def annoncer_retour(quotas, motif_hebdo, maintenant, seuil_bas, delai):
    """Quota redescendu : l'annonce attend Jarvis (commande annonce) pendant `delai` min, puis part en ntfy."""
    coupure = lire_coupure()
    if not coupure or coupure["annoncee_par"]:
        return
    if not coupure["annonce_prete_le"]:
        if "five_hour" not in quotas or "seven_day" not in quotas or motif_hebdo:
            return
        if maintenant < (coupure["reset_5h"] or 0) or quotas["five_hour"][0] >= seuil_bas:
            return
        coupure["annonce_prete_le"] = int(maintenant)
        ecrire_json(COUPEES, coupure)
        log(f"quota redescendu : annonce prête pour Jarvis, ntfy dans {delai} min s'il ne la lit pas")
    elif maintenant - coupure["annonce_prete_le"] >= delai * 60:
        if notifier("Quota Claude : sessions a relancer ?", texte_annonce(coupure)[:3500]):
            coupure["annoncee_par"] = "ntfy"
            ecrire_json(COUPEES, coupure)
            log("retour du quota annoncé par ntfy")


def commande_annonce():
    coupure = lire_coupure()
    if coupure and coupure["annonce_prete_le"] and not coupure["annoncee_par"]:
        print(texte_annonce(coupure))
        coupure["annoncee_par"] = "jarvis"
        ecrire_json(COUPEES, coupure)
        log("retour du quota annoncé par Jarvis")
    return 0


def commande_sessions():
    coupure = lire_coupure()
    if not coupure:
        print("Aucune session coupée.")
        return 0
    print(f"Coupure du {coupure['coupee_le']} : {coupure['raison']}")
    for i, s in enumerate(coupure["sessions"], 1):
        print(f"\n{i}. {decrire(s, 300)}\n   id {s['id']}\n   dossier {s['dossier']}")
        if s.get("dernier_message"):
            print(f"   dernier message de Claude : {s['dernier_message']}")
        if s["relancee_le"]:
            print(f"   relancée le {s['relancee_le']}")
    return 0


def commande_relancer(choix):
    """Ouvre `claude --resume <id>` dans une nouvelle console. Jamais deux fois la même session."""
    coupure = lire_coupure()
    sessions = coupure["sessions"] if coupure else []
    trouvees = [s for i, s in enumerate(sessions, 1) if choix in (str(i), s["id"])]
    if not trouvees:
        print(f"Session inconnue : {choix}. Liste : claude_quota.py sessions")
        return 1
    s = trouvees[0]
    if s["relancee_le"]:
        print(f"{s['nom']} : déjà relancée le {s['relancee_le']}")
        return 1
    procs = processus()
    if any(f["sessionId"] == s["id"] for f in sessions_ouvertes(procs, procs)):
        print(f"{s['nom']} : déjà ouverte")
        return 1
    if not Path(s["dossier"]).is_dir():
        print(f"{s['nom']} : dossier introuvable, {s['dossier']}")
        return 1
    subprocess.Popen([str(CLAUDE), "--resume", s["id"]], cwd=s["dossier"], env=env_propre(),
                     creationflags=NOUVELLE_CONSOLE)
    s["relancee_le"] = datetime.now().isoformat(timespec="seconds")
    ecrire_json(COUPEES, coupure)
    log(f"session relancée à la demande : {s['nom']} {s['id']}")
    print(f"{s['nom']} : relancée dans une nouvelle fenêtre")
    return 0


def reset_hebdo_mesure(maintenant):
    """Prochaine remise à zéro de la semaine d'après la dernière mesure, ou None."""
    try:
        reset = json.loads(HISTORIQUE.read_text(encoding="utf-8"))[-1][2]
        return reset if maintenant < reset <= maintenant + SEMAINE else None
    except (OSError, ValueError, LookupError, TypeError):
        return None


def finir_libre(reset):
    """Semaine remise à zéro en avance : le mode libre demandé pour l'ancienne semaine s'arrête avec elle."""
    fichier = DONNEES / "libre.json"
    try:
        semaine = json.loads(fichier.read_text(encoding="utf-8")).get("semaine")
    except (OSError, ValueError, AttributeError):
        return
    if semaine and reset and not meme_semaine(semaine, reset):
        fichier.unlink(missing_ok=True)
        log("mode libre terminé : la semaine a été remise à zéro")


def commande_libre(choix, jusqua):
    """Mode libre : aucune coupure jusqu'à l'heure donnée, ou pour la semaine en cours. Il se termine tout seul."""
    fichier = DONNEES / "libre.json"
    if choix == "stop":
        fichier.unlink(missing_ok=True)
        log("mode libre arrêté")
        print("Mode libre arrêté : les limites sont de nouveau surveillées, dès le prochain passage.")
        return 0
    maintenant, semaine = time.time(), None
    if jusqua:
        import relance  # ici seulement : relance importe ce module
        try:
            fin = min(relance.lire_heure(jusqua, maintenant), maintenant + SEMAINE)
        except ValueError as e:
            print(e)
            return 1
    else:
        fin = semaine = reset_hebdo_mesure(maintenant)
        if not fin:
            print("Remise à zéro de la semaine inconnue : donne une heure, par exemple --jusqua mardi-7h.")
            return 1
    DONNEES.mkdir(parents=True, exist_ok=True)
    ecrire_json(fichier, {"jusqua": int(fin), "semaine": semaine})
    quand = datetime.fromtimestamp(fin).strftime("%d/%m à %H h %M")
    log(f"mode libre jusqu'au {quand}")
    print(f"Mode libre jusqu'au {quand} : aucune session n'est coupée, ni sur 5 h ni sur la semaine. "
          "Pour arrêter : claude_quota.py libre stop")
    return 0


def notifier(titre, texte, escalade=True):
    """Envoie à la première adresse ntfy qui répond. False si rien n'est parti, ou si ntfy n'est pas configuré."""
    try:
        urls = [u.strip() for u in NTFY_URLS.read_text(encoding="utf-8").splitlines() if u.strip()]
    except FileNotFoundError:
        return False
    jeton = NTFY_JETON.read_text().strip() if NTFY_JETON.exists() else ""
    for url in urls:
        req = urllib.request.Request(url, data=texte.encode("utf-8"), method="POST", headers={
            "Title": titre,  # titres en ASCII : en-tête HTTP latin-1
            **({"Authorization": f"Bearer {jeton}"} if jeton else {}),
            **({"X-Escalade": "voix"} if escalade else {})})
        try:
            urllib.request.urlopen(req, timeout=10)
            return True
        except OSError as e:
            log(f"notification en échec sur {url} : {e}")
    return False


def lire_etat():
    try:
        return json.loads(ETAT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def deja_fait(etat, cle, reset):
    if cle.startswith(("hebdo_", "coupe_hebdo_")):
        return meme_semaine(etat.get(cle), reset)
    return cle in etat and etat[cle] == reset


def noter_quota(quotas, projection, args, maintenant):
    """Pour relance.py : peut-on travailler ? Un peu avant les seuils de coupure, pour s'arrêter proprement."""
    if "five_hour" not in quotas or "seven_day" not in quotas:
        return
    pct5, (pct7, reset7) = quotas["five_hour"][0], quotas["seven_day"]
    ecoule = part_ecoulee(reset7 or prochain_mardi_7h(maintenant), maintenant)
    seuil5 = 100 - RESERVE if suspension_5h(args.nuit, maintenant) else args.seuil - 5
    if fin_libre(maintenant):
        semaine_ok = pct7 < 100 - RESERVE
    else:
        semaine_ok = not decision_hebdo(pct7, ecoule, projection, args.marge_hebdo - 3, args.plafond_hebdo - 3)[0]
    ecrire_json(QUOTA, {"mesure_le": int(maintenant), "relance_possible": pct5 < seuil5 and semaine_ok,
                        "resume": f"5 h à {pct5:.0f} %, hebdo à {pct7:.0f} %"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reel", action="store_true", help="arrêter vraiment les sessions (sinon : mode test)")
    ap.add_argument("--seuil", type=float, default=85.0)
    ap.add_argument("--marge", type=int, default=15, help="pas de coupure 5 h si le reset arrive dans moins de N min")
    ap.add_argument("--marge-hebdo", type=float, default=15.0,
                    help="points d'avance permis sur la part de semaine écoulée")
    ap.add_argument("--plafond-hebdo", type=float, default=95.0,
                    help="usage hebdo, réel ou projeté au reset, à ne pas dépasser")
    ap.add_argument("--pourcentage", type=float, help="forcer le pourcentage 5 h (test, sans sonde)")
    ap.add_argument("--pourcentage-hebdo", type=float, help="forcer le pourcentage hebdo (test, sans sonde)")
    ap.add_argument("--seuil-bas", type=float, default=30.0,
                    help="après une coupure, prévenir quand la fenêtre 5 h neuve est sous ce pourcentage")
    ap.add_argument("--delai-jarvis", type=int, default=5,
                    help="minutes laissées à Jarvis pour lire l'annonce avant la notification ntfy")
    ap.add_argument("--nuit", type=lire_plage, metavar="DEBUT-FIN",
                    help="pas de coupure 5 h dans cette plage, toutes les nuits : 23h-9h")
    ap.add_argument("commande", nargs="?", choices=["sessions", "annonce", "relancer", "libre"],
                    help="sans commande : mesurer le quota, et couper si besoin avec --reel")
    ap.add_argument("choix", nargs="?", help="relancer : numéro ou id d'une session de la liste ; libre : stop")
    ap.add_argument("--jusqua", metavar="HEURE", help="relancer tout, ou mode libre, jusqu'à cette heure : mardi-7h, 7h30")
    ap.add_argument("--ici", action="store_true", help="avec --jusqua : rester au premier plan")
    args = ap.parse_args()
    if args.commande:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        if args.commande == "sessions":
            return commande_sessions()
        if args.commande == "annonce":
            return commande_annonce()
        if args.commande == "libre":
            if args.choix not in (None, "stop") or (args.choix and args.jusqua):
                ap.error("libre : rien, --jusqua HEURE, ou stop")
            return commande_libre(args.choix, args.jusqua)
        if bool(args.choix) == bool(args.jusqua):
            ap.error("relancer : donner une session (numéro ou id), ou --jusqua HEURE pour tout relancer")
        if args.choix:
            return commande_relancer(args.choix)
        import relance  # ici seulement : relance importe ce module
        return relance.lancer(args.jusqua, args.ici)
    force = args.pourcentage is not None or args.pourcentage_hebdo is not None
    if force and args.reel:
        ap.error("une valeur forcée sert aux tests : refusée avec --reel")
    mode = "RÉEL" if args.reel else "test"
    DONNEES.mkdir(parents=True, exist_ok=True)
    maintenant = time.time()

    if force:
        quotas = {}
        if args.pourcentage is not None:
            quotas["five_hour"] = (args.pourcentage, int(maintenant) + HEURE)
        if args.pourcentage_hebdo is not None:
            quotas["seven_day"] = (args.pourcentage_hebdo, None)
    else:
        quotas = lire_quota()
    if not quotas:
        log(f"[{mode}] pourcentage inconnu : rien n'est fait")
        return 1

    if not force and "seven_day" in quotas:
        finir_libre(quotas["seven_day"][1])

    # Chaque limite dépassée : clé de notification, clé de coupure, reset, raison, heure du reset.
    depassements, motif, projection = [], None, None
    if "five_hour" in quotas:
        pct, reset = quotas["five_hour"]
        heure_reset = datetime.fromtimestamp(reset).strftime("%H h %M") if reset else "?"
        if pct < args.seuil:
            log(f"[{mode}] 5 h : {pct:.0f} % < {args.seuil:.0f} %, reset {heure_reset}")
        elif reset and reset - maintenant < args.marge * 60:
            log(f"[{mode}] 5 h : {pct:.0f} %, mais reset à {heure_reset} dans moins de {args.marge} min : "
                "pas de coupure 5 h")
        elif suspension_5h(args.nuit, maintenant):
            fin, raison = suspension_5h(args.nuit, maintenant)
            fin = datetime.fromtimestamp(fin).strftime("%d/%m à %H h %M")
            log(f"[{mode}] 5 h : {pct:.0f} %, mais coupure 5 h en pause jusqu'au {fin} ({raison})")
        else:
            log(f"[{mode}] 5 h : {pct:.0f} % >= {args.seuil:.0f} %, reset {heure_reset} : limite dépassée")
            depassements.append((mode, "coupe", reset, f"Limite 5 h à {pct:.0f} %", f"à {heure_reset}"))
    elif not force:
        log(f"[{mode}] 5 h : inconnu")

    if "seven_day" in quotas:
        pct, reset = quotas["seven_day"]
        reset = reset or prochain_mardi_7h(maintenant)
        heure_reset = datetime.fromtimestamp(reset).strftime("%d/%m à %H h %M")
        ecoule = part_ecoulee(reset, maintenant)
        projection = None if force else projeter(pct, reset, maintenant)
        motif, explication = decision_hebdo(pct, ecoule, projection, args.marge_hebdo, args.plafond_hebdo)
        if motif and fin_libre(maintenant):
            fin = datetime.fromtimestamp(fin_libre(maintenant)).strftime("%d/%m à %H h %M")
            motif, explication = None, f"{explication}, mais mode libre jusqu'au {fin}"
        prevu = "inconnue (moins de 24 h de mesures)" if projection is None else f"{projection:.0f} %"
        log(f"[{mode}] hebdo : {pct:.0f} % utilisés, {ecoule:.0f} % de la semaine écoulés, projection {prevu}, "
            f"reset {heure_reset}. Décision : {'limite dépassée, ' if motif else ''}{explication}")
        if motif:
            depassements.append((f"hebdo_{mode}", f"coupe_hebdo_{motif}", reset,
                                 f"Quota hebdo à {pct:.0f} % pour {ecoule:.0f} % de la semaine écoulés",
                                 f"le {heure_reset}"))
    elif not force:
        log(f"[{mode}] hebdo : inconnu")

    if args.reel:
        noter_quota(quotas, projection, args, maintenant)
        annoncer_retour(quotas, motif, maintenant, args.seuil_bas, args.delai_jarvis)
    if not depassements:
        return 0

    procs = processus()
    tuer, protegés = cibles(procs)
    resume = [f"{pid} {Path(procs[pid][1]).name or '?'}" for pid in tuer]
    log(f"[{mode}] À arrêter : {len(tuer)} ({', '.join(resume)}). Épargnés (Jarvis) : {sorted(protegés)}")

    # Une seule notification par fenêtre (5 h ou semaine) et par mode, même si la tâche repasse toutes les 2 min.
    etat = lire_etat()
    nouveaux = [d for d in depassements if not deja_fait(etat, d[0], d[2])]
    if nouveaux:
        raisons, resets = " ; ".join(d[3] for d in nouveaux), " et ".join(d[4] for d in nouveaux)
        if args.reel:
            titre, texte = "Quota Claude : coupure", (
                f"{raisons}. J'arrête Claude Desktop et les sessions Claude Code "
                f"(Jarvis reste allumé). Reset {resets}.")
        else:
            titre, texte = "Quota Claude (test)", (
                f"{raisons}. En mode réel, j'arrêterais {len(tuer)} processus Claude. "
                f"Rien n'est coupé. Reset {resets}.")
        if notifier(titre, texte):
            etat.update({d[0]: d[2] for d in nouveaux})
            ETAT.write_text(json.dumps(etat), encoding="utf-8")

    # Une seule coupure par fenêtre : si l'utilisateur relance Claude ensuite, on le laisse faire. En hebdo, le plafond a
    # sa propre clé : il coupe encore une fois, même si le rythme a déjà coupé plus tôt dans la semaine.
    a_couper = [d for d in depassements if not deja_fait(etat, d[1], d[2])]
    if args.reel and tuer and not a_couper:
        log("[RÉEL] déjà coupé dans cette fenêtre : on laisse tourner")
        return 0
    if args.reel and tuer:
        etat.update({d[1]: d[2] for d in a_couper})
        ETAT.write_text(json.dumps(etat), encoding="utf-8")
        try:
            retenir_sessions(tuer, procs, " ; ".join(d[3] for d in a_couper),
                             quotas.get("five_hour", (0, None))[1], maintenant)
        except Exception as e:  # la liste est un confort : elle ne doit jamais empêcher la coupure
            log(f"sessions non retenues : {e!r}")
        # Les PID qui contiennent ce script (lancé depuis une session) passent en dernier.
        moi = set()
        p = os.getpid()
        while p in procs and p not in moi:
            moi.add(p)
            p = procs[p][0]
        ordre = [pid for pid in tuer if pid not in moi] + [pid for pid in tuer if pid in moi]
        for i in range(0, len(ordre), 50):
            lot = [a for pid in ordre[i:i + 50] for a in ("/PID", str(pid))]
            r = subprocess.run(["taskkill", "/F", *lot], capture_output=True, text=True, errors="replace",
                               creationflags=SANS_FENETRE)
            log(f"[RÉEL] taskkill code {r.returncode} : {(r.stdout + r.stderr).strip()[:500]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
