"""Coupure quota Claude (17/12/2026, demande de dooc) : à 85 % de la limite 5 h, arrête les sessions Claude du PC.
Depuis le 18/12/2026, même coupure quand le quota hebdomadaire part trop vite (voir decision_hebdo).

Source du pourcentage : une sonde `claude -p` minimale (haiku, sans outils ni réglages, ~600 jetons) dont le flux
stream-json contient un `rate_limit_event` renvoyé par le serveur :
    {"type":"rate_limit_event","rate_limit_info":{..."unifiedWindows":{"five_hour":{"utilization":0.87,"resetsAt":...},
                                            "seven_day":{"utilization":0.32,"resetsAt":...}}}}
C'est le même chiffre que `rate_limits.five_hour.used_percentage` de la statusline (documentée), mais disponible
sans session interactive ouverte. Pas de chiffre lu = rien n'est coupé.

Arrêtés : Claude Desktop (avec ses sessions Code internes) et tous les `claude.exe` du CLI.
Épargnés : Jarvis PC (le python qui exécute ~/.local/share/jarvis-pc/jarvis.py) et tout ce qu'il a lancé.
Les autres processus lancés par une session arrêtée (shells, serveurs MCP, blender...) sont arrêtés avec elle.
Les services voix du serveur ne tournent pas sur le PC : ce script n'y touche pas.

Usage :
    python claude_quota.py            mode test : mesure, journalise, notifie « (test) », n'arrête rien
    python claude_quota.py --reel     coupure réelle
    python claude_quota.py --seuil 85 --pourcentage 90   (--pourcentage : forcer la valeur, pour tester sans sonde)
    python claude_quota.py --pourcentage-hebdo 70        (même chose pour le quota hebdo)
Une valeur forcée est refusée avec --reel : un test ne peut rien couper.
Journal : ~/.local/share/claude-quota/journal.log
"""
import argparse
import json
import os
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
JARVIS = str(MAISON / ".local" / "share" / "jarvis-pc" / "jarvis.py").lower()
NTFY = "http://192.168.1.150:7861/ntfy/agents"
NTFY_DIRECT = "http://192.168.1.130/agents"
SANS_FENETRE = 0x08000000  # CREATE_NO_WINDOW : pas de console qui clignote toutes les 2 min
HEURE, JOUR, SEMAINE = 3600, 86400, 7 * 86400


def log(msg):
    DONNEES.mkdir(parents=True, exist_ok=True)
    with open(JOURNAL, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} {msg}\n")


def lire_quota():
    """{"five_hour": (pourcentage 0-100, resetsAt epoch), "seven_day": (...)}, ou None si la sonde n'a rien rendu.

    Une fenêtre absente de la réponse est absente du dictionnaire."""
    # Sans les variables d'une session Claude parente (comme Jarvis) : la sonde utilise la connexion de dooc.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("CLAUDE", "ANTHROPIC"))}
    env["VOIX_ABSENT_MIN"] = "1000000"  # au cas où un crochet Stop passerait quand même : pas d'appel à dooc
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
    provisoire = HISTORIQUE.with_suffix(".tmp")
    provisoire.write_text(json.dumps(mesures), encoding="utf-8")
    provisoire.replace(HISTORIQUE)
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


def notifier(titre, texte):
    jeton = (MAISON / ".config" / "ntfy" / "token").read_text().strip()
    for url in (NTFY, NTFY_DIRECT):
        req = urllib.request.Request(url, data=texte.encode("utf-8"), method="POST", headers={
            "Authorization": f"Bearer {jeton}", "Title": titre,  # titres en ASCII : en-tête HTTP latin-1
            "X-Escalade": "voix"})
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
    args = ap.parse_args()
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

    # Chaque limite dépassée : clé de notification, clé de coupure, reset, raison, heure du reset.
    depassements = []
    if "five_hour" in quotas:
        pct, reset = quotas["five_hour"]
        heure_reset = datetime.fromtimestamp(reset).strftime("%H h %M") if reset else "?"
        if pct < args.seuil:
            log(f"[{mode}] 5 h : {pct:.0f} % < {args.seuil:.0f} %, reset {heure_reset}")
        elif reset and reset - maintenant < args.marge * 60:
            log(f"[{mode}] 5 h : {pct:.0f} %, mais reset à {heure_reset} dans moins de {args.marge} min : "
                "pas de coupure 5 h")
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
        prevu = "inconnue (moins de 24 h de mesures)" if projection is None else f"{projection:.0f} %"
        log(f"[{mode}] hebdo : {pct:.0f} % utilisés, {ecoule:.0f} % de la semaine écoulés, projection {prevu}, "
            f"reset {heure_reset}. Décision : {'limite dépassée, ' if motif else ''}{explication}")
        if motif:
            depassements.append((f"hebdo_{mode}", f"coupe_hebdo_{motif}", reset,
                                 f"Quota hebdo à {pct:.0f} % pour {ecoule:.0f} % de la semaine écoulés",
                                 f"le {heure_reset}"))
    elif not force:
        log(f"[{mode}] hebdo : inconnu")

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

    # Une seule coupure par fenêtre : si dooc relance Claude ensuite, on le laisse faire. En hebdo, le plafond a
    # sa propre clé : il coupe encore une fois, même si le rythme a déjà coupé plus tôt dans la semaine.
    a_couper = [d for d in depassements if not deja_fait(etat, d[1], d[2])]
    if args.reel and tuer and not a_couper:
        log("[RÉEL] déjà coupé dans cette fenêtre : on laisse tourner")
        return 0
    if args.reel and tuer:
        etat.update({d[1]: d[2] for d in a_couper})
        ETAT.write_text(json.dumps(etat), encoding="utf-8")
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
