"""Track one flight: Martin types a flight number (BA2490, BAW2490, or a registration like G-EUPT)
and the home server follows that plane: route, where it is along the way, height, speed and an
estimated arrival time. It draws a card for the Pixoo that stays current with the page closed.

Free sources, no account or key: adsbdb.com turns the flight number into the radio callsign and the
route (airports with their positions), and the community ADS-B feeds (airplanes.live, adsb.lol,
adsb.fi) say where that callsign is right now. There is no free schedule source, so the arrival time
is worked out from distance left and ground speed, and delays against the timetable aren't known.
Standard library only.
"""
import json
import re
import threading
import time
import urllib.parse
from pathlib import Path

from flights import (BG, DIM, FG, MUTED, S, Canvas, _get_json, _hash_colour, _mix, big_width, cut,
                     distance_nm, draw_header, small_width, text)

POLL_AIR = 15        # seconds between checks while the plane is flying
POLL_WAIT = 60       # before it takes off, or after it has landed
PUSH_EVERY = 30      # refresh the Pixoo at most this often (the device takes about a second a frame)
LOST_AFTER = 30 * 60 # no signal for this long mid-flight: stop guessing

FEEDS = (  # (name, url, path word for callsign, for registration)
    ("airplanes.live", "https://api.airplanes.live/v2/{kind}/{q}", "callsign", "reg"),
    ("adsb.lol", "https://api.adsb.lol/v2/{kind}/{q}", "callsign", "reg"),
    ("adsb.fi", "https://opendata.adsb.fi/api/v2/{kind}/{q}", "callsign", "registration"),
)

# Airline IATA -> ICAO, for when adsbdb can't be asked. adsbdb's airline lookup covers the rest.
IATA_ICAO = {
    "BA": "BAW", "U2": "EZY", "EC": "EJU", "DS": "EZS", "FR": "RYR", "RK": "RUK", "LH": "DLH", "AF": "AFR",
    "KL": "KLM", "IB": "IBE", "I2": "IBS", "VY": "VLG", "UX": "AEA", "EI": "EIN", "TP": "TAP", "LX": "SWR",
    "OS": "AUA", "SN": "BEL", "SK": "SAS", "AY": "FIN", "AZ": "ITY", "LO": "LOT", "TK": "THY", "W6": "WZZ",
    "W9": "WUK", "LS": "EXS", "VS": "VIR", "BY": "TOM", "EW": "EWG", "A3": "AEE", "DY": "NOZ", "D8": "NSZ",
    "AA": "AAL", "UA": "UAL", "DL": "DAL", "AC": "ACA", "EK": "UAE", "QR": "QTR", "EY": "ETD", "SQ": "SIA",
    "CX": "CPA", "QF": "QFA", "LA": "LAN", "JJ": "TAM", "AR": "ARG", "G3": "GLO", "AD": "AZU", "AV": "AVA",
    "CM": "CMP", "AM": "AMX", "JL": "JAL", "NH": "ANA", "ET": "ETH", "SA": "SAA", "MS": "MSR",
    "AT": "RAM", "B6": "JBU", "WN": "SWA", "AS": "ASA", "HV": "TRA", "TO": "TVF", "V7": "VOE", "PC": "PGT",
    "LG": "LGL", "BT": "BTI", "OU": "CTN", "JU": "ASL", "FI": "ICE", "WK": "EDW", "2L": "OAW", "XQ": "SXS",
}

PLANE_R = ['01000', '01100', '11111', '01100', '01000']  # a tiny plane flying right, for the progress bar
MINT, SKY, PINK, GOLD = (124, 240, 197), (143, 211, 255), (255, 143, 199), (255, 211, 107)


def parse(q):
    """What the user typed -> (kind, value). kind: iata (airline, number), icao (callsign), reg."""
    raw = str(q or "").strip().upper()
    s = re.sub(r"\s+", "", raw)
    if not s:
        raise ValueError("Type a flight number, like BA2490")
    m = re.fullmatch(r"([A-Z0-9]{2})(\d{1,4}[A-Z]?)", s)
    if m and not m.group(1).isdigit():
        return "iata", (m.group(1), m.group(2).lstrip("0") or "0")
    m = re.fullmatch(r"([A-Z]{3})(\d{1,4}[A-Z]{0,2}|\d[A-Z0-9]{1,4})", s)
    if m:
        num = m.group(2)
        return "icao", m.group(1) + (num.lstrip("0") or "0" if num.isdigit() else num)
    if re.fullmatch(r"[A-Z0-9]{1,3}-[A-Z0-9]{2,5}|N\d{1,5}[A-Z]{0,2}", s):
        return "reg", s
    raise ValueError(f"{raw} doesn't look like a flight number (BA2490), a callsign (BAW2490) "
                     "or a registration (G-EUPT)")


def _clock(t):
    return time.strftime("%H:%M", time.localtime(t))


def _span(minutes):
    minutes = max(0, round(minutes))
    return f"{minutes // 60}H {minutes % 60:02d}" if minutes >= 60 else f"{minutes} MIN"


def _airport(a):
    if not a:
        return None
    return {"iata": a.get("iata_code"), "icao": a.get("icao_code"), "city": a.get("municipality"),
            "name": a.get("name"), "lat": a.get("latitude"), "lon": a.get("longitude")}


def _where(a):
    try:
        return float(a["latitude"]), float(a["longitude"])
    except (KeyError, TypeError, ValueError):
        return None


# ---- the card ---------------------------------------------------------------------------------
def render(st, airline, logo):
    """st: FlightWatch.status() without the frame."""
    c = Canvas()
    r = st.get("route") or {}
    brand = (logo[1] if logo and logo[1] else None) or _hash_colour(airline.get("icao") or st["name"][:3])
    draw_header(c, st["name"], airline, logo, brand, (st.get("plane") or {}).get("type"))

    o, d = r.get("origin") or {}, r.get("destination") or {}
    if o.get("iata") and d.get("iata"):
        # city names on top, then how far is left (or the whole trip before take-off and after landing)
        left, right = text(o.get("city") or o.get("name")), text(d.get("city") or d.get("name"))
        if small_width(left) + small_width(right) > 58:
            left, right = cut(left, 29), cut(right, 29)
        c.small(left, 1, 23, FG)
        c.small(right, 63, 23, FG, align='right')
        km, label = None, "KM TO GO"
        if st["state"] in ("air", "lost", "ground") and st.get("remaining_nm") is not None:
            km = st["remaining_nm"] * 1.852
        else:
            try:
                km = distance_nm(float(o["lat"]), float(o["lon"]), float(d["lat"]), float(d["lon"])) * 1.852
                label = "KM FLIGHT"
            except (KeyError, TypeError, ValueError):
                km = None
        if km is not None:
            num = str(round(km))
            w = big_width(num) + 3 + small_width(label)
            x = c.fancy(num, 32 - w // 2, 30, '#FFFFFF', '#8FD3FF')
            c.small(label, x + 3, 32, MUTED)
        else:
            c.small(f"{o['iata']} > {d['iata']}", 32, 32, MUTED, align='center')
    else:
        sub = st.get("callsign") or st.get("reg") or ""
        if sub and sub != st["name"] and big_width(sub) <= 62:
            c.fancy(sub, 32, 23, '#FFFFFF', '#8FD3FF', align='center')
        c.small("ROUTE UNKNOWN", 32, 33, MUTED, align='center')

    # progress bar: origin dot, line, destination dot, the plane where it is
    state, prog = st["state"], st.get("progress")
    if prog is None:
        prog = 1.0 if state == "landed" else 0.0
    x0, x1, y = 3, 60, 43
    px = round(x0 + (x1 - x0) * prog)
    c.rect(x0, y, x1 - x0 + 1, 1, DIM)
    c.rect(x0, y, max(0, px - x0), 1, MINT)
    c.rect(x0 - 1, y - 1, 2, 3, MINT)
    c.rect(x1, y - 1, 2, 3, MINT if state == "landed" else MUTED)
    if state != "landed":
        for j, row in enumerate(PLANE_R):
            for i, v in enumerate(row):
                if v == '1':
                    c.put(min(px, x1 - 4) - 2 + i, y - 2 + j, PINK if state in ("air", "lost") else MUTED)

    p = st.get("plane") or {}
    if state in ("air", "lost"):
        if state == "lost":
            c.small(f"LAST SEEN {_clock(st['seen_at'])}", 32, 48, GOLD, align='center')
        else:
            alt = p.get("alt")
            c.small("--" if alt is None else f"{alt} FT", 1, 48, MINT)
            if p.get("speed") is not None:
                c.small(f"{p['speed']} KT", 63, 48, SKY, align='right')
        if st.get("eta"):  # landing time, then how long from now: 16:22   IN 44 MIN
            x = c.fancy(_clock(st["eta"]), 1, 55, '#FFFFFF', '#FFD36B')
            left = "IN " + _span((st["eta"] - time.time()) / 60)
            if x + 3 + small_width(left) <= 64:
                c.small(left, 63, 57, MUTED, align='right')
        elif st.get("remaining_nm") is not None:
            c.small(f"{round(st['remaining_nm'])} NM TO GO", 32, 57, MUTED, align='center')
    elif state == "landed":
        c.fancy("LANDED", 32, 47, '#E9FFF6', '#7CF0C5', align='center')
        if st.get("landed_at"):
            c.small(f"AT {_clock(st['landed_at'])}", 32, 58, MUTED, align='center')
    elif state == "ground":
        c.small("ON THE GROUND", 32, 49, FG, align='center')
        c.small(f"AT {o['iata']}" if o.get("iata") else "WAITING TO FLY", 32, 57, MUTED, align='center')
    elif state == "error":
        c.small("NO FLIGHT DATA", 32, 49, (255, 122, 114), align='center')
        c.small("RETRYING", 32, 57, MUTED, align='center')
    else:  # waiting: not seen yet
        c.small("NOT FLYING YET", 32, 49, FG, align='center')
        c.small("CHECKS EACH MIN", 32, 57, MUTED, align='center')
    return c.b64()


# ---- the tracker ------------------------------------------------------------------------------
class FlightWatch:
    def __init__(self, pixoo, shows, data_dir, nearby):
        """nearby: the closest-plane FlightTracker, which shares the display and the logo cache."""
        self.pixoo, self.shows, self.nearby = pixoo, shows, nearby
        nearby.other = self
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        self.file = Path(data_dir) / "flight_watch.json"
        self.config = {"flight": "", "showing": False}
        self.trip = {}  # what we know about this trip; kept on disk so a restart remembers a landing
        try:
            saved = json.loads(self.file.read_text())
            self.config.update(saved.get("config") or {})
            self.trip = saved.get("trip") or {}
        except (OSError, ValueError):
            pass
        self.info = None  # resolve() result for config["flight"]
        self.info_at = 0.0
        self.plane, self.state, self.frame = None, "waiting", None
        self.feed, self.error, self.updated = None, None, None
        self.pushed, self.pushed_at = None, 0.0
        self.watch_at = 0.0
        self.lock = threading.Lock()
        self.wake = threading.Event()
        threading.Thread(target=self._run, name="flight-watch", daemon=True).start()

    # -- control (from the web server)
    def save(self):
        self.file.write_text(json.dumps({"config": self.config, "trip": self.trip}))

    def configure(self, msg):
        if "flight" in msg:
            q = str(msg["flight"] or "").strip().upper()
            if q:
                parse(q)  # raises a readable error for nonsense
            if re.sub(r"\s+", "", q) != re.sub(r"\s+", "", self.config["flight"]):
                with self.lock:
                    self.config["flight"] = q
                    self.info, self.info_at, self.trip, self.plane = None, 0.0, {}, None
                    self.state, self.frame, self.updated, self.error = "waiting", None, None, None
                    self.pushed = None
        self.save()
        self.wake.set()

    def show(self, msg):
        if msg:
            self.configure(msg)
        if not self.config["flight"]:
            raise ValueError("Type a flight number first")
        self.nearby.stop()
        self.shows.stop()
        self.config["showing"] = True
        self.pushed = None
        self.save()
        self.wake.set()

    def stop(self):
        if self.config["showing"]:
            self.config["showing"] = False
            self.save()

    def page_drew(self):
        self.stop()

    def name(self):
        return re.sub(r"\s+", "", self.config["flight"]) or "FLIGHT"

    def status(self):
        self.watch_at = time.time()
        if self.config["flight"] and (self.updated is None or time.time() - self.updated > POLL_AIR):
            self.wake.set()
        st = self._facts()
        st["frame"] = self.frame
        return st

    def _facts(self):
        info, trip, p = self.info or {}, self.trip, self.plane
        route = info.get("route") or {}
        return {
            "config": self.config, "showing": self.config["showing"], "name": self.name(),
            "callsign": info.get("callsign"), "reg": info.get("reg"),
            "airline": (info.get("airline") or {}).get("name"),
            "route": {"origin": _airport(route.get("origin")), "destination": _airport(route.get("destination"))}
            if route else None,
            "state": self.state, "plane": p, "progress": trip.get("progress"),
            "remaining_nm": trip.get("remaining_nm"), "eta": trip.get("eta") if self.state in ("air", "lost") else None,
            "landed_at": trip.get("landed_at"), "seen_at": trip.get("seen_at"),
            "feed": self.feed, "error": self.error, "updated": self.updated,
        }

    # -- lookups
    def _adsbdb_route(self, callsign):
        """(route or None, reached adsbdb)."""
        try:
            data = _get_json("https://api.adsbdb.com/v0/callsign/" + urllib.parse.quote(callsign))
        except (OSError, ValueError):
            return None, False
        resp = data.get("response")
        return (resp.get("flightroute") if isinstance(resp, dict) else None), True

    def _adsbdb_airline(self, code):
        try:
            data = _get_json("https://api.adsbdb.com/v0/airline/" + urllib.parse.quote(code))
        except (OSError, ValueError):
            return None
        resp = data.get("response")
        if isinstance(resp, list):
            return next((a for a in resp if a.get("icao")), None)
        return None

    def resolve(self, q):
        """The flight number -> callsign (or registration), route and airline."""
        kind, val = parse(q)
        info = {"callsign": None, "reg": None, "route": None, "airline": None, "complete": True}
        if kind == "reg":
            info["reg"] = val
            return info
        if kind == "iata":
            iata, num = val
            route, ok = self._adsbdb_route(iata + num)
            icao = (route or {}).get("callsign_icao")
            airline = (route or {}).get("airline")
            if not icao:
                code = IATA_ICAO.get(iata)
                if not code:
                    airline = airline or self._adsbdb_airline(iata)
                    code = (airline or {}).get("icao")
                icao = code + num if code else None
            if not route and icao:
                route, ok2 = self._adsbdb_route(icao)
                ok = ok or ok2
            info["callsign"] = icao
            info["complete"] = ok
            if not icao:
                raise ValueError(f"Can't tell which airline {iata} is. Try the callsign instead, like BAW2490.")
        else:
            route, ok = self._adsbdb_route(val)
            info["callsign"], info["complete"] = val, ok
            airline = None
        info["route"] = route
        airline = (route or {}).get("airline") or airline
        if not airline and info["callsign"] and info["callsign"][:3].isalpha():
            airline = {"icao": info["callsign"][:3]}
        info["airline"] = airline
        return info

    def _feed(self, kind_i, q):
        """Aircraft from the first feed that answers. kind_i: 2 = callsign, 3 = registration."""
        last = None
        for f in sorted(FEEDS, key=lambda f: f[0] != self.feed):
            try:
                data = _get_json(f[1].format(kind=f[kind_i], q=urllib.parse.quote(q)))
                self.feed = f[0]
                return data.get("ac") or data.get("aircraft") or []
            except (OSError, ValueError) as e:
                last = f"{f[0]}: {e}"
        raise OSError(last or "no feed")

    def _find(self, info):
        if info["callsign"]:
            ac = self._feed(2, info["callsign"])
            ac = [a for a in ac if (a.get("flight") or "").strip().upper() == info["callsign"]] or ac
        else:
            ac = self._feed(3, info["reg"])
        ac = [a for a in ac if a.get("lat") is not None and (a.get("seen_pos") or 0) < 120]
        if not ac:
            return None
        a = min(ac, key=lambda a: a.get("seen_pos") or 0)
        alt = a.get("alt_baro")
        ground = alt == "ground"
        if not isinstance(alt, (int, float)):
            alt = a.get("alt_geom") if not ground else 0
        return {"hex": a.get("hex"), "callsign": (a.get("flight") or "").strip(), "reg": a.get("r"),
                "type": a.get("t"), "desc": a.get("desc"), "lat": a["lat"], "lon": a["lon"],
                "alt": round(alt) if isinstance(alt, (int, float)) else None, "ground": ground,
                "speed": round(a["gs"]) if isinstance(a.get("gs"), (int, float)) else None,
                "track": a.get("track"), "vrate": a.get("baro_rate") or a.get("geom_rate"), "squawk": a.get("squawk")}

    # -- the loop
    def _update(self):
        now = time.time()
        if not self.info or (not self.info["complete"] and now - self.info_at > 120):
            try:
                self.info = self.resolve(self.config["flight"])
            except ValueError as e:
                self.error, self.state = str(e), "error"
                return
            self.info_at = now
        info, trip = self.info, self.trip
        route = info.get("route") or {}
        org, dst = _where(route.get("origin")), _where(route.get("destination"))
        try:
            p = self._find(info)
            self.error = None
        except OSError as e:
            self.error = str(e)
            if self.state == "waiting":
                self.state = "error"
            return
        self.updated = now
        if p:
            on_ground = p["ground"] or (p["alt"] is not None and p["alt"] < 200 and (p["speed"] or 0) < 60)
            if trip.get("landed_at") and not on_ground and now - trip["landed_at"] > 3 * 3600:
                trip.clear()  # the same flight number, flying again on another day
            self.plane = p
            trip["seen_at"] = now
            d_to = distance_nm(p["lat"], p["lon"], *dst) if dst else None
            d_from = distance_nm(p["lat"], p["lon"], *org) if org else None
            trip["remaining_nm"] = round(d_to, 1) if d_to is not None else None
            if d_to is not None and d_from is not None and d_to + d_from > 0:
                trip["progress"] = round(d_from / (d_to + d_from), 3)
            if trip.get("landed_at"):
                self.state = "landed"
            elif on_ground:
                near_dst = d_to is not None and d_to < 15
                if trip.get("airborne") and (near_dst or d_to is None):
                    trip["landed_at"] = now
                    self.state = "landed"
                else:
                    self.state = "ground"
            else:
                trip["airborne"] = True
                self.state = "air"
                if d_to is not None and (p["speed"] or 0) > 80:
                    trip["eta"] = now + d_to / p["speed"] * 3600
        else:
            last = self.plane or {}
            seen = trip.get("seen_at")
            if trip.get("landed_at"):
                self.state = "landed"
            elif trip.get("airborne") and seen:
                low_near = (last.get("alt") or 99999) < 4000 and (trip.get("remaining_nm") or 999) < 30
                if low_near:
                    trip["landed_at"] = seen
                    self.state = "landed"
                elif now - seen < LOST_AFTER:
                    self.state = "lost"
                else:
                    self.state = "lost" if trip.get("eta") and trip["eta"] > now else "waiting"
            else:
                self.state = "waiting"
        self.save()

    def _draw(self):
        info = self.info or {}
        airline = info.get("airline") or {}
        try:
            logo = self.nearby._logo(airline) if airline else None
        except Exception:
            logo = None
        self.frame = render(self._facts(), airline, logo)

    def _push(self):
        if not self.frame or self.frame == self.pushed:
            return
        if self.pushed is not None and time.time() - self.pushed_at < PUSH_EVERY:
            return
        frame = self.frame
        if self.pixoo.play([frame], 1000):
            self.pushed, self.pushed_at = frame, time.time()

    def _interval(self):
        return POLL_AIR if self.state in ("air", "lost", "ground") else POLL_WAIT

    def _wanted(self):
        return bool(self.config["flight"]) and (self.config["showing"] or time.time() - self.watch_at < 90)

    def _run(self):
        while True:
            self.wake.wait(self._interval())
            self.wake.clear()
            try:
                with self.lock:
                    if not self._wanted():
                        continue
                    self._update()
                    self._draw()
                    if self.config["showing"]:
                        self._push()
            except OSError as e:
                self.error = f"Pixoo unreachable: {e}"
            except Exception as e:  # keep tracking whatever happens
                self.error = str(e)
