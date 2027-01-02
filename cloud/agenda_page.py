"""生成加密的每日日程网页（GitHub Pages 托管），手机 Safari 打开后点「进入会议」直接拉起 Teams / Meet。"""
import gzip
import base64
import fcntl
import json
import os
import subprocess
from datetime import date, datetime, timedelta

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

import calendar_push as cp

SITE_DIR      = os.environ.get("SITE_DIR", "/home/shia2/agenda_site")
PASSWORD_FILE = os.environ.get("PASSWORD_FILE", "/home/shia2/.agenda_password")
PBKDF2_ITERS  = 200000


import re
import html as _html

_CUT = re.compile(r'加入 ?Microsoft Teams Meeting\n|Join (?:the meeting now|Microsoft Teams Meeting)|Microsoft Teams 需要帮助|'
                  r'通过电话号码加入|通过 ?Google Meet 加入|Join with Google Meet|Join by phone|_{10,}')

def _clean_desc(raw, limit=3000):
    """ICS 说明 → 纯文本：去转义、HTML 转文本、砍掉 Teams/Meet 固定入会模板、截断。"""
    if not raw:
        return ''
    t = raw.replace('\\n', '\n').replace('\\N', '\n').replace('\\,', ',').replace('\\;', ';').replace('\\\\', '\\')
    t = re.sub(r'(?i)<br\s*/?>|</p>|</div>|</li>|</h\d>|</tr>', '\n', t)
    t = re.sub(r'(?i)<li[^>]*>', '• ', t)
    t = re.sub(r'(?s)<[^>]+>', '', t)
    t = _html.unescape(t).replace('\xa0', ' ').replace('\r', '')
    m = _CUT.search(t)
    if m:
        t = t[:m.start()]
    t = '\n'.join(l.rstrip() for l in t.split('\n'))
    t = re.sub(r'\n{3,}', '\n\n', t).strip()
    if len(t) > limit:
        t = t[:limit].rstrip() + '\n……（说明较长，已截断）'
    return t


def _event_dict(ev):
    mtype, mid, mpwd = cp.extract_meeting(ev['desc'], ev['location'])
    start, end = ev['start'], ev['end']
    all_day = start.hour == 0 and start.minute == 0 and (not end or (end.hour == 0 and end.minute == 0))
    return {
        'time':     '全天' if all_day else f"{start:%H:%M} — {end:%H:%M}" if end else f"{start:%H:%M}",
        'summary':  ev['summary'],
        'organizer': ev.get('organizer', ''),
        'orgEmail': ev.get('organizer_email', ''),
        'detail':   _clean_desc(ev.get('desc', '')),
        'att':      [list(a) for a in ev.get('attendees', [])[:300]],
        'location': cp.extract_physical_location(ev['location']),
        'platform': mtype,
        'mid':      cp.format_meeting_id(mid) if mid else '',
        'pwd':      mpwd,
        'pwdLabel': 'PIN' if mtype == 'Google Meet' else '密码',
        'url':      cp.extract_join_url(ev['desc'], ev['location']),
    }


def _month_starts(today, n=2):
    """当月起连续 n 个月的 1 号。"""
    firsts, d = [], today.replace(day=1)
    for _ in range(n):
        firsts.append(d)
        d = (d + timedelta(days=32)).replace(day=1)
    return firsts


def fetch_range(first, last):
    """抓一次 ICS，返回 {'YYYY-MM-DD': [event_dict, ...]}（只含有安排的日子）。"""
    contents = [cp.fetch_ics(u) for u in cp.ICS_URLS]
    days, d = {}, first
    while d <= last:
        evs, seen = [], set()
        for content in contents:
            for ev in cp.parse_events(content, d):
                key = (ev['summary'], ev['start'])
                if key not in seen:
                    seen.add(key)
                    evs.append(ev)
        if evs:
            days[d.isoformat()] = [_event_dict(e) for e in sorted(evs, key=lambda x: x['start'])]
        d += timedelta(days=1)
    return days


def _encrypt(plaintext, password):
    salt, iv = os.urandom(16), os.urandom(12)
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt,
                     iterations=PBKDF2_ITERS).derive(password.encode())
    ct = AESGCM(key).encrypt(iv, gzip.compress(plaintext.encode(), 9, mtime=0), None)
    b64 = lambda b: base64.b64encode(b).decode()
    return {'salt': b64(salt), 'iv': b64(iv), 'ct': b64(ct), 'iter': PBKDF2_ITERS, 'gz': 1}


def build_html(days, months, password, updated):
    payload = json.dumps({'days': days, 'months': months, 'updated': updated, 'ts': int(__import__('time').time()*1000)}, ensure_ascii=False)
    blob = json.dumps(_encrypt(payload, password))
    return HTML_TEMPLATE.replace('__BLOB__', blob)


def publish(today=None):
    """抓取当月+下月的日程，加密生成 index.html 并推送到 GitHub Pages。"""
    today = today or date.today()
    with open(PASSWORD_FILE) as f:
        password = f.read().strip()
    firsts = _month_starts(today)
    last = (firsts[-1] + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    days = fetch_range(firsts[0], last)
    months = [f"{d:%Y-%m}" for d in firsts]
    html = build_html(days, months, password, datetime.now().strftime('%m-%d %H:%M'))
    # 每晚推送和每小时更新可能同时运行，加锁避免 git 操作互相打架
    lock = open(os.path.join(SITE_DIR, '..', '.agenda_publish.lock'), 'w')
    fcntl.flock(lock, fcntl.LOCK_EX)
    with open(os.path.join(SITE_DIR, 'index.html'), 'w', encoding='utf-8') as f:
        f.write(html)
    # 每次都只保留一个提交（force push），历史里不留旧日程
    git = lambda *a: subprocess.run(['git', '-C', SITE_DIR, *a], check=True, capture_output=True, text=True)
    git('checkout', '--orphan', 'tmp')
    git('add', '-A')
    git('commit', '-m', 'update')
    git('branch', '-D', 'main')
    git('branch', '-m', 'main')
    git('push', '-f', 'origin', 'main')


HTML_TEMPLATE = r'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Baisu Meetings">
<meta name="robots" content="noindex">
<title>Baisu Meeting Arrangement</title>
<style>
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  body { margin: 0; font-family: -apple-system, "PingFang SC", sans-serif; background: #f2f3f5; color: #1f2329; }
  header { position: sticky; top: 0; background: #fff; padding: calc(env(safe-area-inset-top) + 10px) 16px 0; box-shadow: 0 1px 0 #e5e6eb; z-index: 1; }
  h1 { font-size: 18px; margin: 4px 0 10px; }
  .titlebar { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .toast { position: fixed; top: 64px; left: 50%; transform: translateX(-50%); background: #1f2329; color: #fff; padding: 8px 16px; border-radius: 18px; font-size: 14px; z-index: 99; transition: opacity .5s; }
  .refresh:disabled { opacity: .6; }
  .refresh { flex: none; border: 1px solid #c9cdd4; background: #fff; color: #1456f0; border-radius: 16px; padding: 4px 12px; font-size: 14px; margin-bottom: 6px; }
  .tabs { display: flex; gap: 8px; }
  .tab { flex: 1; padding: 10px 0; border: 0; background: none; font-size: 15px; color: #646a73; border-bottom: 3px solid transparent; }
  .tab.on { color: #1456f0; border-bottom-color: #1456f0; font-weight: 600; }
  main { padding: 12px 12px 40px; }
  .count { color: #646a73; font-size: 13px; margin: 2px 4px 10px; }
  .card { background: #fff; border-radius: 12px; padding: 14px 16px; margin-bottom: 12px; }
  .card { position: relative; }
  .time { font-size: 15px; font-weight: 600; color: #1456f0; padding-right: 84px; }
  .orow { display: flex; align-items: center; justify-content: space-between; }
  .orow .more { position: static; margin: -6px 0; flex: none; }
  .more { position: absolute; top: 10px; right: 12px; padding: 6px 10px; border: 1px solid #c9cdd4; border-radius: 6px; background: #fff; color: #1456f0; font-size: 13px; }
  .copy { position: absolute; right: 12px; bottom: 70px; padding: 6px 10px; border: 1px solid #c9cdd4; border-radius: 6px; background: #fff; color: #4e5969; font-size: 13px; }
  .card.nojoin { padding-bottom: 52px; }
  .card.nojoin .copy { bottom: 12px; }
  .copy.done { border-color: #00b42a; color: #00b42a; }
  .name { font-size: 16px; font-weight: 600; margin: 6px 0 8px; line-height: 1.4; padding-right: 20px; }
  .row { font-size: 14px; color: #4e5969; margin: 4px 0; line-height: 1.4; }
  .join { display: block; margin-top: 12px; padding: 12px; border-radius: 8px; background: #1456f0; color: #fff; text-align: center; text-decoration: none; font-size: 16px; font-weight: 600; }
  .join.meet { background: #188038; }
  .empty { text-align: center; color: #86909c; padding: 40px 0; }
  .foot { text-align: center; color: #c9cdd4; font-size: 12px; }
  .stale { background: #fff1f0; color: #d4380d; border: 1px solid #ffa39e; border-radius: 10px; padding: 10px 12px; margin: 10px 0; font-size: 13px; line-height: 1.5; }
  #lock { display: flex; flex-direction: column; align-items: center; padding: 30vh 24px 0; gap: 12px; }
  #lock input { width: 200px; padding: 12px; font-size: 20px; text-align: center; border: 1px solid #c9cdd4; border-radius: 8px; letter-spacing: 4px; }
  #lock button { width: 200px; padding: 12px; font-size: 16px; border: 0; border-radius: 8px; background: #1456f0; color: #fff; }
  #err { color: #f53f3f; font-size: 14px; min-height: 20px; }
  .cal { background: #fff; border-radius: 12px; padding: 10px 8px 6px; margin-bottom: 12px; }
  .calhead { display: flex; align-items: center; justify-content: space-between; padding: 0 6px 8px; font-size: 16px; font-weight: 600; }
  .nav { border: 0; background: none; font-size: 26px; color: #1456f0; padding: 0 12px; line-height: 1; }
  .nav:disabled { color: #e5e6eb; }
  .grid { display: grid; grid-template-columns: repeat(7, 1fr); gap: 2px; text-align: center; }
  .wd { font-size: 12px; color: #86909c; padding: 4px 0; }
  .day { border: 0; background: none; border-radius: 8px; padding: 6px 0 4px; display: flex; flex-direction: column; align-items: center; color: #1f2329; }
  .day span { font-size: 16px; line-height: 22px; width: 30px; border-radius: 50%; }
  .day i { font-style: normal; font-size: 10px; color: #1456f0; height: 14px; }
  .day.today span { color: #1456f0; font-weight: 700; box-shadow: inset 0 0 0 1.5px #1456f0; }
  .day.sel { background: #1456f0; }
  .day.sel span, .day.sel i { color: #fff; box-shadow: none; }
  .selday { font-size: 15px; font-weight: 600; margin: 4px 4px 8px; }
  #detail { position: fixed; inset: 0; background: #f2f3f5; overflow-y: auto; -webkit-overflow-scrolling: touch; z-index: 5; padding: calc(env(safe-area-inset-top) + 12px) 12px 48px; }
  .back { border: 1px solid #c9cdd4; background: #fff; color: #1456f0; border-radius: 18px; padding: 6px 14px; font-size: 15px; margin-bottom: 12px; }
  .dcard { background: #fff; border-radius: 14px; padding: 16px; margin-bottom: 12px; }
  .dtitle { font-size: 20px; font-weight: 700; line-height: 1.4; margin: 0 0 8px; }
  .drow { border-top: 1px solid #f0f1f3; padding: 12px 0; font-size: 16px; line-height: 1.5; }
  .drow small { display: block; color: #86909c; font-size: 14px; word-break: break-all; }
  .dbtns { display: flex; gap: 10px; margin-top: 6px; }
  .dbtns a, .dbtns button { flex: 1; text-align: center; padding: 12px 6px; border-radius: 22px; font-size: 15px; font-weight: 600; text-decoration: none; border: 1px solid #c9cdd4; background: #fff; color: #1456f0; }
  .dbtns a.go { background: #1456f0; border-color: #1456f0; color: #fff; }
  .dbtns a.go.meet { background: #188038; border-color: #188038; }
  .dbtns button.done { border-color: #00b42a; color: #00b42a; }
  .dh { display: flex; justify-content: space-between; align-items: center; font-size: 17px; font-weight: 700; padding-bottom: 10px; }
  .dh span { font-size: 14px; font-weight: 400; color: #646a73; }
  .att { display: flex; gap: 10px; padding: 9px 0; border-top: 1px solid #f0f1f3; font-size: 15px; line-height: 1.4; }
  .att small { display: block; color: #86909c; font-size: 13px; word-break: break-all; }
  .ddesc { white-space: pre-wrap; word-break: break-word; font-size: 15px; line-height: 1.75; }
  .ddesc a { color: #1456f0; }
  #lock .lload { display: none; }
  #lock.loading .lload { display: block; }
  #lock.loading .ltxt, #lock.loading input, #lock.loading button, #lock.loading #err { display: none; }
</style>
</head>
<body>
<div id="lock">
  <div class="ltxt">请输入访问密码</div>
  <div class="lload">加载中…</div>
  <input id="pw" type="password" inputmode="numeric" autocomplete="off">
  <button onclick="unlock(document.getElementById('pw').value, true)">查看日程</button>
  <div id="err"></div>
</div>
<script>if (localStorage.getItem('agenda_pw')) document.getElementById('lock').classList.add('loading');</script>
<div id="detail" hidden></div>
<div id="app" hidden>
  <header><div class="titlebar"><h1>Baisu Meeting Arrangement</h1><button class="refresh" onclick="this.disabled=true;this.textContent='刷新中…';setTimeout(()=>location.replace(location.pathname+'?r=1&t='+Date.now()),500)">⟳ 刷新</button></div><div class="tabs" id="tabs"></div></header>
  <main id="list"></main>
</div>
<script>
let BLOB = __BLOB__;
let bgDone = false;
const b64 = s => Uint8Array.from(atob(s), c => c.charCodeAt(0));
const esc = s => String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let DATA;

async function unlock(pw, manual) {
  try {
    const base = await crypto.subtle.importKey('raw', new TextEncoder().encode(pw), 'PBKDF2', false, ['deriveKey']);
    const key = await crypto.subtle.deriveKey({name: 'PBKDF2', salt: b64(BLOB.salt), iterations: BLOB.iter, hash: 'SHA-256'},
                                              base, {name: 'AES-GCM', length: 256}, false, ['decrypt']);
    let pt = await crypto.subtle.decrypt({name: 'AES-GCM', iv: b64(BLOB.iv)}, key, b64(BLOB.ct));
    if (BLOB.gz) pt = await new Response(new Blob([pt]).stream().pipeThrough(new DecompressionStream('gzip'))).arrayBuffer();
    DATA = JSON.parse(new TextDecoder().decode(pt));
    localStorage.setItem('agenda_pw', pw);
    document.getElementById('lock').hidden = true;
    document.getElementById('app').hidden = false;
    monthIdx = Math.max(0, DATA.months.indexOf(TODAY.slice(0, 7)));
    render();
    if (!bgDone) { bgDone = true; bgRefresh(pw); }
  } catch (e) {
    if (manual) document.getElementById('err').textContent = '密码不正确';
    else { localStorage.removeItem('agenda_pw'); showLock(); }
  }
}

// 打开后在后台重新拉一次最新页面，避免手机缓存了旧数据
async function bgRefresh(pw) {
  try {
    const r = await fetch(location.pathname + '?t=' + Date.now(), {cache: 'no-store'});
    const m = (await r.text()).match(/let BLOB = (\{.*?\});\n/);
    if (!m) return;
    const nb = JSON.parse(m[1]);
    if (nb.ct === BLOB.ct) return;
    BLOB = nb;
    await unlock(pw, false);
  } catch (e) {}
}

const WD = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
const pad = n => String(n).padStart(2, '0');
const iso = d => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
const dayTitle = k => { const d = new Date(k + 'T00:00'); return `${d.getMonth() + 1}月${d.getDate()}日 ${WD[d.getDay()]}`; };
const TODAY = iso(new Date());
let tab = 'today', sel = TODAY, monthIdx = 0, curEvents = [], curKey = TODAY;

function render() {
  document.getElementById('tabs').innerHTML =
    `<button class="tab${tab === 'today' ? ' on' : ''}" onclick="tab='today';render()">今天 · ${dayTitle(TODAY)}</button>` +
    `<button class="tab${tab === 'cal' ? ' on' : ''}" onclick="tab='cal';render()">📅 日历</button>`;
  const html = tab === 'today' ? dayHtml(TODAY) : calHtml() + `<div class="selday">${dayTitle(sel)}${sel === TODAY ? '（今天）' : ''}</div>` + dayHtml(sel);
  const ageH = DATA.ts ? (Date.now() - DATA.ts) / 36e5 : 0;
  const hr = new Date().getHours();
  const quiet = hr >= 23 || hr < 7;  // 夜间云端不更新，不报红
  const stale = false ? `<div class="stale">⚠️ 数据可能不是最新，请点右上角「⟳ 刷新」。数据更新于 ${esc(DATA.updated)}，已超过 ${Math.floor(ageH)} 小时。</div>` : '';
  document.getElementById('list').innerHTML = stale + html + `<div class="foot" style="${stale ? 'color:#d4380d;font-weight:600' : ''}">更新于 ${esc(DATA.updated)}${stale ? '（可能不是最新，请刷新）' : ''}</div>`;
  if (location.search.includes('r=1') && !window.__toasted) { window.__toasted = true; const t = document.createElement('div'); t.className = 'toast'; t.textContent = '✓ 已刷新 · 数据更新于 ' + DATA.updated; document.body.appendChild(t); setTimeout(() => { t.style.opacity = 0; }, 2200); setTimeout(() => t.remove(), 2800); }
}

function calHtml() {
  const [y, m] = DATA.months[monthIdx].split('-').map(Number);
  const first = new Date(y, m - 1, 1), ndays = new Date(y, m, 0).getDate();
  const lead = (first.getDay() + 6) % 7;  // 周一开头
  let h = `<div class="cal"><div class="calhead">
    <button class="nav" ${monthIdx === 0 ? 'disabled' : ''} onclick="monthIdx--;render()">‹</button>
    <span>${y}年${m}月</span>
    <button class="nav" ${monthIdx === DATA.months.length - 1 ? 'disabled' : ''} onclick="monthIdx++;render()">›</button></div>
    <div class="grid">${['一', '二', '三', '四', '五', '六', '日'].map(w => `<div class="wd">${w}</div>`).join('')}`;
  for (let i = 0; i < lead; i++) h += '<div></div>';
  for (let d = 1; d <= ndays; d++) {
    const k = `${y}-${pad(m)}-${pad(d)}`, n = (DATA.days[k] || []).length;
    const cls = ['day', k === TODAY ? 'today' : '', k === sel ? 'sel' : ''].join(' ');
    h += `<button class="${cls}" onclick="sel='${k}';render()"><span>${d}</span><i>${n ? n + '项' : ''}</i></button>`;
  }
  return h + '</div></div>';
}

function dayHtml(k) {
  const evs = DATA.days[k] || [];
  curEvents = evs; curKey = k;
  const inRange = DATA.months.includes(k.slice(0, 7));
  let html = !inRange ? '<div class="empty">该日期暂无数据</div>'
           : evs.length ? `<div class="count">共 ${evs.length} 项安排</div>` : '<div class="empty">✅ 没有会议，自由安排~</div>';
  evs.forEach((e, i) => {
    html += `<div class="card${e.url ? '' : ' nojoin'}">${e.organizer ? '' : `<button class="more" onclick="showDetail(${i})">详情 ›</button>`}<div class="time">⏰ ${esc(e.time)}</div><div class="name">${esc(e.summary)}</div>`;
    if (e.organizer) html += `<div class="row orow"><span>👤 创建者：${esc(e.organizer)}</span><button class="more" onclick="showDetail(${i})">详情 ›</button></div>`;
    if (e.location) html += `<div class="row">📍 ${esc(e.location)}</div>`;
    if (e.platform) html += `<div class="row">💻 ${esc(e.platform)}</div>`;
    if (e.mid) html += `<div class="row">🔢 会议号：${esc(e.mid)}</div>`;
    if (e.pwd) html += `<div class="row">🔑 ${esc(e.pwdLabel)}：${esc(e.pwd)}</div>`;
    html += `<button class="copy" onclick="copyEv(this, ${i})">一键复制</button>`;
    if (e.url) html += `<a class="join${e.platform === 'Google Meet' ? ' meet' : ''}" href="${esc(e.url)}">进入会议</a>`;
    html += '</div>';
  });
  return html;
}

function evText(e, k) {
  const lines = [`会议名称：${e.summary}`, `会议时间：${dayTitle(k)} ${e.time}`];
  if (e.mid) lines.push(`会议号：${e.mid}`);
  if (e.pwd) lines.push(`会议${e.pwdLabel}：${e.pwd}`);
  return lines.join('\n');
}
function copyEv(btn, i) { copyText(btn, evText(curEvents[i], curKey), '一键复制'); }
function copyText(btn, text, label) {
  const ok = () => { btn.textContent = '已复制 ✓'; btn.classList.add('done');
                     setTimeout(() => { btn.textContent = label; btn.classList.remove('done'); }, 1500); };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(ok, () => fallbackCopy(text, ok));
  } else fallbackCopy(text, ok);
}
const ST = {'ACCEPTED': ['✅', '已接受'], 'DECLINED': ['❌', '已拒绝'], 'TENTATIVE': ['❔', '待定'], 'NEEDS-ACTION': ['⏳', '未回复']};
let detailOpen = false, detailText = '';
const linkify = t => esc(t).replace(/https?:\/\/[^\s<]+/g, u => `<a href="${u}">${u.length > 42 ? u.slice(0, 40) + '…' : u}</a>`);
function showDetail(i) {
  const e = curEvents[i], k = curKey;
  detailText = evText(e, k);
  const d = new Date(k + 'T00:00');
  let h = `<button class="back" onclick="closeDetail()">‹ 返回</button><div class="dcard"><div class="dtitle">${esc(e.summary)}</div>`;
  h += `<div class="drow">🕘 ${d.getMonth() + 1}月${d.getDate()}日（${WD[d.getDay()].replace('周', '周')}）　${esc(e.time)}</div>`;
  if (e.organizer) h += `<div class="drow">👤 创建者：${esc(e.organizer)}${e.orgEmail ? `<small>${esc(e.orgEmail)}</small>` : ''}</div>`;
  if (e.location) h += `<div class="drow">📍 ${esc(e.location)}</div>`;
  if (e.platform) {
    h += `<div class="drow">💻 ${esc(e.platform)}`;
    if (e.mid || e.pwd) h += `<small>${e.mid ? 'ID：' + esc(e.mid) : ''}${e.mid && e.pwd ? '　' : ''}${e.pwd ? esc(e.pwdLabel) + '：' + esc(e.pwd) : ''}</small>`;
    h += '</div>';
  }
  h += '<div class="dbtns">';
  if (e.url) h += `<a class="go${e.platform === 'Google Meet' ? ' meet' : ''}" href="${esc(e.url)}">🎥 ${esc(e.platform || '')}入会</a>`;
  h += `<button onclick="copyText(this, detailText, '📋 复制会议信息')">📋 复制会议信息</button></div></div>`;
  const att = e.att || [];
  if (att.length) {
    const c = {}; att.forEach(a => { c[a[2]] = (c[a[2]] || 0) + 1; });
    h += `<div class="dcard"><div class="dh">👥 参会人 ${att.length} 人<span>${['ACCEPTED', 'DECLINED', 'TENTATIVE', 'NEEDS-ACTION'].map(s => ST[s][0] + ' ' + (c[s] || 0)).join(' · ')}</span></div>`;
    att.forEach(a => { const s = ST[a[2]] || ST['NEEDS-ACTION']; h += `<div class="att"><div>${s[0]}</div><div>${esc(a[0])}<small>${esc(a[1])} · ${s[1]}</small></div></div>`; });
    h += '</div>';
  }
  if (e.detail) h += `<div class="dcard"><div class="dh">📝 说明</div><div class="ddesc">${linkify(e.detail)}</div></div>`;
  const el = document.getElementById('detail');
  el.innerHTML = h; el.hidden = false; el.scrollTop = 0; document.body.style.overflow = 'hidden';
  if (!detailOpen) history.pushState({d: 1}, '');
  detailOpen = true;
}
function closeDetail(fromPop) {
  if (!detailOpen) return;
  detailOpen = false;
  document.getElementById('detail').hidden = true; document.body.style.overflow = '';
  if (fromPop !== true) history.back();
}
window.addEventListener('popstate', () => closeDetail(true));

function fallbackCopy(text, ok) {
  const ta = document.createElement('textarea');
  ta.value = text; ta.setAttribute('readonly', ''); ta.style.position = 'fixed'; ta.style.opacity = '0';
  document.body.appendChild(ta); ta.select(); ta.setSelectionRange(0, text.length);
  document.execCommand('copy'); document.body.removeChild(ta); ok();
}

document.getElementById('pw').addEventListener('keydown', e => { if (e.key === 'Enter') unlock(e.target.value, true); });
function showLock() { document.getElementById('lock').classList.remove('loading'); }
const saved = localStorage.getItem('agenda_pw');
if (saved) unlock(saved, false);
</script>
</body>
</html>
'''

if __name__ == '__main__':
    publish()
