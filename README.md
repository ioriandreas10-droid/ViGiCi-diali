# VGC Aggregator v2 (Pokémon Champions)

## Sources

Par défaut, **tout** est récupéré depuis le début de la régulation M-C (9 septembre 2026, option `--since`), sans plafond. Chaque synchro ne télécharge que ce qui manque : tournois et replays déjà en base sont sautés.


| Source | Contenu | Remarque |
|---|---|---|
| **Limitless** (tournois en ligne) | sets complets (objets, talents, natures, attaques), classement, matchs | seulement les tournois en open team list |
| **Silph Scope** (ladder classé in-game) | rang d'usage officiel, objets, attaques, talents, natures, Stat Points, coéquipiers, « bat souvent » / « souvent battu par » | 1 capture par jour, données publiques du site, non officielles |
| **Événements officiels** (Regionals, Internationaux, Worlds via pokedata.ovh / RK9) | team list complète de **tous** les joueurs (Masters, Seniors, Juniors), classement, toutes les rondes | un événement terminé n'est téléchargé qu'une fois |
| **Pokémon Showdown** (replays classés publics) | les 6 Pokémon de chaque équipe, le vainqueur, le rating, les attaques, objets et Méga révélés | sets complets quand l'open team sheet est accepté. Tous les Elo sont stockés, seuls les bots sont exclus. Le rapport garde Elo ≥ 1100 et les parties non classées (`report --sd-min-rating`) pour rester léger |

Seul prérequis : **Python 3.9+**. Aucune librairie à installer.

## Utilisation

```bat
python vgc_agg.py sync        :: Limitless + Showdown (la 1re fois : 15 à 30 min)
python vgc_agg.py report      :: crée report.html, à ouvrir dans le navigateur
python vgc_agg.py stats       :: état de la base
```

`run_daily.bat` enchaîne les deux. Ta base v1 (`vgc.db`) est réutilisée telle quelle : rien à refaire.

## Le rapport

Menus en haut : **Accueil**, **Méta** (Recherche d'équipes, Ladder in-game), **Équipes** (Mes équipes, Nouvelle équipe, Importer un paste), **Données** (Sources).

### Mes équipes
- Crée jusqu'à autant d'équipes que tu veux : Pokémon, objet, talent, nature, 4 attaques (colorées par type), **Stat Points** (66 max, 32 par stat) et stats niveau 50 calculées.
- « Set courant » remplit un Pokémon avec son set le plus joué au ladder in-game.
- Import / export au format **paste Showdown** (les « EVs » sont lus comme des Stat Points, convention Champions).
- « Analyser (menaces) » envoie ton équipe dans la Recherche pour voir contre quoi elle perd.
- Les équipes sont **enregistrées dans ton navigateur** et survivent à la régénération du rapport. Ouvre toujours `report.html` depuis le même dossier et le même navigateur. Fais un « Exporter (fichier) » de temps en temps comme sauvegarde.

### Pokémon (fiches)
Comme sur PokéBase : set le plus courant, attaques, objets, natures (+/−), Stat Points, coéquipiers, avec deux sources au choix : **Ladder in-game** ou **Tournois + Showdown**. La fiche montre aussi les stats de base (rang « Top/Bottom x% », fourchette niveau 50), la **vitesse niveau 50** (max, neutre, sans investissement, min, ×1.5, ×2), les faiblesses et résistances, et le face-à-face (contre qui il gagne ou perd). La barre de recherche en haut ouvre n'importe quelle fiche (avec sprites et types dans la liste). **Clique sur une attaque ou un objet** dans les builds : le panneau « Zoom » à droite montre ce qui est joué avec (autres attaques, objets, natures, talents, coéquipiers, win rate). Il est calculé sur les sets complets des tournois et de Showdown, car le ladder ne publie pas les combinaisons.

### Vitesses
Speed tiers niveau 50 du ladder avec le set le plus joué (Méga et Mouchoir Choix inclus). Tu peux y placer une de tes équipes, avec Vent Arrière ou Distorsion.

### Analyse d'une équipe (sous l'éditeur)
- **Vitesses** : la vitesse réelle de chacun de tes Pokémon, combien de Pokémon du top ladder il dépasse, et la liste mélangée.
- **Leads** : à partir des replays Showdown d'équipes proches de la tienne, quels duos de départ gagnent le plus, avec quelle réserve, et le meilleur lead contre chacune des 6 équipes méta les plus jouées (avec leur lead habituel). Tu peux aussi **choisir à la main le lead adverse** : l'outil propose un **lead conseillé** et 2 alternatives, avec la réserve. Le score croise toutes les parties où un duo de ton équipe ouvre, même si le reste de la compo diffère : chaque partie pèse selon sa ressemblance avec ton équipe (de 0.2 à 1) et avec le lead adverse (exact ×1, partiel ×0.5). Ce score est mélangé au calc (dégâts infligés, dégâts encaissés, vitesse), et les données comptent d'autant plus qu'il y a de parties. Limitless ne publie pas les leads.
- **Calc vs menaces** : matrice de dégâts (meilleure attaque, % des PV, chance de 1HKO, nombre de coups) entre ton équipe et ses pires adversaires d'après les données, ou le top ladder. Les deux sens sont disponibles. Le moteur reprend la formule et les arrondis du calc officiel de Showdown (@smogon/calc) : 12 000 cas tirés au hasard donnent 100 % de résultats identiques. Options : météo et terrain (« Auto » = posés par les talents, ex. Sécheresse, Psychogène), Intimidation (auto si la cible l'a), Coup d'Main, critique, écrans, alliés K.O. (Ultime Bastion), attaques de zone. Poids (Balayage, Nœud Herbe) et drapeaux des attaques (contact, poing, son…) viennent du Pokédex Showdown.
- **Faiblesses** : tableau type par type, en tenant compte des Méga et des talents d'immunité.

Le choix des attaques et des objets donne accès à **toutes** les attaques et à tous les objets du jeu. Les plus utilisés pour ce Pokémon s'affichent en premier, avec le % au ladder et en tournois.

### Recherche

- **Filtres en haut** : type (filtre les tableaux), sources, format (par défaut tous : M-C + M-D, ou une régulation isolée), période, taille minimum des tournois, **Top tournoi** (Top 64 → vainqueurs), **Elo Showdown min–max**. Tout se recalcule instantanément. Les filtres Top / Elo s'appliquent à tes équipes, pas aux adversaires.
- **Ta sélection** : 1 à 6 Pokémon. Pour chacun, tu peux exiger une ou plusieurs **attaques** et un **objet** (par exemple Dracaufeu + Canicule + Dracaufite Y). Le mode « au moins N » élargit la recherche.
- **Pokémon les plus utilisés avec ta sélection** : fréquence, win rate, et Δ (ce que ce coéquipier change par rapport à ta sélection seule). Un clic ajoute le Pokémon.
- **Sets** : objets, attaques, talents et natures de tes Pokémon *dans ces équipes-là*.
- **Équipes correspondantes** : les compositions, avec le meilleur exemple, un lien vers le tournoi ou le replay, et l'export Showdown.
- **Panneau de droite, « Contre quoi ta sélection perd »** : les Pokémon adverses (ou duos adverses) contre lesquels tes équipes gagnent le moins. Le tri utilise un win rate ajusté, pour qu'un 0 % sur 3 matchs ne passe pas devant un 35 % sur 300. La colonne **Meilleurs contres** donne, pour chaque menace, les 3 Pokémon dont les équipes gagnent le plus contre elle (un clic l'ajoute à ta sélection).

## Options de synchro utiles

- `--only showdown` ou `--only limitless` : une seule source.
- `--min-rating 1400` : seulement les replays Showdown d'un meilleur niveau (défaut 1300).
- `--max-replays 5000` : nombre maximum de replays par format et par lancement (défaut 3000). Ce qui manque est rattrapé au lancement suivant.
- Régulations Showdown suivies par défaut : **M-C et M-D**. Le script essaie lui-même les noms de format possibles (2026/2027, Bo1/Bo3). Pour une future régulation : `--sd-reg md --sd-reg me`. Pour forcer un nom exact : `--sd-format <nom vu dans l'URL d'un replay>`.

## Limites

- Les sets Showdown sans open team sheet sont partiels : seul ce qui a été révélé pendant le match est connu. Les filtres par attaque ou par objet ne trouvent ces équipes que si l'info a été révélée.
- Les win rates de matchup sont corrélationnels : ils comparent des équipes entières entre elles. Ils deviennent solides à partir de quelques centaines de matchs.
- Les sprites viennent de Showdown et demandent une connexion internet.

## Mise en ligne automatique (GitHub Pages) : accès depuis le téléphone

Le fichier `.github/workflows/update.yml` fait tout chaque nuit (04:17 UTC) : synchro, génération du rapport, publication sur `https://<ton-pseudo>.github.io/<nom-du-dépôt>/`. Ton PC n'a pas besoin d'être allumé.

1. Crée un compte sur github.com, puis un **nouveau dépôt** (« New repository »), par exemple `vgc`, en **Public**. GitHub Pages est gratuit pour les dépôts publics. Le rapport ne contient que des données publiques ; tes équipes n'y sont pas, elles restent dans ton navigateur.
2. Dans le dépôt : **Add file › Upload files**, puis glisse **tout le contenu** du dossier `vgc-agg`, y compris le dossier `.github`. Ne mets pas `vgc.db`. Clique sur « Commit changes ».
   - Si le dossier `.github` n'est pas pris (les dossiers cachés le sont parfois mal) : **Add file › Create new file**, tape le nom `.github/workflows/update.yml`, colle le contenu du fichier et valide.
3. **Settings › Pages › Build and deployment › Source : GitHub Actions**.
4. Onglet **Actions** › « Mise à jour VGC » › **Run workflow**. La synchro est limitée à 25 minutes par passage (`--time-budget 25`). S'il reste des replays à récupérer, elle note où elle s'est arrêtée et reprend au passage suivant. Les replays sont téléchargés 3 par 3 en parallèle (`--workers`).
5. Quand c'est vert, l'adresse s'affiche dans le résultat (étape `deploy`). Ouvre-la sur ton téléphone et ajoute-la à l'écran d'accueil.

À savoir :
- La base est conservée d'un jour à l'autre dans le cache de GitHub, pas dans le dépôt. Si elle disparaît (cache inutilisé plus de 7 jours), la synchro suivante la reconstruit toute seule.
- Si une source est indisponible un jour (Silph Scope peut bloquer les serveurs de GitHub, par exemple), le rapport est quand même publié avec les dernières données connues.
- Pour modifier l'heure, change la ligne `cron` (heure UTC).
- Tes équipes sur le site en ligne sont séparées de celles du fichier local. Passe par Exporter / Importer (fichier) pour les transférer.

## Synchroniser « Mes équipes » entre PC et téléphone (GitHub)

Les équipes peuvent être enregistrées dans un fichier `teams.json` d'un dépôt GitHub. Ce fichier est lu et écrit automatiquement par la page, que tu sois sur le PC ou le téléphone.

1. Crée un dépôt **privé** dédié, par exemple `vgc-teams`, en cochant « Add a README ».
2. Crée une clé d'accès limitée à ce dépôt :
   - va dans Profil › Settings › Developer settings › Personal access tokens › **Fine-grained tokens** › Generate new token ;
   - Repository access : **Only select repositories** › `vgc-teams` ;
   - Permissions › Repository permissions › **Contents : Read and write** ;
   - génère la clé et copie-la (elle commence par `github_pat_`).
3. Dans le rapport : Mes équipes › **Synchronisation GitHub**. Renseigne ton pseudo, `vgc-teams`, `teams.json` et la clé, puis clique sur « Connecter et synchroniser ».
4. Refais l'étape 3 une fois sur chaque appareil. Ensuite, chaque modification est envoyée au bout de 1,5 seconde, et la page récupère les changements quand tu y reviens.

La clé reste dans le navigateur de chaque appareil. Ne la partage pas. En cas de doute, supprime-la sur GitHub et crée-en une nouvelle.
