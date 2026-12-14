"""Small password-protected admin page for bf-notify.

Started by run.py in loop mode when ADMIN_PASSWORD is set. Each user
logs in with a username and password and edits their own settings (with
a check and a preview of what each query matches right now); the main
user is an administrator who also manages users and sees the log.
Standard library only.

Environment:
    ADMIN_USER       the main user's name, default "admin"
    ADMIN_PASSWORD   the main user's password, at least 12 characters
    ADMIN_PORT       default 8080
"""

import collections
import hashlib
import hmac
import html
import json
import os
import secrets
import shutil
import sys
import threading
import time
import traceback
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import admin_form

SESSION_HOURS = 12
MAX_BODY = 256 * 1024
LOGIN_WINDOW = 300          # seconds
LOGIN_MAX_FAILS_IP = 5      # failed logins per IP per window
LOGIN_MAX_FAILS_ALL = 30    # failed logins in total per window
FEED_CACHE_SECONDS = 600
PREVIEW_LIMIT = 30

core = None                 # the run module, set by start()
LOG = collections.deque(maxlen=600)
SESSIONS = {}               # token -> {"expiry", "user", "admin", "version"}
FAILS = collections.deque() # (time, ip) of failed logins
MIN_PASSWORD = 10
_feeds = {}                 # user -> {"time", "data"}
_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Log capture
# ---------------------------------------------------------------------------

class _Tee:
    """Copy everything written to stdout/stderr into LOG."""

    def __init__(self, stream):
        self.stream = stream
        self.buffer = ""

    def write(self, text):
        self.stream.write(text)
        self.buffer += text
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            LOG.append(line)
        return len(text)

    def flush(self):
        self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def esc(value):
    """HTML-escape a value."""
    return html.escape(str(value), quote=True)


def fmt_time(value):
    """Format a datetime for display."""
    return value.strftime("%Y-%m-%d %H:%M") if value else "–"


def feed():
    """Return the current user's listings, cached for a few minutes.

    Per user, as a user with the internal queue sees more listings.
    """
    user = core.current_user()
    with _lock:
        cached = _feeds.get(user)
        if cached is None or time.time() - cached["time"] > FEED_CACHE_SECONDS:
            cached = _feeds[user] = {"data": core.fetch_apartments(), "time": time.time()}
        return cached["data"]


def forget_feed():
    """Drop the current user's cached listings."""
    with _lock:
        _feeds.pop(core.current_user(), None)


def read_config_text():
    """Return the current user's config.json as text, or a starter."""
    try:
        return core.config_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return json.dumps(STARTER, indent=2, ensure_ascii=False) + "\n"


STARTER = {"queries": [{"id": 1, "name": "Min sökning", "notify": "daily"}]}


def save_config_text(text):
    """Write the current user's config.json atomically."""
    path = core.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    os.replace(tmp, path)


def hash_password(password):
    """Return a salted scrypt hash for users.json."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def _verify_hash(password, stored):
    """Check a password against a stored scrypt hash in constant time."""
    try:
        _, salt, digest = stored.split("$")
        given = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
        return hmac.compare_digest(given.hex(), digest)
    except (ValueError, AttributeError):
        return False


def check_login(username, password):
    """Return (user, is_admin) for valid credentials, else None.

    The main user's password is ADMIN_PASSWORD; other users' are hashed
    in users.json. A dummy hash keeps unknown names as slow as known ones.
    """
    username = (username or "").strip().lower()
    if username == core.MAIN_USER:
        want = os.environ.get("ADMIN_PASSWORD", "")
        a = hashlib.sha256(password.encode()).digest()
        b = hashlib.sha256(want.encode()).digest()
        return (username, True) if want and hmac.compare_digest(a, b) else None
    entry = core.read_users().get(username)
    stored = entry["password"] if entry else _DUMMY_HASH
    if _verify_hash(password, stored) and entry:
        return username, bool(entry.get("admin"))
    return None


_DUMMY_HASH = "scrypt$" + "00" * 16 + "$" + "00" * 64


def account_version(user):
    """Return a value that changes when the account's password or role does.

    Sessions remember it, so changing a password or deleting a user logs
    out their other sessions.
    """
    if user == core.MAIN_USER:
        return hashlib.sha256(os.environ.get("ADMIN_PASSWORD", "").encode()).hexdigest()[:16]
    entry = core.read_users().get(user)
    if not entry:
        return None
    return hashlib.sha256(f"{entry['password']}|{entry.get('admin')}".encode()).hexdigest()[:16]


def csrf_token(session):
    """Return the form token bound to a session."""
    key = os.environ.get("ADMIN_PASSWORD", "").encode()
    return hmac.new(key, session.encode(), hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

STYLE = """
body{font:15px/1.45 system-ui,sans-serif;margin:0;background:#f5f5f2;color:#222;overflow-wrap:anywhere}
header{background:#1d3b53;color:#fff;padding:.7em 1.2em;display:flex;flex-wrap:wrap;gap:.4em 1.2em;align-items:center}
header a{color:#fff;text-decoration:none}header a.on{text-decoration:underline}
header form{margin-left:auto}
main{max-width:1100px;margin:1.2em auto;padding:0 1.2em}
.card{background:#fff;border:1px solid #ddd;border-radius:6px;padding:1em 1.2em;margin-bottom:1em}
h1{font-size:1.25em;margin:.2em 0 .6em}h2{font-size:1.05em;margin:.2em 0 .5em}
table{border-collapse:collapse}td,th{padding:.25em .8em .25em 0;text-align:left;vertical-align:top}
pre{background:#f0f0ec;padding:.8em;overflow:auto;font-size:13px;white-space:pre-wrap}
textarea{width:100%;height:32em;font:13px/1.4 ui-monospace,monospace;box-sizing:border-box}
button{font:inherit;padding:.35em .9em;border-radius:4px;border:1px solid #1d3b53;background:#1d3b53;color:#fff;cursor:pointer}
button.alt{background:#fff;color:#1d3b53}
.ok{color:#1a7f37}.bad{color:#b42318}.muted{color:#777}
.msg{padding:.6em .9em;border-radius:4px;margin-bottom:1em}
.msg.ok{background:#e7f6ea}.msg.bad{background:#fdecea}
.cols{columns:3 16em;font-size:13px}
input[type=password],input.field{font:inherit;padding:.35em;width:16em;max-width:100%;box-sizing:border-box}
.who{opacity:.8;margin-right:.4em}
.user{padding:.5em 0;border-top:1px solid #eee}
.inline{display:flex;flex-wrap:wrap;gap:.3em;align-items:center;margin:.4em 0 0}
.scroll{overflow-x:auto}
@media (max-width:600px){
 main{padding:0 .5em;margin-top:.6em}
 .card{padding:.7em .7em}
 header{padding:.6em .7em}
 td,th{padding-right:.5em}
 .sticky-note{display:none}
 button{padding:.45em .7em}
}
"""


# Small conveniences for the settings form; it also works without them.
SCRIPT = """
document.querySelectorAll('input[data-whole]').forEach(function (whole) {
  var group = whole.closest('details');
  function sync() {
    group.querySelectorAll('input[data-district]').forEach(function (box) {
      box.disabled = whole.checked;
      if (whole.checked) box.checked = true;
    });
  }
  whole.addEventListener('change', function () {
    if (!whole.checked) {
      group.querySelectorAll('input[data-district]').forEach(function (box) { box.checked = false; });
    }
    sync();
  });
  sync();
});
// Ticking a box while "Alla" is chosen switches to "Bara de markerade".
document.querySelectorAll('fieldset').forEach(function (set) {
  var modes = set.querySelector('[data-modes]');
  if (!modes) return;
  set.querySelectorAll('input[type=checkbox]').forEach(function (box) {
    box.addEventListener('change', function () {
      var all = modes.querySelector('input[value=all]');
      if (box.checked && all.checked) modes.querySelector('input[value=include]').checked = true;
    });
  });
});
"""


def page(title, body, session=None, active=""):
    """Wrap page content in the layout."""
    nav = ""
    if session:
        info = SESSIONS.get(session, {})
        links = [("/", "Status"), ("/config", "Inställningar"), ("/config/json", "Avancerat"),
                 ("/account", "Konto")]
        if info.get("admin"):
            links += [("/users", "Användare"), ("/log", "Logg")]
        nav = "".join(
            f'<a href="{u}" class="{"on" if u == active else ""}">{t}</a>'
            for u, t in links
        )
        nav += (f'<form method="post" action="/logout">{hidden(session)}'
                f'<span class="who">{esc(info.get("user", ""))}</span> '
                f'<button class="alt">Logga ut</button></form>')
    return f"""<!doctype html><html lang="sv"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>{esc(title)} – bf-notify</title><style>{STYLE}</style></head>
<body><header><strong>bf-notify</strong>{nav}</header><main>{body}</main></body></html>"""


def hidden(session):
    """Return the hidden CSRF field for forms."""
    return f'<input type="hidden" name="csrf" value="{csrf_token(session)}">'


def message(text, ok=True):
    """Return a status message box."""
    if not text:
        return ""
    return f'<div class="msg {"ok" if ok else "bad"}">{esc(text)}</div>'


def login_page(error=""):
    """Return the login page."""
    body = f"""<div class="card" style="max-width:22em;margin:3em auto">
<h1>Logga in</h1>{message(error, False)}
<form method="post" action="/login">
<p><label>Användarnamn<br><input class="field" type="text" name="username" autofocus
autocomplete="username" autocapitalize="none" spellcheck="false"></label></p>
<p><label>Lösenord<br><input type="password" name="password" autocomplete="current-password"></label></p>
<p><button>Logga in</button></p></form></div>"""
    return page("Logga in", body)


NOTIFY_SV = {"instant": "direkt", "daily": "daglig sammanfattning",
             "digest": "veckosammanfattning"}


def status_page(session, note="", ok=True):
    """Return the status page."""
    st = core.STATUS
    running = core.RUN_LOCK.locked()
    if running:
        state = '<span class="muted">Kör just nu …</span>'
    elif st["ok"] is None:
        state = '<span class="muted">Ingen körning ännu</span>'
    elif st["ok"]:
        state = '<span class="ok">OK</span>'
    else:
        state = f'<span class="bad">Fel: {esc(st["error"] or "")}</span>'

    ust = core.user_status()
    rows = "".join(
        f"<tr><td>{esc(q)}</td><td>{esc(s)}</td></tr>"
        for q, s in ust["queries"].items()
    ) or '<tr><td class="muted">–</td></tr>'
    if ust.get("error"):
        rows = f'<tr><td colspan="2" class="bad">{esc(ust["error"])}</td></tr>' + rows

    try:
        config = core.load_config()
        queries = "".join(
            f"<tr><td>{esc(q['id'])}</td><td>{esc(q['name'])}</td>"
            f"<td>{NOTIFY_SV[q['notify']]}</td></tr>"
            for q in config["queries"]
        )
        digest = config["digest"]
        used = {q["notify"] for q in config["queries"]}
        parts = []
        if "daily" in used:
            parts.append(f"daglig varje dag från kl. {config['daily']['hour']}")
        if "digest" in used:
            parts.append(f"veckovis på {admin_form.WEEKDAYS_SV[digest['weekday']]} "
                         f"från kl. {digest['hour']}")
        digest_text = ", ".join(parts) or "inga sökningar använder dem"
        queue = (f"{config['queue_start']} ({core._num(round(core.queue_years(config), 1))} år)"
                 if config["queue_start"] else "inte angivet")
        cfg_error = ""
    except core.ConfigError as e:
        queries, digest_text, queue = "", "–", "–"
        cfg_error = message(f"Inställningarna har ett fel: {e}", False)

    try:
        to = core.recipients(core.load_config())
    except core.ConfigError:
        to = core.recipients()
    try:
        enabled = core.load_config()["internal_queue"]["enabled"]
    except core.ConfigError:
        enabled = False
    login = core.load_login()
    if not enabled:
        internal_text = "av"
    elif not login.get("cookies"):
        internal_text = "på, men ingen inloggning sparad"
    else:
        internal_text = "på – inloggning " + admin_form.LOGIN_TEXT.get(login.get("status"), "sparad")
        if ust.get("internal_listings") is not None and login.get("status") == "ok":
            internal_text += f", {ust['internal_listings']} internannons(er) senast"
    smtp = ("utskick inställt" if os.environ.get("SMTP_SERVER") else "utskick saknas (SMTP)")
    smtp += " – till " + (", ".join(to) if to else "ingen mottagare!")
    pending = 0
    for path in core.state_dir().glob("pending_*.json"):
        try:
            pending += len(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass

    body = f"""{message(note, ok)}{cfg_error}
<div class="card"><h1>Status</h1><table>
<tr><th>Senaste körning</th><td>{fmt_time(st['started'])} – {state}</td></tr>
<tr><th>Annonser i flödet</th><td>{esc(st['listings'] if st['listings'] is not None else '–')}</td></tr>
<tr><th>Nästa körning</th><td>{fmt_time(st['next_run'])}</td></tr>
<tr><th>Sammanfattningar</th><td>{esc(digest_text)}; {pending} annons(er) väntar</td></tr>
<tr><th>Din kötid</th><td>{esc(queue)}</td></tr>
<tr><th>E-post</th><td>{smtp}</td></tr>
<tr><th>Internbyteskön</th><td>{esc(internal_text)}</td></tr>
</table>
<p><form method="post" action="/run" style="display:inline">{hidden(session)}
<button>Kör nu</button></form>
<form method="post" action="/testmail" style="display:inline">{hidden(session)}
<button class="alt">Skicka testmejl</button></form></p></div>
<div class="card scroll"><h2>Senaste körningen per sökning</h2><table>{rows}</table></div>
<div class="card scroll"><h2>Sökningar</h2><table>{queries}</table></div>"""
    return page("Status", body, session, "/")


def places_help():
    """Return a list of municipalities and districts in the feed."""
    try:
        apartments = feed()
    except Exception as e:  # the help is optional
        return f'<p class="muted">Kunde inte hämta annonserna: {esc(e)}</p>'
    by_muni = collections.defaultdict(collections.Counter)
    for apt in apartments:
        by_muni[apt.get("Kommun") or "?"][apt.get("Stadsdel") or "?"] += 1
    parts = []
    for muni in sorted(by_muni, key=lambda m: -sum(by_muni[m].values())):
        districts = ", ".join(
            f"{esc(d)} ({n})" for d, n in sorted(by_muni[muni].items())
        )
        parts.append(f"<p><strong>{esc(muni)}</strong> ({sum(by_muni[muni].values())}): {districts}</p>")
    return f'<div class="cols">{"".join(parts)}</div>'


_SV_ORDER = str.maketrans({"å": "{", "ä": "|", "ö": "}", "é": "e", "ü": "u"})


def sv_key(name):
    """Sort key for Swedish names (å, ä, ö after z)."""
    return name.lower().translate(_SV_ORDER)


def places():
    """Return municipalities, districts and type counts from the feed."""
    try:
        apartments = feed()
    except Exception as e:  # the form still works without the feed
        print(f"admin: could not fetch listings: {e}")
        apartments = []
    muni_count = collections.Counter(a.get("Kommun") or "?" for a in apartments)
    # All known places, also those without listings today (count 0).
    known = core.known_places()
    for muni in known:
        muni_count.setdefault(muni, 0)
    by_muni = {}
    for muni in sorted(muni_count, key=lambda m: (-muni_count[m], sv_key(m))):
        districts = collections.Counter(
            a.get("Stadsdel") or "?" for a in apartments if (a.get("Kommun") or "?") == muni
        )
        for district in known.get(muni, []):
            districts.setdefault(district, 0)
        by_muni[muni] = dict(sorted(districts.items(), key=lambda kv: sv_key(kv[0])))
    type_count = collections.Counter(
        flag for a in apartments for flag in core.KNOWN_TYPES if a.get(flag)
    )
    return {"by_muni": by_muni, "muni_count": muni_count, "type_count": type_count}


def read_raw():
    """Return the saved config as a dict (empty skeleton if unreadable)."""
    try:
        raw = json.loads(read_config_text())
        return raw if isinstance(raw, dict) else {"queries": []}
    except ValueError:
        return {"queries": []}


def preview(config):
    """Return HTML showing what each query matches in the feed right now."""
    apartments = feed()
    skip = config.get("skip_incomplete", True)
    out = []
    for query in config["queries"]:
        hits = [a for a in apartments if core.matches_query(a, query, skip, config)]
        ranked = core.rank(hits, query, config)
        blocks = "".join(
            core.format_apartment_html(a, query, config) for a in ranked[:PREVIEW_LIMIT]
        )
        more = (f'<p class="muted">… och {len(hits) - PREVIEW_LIMIT} till.</p>'
                if len(hits) > PREVIEW_LIMIT else "")
        extra = []
        if query.get("queue_top"):
            extra.append(f"kötoppen (topp {query['queue_top']})")
        if query.get("max_travel_minutes"):
            extra.append(f"restid (max {query['max_travel_minutes']} min)")
        note = (f'<p class="muted">Kontrolleras först när annonsen är ny, ingår inte här: '
                f'{esc(", ".join(extra))}.</p>' if extra else "")
        out.append(
            f'<details class="card"><summary><strong>{esc(query["name"])}: {len(hits)} '
            f'annons(er) matchar nu</strong> <span class="muted">(klicka för att visa)</span>'
            f'</summary>{note}<div class="mail">{blocks or "–"}</div>{more}</details>'
        )
    return "".join(out)


def config_page(session, raw=None, note="", ok=True, preview_html="", place_data=None):
    """Return the form-based settings editor."""
    if raw is None:
        raw = read_raw()
    main = core.current_user() == core.MAIN_USER
    form = admin_form.render(raw, place_data or places(),
                             os.environ.get("BF_QUEUE_START") if main else None,
                             os.environ.get("EMAIL_TO") if main else None,
                             float(os.environ.get("BF_NOTIFY_INTERVAL_MINUTES") or 0),
                             core.load_login())
    buttons = f"""<div class="card" style="position:sticky;bottom:0;z-index:1">
<button name="action" value="preview" class="alt" formaction="/config#preview">Förhandsgranska</button>
<button name="action" value="add" class="alt">+ Lägg till sökning</button>
<button name="action" value="save">Spara</button>
<button name="action" value="save_run">Spara och kör nu</button>
<span class="muted sticky-note">&nbsp;Ändringar gäller från nästa körning.</span></div>"""
    if preview_html:
        preview_html = f'<div id="preview"><h1>Förhandsgranskning</h1>{preview_html}</div>'
    body = f"""{message(note, ok)}
<form method="post" action="/config">{hidden(session)}{form}{buttons}</form>
{preview_html}<script src="/admin.js" defer></script>"""
    return page("Inställningar", body, session, "/config")


def json_page(session, text=None, note="", ok=True, preview_html=""):
    """Return the raw JSON editor."""
    if text is None:
        text = read_config_text()
    types = ", ".join(sorted(core.KNOWN_TYPES))
    body = f"""{message(note, ok)}
<div class="card"><h1>Avancerat: config.json direkt</h1>
<p class="muted">Samma inställningar som på sidan Inställningar, som JSON.</p>
<form method="post" action="/config/json">{hidden(session)}
<textarea name="config" spellcheck="false">{esc(text)}</textarea>
<p><button name="action" value="preview" class="alt">Kontrollera och förhandsgranska</button>
<button name="action" value="save">Spara</button>
<button name="action" value="save_run">Spara och kör nu</button></p></form>
<p class="muted">Ändringar gäller från nästa körning. Fälten beskrivs i
<a href="https://github.com/svenbox/bf-notify/blob/features/README.md#custom-filters">README</a>.
Typer och krav: {esc(types)}.</p></div>
{preview_html}
<div class="card"><h2>Kommuner och stadsdelar i flödet just nu</h2>{places_help()}</div>"""
    return page("Avancerat", body, session, "/config/json")


def users_page(session, note="", ok=True):
    """Return the user administration page (administrators only)."""
    me = SESSIONS[session]["user"]
    users = core.read_users()
    rows = [f'<div class="user"><b>{esc(core.MAIN_USER)}</b> <span class="muted">administratör (lösenord i .env)</span></div>']
    for name in sorted(users):
        if name == core.MAIN_USER:
            continue
        role = "administratör" if users[name].get("admin") else "användare"
        has_config = core.config_path(name).exists()
        actions = f"""<form method="post" action="/users" class="inline">{hidden(session)}
<input type="hidden" name="username" value="{esc(name)}">
<input type="password" name="password" placeholder="nytt lösenord" autocomplete="new-password">
<button name="action" value="password" class="alt">Byt lösenord</button>
<button name="action" value="toggle_admin" class="alt">{"Gör till användare" if users[name].get("admin") else "Gör till administratör"}</button>
<label><input type="checkbox" name="confirm" value="1"> bekräfta</label>
<button name="action" value="delete" class="alt">Ta bort</button></form>""" if name != me else '<span class="muted">(du)</span>'
        rows.append(f'<div class="user"><b>{esc(name)}</b> <span class="muted">{role}'
                    f'{"" if has_config else " · inga inställningar sparade"}</span>{actions}</div>')
    body = f"""{message(note, ok)}
<div class="card"><h1>Användare</h1>{"".join(rows)}
<p class="hint muted">Varje användare har egna sökningar, mottagare, kötid och inloggning till
internbyteskön, och ser bara sina egna inställningar. Administratörer kan även hantera användare och se loggen.
"Ta bort" raderar användarens inställningar och historik permanent (kryssa i "bekräfta").</p></div>
<div class="card"><h2>Lägg till användare</h2>
<form method="post" action="/users">{hidden(session)}<input type="hidden" name="action" value="add">
<p><label>Användarnamn<br><input class="field" type="text" name="username" autocapitalize="none"
spellcheck="false" autocomplete="off" pattern="[a-z0-9][a-z0-9_.-]{{1,31}}"></label></p>
<p><label>Lösenord (minst {MIN_PASSWORD} tecken)<br><input type="password" name="password" autocomplete="new-password"></label></p>
<p><label>Mejladress (dit användarens mejl går)<br><input class="field" type="email" name="email"></label></p>
<p><label><input type="checkbox" name="admin" value="1"> Administratör</label></p>
<p><button>Lägg till</button></p>
<p class="muted">Användarnamn: små bokstäver a–z, siffror, punkt, bindestreck och understreck, 2–32 tecken.</p>
</form></div>"""
    return page("Användare", body, session, "/users")


def account_page(session, note="", ok=True):
    """Return the page where users change their own password."""
    me = SESSIONS[session]["user"]
    if me == core.MAIN_USER:
        form = ('<p class="muted">Ditt lösenord är ADMIN_PASSWORD i .env-filen på servern. '
                'Ändra det där och starta om containern.</p>')
    else:
        form = f"""<form method="post" action="/account">{hidden(session)}
<p><label>Nuvarande lösenord<br><input type="password" name="current" autocomplete="current-password"></label></p>
<p><label>Nytt lösenord (minst {MIN_PASSWORD} tecken)<br><input type="password" name="new" autocomplete="new-password"></label></p>
<p><label>Nytt lösenord igen<br><input type="password" name="again" autocomplete="new-password"></label></p>
<p><button>Byt lösenord</button></p></form>"""
    body = f"""{message(note, ok)}<div class="card"><h1>Konto: {esc(me)}</h1>{form}</div>"""
    return page("Konto", body, session, "/account")


def log_page(session):
    """Return the log page."""
    text = "\n".join(LOG) or "Ingen logg ännu."
    body = f'<div class="card"><h1>Logg (senaste {LOG.maxlen} raderna)</h1><pre>{esc(text)}</pre></div>'
    return page("Logg", body, session, "/log")


# ---------------------------------------------------------------------------
# HTTP handling
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    """Serve the admin pages."""

    server_version = "bf-notify-admin"
    sys_version = ""

    def log_message(self, fmt, *args):  # quieter than the default
        if not self.path.startswith("/health"):
            print(f"admin: {self.client_ip()} {fmt % args}")

    def client_ip(self):
        """Return the client address, trusting the reverse proxy's headers.

        Behind a Cloudflare tunnel every request comes from the tunnel, so
        Cloudflare's CF-Connecting-IP is used first. Only expose the port
        through the proxy, or these headers can be forged.
        """
        return (self.headers.get("CF-Connecting-IP")
                or self.headers.get("X-Real-IP")
                or (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
                or self.client_address[0])

    def session(self):
        """Return the valid session token from the cookie, or None.

        A session ends when it expires, or when its user is deleted or
        gets a new password or role.
        """
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            info = SESSIONS.get(value) if name == "bfadmin" else None
            if not info:
                continue
            if info["expiry"] > time.time() and account_version(info["user"]) == info["version"]:
                return value
            SESSIONS.pop(value, None)
        return None

    def send_html(self, body, status=200, cookie=None):
        """Send an HTML response with security headers."""
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")  # "no-referrer" makes browsers send Origin: null
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; "
                         "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, location, cookie=None):
        """Redirect after a POST."""
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def form(self):
        """Read and parse a url-encoded POST body."""
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("Request too large")
        data = self.rfile.read(length).decode("utf-8", "replace")
        return parse_qs(data, keep_blank_values=True)

    def same_origin(self):
        """Reject cross-site POSTs (in addition to the CSRF token)."""
        origin = self.headers.get("Origin")
        if not origin or origin == "null":
            return origin is None
        return urlparse(origin).netloc == self.headers.get("Host")

    # -- GET ---------------------------------------------------------------

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/health":
            self.send_response(204)
            self.end_headers()
            return
        if path.startswith("/l/"):
            # Short links from the emails; public, only known codes.
            url = core.resolve_short(path[3:])
            if not url:
                self.send_error(404)
                return
            self.send_response(302)
            self.send_header("Location", url)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        if path == "/admin.js":
            data = SCRIPT.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)
            return
        session = self.session()
        if session is None:
            if path != "/login":
                self.redirect("/login")
            else:
                self.send_html(login_page())
            return
        with core.as_user(SESSIONS[session]["user"]):
            self.get_page(path, session)

    def get_page(self, path, session):
        """Serve a page to a logged-in user."""
        is_admin = SESSIONS[session]["admin"]
        query = parse_qs(urlparse(self.path).query)
        note = query.get("msg", [""])[0]
        ok = query.get("ok", ["1"])[0] == "1"
        if path == "/":
            self.send_html(status_page(session, note, ok))
        elif path == "/config":
            self.send_html(config_page(session, note=note, ok=ok))
        elif path == "/config/json":
            self.send_html(json_page(session, note=note, ok=ok))
        elif path == "/account":
            self.send_html(account_page(session, note, ok))
        elif path == "/log" and is_admin:
            self.send_html(log_page(session))
        elif path == "/users" and is_admin:
            self.send_html(users_page(session, note, ok))
        elif path == "/login":
            self.redirect("/")
        else:
            self.send_html(page("Saknas", "<p>Sidan finns inte.</p>", session), 404)

    # -- POST --------------------------------------------------------------

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            form = self.form()
        except ValueError:
            self.send_html(page("Fel", "<p>För stor förfrågan.</p>"), 413)
            return
        if not self.same_origin():
            self.send_html(page("Fel", "<p>Fel ursprung.</p>"), 403)
            return

        if path == "/login":
            self.login(form)
            return

        session = self.session()
        if session is None:
            self.redirect("/login")
            return
        if not hmac.compare_digest(first(form, "csrf"), csrf_token(session)):
            self.send_html(page("Fel", "<p>Ogiltigt formulär, ladda om sidan.</p>"), 403)
            return
        with core.as_user(SESSIONS[session]["user"]):
            self.post_page(path, session, form)

    def post_page(self, path, session, form):
        """Handle a form from a logged-in user."""
        is_admin = SESSIONS[session]["admin"]
        if path == "/logout":
            SESSIONS.pop(session, None)
            self.redirect("/login", "bfadmin=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict")
        elif path == "/run":
            self.run_now()
        elif path == "/testmail":
            self.test_mail()
        elif path == "/config":
            self.config_form(session, form)
        elif path == "/config/json":
            self.config_json(session, form)
        elif path == "/account":
            self.change_password(session, form)
        elif path == "/users" and is_admin:
            self.manage_users(session, form)
        else:
            self.send_html(page("Saknas", "<p>Sidan finns inte.</p>", session), 404)

    def change_password(self, session, form):
        """Let a user change their own password."""
        me = SESSIONS[session]["user"]
        new = first(form, "new")
        if me == core.MAIN_USER or not check_login(me, first(form, "current")):
            self.redirect("/account?ok=0&msg=" + _q("Fel nuvarande lösenord."))
            return
        if len(new) < MIN_PASSWORD or new != first(form, "again"):
            self.redirect("/account?ok=0&msg=" + _q(
                f"Det nya lösenordet måste ha minst {MIN_PASSWORD} tecken och vara likadant båda gångerna."))
            return
        with _lock:
            users = core.read_users()
            users[me]["password"] = hash_password(new)
            core.write_users(users)
        # Keep this session, end the others.
        SESSIONS[session]["version"] = account_version(me)
        print(f"admin: {me} changed their password")
        self.redirect("/account?msg=" + _q("Lösenordet är bytt."))

    def manage_users(self, session, form):
        """Add, change or delete users (administrators only)."""
        me = SESSIONS[session]["user"]
        action = first(form, "action")
        name = first(form, "username").strip().lower()
        password = first(form, "password")

        def back(text, ok=True):
            self.redirect("/users?" + ("" if ok else "ok=0&") + "msg=" + _q(text))

        with _lock:
            users = core.read_users()
            if action == "add":
                if not core.USERNAME_RE.fullmatch(name):
                    return back("Ogiltigt användarnamn.", False)
                if name == core.MAIN_USER or name in users:
                    return back(f"Användaren {name} finns redan.", False)
                if len(password) < MIN_PASSWORD:
                    return back(f"Lösenordet måste ha minst {MIN_PASSWORD} tecken.", False)
                email = first(form, "email").strip()
                if email and not core.EMAIL_RE.fullmatch(email):
                    return back("Ogiltig mejladress.", False)
                users[name] = {"password": hash_password(password), "admin": bool(form.get("admin"))}
                core.write_users(users)
                starter = dict(STARTER, **({"email_to": [email]} if email else {}))
                with core.as_user(name):
                    save_config_text(json.dumps(starter, indent=2, ensure_ascii=False))
                print(f"admin: {me} added user {name}")
                return back(f"Användaren {name} är tillagd. Hen loggar in och gör sina inställningar.")
            if name not in users or name in (core.MAIN_USER, me):
                return back("Den användaren kan inte ändras här.", False)
            if action == "password":
                if len(password) < MIN_PASSWORD:
                    return back(f"Lösenordet måste ha minst {MIN_PASSWORD} tecken.", False)
                users[name]["password"] = hash_password(password)
                core.write_users(users)
                print(f"admin: {me} set a new password for {name}")
                return back(f"Nytt lösenord för {name} är sparat.")
            if action == "toggle_admin":
                users[name]["admin"] = not users[name].get("admin")
                core.write_users(users)
                print(f"admin: {me} changed the role of {name}")
                return back(f"{name} är nu {'administratör' if users[name]['admin'] else 'användare'}.")
            if action == "delete":
                if not form.get("confirm"):
                    return back("Kryssa i \"bekräfta\" för att ta bort en användare.", False)
                del users[name]
                core.write_users(users)
                for path in (core.config_path(name).parent, core.state_dir(name)):
                    shutil.rmtree(path, ignore_errors=True)
                _feeds.pop(name, None)
                core.STATUS["users"].pop(name, None)
                print(f"admin: {me} deleted user {name}")
                return back(f"Användaren {name} och hens inställningar är borttagna.")
        return back("Okänd åtgärd.", False)

    def login(self, form):
        """Check the password, with a limit on failed attempts."""
        now = time.time()
        ip = self.client_ip()
        while FAILS and FAILS[0][0] < now - LOGIN_WINDOW:
            FAILS.popleft()
        if (sum(1 for _, i in FAILS if i == ip) >= LOGIN_MAX_FAILS_IP
                or len(FAILS) >= LOGIN_MAX_FAILS_ALL):
            print(f"admin: login blocked for {ip} (too many attempts)")
            self.send_html(login_page("För många försök. Vänta några minuter."), 429)
            return
        result = check_login(first(form, "username"), first(form, "password"))
        if not result:
            FAILS.append((now, ip))
            print(f"admin: failed login from {ip}")
            time.sleep(1)
            self.send_html(login_page("Fel användarnamn eller lösenord."), 401)
            return
        user, is_admin = result
        for token, info in list(SESSIONS.items()):
            if info["expiry"] < now:
                del SESSIONS[token]
        token = secrets.token_urlsafe(32)
        SESSIONS[token] = {"expiry": now + SESSION_HOURS * 3600, "user": user,
                           "admin": is_admin, "version": account_version(user)}
        print(f"admin: {user} logged in from {ip}")
        cookie = (f"bfadmin={token}; Path=/; Max-Age={SESSION_HOURS * 3600}; "
                  f"HttpOnly; Secure; SameSite=Strict")
        self.redirect("/", cookie)

    def run_now(self):
        """Wake the loop so it runs at once."""
        if core.RUN_LOCK.locked():
            self.redirect("/?ok=0&msg=" + _q("En körning pågår redan."))
            return
        core.WAKE.set()
        self.redirect("/?msg=" + _q("Körningen startar. Ladda om sidan om en stund."))

    def test_mail(self):
        """Send a test email."""
        try:
            to = core.recipients(core.load_config())
            core.send_mail(
                "Testmejl från bf-notify",
                f"Det här är ett testmejl från bf-notify, skickat "
                f"{datetime.now():%Y-%m-%d %H:%M}.\n",
                to,
            )
            self.redirect("/?msg=" + _q(f"Testmejl skickat till {', '.join(to)}."))
        except Exception as e:
            traceback.print_exc()
            self.redirect("/?ok=0&msg=" + _q(f"Testmejlet misslyckades: {e}"))

    def config_form(self, session, form):
        """Check, preview, extend or save the settings form."""
        action = first(form, "action") or "preview"
        place_data = places()
        raw, errors = admin_form.parse(form, read_raw(), place_data)
        if action == "add":
            raw["queries"].append(admin_form.new_query(raw))
            self.send_html(config_page(
                session, raw, "Ny sökning tillagd längst ner (inte sparad än).", True,
                place_data=place_data))
            return
        if errors:
            self.send_html(config_page(session, raw, "Fel: " + "; ".join(errors), False,
                                       place_data=place_data), 400)
            return
        text = json.dumps(raw, indent=2, ensure_ascii=False)
        try:
            config = core.load_config(text)
            core.resolve_destination(config)
        except Exception as e:
            self.send_html(config_page(session, raw, f"Fel: {e}", False,
                                       place_data=place_data), 400)
            return
        if action == "preview":
            try:
                html_ = preview(config)
            except Exception as e:
                traceback.print_exc()
                html_ = message(f"Förhandsgranskningen misslyckades: {e}", False)
            self.send_html(config_page(
                session, raw, "Inställningarna är giltiga (inte sparade än). "
                "Träffarna visas längst ner.", True, html_, place_data))
            return
        # The login is kept apart from config.json (it is a secret).
        cookie = first(form, "login_cookie")
        try:
            if cookie:
                core.save_login(cookie)
                print("admin: Mina sidor login saved")
            elif form.get("forget_login"):
                core.clear_login()
                print("admin: Mina sidor login removed")
        except core.ConfigError as e:
            self.send_html(config_page(session, raw, f"Fel: {e}", False,
                                       place_data=place_data), 400)
            return
        forget_feed()
        self.save(text, action, "/config")

    def save(self, text, action, back):
        """Save config.json and redirect (optionally starting a run)."""
        try:
            save_config_text(text)
        except OSError as e:
            self.redirect(back + "?ok=0&msg=" + _q(f"Kunde inte spara: {e}"))
            return
        print(f"admin: {core.current_user()} saved their settings")
        if action == "save_run" and not core.RUN_LOCK.locked():
            core.WAKE.set()
            self.redirect("/?msg=" + _q("Sparat. Körningen startar."))
        else:
            self.redirect(back + "?msg=" + _q("Sparat. Gäller från nästa körning."))

    def config_json(self, session, form):
        """Check, preview or save the configuration as JSON."""
        text = first(form, "config")
        action = first(form, "action") or "preview"
        try:
            config = core.load_config(text)
            core.resolve_destination(config)
        except core.ConfigError as e:
            self.send_html(json_page(session, text, f"Fel: {e}", False), 400)
            return
        except Exception as e:
            self.send_html(json_page(session, text, f"Fel: {e}", False), 400)
            return

        if action == "preview":
            try:
                html_ = preview(config)
            except Exception as e:
                traceback.print_exc()
                html_ = message(f"Förhandsgranskningen misslyckades: {e}", False)
            self.send_html(json_page(
                session, text, "Inställningarna är giltiga (inte sparade än).", True, html_))
            return
        # Save pretty-printed, so the file stays readable.
        self.save(json.dumps(json.loads(text), indent=2, ensure_ascii=False),
                  action, "/config/json")


def first(form, key):
    """Return the first value of a posted field, or ""."""
    values = form.get(key)
    return values[0] if values else ""


def _q(text):
    """URL-encode a message for a redirect."""
    from urllib.parse import quote  # pylint: disable=import-outside-toplevel
    return quote(text)


def start(module):
    """Start the admin server in a background thread."""
    global core  # pylint: disable=global-statement
    core = module
    password = os.environ.get("ADMIN_PASSWORD", "")
    if len(password) < 12:
        print("admin: ADMIN_PASSWORD must be at least 12 characters; "
              "admin page not started", file=sys.stderr)
        return
    sys.stdout = _Tee(sys.stdout)
    sys.stderr = _Tee(sys.stderr)
    port = int(os.environ.get("ADMIN_PORT") or 8080)
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"admin: listening on port {port}")
