"""Form-based settings editor for the admin page (see admin.py).

render() turns a raw config dict (as in config.json) into an HTML form
with checkboxes and fields; parse() turns the posted form back into a raw
config dict. Keys the form does not know about are kept.
"""

import copy
import html

WEEKDAYS_SV = ["måndag", "tisdag", "onsdag", "torsdag", "fredag", "lördag", "söndag"]
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday",
            "saturday", "sunday"]

# Kinds of contract/listing, shown under "Typ av bostad".
TYPE_LABELS = [
    ("Vanlig", "Vanlig hyresrätt"),
    ("Internko", "Internbyteskön"),
    ("Korttid", "Korttidskontrakt"),
    ("BostadSnabbt", "Bostad snabbt"),
    ("Bostadssnabben", "Bostadssnabben"),
    ("Nyproduktion", "Nyproduktion"),
    ("Hyresradhus", "Hyresradhus"),
    ("Familjelagenhet", "Familjelägenhet"),
    ("Kollektivbostad", "Kollektivbostad"),
    ("Ungdom", "Ungdomsbostad"),
    ("KompisUngdom", "Kompisbostad (ungdom)"),
    ("Student", "Studentbostad"),
    ("Studentlagenhet", "Studentlägenhet"),
    ("Studentkorridor", "Studentkorridor"),
    ("Senior", "Seniorbostad"),
]

# Flags that can be required, shown under "Måste ha".
REQUIRE_LABELS = [
    ("Balkong", "Balkong"),
    ("Hiss", "Hiss"),
    ("Nyproduktion", "Nyproduktion"),
    ("BehallerKotid", "Behåller kötiden"),
    ("KortKotid", "Kort kötid (enligt Bostadsförmedlingen)"),
]

RANGES = [
    ("rooms", "Antal rum", "rum", "any"),
    ("size", "Yta", "m²", "1"),
    ("rent", "Hyra", "kr/mån", "1"),
    ("floor", "Våning", "", "1"),
]

STYLE = """
.q{border-left:4px solid #1d3b53}
fieldset{border:1px solid #e3e3df;border-radius:5px;margin:0 0 .8em;padding:.5em .9em .7em;min-width:0}
legend{font-weight:600;padding:0 .3em}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(13em,1fr));gap:.1em .8em;margin:.3em 0}
label.chk,label.whole{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
label.whole{font-weight:600;grid-column:1/-1}
.prio{display:grid;grid-template-columns:repeat(auto-fill,minmax(17em,1fr));gap:.2em 1em}
.prio label{display:flex;justify-content:space-between;gap:.5em;align-items:center}
.modes label{margin-right:1.2em}
.row{display:flex;flex-wrap:wrap;gap:.5em 1.5em;align-items:center;margin:.3em 0}
.row label{display:flex;flex-wrap:wrap;align-items:center;gap:.25em .4em;min-width:0;max-width:100%}
input[type=number]{width:6.5em}
input[type=text],input[type=email],input[type=date],input[type=time],select{font:inherit;padding:.2em;max-width:100%;box-sizing:border-box}
input.wide{flex:1 1 18em;width:18em;min-width:0}
.row>input.wide{flex:0 1 24em}
@media (max-width:600px){
 fieldset{padding:.4em .6em .6em}
 .row{gap:.4em .8em}
 .row label{flex:1 1 100%}
 input.wide,.row>input.wide{flex:1 1 100%;width:100%}
 select{width:100%}
 .prio{grid-template-columns:1fr}
 .prio label{flex-wrap:nowrap}.prio select{width:auto}
}
details{margin:.15em 0}summary{cursor:pointer}
.hint{color:#777;font-size:13px;margin:.2em 0}
.n{color:#999;font-size:12px}
.del{color:#b42318}
"""


def esc(value):
    """HTML-escape a value."""
    return html.escape("" if value is None else str(value), quote=True)


def _v(value):
    """Format a number for an input value."""
    if value is None:
        return ""
    return f"{value:g}" if isinstance(value, float) else str(value)


def chk(name, value, checked, label, count=None, attrs="", cls="chk"):
    """Return a checkbox with a label."""
    n = f' <span class="n">({count})</span>' if count is not None else ""
    return (f'<label class="{cls}" title="{esc(label)}"><input type="checkbox" name="{name}" '
            f'value="{esc(value)}"{" checked" if checked else ""} {attrs}> {esc(label)}{n}</label>')


def radio(name, value, current, label):
    """Return a radio button with a label."""
    return (f'<label><input type="radio" name="{name}" value="{esc(value)}"'
            f'{" checked" if value == current else ""}> {esc(label)}</label>')


def num(name, value, step="1", placeholder=""):
    """Return a number field."""
    return (f'<input type="number" name="{name}" value="{esc(_v(value))}" step="{step}" '
            f'min="0" placeholder="{esc(placeholder)}">')


def list_mode(query, kind):
    """Return (mode, names) for an include/exclude pair."""
    if query.get(f"include_{kind}") is not None:
        return "include", list(query[f"include_{kind}"])
    if query.get(f"exclude_{kind}") is not None:
        return "exclude", list(query[f"exclude_{kind}"])
    return "all", []


def modes(name, mode, what):
    """Return the all/only/except radio buttons for a list filter."""
    return (f'<div class="modes" data-modes="{name}">'
            + radio(name, "all", mode, f"Alla {what}")
            + radio(name, "include", mode, "Bara de markerade")
            + radio(name, "exclude", mode, "Alla utom de markerade")
            + "</div>")


def render_query(i, query, places, has_destination):
    """Return the form section for one query."""
    p = f"q{i}"
    out = [f'<div class="card q"><input type="hidden" name="{p}_id" value="{esc(query.get("id"))}">']
    out.append(f'<h2>Sökning: {esc(query.get("name") or "Ny sökning")}</h2>')
    notify = query.get("notify", "instant")
    out.append(f'''<div class="row"><label>Namn <input type="text" class="wide" name="{p}_name"
value="{esc(query.get("name", ""))}"></label></div>
<div class="row">Meddela: {radio(f"{p}_notify", "instant", notify, "Direkt med mejl")}
{radio(f"{p}_notify", "daily", notify, "I den dagliga sammanfattningen")}
{radio(f"{p}_notify", "digest", notify, "I veckosammanfattningen")}</div>
<p class="hint"><b>Direkt</b>: ett mejl så fort nya annonser hittas (för det du verkligen vill ha).
<b>Daglig</b> och <b>vecko</b>: nya annonser samlas och skickas i ett mejl vid tiden du anger under Allmänt
(bra för bredare sökningar). Annonser som redan mejlats direkt tas inte med igen, och annonser som hunnit
gå ut tas bort innan sammanfattningen skickas.</p>''')

    # -- Where -------------------------------------------------------------
    by_muni = places["by_muni"]
    m_mode, m_names = list_mode(query, "municipalities")
    munis = list(by_muni) + [m for m in m_names if m not in by_muni]
    boxes = "".join(
        chk(f"{p}_municipalities", m, m in m_names, m, places["muni_count"].get(m, 0))
        for m in munis
    )
    out.append(f'<fieldset><legend>Kommuner</legend>{modes(f"{p}_municipalities_mode", m_mode, "kommuner")}'
               f'<div class="grid">{boxes}</div>'
               f'<p class="hint">Siffran är antalet annonser just nu. "Bara de markerade" = sök bara i dessa kommuner; '
               f'"Alla utom" = hoppa över dem. Kommuner och stadsdelar gäller båda: en annons måste klara båda filtren.</p>'
               f'</fieldset>')

    d_mode, d_names = list_mode(query, "districts")
    known = {d for ds in by_muni.values() for d in ds}
    groups = []
    for muni, districts in by_muni.items():
        whole = muni in d_names
        selected = [d for d in districts if d in d_names]
        # "Hela kommunen" stores the municipality name, which matches all
        # its districts, also ones that get listings later.
        boxes = chk(f"{p}_districts", muni, whole, f"Hela {muni}",
                    places["muni_count"].get(muni, 0), "data-whole", "whole")
        boxes += "".join(
            chk(f"{p}_districts", d, whole or d in d_names, d, n,
                "data-district" + (" disabled" if whole else ""))
            for d, n in districts.items()
        )
        open_ = " open" if whole or selected else ""
        state = (" – hela kommunen" if whole
                 else f" – {len(selected)} markerade" if selected else "")
        groups.append(f'<details{open_}><summary>{esc(muni)}{state}</summary>'
                      f'<div class="grid">{boxes}</div></details>')
    extra = [d for d in d_names if d not in known and d not in by_muni]
    out.append(f'''<fieldset><legend>Stadsdelar</legend>{modes(f"{p}_districts_mode", d_mode, "stadsdelar")}
<p class="hint">Alla stadsdelar där Bostadsförmedlingen har förmedlat lägenheter sedan 2017, grupperade per kommun
(klicka för att fälla ut). Siffran är antalet annonser just nu; (0) betyder inga i dag, men bevakningen gäller ändå.
"Hela …" tar med kommunens alla stadsdelar, även helt nya. Saknas en stadsdel kan du skriva den i fältet längst ner
(stavning som på bostad.stockholm.se).</p>
{"".join(groups)}
<div class="row"><label>Fler stadsdelar (kommaseparerade)
<input type="text" class="wide" name="{p}_districts_extra" value="{esc(", ".join(extra))}"></label></div>
</fieldset>''')

    # -- The apartment -----------------------------------------------------
    rows = []
    for field, label, unit, step in RANGES:
        limits = query.get(field) or {}
        rows.append(f'<div class="row"><span style="min-width:6em">{label}</span>'
                    f'<label>från {num(f"{p}_{field}_min", limits.get("min"), step)}</label>'
                    f'<label>till {num(f"{p}_{field}_max", limits.get("max"), step)} {unit}</label></div>')
    required = set(query.get("require") or [])
    req_labels = REQUIRE_LABELS + [(r, r) for r in sorted(required)
                                   if r not in dict(REQUIRE_LABELS)]
    req = "".join(chk(f"{p}_require", f, f in required, label) for f, label in req_labels)
    out.append(f'''<fieldset><legend>Bostaden</legend>{"".join(rows)}
<p class="hint">Tomt fält = ingen gräns. Våning 0 är bottenvåningen, så "från 1" hoppar över den.
För nyproduktion med flera lägenheter i samma annons räcker det att någon av dem passar.</p>
<div class="row"><strong>Måste ha:</strong></div><div class="grid">{req}</div>
<p class="hint">Alla markerade måste finnas. "Behåller kötiden": du får ha kvar din kötid om du tackar ja.</p></fieldset>''')

    t_mode, t_names = list_mode(query, "types")
    type_labels = TYPE_LABELS + [(t, t) for t in t_names if t not in dict(TYPE_LABELS)]
    boxes = "".join(chk(f"{p}_types", f, f in t_names, label, places["type_count"].get(f, 0))
                    for f, label in type_labels)
    out.append(f'''<fieldset><legend>Typ av bostad</legend>{modes(f"{p}_types_mode", t_mode, "typer")}
<div class="grid">{boxes}</div>
<p class="hint">En annons kan ha flera typer, till exempel både vanlig hyresrätt och Bostad snabbt.
"Bara de markerade" tar med annonser som har minst en av typerna; "Alla utom" hoppar över annonser som har
någon av dem. Vanligt val: "Alla utom" student, ungdom och senior om du inte kvalificerar för dem.</p></fieldset>''')

    # -- Queue ---------------------------------------------------------------
    hist = query.get("queue_history") or ""
    top = query.get("queue_top") or ""
    hist_opts = "".join(
        f'<option value="{v}"{" selected" if v == hist else ""}>{esc(t)}</option>'
        for v, t in (("", "Visa alla"),
                     ("q1", "Bara där jag har viss chans (minst var fjärde gick till kortare kötid än min)"),
                     ("q3", "Bara där jag har god chans (minst tre av fyra gick till kortare kötid än min)"))
    )
    top_opts = "".join(
        f'<option value="{v}"{" selected" if str(v) == str(top) else ""}>{esc(t)}</option>'
        for v, t in (("", "Kolla inte"), (1, "Jag skulle vara nr 1"),
                     (2, "Jag skulle vara bland de 2 första"),
                     (3, "Jag skulle vara bland de 3 första"))
    )
    out.append(f'''<fieldset><legend>Kötid</legend>
<div class="row"><label>Enligt förra årets förmedlingar <select name="{p}_queue_history">{hist_opts}</select></label></div>
<div class="row"><label>Enligt dem som anmält intresse just nu <select name="{p}_queue_top">{top_opts}</select></label></div>
<p class="hint">Kräver att din kötid är ifylld under Allmänt.<br>
<b>Förra årets förmedlingar</b>: varje annons visar hur lång kötid de hade som fick liknande lägenheter
i området det senaste året. "Viss chans" = minst var fjärde fick den med kortare kötid än du har nu.<br>
<b>Just nu</b>: annonssidan visar de tre längsta kötiderna bland dem som anmält intresse. Kollas en gång,
när annonsen är ny; tidigt under annonsperioden har ofta få anmält sig, så du kan hamna längre ner senare.
Annonser där det inte går att se släpps igenom.</p></fieldset>''')

    # -- Location ------------------------------------------------------------
    hint = ('<p class="hint">Mäts till adressen under Allmänt. Restiden är kortaste resan med SL '
            '(inklusive promenad) för att vara framme vid angiven tid en vardag; den kollas bara för nya '
            'annonser. Annonser där ingen resa hittas släpps igenom. Mejlen visar alltid avstånd, '
            'restid och kartlänkar.</p>' if has_destination else
            '<p class="hint">Fyll i en adress under Allmänt för att använda de här.</p>')
    out.append(f'''<fieldset><legend>Läge</legend>
<div class="row"><label>Högst {num(f"{p}_max_distance_km", query.get("max_distance_km"), "any")} km fågelvägen</label>
<label>Högst {num(f"{p}_max_travel_minutes", query.get("max_travel_minutes"))} minuter kollektivt</label></div>{hint}
</fieldset>''')

    level_of = {}
    for n, tier in enumerate(query.get("area_tiers") or []):
        for name in tier:
            level_of.setdefault(name, n + 1)
    areas = relevant_areas(query, places)
    areas += [n for n in level_of if n not in areas]
    selects = "".join(
        f'<label>{esc(name)} <select name="{p}_prio">'
        + "".join(
            f'<option value="{f"{lvl}:{esc(name)}" if lvl else ""}"'
            f'{" selected" if level_of.get(name, 0) == lvl else ""}>{text}</option>'
            for lvl, text in PRIO_LEVELS
        )
        + "</select></label>"
        for name in areas
    )
    out.append(f'''<fieldset><legend>Prioritering i mejlen</legend>
<div class="prio">{selects or '<span class="muted">Inga områden valda.</span>'}</div>
<p class="hint">Bestämmer bara ordningen i mejlen: annonser i områden med prioritet 1 kommer först, sedan 2
och 3, sist Normal. Inom samma nivå sorteras efter hur god chans du har i kön och sedan hyra. Utesluter inget.
Listan visar de områden sökningen gäller och uppdateras när du förhandsgranskar eller sparar.</p></fieldset>''')

    out.append(f'<div class="row"><label class="del"><input type="checkbox" name="{p}_delete" value="1"> '
               f'Ta bort den här sökningen när jag sparar</label></div></div>')
    return "".join(out)


PRIO_LEVELS = [(0, "Normal"), (1, "1 – högst"), (2, "2 – hög"), (3, "3 – lite högre")]


def relevant_areas(query, places):
    """Return the municipalities (and chosen districts) a query covers."""
    by_muni = places["by_muni"]
    m_mode, m_names = list_mode(query, "municipalities")
    d_mode, d_names = list_mode(query, "districts")
    if m_mode == "include":
        munis = list(m_names)
    elif m_mode == "exclude":
        munis = [m for m in by_muni if m not in m_names]
    else:
        munis = list(by_muni)
    districts = []
    if d_mode == "include":
        # Only the municipalities the chosen districts are in.
        chosen_munis = [n for n in d_names if n in by_muni]
        districts = [n for n in d_names if n not in by_muni]
        in_munis = {m for m, ds in by_muni.items() if any(d in ds for d in districts)}
        munis = [m for m in munis if m in chosen_munis or m in in_munis]
    return munis + [d for d in districts if d not in munis]


LOGIN_TEXT = {
    "ok": "fungerar",
    "expired": "har gått ut – klistra in en ny",
    "unknown": "sparad, inte kontrollerad än (sker vid nästa körning)",
}


def internal_fieldset(raw, login):
    """Return the settings for the internal exchange queue."""
    internal = raw.get("internal_queue") or {}
    if login.get("cookies"):
        state = LOGIN_TEXT.get(login.get("status"), "sparad")
        last = f", senast fungerande {esc(login['last_ok'].replace('T', ' '))}" if login.get("last_ok") else ""
        login_line = (f'<p>Inloggning: <b>{esc(state)}</b> (sparad {esc(str(login.get("saved", "")).replace("T", " "))}{last}).</p>'
                      + chk("forget_login", "1", False, "Glöm den sparade inloggningen när jag sparar"))
    else:
        login_line = '<p>Inloggning: <b>ingen sparad</b>.</p>'
    return f'''<fieldset id="internal"><legend>Internbyteskön</legend>
{chk("internal_enabled", "1", internal.get("enabled", False), "Bevaka även internbyteskön (kräver inloggning, se nedan)")}
<div class="row"><label>Din kötid i internbyteskön från <input type="date" name="internal_queue_start" value="{esc(internal.get("queue_start") or "")}"></label></div>
<p class="hint">Internbyteskön är för dig som redan hyr av Svenska Bostäder, Familjebostäder, Stockholmshem,
Stadsholmen eller Micasa. Annonserna syns bara för inloggade, så bf-notify behöver en inloggning från dig.
Kötiden står på Mina sidor ("Interna byteskön sedan") och används för chansen på internannonser.</p>
{login_line}
<div class="row"><label>Ny inloggning (cookie) <input type="password" class="wide" name="login_cookie" autocomplete="off" placeholder="klistra in här"></label></div>
<details><summary>Så hämtar du cookien (på datorn)</summary><ol class="hint">
<li>Logga in på bostad.stockholm.se med BankID i Chrome, Edge, Firefox eller Safari.</li>
<li>Öppna utvecklarverktygen (Cmd+Alt+I på Mac, F12 på Windows) och välj fliken <b>Nätverk</b>/<b>Network</b>.</li>
<li>Ladda om sidan och klicka på första raden (bostad.stockholm.se).</li>
<li>Under <b>Request Headers</b>: kopiera hela värdet efter <b>Cookie:</b> och klistra in här. Spara.</li>
</ol></details>
<p class="hint">Inloggningen ger tillgång till dina Mina sidor. Den sparas bara på servern, visas aldrig och används bara
för att läsa annonslistan. Den förnyas när bf-notify kollar varje timme; går den ändå ut får du ett mejl och
bevakningen fortsätter med de vanliga annonserna. Bocka ur rutan ovan för att stänga av utan att glömma inloggningen.</p>
</fieldset>'''


def render(raw, places, env_queue_start=None, env_email_to=None, interval=None, login=None):
    """Return the form (without the <form> tag) for a raw config dict."""
    dest = raw.get("destination") or {}
    digest = raw.get("digest") or {}
    weekday = str(digest.get("weekday", "sunday")).lower()
    day_opts = "".join(
        f'<option value="{d}"{" selected" if d == weekday else ""}>{s}</option>'
        for d, s in zip(WEEKDAYS, WEEKDAYS_SV)
    )
    env_note = (f'<p class="hint">Kötiden sätts av miljövariabeln BF_QUEUE_START '
                f'({esc(env_queue_start)}) och går före fältet.</p>' if env_queue_start else "")
    email_to = raw.get("email_to") or []
    if isinstance(email_to, str):
        email_to = [email_to]
    email_fields = "".join(
        f'<input type="email" class="wide" name="email_to" value="{esc(a)}" '
        f'placeholder="namn@exempel.se">'
        for a in list(email_to) + ["", ""]
    )
    env_to = (f" Om alla fält är tomma används adressen i .env ({esc(env_email_to)})."
              if env_email_to else " Minst en adress behövs.")
    queries = raw.get("queries") or []
    every = ("varje timme" if not interval or interval == 60
             else f"var {interval:g}:e minut" if interval < 60
             else f"var {interval / 60:g}:e timme")
    out = [f'<style>{STYLE}</style>',
           f'''<div class="card intro"><h1>Så fungerar bf-notify</h1>
<p>bf-notify kollar Bostadsförmedlingens lediga lägenheter {every} och mejlar dig om nya annonser
som passar dina sökningar. Varje annons mejlas bara en gång per sökning.</p>
<ul>
<li><b>Sökningar</b>: du kan ha flera, var och en med egna filter för område, storlek, hyra, typ, kötid och läge.</li>
<li><b>Direkt, dagligen eller veckovis</b>: välj per sökning om du vill få mejl direkt eller samlat.</li>
<li><b>Kötid</b>: med ditt kötidsdatum kan sökningen sålla bort annonser där du saknar chans, och mejlen
visar hur din kötid står sig.</li>
<li><b>Läge</b>: med en adress får mejlen avstånd, restid med SL och kartlänkar, och du kan sätta gränser.</li>
<li><b>Förhandsgranska</b> visar vad varje sökning skulle hitta just nu, utan att spara. Ändringar gäller
från nästa kontroll; "Spara och kör nu" kör direkt.</li>
</ul>
<p class="hint">Hur det har gått syns under Status och Logg. Den råa inställningsfilen finns under Avancerat.</p></div>''',
           f'<input type="hidden" name="qcount" value="{len(queries)}">',
           f'''<div class="card"><h1>Allmänt</h1>
<fieldset><legend>Du</legend>
<div class="row"><label>Kötid från <input type="date" name="queue_start" value="{esc(raw.get("queue_start") or "")}"></label></div>
<p class="hint">Datumet din kötid räknas från (står på Mina sidor hos Bostadsförmedlingen).</p>{env_note}
</fieldset>
<fieldset><legend>Adress att mäta avstånd och restid till</legend>
<div class="row"><label>Namn <input type="text" name="dest_name" value="{esc(dest.get("name") or "")}" placeholder="Jobbet"></label>
<label>Adress <input type="text" class="wide" name="dest_address" value="{esc(dest.get("address") or "")}" placeholder="Sveavägen 44, Stockholm"></label>
<label>Framme kl. <input type="time" name="dest_arrive_by" value="{esc(dest.get("arrive_by") or "08:30")}"></label></div>
<p class="hint">T.ex. jobbet eller skolan. Används för avstånd och restid i mejlen och för filtren under
"Läge". Lämna tomt om du inte vill mäta avstånd.</p></fieldset>
<fieldset><legend>Mejlen skickas till</legend>
<div class="row">{email_fields}</div>
<p class="hint">En adress per fält. Spara för att få fler tomma fält.{env_to}</p>
</fieldset>
<fieldset><legend>Sammanfattningar</legend>
<div class="row"><label>Daglig sammanfattning skickas varje dag från kl.
<input type="number" name="daily_hour" min="0" max="23" value="{esc((raw.get("daily") or {}).get("hour", 18))}"></label></div>
<div class="row"><label>Veckosammanfattning skickas <select name="digest_weekday">{day_opts}</select></label>
<label>från kl. <input type="number" name="digest_hour" min="0" max="23" value="{esc(digest.get("hour", 17))}"></label></div>
<p class="hint">Gäller sökningar där du valt daglig eller veckovis sammanfattning. Skickas vid första kontrollen
efter klockslaget, och bara om det finns något nytt.</p>
</fieldset>
{internal_fieldset(raw, login or {})}
<fieldset><legend>Övrigt</legend>
{chk("skip_incomplete", "1", raw.get("skip_incomplete", True), "Hoppa över annonser som saknar hyra, yta eller rum")}
{chk("notify_existing_on_first_run", "1", raw.get("notify_existing_on_first_run", False), "Mejla även befintliga annonser när en ny sökning körs första gången")}
<p class="hint">Nybyggda hus som annonseras som en grupp saknar exakt hyra och yta men har ett spann, och räknas
inte som ofullständiga. Utan den andra rutan börjar en ny sökning med att bara notera det som redan finns, så att du
bara får mejl om annonser som dyker upp efter det.</p>
</fieldset></div>''']
    for i, query in enumerate(queries):
        out.append(render_query(i, query, places, bool(dest.get("address") or dest.get("lat"))))
    return "".join(out)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def _first(form, key, default=""):
    """Return the first value of a form field."""
    values = form.get(key)
    return values[0].strip() if values else default


def _number(form, key, label, errors, kind=float):
    """Parse an optional number field; record an error if it is invalid."""
    text = _first(form, key).replace(",", ".")
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        errors.append(f"{label}: '{text}' är inte ett tal")
        return None
    if value < 0:
        errors.append(f"{label}: får inte vara negativt")
        return None
    return int(value) if kind is int or value.is_integer() else value


def _names(text):
    """Split a comma-separated list of names."""
    return [n.strip() for n in text.split(",") if n.strip()]


def new_query(raw):
    """Return a new, empty query with a free id."""
    ids = {str(q.get("id")) for q in raw.get("queries") or []}
    n = 1
    while str(n) in ids:
        n += 1
    return {"id": n, "name": "Ny sökning", "notify": "instant"}


def parse(form, base, places=None):
    """Build a raw config dict from the posted form.

    base is the saved config; keys the form does not handle are kept.
    places (as for render) lets a whole municipality replace its
    districts. Returns (raw, errors).
    """
    by_muni = (places or {}).get("by_muni", {})
    raw = copy.deepcopy(base)
    errors = []

    queue_start = _first(form, "queue_start")
    if queue_start:
        raw["queue_start"] = queue_start
    else:
        raw.pop("queue_start", None)

    address = _first(form, "dest_address")
    if address:
        old = base.get("destination") or {}
        dest = {"name": _first(form, "dest_name") or "Adressen", "address": address,
                "arrive_by": _first(form, "dest_arrive_by") or "08:30"}
        if old.get("address") == address and old.get("lat") is not None:
            dest["lat"], dest["lon"] = old["lat"], old["lon"]
        raw["destination"] = dest
    else:
        raw.pop("destination", None)

    hour = _number(form, "digest_hour", "Veckosammanfattningens klockslag", errors, int)
    raw["digest"] = {"weekday": _first(form, "digest_weekday") or "sunday",
                     "hour": 17 if hour is None else hour}
    daily_hour = _number(form, "daily_hour", "Dagliga sammanfattningens klockslag", errors, int)
    raw["daily"] = {"hour": 18 if daily_hour is None else daily_hour}
    for h in (hour, daily_hour):
        if h is not None and h > 23:
            errors.append("Klockslag måste vara 0–23")
    email_to = list(dict.fromkeys(a.strip() for a in form.get("email_to", []) if a.strip()))
    if email_to:
        raw["email_to"] = email_to
    else:
        raw.pop("email_to", None)
    internal = {"enabled": bool(form.get("internal_enabled"))}
    start = _first(form, "internal_queue_start")
    if start:
        internal["queue_start"] = start
    raw["internal_queue"] = internal
    raw["skip_incomplete"] = bool(form.get("skip_incomplete"))
    raw["notify_existing_on_first_run"] = bool(form.get("notify_existing_on_first_run"))

    old_queries = {str(q.get("id")): q for q in base.get("queries") or []}
    queries = []
    try:
        count = int(_first(form, "qcount") or 0)
    except ValueError:
        count = 0
    for i in range(count):
        p = f"q{i}"
        qid_text = _first(form, f"{p}_id")
        if not qid_text or form.get(f"{p}_delete"):
            continue
        query = copy.deepcopy(old_queries.get(qid_text, {}))
        query["id"] = int(qid_text) if qid_text.isdigit() else qid_text
        name = _first(form, f"{p}_name") or f"Sökning {qid_text}"
        query["name"] = name
        query["notify"] = _first(form, f"{p}_notify") or "instant"
        label = f"Sökningen '{name}'"

        for kind in ("municipalities", "districts", "types"):
            values = list(dict.fromkeys(form.get(f"{p}_{kind}", [])))
            if kind == "districts":
                values += [d for d in _names(_first(form, f"{p}_districts_extra"))
                           if d not in values]
                # A whole municipality covers its districts.
                covered = {d for m in values if m in by_muni for d in by_muni[m]}
                values = [v for v in values if v in by_muni or v not in covered]
            mode = _first(form, f"{p}_{kind}_mode") or "all"
            query.pop(f"include_{kind}", None)
            query.pop(f"exclude_{kind}", None)
            if mode in ("include", "exclude"):
                if not values:
                    what = {"municipalities": "kommun", "districts": "stadsdel",
                            "types": "typ"}[kind]
                    errors.append(f"{label}: markera minst en {what} eller välj 'Alla'")
                query[f"{mode}_{kind}"] = values

        for field, flabel, _, _ in RANGES:
            low = _number(form, f"{p}_{field}_min", f"{label}, {flabel} från", errors)
            high = _number(form, f"{p}_{field}_max", f"{label}, {flabel} till", errors)
            if low is not None and high is not None and low > high:
                errors.append(f"{label}: {flabel} 'från' är större än 'till'")
            if low is None and high is None:
                query.pop(field, None)
            else:
                query[field] = {"min": low, "max": high}

        require = list(dict.fromkeys(form.get(f"{p}_require", [])))
        _set(query, "require", require or None)
        _set(query, "queue_history", _first(form, f"{p}_queue_history") or None)
        top = _first(form, f"{p}_queue_top")
        _set(query, "queue_top", int(top) if top.isdigit() else None)
        _set(query, "max_distance_km",
             _number(form, f"{p}_max_distance_km", f"{label}, avstånd", errors))
        _set(query, "max_travel_minutes",
             _number(form, f"{p}_max_travel_minutes", f"{label}, restid", errors, int))

        levels = {}
        for value in form.get(f"{p}_prio", []):
            level, _, name = value.partition(":")
            if level.isdigit() and name:
                levels.setdefault(int(level), []).append(name)
        tiers = [levels.get(n, []) for n in range(1, max(levels, default=0) + 1)]
        _set(query, "area_tiers", tiers or None)
        queries.append(query)

    raw["queries"] = queries
    if not queries:
        errors.append("Det måste finnas minst en sökning")
    return raw, errors


def _set(query, key, value):
    """Set a key, or remove it when the value is None."""
    if value is None:
        query.pop(key, None)
    else:
        query[key] = value
