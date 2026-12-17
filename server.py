#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""炉号生成器本地服务：所有炉号在服务端生成并立即写入 炉号台账.json，已用炉号永不重复。"""
import csv
import datetime
import io
import json
import os
import random
import re
import shutil
import socket
import string
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
LEDGER = os.path.join(BASE, '炉号台账.json')
BACKUP = os.path.join(BASE, '炉号台账.backup.json')
INDEX = os.path.join(BASE, 'index.html')
APP_ID = 'heatno-generator'

DEFAULT_PORT = 8765


def L(v):
    return {'t': 'lit', 'v': v}


def D(n):
    return [{'t': 'digit'} for _ in range(n)]


def A(n):
    return [{'t': 'alpha'} for _ in range(n)]


BUILTIN = [
    {'id': '1', 'name': '青拓 / 沪新', 'segments': [L('NY'), {'t': 'ymd'}, L('AV'), {'t': 'seq2'}], 'sample': 'NY260225AV04'},
    {'id': '2', 'name': '华菱', 'segments': [{'t': 'ym'}] + D(3) + [L('V')], 'sample': '2311871V'},
    {'id': '4', 'name': '鹏创', 'segments': [L('M')] + D(5), 'sample': 'M58252'},
    {'id': '5', 'name': '俊企 + 鑫通达', 'segments': [{'t': 'ymd'}, L('AE'), {'t': 'seq2'}], 'sample': '241005AE03'},
    {'id': '6', 'name': '龙川', 'segments': [{'t': 'ym'}] + D(4), 'sample': '26061843'},
    {'id': '7', 'name': '欧龙', 'segments': D(7), 'sample': '3209242'},
    {'id': '8', 'name': '昊宇', 'segments': D(2) + [L('-')] + D(6), 'sample': '22-415215'},
    {'id': '9', 'name': '舞阳', 'segments': [{'t': 'digit'}, {'t': 'alpha'}] + D(3) + [{'t': 'alpha'}, {'t': 'digit'}], 'sample': '5X409C8'},
    {'id': '10', 'name': '联硕', 'segments': [L('L'), {'t': 'ymd'}, L('-'), {'t': 'digit'}], 'sample': 'L220917-7'},
    {'id': '11', 'name': '青山', 'segments': [{'t': 'ymd'}, L('BE'), {'t': 'seq2'}], 'sample': '250605BE08'},
]

SEG_LEN = {'ymd': 6, 'ym': 4, 'seq2': 2, 'digit': 1, 'alpha': 1}
LIT_ALLOWED = set(string.ascii_letters + string.digits + '-_.')

state_lock = threading.Lock()
state = {'custom': [], 'used': []}


def pad2(n):
    return '%02d' % n


def months_ago(base, m):
    y, mo = base.year, base.month
    idx = y * 12 + (mo - 1) - m
    y2, mo2 = divmod(idx, 12)
    mo2 += 1
    if mo2 == 1:
        last = 31
    elif mo2 == 2:
        last = 29 if (y2 % 4 == 0 and (y2 % 100 != 0 or y2 % 400 == 0)) else 28
    elif mo2 in (4, 6, 9, 11):
        last = 30
    else:
        last = 31
    return datetime.date(y2, mo2, min(base.day, last))


def date_range(base=None):
    base = base or datetime.date.today()
    return months_ago(base, 12), months_ago(base, 3)


def rand_date(base=None):
    lo, hi = date_range(base)
    return lo + datetime.timedelta(days=random.randint(0, (hi - lo).days))


def make_candidate(segments, d):
    out = []
    for s in segments:
        t = s['t']
        if t == 'lit':
            out.append(s['v'])
        elif t == 'ymd':
            out.append(d.strftime('%y%m%d'))
        elif t == 'ym':
            out.append(d.strftime('%y%m'))
        elif t == 'digit':
            out.append(str(random.randrange(10)))
        elif t == 'alpha':
            out.append(random.choice(string.ascii_uppercase))
        elif t == 'seq2':
            out.append(pad2(random.randint(1, 10)))
    return ''.join(out)


def validate_segments(segments):
    if not isinstance(segments, list) or not (1 <= len(segments) <= 40):
        return '格式内容不合法'
    total = 0
    dynamic = 0
    for s in segments:
        if not isinstance(s, dict):
            return '格式内容不合法'
        t = s.get('t')
        if t == 'lit':
            v = s.get('v', '')
            if not isinstance(v, str) or not (1 <= len(v) <= 20):
                return '固定字符长度不合法'
            if any(c not in LIT_ALLOWED for c in v):
                return '固定字符只能包含字母、数字、连字符、下划线、点'
            total += len(v)
        elif t in SEG_LEN:
            total += SEG_LEN[t]
            if t != 'digit' and t != 'alpha':
                dynamic += 1
            else:
                dynamic += 1
        else:
            return '存在无法识别的字符位类型'
    if dynamic == 0:
        return '至少要有一位是随机的（日期、流水、随机数字或随机字母）'
    if total > 40:
        return '炉号总长度不能超过 40 位'
    return ''


def load_ledger():
    if not os.path.exists(LEDGER):
        return {'custom': [], 'used': []}
    try:
        with open(LEDGER, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:
        raise RuntimeError('炉号台账文件读取失败（%s）：%s\n为避免重号，程序不会自动重建台账，请先检查或从备份恢复该文件。' % (LEDGER, e))
    if not isinstance(data, dict) or not isinstance(data.get('custom'), list) or not isinstance(data.get('used'), list):
        raise RuntimeError('炉号台账文件格式异常：%s\n为避免重号，程序不会自动重建台账，请先检查该文件。' % LEDGER)
    return data


def save_ledger():
    tmp = LEDGER + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    if os.path.exists(LEDGER):
        try:
            shutil.copyfile(LEDGER, BACKUP)
        except Exception:
            pass
    os.replace(tmp, LEDGER)


def all_factories():
    return BUILTIN + state['custom']


def find_factory(fid):
    for f in all_factories():
        if f['id'] == fid:
            return f
    return None


def do_generate(fid, count, base=None):
    f = find_factory(fid)
    if not f:
        return None, '未找到该工厂格式'
    if not isinstance(count, int) or not (1 <= count <= 200):
        return None, '生成数量需为 1–200'
    used = set(u['no'] for u in state['used'])
    base = base or datetime.date.today()
    res = []
    batch = set()
    for _ in range(count):
        picked = None
        for _ in range(200000):
            d = rand_date(base)
            no = make_candidate(f['segments'], d)
            if no in used or no in batch:
                continue
            picked = (no, d)
            break
        if not picked:
            return None, '无法生成足够的不重复炉号：该格式可用组合已不足，请减少数量或增加随机位数'
        batch.add(picked[0])
        res.append(picked)
    now = datetime.datetime.now().isoformat(timespec='seconds')
    for no, d in res:
        state['used'].append({'no': no, 'factoryId': f['id'], 'factoryName': f['name'], 'date': d.isoformat(), 'at': now})
    save_ledger()
    items = [{'no': no, 'date': d.isoformat(), 'factoryName': f['name']} for no, d in res]
    return items, None


class Handler(BaseHTTPRequestHandler):
    server_version = 'HeatNo/2.0'

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype='application/json; charset=utf-8', extra=None):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _read_json(self):
        try:
            n = int(self.headers.get('Content-Length', '0'))
            raw = self.rfile.read(n) if n > 0 else b'{}'
            data = json.loads(raw.decode('utf-8'))
            if not isinstance(data, dict):
                return None
        except Exception:
            return None
        return data

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ('/', '/index.html'):
            try:
                with open(INDEX, 'rb') as f:
                    self._send(200, f.read(), 'text/html; charset=utf-8')
            except Exception:
                self._send(500, '缺少 index.html', 'text/plain; charset=utf-8')
            return
        if path == '/api/ping':
            cb = (parse_qs(parsed.query).get('callback') or [''])[0]
            raw = json.dumps({'app': APP_ID})
            if cb and re.match(r'^[A-Za-z0-9_$.]+$', cb):
                self._send(200, cb + '(' + raw + ');', 'application/javascript; charset=utf-8')
            else:
                self._json(200, {'app': APP_ID})
            return
        if path == '/api/state':
            with state_lock:
                lo, hi = date_range()
                self._json(200, {
                    'today': datetime.date.today().isoformat(),
                    'range': [lo.isoformat(), hi.isoformat()],
                    'factories': all_factories(),
                    'used': state['used'],
                    'ledgerPath': LEDGER,
                })
            return
        if path == '/api/export.csv':
            with state_lock:
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(['炉号', '工厂', '炉号日期', '生成时间'])
                for u in state['used']:
                    w.writerow([u['no'], u['factoryName'], u.get('date', ''), u.get('at', '').replace('T', ' ')])
            data = ('\ufeff' + buf.getvalue()).encode('utf-8')
            self._send(200, data, 'text/csv; charset=utf-8', {
                'Content-Disposition': "attachment; filename*=UTF-8''%E5%B7%B2%E7%94%A8%E7%82%89%E5%8F%B7%E6%B8%85%E5%8D%95.csv"
            })
            return
        self._json(404, {'error': 'not found'})

    def do_POST(self):
        path = self.path.split('?', 1)[0]
        if path == '/api/shutdown':
            self._json(200, {'ok': True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if path == '/api/generate':
            data = self._read_json()
            if data is None:
                self._json(400, {'error': '请求格式错误'})
                return
            with state_lock:
                try:
                    items, err = do_generate(data.get('factoryId'), data.get('count'))
                except Exception as e:
                    self._json(500, {'error': '生成失败：%s' % e})
                    return
            if err:
                self._json(400, {'error': err})
                return
            self._json(200, {'items': items, 'usedCount': len(state['used'])})
            return
        if path == '/api/factories':
            data = self._read_json()
            if data is None:
                self._json(400, {'error': '请求格式错误'})
                return
            name = (data.get('name') or '').strip()
            if not name:
                self._json(400, {'error': '请填写工厂名称'})
                return
            if len(name) > 30:
                self._json(400, {'error': '工厂名称请控制在 30 字以内'})
                return
            err = validate_segments(data.get('segments'))
            if err:
                self._json(400, {'error': err})
                return
            with state_lock:
                if len(state['custom']) >= 50:
                    self._json(400, {'error': '自定义格式已达 50 个上限'})
                    return
                for f in all_factories():
                    if f['name'] == name:
                        self._json(400, {'error': '已存在同名工厂，请换一个名称'})
                        return
                fid = 'c%d' % int(time.time() * 1000)
                while find_factory(fid):
                    fid += 'x'
                segs = [dict(s) for s in data['segments']]
                f = {'id': fid, 'name': name, 'segments': segs, 'custom': True}
                state['custom'].append(f)
                save_ledger()
            self._json(200, {'factory': f})
            return
        self._json(404, {'error': 'not found'})

    def do_DELETE(self):
        path = self.path.split('?', 1)[0]
        if path.startswith('/api/factories/'):
            fid = path[len('/api/factories/'):]
            with state_lock:
                f = next((x for x in state['custom'] if x['id'] == fid), None)
                if not f:
                    self._json(404, {'error': '只能删除自定义格式'})
                    return
                state['custom'] = [x for x in state['custom'] if x['id'] != fid]
                save_ledger()
            self._json(200, {'ok': True})
            return
        self._json(404, {'error': 'not found'})


def port_in_use(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(('127.0.0.1', port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def existing_app_port(port):
    import urllib.request
    try:
        with urllib.request.urlopen('http://127.0.0.1:%d/api/ping' % port, timeout=0.8) as r:
            data = json.loads(r.read().decode('utf-8'))
            return data.get('app') == APP_ID
    except Exception:
        return False


def main():
    global state
    try:
        state = load_ledger()
    except RuntimeError as e:
        sys.stderr.write(str(e) + '\n')
        try:
            input('按回车键退出...')
        except Exception:
            pass
        sys.exit(1)

    open_browser = '--open' in sys.argv
    port = None
    for p in range(DEFAULT_PORT, DEFAULT_PORT + 20):
        if not port_in_use(p):
            port = p
            break
        if existing_app_port(p):
            url = 'http://127.0.0.1:%d/' % p
            print('炉号生成器已在运行：%s' % url)
            if open_browser:
                webbrowser.open(url)
            return
    if port is None:
        sys.stderr.write('找不到可用端口，请关闭占用端口的程序后重试。\n')
        sys.exit(1)

    httpd = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    httpd.daemon_threads = True
    url = 'http://127.0.0.1:%d/' % port
    print('=' * 56)
    print('  炉号生成器已启动：%s' % url)
    print('  台账文件：%s' % LEDGER)
    print('  使用期间请保持本窗口打开；关闭本窗口即退出程序。')
    print('=' * 56)
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print('\n已退出。')
    finally:
        httpd.server_close()


if __name__ == '__main__':
    main()
