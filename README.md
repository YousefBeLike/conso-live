# conso-live

Plugin Claude Code : un widget au-dessus de la zone de saisie qui affiche ta consommation de tokens Claude en direct, avec un panneau de détail à la demande.

Pour les discussions classiques de Claude Desktop, hors Claude Code, une extension affiche les mêmes limites : voir [Dans une discussion classique](#dans-une-discussion-classique).

## Le widget

Une ligne discrète au-dessus de la barre d'écriture, sans cadre, au style de Claude Desktop. Chaque mesure a un petit donut qui se remplit, avec son nom et son chiffre à côté :

- **Discussion** : le total de tokens depuis sa création et son coût équivalent API. Le total défile pendant que Claude écrit, avec le débit en tok/s. Son donut montre la répartition entre sortie, entrée, cache écrit et cache lu ;
- **5 h** et **Semaine** : le pourcentage, les tokens restants estimés et le temps avant la remise à zéro (les limites de la semaine propres à un modèle s'ajoutent quand elles passent 50 %) ;
- **Contexte** : le remplissage de la fenêtre de contexte, en tokens ;
- à droite : le débit du PC quand Claude travaille, et **Détails ›**, qui ouvre le panneau complet.

Chaque mesure a sa couleur (orange pour 5 h, bleu pour la semaine, vert pour le contexte) ; une limite passe à l'ambre à 75 % et au rouge à 90 %. Le `[-]` à droite du widget le replie.

## Le panneau de détail

Le même style que le widget : des sections sous un petit titre, sans cadres, un donut à côté de chaque chiffre et la même couleur pour la même mesure.

- **Cette discussion** : le total de tokens depuis sa création, même après une fermeture de l'application, avec la date de début, un compteur qui défile pendant que Claude écrit (jusqu'à 20 rafraîchissements par seconde), les tokens générés par seconde, et le détail entrée / sortie / cache lu / cache écrit, avec le nombre de requêtes et le coût équivalent API.
- **Toutes discussions** :
  - **Ce PC** : le débit exact de toutes les sessions Claude Code de la machine, en tokens par seconde, lu dix fois par seconde dans leurs journaux (`~/.claude/projects`). En dessous, le total consommé sur la fenêtre de 5 h et sur la semaine, avec l'heure où chacune a commencé, puis les tokens et le coût du jour, des 30 derniers jours et depuis le début de l'historique.
  - **Compte entier** : un débit estimé à partir de la progression du pourcentage de la fenêtre de 5 h, en moyenne sur 5 à 15 minutes. Il compte aussi claude.ai, les autres machines et les autres personnes du compte.
- **Contexte** : le remplissage de la fenêtre de contexte, en tokens, et ce qui reste.
- **Limites d'abonnement** : chaque limite (fenêtre 5 h, semaine, Opus, Sonnet…) en pourcentage, son équivalent estimé en tokens utilisés et restants, et le temps avant la remise à zéro.

Anthropic ne donne les limites qu'en pourcentage. Le plugin les convertit en tokens d'après ce que la machine a consommé depuis l'ouverture de chaque fenêtre. Si d'autres appareils consomment aussi, ces équivalents sont sous-estimés.

## D'où viennent les tokens et le coût

Aucune source n'est complète : les journaux de Claude Code n'ont pas tous les sous-agents, et le compteur que Claude Code enregistre en se fermant perd ce qui précède un plantage. Entre deux enregistrements, le plugin garde pour chaque modèle le plus grand des deux chiffres. Les compactages et les recherches web comptent aussi.

Le coût est celui des tarifs publics de l'API, par modèle et par type de token. Ce n'est pas ce que tu paies avec un abonnement.

L'historique est gardé dans `~/.local/share/conso-live/ledger.json` : il reste quand Claude Code supprime ses anciens journaux, après 30 jours par défaut. Ce qui a été supprimé avant l'installation n'est pas récupérable. Les totaux ne couvrent que Claude Code sur ce PC, pas claude.ai ni les autres machines.

## Installation

Il faut Claude Code 2.1.275 ou plus récent, et `python3`.

À l'invite d'une session Claude Code dans un terminal :

```
/plugin install conso-live --marketplace YousefBeLike/conso-live
```

Réponds `y` pour ajouter la marketplace, puis choisis la portée (utilisateur par défaut).

Depuis un shell :

```bash
claude plugin install conso-live --marketplace YousefBeLike/conso-live
```

Dans l'application de bureau, où `/plugin` n'est pas disponible : clique sur **+** à côté de la zone de saisie, puis **Plugins**, **Add marketplace** avec `YousefBeLike/conso-live`, puis **Add plugin**.

## Utilisation

Le widget apparaît dans chaque session. Le bouton **Détails** ou la commande `/conso` ouvre le panneau complet.

## Dans une discussion classique

Les plugins Claude Code ne sont pas chargés dans les discussions classiques de Claude. L'extension `conso-live.mcpb` y affiche un widget du même style, dans la discussion.

1. Télécharge `conso-live.mcpb` depuis la [dernière version](https://github.com/YousefBeLike/conso-live/releases/latest).
2. Dans Claude Desktop, ouvre **Paramètres**, **Extensions**, et installe ce fichier.
3. Dans une discussion, écris « montre ma conso ».

Le widget montre les limites de 5 h et de la semaine, en pourcentage et en tokens, et se met à jour chaque seconde. Il faut macOS ou Linux, `python3`, et Claude Code connecté au même compte.

Deux limites :

- Claude ne communique pas les tokens d'une discussion classique : le widget ne peut pas afficher son total. Ce qu'elle consomme est compté dans les pourcentages ;
- ces pourcentages arrivent avec les réponses de Claude Code, ou du compte quand il répond. Au-delà de 10 minutes, le widget affiche l'âge du relevé.

Pour construire l'extension : `python3 scripts/build-desktop.py`.

## Données et réseau

Le script `scripts/conso-watch.py` fait les relevés :

- il lit les journaux de Claude Code dans `~/.claude/projects` (ou `$CLAUDE_CONFIG_DIR/projects`) ;
- il reprend les pourcentages des limites que Claude Code reçoit avec chaque réponse ;
- si aucune session n'a répondu depuis 5 minutes, quelques secondes après une remise à zéro, et deux fois par heure pour les limites propres à un modèle, il interroge `https://api.anthropic.com/api/oauth/usage` avec le jeton de connexion de Claude Code (`~/.claude/.credentials.json`).

Chaque session lance son propre relevé, mais un seul interroge le compte à la fois : la réponse est partagée dans `~/.cache/conso-live/`. Dix sessions ouvertes font donc autant d'appels qu'une seule. Si le compte refuse de répondre, l'appel suivant attend de plus en plus longtemps, jusqu'à une heure, et les limites continuent d'arriver par Claude Code. Si le script s'arrête, il est relancé automatiquement.

Le jeton n'est envoyé qu'à `api.anthropic.com`. Le plugin écrit dans ce dossier de cache, dans `~/.local/share/conso-live/` (l'historique : identifiants de discussion, tokens, coûts et dates, jamais le texte) et dans son propre stockage Claude Code, qui garde les équivalents en tokens des limites.

## Mise à jour

```bash
claude plugin update conso-live@conso-live
```

Puis `/reload-plugins` dans les sessions ouvertes.

## Tests

```bash
claude plugin test . && python3 -m unittest discover tests
```

## Licence

MIT
