# Portage PC natif de Pokémon Diamant et Perle — feuille de route

Objectif : exécuter Pokémon Diamant et Pokémon Perle (pret/pokediamond)
nativement sur PC (Windows `.exe` d'abord, puis Linux), sans émulateur, au
même niveau de finition que les ports HeartGold et Platine : titre →
nouvelle partie → monde → combat → sauvegarde/rechargement, son, manette,
paquet, choix de la langue (français/anglais), clé `rom_dir`.

Le build DS (`make`, ROM « matching ») reste intact : tout le code PC est dans
`platform_pc/`, `tools/pc_port/`, ou sous `#ifdef PLATFORM_PC` avec le code
d'origine dans `#else`. La ROM du joueur fournit les données au premier
lancement ; ni ROM, ni données extraites, ni sauvegardes ne vont dans git ni
dans le paquet.

## Jalons

| Jalon | Contenu | Critère de sortie | État |
|---|---|---|---|
| **M0** Audit | Part de C et d'assembleur, choix de la méthode | §1 | ✅ |
| **R1** Traducteur | Asm ARM/Thumb → C symbolique | 0 instruction non traduite | ✅ 911 225 / 911 225 |
| **R2** Compilation | C traduit + C du jeu + SDK + couche Nitro, en 32 bits | `.exe` lié | ✅ |
| **M3** Démarrage | `NitroMain()` tourne | intro → titre sans plantage | ✅ |
| **M4/M5** Image | Moteurs 2D/3D (repris de HGSS) | titre, monde 3D, combats | ✅ titre, monde 3D, combats (2D + menus tactiles) |
| **M6** Son | Pilote son ARM7 (repris de HGSS) | musique du titre | ✅ signal vérifié (`audio_report.py`), écoute humaine à faire |
| **M7** Jeu | Nouvelle partie → monde → combat → sauvegarde → rechargement ; langue ; manette | parcours scripté | ✅ histoire complète FR + EN, Diamant + Perle (manette physique non testée) |
| **M8** Finitions | Paquet Windows, Linux, docs joueur | paquet + test Linux | ✅ paquets testés en dossier vierge ; Linux en attente de WSL |

## 1. Audit (M0, 2026-11-25)

Dépôt : pret/pokediamond (`b623abef1`). Le dépôt reconstruit à l'identique
Diamant US rév. 5 (`pokediamond.us.sha1`) et Perle US rév. 5
(`pokepearl.us.sha1`), les deux ROM du joueur.

| Partie | C | Assembleur |
|---|---|---|
| `arm9/src` (jeu, programme principal) | 151 fichiers | — |
| `arm9/asm` (jeu, NitroSystem, MSL, runtime, Wi-Fi) | — | 349 fichiers, 6 083 fonctions |
| `arm9/overlays` (86 overlays) | 41 fichiers | 198 fichiers, 15 873 fonctions |
| `arm9/lib` (NitroSDK, FND, MSL) | 105 fichiers | 2 (syscall) |
| `arm7` | 30 fichiers | 858 fonctions |

Diamant est donc encore **majoritairement en assembleur** (environ 22 000
fonctions contre environ 4 000 en C). NitroSystem (G2D, G3D, GFD, SND) est
presque entièrement en assembleur.

## 2. Décisions

| Décision | Choix | Raison |
|---|---|---|
| Méthode | **Port hybride** : le C est compilé nativement, l'assembleur est traduit en C par `tools/pc_port/recomp/dprecomp.py` (dérivé du traducteur de Noire 2) | trop d'assembleur pour un portage à la main ; pas de décomp sœur à la même version de NitroSystem |
| Cible | **Programme 32 bits** (Windows : `i686-w64-mingw32-clang` de llvm-mingw ; Linux : `-m32`) | les structures partagées entre le C et le code traduit gardent la disposition DS (pointeurs de 4 octets) sans rien réécrire |
| Traduction | **Symbolique** : `ldr r0, =gSystem` → adresse hôte de `gSystem` ; `bl Heap_Alloc` → appel de la fonction C par un adaptateur ; `.word sub_x` → adresse hôte | le code ne dépend pas des adresses DS : il marche avec les données de la ROM française comme de l'anglaise ; les mods de code C restent possibles |
| Adaptateurs | `tools/pc_port/recomp/gen_glue.py` d'après les prototypes extraits par Clang (`protos.py`) : `ad_<f>` (registres ARM → appel C) pour chaque fonction C, y compris `static` ; point d'entrée natif typé pour chaque fonction traduite ; table d'appels indirects par adresse hôte | une seule convention à chaque frontière, générée |
| ARM7 | Remplacé par la couche Nitro PC (OS, FS, CARD, PAD/TP, RTC, son, radio vide) reprise de HeartGold | comme HGSS et Platine |
| Couche PC | `platform_pc/` : HAL de Platine (préfixe `PDP_`), couche Nitro de HeartGold adaptée aux en-têtes SDK de pokediamond (`nitro_compat/pdp_sdk_all.h`) | ces en-têtes sont « à plat » (`CARD_common.h`…), proches de ceux qu'utilise HGSS |
| Versions jumelles | `PDP_GAME_VERSION=DIAMOND` ou `PEARL` : deux exécutables (`pokediamond`, `pokepearl`), chacun n'accepte que sa ROM (code `ADA`/`APA` lu dans l'en-tête), avec ses données et sa sauvegarde | comme HeartGold/SoulSilver |

### Choix par module encore en assembleur

| Module | Choix |
|---|---|
| Code du jeu (`unk_*.s`, `scrcmd_*.s`, overlays) | (c) recompilation statique |
| NitroSystem G2D/G3D/GFD/SND/FND (`NNS_*.s`) | (c) recompilation statique (même version que le jeu, disposition DS garantie) |
| DGT, SOC/SSL/CPS/DWC/WCM/VCT (Wi-Fi) | (c) recompilation statique (code mort hors ligne) |
| MSL (bibliothèque C), runtime Metrowerks (division, flottants logiciels, 64 bits) | (b) à la main : `platform_pc/recomp/rt_native.c` (libc de l'hôte) |
| SPI (tactile, micro, alimentation), RTC externe, WM, CTRDG | (b) couche Nitro PC et `nitro/pd_sdk_extra_pc.c` |
| Fonctions `asm` dans des `.c` du SDK (matrices, FIFO) | (b) `nitro/sdk_asm_pc.c` ; `tools/pc_port/strip_funcs.py` les retire des copies du SDK |
| Fonctions `asm` du jeu avec variante `NONMATCHING` | C de la variante `NONMATCHING` |

## 3. Construire (Windows)

Détails : `docs/pc_port/BUILDING.md`. Le plus simple :
`sh tools/pc_port/build.sh build-pc` (Diamant) et
`sh tools/pc_port/build.sh build-pc-pearl` (Perle) : un dossier neuf est
configuré tout seul (llvm-mingw de winget, SDL2 du port HeartGold de la
machine). À la main :

```
cmake -S platform_pc -B build-pc -G Ninja -DCMAKE_C_COMPILER=<llvm-mingw>/bin/i686-w64-mingw32-clang.exe -DCMAKE_ASM_COMPILER=<idem>
cmake --build build-pc
```

`-DPDP_GAME_VERSION=PEARL` dans un autre dossier de build pour Perle.

La configuration génère : index NARC (`gen_naix.py`), identifiants de
messages (`gen_msg_headers.py`), identifiants d'overlays (`gen_overlay_ids.py`),
copies du SDK sans fonctions `asm` (`strip_funcs.py`), prototypes
(`protos.py`), traduction (`dprecomp.py`), adaptateurs (`gen_glue.py`).

## 4. Journal

- 2026-11-25 : audit ; choix du port hybride 32 bits.
- 2026-11-26 : traducteur symbolique : 466 fichiers, 21 633 fonctions,
  911 225 instructions, 100 % traduites ; tout le C généré compile ; données
  de l'asm assemblées pour i686. Couche PC copiée et adaptée ; prototypes de
  249 fichiers C ; adaptateurs générés ; il ne restait que 56 fonctions de
  bibliothèque, écrites à la main (`rt_native.c`).
- 2026-11-26 : premier `.exe` lié (`build-pc/pokediamond.exe`). Corrigés en
  chemin : fonctions déclarées `.global` par les macros `*_func_start`,
  adresses de fonctions de la libc prises par le code traduit, NVRAM du
  firmware (réglages Wi-Fi) remplacée par une image en mémoire
  (`hle.txt`), registres 3D et diviseur écrits par le C natif
  (`registers.h`, bloc `PLATFORM_PC`), changements de banques VRAM
  (`GX_vramcnt.c`, `GX_state.c`, sous `PLATFORM_PC`). Vérifié en images :
  copyrights, intro (logo, héros), écran titre (logo Diamant, Dialga 3D),
  début de la nouvelle partie (texte du professeur Sorbier).
- Piège d'environnement : les `clang.exe` de llvm-mingw ont disparu un
  moment (restaurés) ; `clang-23.exe` avec `CMAKE_C_COMPILER_TARGET=i686-w64-mingw32`
  fait le même travail.
- 2026-11-26 (suite) : nouvelle partie jouée par script jusqu'à la chambre du
  héros (monde 3D, émission de télé). Corrigés : fuite de l'imprimante de
  texte (fonction déclarée `(void)` en C alors que l'asm lit `r0` : `text.c`,
  `unk_020061E8.c` ; `gen_glue.py` retient désormais la déclaration la plus
  large) ; traducteur : `bl` vers une étiquette (de la même fonction ou d'une
  autre) à portée d'une branche = appel d'un sous-programme, plus un saut
  long (registres et SP perdus sinon) ; données de l'asm alignées sur 4 en
  début de section ; variables d'overlay remises à leur état initial à chaque
  chargement (`gen_overlay_sections.py`). Outils : `tools/pc_port/newgame_test.sh`
  (partie scriptée + planche de captures), `contact_sheet.py`, trace des
  fonctions traduites avec r0, r1 et SP (`PDP_FNTRACE=N`).
- 2026-11-26 (soir) : histoire jouée par script jusqu'au starter, au premier
  combat, aux scènes qui suivent et aux combats sauvages de la Route 201, sans
  nouveau correctif du jeu. Outils de test (`pd_test_hooks_pc.c`) :
  `PDP_TEST_GOTO="X,Z[@CARTE];…"` (le joueur marche de case en case, appuie
  sur A pendant les scènes), `PDP_TEST_GOTO_STOP`, `PDP_TEST_IDLE_KEYS`
  (touches jouées quand le terrain est libre : sauvegarde après une scène de
  durée variable), `PDP_TEST_MAP` (plan ASCII autour du joueur),
  `tools/pc_port/map_events.py` (portes d'une carte), `tools/pc_port/play.sh`.
  Sauvegardes jalons locales (jamais publiées) : `build-pc/save_route201.bin`,
  `save_starter.bin`, `save_shoes.bin`.
- 2026-11-26 (soir) : deux bugs vus dans la fenêtre de sauvegarde, corrigés :
  - temps de jeu bloqué à 0:00 : il est compté sur le timer matériel 3
    (`arm9/src/timer3.c`), que la couche PC n'animait pas. Les timers 2 et 3
    avancent maintenant à chaque VBlank des cycles ARM9 d'une image, avec
    l'IRQ de débordement (`nitro_pc.c`, `timers_vblank`) ;
  - nom du joueur absent : `ov05_021E8310.s` lit sa table un mot *avant* le
    symbole (`[ov05_021F78C4 - 4]`), mot qui appartient sur DS à la donnée
    précédente d'un autre fichier. Le traducteur recopie désormais, devant le
    premier symbole en lecture seule de chaque fichier, les 16 derniers octets
    de la donnée qui le précède à l'adresse DS (`RODATA_TAILS`,
    `dprecomp.py` ; 65 fichiers concernés). Classe de bug à garder en tête :
    tables lues hors de leurs bornes, qui dépendent de l'ordre de l'éditeur
    de liens DS.
- **2026-11-28 — Reprise sur le nouveau PC** (dépôt déplacé de
  `D:\LUC\pokemonall` vers `D:\data\LUC\pokemonall`, utilisateur Windows
  `lucfk`). Chemins absolus corrigés (`tools/pc_port/*.sh`, ce document).
  Anciens dossiers de build gardés sous `build-pc-old/` et
  `build-pc-pearl-old/` (leurs `CMakeCache.txt` pointent vers l'ancien PC ;
  ils contiennent les sauvegardes jalons d'origine). Nouveaux dossiers
  configurés de zéro : `tools/pc_port/build.sh` configure seul un dossier
  neuf (llvm-mingw de winget, SDL2 du port HeartGold de la machine) et
  réutilise les résultats des ~200 tests de configuration de SDL2 d'un
  autre dossier de build (40 min → 25 min ; chaque test est un petit exe que
  l'antivirus analyse). Les deux exécutables recompilés ; partie scriptée :
  même point qu'avant (sauvegarde « chaussures » rechargée, Maman et les
  Chaussures de course). Build DS : `check_ds_sources.py` → 0 différence.
- **2026-11-28 — Crochets de test de l'histoire** (même jeu de variables
  que Platine, préfixe `PDP_`, `platform_pc/nitro/pd_test_hooks_pc.c`) :
  `PDP_TEST_GIVE_MON`, `PARTY_LEVEL`, `GIVE_ITEMS`, `BADGES`, `MOVES`,
  `SPECIES`, `FLAGS`, `VARS`, `HEAL`, `TRAINER`, `WILD`, `TALK`, `MASH`,
  `SAVE_AT` (sauvegarde du menu, `Field_SaveGame` de l'overlay 05) et le
  journal `progress:` (badges, argent, carte). Presque tout s'appuie sur le
  C déjà décompilé de Diamant (`GiveMon`, `HealParty`, `Bag_AddItem`,
  `SetupAndStartTrainerBattle`…). `PDP_TEST_MAP` liste aussi les
  personnages actifs de la carte. Corrigés en route : `PDP_TEST_SAVE_AT`
  ne faisait rien (il attendait une fonction de HeartGold) ; un « MASH »
  bloqué tant que le « TALK » attendait un terrain libre.
- **2026-11-28 — `tools/pc_port/story_run.py`** (repris de Platine) : une
  étape par dresseur majeur, case du dresseur lue dans les données
  d'évènements du dépôt (objet repéré par son sprite), vrai script du
  champion (dialogue, combat, badge, CT), sauvegarde, étape suivante depuis
  cette sauvegarde. Particularités de Diamant : l'arène de Vestigion cache
  Flo tant que la variable 0x40AE (dresseurs du cadran battus) est < 4
  (script d'entrée de la carte, décodé à la main) → réglée à 4 ; Byron
  (plateforme d'ascenseur) et le Conseil 4 en combat direct ; Lance-Flammes
  contre Byron (Archéomire a Lévitation). **Histoire complète en anglais
  (ROM US) : 8 arènes, Conseil 4, Cynthia, Panthéon, générique, retour à
  l'écran titre**, sans aucun correctif du jeu.
- **2026-11-28 — Langue** : en mode `auto`, une ROM donnée par `--rom` /
  `PDP_ROM` impose maintenant sa langue (extraite au besoin) ; avant, le jeu
  reprenait la première langue déjà extraite, et un premier « parcours
  français » avait tourné en anglais sans le dire (le rapport de
  `story_run.py` affiche désormais la langue).
- **2026-11-28 — Perle** : nouvelle partie complète (ROM US) jusqu'à la
  chambre, sauvegarde en jeu, rechargement « CONTINUER ».
- **2026-11-28 — Paquet en dossier vierge** : les deux paquets
  (`dist/*.zip`, 8,0 Mio) dézippés dans un dossier neuf, ROM trouvée par
  `rom_dir` (Diamant US) ou `--rom` (Perle FR), extraction, intro : ✅. Sur
  ce PC, AVG ne bloque plus les exécutables copiés hors du build.
- **2026-11-28 — Son** : `tools/pc_port/audio_report.py` (repris de Platine)
  sur intro + titre + terrain + combat sauvage (ROM FR) : crête −1,0 dBFS,
  aucune saturation, aucune coupure ni craquement, stéréo (corrélation
  0,86), notes justes (+2,8 cents en moyenne), spectrogramme cohérent.
- **2026-11-28 — Bug corrigé : adresses de fonctions dans des octets
  bruts.** Tournée des lieux : plantage en entrant dans le hall de la Tour
  de Combat (`call_addr: no function at 0x020422F5`). La table des
  commandes de script `UNK_020F4270` (`scrcmd_9.s`) est écrite en `.byte`
  et contient des adresses DS de fonctions (`0xF5, 0x22, 0x04, 0x02` =
  `sub_020422F4` + Thumb) que le traducteur ne pouvait pas relier. Correctif
  de classe : `gen_glue.py` enregistre aussi chaque fonction traduite du
  programme principal sous son adresse DS (la plage 0x02000000-0x023FFFFF
  ne contient jamais de fonction hôte) ; pour les overlays, qui partagent
  leurs adresses, `call_addr` se replie sur la fonction de l'overlay chargé
  à ce moment (`rc_ovl_entries_`, `pc_overlay_loaded`). Détecteur :
  `tools/pc_port/find_raw_code_ptrs.py` (18 cas dans le programme principal,
  35 mots d'overlays dont une partie de vraies tables, ex. overlay 83).
- **2026-11-28 — Tests sans fenêtre** : `PDP_HIDDEN=1` crée la fenêtre cachée (ni affichée ni prise de focus, les captures marchent) ; tous les scripts de test l'activent (l'utilisateur travaille sur le même PC).
- **2026-11-28 — Documentation** : `docs/pc_port/README.md` (index),
  `BUILDING.md`, `TESTING.md` (toutes les variables `PDP_*`),
  `LAUNCHER.md`, `MODDING.md` ; guide joueur mis à jour.
- **2026-12-08 — Câble réseau du launcher (J12) : sans-fil DS entre deux
  PC.** Contrat : `launcher/docs/cable.md` ; côté jeu : `docs/pc_port/LAUNCHER.md`.
  - `platform_pc/cable_pc.c` : client TCP non bloquant de
    `POKEPC_CABLE=127.0.0.1:PORT` (ligne `POKEPC-CABLE PRET|AUCUN|ECHEC`,
    paquets avec longueur, bonjour `PDPW` + version du protocole + code du
    jeu + langue, attente affichée dans le titre de la fenêtre, annulation
    quand le jeu éteint sa radio). Sans la variable : radio vide, comme avant.
  - `platform_pc/nitro/wm_pc.c` réécrit : réseau de deux DS au niveau de
    l'API WM (balises, scans, connexion parent/enfant, données MP par port,
    déconnexion), avec les dispositions exactes des callbacks de ce SDK
    (lues dans `WmReceiveFifo` et la bibliothèque WH du jeu). Corrigés en
    chemin : identifiants d'API repris de HeartGold (faux pour ce SDK) ;
    périodes de scan / balise dispersées au hasard comme sur DS (deux jeux
    lancés ensemble scannaient toujours en même temps et ne se trouvaient
    jamais) ; un parent envoie ses données MP même sans enfant.
  - **Bug du port corrigé : le Club Union arrêtait le jeu** (`OS_Terminate`)
    — avant d'utiliser la radio, le jeu demande à l'ARM7 de charger son
    module sans-fil (`WVR_StartUpAsync` = `sub_02090DB8`, requête PXI).
    Corps HLE (`hle.txt`, `rt_native.c`) : « en cours » puis succès au
    V-Blank suivant. `hle.txt` couvre désormais aussi les appels depuis le C
    (entrées natives vers le corps HLE, `dprecomp.py`). `OS_Terminate`
    affiche maintenant la pile et les dernières fonctions traduites.
  - Outils : `tools/pc_port/cable_test.py` (deux jeux cachés et muets, relais
    qui imite le launcher, préchauffage des exe contre l'antivirus),
    `PDP_WM_DEBUG=1`, `PDP_TEST_MASH=P:DÉBUT:FIN`.
  - **Vérifié** (Diamant US ↔ Perle US) : au Club Union chacun voit l'avatar
    et les messages de l'autre ; parler à l'avatar → connexion → « GREET » :
    échange des cartes de dresseur ; « TRADE » : les deux écrans d'échange
    s'ouvrent, chacun avec l'équipe de l'autre.
- **2026-12-08 (suite) — Échange par le câble : radio rendue fidèle au
  cycle MP de la DS.** Causes trouvées et corrigées (`wm_pc.c`) :
  - **cycle MP** : sur DS le parent envoie, l'enfant répond avec ce que son
    jeu a mis en file (ou rien), et l'envoi du parent ne se termine qu'à la
    réponse ; le jeu bâtit chaque paquet d'après le tour précédent (un
    enfant sans réponse est noté parti → erreur en mode échange). Émulé :
    l'enfant garde ses données jusqu'au paquet suivant du parent et répond
    `M` ou `K` (vide), le parent termine son envoi à la réponse (ou après
    30 images) ;
  - au plus un paquet livré par image (le tampon de réception du jeu
    débordait quand TCP en apportait plusieurs d'un coup) ; envoi immédiat
    sur le câble (plus d'attente du V-Blank) : le cycle tourne à 60 Hz en
    local (20 Hz avant) ;
  - départ de l'autre console signalé après 1 s (durée de vie du lien) et
    annulé si ce jeu ferme lui-même : deux jeux qui ferment ensemble une
    session ne se voient plus partir en premier ;
  - données reçues dans des tampons persistants (et non sur la pile).
  - Pièges du script de test, pas du jeu : le terrain tourne à 30 images/s
    (A tenu 6 images) ; l'écran d'échange laisse **30 s** pour choisir
    (`ov71_02230C1C`) ; il est prêt 400 à 1 000 images après son chargement.
  - Pilote de test `PDP_TEST_UNION=talk|answer` (`pd_test_hooks_pc.c`) et
    journal `[comm]` de l'automate de communication (`PDP_WM_DEBUG=1`).
  - **Résultat** : GREET (cartes de dresseur), DRAW (dessin à plusieurs),
    écrans d'échange et choix des Pokémon des deux côtés.
  - **Reste** : juste après les deux choix, assertion
    `Party_GetMonByIndex(équipe de l'autre, 0)` (équipe vide) dans les deux
    jeux → écran d'erreur → retour au titre. Le transfert de l'équipe
    complète (commande 0x16, 0x590 octets, `ov71_0222F480` →
    `sub_02030A78`, anneau `unk54C` de `unk_0202F150.c`) n'aboutit pas ; à
    suivre paquet par paquet. Puis combats sans fil (Colisée), essai par
    Internet avec deux launchers (latence), Linux. Après l'écran d'erreur,
    le rechargement plante (lecture à 0 dans `sub_02048DAC`, tâche de warp) :
    à regarder aussi.
- **2026-12-08 (suite 2) — Structures du jeu à la disposition DS.** Cause de
  l'assertion ci-dessus : sur PC `sizeof(struct Pokemon)` valait 240 et
  `struct Party` 1448, contre 0xEC et 0x590 sur DS. Le gestionnaire de la
  commande 0x16 (`sub_02083BAC`, table `UNK_020FBF98`) redemande des morceaux
  jusqu'à `SaveArray_Party_sizeof()` : un deuxième morceau (des restes)
  écrasait l'équipe de l'autre. Origine : MWCC aligne les entiers 64 bits
  sur 4, le x86 Microsoft (mingw, `-malign-double`) sur 8 ; `BoxPokemon`
  contient un `u64` (rubans), `SysInfo_RTC` deux `s64`.
  - Correctif : `u64`/`s64` alignés sur 4 sous `PLATFORM_PC`
    (`include/nitro/types.h`) et `-mno-ms-bitfields` (disposition GCC/ARM des
    champs de bits) pour le code du jeu ; le code hôte (SDL, libc) ne voit
    pas ces types. Les sauvegardes et paquets sans fil ont désormais la
    disposition DS : une sauvegarde de DS (ou d'émulateur) se charge telle
    quelle.
  - Quatre tableaux de sauvegarde changent de taille (infos système
    104 → 92, équipe 1448 → 1424, pension 488 → 480, boîtes PC
    74192 → 74184 ; bloc 0 0xC12C → 0xC100, bloc 1 0x121E8 → 0x121E0).
    `platform_pc/save_pc.c` convertit une fois, au chargement, une
    sauvegarde des builds PC antérieurs (deux emplacements, deux blocs,
    pieds et CRC refaits) et garde l'original à côté
    (`save.bin.pc-old-layout`). Vérifié : la sauvegarde 8 badges se
    recharge à la Ligue.
  - Outil `tools/pc_port/check_struct_layout.py` : chaque offset noté dans
    les en-têtes (`/* 0x24 */`, `// size: 0xEC`) devient une assertion
    statique compilée avec les options du build PC ; 273 notes, 0 écart
    (4 notes fausses dans les en-têtes, listées dans l'outil).
  - **Résultat : échange complet par le câble** (Diamant US ↔ Perle US) :
    équipe envoyée une seule fois (1 424 octets), choix, confirmation,
    animation (overlay 81), sauvegarde liée (synchros 0x6F/0x70 de
    `sub_020336C8`), retour à l'écran d'échange ; la sauvegarde de Diamant
    rechargée a le Carchacrok reçu en tête d'équipe. Le pilote de test
    s'arrête au retour sur l'écran d'échange (y laisser des A ouvrait le
    RÉSUMÉ, et une fois une erreur de communication : délai de choix
    dépassé). `PDP_BACKTRACE_AT=N` vide aussi la trace des fonctions
    traduites (`PDP_FNTRACE`).
  - Reste : combats sans fil (Colisée), essai par Internet (latence), Linux ;
    plantage au rechargement après l'écran d'erreur (`sub_02048DAC`).
- Coordination : compilations complètes et longues parties de test par
  `D:/data/LUC/pokemonall/tools/heavy.sh` (`tools/pc_port/build.sh`).

## 5. Où en est le port (2026-11-26, soir)

**Vérifié par parties scriptées et captures :**

| Quoi | Diamant | Perle |
|---|---|---|
| Intro, écran titre (logo + légendaire en 3D) | ✅ US, ✅ FR | ✅ US, ✅ FR |
| Nouvelle partie complète (tactile, noms) → chambre en 3D | ✅ US | — |
| Monde : déplacements, escalier, dialogues, sortie dans Bourg Geon | ✅ US | — |
| Sauvegarde en jeu (menu) + rechargement « CONTINUER » | ✅ US | — |
| Route 201 → lac Vérité → choix du starter (Tortipouss) → combat contre Étourmi | ✅ US | — |
| Scènes suivantes (Prof. Sorbier, Maman, Chaussures de course), sauvegardes jalons | ✅ US | — |
| Combats sauvages (hautes herbes) : menu tactile, attaques, XP, niveau supérieur | ✅ US | — |
| Son (musique intro/titre produite ; WAV à écouter) | ✅ produit | — |
| Français (ROM FR `ADAF`/`APAF`) : textes, logo, « Game Freak présente » | ✅ | ✅ |
| Anglais avec une ROM française (`language = en`, couche `pdp_lang_en`) | ✅ (« My name is Rowan. ») | — |
| `rom_dir` + choix de la ROM par l'en-tête parmi plusieurs ROM | ✅ (Perle a pris `APAE` dans `roms/`) | ✅ |
| Paquet (`tools/pc_port/package.py`, exe allégé + README bilingue, 7,9 Mio) | ✅ construit | ✅ construit |
| Build DS « matching » (`check_ds_sources.py`) | ✅ 0 différence | |

**Correctifs du jour (classes) :** déclarations C plus étroites que l'asm
(paramètres manquants, retour `u16` d'un pointeur) ; `bl` vers une étiquette
= appel ; données de l'asm alignées ; variables d'overlay réinitialisées au
chargement ; archives localisées `resource/fra/…` cherchées couche par couche ;
membres d'archive absents de la ROM française (écran ESRB américain) ignorés
(`filesystem.c`, sous `PLATFORM_PC`) ; langue du jeu (`GAME_LANGUAGE`,
`gGameLanguage`) prise de la ROM ; prototypes extraits avec la bonne cible
(`--target`, 32 bits) quand le compilateur est `clang-NN.exe`.

**Bloquant de l'environnement :** un exécutable copié hors de son dossier de
build reste figé au démarrage (AVG). Le test du paquet en conditions réelles
(dossier vierge) demande une exception antivirus.

**Point au 2026-11-28 (soir)** : histoire complète (8 arènes, Conseil 4,
Cynthia, Panthéon, générique) en français (Diamant, ROM FR, 13/13), en
anglais (Diamant ROM US 13/13, Perle ROM US 13/13, anglais sur ROM FR :
arène 1 + Cynthia) ; tournée des lieux 47/47 ; Perle : nouvelle partie,
sauvegarde, rechargement, lieux avec la ROM FR ; paquets testés en dossier
vierge ; build DS 0 différence. Le blocage AVG de l'ancien PC n'existe plus.

**Prochaines étapes :**
1. Linux : l'utilisateur installe WSL (`wsl --install -d Ubuntu`, admin),
   puis build 32 bits (`-m32`, multilib) avec `HEAVY_POOL=wsl`.
2. Écoute du son et vraie manette (utilisateur).
3. Overlays : passer en revue les 35 mots de `find_raw_code_ptrs.py`
   (repli `call_addr` déjà en place).
4. Décider si la couche anglaise est livrée dans le paquet (launcher).
5. Tests de systèmes par les menus (Pokédex, Sac, PC, boutique, Surf/Vol…).

**Historique (2026-11-26) :**

1. Continuer l'histoire (Littorella, Bonaugure) ; capture d'un Pokémon.
2. Perle : nouvelle partie + sauvegarde ; vérifier le français de Perle.
3. Écoute du son par l'utilisateur ; manette physique.
4. Paquet testé dans un dossier vierge (après l'exception antivirus) ;
   décider si la couche anglaise (textes du dépôt) est livrée dans le paquet.
5. Linux (32 bits, `-m32`, `HEAVY_POOL=wsl`).
6. Classes de bugs à chercher systématiquement : déclarations C de fonctions
   asm avec moins de paramètres ou un retour plus étroit que l'asm.
