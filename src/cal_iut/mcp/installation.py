"""Page d'installation du serveur MCP, destinée à être lue par un assistant.

`GET /installer-mcp` est PUBLIQUE et ne contient AUCUN secret : une personne
colle ce lien dans sa conversation Claude (« installe le MCP cal-iut :
<lien> »), l'assistant lit la page, configure le serveur selon l'outil
utilisé. La clé personnelle ne passe JAMAIS par la conversation : la page
interdit à l'assistant de la demander, la personne la saisit elle-même.
L'adresse du serveur est celle du site, toujours en https (`adresse_publique`).
"""

from __future__ import annotations

import os

_MODELE = """# Installer le serveur MCP « cal-iut » (emploi du temps)

Tu es un assistant (Claude). Une personne te demande d'installer le serveur MCP de l'emploi du temps de l'IUT.
Suis ces étapes, dans l'ordre. Réponds en français.

- Adresse du serveur MCP : `{url_mcp}` (toujours en https : ne la change jamais en http)
- Transport : HTTP (Streamable HTTP), jamais stdio.
- Authentification : en-tête `Authorization: Bearer <CLÉ>`, où `<CLÉ>` est la clé personnelle de la personne.

## RÈGLE ABSOLUE : la clé ne passe JAMAIS par cette conversation

- **Ne demande pas la clé, et ne la lis pas si la personne l'a déjà écrite dans le chat.** Une clé collée dans une conversation Claude est enregistrée dans l'historique : il faut alors la révoquer et en créer une autre.
- Si la personne a déjà collé sa clé dans la conversation, dis-lui de la révoquer tout de suite (menu du profil → **Clé API** → Révoquer), d'en générer une nouvelle, et de ne l'écrire que dans les champs ci-dessous, pas dans le chat.
- Tu écris donc la configuration AVEC le texte `<CLÉ>` à la place de la clé, et tu dis à la personne de remplacer elle-même `<CLÉ>` par sa clé, dans le fichier, la commande ou le champ ouvert chez elle.
- Pour obtenir une clé : se connecter à {url_site}, menu du profil (avatar, en bas de la barre latérale), **Clé API**, donner un nom, **Générer une clé**, la copier (elle commence par `caliut_` et ne s'affiche qu'une fois).
- Ne lis pas de fichier `.env`, ne committe aucun fichier contenant la clé, ne l'affiche pas dans tes réponses.
- La clé donne les droits du compte : lecture seule, édition ou administrateur. Les écritures vers Celcat restent désactivées tant qu'un administrateur ne les arme pas.

## Étape 1 : repérer l'outil utilisé

Demande à la personne (ou déduis de ton environnement) si elle utilise Claude Code, Claude Desktop, Cursor ou Claude.ai dans le navigateur.

## Étape 2 : configurer

### Claude Code
Donne cette commande à la personne, qui remplace `<CLÉ>` par sa clé avant de la lancer :

```
claude mcp add --transport http --scope user cal-iut {url_mcp} --header "Authorization: Bearer <CLÉ>"
```

Si la commande `claude` n'est pas disponible, ajoute le bloc JSON ci-dessous dans `~/.claude.json` (clé `mcpServers`), en laissant `<CLÉ>` à remplacer par la personne.

### Claude Desktop, Cursor
Fusionne ce bloc avec le `mcpServers` existant du fichier de configuration
(Claude Desktop : `%APPDATA%\\Claude\\claude_desktop_config.json`, Cursor : `%USERPROFILE%\\.cursor\\mcp.json`), sans rien supprimer, puis ouvre le fichier et indique la ligne où la personne doit remplacer `<CLÉ>` :

```json
{{
  "mcpServers": {{
    "cal-iut": {{
      "type": "http",
      "url": "{url_mcp}",
      "headers": {{ "Authorization": "Bearer <CLÉ>" }}
    }}
  }}
}}
```

### Claude.ai (navigateur ou application), formule Pro ou supérieure
Ce n'est pas un fichier et tu ne peux pas le faire à sa place : explique ces gestes à la personne, qui saisit elle-même la clé dans le champ.
1. Customize → Connectors → Add custom connector.
2. Nom `cal-iut`, URL `{url_mcp}`, authentification **None**.
3. Dans **Request headers** : en-tête `authorization`, valeur `Bearer ` suivi de la clé (le mot Bearer, une espace, la clé).
4. Add, puis dans une conversation : + → Connectors → activer `cal-iut`.

## Étape 3 : vérifier

Quand la personne confirme que c'est fait, appelle l'outil `inspect` sans paramètre. Il doit renvoyer l'index des enseignants et des matières.
- 401 : clé absente, révoquée, ou mot `Bearer` oublié.
- 403 : le compte a le rôle « Accès API », qui ne peut pas utiliser le MCP.

## Étape 4 : mode d'emploi

Un changement d'emploi du temps se fait en trois temps : `inspect` (lire), `plan` (essai à blanc, montré à la personne), `apply` avec `confirm=true` seulement après son accord explicite.
Documentation complète : https://github.com/jules-crevoisier/cal-iut/blob/main/docs/MCP.md
"""


_HOTES_LOCAUX = ("localhost", "127.0.0.1", "[::1]", "testserver")


def adresse_publique(hote: str) -> str:
    """L'adresse du site À DONNER : toujours en https (la clé voyage dans un
    en-tête), sauf pour une machine locale. `CAL_IUT_PUBLIC_URL` prime. On
    ne se fie pas au schéma vu par l'application : derrière le proxy, il est
    en http même quand le visiteur est en https."""
    fixee = os.environ.get("CAL_IUT_PUBLIC_URL", "").strip().rstrip("/")
    if fixee.startswith("https://"):
        return fixee
    nu = hote.split(":")[0]
    return f"http://{hote}" if nu in _HOTES_LOCAUX else f"https://{hote}"


def page_installation(url_site: str) -> str:
    """Le texte de la page, pour le site `url_site` (sans barre finale)."""
    base = url_site.rstrip("/")
    return _MODELE.format(url_site=base, url_mcp=f"{base}/mcp")
