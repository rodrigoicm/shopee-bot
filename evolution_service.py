"""Painel local da Evolution. Credenciais permanecem no backend."""
import base64
import hashlib
from io import BytesIO
from urllib.parse import quote, urlsplit
import requests
from fastapi import APIRouter, Request, Form, UploadFile, File, HTTPException
from fastapi.concurrency import run_in_threadpool
from PIL import Image
import whatsapp_service as wa
import whatsapp_groups as wg
import re
import sqlite3
import json
import socket
import ipaddress
from datetime import datetime, timezone
from database import DB_NAME, get_config, update_config

router = APIRouter(prefix='/whatsapp')


def guard(request):
    # Portal local, sem autenticação própria: não expor estas rotas na rede.
    if not request.client or request.client.host not in ('127.0.0.1', '::1'):
        raise HTTPException(403, 'Acesso exclusivamente local')
    if request.url.hostname not in ('localhost', '127.0.0.1', '::1'):
        raise HTTPException(403, 'Host não permitido')
    if request.headers.get('X-Promo-Local') != '1':
        raise HTTPException(403, 'Cabeçalho local obrigatório')
    origin = request.headers.get('origin')
    if origin and urlsplit(origin).netloc != request.url.netloc:
        raise HTTPException(403, 'Origem não permitida')


def call(method, path, **kwargs):
    try:
        r = requests.request(method, wa.EVOLUTION_API_URL + path,
                             headers={'apikey': wa.EVOLUTION_API_KEY}, timeout=30,
                             allow_redirects=False, **kwargs)
    except requests.RequestException:
        raise HTTPException(502, 'Evolution indisponível ou resposta indeterminada. Não repita um envio sem conferir o WhatsApp.')
    if not 200 <= r.status_code < 300:
        raise HTTPException(502, f'Evolution retornou HTTP {r.status_code}')
    try:
        return r.json()
    except ValueError:
        raise HTTPException(502, 'Resposta da Evolution não é JSON')


def instances():
    data = call('GET', '/instance/fetchInstances')
    if not isinstance(data, list):
        raise HTTPException(502, 'Formato inesperado das instâncias')
    return [{'name': i.get('name'), 'status': i.get('connectionStatus'),
             'messages': (i.get('_count') or {}).get('Message', 0)}
            for i in data if isinstance(i, dict) and i.get('name')]


def instance_path(name):
    if name not in {i['name'] for i in instances()}:
        raise HTTPException(400, 'Instância desconhecida')
    return quote(name, safe='')


@router.get('/status')
def status(request: Request):
    guard(request)
    root = call('GET', '/')
    return {'version': root.get('version'), 'url': wa.EVOLUTION_API_URL,
            'active': wg.active_instance(), 'instances': instances(),
            'registered': wg.groups(),
            'key_configured': bool(wa.EVOLUTION_API_KEY)}


@router.get('/groups')
def groups(request: Request, instance: str):
    guard(request)
    data = call('GET', '/group/fetchAllGroups/' + instance_path(instance),
                params={'getParticipants': 'false'})
    if not isinstance(data, list):
        raise HTTPException(502, 'Formato inesperado dos grupos')
    return [{'id': g['id'], 'name': g.get('subject') or g['id']}
            for g in data if isinstance(g, dict) and str(g.get('id', '')).endswith('@g.us')]


@router.post('/connect')
def connect(request: Request, instance: str = Form(...)):
    guard(request)
    path = instance_path(instance)
    state = call('GET', '/instance/connectionState/' + path)
    if (state.get('instance') or {}).get('state') == 'open':
        return {'message': 'Instância já conectada'}
    data = call('GET', '/instance/connect/' + path)
    qr = data.get('base64') if isinstance(data, dict) else None
    return {'message': 'Solicitação de conexão realizada. Confira o estado.',
            'qr': qr if isinstance(qr, str) and qr.startswith('data:image/png;base64,') else None}


def thumbnail(meta):
    value = meta.get('jpegThumbnail')
    kind = type(value).__name__
    try:
        if isinstance(value, dict):
            if 'data' in value:
                kind = 'Buffer/data'
                value = value['data']
            else:
                kind = 'Uint8Array/indices'
                if len(value) > 2_000_000 or set(value) != {str(i) for i in range(len(value))}:
                    raise ValueError('Índices inválidos')
                value = [value[str(i)] for i in range(len(value))]
        if isinstance(value, str):
            if value.startswith('data:image/jpeg;base64,'):
                value = value.split(',', 1)[1]
            raw = base64.b64decode(value, validate=True)
        elif isinstance(value, (list, bytes, bytearray)):
            raw = bytes(value)
        else:
            raise ValueError('Campo ausente ou formato desconhecido')
        if not raw or len(raw) > 2_000_000:
            raise ValueError('Tamanho inválido')
        with Image.open(BytesIO(raw)) as img:
            if img.format != 'JPEG' or img.width * img.height > 4_000_000:
                raise ValueError('JPEG inválido ou grande demais')
            img.load()
            w, h = img.size
        return {'format': kind, 'width': w, 'height': h, 'bytes': len(raw),
                'preview': 'data:image/jpeg;base64,' + base64.b64encode(raw).decode('ascii')}
    except (ValueError, TypeError, OSError, OverflowError) as exc:
        return {'format': kind, 'error': type(exc).__name__ + ': ' + str(exc)[:160]}


def media_length(value):
    if isinstance(value, dict):
        try:
            return (int(value['high']) & 0xffffffff) * 2**32 + (int(value['low']) & 0xffffffff)
        except (KeyError, TypeError, ValueError):
            return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def history_db():
    conn = sqlite3.connect(DB_NAME, timeout=5)
    conn.execute('CREATE TABLE IF NOT EXISTS whatsapp_media_tests (id INTEGER PRIMARY KEY, created_at TEXT, result TEXT)')
    return conn


def record_test(result):
    from contextlib import closing
    stored = dict(result)
    stored.pop('original_preview', None)
    stored.pop('processed_preview', None)
    with closing(history_db()) as conn, conn:
        conn.execute('INSERT INTO whatsapp_media_tests(created_at,result) VALUES (?,?)', (datetime.now(timezone.utc).isoformat(), json.dumps(stored, ensure_ascii=False)))
        conn.execute('DELETE FROM whatsapp_media_tests WHERE id NOT IN (SELECT id FROM whatsapp_media_tests ORDER BY id DESC LIMIT 100)')


@router.get('/media-history')
def media_history(request: Request):
    guard(request)
    from contextlib import closing
    with closing(history_db()) as conn:
        rows = conn.execute('SELECT id,created_at,result FROM whatsapp_media_tests ORDER BY id DESC LIMIT 30').fetchall()
    return [{'id': i, 'created_at': t, **json.loads(r)} for i,t,r in rows]


@router.get('/dispatch-state')
def dispatch_state(request: Request):
    guard(request)
    return {'active': get_config('is_active') == '1'}


@router.post('/dispatch-state')
def dispatch_change(request: Request, active: bool = Form(...)):
    guard(request)
    update_config('is_active', '1' if active else '0')
    return {'active': active}


def download_image(url):
    # Local operator only; reject private destinations and redirects.
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(400, 'URL HTTP(S) pública obrigatória')
    try:
        if parsed.port not in (None, 80, 443):
            raise ValueError('Porta inválida')
        addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80))
        if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
            raise ValueError('Destino privado')
        with requests.get(url, stream=True, timeout=(5, 20), allow_redirects=False) as r:
            if r.status_code != 200:
                raise ValueError('HTTP ' + str(r.status_code))
            raw = bytearray()
            for chunk in r.iter_content(65536):
                raw.extend(chunk)
                if len(raw) > 10_000_000:
                    raise ValueError('Limite de 10 MB')
        return bytes(raw)
    except (ValueError, OSError, requests.RequestException):
        raise HTTPException(400, 'Não foi possível baixar a imagem pública sem redirecionamento')


@router.get('/media-offers')
def media_offers(request: Request):
    guard(request)
    from contextlib import closing
    with closing(sqlite3.connect(DB_NAME)) as conn:
        rows = conn.execute("SELECT id,store,product_url,target_date FROM queue WHERE media_url IS NOT NULL AND media_url != '' AND COALESCE(media_type,'image')='image' ORDER BY id DESC LIMIT 100").fetchall()
    return [{'id': i, 'label': f'#{i} | {store} | {date} | {url[:100] if url else ""}'} for i,store,url,date in rows]


def offer_image(offer_id):
    from contextlib import closing
    with closing(sqlite3.connect(DB_NAME)) as conn:
        row = conn.execute("SELECT media_url FROM queue WHERE id=? AND COALESCE(media_type,'image')='image'", (offer_id,)).fetchone()
    if not row or not row[0]:
        raise HTTPException(400, 'Oferta sem imagem')
    return download_image(wa.build_ml_image_url(row[0]) or row[0])


def send_test(raw, group, instance, confirmed, source="file") :
    if not confirmed or not group.endswith('@g.us'):
        raise HTTPException(400, 'Confirme o envio para um grupo de testes')
    if not any(g['jid']==group and g['instance']==instance and g['role']=='test' and g['enabled'] for g in wg.groups()):
        raise HTTPException(400, 'Use um grupo diferente dos destinos de produção')
    path = instance_path(instance)
    try:
        with Image.open(BytesIO(raw)) as im:
            if im.width * im.height > 25_000_000:
                raise ValueError('Imagem muito grande')
            original = list(im.size)
        b64 = wa._prepare_image_hd(raw)
        jpeg = base64.b64decode(b64)
        with Image.open(BytesIO(jpeg)) as im:
            processed = list(im.size)
    except Exception:
        raise HTTPException(400, 'Imagem inválida ou grande demais')
    data = call('POST', '/message/sendMedia/' + path, json={
        'number': group, 'mediatype': 'image', 'mimetype': 'image/jpeg',
        'caption': 'PromoCuiabá — teste de miniatura', 'media': b64, 'fileName': 'teste.jpg'})
    meta = wa._find_image_message(data) or {}
    result = {'accepted': True, 'source': source, 'original': original, 'original_bytes': len(raw),
            'processed': processed, 'processed_bytes': len(jpeg),
            'sha': hashlib.sha256(jpeg).hexdigest()[:16], 'api_width': meta.get('width'),
            'api_height': meta.get('height'), 'thumbnail_present': bool(meta.get('jpegThumbnail')),
            'thumbnail': thumbnail(meta), 'api_file_bytes': media_length(meta.get('fileLength')),
            'message_id': (data.get('key') or {}).get('id') if isinstance(data, dict) else None}
    try:
        record_test(result)
    except sqlite3.Error:
        result['history_warning'] = 'Envio aceito, mas histórico não salvo. Não reenvie automaticamente.'
    with Image.open(BytesIO(raw)) as im:
        im.thumbnail((600, 600))
        buf = BytesIO()
        im.convert('RGB').save(buf, format='JPEG', quality=85)
    result['original_preview'] = 'data:image/jpeg;base64,' + base64.b64encode(buf.getvalue()).decode('ascii')
    result['processed_preview'] = 'data:image/jpeg;base64,' + b64
    return result


@router.post('/media-test')
async def media_test(request: Request, instance: str = Form(...), group: str = Form(...),
                     confirmed: bool = Form(False), image: UploadFile | None = File(None),
                     source: str = Form('file'), image_url: str = Form(''), offer_id: int = Form(0)):
    guard(request)
    if not confirmed or not any(g['jid']==group and g['instance']==instance and g['role']=='test' and g['enabled'] for g in wg.groups()):
        raise HTTPException(400, 'Confirme um grupo ativo de teste')
    try:
        if source == 'file' and image:
            raw = await image.read(10_000_001)
        elif source == 'url':
            raw = await run_in_threadpool(download_image, wa.build_ml_image_url(image_url) or image_url)
        elif source == 'offer':
            raw = await run_in_threadpool(offer_image, offer_id)
        else:
            raise HTTPException(400, 'Selecione a origem da imagem')
    finally:
        if image:
            await image.close()
    if not raw or len(raw) > 10_000_000:
        raise HTTPException(400, 'Limite de 10 MB por imagem')
    return await run_in_threadpool(send_test, raw, group, instance, confirmed, source)


@router.post('/create')
def create(request: Request, instance: str = Form(...)):
    guard(request)
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', instance):
        raise HTTPException(400, 'Nome inválido')
    if instance in {i['name'] for i in instances()}:
        raise HTTPException(400, 'Instância já existe')
    call('POST', '/instance/create', json={'instanceName':instance,'integration':'WHATSAPP-BAILEYS','qrcode':False})
    return {'message':'Instância criada. Use Conectar para solicitar QR Code.'}

@router.post('/instance-action')
def instance_action(request: Request, instance: str = Form(...), action: str = Form(...), confirmation: str = Form('')):
    guard(request)
    path=instance_path(instance)
    if action=='active':
        if not any(i['name']==instance and i['status']=='open' for i in instances()):
            raise HTTPException(400,'Conecte a instância primeiro')
        wg.set_active(instance)
    elif action in ('delete','logout','restart'):
        if confirmation!=instance:
            raise HTTPException(400,'Confirme digitando o nome da instância')
        if action in ('delete','logout') and (instance==wg.active_instance() or any(g['instance']==instance for g in wg.groups())):
            raise HTTPException(409,'Instância ativa ou vinculada a grupos. Altere os vínculos primeiro.')
        call('PUT' if action=='restart' else 'DELETE', '/instance/'+action+'/'+path)
    else:
        raise HTTPException(400,'Ação inválida')
    return {'message':'Operação aceita pela Evolution/configuração local.'}

@router.post('/group-save')
def group_save(request: Request, instance: str=Form(...), jid: str=Form(...), name: str=Form(...), role: str=Form(...), enabled: bool=Form(False), position: int=Form(10)):
    guard(request)
    path=instance_path(instance)
    if not any(g['id']==jid for g in groups(request,instance)):
        raise HTTPException(400,'Grupo não disponível nesta instância')
    try:
        wg.save(jid,name,instance,role,enabled,position)
    except ValueError as exc:
        raise HTTPException(400,str(exc))
    return {'message':'Cadastro salvo'}

@router.post('/group-remove')
def group_remove(request: Request, jid: str=Form(...)):
    guard(request)
    wg.remove(jid)
    return {'message':'Cadastro removido. Grupo WhatsApp intacto.'}
