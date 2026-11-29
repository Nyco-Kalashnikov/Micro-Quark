
"""
mini_quark_agents — multi-instância (agentes + bots do Discord), módulos de ferramentas e dados do painel.
Só biblioteca padrão. Coloque ao lado de mini_quark_cli.py; mini_quark_web.py carrega este arquivo sozinho.

Dados:  ~/.mini_quark/agents.json   (agentes, tokens, memórias, sessões; arquivo 0600)
        ~/.mini_quark/modules/*.py  (módulos de ferramenta)

Contrato de um módulo (NOME.py):
    SCHEMA = {"name": "NOME", "description": "...", "parameters": {"type": "object", "properties": {...}, "required": [...]}}
    def run(args): return "texto"
O SCHEMA é lido com ast (sem executar o arquivo). O código só roda em subprocesso, e só depois de aprovado;
se o arquivo mudar, a aprovação é revogada (hash SHA-256).
"""
import ast
import base64
import hashlib
import json
import os
import random
import re
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import deque

import mini_quark_cli as mq

AGENTS_FILE = os.path.join(mq.HOME, "agents.json")
MODULES_DIR = os.path.join(mq.HOME, "modules")
LOCK = threading.RLock()
MAX_HIST, MAX_ROUNDS = 40, 6
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,38}$")
DB = {"agents": {}, "pos": {}, "modules": {}}
INST = {}
S_ = {"type": "string"}

# Ferramentas que um agente pode receber. Terminal/código/MCP ficam de fora DE PROPÓSITO:
# um bot do Discord aceita texto de qualquer pessoa do servidor.
BUILTIN = ["lembrar", "consultar_teia", "pesquisar_web", "ler_url"]
LOCAL = {
    "lembrar": mq.tool_schema("lembrar", "Salva uma memória permanente deste agente.",
                              {"rotulo": S_, "descricao": S_, "importancia": {"type": "number"}}, ["rotulo", "descricao"]),
    "consultar_teia": mq.tool_schema("consultar_teia", "Lista as memórias salvas deste agente.", {}, []),
}


# ═════════════════════════════ persistência ═════════════════════════════
def db_load():
    try:
        with open(AGENTS_FILE, encoding="utf-8") as f:
            DB.update(json.load(f))
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"[agentes] agents.json ilegível ({e}); começando vazio.")


def db_save():
    with LOCK:
        os.makedirs(mq.HOME, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=mq.HOME, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(DB, f, ensure_ascii=False, indent=1)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, AGENTS_FILE)


# ═════════════════════════════ módulos de ferramenta ═════════════════════════════
RUNNER = '''
import importlib.util, json, sys, traceback
try:
    s = importlib.util.spec_from_file_location("m", sys.argv[1]); m = importlib.util.module_from_spec(s); s.loader.exec_module(m)
    r = {"ok": True, "out": str(m.run(json.load(sys.stdin)))}
except BaseException:
    r = {"ok": False, "out": traceback.format_exc()[-1500:]}
print(json.dumps(r))
'''


def _schema(src, name):
    try:
        tree = ast.parse(src)
        has_run = any(isinstance(n, ast.FunctionDef) and n.name == "run" for n in tree.body)
        for n in tree.body:
            if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "SCHEMA" for t in n.targets):
                s = ast.literal_eval(n.value)
                if (has_run and isinstance(s, dict) and s.get("name") == name and s.get("description")
                        and isinstance(s.get("parameters", {}), dict)):
                    return s
    except (SyntaxError, ValueError):
        pass
    return None


def module_list():
    out = []
    if not os.path.isdir(MODULES_DIR):
        return out
    for fn in sorted(os.listdir(MODULES_DIR)):
        name = fn[:-3]
        if not fn.endswith(".py") or not NAME_RE.match(name):
            continue
        try:
            with open(os.path.join(MODULES_DIR, fn), "rb") as f:
                raw = f.read()
        except OSError:
            continue
        sha = hashlib.sha256(raw).hexdigest()
        meta = DB["modules"].get(name, {})
        schema = _schema(raw.decode("utf-8", "replace"), name)
        approved = bool(schema) and meta.get("sha") == sha
        out.append({"name": name, "schema": schema, "valid": bool(schema), "approved": approved,
                    "changed": bool(meta.get("sha")) and meta.get("sha") != sha,
                    "enabled": approved and bool(meta.get("enabled")),
                    "description": (schema or {}).get("description", "")})
    return out


def exec_module(name, args, timeout=30):
    """Roda o módulo em subprocesso isolado (-I), pasta temporária, ambiente mínimo, com timeout.
    Isolamento de processo, NÃO sandbox de verdade: o código ainda enxerga rede e disco do usuário."""
    path = os.path.join(MODULES_DIR, name + ".py")
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "LANG") if k in os.environ}
    with tempfile.TemporaryDirectory() as td:
        try:
            p = subprocess.run([sys.executable, "-I", "-c", RUNNER, path], input=json.dumps(args), text=True,
                               capture_output=True, timeout=timeout, cwd=td, env=env, encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            return {"ok": False, "out": f"tempo limite de {timeout}s excedido"}
    try:
        r = json.loads(p.stdout.strip().splitlines()[-1])
        return {"ok": bool(r["ok"]), "out": str(r["out"])[:8000]}
    except Exception:
        return {"ok": False, "out": (p.stderr or p.stdout or f"exit {p.returncode}")[-2000:]}


# ═════════════════════════════ memória e ferramentas do agente ═════════════════════════════
def mem_add(a, label, desc, imp):
    try:
        imp = max(1, min(5, int(imp or 2)))
    except (TypeError, ValueError):
        imp = 2
    with LOCK:
        a["memory"].append({"label": str(label)[:80], "description": str(desc)[:500], "importance": imp})
        del a["memory"][:-200]
    db_save()


def mem_text(a):
    top = sorted(a["memory"], key=lambda m: -m["importance"])[:40]
    return "\n".join(f"- {m['label']} (Imp: {m['importance']}): {m['description']}" for m in top)


def allowed(a):
    mods = {m["name"]: m for m in module_list() if m["enabled"]}
    names = [n for n in a.get("tools", []) if n in LOCAL or (n in BUILTIN and n in mq.EXTRA_TOOLS) or n in mods]
    return names, mods


def agent_tools(a):
    names, mods = allowed(a)
    out = []
    for n in names:
        if n in LOCAL:
            out.append(LOCAL[n])
        elif n in mods:
            s = mods[n]["schema"]
            pr = s.get("parameters", {})
            out.append(mq.tool_schema(n, s["description"], pr.get("properties", {}), pr.get("required", [])))
        else:
            out.append(mq.EXTRA_TOOLS[n][0])
    return out


def run_tool(a, name, args):
    names, _ = allowed(a)
    if name not in names:
        return "Erro: ferramenta não permitida para este agente."
    if name == "lembrar":
        mem_add(a, args.get("rotulo") or "Conceito", args.get("descricao") or "", args.get("importancia"))
        return "Memória salva."
    if name == "consultar_teia":
        return mem_text(a) or "(sem memórias)"
    if name in mq.EXTRA_TOOLS:
        return str(mq.EXTRA_TOOLS[name][1](args))
    r = exec_module(name, args)
    return ("" if r["ok"] else "[Erro do módulo]\n") + r["out"]


# ═════════════════════════════ chamada ao modelo (por agente, sem estado global) ═════════════════════════════
def agent_api(a, messages, tools):
    p = a["provider"] if a["provider"] in mq.PROVIDERS else "openrouter"
    pv = mq.PROVIDERS[p]
    base = ((mq.cfg("baseUrl") if p == "custom" else pv["url"]) or "").strip().rstrip("/")
    url = base if base.endswith("/chat/completions") else base + "/chat/completions"
    model = a.get("model") or mq.saved_model(p)
    body = {"model": model, "messages": messages, "temperature": 0.7, "max_tokens": 1024}
    if tools:
        body.update(tools=tools, tool_choice="auto")
    if p == "openai" and re.match(r"(o\d|gpt-5)", model):
        body["max_completion_tokens"] = body.pop("max_tokens")
        body.pop("temperature")
    key = mq.api_key(p)
    headers = {"Content-Type": "application/json", "User-Agent": "mini-quark-agents"}
    if not (pv.get("anon") and key == pv.get("nokey")):
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(url, json.dumps(body).encode(), headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            j = json.load(r)
    except urllib.error.HTTPError as e:
        msg = ""
        try:
            msg = json.loads(e.read().decode("utf-8", "replace")).get("error", {}).get("message", "")
        except Exception:
            pass
        raise RuntimeError(f"API {pv['nome']} ({e.code}) {msg}".strip())
    except urllib.error.URLError as e:
        raise RuntimeError(f"sem conexão com {pv['nome']}: {e.reason}")
    if not isinstance(j, dict):
        raise RuntimeError(f"Resposta inválida da API {pv['nome']}: esperado um objeto JSON.")
    if j.get("error"):
        error = j["error"]
        detail = error.get("message") if isinstance(error, dict) else str(error)
        raise RuntimeError(f"API {pv['nome']}: {str(detail or 'erro sem detalhes')[:1000]}")
    choices = j.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        detail = j.get("message") or j.get("detail")
        fields = ", ".join(sorted(j.keys())) or "(nenhum)"
        reason = str(detail)[:500] if detail else f"campos recebidos: {fields}"
        raise RuntimeError(
            f"Resposta inesperada da API {pv['nome']} para o modelo {model!r}: "
            f"'choices' ausente ou inválido; {reason}")
    message = choices[0].get("message")
    if not isinstance(message, dict):
        raise RuntimeError(f"Resposta inválida da API {pv['nome']}: 'choices[0].message' ausente.")
    resolved_model = j.get("model")
    print(
        f"[API] Requested: {model} | "
        f"Resolved: {resolved_model or 'not reported'}",
        flush=True)
    return message, resolved_model


def sys_prompt(a):
    base = a.get("prompt") or f"You are {a['name']}, a helpful assistant. Be direct."
    mem = mem_text(a)
    out = base + (f"\n\nMemórias deste agente:\n{mem}" if mem else "") + f"\n\nData atual: {time.strftime('%Y-%m-%d %H:%M')}."
    if a["kind"] == "discord":
        out += " Você está no Discord: responda em menos de 1900 caracteres quando possível."
    return out


def chat(a, skey, text, on_model=None):
    with LOCK:
        hist = a["sessions"].setdefault(skey, [])
        hist.append({"role": "user", "content": text})
        msgs = [{"role": "system", "content": sys_prompt(a)}] + hist[-MAX_HIST:]
    tools, reply = agent_tools(a), ""
    for _ in range(MAX_ROUNDS):
        m, resolved_model = agent_api(a, msgs, tools)
        if on_model:
            on_model(resolved_model)
        calls = m.get("tool_calls")
        if not calls:
            reply = m.get("content") or ""
            break
        msgs.append({"role": "assistant", "content": m.get("content"), "tool_calls": calls})
        for tc in calls:
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
                res = run_tool(a, tc["function"]["name"], args if isinstance(args, dict) else {})
            except Exception as e:
                res = f"Erro ao executar a ferramenta: {e}"
            msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": str(res)[:8000]})
    reply = reply.strip() or "(sem resposta)"
    with LOCK:
        hist.append({"role": "assistant", "content": reply})
        del hist[:-MAX_HIST]
    db_save()
    return reply


# ═════════════════════════════ Discord: WebSocket mínimo + REST ═════════════════════════════
class WSClosed(OSError):
    def __init__(self, code):
        super().__init__(f"conexão fechada (código {code})")
        self.code = code


class WS:
    def __init__(self, host, path):
        raw = socket.create_connection((host, 443), timeout=30)
        self.s = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nUser-Agent: mini-quark\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            d = self.s.recv(4096)
            if not d:
                raise OSError("o gateway fechou durante o handshake")
            buf += d
        head, self.buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise OSError("handshake WebSocket recusado")
        self.s.settimeout(None)   # leitura bloqueante; close() de outra thread a destrava
        self.wl = threading.Lock()

    def _read(self, n):
        while len(self.buf) < n:
            d = self.s.recv(65536)
            if not d:
                raise OSError("conexão encerrada pelo servidor")
            self.buf += d
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, data, op=1):
        data = data.encode() if isinstance(data, str) else data
        ln = len(data)
        hdr = bytes([0x80 | op])
        hdr += bytes([0x80 | ln]) if ln < 126 else bytes([0x80 | 126]) + struct.pack(">H", ln) if ln < 65536 \
            else bytes([0x80 | 127]) + struct.pack(">Q", ln)
        mask = os.urandom(4)
        with self.wl:
            self.s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self):
        msg = b""
        while True:
            b1, b2 = self._read(2)
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read(8))[0]
            data, op = self._read(ln), b1 & 0x0F
            if op == 8:
                raise WSClosed(struct.unpack(">H", data[:2])[0] if len(data) >= 2 else 0)
            if op == 9:
                self.send(data, 0xA)
                continue
            if op == 0xA:
                continue
            msg += data
            if b1 & 0x80:
                return msg.decode("utf-8", "replace")

    def close(self):
        for fn in (lambda: self.s.shutdown(socket.SHUT_RDWR), self.s.close):
            try:
                fn()
            except OSError:
                pass


def discord_rest(token, method, path, body=None):
    for _ in range(3):
        req = urllib.request.Request("https://discord.com/api/v10" + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": "Bot " + token, "Content-Type": "application/json",
                                              "User-Agent": "DiscordBot (https://github.com/mini-quark, 1.0)"})
        try:
            urllib.request.urlopen(req, timeout=20).read()
            return
        except urllib.error.HTTPError as e:
            if e.code != 429:
                raise
            try:
                wait = float(json.loads(e.read()).get("retry_after", 1))
            except Exception:
                wait = 1.0
            time.sleep(min(wait, 10))


def chunks(t, n=1900):
    t, out = t.strip() or "(vazio)", []
    while len(t) > n:
        cut = t.rfind("\n", 0, n)
        cut = cut if cut > n // 2 else n
        out.append(t[:cut])
        t = t[cut:].lstrip("\n")
    return out + [t]


FATAL = {4004: "token inválido", 4010: "shard inválido", 4011: "bot em servidores demais para 1 shard",
         4012: "versão da API inválida",
         4013: "intents inválidos",
         4014: "intent 'Message Content' não habilitado: ative em Developer Portal ▸ Bot ▸ Privileged Gateway Intents"}


class Instance:
    def __init__(self, a):
        self.a = a
        self.running = self.ready = False
        self.n_think = self.n_resp = 0
        self.resolved_model = None
        self.err, self.me, self.ws, self.seq = "", None, None, None
        self.log = deque(maxlen=30)
        self.stop_ev, self.locks, self.thread = threading.Event(), {}, None

    # ---- estado ----
    @property
    def status(self):
        if not self.running or (self.a["kind"] == "discord" and not self.ready):
            return "offline"
        return "thinking" if self.n_think else "responding" if self.n_resp else "active"

    def detail(self):
        return self.err or ("conectando…" if self.running and not self.ready else "")

    def _log(self, m):
        self.log.append(f"{time.strftime('%H:%M:%S')} {m}")

    def _bump(self, field, d):
        with LOCK:
            setattr(self, field, getattr(self, field) + d)

    def _slock(self, k):
        with LOCK:
            return self.locks.setdefault(k, threading.Lock())

    # ---- ciclo de vida ----
    def start(self):
        if self.running:
            return
        self.stop_ev, self.err, self.running = threading.Event(), "", True
        if self.a["kind"] == "discord":
            if not self.a.get("token"):
                self.running = False
                raise ValueError("defina o token do bot antes de iniciar")
            self.thread = threading.Thread(target=self._run, args=(self.stop_ev,), daemon=True)
            self.thread.start()
        else:
            self.ready = True
        self._log("iniciado")

    def stop(self):
        self.stop_ev.set()
        self.running = self.ready = False
        if self.ws:
            self.ws.close()
        self._log("encerrado")

    # ---- conversa (usada pelo painel e pelo Discord) ----
    def ask(self, skey, text):
        with self._slock(skey):
            self._bump("n_think", 1)
            try:
                self._set_resolved_model(None)
                return chat(self.a, skey, text, self._set_resolved_model)
            finally:
                self._bump("n_think", -1)

    def _set_resolved_model(self, model):
        with LOCK:
            self.resolved_model = model

    def say(self, text):
        if not self.running:
            raise ValueError("instância parada: inicie primeiro")
        if not text.strip():
            raise ValueError("mensagem vazia")
        return self.ask("painel", text)

    # ---- Discord ----
    def _run(self, ev):
        backoff = 1
        while not ev.is_set():
            try:
                self._session(ev)
                backoff = 1
            except WSClosed as e:
                if e.code in FATAL:
                    self.err = f"{FATAL[e.code]} ({e.code})"
                    self._log(self.err)
                    ev.set()
                    break
                self.err = str(e)
            except Exception as e:
                if not ev.is_set():
                    self.err = f"{type(e).__name__}: {e}"
                    self._log(f"desconectado: {self.err}")
            if ev.wait(backoff):
                break
            backoff = min(backoff * 2, 60)
        if ev is self.stop_ev:
            self.running = self.ready = False

    def _session(self, ev):
        self.ws = ws = WS("gateway.discord.gg", "/?v=10&encoding=json")
        done, self.seq = threading.Event(), None
        try:
            hello = json.loads(ws.recv())
            interval = hello["d"]["heartbeat_interval"] / 1000

            def beat():
                if done.wait(interval * random.random()):
                    return
                while True:
                    try:
                        ws.send(json.dumps({"op": 1, "d": self.seq}))
                    except OSError:
                        return
                    if done.wait(interval):
                        return
            threading.Thread(target=beat, daemon=True).start()
            ws.send(json.dumps({"op": 2, "d": {"token": self.a["token"], "intents": (1 << 0) | (1 << 9) | (1 << 12) | (1 << 15),
                                               "properties": {"os": sys.platform, "browser": "mini-quark", "device": "mini-quark"}}}))
            while not ev.is_set():
                m = json.loads(ws.recv())
                if m.get("s") is not None:
                    self.seq = m["s"]
                if m["op"] == 0:
                    self._dispatch(m["t"], m["d"])
                elif m["op"] == 1:
                    ws.send(json.dumps({"op": 1, "d": self.seq}))
                elif m["op"] in (7, 9):
                    raise OSError("o gateway pediu para reconectar")
        finally:
            done.set()
            self.ready = False
            ws.close()

    def _dispatch(self, t, d):
        if t == "READY":
            self.me, self.ready, self.err = d["user"], True, ""
            self._log(f"online como {self.me['username']}")
        elif t == "MESSAGE_CREATE":
            self._on_message(d)

    def _on_message(self, d):
        if not self.me or (d.get("author") or {}).get("bot"):
            return
        dm = "guild_id" not in d
        mentioned = any(u["id"] == self.me["id"] for u in d.get("mentions", []))
        if not dm and self.a["reply"] == "mention" and not mentioned:
            return
        text = re.sub(rf"<@!?{self.me['id']}>", "", d.get("content") or "").strip()
        if not text:
            return
        who = d["author"].get("global_name") or d["author"]["username"]
        skey = f"dm:{d['author']['id']}" if dm else f"ch:{d['channel_id']}"
        threading.Thread(target=self._reply, args=(d["channel_id"], skey, text if dm else f"{who}: {text}"), daemon=True).start()

    def _reply(self, ch_id, skey, text):
        tok, typing = self.a["token"], threading.Event()

        def keep_typing():
            while not typing.is_set():
                try:
                    discord_rest(tok, "POST", f"/channels/{ch_id}/typing")
                except Exception:
                    pass
                typing.wait(8)
        threading.Thread(target=keep_typing, daemon=True).start()
        try:
            out = self.ask(skey, text)
        except Exception as e:
            out = f"⚠ erro: {e}"[:300]
            self._log(out)
        finally:
            typing.set()
        self._bump("n_resp", 1)
        try:
            for part in chunks(out):   # allowed_mentions vazio: o modelo não consegue dar @everyone/@cargo
                discord_rest(tok, "POST", f"/channels/{ch_id}/messages", {"content": part, "allowed_mentions": {"parse": []}})
        except Exception as e:
            self._log(f"falha ao enviar: {e}")
        finally:
            self._bump("n_resp", -1)


def inst(aid):
    with LOCK:
        if aid not in INST:
            INST[aid] = Instance(DB["agents"][aid])
        return INST[aid]


# ═════════════════════════════ API do painel ═════════════════════════════
def save_agent(d):
    with LOCK:
        aid = d.get("id")
        if aid in DB["agents"]:
            a = DB["agents"][aid]
        else:
            aid = "a" + os.urandom(4).hex()
            a = DB["agents"][aid] = {"id": aid, "kind": d.get("kind") if d.get("kind") in ("agent", "discord") else "agent",
                                     "name": "", "token": "", "provider": mq.provider(), "model": "", "prompt": "",
                                     "tools": ["lembrar", "consultar_teia"], "reply": "mention", "autostart": False,
                                     "memory": [], "sessions": {}}
        if "provider" in d and d["provider"] not in mq.PROVIDERS:
            raise ValueError("provedor desconhecido")
        if "reply" in d and d["reply"] not in ("mention", "all"):
            raise ValueError("reply deve ser 'mention' ou 'all'")
        for k in ("name", "provider", "model", "reply"):
            if k in d:
                a[k] = str(d[k]).strip()
        if "prompt" in d:
            a["prompt"] = str(d["prompt"])
        if d.get("token"):
            a["token"] = str(d["token"]).strip()
        if "tools" in d:
            a["tools"] = [str(x) for x in d["tools"]]
        if "autostart" in d:
            a["autostart"] = bool(d["autostart"])
        a["name"] = a["name"] or ("Bot " if a["kind"] == "discord" else "Agente ") + aid[1:5]
    db_save()
    return aid


def snapshot():
    mods, cards = module_list(), []
    for aid, a in list(DB["agents"].items()):
        i = INST.get(aid)
        cards.append({"id": aid, "kind": a["kind"], "name": a["name"], "status": i.status if i else "offline",
                      "detail": i.detail() if i else "", "provider": a["provider"], "modelSet": a["model"],
                      "model": a["model"] or mq.saved_model(a["provider"]),
                      "resolvedModel": i.resolved_model if i else None, "prompt": a["prompt"], "tools": a["tools"],
                      "reply": a["reply"], "autostart": a["autostart"], "token": ("…" + a["token"][-4:]) if a["token"] else "",
                      "sessions": len(a["sessions"]), "memories": len(a["memory"]),
                      "log": list(i.log)[-8:] if i else [], "pos": DB["pos"].get(aid)})
    for m in mods:
        cards.append({"id": "mod:" + m["name"], "kind": "module", "name": m["name"], "status": "active" if m["enabled"] else "offline",
                      "description": m["description"], "valid": m["valid"], "approved": m["approved"], "changed": m["changed"],
                      "enabled": m["enabled"], "pos": DB["pos"].get("mod:" + m["name"])})
    return {"cards": cards, "providers": [{"id": k, "nome": v["nome"]} for k, v in mq.PROVIDERS.items()],
            "builtin": [n for n in BUILTIN if n in LOCAL or n in mq.EXTRA_TOOLS], "modules": [m["name"] for m in mods if m["approved"]]}


def _mod_name(d):
    n = str(d.get("name") or "")
    if not NAME_RE.match(n):
        raise ValueError("nome inválido: use a-z, 0-9 e _ (começando por letra)")
    return n


def _handle(route, d):
    grp, _, r = route.partition("/")
    ok = {"ok": True}
    if grp == "agents":
        if r == "save":
            return {"ok": True, "id": save_agent(d)}
        if r == "pos":
            with LOCK:
                DB["pos"][str(d["id"])] = {"x": int(d["x"]), "y": int(d["y"])}
            db_save()
            return ok
        aid = d.get("id")
        if aid not in DB["agents"]:
            raise ValueError("agente não encontrado")
        i = inst(aid)
        if r == "start":
            i.start()
        elif r == "stop":
            i.stop()
        elif r == "reset":
            with LOCK:
                DB["agents"][aid]["sessions"] = {}
            db_save()
        elif r == "delete":
            i.stop()
            with LOCK:
                DB["agents"].pop(aid, None)
                DB["pos"].pop(aid, None)
                INST.pop(aid, None)
            db_save()
        elif r == "say":
            return {"reply": i.say(str(d.get("text", "")))}
        else:
            raise ValueError("rota desconhecida")
        return ok
    if grp == "modules":
        name = _mod_name(d)
        path = os.path.join(MODULES_DIR, name + ".py")
        if r == "save":
            code = str(d.get("code") or "")
            if len(code) > 200_000:
                raise ValueError("módulo grande demais")
            os.makedirs(MODULES_DIR, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(code)
            return {"ok": True, "valid": bool(_schema(code, name))}
        if not os.path.isfile(path):
            raise ValueError("módulo não encontrado")
        if r == "get":
            with open(path, encoding="utf-8") as f:
                return {"code": f.read()}
        if r == "test":
            args = d.get("args") or {}
            if not isinstance(args, dict):
                raise ValueError("args deve ser um objeto JSON")
            return exec_module(name, args)
        m = next(x for x in module_list() if x["name"] == name)
        if r == "approve":
            if not m["valid"]:
                raise ValueError("SCHEMA/run inválidos: corrija antes de aprovar")
            with open(path, "rb") as f:
                DB["modules"][name] = {"sha": hashlib.sha256(f.read()).hexdigest(), "enabled": True}
        elif r == "toggle":
            if not m["approved"]:
                raise ValueError("aprove o módulo antes de ativar")
            DB["modules"][name]["enabled"] = bool(d.get("enabled"))
        elif r == "delete":
            os.remove(path)
            DB["modules"].pop(name, None)
            DB["pos"].pop("mod:" + name, None)
        else:
            raise ValueError("rota desconhecida")
        db_save()
        return ok
    raise ValueError("rota desconhecida")


def handle(route, d):
    """Usado por mini_quark_web.py: devolve (objeto_json, código_http)."""
    try:
        return _handle(route, d), 200
    except (ValueError, KeyError, StopIteration) as e:
        return {"error": str(e) or "pedido inválido"}, 400
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}, 500


def autostart():
    for aid, a in list(DB["agents"].items()):
        if a.get("autostart"):
            try:
                inst(aid).start()
            except Exception as e:
                print(f"[agentes] não iniciou {a['name']}: {e}")


db_load()