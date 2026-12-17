# claude-quota

Coupe les sessions Claude du PC quand la limite 5 h atteint 85 %. Jarvis PC est épargné.

- Source du pourcentage : `rate_limit_event` du flux `stream-json` d'une sonde `claude -p` minimale (haiku, ~600 jetons, 0,0002 $). C'est le chiffre du serveur, le même que `rate_limits.five_hour.used_percentage` de la statusline.
- Tâche planifiée Windows `claude-quota`, toutes les 2 min, en **mode test** (pas de `--reel`).
- Une notification ntfy (sujet `agents`, `X-Escalade: voix`) par fenêtre de 5 h et par mode.
- Journal : `~/.local/share/claude-quota/journal.log`. État des notifications : `etat.json` dans le même dossier.

```
python claude_quota.py                       # test : mesure, journalise, notifie « (test) », n'arrête rien
python claude_quota.py --reel                # coupure réelle
python claude_quota.py --pourcentage 90      # forcer la valeur, sans sonde
```

Activation de la coupure réelle : voir la note du vault `Projets/Projet - Homelab/Plans/2026-12-17 - Plan - Coupure quota Claude.md`.
