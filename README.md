# claude-quota

Coupe les sessions Claude du PC quand un quota est presque épuisé. Jarvis PC est épargné.

- Source : `rate_limit_event` du flux `stream-json` d'une sonde `claude -p` minimale (haiku, ~600 jetons, 0,0002 $). Le serveur y donne les fenêtres `five_hour` et `seven_day`. Sonde muette : rien n'est coupé.
- Tâche planifiée Windows `claude-quota`, toutes les 2 min, avec `--reel --seuil 75`. Elle exécute ce dossier tel quel : développer dans un worktree, pas ici.
- Une notification ntfy (sujet `agents`, `X-Escalade: voix`) et une coupure par fenêtre.
- Données : `~/.local/share/claude-quota/` (`journal.log`, `etat.json`, `historique_hebdo.json`, `dernier_quota.json`, `sessions_coupees.json`).

## Quand ça coupe

- **5 h** : usage >= `--seuil`, sauf si le reset arrive dans moins de 15 min.
- **Hebdo** (reset le mardi à 7 h, heure donnée par le serveur), si l'une de ces règles est vraie :
  - usage > part de semaine écoulée + 15 points (`--marge-hebdo`) ;
  - usage projeté au reset > 95 %, au rythme des dernières 24 h (ignoré tant qu'il n'y a pas 24 h de mesures) ;
  - usage > 95 % (`--plafond-hebdo`). Ce plafond coupe une fois de plus, sans nouvelle notification, si une règle précédente a déjà coupé dans la semaine.

## Après une coupure

Rien ne repart tout seul. Les sessions arrêtées sont notées avec leur nom, leur dossier et où elles en étaient. Quand la fenêtre 5 h est neuve, sous 30 %, et que l'hebdo est raisonnable, l'annonce est prête : Jarvis a 5 min pour la lire, sinon elle part en ntfy.

```
python claude_quota.py sessions                       # la liste, avec l'état de chaque session
python claude_quota.py annonce                        # pour Jarvis : texte à dire, ou rien
python claude_quota.py relancer 2                     # ouvrir une session dans une nouvelle console
python claude_quota.py relancer --jusqua mardi-7h     # tout relancer, sans surveillance
```

`relancer --jusqua` travaille en arrière-plan, une tâche à la fois : sessions coupées, puis PR à finir (brouillon, conflit, test rouge, corrections demandées), puis issues `pret-tdd` sans PR et sans `attend-dooc`. Quota trop haut au départ : il attend. Ensuite il s'arrête 5 points avant le seuil 5 h, 3 points avant les seuils hebdo, ou à l'heure donnée. Un travail interrompu retourne dans la liste. Détails et garde-fous : `relance.py`.

## Tests

```
python -m unittest                                    # rien n'est coupé, lancé ni notifié
python claude_quota.py --pourcentage 90               # forcer la valeur 5 h, sans sonde (notifie « (test) »)
python claude_quota.py --pourcentage-hebdo 70         # forcer la valeur hebdo
```

Une valeur forcée est refusée avec `--reel`.

Plan : note du vault `Projets/Projet - Homelab/Plans/2026-12-17 - Plan - Coupure quota Claude.md`.
