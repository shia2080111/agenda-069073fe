import urllib.request
import urllib.parse
import re
import json
import os
import time
from datetime import datetime, date, timedelta

ICS_URLS = os.environ["ICS_URLS"].split()
PUSHPLUS_TOKEN = ""
SNAPSHOT_FILE = "/tmp/calendar_snapshot.json"
BARK_KEY = ""

def fetch_ics(url, retries=3, delay=10):
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=20) as r:
                content = r.read().decode('utf-8')
            if 'END:VCALENDAR' not in content:
                raise ValueError('ICS 内容不完整（缺少 END:VCALENDAR）')
            return content
        except Exception as e:
            last_err = e
            print(f'[第{attempt}次] 抓取失败：{e}', flush=True)
            if attempt < retries:
                time.sleep(delay)
    raise RuntimeError(f'ICS 抓取失败（已重试 {retries} 次）：{last_err}')

def _parse_dt(s, tzid=None):
    s = s.strip()
    try:
        if 'T' in s:
            if s.endswith('Z'):
                return datetime.strptime(s, '%Y%m%dT%H%M%SZ') + timedelta(hours=8)
            dt = datetime.strptime(s[:15], '%Y%m%dT%H%M%S')
            if tzid and tzid not in ('Asia/Shanghai', 'Asia/Hong_Kong', 'Asia/Taipei', 'Asia/Chongqing'):
                try:
                    from zoneinfo import ZoneInfo
                    src = ZoneInfo(tzid)
                    cst = ZoneInfo('Asia/Shanghai')
                    dt = dt.replace(tzinfo=src).astimezone(cst).replace(tzinfo=None)
                except Exception:
                    pass
            return dt
        return datetime.strptime(s[:8], '%Y%m%d')
    except Exception:
        return None

def _get_field(name, raw):
    m = re.search(rf'{name}[^:\n]*:([^\n]+)', raw)
    return m.group(1).strip() if m else ''

def _get_tzid(name, raw):
    m = re.search(rf'{name};TZID=([^:]+):', raw)
    return m.group(1).strip() if m else None

def _check_rrule(dtstart, rrule_str, exdates, target_date):
    """Return True if target_date is a valid RRULE occurrence."""
    if not dtstart:
        return False
    parts = {}
    for p in rrule_str.split(';'):
        if '=' in p:
            k, v = p.split('=', 1)
            parts[k] = v
    if parts.get('FREQ') != 'WEEKLY':
        return False
    interval = int(parts.get('INTERVAL', 1))
    day_map = {'MO': 0, 'TU': 1, 'WE': 2, 'TH': 3, 'FR': 4, 'SA': 5, 'SU': 6}
    byday = parts.get('BYDAY', '')
    target_weekdays = set()
    for day in byday.split(','):
        m = re.match(r'[+-]?\d*([A-Z]{2})', day.strip())
        if m:
            wd = day_map.get(m.group(1))
            if wd is not None:
                target_weekdays.add(wd)
    if not target_weekdays:
        target_weekdays.add(dtstart.weekday())
    if target_date.weekday() not in target_weekdays:
        return False
    if target_date < dtstart.date():
        return False
    if target_date in exdates:
        return False
    until_str = parts.get('UNTIL', '')
    if until_str:
        until_dt = datetime.strptime(until_str, '%Y%m%dT%H%M%SZ') + timedelta(hours=8) \
                   if until_str.endswith('Z') else datetime.strptime(until_str[:8], '%Y%m%d')
        if target_date > until_dt.date():
            return False
    # Verify interval: weeks from dtstart's week to target_date's week
    start_mon = dtstart.date() - timedelta(days=dtstart.weekday())
    target_mon = target_date - timedelta(days=target_date.weekday())
    weeks_diff = (target_mon - start_mon).days // 7
    if weeks_diff < 0 or weeks_diff % interval != 0:
        return False
    return True

def _pretty_name(cn, email=''):
    name = (cn or '').strip()
    if not name or '@' in name:
        name = (name or email).split('@')[0]
        if '.' in name or '_' in name:
            name = ' '.join(w.capitalize() for w in re.split(r'[._]+', name) if w)
    return name

def _cn(params):
    cn = re.search(r'CN=("([^"]*)"|[^;:]*)', params)
    return (cn.group(2) if cn and cn.group(2) is not None else cn.group(1) if cn else '')

def get_organizer(raw):
    m = re.search(r'^ORGANIZER([^:\n]*):(?:mailto:)?([^\r\n]*)', raw, re.M | re.I)
    return _pretty_name(_cn(m.group(1)), m.group(2).strip()) if m else ''

def get_organizer_email(raw):
    m = re.search(r'^ORGANIZER[^:\n]*:(?:mailto:)?([^\r\n]*)', raw, re.M | re.I)
    return m.group(1).strip() if m and '@' in m.group(1) else ''

def get_attendees(raw):
    """[(姓名, 邮箱, 状态)]，状态：ACCEPTED/DECLINED/TENTATIVE/NEEDS-ACTION；跳过会议室等资源。"""
    out = []
    for m in re.finditer(r'^ATTENDEE([^:\n]*):(?:mailto:)?([^\r\n]*)', raw, re.M | re.I):
        params, email = m.group(1), m.group(2).strip()
        if re.search(r'CUTYPE=RESOURCE', params, re.I):
            continue
        st = re.search(r'PARTSTAT=([A-Z-]+)', params)
        out.append((_pretty_name(_cn(params), email), email, st.group(1) if st else 'NEEDS-ACTION'))
    return out

def parse_events(content, target_date):
    events_raw = re.split(r'BEGIN:VEVENT', content)
    all_raws = []
    for raw in events_raw[1:]:
        raw = 'BEGIN:VEVENT' + raw.split('END:VEVENT')[0]
        raw = re.sub(r'\r?\n[ \t]', '', raw)
        all_raws.append(raw)

    # Collect UIDs whose occurrence on target_date is overridden by a RECURRENCE-ID entry
    overridden_uids = set()
    for raw in all_raws:
        rec_id_str = _get_field('RECURRENCE-ID', raw)
        if rec_id_str:
            uid = _get_field('UID', raw)
            rec_dt = _parse_dt(rec_id_str, _get_tzid('RECURRENCE-ID', raw))
            if rec_dt and rec_dt.date() == target_date:
                overridden_uids.add(uid)

    found = []
    for raw in all_raws:
        if _get_field('STATUS', raw) == 'CANCELLED':
            continue

        summary  = _get_field('SUMMARY', raw)
        dtstart  = _get_field('DTSTART', raw)
        dtend    = _get_field('DTEND', raw)
        location = _get_field('LOCATION', raw)
        desc     = _get_field('DESCRIPTION', raw)
        rrule    = _get_field('RRULE', raw)
        uid      = _get_field('UID', raw)
        rec_id   = _get_field('RECURRENCE-ID', raw)

        start = _parse_dt(dtstart, _get_tzid('DTSTART', raw))
        end   = _parse_dt(dtend,   _get_tzid('DTEND', raw))

        if rrule and not rec_id:
            # Master recurring event — expand RRULE
            if uid in overridden_uids:
                continue  # This date's occurrence is replaced by a RECURRENCE-ID entry
            exdates = set()
            for em in re.finditer(r'EXDATE[^:\n]*:([^\n]+)', raw):
                ex_tzid = None
                tzm = re.search(r'TZID=([^:]+):', em.group(0))
                if tzm:
                    ex_tzid = tzm.group(1)
                for ex_str in em.group(1).split(','):
                    ex_dt = _parse_dt(ex_str.strip(), ex_tzid)
                    if ex_dt:
                        exdates.add(ex_dt.date())
            if not _check_rrule(start, rrule, exdates, target_date):
                continue
            duration = (end - start) if start and end else timedelta(hours=1)
            ev_start = datetime.combine(target_date, start.time())
            ev_end   = ev_start + duration
            found.append({'summary': summary, 'start': ev_start, 'end': ev_end,
                          'location': location, 'desc': desc,
                          'organizer': get_organizer(raw),
                          'organizer_email': get_organizer_email(raw),
                          'attendees': get_attendees(raw)})
        elif start and start.date() == target_date:
            found.append({'summary': summary, 'start': start, 'end': end,
                          'location': location, 'desc': desc,
                          'organizer': get_organizer(raw),
                          'organizer_email': get_organizer_email(raw),
                          'attendees': get_attendees(raw)})

    return sorted(found, key=lambda x: x['start'])

def format_meeting_id(mid):
    if mid.isdigit():
        return ' '.join(mid[i:i+3] for i in range(0, len(mid), 3))
    return mid

def clean_pwd(s):
    return re.sub(r'[()\\,，\]]+$', '', s).strip() if s else ''

def extract_meeting(desc, location):
    combined = desc + '\n' + location

    # Zoom
    zm = re.search(r'zoom\.us/j/(\d+)', combined)
    if zm:
        pwd = re.search(r'(?:密[碼码]|Passcode)[：:\s]+([^\s\\,\n<()]+)', combined, re.IGNORECASE)
        return 'Zoom', zm.group(1), clean_pwd(pwd.group(1)) if pwd else ''

    # Google Meet（优先检测，避免被 Teams 误判）
    gm = re.search(r'meet\.google\.com/([a-z]{3}-[a-z]{4}-[a-z]{3})', combined)
    if gm:
        pin = re.search(r'PIN\s*[碼码]?[：:\s]+(\d+)', combined)
        sip = re.search(r'(\d{10,})@video\.roche\.com', combined)
        meeting_id = sip.group(1) if sip else gm.group(1)
        return 'Google Meet', meeting_id, ''

    # Teams
    is_teams = ('teams.microsoft.com' in combined
                or 'Microsoft Teams' in combined
                or 'microsoft teams' in combined.lower())
    if is_teams:
        # 优先级1：編號（主会议 ID，10+ 位，用于入会）
        m_main = (re.search(r'編號[:\s]+(\d{10,})', combined)
                  or re.search(r'(?<![A-Za-z\d])ID[：:]\s*(\d{10,})', combined))
        # 优先级2：location 中的 会议号（连续数字）
        loc_tid = (re.search(r'会议号[：:\s]+(\d{8,})', location)
                   or re.search(r'会议[\s]ID[：:\s]+([\d\s]{8,})', location))
        # 优先级3：desc 中的 会议号/Meeting ID
        desc_tid = re.search(r'(?:会议号|会议[\s]ID|Meeting ID)[：:\s]+([\d][\d ]*\d)', desc, re.IGNORECASE)
        mid = m_main or loc_tid or desc_tid
        mid_str = re.sub(r'\s+', '', mid.group(1)).strip() if mid else ''
        loc_tpw = re.search(r'(?:验证码|密[码碼]|Passcode)[：:\s]+([^\s\\,\n<()]+)', location, re.IGNORECASE)
        desc_tpw = re.search(r'(?:验证码|密[码碼]|Passcode)[：:\s]+([^\s\\,\n<()]+)', desc, re.IGNORECASE)
        pwd = loc_tpw or desc_tpw
        return 'Teams', mid_str, clean_pwd(pwd.group(1)) if pwd else ''

    return '', '', ''

def extract_join_url(desc, location):
    combined = desc + '\n' + location
    m = (re.search(r'https://teams\.microsoft\.com/l/meetup-join/[^\s<>"\\]+', combined)
         or re.search(r'https://teams\.(?:microsoft|live)\.com/meet/[^\s<>"\\]+', combined)   # 新版 Teams 短链接
         or re.search(r'https://meet\.google\.com/[a-z]{3}-[a-z]{4}-[a-z]{3}', combined)
         or re.search(r'https://[\w.-]*zoom\.us/j/[^\s<>"\\]+', combined))
    return m.group(0).replace('&amp;', '&') if m else ''

def event_fingerprint(ev):
    mtype, mid, mpwd = extract_meeting(ev['desc'], ev['location'])
    return {
        'summary':  ev['summary'],
        'start':    ev['start'].strftime('%Y-%m-%d %H:%M') if ev['start'] else '',
        'end':      ev['end'].strftime('%H:%M') if ev['end'] else '',
        'mid':      mid,
        'location': extract_physical_location(ev['location']),
    }

def load_snapshot():
    try:
        with open(SNAPSHOT_FILE, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}

def save_snapshot(date_str, events):
    snap = load_snapshot()
    snap[date_str] = [event_fingerprint(e) for e in events]
    with open(SNAPSHOT_FILE, 'w', encoding='utf-8') as f:
        json.dump(snap, f, ensure_ascii=False, indent=2)

def detect_changes(old_list, new_events):
    new_list = [event_fingerprint(e) for e in new_events]
    old_map = {(e['summary'], e['start']): e for e in old_list}
    new_map = {(e['summary'], e['start']): e for e in new_list}
    changes = []
    for key, ev in new_map.items():
        if key not in old_map:
            changes.append(('added', ev, []))
    for key, ev in old_map.items():
        if key not in new_map:
            changes.append(('removed', ev, []))
    for key in old_map:
        if key in new_map:
            o, n = old_map[key], new_map[key]
            diffs = []
            if o['end'] != n['end']:
                diffs.append(f"时间：{o['start'][-5:]}—{o['end']} → {n['start'][-5:]}—{n['end']}")
            if o['mid'] != n['mid']:
                diffs.append(f"会议号：{o['mid'] or '无'} → {n['mid'] or '无'}")
            if o['location'] != n['location']:
                diffs.append(f"地点：{o['location'] or '无'} → {n['location'] or '无'}")
            if diffs:
                changes.append(('changed', n, diffs))
    return changes

def build_change_message(date_str, changes):
    d   = datetime.strptime(date_str, '%Y-%m-%d').date()
    wd  = ['周一','周二','周三','周四','周五','周六','周日'][d.weekday()]
    ds  = d.strftime('%Y年%m月%d日')
    lbl = '今天' if d == date.today() else '明天' if d == date.today() + timedelta(days=1) else ds
    lines = [f"## 📢 日历变更提醒\n{ds}（{wd} · {lbl}）\n\n---\n"]
    for ctype, ev, diffs in changes:
        if ctype == 'added':
            lines.append(f"➕ **新增会议**\n")
            lines.append(f"⏰ {ev['start'][-5:]} — {ev['end']}\n")
            lines.append(f"📋 {ev['summary']}\n")
            if ev['mid']:
                lines.append(f"🔢 会议号：{format_meeting_id(ev['mid'])}\n")
            if ev['location']:
                lines.append(f"📍 {ev['location']}\n")
        elif ctype == 'removed':
            lines.append(f"❌ **已取消**\n")
            lines.append(f"📋 {ev['summary']}（{ev['start'][-5:]}）\n")
        elif ctype == 'changed':
            lines.append(f"✏️ **会议变更**\n")
            lines.append(f"📋 {ev['summary']}\n")
            for diff in diffs:
                lines.append(f"　　{diff}\n")
        lines.append("\n---\n")
    return "Baisu Meeting Arrangement", '\n'.join(lines)

def extract_physical_location(loc):
    if not loc:
        return ''
    _url_kw = ('http://', 'https://', 'zoom.us', 'meet.google', 'teams.microsoft', 'webex.com')
    if any(k in loc.lower() for k in _url_kw):
        return ''
    cleaned = re.sub(r'(?i)microsoft\s*teams[\s会议]*', '', loc)
    cleaned = re.sub(r'(?i)teams[：:\s]+[\d\s]{6,}', '', cleaned)
    cleaned = re.sub(r'[Tt]eams[\s]*ID[：:\s]+[\d][\d\s]*', '', cleaned)
    cleaned = re.sub(r'(?i)(?:编号|ID)[：:\s]+[\d][\d\s]*', '', cleaned)
    cleaned = re.sub(r'(?i)(?:[Tt]eams[\s]+)?会议号[：:\s]+\d[\d\s]*', '', cleaned)
    cleaned = re.sub(r'(?i)(?:验证码|密[码碼]|Passcode|Password)[：:\s]+\S+', '', cleaned)
    cleaned = re.sub(r'(?i)meeting[\s]*id[：:\s]+[\d\s]+', '', cleaned)
    cleaned = re.sub(r'^[,，\\\s]+', '', cleaned).rstrip('\\, \xa0').strip()
    if not cleaned or re.match(r'^(?:microsoft\s+)?(?:teams?|zoom|google\s*meet)[\s会议]*$', cleaned, re.IGNORECASE):
        return ''
    return cleaned

def build_message(events, target_date):
    weekdays = ['周一','周二','周三','周四','周五','周六','周日']
    wd  = weekdays[target_date.weekday()]
    ds  = target_date.strftime('%Y年%m月%d日')
    title = f"Baisu Meeting Arrangement"

    if not events:
        desp = f"## {ds}（{wd}）\n\n✅ 明天没有会议，自由安排~"
        return title, desp

    lines = [f"## 📅 {ds}\n{wd} · 共 {len(events)} 个会议\n\n---\n"]

    for i, ev in enumerate(events, 1):
        s = ev['start'].strftime('%H:%M')
        e = ev['end'].strftime('%H:%M') if ev['end'] else '?'
        mtype, mid, mpwd = extract_meeting(ev['desc'], ev['location'])

        lines.append(f"⏰ 时间：{s} — {e}\n")
        lines.append(f"📋 名称：{ev['summary']}\n")

        loc = extract_physical_location(ev['location'])
        if loc:
            lines.append(f"📍 地点：{loc}\n")

        if mtype:
            lines.append(f"💻 平台：{mtype}\n")
        if mid:
            lines.append(f"🔢 会议号：{format_meeting_id(mid)}\n")
        if mpwd:
            label = 'PIN' if mtype == 'Google Meet' else '密码'
            lines.append(f"🔑 {label}：{mpwd}\n")

        lines.append("\n---\n")

    return title, '\n'.join(lines)

def send(title, desp, retries=3, delay=5):
    url  = "https://www.pushplus.plus/send"
    data = urllib.parse.urlencode({
        'token':    PUSHPLUS_TOKEN,
        'title':    title,
        'content':  desp,
        'template': 'markdown',
        'channel':  'wechat'
    }).encode('utf-8')
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, data=data, method='POST')
            with urllib.request.urlopen(req, timeout=15) as r:
                resp = r.read().decode('utf-8')
            result = json.loads(resp)
            if result.get('code') == 200:
                return resp
            raise ValueError(f'PushPlus 返回非200：{resp}')
        except Exception as e:
            last_err = e
            print(f'[第{attempt}次] 推送失败：{e}', flush=True)
            if attempt < retries:
                time.sleep(delay)
    raise RuntimeError(f'推送失败（已重试 {retries} 次）：{last_err}')

def send_bark(title, body, url, retries=3, delay=5):
    data = json.dumps({'title': title, 'body': body, 'url': url, 'group': '会议'}).encode('utf-8')
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(f"https://api.day.app/{BARK_KEY}", data=data,
                                         headers={'Content-Type': 'application/json; charset=utf-8'})
            with urllib.request.urlopen(req, timeout=15) as r:
                resp = r.read().decode('utf-8')
            if json.loads(resp).get('code') == 200:
                return resp
            raise ValueError(f'Bark 返回非200：{resp}')
        except Exception as e:
            last_err = e
            print(f'[第{attempt}次] Bark 推送失败：{e}', flush=True)
            if attempt < retries:
                time.sleep(delay)
    raise RuntimeError(f'Bark 推送失败（已重试 {retries} 次）：{last_err}')

def push_join_links(events, target_date):
    """每个线上会议单独推一条 Bark，点通知直接入会。倒序发送，使最早的会议显示在通知中心最上方。"""
    md = target_date.strftime('%m/%d')
    for ev in reversed(events):
        url = extract_join_url(ev['desc'], ev['location'])
        if not url:
            continue
        mtype, _, _ = extract_meeting(ev['desc'], ev['location'])
        s = ev['start'].strftime('%H:%M')
        e = ev['end'].strftime('%H:%M') if ev['end'] else '?'
        try:
            send_bark(f"{md} {s}-{e} {mtype or '入会'}", f"{ev['summary']}\n点击直接入会", url)
            print(f"Bark 已推送：{s} {ev['summary']}", flush=True)
        except Exception as ex:
            print(f'[警告] {ex}', flush=True)

def fetch_events(target):
    events, seen = [], set()
    for url in ICS_URLS:
        content = fetch_ics(url)
        for ev in parse_events(content, target):
            key = (ev['summary'], ev['start'])
            if key not in seen:
                seen.add(key)
                events.append(ev)
    events.sort(key=lambda x: x['start'])
    return events

if __name__ == '__main__':
    import sys
    debug = '--debug' in sys.argv

    target = date.today() if '--today' in sys.argv else date.today() + timedelta(days=1)
    print(f"正在读取 {target} 的日历...", flush=True)

    try:
        events = fetch_events(target)
    except Exception as e:
        msg = f'❌ 日历抓取失败：{e}'
        print(msg, flush=True)
        try:
            send('日历推送失败', msg)
        except Exception:
            pass
        sys.exit(1)

    if debug:
        for ev in events:
            print(f"\n=== [{ev['summary']}] ===")
            print(f"--- LOCATION ---\n{repr(ev['location'])}")
            print(f"--- DESCRIPTION ---\n{repr(ev['desc'])}")
        sys.exit(0)

    title, desp = build_message(events, target)
    print("=== 消息预览 ===", flush=True)
    print(desp, flush=True)
    print("=== 发送中 ===", flush=True)
    try:
        result = send(title, desp)
        print(f"结果: {result}", flush=True)
    except Exception as e:
        print(f'推送最终失败：{e}', flush=True)
        sys.exit(1)

    # push_join_links(events, target)  # Bark 已停用（2026-10-21 用户要求）

    try:
        import agenda_page
        agenda_page.publish()
        print('日程网页已更新', flush=True)
    except Exception as e:
        print(f'[警告] 日程网页更新失败（不影响推送）：{e}', flush=True)

    try:
        save_snapshot(target.strftime('%Y-%m-%d'), events)
    except Exception as e:
        print(f'[警告] snapshot 保存失败（不影响推送）：{e}', flush=True)
