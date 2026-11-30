import os, json, time, uuid, threading, base64, hmac
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests
import subprocess, shutil, tempfile


import sys, select, wave
from collections import OrderedDict

# Bounded in-memory cache: accessed only under the TTS slot.
audio_cache = OrderedDict()
CACHE_LIMIT = 4 * 1024 * 1024
cache_bytes = 0

# Dedicated persistent worker. Only the TTS request slot may communicate with it.
worker = None

def piper_worker():
    import onnxruntime as ort
    from piper import PiperVoice, SynthesisConfig
    from piper.config import PiperConfig
    model = '/voices/ru_RU-denis-medium.onnx'
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    options.add_session_config_entry('session.intra_op.allow_spinning', '0')
    options.add_session_config_entry('session.inter_op.allow_spinning', '0')
    voice = PiperVoice(session=ort.InferenceSession(model, sess_options=options, providers=['CPUExecutionProvider']), config=PiperConfig.from_dict(json.loads(Path(model+'.json').read_text())))
    print('Piper model ready (one thread)', file=sys.stderr, flush=True)
    for line in sys.stdin:
        try:
            job = json.loads(line)
            with wave.open(job['path'], 'wb') as wav:
                voice.synthesize_wav(job['text'], wav, syn_config=SynthesisConfig(length_scale=1/(1+job['rate']/100)))
            print('OK', flush=True)
        except Exception as exc:
            print('Piper worker:', type(exc).__name__, file=sys.stderr, flush=True)
            print('ERROR', flush=True)

if '--piper-worker' in sys.argv:
    piper_worker()
    raise SystemExit(0)

def start_worker():
    global worker
    if worker is None or worker.poll() is not None:
        worker = subprocess.Popen([sys.executable, __file__, '--piper-worker'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1, env={**os.environ,'OMP_NUM_THREADS':'1','OPENBLAS_NUM_THREADS':'1','MKL_NUM_THREADS':'1'})
    return worker

def stop_worker():
    global worker
    if worker is not None:
        worker.kill()
        worker.wait()
        worker.stdin.close()
        worker.stdout.close()
        worker = None

def synthesize_uncached(text, voice, rate, pitch):
    if voice == 'piper-denis':
        started = time.monotonic()
        try:
            proc = start_worker()
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'speech.wav'
                proc.stdin.write(json.dumps({'text':text,'rate':rate,'path':str(path)})+'\n')
                proc.stdin.flush()
                if not select.select([proc.stdout], [], [], 18)[0]:
                    raise TimeoutError('Piper synthesis deadline')
                if proc.stdout.readline().strip() != 'OK':
                    raise RuntimeError('Piper worker failed')
                audio = path.read_bytes()
                if len(audio) <= 44 or audio[:4] != b'RIFF':
                    raise RuntimeError('Empty WAV')
                print(f'Piper OK: {time.monotonic()-started:.2f}s', flush=True)
                return audio, 'Piper'
        except Exception as exc:
            print('Piper fallback:', type(exc).__name__, flush=True)
            stop_worker()
    return synthesize_espeak(text, voice, rate, pitch), 'eSpeak'


def synthesize(text, voice, rate, pitch):
    global cache_bytes
    cache_key = (text.strip(), voice, rate, pitch)
    if cache_key in audio_cache:
        audio, engine = audio_cache[cache_key]
        audio_cache.move_to_end(cache_key)
        return audio, engine + ' (cache)'
    audio, engine = synthesize_uncached(text, voice, rate, pitch)
    # Never cache fallback audio for a Piper request.
    if (voice != 'piper-denis' or engine == 'Piper') and len(audio) <= CACHE_LIMIT:
        while audio_cache and cache_bytes + len(audio) > CACHE_LIMIT:
            _, (old, _) = audio_cache.popitem(last=False)
            cache_bytes -= len(old)
        audio_cache[cache_key] = (audio, engine)
        cache_bytes += len(audio)
    return audio, engine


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
                    stage='Локальная озвучка'; tts_start = time.monotonic(); audio, engine = synthesize(text,voice,rate,pitch)
                    print(f'TTS {engine}: {time.monotonic()-tts_start:.2f}s; chars={len(text)}', flush=True)
                finally: tts_slots.release()
                self.send_response(200); self.send_header('Content-Type','audio/wav'); self.send_header('X-TTS-Engine',engine); self.send_header('Content-Length',str(len(audio))); self.send_header('Cache-Control','no-store'); self.end_headers(); self.wfile.write(audio); return
            payload={'model':'GigaChat','messages':data['messages'],'max_tokens':120}
            url='https://gigachat.devices.sberbank.ru/api/v1/chat/completions'
            chat_start = time.monotonic(); stage='Авторизация'; t=get_token()
            stage='Запрос GigaChat'
            def call(t): return requests.post(url,headers={'Authorization':'Bearer '+t,'Accept':'application/json'},json=payload,verify=CA,timeout=(15,45))
            r=call(t)
            if r.status_code==401:
                stage='Повторная авторизация'; t=get_token(True); stage='Запрос GigaChat'; r=call(t)
            if not r.ok: return self.reply(502,{'error':'GigaChat: HTTP '+str(r.status_code)})
            stage='Разбор ответа'; result=r.json(); print(f'GigaChat: {time.monotonic()-chat_start:.2f}s', flush=True)
            return self.reply(200,result)
        except (BrokenPipeError, ConnectionResetError): pass
        except Exception as e:
            detail=str(e) if isinstance(e,RuntimeError) else type(e).__name__
            msg=stage+': '+detail
            print(msg,flush=True)
            try: self.reply(502,{'error':msg})
            except OSError: pass


# Load the model concurrently with HTTP startup.
try:
    start_worker()
except OSError as exc:
    print('Piper startup:', type(exc).__name__, flush=True)

ThreadingHTTPServer(('0.0.0.0', int(os.environ.get('PORT','10000'))), Handler).serve_forever()
