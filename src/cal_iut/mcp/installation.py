"""Page d'installation du serveur MCP, destinée à être lue par un assistant.

`GET /installer-mcp` est PUBLIQUE et ne contient AUCUN secret : une personne
colle ce lien dans sa conversation Claude (« installe le MCP cal-iut :
<lien> »), l'assistant lit la page, configure le serveur selon l'outil
utilisé et ne demande que la clé personnelle (menu du compte → Clé API).
L'adresse du serveur est celle par laquelle la page a été appelée.
"""

from __future__ import annotations

_MODELE = """# Installer le serveur MCP « cal-iut » (emploi du temps)

Tu es un assistant (Claude). Une personne te demande d'installer le serveur MCP de l'emploi du temps de l'IUT.
Suis ces étapes, dans l'ordre. Réponds en français.

- Adresse du serveur MCP : `{url_mcp}`
- Transport : HTTP (Streamable HTTP), jamais stdio.
- Authentification : en-tête `Authorization: Bearer <CLÉ>`, où `<CLÉ>` est la clé personnelle de la personne.

## Règles de sécurité

- Ne devine ni n'invente jamais de clé. Demande-la à la personne, une seule fois.
- Pour l'obtenir : se connecter à {url_site}, ouvrir le menu du compte (avatar, en bas de la barre latérale), **Clé API**, donner un nom, **Générer une clé**, la copier (elle commence par `caliut_` et ne s'affiche qu'une fois).
- Ne lis pas de fichier `.env`, ne committe aucun fichier contenant la clé, ne l'affiche pas en entier dans tes réponses.
- La clé donne les droits du compte : lecture seule, édition ou administrateur. Les écritures vers Celcat restent désactivées tant qu'un administrateur ne les arme pas.

## Étape 1 : repérer l'outil utilisé

Demande à la personne (ou déduis de ton environnement) si elle utilise Claude Code, Claude Desktop, Cursor ou Claude.ai dans le navigateur.

## Étape 2 : configurer

### Claude Code
Exécute (en remplaçant `<CLÉ>` par la clé donnée) :

```
claude mcp add --transport http --scope user cal-iut {url_mcp} --header "Authorization: Bearer <CLÉ>"
```

Si la commande `claude` n'est pas disponible, ajoute le bloc JSON ci-dessous dans `~/.claude.json` (clé `mcpServers`).

### Claude Desktop, Cursor
Fusionne ce bloc avec le `mcpServers` existant du fichier de configuration
(Claude Desktop : `%APPDATA%\\Claude\\claude_desktop_config.json`, Cursor : `%USERPROFILE%\\.cursor\\mcp.json`), sans rien supprimer :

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
Ce n'est pas un fichier : explique ces gestes à la personne.
1. Customize → Connectors → Add custom connector.
2. Nom `cal-iut`, URL `{url_mcp}`, authentification **None**.
3. Dans **Request headers** : en-tête `authorization`, valeur `Bearer ` suivi de la clé (le mot Bearer, une espace, la clé).
4. Add, puis dans une conversation : + → Connectors → activer `cal-iut`.

## Étape 3 : vérifier

Redémarre ou recharge l'outil si besoin, puis appelle l'outil `inspect` sans paramètre. Il doit renvoyer l'index des enseignants et des matières.
- 401 : clé absente, révoquée, ou mot `Bearer` oublié.
- 403 : le compte a le rôle « Accès API », qui ne peut pas utiliser le MCP.

## Étape 4 : mode d'emploi

Un changement d'emploi du temps se fait en trois temps : `inspect` (lire), `plan` (essai à blanc, montré à la personne), `apply` avec `confirm=true` seulement après son accord explicite.
Documentation complète : https://github.com/jules-crevoisier/cal-iut/blob/main/docs/MCP.md
"""


def page_installation(url_site: str) -> str:
    """Le texte de la page, pour le site `url_site` (sans barre finale)."""
    base = url_site.rstrip("/")
    return _MODELE.format(url_site=base, url_mcp=f"{base}/mcp")
