import os, json, time, uuid, threading, base64, hmac
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests
import subprocess, shutil, tempfile


def synthesize(text, voice, rate, pitch):
    if voice == 'piper-denis':
        try:
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'speech.wav'
                subprocess.run(['piper', '-m', '/voices/ru_RU-denis-medium.onnx', '--output-file', str(path), '--length-scale', str(1/(1+rate/100))], input=(text.replace('\n',' ')+'\n').encode('utf-8'), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=5, check=True, env={**os.environ, 'OMP_NUM_THREADS':'1', 'OPENBLAS_NUM_THREADS':'1'})
                audio = path.read_bytes()
                if len(audio) > 44 and audio[:4] == b'RIFF':
                    return audio
                raise RuntimeError('Empty WAV')
        except Exception as exc:
            print('Piper fallback:', type(exc).__name__, flush=True)
    return synthesize_espeak(text, voice, rate, pitch)


def synthesize_espeak(text, voice, rate, pitch):
    engine = shutil.which('espeak-ng') or shutil.which('espeak')
    if not engine:
        raise RuntimeError('Движок не установлен: переключите Render на Docker')
    variant = 'ru+f3' if voice == 'ru-RU-SvetlanaNeural' else 'ru+m3'
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'speech.wav'
        subprocess.run([engine, '-v', variant, '-s', str(round(155*(1+rate/100))), '-p', str(max(0,min(99,50+pitch))), '-w', str(path), '--stdin'], input=text.encode('utf-8'), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=5, check=True)
        audio = path.read_bytes()
    if len(audio) < 44 or audio[:4] != b'RIFF':
        raise RuntimeError('Пустой WAV')
    return audio

tts_slots = threading.BoundedSemaphore(1)

key = os.environ.get('GIGA_KEY','').strip()
password = os.environ.get('ROBOT_PASSWORD','')
ORIGIN = os.environ.get('RENDER_EXTERNAL_URL','').rstrip('/')
if not key or not password or not ORIGIN:
    raise SystemExit('Set GIGA_KEY, ROBOT_PASSWORD and RENDER_EXTERNAL_URL')
AUTH = 'Basic ' + base64.b64encode(('robot:'+password).encode()).decode()
CA = os.environ.get('GIGA_CA_FILE') or ('/etc/secrets/giga-ca.crt' if Path('/etc/secrets/giga-ca.crt').is_file() else True)
HTML = Path(__file__).with_name('index.html').read_bytes()
lock = threading.Lock()
token = ''
expires = 0

def get_token(force=False):
    global token, expires
    with lock:
        if force or not token or time.time() >= expires:
            r = requests.post('https://ngw.devices.sberbank.ru:9443/api/v2/oauth', headers={'Authorization':'Basic '+key,'RqUID':str(uuid.uuid4()),'Accept':'application/json','Content-Type':'application/x-www-form-urlencoded'}, data={'scope':os.environ.get('GIGA_SCOPE','GIGACHAT_API_PERS').strip()}, verify=CA, timeout=20)
            if not r.ok:
                try:
                    code = r.json().get('code')
                except (ValueError, AttributeError):
                    code = None
                descriptions = {1: 'Некорректный формат scope', 4: 'Не удалось декодировать ключ', 5: 'Не указан scope', 6: 'Ключ не соответствует данным API', 7: 'Ключ не соответствует версии API (scope)'}
                detail = descriptions.get(code, 'Причина не определена') if isinstance(code, int) else 'Причина не определена'
                raise RuntimeError('GigaChat HTTP '+str(r.status_code)+'; код '+(str(code) if isinstance(code, int) else 'не указан')+'; '+detail)
            token = r.json()['access_token']
            expires = time.time()+25*60
        return token

class Handler(BaseHTTPRequestHandler):
    def authorized(self):
        supplied = self.headers.get('Authorization','')
        return hmac.compare_digest(supplied.encode(), AUTH.encode())
    def challenge(self):
        self.send_response(401); self.send_header('WWW-Authenticate', 'Basic realm="Robot"'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length','0'); self.end_headers()
    def do_GET(self):
        if self.path.split('?')[0] == '/health': return self.reply(200, {'ok': True})
        if not self.authorized(): return self.challenge()
        if self.path.split('?')[0] in ('/','/index.html'):
            self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.end_headers(); self.wfile.write(HTML)
        else: self.send_error(404)
    def reply(self, status, data):
        body=json.dumps(data,ensure_ascii=False).encode()
        self.send_response(status); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Content-Length',str(len(body))); self.send_header('Cache-Control','no-store'); self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        if self.path not in ('/api/chat','/api/tts'): return self.reply(404,{'error':'Неверный адрес'})
        if not self.authorized(): return self.challenge()
        if self.headers.get('Origin') != ORIGIN: return self.reply(403,{'error':'Недопустимый источник запроса'})
        stage='Чтение запроса'
        try:
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<=65536: return self.reply(400,{'error':'Размер запроса недопустим'})
            data=json.loads(self.rfile.read(n))
            if self.path == '/api/tts':
                text = data.get('text', '')
                if not isinstance(text, str) or not 0 < len(text.strip()) <= 2000: return self.reply(400, {'error':'Недопустимый текст озвучки'})
                voice = data.get('voice')
                if voice not in ('piper-denis','ru-RU-DmitryNeural','ru-RU-SvetlanaNeural'): voice = 'ru-RU-DmitryNeural'
                rate = max(-30,min(40,int(data.get('rate',0))))
                pitch = max(-30,min(30,int(data.get('pitch',0))))
                if not tts_slots.acquire(blocking=False): return self.reply(429, {'error':'Озвучка занята'})
                try:
                    stage='Локальная озвучка'; audio = synthesize(text,voice,rate,pitch)
                finally: tts_slots.release()
                self.send_response(200); self.send_header('Content-Type','audio/wav'); self.send_header('Content-Length',str(len(audio))); self.send_header('Cache-Control','no-store'); self.end_headers(); self.wfile.write(audio); return
            payload={'model':'GigaChat','messages':data['messages'],'max_tokens':180}
            url='https://gigachat.devices.sberbank.ru/api/v1/chat/completions'
            stage='Авторизация'; t=get_token()
            stage='Запрос GigaChat'
            def call(t): return requests.post(url,headers={'Authorization':'Bearer '+t,'Accept':'application/json'},json=payload,verify=CA,timeout=(15,45))
            r=call(t)
            if r.status_code==401:
                stage='Повторная авторизация'; t=get_token(True); stage='Запрос GigaChat'; r=call(t)
            if not r.ok: return self.reply(502,{'error':'GigaChat: HTTP '+str(r.status_code)})
            stage='Разбор ответа'; result=r.json()
            return self.reply(200,result)
        except (BrokenPipeError, ConnectionResetError): pass
        except Exception as e:
            detail=str(e) if isinstance(e,RuntimeError) else type(e).__name__
            msg=stage+': '+detail
            print(msg,flush=True)
            try: self.reply(502,{'error':msg})
            except OSError: pass


ThreadingHTTPServer(('0.0.0.0', int(os.environ.get('PORT','10000'))), Handler).serve_forever()
