"""Start and stop our own model only. Send two generated PNGs, never desktop data."""
import base64
import http.client
import json
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time
import zlib

ROOT = Path(__file__).resolve().parent
MODEL = 'desktop-vision'


def image(rgb):
    def chunk(tag, data):
        return struct.pack('!I', len(data)) + tag + data + struct.pack('!I', zlib.crc32(tag + data))
    rows = b''.join(b'\0' + b''.join(bytes(rgb if 25 <= x < 199 and 32 <= y < 192 else (248,248,248))
                    for x in range(224)) for y in range(224))
    png = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR',struct.pack('!2I5B',224,224,8,2,0,0,0)) + chunk(b'IDAT',zlib.compress(rows)) + chunk(b'IEND',b'')
    return 'data:image/png;base64,' + base64.b64encode(png).decode()


def request(port, path, payload=None):
    con = http.client.HTTPConnection('127.0.0.1', port, timeout=45)
    try:
        con.request('GET' if payload is None else 'POST', path, None if payload is None else json.dumps(payload), {'Content-Type':'application/json'})
        res = con.getresponse()
        return res.status, json.loads(res.read())
    finally:
        con.close()


def run(port):
    with socket.socket() as guard:
        guard.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        guard.bind(('127.0.0.1', port))  # do not send anything to an occupied port
    p = subprocess.Popen([sys.executable, '-B', str(ROOT/'runner.py'), 'serve', '--port', str(port)])
    try:
        end = time.monotonic() + 90
        while time.monotonic() < end:
            if p.poll() is not None:
                raise RuntimeError('runner exited before ready')
            try:
                if request(port,'/health')[0] == 200:
                    break
            except OSError:
                pass
            time.sleep(.25)
        else:
            raise TimeoutError('runner not ready')
        status, props = request(port, '/props')
        assert status == 200 and props['modalities']['vision'] is True, props.get('modalities')
        status, models = request(port, '/v1/models')
        assert status == 200 and MODEL in [m['id'] for m in models['data']]
        tool = {'type':'function','function':{'name':'report_color','description':'Record the color of the pictured tile.', 'parameters':{'type':'object','properties':{'color':{'type':'string','enum':['blue','green','red','yellow']}},'required':['color'],'additionalProperties':False}}}
        for expected, rgb in [('blue',(0,0,255)),('red',(255,0,0))]:
            payload = dict(model=MODEL, tools=[tool], tool_choice='required', parallel_tool_calls=False, stream=False, temperature=0, seed=7, max_tokens=100, messages=[{'role':'user','content':[{'type':'text','text':'What color is the large rectangular tile? Report its color.'},{'type':'image_url','image_url':{'url':image(rgb)}}]}])
            start = time.monotonic()
            status, body = request(port,'/v1/chat/completions',payload)
            assert status == 200, (status,body)
            choice = body['choices'][0]
            assert choice['finish_reason'] == 'tool_calls', choice
            call, = choice['message']['tool_calls']
            args = json.loads(call['function']['arguments'])
            assert call['type'] == 'function' and call['function']['name'] == 'report_color' and args == {'color':expected}, call
            print(f"{expected} tile -> report_color({args}); {time.monotonic()-start:.1f}s", flush=True)
    finally:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(8)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()


if __name__ == '__main__':
    run(8080)
