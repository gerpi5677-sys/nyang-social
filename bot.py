"""냥이 극장 인스타·스레드 자동 게시와 댓글 자동 답 (GitHub Actions용, 12-22)

구글 클라우드(Cloud Run + Cloud Scheduler)에서 옮겨 온 것. 5분마다 Actions가 `python bot.py run`을 돌림.
 1) queue.json에서 시각이 된 게시물을 올림(인스타 릴스/그림, 스레드 영상/그림/캐러셀)
 2) 인스타 최근 글 댓글 → 공개 답글 + 비공개 답장(DM) 1통 (config.json 규칙, 서버 main.py와 같음)
 3) 스레드 최근 글 답글 → 공개 답글 1통

비밀값은 Actions 비밀(IG_TOKEN, TH_TOKEN)에서만 읽음. 저장소에는 토큰·댓글 단 사람 정보를 남기지 않음
(처리한 댓글은 id의 해시만 state/seen.json에 남김).
영상·그림은 gh-pages 가지(GitHub Pages, PAGES_BASE + media/...)에 둠. 프로필 링크 /latest/도 그쪽.
"""
import hashlib, json, os, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
KST = timezone(timedelta(hours=9))
IG = 'https://graph.facebook.com/v23.0'
TH = 'https://graph.threads.net/v1.0'
CHANNEL_URL = 'https://www.youtube.com/@nyang_theater'
LATE_LIMIT = timedelta(hours=3)   # 예약보다 3시간 넘게 늦으면 올리지 않고 'late'로 표시(사람이 판단)


def path(*a):
    return os.path.join(ROOT, *a)


def load(name, default):
    try:
        with open(path(name), encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save(name, v):
    with open(path(name), 'w', encoding='utf-8') as f:
        json.dump(v, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write('\n')


def log(*a):
    print(datetime.now(KST).strftime('%m-%d %H:%M:%S'), *a, flush=True)


def now():
    return datetime.now(timezone.utc)


# ---------- HTTP ----------
def http(method, url, params=None):
    q = urllib.parse.urlencode(params or {})
    if method == 'GET':
        req = urllib.request.Request(url + ('?' + q if q else ''))
    else:
        req = urllib.request.Request(url, data=q.encode(), method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode()[:400]
        for t in (os.environ.get('IG_TOKEN'), os.environ.get('TH_TOKEN')):
            if t:
                body = body.replace(t, '***')
        raise RuntimeError(f'HTTP {e.code} {url.split("?")[0]}: {body}') from None


def ig(method, p, **params):
    params['access_token'] = os.environ['IG_TOKEN']
    return http(method, f'{IG}/{p}', params)


def th(method, p, **params):
    params['access_token'] = os.environ['TH_TOKEN']
    return http(method, f'{TH}/{p}', params)


_ids = {}


def ig_uid():
    if 'ig' not in _ids:
        r = ig('GET', 'me/assigned_instagram_accounts')
        _ids['ig'] = str((r.get('data') or [{}])[0].get('id', ''))
        if not _ids['ig']:
            raise RuntimeError('인스타 계정 id를 못 찾음(토큰 권한 확인)')
    return _ids['ig']


def th_me():
    if 'th' not in _ids:
        r = th('GET', 'me', fields='id,username')
        _ids['th'] = (str(r['id']), r.get('username'))
    return _ids['th']


def media_url(p):
    if p.startswith('http'):
        return p
    return os.environ['PAGES_BASE'].rstrip('/') + '/media/' + urllib.parse.quote(p)


# ---------- 게시 ----------
def wait(fn, ok, bad, tries=50, gap=6):
    st = {}
    for _ in range(tries):
        time.sleep(gap)
        st = fn()
        s = st.get('status_code') or st.get('status')
        if s == ok or s in bad:
            break
    return st


def publish_ig(b):
    uid = ig_uid()
    if b.get('images'):   # 여러 장 넘기는 게시물(캐러셀, 2~10장)
        kids = []
        for u in b['images'][:10]:
            k = ig('POST', f'{uid}/media', image_url=media_url(u), is_carousel_item='true')['id']
            wait(lambda: ig('GET', k, fields='status_code'), 'FINISHED', ('ERROR', 'EXPIRED'), tries=20, gap=3)
            kids.append(k)
        q = {'media_type': 'CAROUSEL', 'children': ','.join(kids), 'caption': b.get('caption', '')}
    elif b.get('image'):
        q = {'image_url': media_url(b['image']), 'caption': b.get('caption', '')}
    else:
        q = {'media_type': 'REELS', 'video_url': media_url(b['video']), 'caption': b.get('caption', ''), 'share_to_feed': 'true'}
        if b.get('cover'):
            q['cover_url'] = media_url(b['cover'])
    c = ig('POST', f'{uid}/media', **q)
    st = wait(lambda: ig('GET', c['id'], fields='status_code,status'), 'FINISHED', ('ERROR', 'EXPIRED'))
    if st.get('status_code') != 'FINISHED':
        raise RuntimeError(f'인스타 처리 실패: {st}')
    r = ig('POST', f'{uid}/media_publish', creation_id=c['id'])
    pid = r.get('id')
    if b.get('first_comment') and pid:
        try:
            ig('POST', f'{pid}/comments', message=b['first_comment'])
        except RuntimeError as e:
            log('인스타 첫 댓글 실패(게시는 됨):', e)
    return pid


def publish_th(b):
    uid, _ = th_me()
    text = b.get('text', '')[:500]
    if b.get('images'):
        kids = [th('POST', f'{uid}/threads', media_type='IMAGE', image_url=media_url(u), is_carousel_item='true')['id']
                for u in b['images'][:20]]
        for k in kids:
            wait(lambda: th('GET', k, fields='status'), 'FINISHED', ('ERROR', 'EXPIRED'), tries=20, gap=3)
        q = {'media_type': 'CAROUSEL', 'children': ','.join(kids), 'text': text}
    elif b.get('image'):
        q = {'media_type': 'IMAGE', 'image_url': media_url(b['image']), 'text': text}
    else:
        q = {'media_type': 'VIDEO', 'video_url': media_url(b['video']), 'text': text}
    if b.get('topic_tag'):
        q['topic_tag'] = b['topic_tag'][:50]
    k = th('POST', f'{uid}/threads', **q)
    st = wait(lambda: th('GET', k['id'], fields='status,error_message'), 'FINISHED', ('ERROR', 'EXPIRED'))
    if st.get('status') != 'FINISHED':
        raise RuntimeError(f'스레드 처리 실패: {st}')
    pid = th('POST', f'{uid}/threads_publish', creation_id=k['id']).get('id')
    if b.get('first_reply') and pid:
        try:
            time.sleep(5)
            q2 = {'media_type': 'TEXT', 'text': b['first_reply'][:500], 'reply_to_id': pid}
            if b.get('first_reply_topic'):
                q2['topic_tag'] = b['first_reply_topic'][:50]
            k2 = th('POST', f'{uid}/threads', **q2)
            time.sleep(3)
            th('POST', f'{uid}/threads_publish', creation_id=k2['id'])
        except RuntimeError as e:
            log('스레드 첫 댓글 실패(게시는 됨):', e)
    return pid


def sync(msg=None):
    """Actions에서만: 게시 직전에 최신 기록을 받고, 게시 직후 바로 기록을 올림(같은 글이 두 번 나가지 않게, 12-23 중복 사고)."""
    if not os.environ.get('GITHUB_ACTIONS'):
        return
    import subprocess
    run = lambda *a: subprocess.run(['git', '-C', ROOT, *a], capture_output=True, text=True)
    if msg:
        run('add', 'state')
        run('commit', '-q', '-m', msg)
    for _ in range(3):
        r = run('pull', '-q', '--rebase', '-X', 'theirs')
        if r.returncode:
            run('rebase', '--abort')
        if not msg or run('push', '-q').returncode == 0:
            return
    log('기록 올리기 실패(다음 실행에서 다시)')


def wait_for_soon(queue, horizon=40):
    """cron이 늦게 돌아 정시를 놓치지 않게: 40분 안에 올릴 글이 있고 지금 올릴 글은 없으면 그 시각까지 기다림."""
    done = load('state/done.json', {})
    todo = [datetime.fromisoformat(i['at']) for i in queue if i['key'] not in done and not i.get('paused')]
    if not todo or any(t <= now() for t in todo):
        return
    gap = (min(todo) - now()).total_seconds()
    if 0 < gap <= horizon * 60:
        log(f'{int(gap)}초 뒤 예약 글이 있어 기다림')
        time.sleep(gap + 5)


def run_queue():
    queue = load('queue.json', [])
    wait_for_soon(queue)
    for item in sorted(queue, key=lambda x: x['at']):
        key = item['key']
        if item.get('paused'):
            continue
        sync()
        done = load('state/done.json', {})
        pmap = load('state/map.json', {})
        if key in done:
            continue
        at = datetime.fromisoformat(item['at'])
        if at > now():
            continue
        if now() - at > LATE_LIMIT:
            done[key] = {'late': True, 'checked': now().isoformat()}
            log('늦어서 건너뜀:', key, item['at'])
            save('state/done.json', done)
            sync(f'late {key}')
            continue
        w = item.get('work') or key.split('_')[0]
        if w in (load('config.json', {}).get('works') or {}):   # 링크 페이지 맨 위 = 지금 올리는 글의 이야기(1/1 지시서)
            save('state/top.json', {'work': w, 'key': key, 'at': now().isoformat()})
        done[key] = {'posting': now().isoformat()}  # 먼저 '올리는 중'을 올려 다른 실행이 같은 글을 못 잡게
        save('state/done.json', done)
        sync(f'posting {key}')
        try:
            pid = publish_ig(item['body']) if item['to'] == 'ig' else publish_th(item['body'])
        except Exception as e:  # 실패는 다음 회차에 다시 시도(늦음 한도까지)
            log('게시 실패:', key, e)
            done = load('state/done.json', {}); done.pop(key, None)
            save('state/done.json', done); sync(f'fail {key}')
            continue
        done = load('state/done.json', {}); pmap = load('state/map.json', {})
        done[key] = {'id': pid, 'at': now().isoformat()}
        if pid:
            pmap[pid] = key
        log('게시 완료:', key, pid)
        save('state/done.json', done)
        save('state/map.json', pmap)
        sync(f'posted {key}')


# ---------- 댓글 자동 답 ----------
def h(s):
    return hashlib.sha256(s.encode()).hexdigest()[:16]


def work_cfg(cfg, post_id, pmap):
    return (cfg.get('works') or {}).get(pmap.get(post_id, '').split('_')[0]) or {}


def released(w):
    return not w.get('from') or now() >= datetime.fromisoformat(w['from'])


def when_text(iso):
    k = datetime.fromisoformat(iso).astimezone(KST)
    return f"{k.month}월 {k.day}일 오전 {k.hour}시" if k.hour < 12 else f"{k.month}월 {k.day}일 오후 {k.hour - 12 or 12}시"


def buttons(text, url, title):
    return json.dumps({'attachment': {'type': 'template', 'payload': {'template_type': 'button', 'text': text[:640],
                       'buttons': [{'type': 'web_url', 'url': url, 'title': title[:20]}]}}}, ensure_ascii=False)


def dm(cid, text, url, title):
    uid = ig_uid()
    rcp = json.dumps({'comment_id': cid})
    try:
        ig('POST', f'{uid}/messages', recipient=rcp, message=buttons(text, url, title))
    except RuntimeError as e:
        log('버튼 답장 거절, 글로 보냄:', e)
        ig('POST', f'{uid}/messages', recipient=rcp, message=json.dumps({'text': text + '\n' + url}, ensure_ascii=False))


def answer_ig(cfg, cid, post_id, pmap):
    w = work_cfg(cfg, post_id, pmap)
    if w.get('from') and not released(w):
        name = w.get('name', '').strip("'")
        when = when_text(w['from'])
        ig('POST', f'{cid}/replies', message=f"댓글 고마워요! 🎬 '{name}' 본편은 {when}에 유튜브 '냥이 극장'에서 공개돼요 ❤️")
        dm(cid, f"댓글 고마워요! 🐱 '{name}' 본편은 {when}에 공개돼요. 그 전엔 냥이 극장 채널의 다른 이야기를 볼 수 있어요. (자동 답장이에요)",
           CHANNEL_URL, '냥이 극장 채널')
        return
    ep = w if (w.get('url') and released(w)) else (cfg.get('default') or {})
    if cfg.get('public_reply'):
        try:
            ig('POST', f'{cid}/replies', message=cfg['public_reply'])
        except RuntimeError as e:
            log('공개 답글 실패:', e)
    url = ep.get('url') or CHANNEL_URL
    text = cfg.get('direct_text', '댓글 고마워요! 아이와 함께 본편을 봐요 👇 (자동 답장이에요)')
    dm(cid, text, url, ep.get('title', '본편 보기'))


def poll_ig(cfg, seen, pmap, quiet):
    uid = ig_uid()
    posts = ig('GET', f'{uid}/media', fields='id', limit=15).get('data', [])
    limit = now() - timedelta(days=7)
    n = 0
    for p in posts:
        for cm in ig('GET', f"{p['id']}/comments", fields='id,timestamp,from', limit=50).get('data', []):
            if (cm.get('from') or {}).get('id') == uid:
                continue
            ts = datetime.strptime(cm['timestamp'][:19], '%Y-%m-%dT%H:%M:%S').replace(tzinfo=timezone.utc)
            k = 'ig' + h(cm['id'])
            if ts < limit or k in seen:
                continue
            seen[k] = now().strftime('%Y-%m-%d')
            if quiet:
                continue
            try:
                answer_ig(cfg, cm['id'], p['id'], pmap)
                n += 1
                log('인스타 댓글 답 완료')
            except Exception as e:
                log('인스타 댓글 답 실패:', e)
    return n


def poll_th(cfg, seen, pmap, quiet):
    text, tpl = cfg.get('threads_reply'), cfg.get('threads_reply_work')
    if not text:
        return 0
    uid, me = th_me()
    posts = th('GET', f'{uid}/threads', fields='id', limit=10).get('data', [])
    limit = now() - timedelta(days=2)
    n = 0
    for p in posts:
        w = work_cfg(cfg, p['id'], pmap)
        say = tpl.format(name=w.get('name', ''), url=w['url']) if (tpl and w.get('url') and released(w)) else text
        for r in th('GET', f"{p['id']}/conversation", fields='id,username,timestamp').get('data', []):
            if not r.get('username') or r['username'] == me:
                continue
            ts = datetime.strptime(r['timestamp'][:19], '%Y-%m-%dT%H:%M:%S').replace(tzinfo=timezone.utc)
            k = 'th' + h(r['id'])
            if ts < limit or k in seen:
                continue
            seen[k] = now().strftime('%Y-%m-%d')
            if quiet:
                continue
            try:
                c = th('POST', f'{uid}/threads', media_type='TEXT', text=say[:500], reply_to_id=r['id'])
                time.sleep(3)
                th('POST', f'{uid}/threads_publish', creation_id=c['id'])
                n += 1
                log('스레드 답글 완료')
            except Exception as e:
                log('스레드 답글 실패:', e)
    return n


def run_polls(quiet=False):
    cfg = load('config.json', {})
    seen = load('state/seen.json', {})
    pmap = load('state/map.json', {})
    for name, fn in (('인스타', poll_ig), ('스레드', poll_th)):
        try:
            fn(cfg, seen, pmap, quiet)
        except Exception as e:
            log(name, '댓글 확인 실패:', e)
    cut = (now() - timedelta(days=10)).strftime('%Y-%m-%d')
    save('state/seen.json', {k: v for k, v in seen.items() if v >= cut})


def check():
    """토큰 확인만(글 안 올림): 계정 이름만 출력."""
    try:
        uid = ig_uid()
        log('인스타 연결 OK:', ig('GET', uid, fields='username,website').get('username'), ig('GET', uid, fields='website').get('website'))
    except Exception as e:
        log('인스타 연결 실패:', e)
    try:
        log('스레드 연결 OK:', th_me()[1])
    except Exception as e:
        log('스레드 연결 실패:', e)


def insights():
    """대장 확인용 숫자 모으기(글 안 올림): /tmp/ins.json 에 저장, 워크플로가 암호화해 출력."""
    import time
    out = {'at': now().isoformat(), 'media': [], 'account': {}, 'err': []}
    uid = ig_uid()
    me = ig('GET', uid, fields='username,followers_count,media_count,website')
    out['me'] = me
    url_next, items = None, []
    r = ig('GET', f'{uid}/media', fields='id,caption,media_type,media_product_type,timestamp,permalink,comments_count,like_count', limit=50)
    items += r.get('data', [])
    nxt = (r.get('paging') or {}).get('next')
    if nxt:
        items += http('GET', nxt).get('data', [])
    mets = ['views', 'reach', 'saved', 'shares', 'comments', 'likes', 'total_interactions', 'ig_reels_avg_watch_time', 'ig_reels_video_view_total_time', 'follows', 'profile_visits', 'reels_skip_rate']
    for m in items:
        row = {k: m.get(k) for k in ('id', 'media_type', 'media_product_type', 'timestamp', 'permalink', 'comments_count', 'like_count')}
        row['cap'] = (m.get('caption') or '').split('\n')[0][:60]
        row['ins'] = {}
        for mt in mets:
            try:
                d = ig('GET', f"{m['id']}/insights", metric=mt).get('data', [])
                if d:
                    row['ins'][mt] = (d[0].get('values') or [{}])[0].get('value', d[0].get('total_value', {}).get('value'))
            except Exception as e:
                row['ins'][mt] = 'ERR ' + str(e)[:80]
        try:
            cs = ig('GET', f"{m['id']}/comments", fields='username', limit=50).get('data', [])
            row['c_users'] = [c.get('username') for c in cs]
        except Exception as e:
            row['c_users'] = 'ERR ' + str(e)[:80]
        out['media'].append(row)
    end = int(time.time()); start = end - 30 * 86400 + 60
    for mt, extra in [('views', {}), ('reach', {}), ('profile_views', {}), ('profile_links_taps', {}), ('website_clicks', {}),
                      ('follows_and_unfollows', {}), ('accounts_engaged', {}),
                      ('views', {'breakdown': 'follow_type'}), ('views', {'breakdown': 'media_product_type'}),
                      ('profile_links_taps', {'breakdown': 'contact_button_type'})]:
        key = mt + ('/' + extra['breakdown'] if extra else '')
        try:
            out['account'][key] = ig('GET', f'{uid}/insights', metric=mt, period='day', metric_type='total_value', since=start, until=end, **extra).get('data')
        except Exception as e:
            out['account'][key] = 'ERR ' + str(e)[:160]
    json.dump(out, open('/tmp/ins.json', 'w'), ensure_ascii=False)
    log('숫자 모음:', len(out['media']), '개 글')


def fixlink():
    """state/fixlink.json {old:[옛 영상 id], new:새 id, name:작품, apply:false}
    옛 주소가 들어간 인스타 글(본문·우리 댓글)·스레드 글(본문·우리 답글)을 찾음.
    apply=true면 그 글마다 새 주소 댓글/답글을 한 번만 닮(state/fixed.json에 기록). 본문은 API로 못 고침."""
    cfg = load('state/fixlink.json', {})
    olds, new, name = cfg.get('old') or [], cfg.get('new') or '', cfg.get('name') or ''
    apply = bool(cfg.get('apply')) and bool(new)
    fixed = load('state/fixed.json', {})
    msg = f"📺 {name} 본편 주소가 바뀌었어요. 새 주소: https://youtu.be/{new}" if new else ''
    hit = lambda t: any(o in (t or '') for o in olds)
    found = {'ig': [], 'th': []}
    uid = ig_uid()
    items, url = [], None
    r = ig('GET', f'{uid}/media', fields='id,caption,timestamp', limit=50)
    while True:
        items += r.get('data', [])
        url = (r.get('paging') or {}).get('next')
        if not url or len(items) > 400:
            break
        r = http('GET', url)
    me = ig('GET', uid, fields='username').get('username')
    for m in items:
        why = 'caption' if hit(m.get('caption')) else ''
        if not why:
            try:
                cs = ig('GET', f"{m['id']}/comments", fields='text,username', limit=50).get('data', [])
                if any(c.get('username') == me and hit(c.get('text')) for c in cs):
                    why = 'comment'
            except Exception as e:
                log('인스타 댓글 읽기 실패', m['id'], str(e)[:80])
        if why:
            found['ig'].append((m['id'], why))
    tid, tname = th_me()
    posts = []
    r = th('GET', f'{tid}/threads', fields='id,text,timestamp', limit=100)
    while True:
        posts += r.get('data', [])
        url = (r.get('paging') or {}).get('next')
        if not url or len(posts) > 400:
            break
        r = http('GET', url)
    for p in posts:
        why = 'text' if hit(p.get('text')) else ''
        if not why:
            try:
                cs = th('GET', f"{p['id']}/conversation", fields='text,username', limit=100).get('data', [])
                if any(c.get('username') == tname and hit(c.get('text')) for c in cs):
                    why = 'reply'
            except Exception as e:
                log('스레드 답글 읽기 실패', p['id'], str(e)[:80])
        if why:
            found['th'].append((p['id'], why))
    log('옛 주소 들어간 글: 인스타', len(found['ig']), found['ig'])
    log('옛 주소 들어간 글: 스레드', len(found['th']), found['th'])
    if not apply:
        log('apply=false 라 댓글 안 닮'); return
    for pid, _ in found['ig']:
        k = f'ig_{pid}_{new}'
        if k in fixed:
            continue
        try:
            ig('POST', f'{pid}/comments', message=msg); fixed[k] = now().isoformat(); log('인스타 댓글', pid)
        except Exception as e:
            log('인스타 댓글 실패', pid, str(e)[:120])
        save('state/fixed.json', fixed); time.sleep(3)
    for pid, _ in found['th']:
        k = f'th_{pid}_{new}'
        if k in fixed:
            continue
        try:
            k2 = th('POST', f'{tid}/threads', media_type='TEXT', text=msg, reply_to_id=pid)
            time.sleep(3)
            th('POST', f'{tid}/threads_publish', creation_id=k2['id']); fixed[k] = now().isoformat(); log('스레드 답글', pid)
        except Exception as e:
            log('스레드 답글 실패', pid, str(e)[:120])
        save('state/fixed.json', fixed); time.sleep(3)


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'run'
    if cmd == 'delete':   # python bot.py delete <인스타id|-> <스레드id|-> : 중복 글 지우기(대장 요청 때만)
        ig_id, th_id = sys.argv[2], sys.argv[3]
        if ig_id != '-':
            try:
                log('인스타 삭제:', ig('DELETE', ig_id))
            except Exception as e:
                log('인스타 삭제 실패:', e)
        if th_id != '-':
            try:
                log('스레드 삭제:', th('DELETE', th_id))
            except Exception as e:
                log('스레드 삭제 실패:', e)
    elif cmd == 'check':
        check()
    elif cmd == 'insights':
        insights()
    elif cmd == 'fixlink':
        fixlink()
    elif cmd == 'bootstrap':   # 옮기기 전에 이미 답한 댓글을 다시 답하지 않게 '본 것'으로만 표시
        run_polls(quiet=True)
    else:
        if not (os.environ.get('IG_TOKEN') and os.environ.get('TH_TOKEN')):
            log('토큰(IG_TOKEN, TH_TOKEN)이 아직 없어서 쉼'); sys.exit(0)
        first = '_boot' not in load('state/seen.json', {})
        run_queue()
        # 처음 한 번은 옮기기 전 댓글을 '본 것'으로만 표시(이미 답한 댓글에 또 답하지 않게)
        run_polls(quiet=first or os.environ.get('POLL_OFF') == '1')
        if first:
            s = load('state/seen.json', {}); s['_boot'] = '9999-12-31'; save('state/seen.json', s)
