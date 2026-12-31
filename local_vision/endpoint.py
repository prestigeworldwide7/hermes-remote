"""Worker-facing, non-streaming chat subset. The backend is a private UNIX socket."""
import base64
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math
import re
import socket
import uuid
from typing import Any

MODEL = 'desktop-vision'
MAX_BODY = 13*1024*1024


def check(ok):
    if not ok:
        raise ValueError('invalid input')


def strict_json(raw):
    def unique(pairs):
        result = dict(pairs)
        check(len(result) == len(pairs))
        return result
    return json.loads(raw, object_pairs_hook=unique, parse_constant=lambda _: check(False))


def matches(v, s):
    if 'oneOf' in s:
        return sum(matches(v, x) for x in s['oneOf']) == 1
    if 'enum' in s and v not in s['enum']:
        return False
    if s['type'] == 'object':
        props = s['properties']
        return type(v) is dict and set(s.get('required', [])) <= set(v) <= set(props) and all(matches(x, props[k]) for k, x in v.items())
    if s['type'] == 'string':
        return type(v) is str and s.get('minLength', 0) <= len(v) <= s.get('maxLength', 4096)
    if s['type'] in ('integer','number'):
        return type(v) in ((int,) if s['type']=='integer' else (int,float)) and math.isfinite(v) and s.get('minimum',-math.inf) <= v <= s.get('maximum',math.inf)
    return s['type']=='boolean' and type(v) is bool


def schema_safe(s: dict[str, Any], depth=0):
    check(type(s) is dict and depth <= 6)
    if 'oneOf' in s:
        check(set(s)=={'oneOf'} and 0 < len(s['oneOf']) <= 12)
        for child in s['oneOf']:
            schema_safe(child, depth+1)
        return
    check(s['type'] in ('object','number','integer','string','boolean'))
    check(set(s) <= {'type','enum','description','minimum','maximum','maxLength','minLength','properties','required','additionalProperties'})
    if s['type'] == 'object':
        check(s.get('additionalProperties',False) is False and type(s['properties']) is dict and len(s['properties']) <= 16)
        check(set(s.get('required',[])) <= set(s['properties']))
        for child in s['properties'].values():
            schema_safe(child, depth+1)


def prepare(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    check(body.get('model') == MODEL and body.get('stream',False) is False and body.get('parallel_tool_calls',False) is False and body.get('tool_choice')=='required')
    tools: list[dict[str, Any]] = body['tools']
    check(type(tools) is list and 0 < len(tools) <= 8 and len(json.dumps(tools)) <= 32768)
    funcs, branches = {}, []
    for t in tools:
        f = t['function']; name = f['name']; params = f['parameters']
        check(t['type']=='function' and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}',name) and name not in funcs and params.get('type')=='object')
        schema_safe(params)
        funcs[name] = params
        branches.append(dict(type='object',properties={'name':{'type':'string','enum':[name]},'arguments':params},required=['name','arguments'],additionalProperties=False))
    messages: list[dict[str, Any]] = body['messages']
    check(type(messages) is list and [m['role'] for m in messages] in (['user'], ['system','user']))
    system = messages[0]['content'] if len(messages)==2 else ''
    check(type(system) is str and len(system)<=12000)
    text, images = [], []
    for part in messages[-1]['content']:
        if part['type']=='text':
            check(type(part['text']) is str and len(part['text'])<=16000)
            text.append(part['text'])
        else:
            check(part['type']=='image_url')
            url = part['image_url']['url']
            tag,data = url.split(',',1)
            check(tag in ('data:image/png;base64','data:image/jpeg;base64'))
            raw = base64.b64decode(data, validate=True)
            check(raw.startswith(b'\x89PNG\r\n\x1a\n' if 'png' in tag else b'\xff\xd8\xff'))
            images.append({'type':'image_url','image_url':{'url':url}})
    check(len(images)==len(text)==1)
    prompt = system+'\nFunctions: '+json.dumps([t['function'] for t in tools], separators=(',',':'))+'\n'+text[0]+'\nReturn JSON: name and arguments.'
    schema = branches[0] if len(branches)==1 else {'oneOf':branches}
    limit = body.get('max_tokens',216)
    check(type(limit) is int and 1 <= limit <= 512)
    return funcs, dict(model=MODEL, stream=False,temperature=0,seed=7,max_tokens=limit,messages=[dict(role='user',content=images+[{'type':'text','text':prompt}])],response_format={'type':'json_schema','json_schema':{'name':'tool_decision','strict':True,'schema':schema}})


def wrap(body, funcs):
    choice, = body['choices']
    check(choice['finish_reason']=='stop')
    obj = strict_json(choice['message']['content'])
    check(set(obj)=={'name','arguments'} and obj['name'] in funcs and matches(obj['arguments'],funcs[obj['name']]))
    call = dict(id='call_'+uuid.uuid4().hex,type='function',function=dict(name=obj['name'],arguments=json.dumps(obj['arguments'],allow_nan=False)))
    body['choices'] = [dict(index=0, finish_reason='tool_calls', message=dict(role='assistant',content=None,tool_calls=[call]))]
    return body


class Backend(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.host)


def send(path, route, body=None):
    con = Backend(path,timeout=42)
    try:
        con.request('POST' if body else 'GET',route,json.dumps(body).encode() if body else None,{'Content-Type':'application/json','Host':'localhost'})
        r = con.getresponse()
        return r.status, json.loads(r.read(1024*1024))
    finally:
        con.close()


class LocalServer(HTTPServer):
    backend: str


class Handler(BaseHTTPRequestHandler):
    server: LocalServer

    def log_message(self, format, *args):
        pass

    def reply(self, status, value):
        raw = json.dumps(value,allow_nan=False).encode()
        self.send_response(status)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def allowed(self):
        return self.headers.get('Host')==f'127.0.0.1:{self.server.server_port}' and not self.headers.get('Origin')

    def do_GET(self):
        if not self.allowed() or self.path not in ('/health','/props','/v1/models'):
            return self.reply(404,{})
        try:
            self.reply(*send(self.server.backend,self.path))
        except (ValueError,OSError,http.client.HTTPException):
            self.reply(503,{'error':'backend not ready'})

    def do_POST(self):
        if not self.allowed() or self.path != '/v1/chat/completions':
            return self.reply(404,{})
        try:
            size = int(self.headers['Content-Length'])
            check(0<size<=MAX_BODY and self.headers.get_content_type()=='application/json' and not self.headers.get('Transfer-Encoding'))
            funcs, req = prepare(strict_json(self.rfile.read(size)))
        except (ValueError,TypeError,AttributeError,KeyError,RecursionError):
            return self.reply(400,{'error':'unsupported request'})
        try:
            status, body = send(self.server.backend,'/v1/chat/completions',req)
            check(status==200)
            result = wrap(body,funcs)
        except (ValueError,TypeError,KeyError,AttributeError,OSError,http.client.HTTPException,RecursionError):
            return self.reply(502,{'error':'no valid model tool call'})
        self.reply(200,result)

    def setup(self):
        super().setup()
        self.connection.settimeout(45)
