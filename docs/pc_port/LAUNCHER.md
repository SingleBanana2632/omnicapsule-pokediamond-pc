# Intégration avec le launcher

Comme pour les autres ports (HeartGold/SoulSilver, Platine), le choix de la
langue et de la version se fait **dans le launcher de l'utilisateur**, pas
dans un menu du jeu : le jeu expose seulement des réglages simples.

## Ce que le jeu offre au launcher

| Quoi | Comment | Remarques |
|---|---|---|
| Jeu | `pokediamond(.exe)` ou `pokepearl(.exe)` | deux jeux séparés, comme sur DS |
| Langue | argument `--lang fr\|en` | priorité la plus haute |
| | variable `PDP_LANG=fr\|en` | |
| | `config.ini` → `[options] language = auto\|fr\|en` | `auto` = langue de la ROM donnée par `--rom` (extraite au besoin), sinon la première langue déjà extraite |
| ROM | `--rom FICHIER\|DOSSIER` (variable `PDP_ROM`) | priorité la plus haute |
| | dossier de l'exe | |
| | `config.ini` → `[options] rom_dir = DOSSIER` | vide par défaut |
| | | ROM choisie par son en-tête (`ADA*` Diamant, `APA*` Perle), jamais par son nom ; extraite une seule fois |
| Sauvegarde | `--save FICHIER` | défaut : `save.bin` (Diamant), `save_pearl.bin` (Perle) à côté de l'exe |
| Taille de fenêtre | `--scale N` | sinon `[display] window_scale` |
| Données | `--data DOSSIER` (développement) | sinon détection automatique |

Codes de sortie : 0 normal ; 1 = données introuvables (une boîte de dialogue
a déjà expliqué au joueur quoi faire) ; 2 = argument inconnu.

## Où sont les données (dossier de l'exe)

```
pokediamond.exe   pokepearl.exe
config.ini                       créé au premier lancement (partagé)
<ROM>.nds                        ROM du joueur, ou dans rom_dir
pc_data/<langue>/                Diamant : ROM extraite (langue de la ROM)
pc_data_pearl/<langue>/          Perle
pc_data/en/, pc_data_pearl/en/   couche anglaise construite depuis le dépôt
mods/, mods/<langue>/            mods de Diamant (mods_pearl/ pour Perle)
save.bin, save_pearl.bin
```

- La couche anglaise ne contient que les textes (`msgdata/msg.narc`,
  construits par `tools/pc_port/build_lang_en.py`, cible `pdp_lang_en`) ;
  le reste vient de la ROM, quelle que soit sa langue. Avec une ROM
  anglaise, elle est inutile.
- **À trancher avec le launcher** : `tools/pc_port/package.py` ne met pas
  la couche anglaise dans le paquet (même statut que le dépôt pret public,
  mais construite à partir de la table de noms de l'archive de la ROM).
- Limites de l'anglais avec une ROM française : logo du titre et images
  contenant du texte restent en français.

## Ce qui ne doit jamais passer par le launcher

La ROM du joueur et les fichiers extraits : le joueur fournit sa propre ROM.

## Câble réseau (échanges et combats entre amis)

Contrat du launcher : `launcher/docs/cable.md`. Côté jeu :

- **Sans `POKEPC_CABLE`** (jeu lancé hors du launcher) : rien ne change, la
  radio est vide comme sur une DS seule.
- **Avec `POKEPC_CABLE=127.0.0.1:PORT`** : quand le jeu allume sa radio
  (Club Union, Colisée sans fil… et brièvement au menu principal), il ouvre
  **une** connexion TCP vers cette adresse (`platform_pc/cable_pc.c`), sans
  bloquer l'image, et lit la première ligne :
  `POKEPC-CABLE PRET <ami>` → relié ; `AUCUN` / `ECHEC` → radio vide.
  Pendant l'attente, le titre de la fenêtre affiche « En attente de l'ami
  (câble)… ». Le joueur annule en quittant le lieu : le jeu éteint sa radio
  et la connexion est fermée 5 s plus tard (si la radio ne se rallume pas
  entre-temps).
- **Format des octets** : paquets `[longueur u16 petit-boutiste][contenu]`.
  Le premier paquet de chaque côté est un bonjour : `PDPW`, version du
  protocole (`PC_CABLE_PROTOCOL`, `cable_pc.h`), code du jeu (`ADAE`,
  `APAF`…), langue. Diamant et Perle se parlent entre eux (comme sur DS),
  toutes langues ; un autre jeu ou une autre version du protocole est refusé
  poliment (connexion fermée, ligne dans le journal).
- **Ensuite** : la radio DS au niveau de l'API WM (`platform_pc/nitro/wm_pc.c`),
  deux consoles (parent AID 0, enfant AID 1) : balise du parent (`B`/`b`),
  demande et réponse de connexion (`C`/`A`), déconnexion (`D`), données MP
  d'un port (`M`, environ un paquet par image de chaque côté). Fermeture de
  la connexion = câble débranché (l'autre jeu voit la déconnexion).
- **Vérifié** (deux jeux sur un PC, relais qui imite le launcher :
  `tools/pc_port/cable_test.py`) : Diamant ↔ Perle au Club Union, chacun voit
  l'avatar de l'autre et ses messages, connexion en parlant à l'avatar,
  échange des cartes de dresseur (« GREET »), dessin à plusieurs (« DRAW »).
  **Échange complet** (« TRADE ») : écrans d'échange avec l'équipe de
  l'autre, choix, confirmation, animation, sauvegarde liée des deux
  consoles, retour à l'écran d'échange ; la sauvegarde rechargée contient le
  Pokémon reçu (Diamant reçoit le Carchacrok de Perle contre Tortipouss).
  Il fallait que les structures du jeu aient la disposition de la DS
  (`struct Pokemon` 0xEC, `struct Party` 0x590 : voir `PORTING_ROADMAP.md`,
  2026-12-08 suite 2) ; les anciennes sauvegardes PC sont converties au
  chargement.
- **Pas encore** : combats sans fil (Colisée). Linux : `cable_pc.c` a sa
  variante POSIX, pas encore compilée. Essai par Internet avec deux vrais
  launchers.
- **Latence** : le cycle MP attend la réponse de l'autre console à chaque
  paquet (comme sur DS). En local il tourne à 60 Hz ; par Internet il
  ralentira à 1/latence aller-retour (ex. 20 Hz à 50 ms), à vérifier avec
  deux vrais launchers (l'écran d'échange laisse 30 s pour choisir).
- Le jeu allume aussi brièvement sa radio au menu principal (recherche
  sans-fil) : il ouvre alors une connexion au launcher puis la ferme 5 s
  après. Le launcher tolère ces connexions courtes (launcher-source 43a9b3b,
  `launcher/docs/cable.md`, « Connexions courtes ») à une condition que le jeu
  respecte : rien n'est envoyé avant la ligne `PRET` (`cable_pc.c` : le bonjour
  part juste après, `pc_cable_send` refuse tout envoi avant).
