# claude-quota

Surveille le quota d'un abonnement Claude sous Windows et arrête les sessions Claude du PC avant qu'il soit épuisé.

Claude a deux limites d'usage : une fenêtre de 5 heures et une fenêtre hebdomadaire. Quelques sessions Claude Code laissées sans surveillance peuvent vider les deux. Ce script, lancé toutes les 2 minutes par le Planificateur de tâches :

1. lit le pourcentage utilisé, donné par le serveur ;
2. arrête Claude Desktop et les sessions Claude Code si une limite est trop proche ;
3. note les sessions arrêtées, pour pouvoir les reprendre ensuite.

> [!WARNING]
> Avec `--reel`, l'arrêt est forcé (`taskkill /F`), y compris pour les programmes lancés par les sessions : shells, serveurs de développement, serveurs MCP. Le travail non enregistré dans ces programmes est perdu. Sans `--reel`, rien n'est arrêté.

## Prérequis

- Windows 10 ou 11.
- Python 3.9 ou plus récent. Aucun paquet à installer.
- Claude Code, installé dans `~/.local/bin/claude.exe` et connecté à un abonnement. Pour un autre emplacement, changer `CLAUDE` dans `claude_quota.py`.
- Facultatif : un sujet [ntfy](https://ntfy.sh) pour les notifications.
- Pour `relancer --jusqua` seulement : `git` et [`gh`](https://cli.github.com), connecté à GitHub.

## Installation

```powershell
git clone https://github.com/Dooc-Nuken/claude-quota.git
cd claude-quota
python claude_quota.py
```

La dernière commande fait une mesure en mode test. Le résultat est dans le journal :

```powershell
Get-Content "$HOME\.local\share\claude-quota\journal.log" -Tail 5 -Encoding UTF8
```

### Notifications (facultatif)

Deux fichiers dans `~/.config/ntfy/` :

| Fichier | Contenu |
|---|---|
| `urls` | Une adresse de sujet par ligne, par exemple `https://ntfy.sh/mon-sujet`. La suivante sert si la précédente échoue. |
| `token` | Le jeton d'accès, si le sujet est protégé. Il est envoyé à toutes les adresses de `urls`. |

Sans fichier `urls`, le script fonctionne sans notification. Sur `ntfy.sh`, un sujet sans protection est lisible par tous ceux qui en devinent le nom, et l'annonce de retour contient le nom des sessions et leur dernière demande.

### Tâche planifiée

Depuis le dossier du dépôt. Pour observer d'abord les décisions dans le journal sans rien arrêter, retirer `--reel` :

```powershell
$python = (Get-Command pythonw.exe).Source
$action = New-ScheduledTaskAction -Execute $python -Argument "`"$PWD\claude_quota.py`" --reel --seuil 85"
$declencheur = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 2)
$reglages = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName claude-quota -Action $action -Trigger $declencheur -Settings $reglages
```

`pythonw.exe` évite une console qui s'ouvre toutes les 2 minutes. La tâche tourne quand l'utilisateur est connecté.

```powershell
Disable-ScheduledTask -TaskName claude-quota      # suspendre
Enable-ScheduledTask -TaskName claude-quota       # reprendre
Unregister-ScheduledTask -TaskName claude-quota   # supprimer
```

La tâche exécute le dossier tel quel : une modification du code est active au passage suivant. Pour développer, utiliser un autre clone ou un worktree.

## Quand ça coupe

**Fenêtre de 5 h** : usage supérieur ou égal à `--seuil` (85 % par défaut), sauf si la remise à zéro arrive dans moins de 15 minutes (`--marge`).

Un autre programme peut mettre cette coupure en pause, 12 heures au plus, en écrivant `{"jusqua": <epoch>}` dans `~/.local/share/claude-quota/pause_5h.json`. La fenêtre hebdomadaire reste surveillée.

**Fenêtre hebdomadaire**, si l'une de ces règles est vraie :

- l'usage dépasse la part de semaine écoulée de plus de 15 points (`--marge-hebdo`) ;
- l'usage projeté à la remise à zéro dépasse 95 %, au rythme des dernières 24 h (règle ignorée tant qu'il n'y a pas 24 h de mesures) ;
- l'usage dépasse 95 % (`--plafond-hebdo`).

Il y a une seule coupure et une seule notification par fenêtre : si vous rouvrez Claude ensuite, le script vous laisse travailler. Exception : le plafond hebdomadaire coupe une fois de plus, sans nouvelle notification, même si une autre règle a déjà coupé dans la semaine.

Si la mesure échoue, rien n'est arrêté.

## Lever la coupure

**La nuit** : ajouter `--nuit 23h-9h` aux arguments de la tâche planifiée (12 heures au plus). Dans cette plage, la fenêtre de 5 h peut être utilisée en entier. La semaine reste surveillée. À la fin de la plage, la règle de jour s'applique de nouveau : une session qui travaille encore peut être arrêtée si l'usage est au-dessus du seuil.

**À la demande**, pour utiliser toute la semaine :

```powershell
python claude_quota.py libre               # aucune coupure jusqu'à la remise à zéro de la semaine
python claude_quota.py libre --jusqua 9h   # aucune coupure jusqu'à cette heure (ou mardi-7h)
python claude_quota.py libre stop          # surveiller à nouveau
```

Le mode libre lève les deux coupures et se termine tout seul, après 7 jours au plus. Sans `--jusqua`, il ne vaut que pour la semaine en cours : si elle est remise à zéro en avance, il s'arrête.

La nuit comme en mode libre, c'est le serveur qui bloque à 100 %. Si l'usage supplémentaire payant est activé sur le compte, rien n'empêche alors de dépasser 100 % et d'être facturé.

## Après une coupure

Rien ne repart tout seul. Quand une nouvelle fenêtre de 5 h a commencé, que son usage est sous 30 % (`--seuil-bas`) et que l'usage hebdomadaire est raisonnable, une notification donne la liste des sessions arrêtées.

```powershell
python claude_quota.py sessions                     # la liste, et où en était chaque session
python claude_quota.py relancer 2                   # rouvrir la session n° 2 dans une nouvelle console
python claude_quota.py relancer --jusqua mardi-7h   # tout relancer, sans surveillance
```

### Relance sans surveillance

> [!WARNING]
> `relancer --jusqua` fait travailler Claude seul, avec le mode de permission `auto`. Il peut pousser des branches et ouvrir des PR sur vos dépôts GitHub. Lire les garde-fous en tête de `relance.py` avant de s'en servir.

Cette commande travaille en arrière-plan, une tâche à la fois, dans cet ordre :

1. les sessions arrêtées ;
2. vos PR ouvertes à finir : brouillon, conflit, test rouge, corrections demandées ;
3. vos issues avec le label `pret-tdd`, sans le label `attend-dooc` et sans PR ouverte.

Elle ne regarde que vos dépôts GitHub clonés dans `~/git`. Ce dossier et les deux labels sont des constantes au début de `relance.py` (`DEPOTS`, `LABEL_PRET`, `LABEL_BLOQUE`).

Elle lit le quota mesuré par la tâche planifiée, qui doit donc tourner avec `--reel`. Si le quota est trop haut au départ, elle attend. Elle s'arrête à l'heure donnée, 5 points avant le seuil de 5 h, ou 3 points avant les seuils hebdomadaires. Quand une coupure est levée (nuit, mode libre, `pause_5h.json`), elle va jusqu'à 97 % de cette limite. Un travail interrompu retourne dans la liste.

### Jarvis (facultatif)

Le code mentionne Jarvis, un assistant vocal local qui n'est pas dans ce dépôt. Sans lui, il n'y a rien à faire.

- Le processus Python qui exécute `~/.local/share/jarvis-pc/jarvis.py`, et tout ce qu'il lance, n'est jamais arrêté. Pour épargner un autre script Python, changer `JARVIS` dans `claude_quota.py`.
- `python claude_quota.py annonce` affiche le texte de retour du quota, une seule fois, pour qu'un assistant le lise. S'il n'est pas lu en 5 minutes (`--delai-jarvis`), il part en notification.

## Comment le quota est lu

Le script lance une requête `claude -p` minimale avec le modèle Haiku (environ 600 jetons). Le flux `stream-json` de la réponse contient un événement `rate_limit_event` avec l'usage des deux fenêtres et leur heure de remise à zéro. Cette requête consomme elle-même un peu de quota à chaque passage.

Si le serveur ne donne pas l'heure de la remise à zéro hebdomadaire, le script suppose le mardi à 7 h (`prochain_mardi_7h`). Adapter cette valeur de secours à votre compte si besoin.

## Données

Tout reste sur le PC, dans `~/.local/share/claude-quota/` (sauf les worktrees, voir `travaux/`) :

| Fichier | Contenu |
|---|---|
| `journal.log` | Chaque mesure et chaque décision |
| `etat.json` | Fenêtres déjà notifiées et déjà coupées |
| `historique_hebdo.json` | Mesures des dernières 24 h, pour la projection |
| `dernier_quota.json` | Dernière mesure, lue par `relance.py` |
| `libre.json` | Fin du mode libre |
| `sessions_coupees.json` | Sessions arrêtées, avec des extraits de leur conversation |
| `relances/`, `crochets/` | Sorties et crochet Git de la relance sans surveillance |
| `travaux/` | Worktrees de la relance. Si `D:/git` existe, ils vont dans `D:/git/claude-quota-travaux/` (constante `TRAVAUX` de `relance.py`) |

## Tests

```powershell
python test_claude_quota.py
python test_relance.py
```

Les tests n'arrêtent, ne lancent et ne notifient rien. Pour essayer une décision à la main, sans mesure :

```powershell
python claude_quota.py --pourcentage 90         # forcer la valeur 5 h
python claude_quota.py --pourcentage-hebdo 70   # forcer la valeur hebdomadaire
```

Ces deux commandes envoient une notification marquée « (test) » si ntfy est configuré. Une valeur forcée est refusée avec `--reel`.
