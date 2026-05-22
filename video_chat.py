"""
labynet_chat_v3.py — Client IRC Web Labynet
Un nick IRC par visiteur — pas de webgate.
Chaque visiteur apparaît directement dans la liste IRC.
"""
import os, re, ssl, threading, time, json, traceback
from flask import Flask, render_template_string
from flask_sock import Sock
import irc.client
import irc.connection

IRC_SERVER  = "irc.labynet.fr"
IRC_PORT    = 6697         # TLS
IRC_CHANNEL = "#chatvideo"
MAX_HISTORY = 50

# --- Contexte SSL global (créé une seule fois) ---
ssl_ctx = ssl.create_default_context()
# Si certificat auto-signé ou hostname non vérifiable :
# ssl_ctx.check_hostname = False
# ssl_ctx.verify_mode   = ssl.CERT_NONE

def ssl_wrap(sock):
    """Wrapper qui fournit server_hostname pour SNI."""
    return ssl_ctx.wrap_socket(sock, server_hostname=IRC_SERVER)

app  = Flask(__name__)
sock = Sock(app)

# Historique global (partagé entre tous les visiteurs)
historique = []
hist_lock  = threading.Lock()
# Pseudos web actuellement connectés (nick → VisiteurIRC)
web_visiteurs = {}
web_lock      = threading.Lock()

# Ensemble des pseudos web qui diffusent leur cam actuellement
cams_actives  = set()

def ajouter_historique(nick, msg, ts):
    with hist_lock:
        historique.append({"nick": nick, "msg": msg, "ts": ts})
        if len(historique) > MAX_HISTORY:
            historique.pop(0)

# ====================== CLASSE VISITEUR IRC ======================
class VisiteurIRC:
    """Une connexion IRC par visiteur web."""

    def __init__(self, pseudo, callback):
        self.pseudo   = pseudo    # nick IRC courant
        self.callback = callback  # fonction pour envoyer au WS
        self.reactor  = irc.client.Reactor()
        self.conn     = None
        self.connecte = False

    def connect(self):
        try:
            ssl_factory = irc.connection.Factory(wrapper=ssl_wrap)
            self.conn = self.reactor.server().connect(
                IRC_SERVER, IRC_PORT, self.pseudo,
                connect_factory=ssl_factory
            )
        except Exception as e:
            print(f"[IRC] {self.pseudo} : erreur connexion TLS : {e}")
            traceback.print_exc()
            return False

        self.conn.add_global_handler("welcome",      self._on_welcome)
        self.conn.add_global_handler("namreply",     self._on_namreply)
        self.conn.add_global_handler("pubmsg",       self._on_message)
        self.conn.add_global_handler("privmsg",      self._on_privmsg)
        self.conn.add_global_handler("join",         self._on_join)
        self.conn.add_global_handler("part",         self._on_part)
        self.conn.add_global_handler("quit",         self._on_quit)
        self.conn.add_global_handler("nick",         self._on_nick)
        self.conn.add_global_handler("erroneusnickname", self._on_nick_error)
        self.conn.add_global_handler("nicknameinuse",    self._on_nick_inuse)

        # Lancer le reactor dans un thread dédié
        t = threading.Thread(target=self._run, daemon=True)
        t.start()
        self.connecte = True
        return True

    def _run(self):
        try:
            self.reactor.process_forever()
        except Exception as e:
            print(f"[IRC] {self.pseudo} reactor stopped : {e}")

    def _on_welcome(self, c, e):
        c.join(IRC_CHANNEL)
        # Demander la liste des nicks après connexion
        threading.Thread(
            target=lambda: (time.sleep(1), c.names([IRC_CHANNEL])),
            daemon=True
        ).start()
        print(f"[IRC] {self.pseudo} connecté → {IRC_CHANNEL}")

    def _on_namreply(self, c, e):
        """Reçoit la liste des nicks → envoie au WS."""
        nicks = [n.lstrip('@+~&%') for n in e.arguments[2].split()]
        with web_lock:
            web = sorted(web_visiteurs.keys())
        # IRC = nicks présents dans #labynet moins les visiteurs web
        irc_only = [n for n in nicks if n not in web]
        self.callback(json.dumps({
            "type":   "users",
            "irc":    irc_only,
            "web":    web,
            "nb_web": len(web)
        }))

    def _on_message(self, c, e):
        nick = e.source.nick
        msg  = e.arguments[0]
        ts   = time.strftime('%H:%M')
        ajouter_historique(nick, msg, ts)
        self.callback(json.dumps({"type": "msg", "nick": nick, "msg": msg, "ts": ts}))

    def _on_privmsg(self, c, e):
        """Message privé reçu (PRIVMSG vers notre nick)."""
        nick = e.source.nick
        msg  = e.arguments[0]
        ts   = time.strftime('%H:%M')
        self.callback(json.dumps({
            "type": "pm_in", "from": nick, "msg": msg, "ts": ts
        }))

    def _on_join(self, c, e):
        nick = e.source.nick
        if nick == self.pseudo:
            return  # on ignore son propre join
        ts = time.strftime('%H:%M')
        self.callback(json.dumps({"type": "join", "nick": nick, "ts": ts}))
        # Redemander la liste
        threading.Thread(
            target=lambda: (time.sleep(0.5), c.names([IRC_CHANNEL])),
            daemon=True
        ).start()

    def _on_part(self, c, e):
        nick = e.source.nick
        if nick == self.pseudo:
            return
        self.callback(json.dumps({"type": "part", "nick": nick, "ts": time.strftime('%H:%M')}))
        threading.Thread(
            target=lambda: (time.sleep(0.5), c.names([IRC_CHANNEL])),
            daemon=True
        ).start()

    def _on_quit(self, c, e):
        nick = e.source.nick
        self.callback(json.dumps({"type": "part", "nick": nick, "ts": time.strftime('%H:%M')}))
        threading.Thread(
            target=lambda: (time.sleep(0.5), c.names([IRC_CHANNEL])),
            daemon=True
        ).start()

    def _on_nick(self, c, e):
        ancien  = e.source.nick
        nouveau = e.target
        if ancien == self.pseudo:
            self.pseudo = nouveau
        self.callback(json.dumps({
            "type": "nick", "ancien": ancien, "nouveau": nouveau,
            "ts": time.strftime('%H:%M')
        }))

    def _on_nick_inuse(self, c, e):
        """Nick déjà pris → ajouter suffixe."""
        nouveau = self.pseudo + "_"
        print(f"[IRC] Nick {self.pseudo} pris → essai {nouveau}")
        self.pseudo = nouveau
        c.nick(nouveau)

    def _on_nick_error(self, c, e):
        print(f"[IRC] Nick invalide : {e.arguments}")

    def send_msg(self, msg):
        """Envoie un message dans #labynet."""
        if self.conn and self.conn.is_connected():
            try:
                self.conn.privmsg(IRC_CHANNEL, msg)
                # Ajouter à l'historique et diffuser à soi-même
                ts = time.strftime('%H:%M')
                ajouter_historique(self.pseudo, msg, ts)
                self.callback(json.dumps({
                    "type": "msg", "nick": self.pseudo, "msg": msg, "ts": ts
                }))
            except Exception as e:
                print(f"[IRC] send_msg erreur : {e}")

    def send_private_msg(self, target, msg):
        """Envoie un PRIVMSG à un user (pas dans le channel)."""
        if self.conn and self.conn.is_connected():
            try:
                self.conn.privmsg(target, msg)
                ts = time.strftime('%H:%M')
                self.callback(json.dumps({
                    "type": "pm_out", "to": target, "msg": msg, "ts": ts
                }))
            except Exception as e:
                print(f"[IRC] send_pm erreur : {e}")

    def change_nick(self, nouveau):
        """Change le nick IRC."""
        if self.conn and self.conn.is_connected():
            try:
                self.conn.nick(nouveau)
            except Exception:
                pass

    def disconnect(self):
        """Déconnexion propre."""
        try:
            if self.conn and self.conn.is_connected():
                self.conn.quit("Au revoir !")
            self.reactor.disconnect_all()
        except Exception:
            pass
        self.connecte = False

# ====================== TEMPLATE HTML ======================
HTML = """<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Labynet VidéoChat — Vidéochat webcam gratuit · Citadelle cyberpunk</title>

<!-- === SEO === -->
<meta name="description" content="Vidéochat webcam gratuit sans inscription. Fenêtres flottantes draggables, chat IRC, webradio en direct, bots IA. Labynet : citadelle cyberpunk poétique pour rencontres et discussions en vidéo.">
<meta name="keywords" content="vidéochat, chat vidéo, webcam, chat gratuit, sans inscription, rencontres webcam, chat IRC, WebRTC, P2P, fenêtres flottantes, Labynet, cyberpunk, webradio, bots IA">
<meta name="author" content="Patricia Benedetto - Labynet">
<meta name="robots" content="index, follow">
<meta name="language" content="fr">
<link rel="canonical" href="https://videochat.labynet.fr/">

<!-- === Open Graph === -->
<meta property="og:type" content="website">
<meta property="og:url" content="https://videochat.labynet.fr/">
<meta property="og:title" content="Labynet VidéoChat — Vidéochat webcam gratuit">
<meta property="og:description" content="Vidéochat WebRTC P2P, fenêtres flottantes, chat IRC, webradio en direct. Citadelle cyberpunk poétique.">
<meta property="og:image" content="https://labynet.fr/citadelle.jpeg">
<meta property="og:image:type" content="image/jpeg">
<meta property="og:image:width" content="1024">
<meta property="og:image:height" content="541">
<meta property="og:image:alt" content="Labynet - Citadelle cyberpunk poétique">
<meta property="og:locale" content="fr_FR">
<meta property="og:site_name" content="Labynet">

<!-- === Twitter/X Card === -->
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:url" content="https://videochat.labynet.fr/">
<meta name="twitter:title" content="Labynet VidéoChat — Vidéochat webcam gratuit">
<meta name="twitter:description" content="Vidéochat WebRTC P2P, fenêtres flottantes, chat IRC, webradio en direct.">
<meta name="twitter:image" content="https://labynet.fr/citadelle.jpeg">

<!-- === Données structurées === -->
<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "WebSite",
  "name": "Labynet VidéoChat",
  "url": "https://videochat.labynet.fr/",
  "description": "Vidéochat webcam gratuit avec fenêtres flottantes, chat IRC et webradio en direct.",
  "inLanguage": "fr-FR"
}
</script>
<style>
@import url('https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;700&display=swap');
:root {
  --bg:#050508;--bg2:#0c0c12;--bg3:#12121a;--border:#1e1e2a;
  --gold:#c8a84b;--gold2:#ffe08a;--cyan:#4fc3c8;
  --text:#c8c8d0;--dim:#444455;--green:#3a8a4a;--red:#8a3a3a;--purple:#7a4a9a;
}
*{box-sizing:border-box;margin:0;padding:0;}
body{font-family:'JetBrains Mono',monospace;background:var(--bg);color:var(--text);
  height:100vh;display:flex;flex-direction:column;overflow:hidden;font-size:11px;line-height:1.4;}
#header{background:var(--bg2);border-bottom:1px solid var(--border);padding:5px 10px;
  display:flex;align-items:center;justify-content:space-between;flex-shrink:0;}
.h-titre{color:var(--gold);font-weight:700;font-size:12px;letter-spacing:.08em;}
.h-meta{font-size:10px;color:var(--dim);display:flex;align-items:center;gap:10px;}
#dot{width:6px;height:6px;border-radius:50%;background:var(--dim);display:inline-block;
  margin-right:4px;transition:background .3s;}
#dot.ok{background:#3c3;box-shadow:0 0 4px #3c3;}
#dot.err{background:#c33;}
#corps{flex:1;display:flex;overflow:hidden;}
#corps-main{flex:1;display:flex;flex-direction:column;overflow:hidden;}

/* === BARRE VIDEO === */
#video-bar{display:flex;align-items:center;gap:8px;padding:5px 10px;
  background:var(--bg2);border-bottom:1px solid var(--gold);flex-shrink:0;}
#video-bar .vb-title{color:var(--gold);font-weight:700;font-size:10px;letter-spacing:.08em;flex:1;}
.vb-btn{background:none;border:1px solid var(--gold);color:var(--gold);
  font-family:inherit;font-size:10px;padding:2px 8px;cursor:pointer;border-radius:2px;
  transition:all .15s;}
.vb-btn:hover{background:var(--gold);color:var(--bg);box-shadow:0 0 6px rgba(200,168,75,.4);}
.vb-btn.live{border-color:#c33;color:#c33;animation:vb-live 1.5s ease-in-out infinite;}
.vb-btn.live:hover{background:#c33;color:var(--bg);}
@keyframes vb-live{0%,100%{box-shadow:none}50%{box-shadow:0 0 8px rgba(204,51,51,.6);}}

/* === FENETRES VIDEO FLOTTANTES === */
.vwin{position:fixed;width:240px;background:var(--bg2);
  border:1px solid var(--gold);box-shadow:0 0 16px rgba(200,168,75,0.25);
  display:flex;flex-direction:column;z-index:900;
  animation:vw-pop .15s ease;}
@keyframes vw-pop{from{transform:scale(.95);opacity:0}to{transform:scale(1);opacity:1}}
.vwin.me{border-color:var(--gold2);box-shadow:0 0 16px rgba(255,224,138,0.35);}
.vw-head{background:var(--bg3);border-bottom:1px solid var(--gold);
  padding:4px 8px;display:flex;justify-content:space-between;align-items:center;
  cursor:move;user-select:none;}
.vw-title{color:var(--gold);font-weight:700;font-size:10px;letter-spacing:.05em;}
.vwin.me .vw-title{color:var(--gold2);}
.vw-close{color:#8a3a3a;cursor:pointer;padding:0 6px;font-weight:700;font-size:14px;line-height:1;}
.vw-close:hover{color:#e05555;text-shadow:0 0 4px #e05555;}
.vw-body{background:#000;cursor:pointer;position:relative;
  width:100%;aspect-ratio:4/3;overflow:hidden;}
.vwin.me .vw-body{cursor:default;}
.vw-body video{width:100%;height:100%;object-fit:cover;display:block;background:#000;}
.vw-body:hover::after{content:'💬 PM';position:absolute;top:8px;right:8px;
  background:rgba(0,0,0,.7);color:var(--gold);padding:3px 8px;font-size:10px;
  border:1px solid var(--gold);border-radius:2px;pointer-events:none;
  animation:fi .15s ease;}
.vwin.me .vw-body:hover::after{display:none;}
#messages{flex:1;overflow-y:auto;padding:8px 10px;scroll-behavior:smooth;}
#messages::-webkit-scrollbar{width:3px;}
#messages::-webkit-scrollbar-thumb{background:var(--border);border-radius:2px;}
.ligne{padding:1px 0;word-wrap:break-word;animation:fi .12s ease;}
@keyframes fi{from{opacity:0}to{opacity:1}}
.ts{color:var(--dim);user-select:none;}
.nick{font-weight:700;}
.nw{color:var(--gold)}.ni{color:var(--cyan)}.nb{color:var(--purple)}.nme{color:var(--gold2)}
.mj{color:var(--green);font-style:italic}
.mp{color:var(--red);font-style:italic}
.mn{color:#a83;font-style:italic}
.ms{color:#57a;font-style:italic}
.npm{color:#ff79c6;font-style:italic;font-weight:700}
.mpm{color:#ff79c6;}
#sidebar{width:120px;border-left:1px solid var(--border);background:var(--bg2);
  display:flex;flex-direction:column;flex-shrink:0;overflow:hidden;}
.sb-t{padding:4px 8px;font-size:9px;color:var(--dim);border-bottom:1px solid var(--border);
  text-transform:uppercase;letter-spacing:.05em;}
#user-list{flex:1;overflow-y:auto;padding:3px 0;}
#user-list::-webkit-scrollbar{width:2px;}
.ui{padding:1px 8px;font-size:10px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;cursor:pointer;}
.ui:hover{background:var(--bg3);}
.ui.ume{cursor:default;}
.ui.ume:hover{background:transparent;}
.uw{color:var(--gold)}.uir{color:var(--cyan)}.ume{color:var(--gold2);font-weight:700}
.usep{padding:3px 8px 1px;font-size:9px;color:var(--dim);border-top:1px solid var(--border);
  margin-top:2px;text-transform:uppercase;letter-spacing:.06em;}
.sb-n{padding:4px 8px;font-size:9px;color:var(--dim);border-top:1px solid var(--border);}
#input-zone{border-top:2px solid var(--gold);background:var(--bg2);
  padding:6px 8px;display:flex;gap:6px;align-items:center;flex-shrink:0;}
#pbadge{color:var(--gold);font-weight:700;font-size:11px;white-space:nowrap;}
#pbadge::before{content:'<'}#pbadge::after{content:'>'}
#mi{flex:1;background:var(--bg3);border:1px solid var(--border);border-radius:2px;
  color:var(--text);font-family:inherit;font-size:11px;outline:none;padding:4px 8px;
  caret-color:var(--gold);transition:border-color .2s,box-shadow .2s;}
#mi:focus{border-color:var(--gold);box-shadow:0 0 6px rgba(200,168,75,0.2);}
#mi::placeholder{color:var(--dim);}
#sb{background:none;border:1px solid var(--gold);color:var(--gold);font-family:inherit;
  font-size:10px;padding:4px 8px;cursor:pointer;border-radius:2px;transition:all .2s;}
#sb:hover{background:var(--gold);color:var(--bg);}

/* === POPUPS PM === */
.pm-win{position:fixed;width:280px;height:340px;background:var(--bg2);
  border:1px solid var(--gold);box-shadow:0 0 16px rgba(200,168,75,0.25);
  display:flex;flex-direction:column;z-index:1000;font-size:10px;
  animation:pm-pop .15s ease;}
@keyframes pm-pop{from{transform:scale(.95);opacity:0}to{transform:scale(1);opacity:1}}
.pm-head{background:var(--bg3);border-bottom:1px solid var(--gold);
  padding:5px 8px;display:flex;justify-content:space-between;align-items:center;
  cursor:move;user-select:none;}
.pm-title{color:var(--gold);font-weight:700;font-size:11px;letter-spacing:.05em;}
.pm-close{color:#8a3a3a;cursor:pointer;padding:0 6px;font-weight:700;font-size:14px;line-height:1;}
.pm-close:hover{color:#e05555;text-shadow:0 0 4px #e05555;}
.pm-body{flex:1;overflow-y:auto;padding:5px 7px;line-height:1.4;}
.pm-body::-webkit-scrollbar{width:2px;}
.pm-body::-webkit-scrollbar-thumb{background:var(--border);}
.pm-line{padding:1px 0;word-wrap:break-word;animation:fi .12s ease;}
.pm-mine{color:var(--gold2);font-weight:700;}
.pm-theirs{color:var(--cyan);font-weight:700;}
.pm-input-zone{border-top:1px solid var(--gold);padding:5px;}
.pm-input-zone input{width:100%;background:var(--bg3);border:1px solid var(--border);
  color:var(--text);font-family:inherit;font-size:10px;padding:4px 6px;
  outline:none;border-radius:2px;}
.pm-input-zone input:focus{border-color:var(--gold);box-shadow:0 0 4px rgba(200,168,75,0.3);}
.pm-blink{animation:pm-blink .4s ease 3;}
@keyframes pm-blink{
  0%,100%{box-shadow:0 0 16px rgba(200,168,75,0.25);border-color:var(--gold);}
  50%{box-shadow:0 0 24px rgba(255,121,198,0.8);border-color:#ff79c6;}
}

/* === BANDEAU RADIO + MANIFESTE === */
.lbn-bandeau{width:100%;max-height:110px;object-fit:cover;flex-shrink:0;display:block;}
.lbn-manifeste{background:var(--gold);color:var(--bg);padding:4px 10px;
  font-family:'Courier New',Courier,monospace;font-size:12px;font-weight:bold;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;text-align:center;
  flex-shrink:0;letter-spacing:.02em;}
.lbn-bar{display:flex;align-items:center;gap:8px;padding:5px 8px;
  background:var(--bg2);border-bottom:1px solid var(--border);flex-shrink:0;
  font-family:'Courier New',Courier,monospace;}
.lbn-nav{position:relative;flex-shrink:0;}
.lbn-nav-toggle{background:var(--bg);color:var(--gold);border:1px solid var(--gold);
  padding:5px 10px;font-family:inherit;font-size:11px;font-weight:bold;
  text-transform:uppercase;letter-spacing:.08em;cursor:pointer;
  display:flex;align-items:center;gap:6px;transition:all .2s;white-space:nowrap;}
.lbn-nav-toggle:hover,.lbn-nav.open .lbn-nav-toggle{background:var(--gold);color:var(--bg);
  box-shadow:0 0 10px var(--gold2);}
.lbn-nav-toggle .arrow{font-size:8px;transition:transform .2s;}
.lbn-nav.open .lbn-nav-toggle .arrow{transform:rotate(180deg);}
.lbn-nav-dropdown{display:none;position:absolute;top:calc(100% + 4px);left:0;
  background:var(--bg2);border:1px solid var(--gold);
  box-shadow:0 0 16px rgba(200,168,75,.15);z-index:200;min-width:140px;
  flex-direction:column;}
.lbn-nav.open .lbn-nav-dropdown{display:flex;}
.lbn-nav-dropdown a{background:transparent;color:var(--gold);padding:7px 14px;
  font-family:inherit;font-size:11px;font-weight:bold;text-transform:uppercase;
  letter-spacing:.08em;text-decoration:none;border-bottom:1px solid var(--border);
  transition:all .15s;white-space:nowrap;}
.lbn-nav-dropdown a:last-child{border-bottom:none;}
.lbn-nav-dropdown a:hover{background:var(--gold);color:var(--bg);}
.lbn-player{background:var(--bg);border:1px solid var(--border);padding:5px 10px;
  display:flex;flex-direction:column;gap:4px;width:220px;flex-shrink:0;
  position:relative;overflow:hidden;}
.lbn-player::before{content:'';position:absolute;top:0;left:0;right:0;height:1px;
  background:linear-gradient(90deg,transparent,var(--gold),transparent);opacity:.7;}
.lbn-ph{display:flex;align-items:center;justify-content:space-between;}
.lbn-plabel{font-size:9px;letter-spacing:.15em;text-transform:uppercase;color:var(--gold);font-weight:bold;}
.lbn-live{display:flex;align-items:center;gap:4px;font-size:8px;letter-spacing:.1em;color:var(--dim);}
.lbn-livedot{width:5px;height:5px;border-radius:50%;background:var(--dim);transition:background .3s;}
.lbn-player.playing .lbn-livedot{background:#e03030;box-shadow:0 0 5px #e03030;
  animation:lbn-blink 1s infinite;}
.lbn-player.playing .lbn-live{color:#e03030;}
@keyframes lbn-blink{0%,100%{opacity:1}50%{opacity:.3}}
.lbn-pctrl{display:flex;align-items:center;gap:8px;}
.lbn-pbtn{width:28px;height:28px;border:1px solid var(--gold);background:transparent;
  color:var(--gold);cursor:pointer;display:flex;align-items:center;justify-content:center;
  flex-shrink:0;font-size:10px;font-family:inherit;transition:all .15s;padding:0;}
.lbn-pbtn:hover{background:var(--gold);color:var(--bg);box-shadow:0 0 10px var(--gold2);}
.lbn-wave{flex:1;height:28px;display:flex;align-items:center;gap:1px;overflow:hidden;}
.lbn-wb{flex:1;background:#7a6028;border-radius:1px;height:3px;}
.lbn-player.playing .lbn-wb{background:var(--gold);
  animation:lbn-wave .7s ease-in-out infinite alternate;}
@keyframes lbn-wave{from{height:3px;}to{height:var(--wh-px,18px);}}
.lbn-vol{display:flex;align-items:center;gap:4px;flex-shrink:0;}
.lbn-vlabel{font-size:8px;color:var(--dim);letter-spacing:.08em;}
.lbn-vslider{width:48px;height:3px;-webkit-appearance:none;appearance:none;
  background:linear-gradient(to right,var(--gold) 80%,var(--border) 80%);
  outline:none;cursor:pointer;border-radius:2px;}
.lbn-vslider::-webkit-slider-thumb{-webkit-appearance:none;width:10px;height:10px;
  background:var(--gold);border-radius:50%;cursor:pointer;
  box-shadow:0 0 4px rgba(200,168,75,.5);}
.lbn-vslider::-moz-range-thumb{width:10px;height:10px;background:var(--gold);
  border-radius:50%;border:none;cursor:pointer;box-shadow:0 0 4px rgba(200,168,75,.5);}
.lbn-vval{font-size:8px;color:var(--dim);min-width:22px;text-align:right;}
.lbn-ttl{font-size:10px;color:var(--dim);letter-spacing:.08em;white-space:nowrap;
  overflow:hidden;min-height:12px;padding:1px 0;}
.lbn-ttl.has-title{font-size:11px;color:var(--gold2);
  text-shadow:0 0 8px rgba(255,224,138,.5);font-weight:bold;}
.lbn-ttl.has-title .lbn-ti{display:inline-block;
  animation:lbn-marquee 12s linear infinite;will-change:transform;}
@keyframes lbn-marquee{0%{transform:translateX(100%);}100%{transform:translateX(-100%);}}
.lbn-social{display:flex;gap:6px;margin-left:auto;flex-shrink:0;}
.lbn-btnsoc{background:var(--bg);color:var(--cyan);border:1px solid var(--cyan);
  padding:5px 10px;font-family:inherit;font-size:11px;font-weight:bold;
  text-transform:uppercase;letter-spacing:.05em;text-decoration:none;
  transition:all .2s;white-space:nowrap;}
.lbn-btnsoc:hover{background:var(--cyan);color:var(--bg);box-shadow:0 0 10px var(--cyan);}
</style>
</head>
<body>

<img src="https://labynet.fr/citadelle.jpeg" alt="Radio Labynet" class="lbn-bandeau">

<div class="lbn-manifeste">
  <strong>LABYNET :</strong> Symbiose Humain &amp; Intelligence Parallèle · Flash (H:00) · Philo (H:30) · Souveraineté &amp; Stochanalyse. Citadelle cyberpunk poétique
</div>

<div class="lbn-bar">
  <div class="lbn-nav" id="lbnNavMenu">
    <button class="lbn-nav-toggle" onclick="lbnToggleNav()">
      ◈ Menu <span class="arrow">▼</span>
    </button>
    <div class="lbn-nav-dropdown">
      <a href="https://labynet.fr/"                  target="_top">Accueil</a>
      <a href="https://labynet.fr/infra.svg"          target="_blank">Infra</a>
      <a href="https://labynet.fr/labynet.html"       target="_blank">Infos</a>
      <a href="https://labynet.fr/stochanalyse.html"  target="_blank">Stochanalyse</a>
      <a href="https://wiki.labynet.fr"               target="_blank">Wiki</a>
      <a href="https://forum.labynet.fr/index.php"    target="_blank">Forums</a>
      <a href="https://danslesalgorithmes.net/"       target="_blank">Ext</a>
      <a href="https://labynet.fr/veille.html"        target="_blank">Veille</a>
    </div>
  </div>

  <div class="lbn-player" id="lbn-card">
    <div class="lbn-ph">
      <span class="lbn-plabel">◈ Direct</span>
      <div class="lbn-live"><div class="lbn-livedot"></div><span>LIVE</span></div>
    </div>
    <div class="lbn-pctrl">
      <button class="lbn-pbtn" id="lbn-btn" onclick="lbnTogglePlay()">▶</button>
      <div class="lbn-wave" id="lbn-wave"></div>
      <div class="lbn-vol">
        <span class="lbn-vlabel">VOL</span>
        <input type="range" class="lbn-vslider" id="lbn-vs" min="0" max="100" value="80" step="1"
          oninput="lbnSetVol(this.value)">
        <span class="lbn-vval" id="lbn-vv">80%</span>
      </div>
    </div>
    <div class="lbn-ttl" id="lbn-ttl">◌ —</div>
    <audio id="lbn-audio" src="https://labynet.fr:8443/stream" preload="none" playsinline webkit-playsinline></audio>
  </div>

  <div class="lbn-social">
    <a class="lbn-btnsoc" href="https://www.facebook.com/sharer/sharer.php?u=https://labynet.fr" target="_blank">FB</a>
    <a class="lbn-btnsoc" href="https://twitter.com/intent/tweet?text=Radio%20Labynet&url=https://labynet.fr" target="_blank">X</a>
  </div>
</div>

<div id="header">
  <div class="h-titre"><span id="dot"></span>📹 #chatvideo · labynet.fr</div>
  <div class="h-meta">
    <span id="st">connexion IRC...</span>
    <span id="nbu"></span>
  </div>
</div>
<div id="corps">
  <div id="corps-main">
    <div id="video-bar">
      <span class="vb-title">📹 VIDÉO</span>
      <span id="cam-count" style="font-size:10px;color:var(--dim);"></span>
      <button class="vb-btn" id="cam-btn" onclick="toggleCam()">▶ Activer ma cam</button>
    </div>
    <div id="messages"></div>
  </div>
  <div id="sidebar">
    <div class="sb-t">connectés</div>
    <div id="user-list"></div>
    <div class="sb-n" id="sbn"></div>
  </div>
</div>
<div id="input-zone">
  <span id="pbadge" title="/nick pseudo pour changer">visiteur</span>
  <input id="mi" type="text" placeholder="message... (clic sur un user pour MP · /nick · /msg)"
         autocomplete="off" maxlength="400">
  <button id="sb" onclick="envoyer()">↩</button>
</div>
<script>
const pseudo0 = 'visiteur-' + Math.floor(Math.random() * 9000 + 1000);
let moi = pseudo0;
document.getElementById('pbadge').textContent = moi;

const msgs = document.getElementById('messages');
const inp  = document.getElementById('mi');
const dot  = document.getElementById('dot');
const st   = document.getElementById('st');
const ul   = document.getElementById('user-list');
let ws, rt;

function ts(t) { return '<span class="ts">[' + (t || hm()) + ']</span> '; }
function hm()  { return new Date().toTimeString().slice(0,5); }

function add(h) {
  const d = document.createElement('div');
  d.className = 'ligne';
  d.innerHTML = h;
  msgs.appendChild(d);
  if (msgs.children.length > 300) msgs.removeChild(msgs.firstChild);
  msgs.scrollTop = msgs.scrollHeight;
}

function nickHtml(nick) {
  if (nick === moi)  return '<span class="nick nme">&lt;' + esc(nick) + '&gt;</span> ';
  const bots = ['musicBot','lily','thomas','ollama','geminiAI','legifrance','forth','rosalie'];
  const cls  = bots.includes(nick) ? 'nb' : nick.startsWith('visiteur-') ? 'nw' : 'ni';
  return '<span class="nick ' + cls + '">&lt;' + esc(nick) + '&gt;</span> ';
}

function esc(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

let allNicks = [];

function majUsers(d) {
  const total = (d.irc ? d.irc.length : 0) + (d.web ? d.web.length : 0);
  document.getElementById('nbu').textContent = total + ' connecté' + (total > 1 ? 's' : '');
  document.getElementById('sbn').textContent = total + ' en ligne';
  let h = '';
  if (d.irc && d.irc.length) {
    h += '<div class="usep">IRC (' + d.irc.length + ')</div>';
    d.irc.forEach(n => { h += '<div class="ui uir" data-nick="' + esc(n) + '">' + esc(n) + '</div>'; });
  }
  if (d.web && d.web.length) {
    h += '<div class="usep">Web (' + d.web.length + ')</div>';
    d.web.forEach(n => {
      const cls = n === moi ? 'ume' : 'uw';
      h += '<div class="ui ' + cls + '" data-nick="' + esc(n) + '">' + esc(n) + '</div>';
    });
  }
  ul.innerHTML = h;
  allNicks = (d.irc || []).concat(d.web || []);
}

// Clic sur un user → ouvre popup PM + notifie le destinataire
ul.addEventListener('click', e => {
  const div = e.target.closest('.ui');
  if (!div) return;
  const nick = div.dataset.nick;
  if (!nick || nick === moi) return;
  openPM(nick);
  // Signaler au destinataire qu'on veut lui parler (si visiteur web)
  if (ws && ws.readyState === 1) {
    ws.send(JSON.stringify({type: 'pm_open', target: nick}));
  }
});

function connecter() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  ws = new WebSocket(proto + '//' + location.host + '/ws/' + encodeURIComponent(moi));

  ws.onopen = () => {
    dot.className = 'ok';
    st.textContent = moi + ' · #labynet';
    clearTimeout(rt);
  };

  ws.onmessage = (e) => {
    const d = JSON.parse(e.data);
    if (d.type === 'history') {
      d.messages.forEach(m => {
        add(ts(m.ts) + nickHtml(m.nick) + esc(m.msg));
      });
      add(ts(hm()) + '<span class="ms">── Bienvenue sur #labynet · /nick pour changer de pseudo ──</span>');
    } else if (d.type === 'msg') {
      add(ts(d.ts) + nickHtml(d.nick) + esc(d.msg));
    } else if (d.type === 'pm_in') {
      addPMLine(d.from, false, d.msg, d.ts);
    } else if (d.type === 'pm_out') {
      addPMLine(d.to, true, d.msg, d.ts);
    } else if (d.type === 'pm_notify') {
      // Quelqu'un veut nous parler → ouvrir popup vide qui clignote
      const win = openPM(d.from);
      win.el.classList.remove('pm-blink');
      void win.el.offsetWidth;
      win.el.classList.add('pm-blink');
    } else if (d.type === 'cams_init') {
      handleCamsInit(d.cams || []);
    } else if (d.type === 'cam_on') {
      handleCamOn(d.from);
    } else if (d.type === 'cam_off') {
      handleCamOff(d.from);
    } else if (d.type === 'rtc_offer') {
      handleOffer(d.from, d.sdp);
    } else if (d.type === 'rtc_answer') {
      handleAnswer(d.from, d.sdp);
    } else if (d.type === 'rtc_ice') {
      handleIce(d.from, d.candidate);
    } else if (d.type === 'join') {
      add(ts(d.ts) + '<span class="mj">→ ' + esc(d.nick) + ' a rejoint #labynet</span>');
    } else if (d.type === 'part') {
      add(ts(d.ts) + '<span class="mp">← ' + esc(d.nick) + ' a quitté #labynet</span>');
    } else if (d.type === 'nick') {
      if (d.ancien === moi) {
        moi = d.nouveau;
        document.getElementById('pbadge').textContent = moi;
        st.textContent = moi + ' · #labynet';
      }
      add(ts(d.ts) + '<span class="mn">✎ ' + esc(d.ancien) + ' → ' + esc(d.nouveau) + '</span>');
    } else if (d.type === 'users') {
      majUsers(d);
    } else if (d.type === 'system') {
      add(ts(hm()) + '<span class="ms">' + esc(d.msg) + '</span>');
    } else if (d.type === 'nick_confirme') {
      moi = d.nouveau;
      document.getElementById('pbadge').textContent = moi;
      st.textContent = moi + ' · #labynet';
    }
  };

  ws.onclose = () => {
    dot.className = 'err';
    st.textContent = 'déconnecté';
    add(ts(hm()) + '<span class="ms">⚠ Connexion perdue — reconnexion dans 5s...</span>');
    rt = setTimeout(connecter, 5000);
  };
}

function envoyer() {
  const v = inp.value.trim();
  if (!v || !ws || ws.readyState !== 1) return;
  inp.value = '';
  if (v.startsWith('/nick ')) {
    const n = v.slice(6).trim().replace(/[^a-zA-Z0-9_-]/g, '').slice(0, 20);
    if (n) ws.send(JSON.stringify({type: 'nick', pseudo: n}));
  } else if (v.startsWith('/msg ')) {
    const rest = v.slice(5).trimStart();
    const sp   = rest.indexOf(' ');
    if (sp > 0) {
      const target = rest.slice(0, sp).trim();
      const text   = rest.slice(sp + 1).trim();
      if (target && text) {
        ws.send(JSON.stringify({type: 'pm', target: target, msg: text}));
      } else {
        add(ts(hm()) + '<span class="ms">Usage : /msg &lt;pseudo&gt; &lt;message&gt;</span>');
      }
    } else {
      add(ts(hm()) + '<span class="ms">Usage : /msg &lt;pseudo&gt; &lt;message&gt;</span>');
    }
  } else if (v.startsWith('/')) {
    add(ts(hm()) + '<span class="ms">Commande inconnue. Disponibles : /nick, /msg</span>');
  } else {
    ws.send(JSON.stringify({type: 'msg', msg: v}));
  }
}

// --- TAB COMPLETION ---
let tabState = null; // { wordStart, atSign, matches, idx }

inp.addEventListener('keydown', e => {
  if (e.key === 'Tab') {
    e.preventDefault();
    const val = inp.value;
    const pos = inp.selectionStart;

    if (!tabState) {
      // Nouveau cycle : trouver le mot courant avant le curseur
      const before = val.slice(0, pos);
      const m = before.match(/(@?)(\S*)$/);
      if (!m) return;
      const atSign  = m[1] === '@';
      const word    = m[2];
      const wordStart = pos - m[0].length;
      const prefix  = word.toLowerCase();
      const matches = allNicks.filter(n => n.toLowerCase().startsWith(prefix) && n !== moi);
      // Ajouter soi-même en dernier si ça matche
      if (moi.toLowerCase().startsWith(prefix)) matches.push(moi);
      if (!matches.length) return;
      tabState = { wordStart, atSign, matches, idx: 0, endPos: pos };
    } else {
      // Cycle suivant
      tabState.idx = (tabState.idx + 1) % tabState.matches.length;
    }

    const { wordStart, atSign, matches, idx } = tabState;
    const completed = matches[idx];
    // En début de message : "nick: ", sinon "nick "
    const suffix  = wordStart === 0 ? ': ' : ' ';
    const insert  = (atSign ? '@' : '') + completed + suffix;
    // Remplacer depuis wordStart jusqu'à l'ancienne fin de complétion
    const endPos  = tabState.endPos;
    inp.value = val.slice(0, wordStart) + insert + val.slice(endPos);
    tabState.endPos = wordStart + insert.length;
    inp.setSelectionRange(tabState.endPos, tabState.endPos);
    return;
  }

  // Toute autre touche réinitialise le cycle Tab
  tabState = null;
  if (e.key === 'Enter') envoyer();
});
// === SYSTÈME DE POPUPS PM ===
const pmWindows = {};   // { nick: { el, body, input } }
let pmZ = 1000;

function openPM(nick) {
  if (pmWindows[nick]) {
    pmWindows[nick].el.style.zIndex = ++pmZ;
    pmWindows[nick].input.focus();
    return pmWindows[nick];
  }

  const el = document.createElement('div');
  el.className = 'pm-win';
  // Position en cascade depuis le coin haut-droit
  const count = Object.keys(pmWindows).length;
  el.style.right = (20 + count * 24) + 'px';
  el.style.top   = (70 + count * 24) + 'px';
  el.style.zIndex = ++pmZ;
  el.innerHTML =
    '<div class="pm-head">' +
      '<span class="pm-title">◈ ' + esc(nick) + '</span>' +
      '<span class="pm-close" title="Fermer">×</span>' +
    '</div>' +
    '<div class="pm-body"></div>' +
    '<div class="pm-input-zone">' +
      '<input type="text" placeholder="@ ' + esc(nick) + '..." maxlength="400">' +
    '</div>';

  document.body.appendChild(el);

  const head  = el.querySelector('.pm-head');
  const close = el.querySelector('.pm-close');
  const body  = el.querySelector('.pm-body');
  const input = el.querySelector('.pm-input-zone input');

  // Drag depuis la barre titre
  makeDraggable(el, head);

  // Fermeture
  close.onclick = () => { el.remove(); delete pmWindows[nick]; };

  // Bring to front sur n'importe quel clic dans la fenêtre
  el.addEventListener('mousedown', () => { el.style.zIndex = ++pmZ; });

  // Envoi sur Entrée
  input.addEventListener('keydown', e => {
    if (e.key === 'Enter') {
      e.preventDefault();
      const v = input.value.trim().slice(0, 400);
      if (!v || !ws || ws.readyState !== 1) return;
      input.value = '';
      ws.send(JSON.stringify({type: 'pm', target: nick, msg: v}));
    }
  });

  pmWindows[nick] = { el, body, input };
  input.focus();
  return pmWindows[nick];
}

function addPMLine(nick, isMine, msg, t) {
  const win = openPM(nick);
  const line = document.createElement('div');
  line.className = 'pm-line';
  const who = isMine ? moi : nick;
  const cls = isMine ? 'pm-mine' : 'pm-theirs';
  line.innerHTML = '<span class="ts">[' + (t || hm()) + ']</span> ' +
    '<span class="' + cls + '">&lt;' + esc(who) + '&gt;</span> ' + esc(msg);
  win.body.appendChild(line);
  win.body.scrollTop = win.body.scrollHeight;
  // Clignotement de notification
  win.el.classList.remove('pm-blink');
  void win.el.offsetWidth; // force reflow
  win.el.classList.add('pm-blink');
}

function makeDraggable(el, handle) {
  let dragging = false, sx, sy, sl, st;

  handle.addEventListener('mousedown', e => {
    if (e.target.classList.contains('pm-close')) return;
    dragging = true;
    const r = el.getBoundingClientRect();
    sx = e.clientX; sy = e.clientY;
    sl = r.left;    st = r.top;
    el.style.right = 'auto';
    el.style.left  = sl + 'px';
    el.style.top   = st + 'px';
    e.preventDefault();
  });

  document.addEventListener('mousemove', e => {
    if (!dragging) return;
    const nl = sl + (e.clientX - sx);
    const nt = st + (e.clientY - sy);
    const maxL = window.innerWidth  - el.offsetWidth;
    const maxT = window.innerHeight - el.offsetHeight;
    el.style.left = Math.max(0, Math.min(nl, maxL)) + 'px';
    el.style.top  = Math.max(0, Math.min(nt, maxT)) + 'px';
  });

  document.addEventListener('mouseup', () => { dragging = false; });
}

// =====================================================
// === SYSTÈME VIDÉO P2P (WebRTC mesh, vidéo seule)  ===
// === Fenêtres flottantes draggables (latetedanslenet)===
// =====================================================
const RTC_CONFIG = {
  iceServers: [{ urls: 'stun:stun.l.google.com:19302' }]
};

let myStream = null;
let camActive = false;
const peers = {};          // { remoteNick: { pc, video, win } }
const camBtn = document.getElementById('cam-btn');
const camCount = document.getElementById('cam-count');
let vwZ = 800;             // z-index pour les fenêtres vidéo (sous les PMs à 1000+)
let vwCount = 0;           // pour position en cascade

function updateCamCount() {
  const n = document.querySelectorAll('.vwin').length;
  if (n === 0) {
    camCount.textContent = '— aucune cam active';
  } else {
    camCount.textContent = '— ' + n + ' cam' + (n > 1 ? 's' : '') + ' active' + (n > 1 ? 's' : '');
  }
}

function makeVideoWindow(nick, isMe) {
  const el = document.createElement('div');
  el.className = 'vwin' + (isMe ? ' me' : '');
  el.dataset.nick = nick;

  // Position en cascade depuis le coin haut-gauche, en dessous de la barre vidéo
  // Décalage progressif pour ne pas empiler exactement
  const baseTop  = 200;
  const baseLeft = 20;
  const idx = vwCount++;
  el.style.left = (baseLeft + (idx % 5) * 30) + 'px';
  el.style.top  = (baseTop  + (idx % 5) * 24) + 'px';
  el.style.zIndex = ++vwZ;

  el.innerHTML =
    '<div class="vw-head">' +
      '<span class="vw-title">◈ ' + esc(nick) + (isMe ? ' (moi)' : '') + '</span>' +
      '<span class="vw-close" title="Fermer">×</span>' +
    '</div>' +
    '<div class="vw-body"></div>';

  document.body.appendChild(el);

  const head  = el.querySelector('.vw-head');
  const body  = el.querySelector('.vw-body');
  const close = el.querySelector('.vw-close');
  const video = document.createElement('video');
  video.setAttribute('autoplay', '');
  video.setAttribute('playsinline', '');
  video.setAttribute('webkit-playsinline', '');
  video.muted = true;
  video.autoplay = true;
  video.playsInline = true;
  body.appendChild(video);

  // Drag depuis la barre de titre
  makeDraggable(el, head);

  // Z-index au premier plan sur mousedown
  el.addEventListener('mousedown', () => { el.style.zIndex = ++vwZ; });

  // Fermeture : seulement pour les cams des autres (pour la nôtre, faut passer par Stop cam)
  if (isMe) {
    close.style.display = 'none';
  } else {
    close.onclick = (e) => {
      e.stopPropagation();
      // Fermer = couper la connexion P2P avec cette personne
      cleanupPeer(nick);
    };
    // Clic sur la vidéo = ouvrir popup PM
    body.addEventListener('click', (e) => {
      // Pas si on cliquait pour drag
      if (e.target.closest('.vw-head')) return;
      openPM(nick);
      if (ws && ws.readyState === 1) {
        ws.send(JSON.stringify({type: 'pm_open', target: nick}));
      }
    });
  }

  updateCamCount();
  return { el, video };
}

function removeVideoWindow(nick) {
  const el = document.querySelector('.vwin[data-nick="' + CSS.escape(nick) + '"]');
  if (el) el.remove();
  updateCamCount();
}

async function toggleCam() {
  if (!camActive) {
    try {
      myStream = await navigator.mediaDevices.getUserMedia({
        video: { width: { ideal: 320 }, height: { ideal: 240 } },
        audio: false
      });
    } catch (err) {
      add(ts(hm()) + '<span class="ms">⚠ Accès cam refusé : ' + esc(err.message) + '</span>');
      return;
    }
    camActive = true;
    camBtn.textContent = '■ Stop cam';
    camBtn.classList.add('live');

    // Afficher ma propre fenêtre vidéo
    const { video } = makeVideoWindow(moi, true);
    video.srcObject = myStream;
    video.play().catch(err => {
      console.warn('[WebRTC] autoplay bloqué pour ma cam :', err.message);
    });

    // Annoncer aux autres
    if (ws && ws.readyState === 1) {
      ws.send(JSON.stringify({type: 'cam_on'}));
    }
    // Re-créer les connexions pour inclure notre stream
    Object.keys(peers).forEach(nick => {
      cleanupPeer(nick);
      callPeer(nick);
    });
  } else {
    camActive = false;
    camBtn.textContent = '▶ Activer ma cam';
    camBtn.classList.remove('live');
    if (myStream) {
      myStream.getTracks().forEach(t => t.stop());
      myStream = null;
    }
    removeVideoWindow(moi);
    if (ws && ws.readyState === 1) {
      ws.send(JSON.stringify({type: 'cam_off'}));
    }
    Object.keys(peers).forEach(cleanupPeer);
  }
}

function cleanupPeer(nick) {
  const p = peers[nick];
  if (!p) return;
  try { p.pc.close(); } catch (e) {}
  removeVideoWindow(nick);
  delete peers[nick];
}

function createPeer(nick) {
  const pc = new RTCPeerConnection(RTC_CONFIG);
  peers[nick] = { pc };

  if (myStream) {
    myStream.getTracks().forEach(t => pc.addTrack(t, myStream));
  }

  pc.onicecandidate = e => {
    if (e.candidate && ws && ws.readyState === 1) {
      ws.send(JSON.stringify({
        type: 'rtc_ice', to: nick, candidate: e.candidate
      }));
    }
  };

  pc.ontrack = e => {
    console.log('[WebRTC] ontrack de', nick, '— streams:', e.streams.length, '— track:', e.track.kind);
    if (!peers[nick]) return;
    let stream;
    if (e.streams && e.streams[0]) {
      stream = e.streams[0];
    } else {
      stream = new MediaStream([e.track]);
    }
    if (!peers[nick].video) {
      const { video } = makeVideoWindow(nick, false);
      peers[nick].video = video;
    }
    const v = peers[nick].video;
    if (v.srcObject !== stream) {
      v.srcObject = stream;
    }
    // Tentative de lecture, avec retry après que la metadata soit chargée
    const tryPlay = () => v.play().catch(err => {
      console.warn('[WebRTC] play() pour', nick, ':', err.message);
    });
    tryPlay();
    v.onloadedmetadata = tryPlay;
  };

  pc.onconnectionstatechange = () => {
    if (pc.connectionState === 'failed') cleanupPeer(nick);
  };

  return pc;
}

async function callPeer(nick) {
  const pc = createPeer(nick);
  try {
    const offer = await pc.createOffer({ offerToReceiveVideo: true, offerToReceiveAudio: false });
    await pc.setLocalDescription(offer);
    if (ws && ws.readyState === 1) {
      ws.send(JSON.stringify({type: 'rtc_offer', to: nick, sdp: pc.localDescription}));
    }
  } catch (err) {
    console.warn('callPeer error:', err);
    cleanupPeer(nick);
  }
}

async function handleOffer(from, sdp) {
  if (peers[from]) cleanupPeer(from);
  const pc = createPeer(from);
  try {
    await pc.setRemoteDescription(new RTCSessionDescription(sdp));
    const answer = await pc.createAnswer();
    await pc.setLocalDescription(answer);
    if (ws && ws.readyState === 1) {
      ws.send(JSON.stringify({type: 'rtc_answer', to: from, sdp: pc.localDescription}));
    }
  } catch (err) {
    console.warn('handleOffer error:', err);
    cleanupPeer(from);
  }
}

async function handleAnswer(from, sdp) {
  const p = peers[from];
  if (!p) return;
  try {
    await p.pc.setRemoteDescription(new RTCSessionDescription(sdp));
  } catch (err) {
    console.warn('handleAnswer error:', err);
  }
}

async function handleIce(from, candidate) {
  const p = peers[from];
  if (!p) return;
  try {
    await p.pc.addIceCandidate(new RTCIceCandidate(candidate));
  } catch (err) {
    console.warn('handleIce error:', err);
  }
}

function handleCamOn(from) {
  if (peers[from]) return;
  callPeer(from);
}

function handleCamOff(from) {
  cleanupPeer(from);
}

function handleCamsInit(cams) {
  cams.forEach(nick => { if (!peers[nick]) callPeer(nick); });
}

updateCamCount();

setInterval(() => { if (ws && ws.readyState === 1) ws.send(JSON.stringify({type:'ping'})); }, 30000);

// ============================
// === BANDEAU RADIO LABYNET ===
// ============================
function lbnToggleNav() {
  document.getElementById('lbnNavMenu').classList.toggle('open');
}
document.addEventListener('click', function(e) {
  var menu = document.getElementById('lbnNavMenu');
  if (menu && !menu.contains(e.target)) menu.classList.remove('open');
});

(function buildLbnWave() {
  var container = document.getElementById('lbn-wave');
  if (!container) return;
  for (var i = 0; i < 30; i++) {
    var bar = document.createElement('div');
    bar.className = 'lbn-wb';
    var h = 3 + Math.random() * 22;
    bar.style.setProperty('--wh-px', h.toFixed(1) + 'px');
    bar.style.animationDelay    = (i * 0.035) + 's';
    bar.style.animationDuration = (0.45 + Math.random() * 0.55) + 's';
    container.appendChild(bar);
  }
})();

function lbnTogglePlay() {
  var audio = document.getElementById('lbn-audio');
  var card  = document.getElementById('lbn-card');
  var btn   = document.getElementById('lbn-btn');
  if (audio.paused) {
    audio.play().catch(function(err) { console.warn('Lecture bloquée:', err); });
    card.classList.add('playing');
    btn.textContent = '■';
  } else {
    audio.pause();
    card.classList.remove('playing');
    btn.textContent = '▶';
  }
}

function lbnSetVol(value) {
  document.getElementById('lbn-audio').volume = value / 100;
  document.getElementById('lbn-vv').textContent = value + '%';
  var slider = document.getElementById('lbn-vs');
  slider.style.background = 'linear-gradient(to right, var(--gold) ' + value + '%, var(--border) ' + value + '%)';
}

var LBN_ICECAST = 'https://labynet.fr:8443/status-json.xsl';
function lbnUpdateTitles() {
  fetch(LBN_ICECAST)
    .then(function(r) { return r.json(); })
    .then(function(data) {
      var sources = data.icestats.source;
      if (!sources) return;
      if (!Array.isArray(sources)) sources = [sources];
      var titleEl = document.getElementById('lbn-ttl');
      if (!titleEl) return;
      titleEl.innerHTML = '◌ —';
      titleEl.classList.remove('has-title');
      sources.forEach(function(src) {
        if ((src.listenurl || '').indexOf('/stream') !== -1) {
          var title = src.title || src.artist || null;
          if (title && title.toLowerCase() !== 'unknown') {
            titleEl.innerHTML = '<span class="lbn-ti">♪ ' + title + '</span>';
            titleEl.classList.add('has-title');
          }
        }
      });
    })
    .catch(function(err) { console.warn('Icecast metadata error:', err); });
}
lbnUpdateTitles();
setInterval(lbnUpdateTitles, 10000);

connecter();
inp.focus();
</script>
</body>
</html>"""

# ====================== ROUTES ======================
@app.route('/')
def index():
    return render_template_string(HTML)

@app.route('/robots.txt')
def robots():
    return ("User-agent: *\n"
            "Allow: /\n"
            "\n"
            "Sitemap: https://labynet.fr/sitemap.xml\n"), 200, {'Content-Type': 'text/plain'}

@sock.route('/ws/<pseudo>')
def websocket(ws, pseudo):
    """Gère une connexion WebSocket — crée une vraie connexion IRC."""

    # Callback pour envoyer au WS
    def send_ws(data):
        try:
            ws.send(data)
        except Exception:
            pass

    # Créer la connexion IRC du visiteur
    visiteur = VisiteurIRC(pseudo, send_ws)

    # Enregistrer ce visiteur (avec sa connexion IRC) dans la map web
    with web_lock:
        web_visiteurs[pseudo] = visiteur

    ok = visiteur.connect()

    if not ok:
        send_ws(json.dumps({"type": "system", "msg": "⚠ Impossible de se connecter à IRC"}))

    # Envoyer l'historique immédiatement
    with hist_lock:
        hist = list(historique)
    send_ws(json.dumps({"type": "history", "messages": hist}))

    # Envoyer la liste des cams actuellement actives
    with web_lock:
        cams = sorted(cams_actives - {visiteur.pseudo})
    send_ws(json.dumps({"type": "cams_init", "cams": cams}))

    print(f"[WS] {pseudo} connecté (IRC + WS)")

    # Boucle réception WS
    try:
        while True:
            data = ws.receive(timeout=90)
            if data is None:
                break
            try:
                msg = json.loads(data)
            except Exception:
                continue

            t = msg.get('type', '')

            if t == 'ping':
                send_ws(json.dumps({"type": "pong"}))

            elif t == 'msg':
                texte = msg.get('msg', '').strip()[:400]
                if texte:
                    visiteur.send_msg(texte)

            elif t == 'pm':
                target = msg.get('target', '').strip()[:30]
                target = re.sub(r'[^a-zA-Z0-9_\-\[\]\\`^{}|]', '', target)
                texte  = msg.get('msg', '').strip()[:400]
                if target and texte:
                    visiteur.send_private_msg(target, texte)

            elif t == 'pm_open':
                # A clique sur B pour ouvrir un PM → si B est un visiteur web, lui notifier
                target = msg.get('target', '').strip()[:30]
                target = re.sub(r'[^a-zA-Z0-9_\-\[\]\\`^{}|]', '', target)
                if target:
                    with web_lock:
                        cible = web_visiteurs.get(target)
                    if cible:
                        try:
                            cible.callback(json.dumps({
                                "type": "pm_notify", "from": visiteur.pseudo
                            }))
                        except Exception:
                            pass

            elif t in ('rtc_offer', 'rtc_answer', 'rtc_ice', 'cam_on', 'cam_off', 'cam_request'):
                # Routage des messages WebRTC entre visiteurs web
                target = msg.get('to', '').strip()[:30]
                target = re.sub(r'[^a-zA-Z0-9_\-\[\]\\`^{}|]', '', target)
                if t in ('cam_on', 'cam_off'):
                    # Maj de l'état serveur des cams actives
                    with web_lock:
                        if t == 'cam_on':
                            cams_actives.add(visiteur.pseudo)
                        else:
                            cams_actives.discard(visiteur.pseudo)
                        cibles = list(web_visiteurs.values())
                    # Diffusion à TOUS les autres visiteurs web
                    for cible in cibles:
                        if cible.pseudo == visiteur.pseudo:
                            continue
                        try:
                            cible.callback(json.dumps({
                                "type": t, "from": visiteur.pseudo
                            }))
                        except Exception:
                            pass
                elif target:
                    # Routage point-à-point (offer/answer/ice/cam_request)
                    with web_lock:
                        cible = web_visiteurs.get(target)
                    if cible:
                        try:
                            payload = {
                                "type": t,
                                "from": visiteur.pseudo,
                            }
                            # Recopier les champs utiles
                            for k in ('sdp', 'candidate'):
                                if k in msg:
                                    payload[k] = msg[k]
                            cible.callback(json.dumps(payload))
                        except Exception:
                            pass

            elif t == 'nick':
                nouveau = msg.get('pseudo', '').strip()[:20]
                nouveau = re.sub(r'[^a-zA-Z0-9_-]', '', nouveau)
                if nouveau and nouveau != visiteur.pseudo:
                    ancien = visiteur.pseudo
                    # Mettre à jour la liste web
                    with web_lock:
                        web_visiteurs.pop(ancien, None)
                        web_visiteurs[nouveau] = visiteur
                    visiteur.change_nick(nouveau)
                    visiteur.pseudo = nouveau
                    pseudo = nouveau
                    send_ws(json.dumps({"type": "nick_confirme", "nouveau": nouveau}))

    except Exception as e:
        print(f"[WS] {pseudo} erreur : {e}")
    finally:
        with web_lock:
            # On retire le pseudo courant (qui peut avoir changé via /nick)
            web_visiteurs.pop(visiteur.pseudo, None)
            # Si sa cam était active, on retire et on prévient les autres
            had_cam = visiteur.pseudo in cams_actives
            cams_actives.discard(visiteur.pseudo)
            cibles = list(web_visiteurs.values()) if had_cam else []
        for cible in cibles:
            try:
                cible.callback(json.dumps({
                    "type": "cam_off", "from": visiteur.pseudo
                }))
            except Exception:
                pass
        visiteur.disconnect()
        print(f"[WS] {visiteur.pseudo} déconnecté")

# ====================== LANCEMENT ======================
if __name__ == '__main__':
    port = int(os.environ.get("VIDEOCHAT_PORT", 5003))
    print(f"\n📹 Labynet VideoChat — http://0.0.0.0:{port}")
    print(f"   IRC : {IRC_SERVER}:{IRC_PORT} (TLS) → {IRC_CHANNEL}")
    print(f"   Mode : chat + vidéo P2P (mesh, vidéo seule)\n")
    app.run(host='0.0.0.0', port=port, debug=False)