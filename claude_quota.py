"""Coupure quota Claude (17/12/2026, demande de dooc) : à 85 % de la limite 5 h, arrête les sessions Claude du PC.

Source du pourcentage : une sonde `claude -p` minimale (haiku, sans outils ni réglages, ~600 jetons) dont le flux
stream-json contient un `rate_limit_event` renvoyé par le serveur :
    {"type":"rate_limit_event","rate_limit_info":{..."unifiedWindows":{"five_hour":{"utilization":0.87,"resetsAt":...}}}}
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
Journal : ~/.local/share/claude-quota/journal.log
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

MAISON = Path.home()
CLAUDE = MAISON / ".local" / "bin" / "claude.exe"
DONNEES = MAISON / ".local" / "share" / "claude-quota"
JOURNAL = DONNEES / "journal.log"
ETAT = DONNEES / "etat.json"
JARVIS = str(MAISON / ".local" / "share" / "jarvis-pc" / "jarvis.py").lower()
NTFY = "http://192.168.1.150:7861/ntfy/agents"
NTFY_DIRECT = "http://192.168.1.130/agents"
SANS_FENETRE = 0x08000000  # CREATE_NO_WINDOW : pas de console qui clignote toutes les 2 min


def log(msg):
    DONNEES.mkdir(parents=True, exist_ok=True)
    with open(JOURNAL, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} {msg}\n")


def lire_quota():
    """(pourcentage 0-100, resetsAt epoch) de la fenêtre 5 h, ou None si la sonde n'a rien rendu."""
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
        fenetre = (info.get("unifiedWindows") or {}).get("five_hour")
        if fenetre and fenetre.get("utilization") is not None:
            return float(fenetre["utilization"]) * 100, fenetre.get("resetsAt")
        if info.get("rateLimitType") == "five_hour" and info.get("utilization") is not None:
            return float(info["utilization"]) * 100, info.get("resetsAt")
    log("sonde sans rate_limit_event : " + sortie[-300:].replace("\n", " "))
    return None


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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reel", action="store_true", help="arrêter vraiment les sessions (sinon : mode test)")
    ap.add_argument("--seuil", type=float, default=85.0)
    ap.add_argument("--marge", type=int, default=15, help="pas de coupure si le reset arrive dans moins de N min")
    ap.add_argument("--pourcentage", type=float, help="forcer le pourcentage (test, sans sonde)")
    args = ap.parse_args()
    mode = "RÉEL" if args.reel else "test"
    DONNEES.mkdir(parents=True, exist_ok=True)

    quota = (args.pourcentage, int(time.time()) + 3600) if args.pourcentage is not None else lire_quota()
    if quota is None:
        log(f"[{mode}] pourcentage inconnu : rien n'est fait")
        return 1
    pct, reset = quota
    heure_reset = datetime.fromtimestamp(reset).strftime("%H h %M") if reset else "?"
    if pct < args.seuil:
        log(f"[{mode}] 5 h : {pct:.0f} % < {args.seuil:.0f} %, reset {heure_reset}")
        return 0
    if reset and reset - time.time() < args.marge * 60:
        log(f"[{mode}] 5 h : {pct:.0f} %, mais reset à {heure_reset} dans moins de {args.marge} min : rien n'est coupé")
        return 0

    procs = processus()
    tuer, protegés = cibles(procs)
    resume = [f"{pid} {Path(procs[pid][1]).name or '?'}" for pid in tuer]
    log(f"[{mode}] 5 h : {pct:.0f} % >= {args.seuil:.0f} %, reset {heure_reset}. "
        f"À arrêter : {len(tuer)} ({', '.join(resume)}). Épargnés (Jarvis) : {sorted(protegés)}")

    # Une seule notification par fenêtre de 5 h (et par mode), même si la tâche recoupe toutes les 2 min.
    etat = lire_etat()
    if etat.get(mode) != reset:
        if args.reel:
            titre, texte = "Quota Claude : coupure", (
                f"Limite 5 h à {pct:.0f} %. J'arrête Claude Desktop et les sessions Claude Code "
                f"(Jarvis reste allumé). Reset à {heure_reset}.")
        else:
            titre, texte = "Quota Claude (test)", (
                f"Limite 5 h à {pct:.0f} %. En mode réel, j'arrêterais {len(tuer)} processus Claude. "
                f"Rien n'est coupé. Reset à {heure_reset}.")
        if notifier(titre, texte):
            etat[mode] = reset
            ETAT.write_text(json.dumps(etat), encoding="utf-8")

    # Une seule coupure par fenêtre de 5 h : si dooc relance Claude ensuite, on le laisse faire.
    if args.reel and tuer and etat.get("coupe") == reset:
        log("[RÉEL] déjà coupé dans cette fenêtre : on laisse tourner")
        return 0
    if args.reel and tuer:
        etat["coupe"] = reset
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
