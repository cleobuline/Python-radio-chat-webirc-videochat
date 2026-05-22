# 🏰 Python Radio Chat — Web IRC + VideoChat

**Une citadelle cyberpunk poétique en Python.**

Chat IRC web, vidéochat WebRTC pair-à-pair, intégration radio Icecast, bots IA conversationnels — le tout dans deux fichiers Python autonomes, sans framework lourd, sans usine à gaz Node.js.

Conçu comme alternative légère à thelounge, KiwiIRC, mibbit. Là où les autres sont génériques, celui-ci s'intègre à votre identité visuelle et à votre écosystème.

> **Production en service sur [labynet.fr](https://labynet.fr)** depuis mai 2026.

---

## ✨ Caractéristiques

### 💬 `labynet_chat.py` — Chat IRC Web

- **Une vraie connexion IRC par visiteur** (pas de bot passerelle) — présence native dans le channel
- **TLS de bout en bout** : HTTPS, WSS, IRC port 6697
- **Popups MP draggables** qui flottent par-dessus toute la fenêtre du navigateur (style latetedanslenet ressuscité)
- **Halo rose** de notification quand un nouveau message privé arrive
- **Tab completion** des pseudos (style IRC classique)
- **Bandeau radio Icecast intégré** : waveform animée, métadonnées qui défilent, volume
- **Sidebar utilisateurs** distinguant connexions IRC natives et visiteurs web
- **Auto-reconnect** côté client, keepalive WebSocket
- **Historique des messages** pour les visiteurs qui rejoignent en cours de route
- **Esthétique cyberpunk** : gold sur noir profond, monospace, bordures fines

### 📹 `labynet_videochat.py` — VideoChat WebRTC

- **Fenêtres vidéo flottantes draggables** — chaque webcam est sa propre fenêtre déplaçable, comme [latetedanslenet](https://fr.wikipedia.org/wiki/La_T%C3%AAte_dans_le_net) avant sa disparition
- **WebRTC P2P mesh** avec serveur STUN public (Google) — pas de serveur média à héberger
- **Vidéo seule** (pas d'audio WebRTC) : la radio fournit la bande-son commune à tous les visiteurs
- **Cam optionnelle** : on arrive en spectateur, on active sa caméra quand on veut
- **Chat texte synchronisé** sur un canal IRC dédié (`#chatvideo`)
- **Clic sur vignette** = ouvre une popup MP avec cette personne
- **Z-index dynamique** : la fenêtre cliquée passe au premier plan automatiquement
- **Notification pm_open** : le destinataire voit la popup s'ouvrir en temps réel chez lui

### 🐍 `minute_du_serpent.py` — IA hallucinatoire

- Génère toutes les 15 minutes (via cron) un délire poétique cyberpunk
- Utilise Ollama (qwen2.5:7b à température 1.4)
- Diffusion vocale via SSH+`say` sur Mac (voix Aurélie)
- Fade in/out musical via AppleScript sur Music.app
- **Affiche le texte propre sur le web** dans une bulle scrollable du bandeau

---

## 🏗️ Architecture

```
                    ┌────────────────────────┐
                    │  Apache + Let's Encrypt│  (HTTPS + WSS reverse proxy)
                    └────────────┬───────────┘
                                 │
        ┌────────────────────────┼────────────────────────┐
        │                        │                        │
   ┌────▼────────┐         ┌────▼────────┐         ┌────▼────────┐
   │  port 5002  │         │  port 5003  │         │  port 5001  │
   │ labynet_chat│         │labynet_video│         │  juriste    │
   │   .py       │         │  chat.py    │         │  (bot IA)   │
   └────┬────────┘         └────┬────────┘         └─────────────┘
        │                       │
        │ IRC TLS 6697          │ IRC TLS 6697
        └───────────┬───────────┘
                    │
              ┌─────▼─────┐
              │  ngIRCd   │  ← bots IA (Ollama, Claude, Gemini, ...)
              └───────────┘
```

**Le canal IRC est le backbone du système.** Web, vidéo, bots IA, clients IRC natifs (mIRC, irssi, HexChat) — tout transite par IRC. Cela permet une intégration transparente entre tous les usages.

---

## 🚀 Installation

### Dépendances

```bash
sudo apt install python3 python3-pip
pip3 install flask flask-sock irc httpx
```

### Configuration

Éditer en haut de `labynet_chat.py` et `labynet_videochat.py` :

```python
IRC_SERVER  = "irc.example.com"   # votre serveur IRC
IRC_PORT    = 6697                 # 6697 pour TLS, 6667 pour clair
IRC_CHANNEL = "#monchannel"
MAX_HISTORY = 50
```

### Lancement direct (dev)

```bash
python3 labynet_chat.py        # écoute sur :5002
python3 labynet_videochat.py   # écoute sur :5003
```

### Lancement en service systemd (production)

Créer `/etc/systemd/system/labynet-chat.service` :

```ini
[Unit]
Description=Labynet Chat
After=network-online.target

[Service]
Type=simple
User=labynet
WorkingDirectory=/home/labynet/site
ExecStart=/usr/bin/python3 /home/labynet/site/labynet_chat.py
Restart=on-failure
RestartSec=5
Environment=CHAT_PORT=5002
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now labynet-chat
```

Pareil pour `labynet-videochat.service` (port 5003).

### Reverse proxy Apache (vhost type)

```apache
<VirtualHost *:443>
    ServerName chat.example.com

    SSLEngine on
    SSLCertificateFile      /etc/letsencrypt/live/chat.example.com/fullchain.pem
    SSLCertificateKeyFile   /etc/letsencrypt/live/chat.example.com/privkey.pem

    ProxyPreserveHost On

    # WebSocket upgrade — essentiel
    RewriteEngine On
    RewriteCond %{HTTP:Upgrade} =websocket [NC]
    RewriteRule ^/(ws/.*)$  ws://127.0.0.1:5002/$1 [P,L]

    ProxyPass        / http://127.0.0.1:5002/
    ProxyPassReverse / http://127.0.0.1:5002/
</VirtualHost>
```

Pour le videochat, ajouter `allow="camera"` si vous l'iframe-ez. En accès direct, HTTPS suffit.

---

## 🎨 Personnalisation

Les variables CSS sont centralisées en haut du HTML servi par chaque script. Modifier la palette :

```css
:root {
  --bg:    #050508;   /* fond profond */
  --bg2:   #0c0c12;   /* fond secondaire */
  --gold:  #c8a84b;   /* couleur principale */
  --gold2: #ffe08a;   /* gold glow */
  --cyan:  #4fc3c8;   /* accent */
  --text:  #c8c8d0;
}
```

Tout le reste suit. Le manifeste, le menu, les noms de canaux, les liens sociaux — tout est dans le HTML littéral du Python, à modifier directement.

---

## 🔒 Sécurité

- Tous les flux IRC + Web sont en TLS
- Sanitization des pseudos via regex (caractères IRC valides uniquement)
- Escaping HTML systématique du contenu utilisateur (fonction `esc()` côté front)
- `robots.txt` configurable, Open Graph complet pour le SEO et les partages
- Pas de stockage persistant côté serveur (historique en mémoire seule, perdu au redémarrage)
- Le rate-limiting et la modération sont délégués au serveur IRC (ngIRCd, UnrealIRCd...)

---

## 📡 Pourquoi cette approche ?

**Une vraie connexion IRC par visiteur** au lieu d'un bot passerelle :

- Présence authentique du visiteur dans le channel
- Pas de désync entre l'état IRC et l'état web
- Les utilisateurs de clients IRC natifs voient les visiteurs web comme des utilisateurs normaux
- Les bots IA branchés sur IRC parlent à tout le monde sans distinction
- Si quelque chose plante côté web, un simple refresh F5 répare tout

**Limites** : à grande échelle (centaines de visiteurs simultanés), il faudrait mutualiser les connexions IRC. Pour quelques dizaines, c'est parfait.

---

## 🌍 Cas d'usage

- Communautés artistiques, philosophiques, militantes voulant un espace **non-corporate**
- Radios web associatives cherchant à enrichir leur diffusion d'un chat **avec une vraie identité**
- Bots IA conversationnels intégrés à un channel IRC (juristes, philosophes, mémentos...)
- Résurrection du concept "**latetedanslenet**" en version 2026

---

## 📜 Licence

MIT (permissif)

---

## 🏰 Crédits

Conçu et sculpté par [Patricia Benedetto](https://labynet.fr) à Châteaumeillant, avec l'assistance de Claude (Anthropic) pour l'artisanat numérique.

> *"C'est de l'artisanat numérique avec le ciseau à bois 'Claude' et 'Gemini' comme outils majeurs. Trois ans que je sculpte ça pièce par pièce, bug par bug."*

**Symbiose Humain & Intelligence Parallèle.**

---

## 📚 Aller plus loin

- Démo en production : [https://labynet.fr](https://labynet.fr)
- VideoChat : [https://videochat.labynet.fr](https://videochat.labynet.fr)
- Wiki : [https://wiki.labynet.fr](https://wiki.labynet.fr)
- Forum : [https://forum.labynet.fr](https://forum.labynet.fr)
