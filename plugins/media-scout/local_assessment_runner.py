"""Private runner, launched only inside Scout's disposable Bubblewrap namespace."""
import http.client
import json
import os
import socket
import subprocess
import sys
import time

ADDRESS = ('127.0.0.1', 18171)
SERVER = '/usr/local/lib/ollama/llama-server'
CPU_BACKENDS = {'/usr/local/lib/ollama/libggml-cpu-x64.so', '/usr/local/lib/ollama/libggml-cpu-haswell.so'}


def request(method, path, body=None, timeout=2):
    conn = http.client.HTTPConnection(*ADDRESS, timeout=timeout)
    try:
        conn.request(method, path, body, {'Content-Type': 'application/json'})
        response = conn.getresponse()
        content = response.read(8193)
        if response.status != 200 or len(content) > 8192:
            raise ValueError('invalid local response')
        return json.loads(content)
    finally:
        conn.close()


def completion(body):
    try:
        result = request('POST', '/v1/chat/completions', body, timeout=28)
    except TimeoutError:
        return {'error': 'completion_timeout'}
    except (OSError, ValueError, http.client.HTTPException):
        return {'error': 'completion_unavailable'}
    measured = result.get('usage') if isinstance(result, dict) else None
    usage = {key: (measured[key] if isinstance(measured, dict) and type(measured.get(key)) is int
                   and 0 <= measured[key] <= 4096 else None)
             for key in ('prompt_tokens', 'completion_tokens')}
    try:
        choice = result['choices'][0]
        message = choice['message']
        finish = choice['finish_reason']
        if not isinstance(message, dict):
            raise TypeError('invalid completion message')
        if finish != 'stop' or 'tool_calls' in message:
            return {'error': 'incomplete_completion', 'usage': usage}
        content = message['content']
    except (KeyError, IndexError, TypeError):
        return {'error': 'invalid_output', 'usage': usage}
    if not isinstance(content, str) or len(content) > 4096:
        return {'error': 'invalid_output', 'usage': usage}
    return {'content': content, 'usage': usage}


def main():
    # No production model server, credentials, network interfaces or inherited proxy.
    if (socket.if_nameindex() != [(1, 'lo')] or not os.path.isfile('/model.gguf')
            or len(sys.argv) != 2 or sys.argv[1] not in CPU_BACKENDS):
        raise RuntimeError('local namespace required')
    request_body = sys.stdin.buffer.read(12289)
    if len(request_body) > 12288:
        raise ValueError('prompt limit')
    with subprocess.Popen([SERVER, '--model', '/model.gguf', '--alias', 'scout-local',
                           '--host', ADDRESS[0], '--port', str(ADDRESS[1]), '--no-webui',
                           '--no-webui-mcp-proxy', '--parallel', '1', '--ctx-size', '4096',
                           '--gpu-layers', '0', '--threads', '2', '--threads-batch', '2'],
                          env={'LD_LIBRARY_PATH': '/usr/local/lib/ollama',
                               'GGML_BACKEND_PATH': sys.argv[1],
                               'HOME': '/tmp', 'PATH': '/usr/bin'},
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as server:
        try:
            until = time.monotonic() + 16
            while True:
                if server.poll() is not None or time.monotonic() >= until:
                    print(json.dumps({'error': 'startup_unavailable'}))
                    return
                try:
                    request('GET', '/health', timeout=0.5)
                    break
                except (OSError, ValueError, http.client.HTTPException):
                    time.sleep(.15)
            print(json.dumps(completion(request_body), ensure_ascii=False))
        finally:
            if server.poll() is None:
                server.kill()


if __name__ == '__main__':
    main()
