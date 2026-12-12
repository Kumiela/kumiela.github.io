#!/usr/bin/env python3
"""Odświeża data/woda.json: dane z kolektora Kumiela/kumiela-dane (Hydrowskaz + IMGW)
oraz z API IMGW (zero wodowskazu, temperatura wody, ostrzeżenia).
Uruchamiane z GitHub Actions (patrz .github/workflows/woda.yml)."""
import json, os, random, re, sys, unicodedata, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

WAW = ZoneInfo('Europe/Warsaw')
UTC = timezone.utc
RAW = 'https://raw.githubusercontent.com/Kumiela/kumiela-dane/main/dane/'
API = 'https://danepubliczne.imgw.pl/api/data/'
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WODA = os.path.join(ROOT, 'data', 'woda.json')
KOM = os.path.join(ROOT, 'automat', 'komentarze.json')
ARCH = os.path.join(ROOT, 'archiwum')
MAXH = 60
LOG = []


def log(msg):
    LOG.append(msg)
    print(msg)


def fetch_json(url, bust=False):
    if bust:
        url += ('&' if '?' in url else '?') + 't=%d' % random.randint(1, 10**9)
    for _ in range(2):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'kumiela-woda/1.0'})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode('utf-8'))
        except Exception as e:  # noqa
            log('BŁĄD pobierania %s: %s' % (url.split('?')[0], e))
    return None


# ---------- czas ----------
def parse_iso(s):
    if not s:
        return None
    s = str(s).strip().replace('Z', '+00:00')
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=WAW)


def local_to_iso(s):
    """'2026-12-12 02:00[:00]' (czas lokalny Europe/Warsaw) -> ISO z offsetem."""
    try:
        d = datetime.fromisoformat(str(s).strip().replace(' ', 'T'))
    except ValueError:
        return None
    return d.replace(tzinfo=WAW).isoformat(timespec='seconds')


def utc_to_iso(s):
    """'2026-12-12 02:00:00' (UTC) -> '2026-12-12T02:00:00Z'."""
    try:
        d = datetime.fromisoformat(str(s).strip().replace(' ', 'T').replace('Z', ''))
    except ValueError:
        return None
    return d.strftime('%Y-%m-%dT%H:%M:%SZ')


def num(x):
    try:
        v = float(str(x).replace(',', '.'))
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def inrange(v, lo, hi):
    return v is not None and lo <= v <= hi


def norm(s):
    return unicodedata.normalize('NFC', s or '').strip().lower()


def as_int(v):
    return int(round(v)) if v is not None else None


# ---------- historia ----------
def push_hist(lst, t, *vals):
    """Dopisuje [t, *vals], jeśli chwila t różni się od ostatniego wpisu."""
    dt = parse_iso(t)
    if lst:
        last = parse_iso(lst[-1][0])
        if last and dt and last == dt:
            return
    lst.append([t, *vals])
    del lst[:-MAXH]


def hist_points(st):
    out = []
    for e in st.get('historia') or []:
        d = parse_iso(e[0])
        if d is not None and isinstance(e[1], (int, float)):
            out.append((d, e[1]))
    out.sort(key=lambda p: p[0])
    return out


def change(st, hours):
    """(zmiana, godziny między odczytami) względem odczytu najbliższego 'hours' wstecz."""
    pts = hist_points(st)
    if len(pts) < 2:
        return None
    t1, v1 = pts[-1]
    target = t1 - timedelta(hours=hours)
    tol = timedelta(hours=max(2, hours * 0.25))
    cand = [p for p in pts[:-1] if abs(p[0] - target) <= tol]
    if not cand:
        return None
    t0, v0 = min(cand, key=lambda p: abs(p[0] - target))
    return v1 - v0, int(round((t1 - t0).total_seconds() / 3600))


# ---------- zakresy kontroli sensowności ----------
RANGE = {}
for _i in ('imgw-154190060', 'imgw-154190080', 'imgw-154190050', 'imgw-154190090',
           'hw-dojazdowa', 'hw-mostunii', 'hw-piaski'):
    RANGE[_i] = (300, 800)
for _i in ('hw-goplanica', 'hw-marymoncka', 'hw-gornoslaska', 'hw-jaszczurczego', 'hw-babica'):
    RANGE[_i] = (0, 400)
LUSTRO = {'hw-goplanica': (100, 130), 'hw-jaszczurczego': (0, 15)}

HW_MAP = {'127': 'hw-goplanica', '132': 'hw-marymoncka', '133': 'hw-gornoslaska',
          '338': 'hw-jaszczurczego', '137': 'hw-babica', '139': 'hw-dojazdowa',
          '130': 'hw-mostunii', '136': 'hw-piaski'}
IMGW_MAP = {'154190060': 'imgw-154190060', '154190080': 'imgw-154190080',
            '154190050': 'imgw-154190050', '154190090': 'imgw-154190090'}


def set_level(st, value, czas):
    lo, hi = RANGE[st['id']]
    if not inrange(value, lo, hi):
        log('odrzucono odczyt %s = %r (poza zakresem)' % (st['id'], value))
        return False
    new, old = parse_iso(czas), parse_iso(st.get('czas'))
    if new is None or (old is not None and new < old):
        return False
    st['wartosc'] = as_int(value)
    st['czas'] = czas
    st.setdefault('historia', [])
    push_hist(st['historia'], czas, as_int(value))
    return True


# ---------- aktualizacja danych ----------
def update_numbers(d, now):
    stale = []
    stations = {s['id']: s for s in d['stacje']}
    pog = d.setdefault('pogoda', {})
    imgw_updated = False

    lg = fetch_json(RAW + 'log.json', bust=True)
    gh_ok = False
    if lg and lg.get('pobrano'):
        age = now - parse_iso(lg['pobrano'])
        gh_ok = age <= timedelta(hours=3)
        if not gh_ok:
            log('kolektor nieaktualny: ostatnie pobranie %s' % lg['pobrano'])
        if age > timedelta(hours=6):
            stale.append('kolektor na GitHubie od ponad 6 h nie ma nowych danych')
    else:
        stale.append('nie udało się odczytać dziennika kolektora na GitHubie')

    # --- Hydrowskaz ---
    if gh_ok:
        hw = fetch_json(RAW + 'hydrowskaz.json', bust=True)
        stat = (hw or {}).get('Stations') or {}
        for key, sid in HW_MAP.items():
            st, rec = stations.get(sid), stat.get(key)
            if not st or not rec:
                continue
            wms = wkier = wcz = None
            for s in rec.get('sensory', []):
                nm = norm(s.get('czujnik'))
                v = num(s.get('value'))
                cz = local_to_iso(s.get('czas'))
                if cz is None or v is None:
                    continue
                if nm == 'poziom wody':
                    set_level(st, v * 100, cz)
                elif nm.startswith('poziom wody w m n.p.m'):
                    lo, hi = LUSTRO.get(sid, (None, None))
                    if lo is not None and inrange(v, lo, hi):
                        st['lustro_npm'] = round(v, 2)
                elif sid == 'hw-piaski' and nm == 'prędkość wiatru' and inrange(v, 0, 50):
                    wms, wcz = round(v, 2), cz
                elif sid == 'hw-piaski' and nm == 'kierunek wiatru' and inrange(v, 0, 360):
                    wkier = round(v, 1)
            if sid == 'hw-piaski' and wms is not None and wkier is not None:
                st['wiatr_ms'], st['wiatr_kier'] = wms, wkier
                st.setdefault('historia_wiatr', [])
                push_hist(st['historia_wiatr'], wcz, wms, wkier)
        uj = stat.get('135')
        if uj:
            ms = kier = cz = None
            for s in uj.get('sensory', []):
                nm = norm(s.get('czujnik'))
                if nm == 'prędkość wiatru':
                    ms, cz = num(s.get('value')), local_to_iso(s.get('czas'))
                elif nm == 'kierunek wiatru':
                    kier = num(s.get('value'))
            if inrange(ms, 0, 50) and inrange(kier, 0, 360) and cz:
                if parse_iso(cz) >= (parse_iso(pog.get('wiatr_czas')) or parse_iso(cz)):
                    pog.update(wiatr_ms=round(ms, 2), wiatr_kier=round(kier, 1), wiatr_czas=cz,
                               wiatr_zrodlo='Hydrowskaz (Ujście)')
                    pog.setdefault('historia_wiatr', [])
                    push_hist(pog['historia_wiatr'], cz, pog['wiatr_ms'], pog['wiatr_kier'])
        # opad nad Goplanicą
        op = fetch_json(RAW + 'opad_hydrowskaz.json', bust=True)
        g = (op or {}).get('127')
        if g:
            for src, dst, hi in (('opad_24h', 'opad_wys', 200), ('opad_6h', 'opad_wys_6h', 200)):
                v = num(g.get(src))
                if inrange(v, 0, hi):
                    pog[dst] = round(v, 2)
                else:
                    pog.pop(dst, None)
            if g.get('czas'):
                pog['opad_wys_czas'] = g['czas']
            if pog.get('opad_wys_6h') is not None and g.get('czas'):
                pog.setdefault('historia_opad_wys', [])
                push_hist(pog['historia_opad_wys'], g['czas'], pog['opad_wys_6h'])

    # --- IMGW: kolektor ---
    imgw_gh = fetch_json(RAW + 'imgw.json', bust=True) if gh_ok else None
    # --- IMGW: API (zero wodowskazu, temp. wody, zapasowo stan) ---
    for iid, sid in IMGW_MAP.items():
        st = stations[sid]
        api = fetch_json(API + 'hydro/id/' + iid)
        if isinstance(api, list):  # API IMGW zwraca listę z jednym obiektem
            api = api[0] if api else None
        if not isinstance(api, dict):
            api = None
        rec = ((imgw_gh or {}).get('hydro') or {}).get(iid)
        if rec and rec.get('czas') and num(rec.get('stan_cm')) is not None:
            cz = rec['czas']
            if cz.count(':') == 1:
                cz = cz.replace('Z', ':00Z')
            if set_level(st, num(rec['stan_cm']), cz):
                imgw_updated = True
            for k, f in (('ostrz', 'ostrz'), ('alarm', 'alarm')):
                v = num(rec.get(f))
                if v is not None:
                    st[k] = as_int(v)
        elif api:
            v, cz = num(api.get('stan_wody')), utc_to_iso(api.get('stan_wody_data_pomiaru'))
            if cz and set_level(st, v, cz):
                imgw_updated = True
            for k, f in (('ostrz', 'stan_ostrzegawczy'), ('alarm', 'stan_alarmowy')):
                v = num(api.get(f))
                if v is not None:
                    st[k] = as_int(v)
        if api:
            z = num(api.get('rzedna_zerawodowskazu'))
            if inrange(z, -10, 0):
                st['zero_npm'] = z
            tw = num(api.get('temperatura_wody'))
            tc = utc_to_iso(api.get('temperatura_wody_data_pomiaru'))
            tcd = parse_iso(tc)
            if tw is not None and tcd and now - tcd < timedelta(hours=48) and -5 <= tw <= 40:
                st['temp_wody'], st['temp_wody_czas'] = tw, tc
            else:
                st['temp_wody'] = None
                st['temp_wody_czas'] = None

    # --- IMGW meteo (miasto) ---
    if imgw_gh:
        m = imgw_gh.get('meteo') or {}
        o24, o6, o1 = num(m.get('opad_24h')), num(m.get('opad_6h')), num(m.get('opad_1h'))
        cz = m.get('opad_czas')
        if cz and inrange(o24, 0, 200) and inrange(o6, 0, 200):
            if cz.count(':') == 1:
                cz = cz.replace('Z', ':00Z')
            pog['opad'], pog['opad_6h'], pog['czas'] = o24, o6, cz
            if inrange(o1, 0, 200):
                pog['opad_1h'] = o1
            pog.setdefault('historia_opad', [])
            push_hist(pog['historia_opad'], cz, o6)
        t = num(m.get('temp_powietrza'))
        if inrange(t, -40, 45) and m.get('temp_powietrza_czas'):
            pog['temp'], pog['temp_czas'] = t, m['temp_powietrza_czas']

    if imgw_updated:
        d['aktualizacja'] = now.astimezone(WAW).isoformat(timespec='seconds')
    else:
        stale.append('nie udało się pobrać świeżych danych IMGW')
    return stale


# ---------- ostrzeżenia ----------
def cut(s, n=300):
    s = re.sub(r'\s+', ' ', s or '').strip()
    if len(s) <= n:
        return s
    return s[:n].rsplit(' ', 1)[0].rstrip(',;:') + '…'


HYDRO_RE = re.compile(r'Elbląg|Elbląsk|Zalew Wiślany|Żuław', re.I)


def update_warnings(d, now):
    prev = d.get('ostrzezenia') or []
    new, ok_any = [], False
    # meteo
    m = fetch_json(API + 'warningsmeteo')
    if m is None:
        new += [w for w in prev if w.get('rodzaj') == 'meteo']
    else:
        ok_any = True
        if isinstance(m, list):
            for w in m:
                if {'2861', '2804'} & set(w.get('teryt') or []):
                    new.append({'rodzaj': 'meteo', 'nazwa': w.get('nazwa_zdarzenia'),
                                'stopien': int(num(w.get('stopien')) or 1),
                                'od': local_to_iso(w.get('obowiazuje_od')),
                                'do': local_to_iso(w.get('obowiazuje_do')),
                                'tresc': cut(w.get('tresc')),
                                'opublikowano': local_to_iso(w.get('opublikowano'))})
    # hydro
    h = fetch_json(API + 'warningshydro')
    if h is None:
        new += [w for w in prev if w.get('rodzaj') == 'hydro']
    else:
        ok_any = True
        if isinstance(h, list):
            for w in h:
                hit = any('warmińsko' in norm(a.get('wojewodztwo')) and HYDRO_RE.search(a.get('opis') or '')
                          for a in (w.get('obszary') or []))
                if hit:
                    st = w.get('stopień', w.get('stopien'))
                    new.append({'rodzaj': 'hydro', 'nazwa': w.get('zdarzenie'),
                                'stopien': int(num(st) or 1),
                                'od': local_to_iso(w.get('data_od')),
                                'do': local_to_iso(w.get('data_do')),
                                'tresc': cut(w.get('przebieg')),
                                'opublikowano': local_to_iso(w.get('opublikowano'))})
    new = [w for w in new if w.get('od') and w.get('do')]
    d['ostrzezenia'] = new
    if ok_any:
        d['ostrzezenia_sprawdzono'] = now.astimezone(WAW).isoformat(timespec='seconds')
    return ok_any


# ---------- komentarz ----------
def active_hydro(d, now):
    for w in d.get('ostrzezenia') or []:
        if w.get('rodzaj') == 'hydro':
            do = parse_iso(w.get('do'))
            if do is None or do > now:
                return True
    return False


def build_comment(d, kom, now):
    S = {s['id']: s for s in d['stacje']}
    ref = kom['stacje']

    def v(key):
        st = S.get(ref[key]) if isinstance(ref[key], str) else None
        return st['wartosc'] if st and st.get('wartosc') is not None else None

    def czas(key):
        st = S.get(ref[key])
        return st.get('czas') if st else None

    pog = d.get('pogoda') or {}
    el, mary, gorn, jasz = v('elblag'), v('mary'), v('gorn'), v('jasz')
    gop, bab = v('goplanica'), v('babica')
    zalew = [S[i]['wartosc'] for i in ref['zalew'] if i in S and S[i].get('wartosc') is not None]

    def ch(key, h):
        st = S.get(ref[key]) if isinstance(ref[key], str) else None
        return change(st, h) if st else None

    def prev_val(key):
        pts = hist_points(S[ref[key]])
        return pts[-2][1] if len(pts) >= 2 else None

    hits = {}  # id -> (zmienne, stacja do stan_z)
    # A1
    if (el is not None and el >= 610) or any(z >= 630 for z in zalew):
        hits['A1'] = ({'elblag': el}, 'elblag')
    # A2
    hyd = active_hydro(d, now)
    if (el is not None and el >= 590) or any(z >= 590 for z in zalew) or hyd:
        hits['A2'] = ({'elblag': el, '_hyd': hyd}, 'elblag')
    # B1
    if (gorn is not None and gorn >= 95) or (jasz is not None and jasz >= 45) or (mary is not None and mary >= 175):
        hits['B1'] = ({'jasz': jasz, 'gorn': gorn, 'mary': mary}, 'gorn')
    # B2
    c12, c6 = ch('mary', 12), ch('mary', 6)
    cand = []
    if c12 and c12[0] >= 40:
        cand.append(c12)
    if c6 and c6[0] >= 25:
        cand.append(c6)
    if cand:
        z, g = max(cand, key=lambda c: c[0])
        hits['B2'] = ({'zmiana': as_int(z), 'godz': g}, 'mary')
    # B4
    if gorn is not None:
        pts = [p for p in hist_points(S[ref['gorn']]) if p[0] >= parse_iso(S[ref['gorn']]['czas']) - timedelta(hours=48)]
        jp = [p for p in hist_points(S[ref['jasz']]) if p[0] >= parse_iso(S[ref['jasz']]['czas']) - timedelta(hours=48)] if jasz is not None else []
        was_high = any(p[1] >= 95 for p in pts) or any(p[1] >= 45 for p in jp)
        peak = max((p[1] for p in pts), default=None)
        pv = prev_val('gorn')
        if was_high and peak is not None and peak - gorn >= 20 and pv is not None and gorn < pv:
            hits['B4'] = ({'peak': as_int(peak), 'gorn': gorn}, 'gorn')
    # B3
    if (gorn is not None and 75 <= gorn <= 94) or (jasz is not None and 30 <= jasz <= 44):
        hits['B3'] = ({'jasz': jasz}, 'jasz')
    # C1
    kier, ms = pog.get('wiatr_kier'), pog.get('wiatr_ms')
    pe = prev_val('elblag')
    cm12 = ch('mary', 12)
    if (el is not None and el >= 560 and pe is not None and el > pe and kier is not None and ms is not None
            and (kier >= 315 or kier <= 45) and ms >= 6 and cm12 is not None and abs(cm12[0]) < 10):
        hits['C1'] = ({}, 'elblag')
    # C2
    ce, cz_ = ch('elblag', 12), None
    if 'imgw-154190050' in S:
        cz_ = change(S['imgw-154190050'], 12)
    if (kier is not None and ms is not None and 135 <= kier <= 225 and ms >= 8
            and ce and cz_ and ce[0] <= -20 and cz_[0] <= -20):
        hits['C2'] = ({}, 'elblag')
    # D1
    cg = ch('goplanica', 48)
    if cg and cg[0] >= 20:
        hits['D1'] = ({'zmiana': as_int(cg[0])}, 'goplanica')
    # E1
    cb = ch('babica', 6)
    if cb and cb[0] >= 30:
        hits['E1'] = ({'zmiana': as_int(cb[0])}, 'babica')
    # F1
    if pog.get('temp') is not None and pog['temp'] <= -5:
        hits['F1'] = ({}, None)
    # F2
    if jasz is not None and jasz <= 8:
        tot = 0.0
        for e in pog.get('historia_opad') or []:
            t = parse_iso(e[0])
            if t and now - t <= timedelta(days=7) and isinstance(e[1], (int, float)):
                tot += e[1]
        if tot < 1:
            hits['F2'] = ({'jasz': jasz}, 'jasz')

    for entry in kom['lista']:
        h = hits.get(entry['id'])
        if not h:
            continue
        vars_, skey = h
        pl, de = entry['pl'], entry['de']
        if entry['id'] == 'A2' and not vars_.get('_hyd'):
            pl = 'Rzeka Elbląg ma {elblag} cm, powyżej stanu ostrzegawczego.'
            de = 'Der Elbląg-Fluss steht bei {elblag} cm, über dem Warnpegel.'
        try:
            pl = pl.format(**{k: x for k, x in vars_.items() if not k.startswith('_')})
            de = de.format(**{k: x for k, x in vars_.items() if not k.startswith('_')})
        except (KeyError, IndexError):
            continue
        if any(x is None for k, x in vars_.items() if not k.startswith('_')):
            continue
        stan = (pog.get('temp_czas') if skey is None else czas(skey))
        return {'id': entry['id'], 'pl': pl, 'de': de, 'stan_z': stan,
                'link': kom['link_imgw'] if entry.get('link') else None}
    return None


# ---------- powiadomienia (czyta je lekkie zadanie w Claude) ----------
RANK = {'A1': 3, 'A2': 2, 'B1': 1}


def warn_key(w):
    return (w.get('nazwa'), w.get('od'), w.get('opublikowano'))


def notifications(old, d, stale):
    msgs = []
    S = {s['id']: s for s in d['stacje']}
    new_id = (d.get('komentarz') or {}).get('id')
    old_id = (old.get('komentarz') or {}).get('id')
    if new_id in RANK and RANK[new_id] > RANK.get(old_id, 0):
        if new_id == 'B1':
            msgs.append('Kumiela: pełne koryto (B1). Górnośląska %s cm, przy szpitalu %s cm, Marymoncka %s cm.' % (
                S['hw-gornoslaska'].get('wartosc'), S['hw-jaszczurczego'].get('wartosc'), S['hw-marymoncka'].get('wartosc')))
        else:
            msgs.append('Rzeka Elbląg: %s (%s), %s cm.' % (
                'stan alarmowy' if new_id == 'A1' else 'stan ostrzegawczy', new_id,
                S['imgw-154190060'].get('wartosc')))
    oldkeys = {warn_key(w) for w in old.get('ostrzezenia') or [] if w.get('rodzaj') == 'hydro'}
    for w in d.get('ostrzezenia') or []:
        if w.get('rodzaj') == 'hydro' and warn_key(w) not in oldkeys:
            msgs.append('Nowe ostrzeżenie hydrologiczne IMGW dla Elbląga: %s, stopień %s, %s – %s.' % (
                w.get('nazwa'), w.get('stopien'), w.get('od', '')[:16].replace('T', ' '), w.get('do', '')[:16].replace('T', ' ')))
    if stale and not (old.get('powiadom') or {}).get('awaria'):
        msgs.append('Odświeżanie danych o wodzie: ' + '; '.join(stale) + '.')
    return msgs, bool(stale)


def archive(d, now):
    os.makedirs(ARCH, exist_ok=True)
    loc = now.astimezone(WAW)
    did = loc.strftime('%Y-%m-%dT%H-%M')
    path = os.path.join(ARCH, loc.strftime('%Y-%m') + '.jsonl')
    if os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            lines = f.read().splitlines()
        if lines and json.loads(lines[-1]).get('id') == did:
            return
    st = {}
    for s in d['stacje']:
        r = {'w': s.get('wartosc'), 't': s.get('czas')}
        for k in ('lustro_npm', 'wiatr_ms', 'wiatr_kier', 'temp_wody'):
            if s.get(k) is not None:
                r[k] = s[k]
        st[s['id']] = r
    keys = ('temp', 'temp_czas', 'opad', 'opad_6h', 'opad_1h', 'czas', 'opad_wys', 'opad_wys_6h',
            'opad_wys_czas', 'wiatr_ms', 'wiatr_kier', 'wiatr_czas', 'wiatr_zrodlo')
    rec = {'id': did, 'zapisano': d.get('aktualizacja'), 'stacje': st,
           'pogoda': {k: d['pogoda'][k] for k in keys if d['pogoda'].get(k) is not None},
           'ostrzezenia': len(d.get('ostrzezenia') or []),
           'komentarz': (d.get('komentarz') or {}).get('id')}
    with open(path, 'a', encoding='utf-8') as f:
        f.write(json.dumps(rec, ensure_ascii=False, separators=(',', ':')) + '\n')


def main():
    now = datetime.now(UTC)
    with open(WODA, encoding='utf-8') as f:
        d = json.load(f)
    old = json.loads(json.dumps(d))
    with open(KOM, encoding='utf-8') as f:
        kom = json.load(f)
    stale = update_numbers(d, now)
    update_warnings(d, now)
    d['komentarz'] = build_comment(d, kom, now)
    msgs, awaria = notifications(old, d, stale)
    d.pop('powiadom', None)
    if msgs or awaria:
        d['powiadom'] = {'czas': now.astimezone(WAW).isoformat(timespec='seconds'),
                         'wiadomosc': ' '.join(msgs), 'awaria': awaria}
    json.dumps(d)  # walidacja
    with open(WODA, 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False, separators=(',', ':'))
    archive(d, now)
    print('gotowe: komentarz=%s, ostrzeżeń=%d, powiadomienie=%s' % (
        (d['komentarz'] or {}).get('id'), len(d['ostrzezenia']), bool(msgs)))


if __name__ == '__main__':
    main()
