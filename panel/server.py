#!/usr/bin/env python3
"""
mihomo 节点选择面板 —— 本地后端
只做三件事：托管静态页、把白名单接口转发给 mihomo 的 external-controller（带 secret）、
批量并发测延迟（避免浏览器 6 并发限制）。

环境变量:
  MIHOMO_API     默认 http://127.0.0.1:9090
  MIHOMO_SECRET  与 config.yaml 中 secret 一致
  PORT           监听端口，默认 9091
  BIND           默认 0.0.0.0
"""
import datetime
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API = os.environ.get("MIHOMO_API", "http://mihomo:9090").rstrip("/")
SECRET = os.environ.get("MIHOMO_SECRET", "")
# 没给 MIHOMO_SECRET 时，直接从挂载进来的 config.yaml 里读（compose 部署的默认方式）
if not SECRET:
    try:
        with open(os.environ.get("MIHOMO_CONFIG", "/data/config.yaml"), encoding="utf-8") as _f:
            _m = re.search(r'^secret:\s*["\']?([^"\'\n#]+)', _f.read(), re.M)
            if _m:
                SECRET = _m.group(1).strip()
    except OSError:
        pass
PORT = int(os.environ.get("PORT", "9091"))
BIND = os.environ.get("BIND", "0.0.0.0")
HERE = os.path.dirname(os.path.abspath(__file__))
DELAY_URL = os.environ.get("DELAY_URL", "http://cp.cloudflare.com/generate_204")
# 出口 IP 查询：必须走代理（7897）才反映真实出口
PROXY_URL = os.environ.get("PROXY_URL", "http://mihomo:7897")
EXIT_IP_URL = os.environ.get(
    "EXIT_IP_URL",
    "http://ip-api.com/json/?fields=status,country,countryCode,regionName,city,isp,org,query,message")
CONFIG_PATH = os.environ.get("MIHOMO_CONFIG", "/data/config.yaml")
# mihomo 自己眼中的 config.yaml 路径（热重载时要告诉 mihomo 去读哪个文件）。
# 面板与 mihomo 在同一 compose 网络里时，两者挂的是同一份文件，但容器内路径不同。
MIHOMO_CONFIG_IN_CONTAINER = os.environ.get("MIHOMO_CONFIG_IN_CONTAINER", "/root/.config/mihomo/config.yaml")
GROUP_TYPES = {"Selector", "URLTest", "Fallback", "LoadBalance", "Relay"}

# ---------- 面板登录（PANEL_password 留空 = 不需要密码） ----------
import base64
import hashlib
import hmac
import secrets as _secrets

PANEL_password = os.environ.get("PANEL_password", "")
# 登录成功后发的 Cookie 有效期（秒）；用随机密钥签名，容器重启后旧 Cookie 失效
SESSION_TTL = int(os.environ.get("PANEL_SESSION_TTL", "86400"))
_SESSION_KEY = _secrets.token_bytes(32)


def _sign(msg: bytes) -> str:
    return hmac.new(_SESSION_KEY, msg, hashlib.sha256).hexdigest()


def _session_token(exp: int) -> str:
    return "%d.%s" % (exp, _sign(str(exp).encode()))


def _check_session(tok: str) -> bool:
    try:
        exp_s, sig = tok.split(".", 1)
        exp = int(exp_s)
    except ValueError:
        return False
    return exp > int(time.time()) and hmac.compare_digest(_sign(exp_s.encode()), sig)


def _check_basic(header: str) -> bool:
    """校验 Authorization: Basic ...（用户名任意，密码 = PANEL_password）"""
    if not PANEL_password or not header.startswith("Basic "):
        return False
    try:
        user, _, pw = base64.b64decode(header[6:].strip()).decode("utf-8", "replace").partition(":")
    except Exception:
        return False
    return hmac.compare_digest(pw, PANEL_password)


# ---------- 节点入口地址（TCP 握手测速用） ----------
_node_servers = None   # {name: (server, port)}
_server_ips = {}       # {server_host: ip}


def parse_proxy_servers(path):
    """从 config.yaml 的 proxies: 段解析 {name: (server, port)}。
    也支持 proxy-providers 拉取下来的内联格式文件（- { name: X, server: Y, port: Z }）。
    不引入 PyYAML，用正则切块。"""
    try:
        with open(path, encoding="utf-8") as f:
            txt = f.read()
    except OSError:
        return {}
    out = {}
    # 先试多行格式（config.yaml 的 proxies: 段，每个节点独占多行）
    m = re.search(r"^proxies:\s*$(.+?)^proxy-providers:", txt, re.S | re.M)
    if not m:
        m = re.search(r"^proxies:\s*$(.+?)^(?:proxy-groups:|rules:)", txt, re.S | re.M)
    if m:
        for block in re.split(r"\n\s*-\s+name:", m.group(1))[1:]:
            nm = re.match(r'\s*"?(.*?)"?\s*$', block, re.M)
            sv = re.search(r'\n\s*server:\s*"?([^"\n]+)"?', block)
            pt = re.search(r'\n\s*port:\s*"?(\d+)', block)
            if not (nm and sv and pt):
                continue
            name = nm.group(1).strip()
            try:
                out[name] = (sv.group(1).strip(), int(pt.group(1)))
            except ValueError:
                continue
    # 再试内联格式（provider 拉取的文件：- { name: X, type: vmess, server: Y, port: Z, ... }）
    if not out:
        for m2 in re.finditer(r"-\s*\{\s*name:\s*'?\"?([^,'\"]+)'?\"?[^}]*?server:\s*'?\"?([^,'\"]+)'?\"?[^}]*?port:\s*'?\"?(\d+)'?\"?", txt):
            name = m2.group(1).strip()
            try:
                out[name] = (m2.group(2).strip(), int(m2.group(3)))
            except ValueError:
                continue
    return out


def node_servers():
    global _node_servers
    if _node_servers is None:
        _node_servers = parse_proxy_servers(CONFIG_PATH)
        # 若 config.yaml 的 proxies 段为空（已迁移到 provider），从 provider 文件补
        if not _node_servers:
            import glob as _glob
            base = os.path.dirname(CONFIG_PATH)
            for p in _glob.glob(os.path.join(base, "providers", "*.yaml")):
                _node_servers.update(parse_proxy_servers(p))
        for host in {h for h, _ in _node_servers.values()}:
            try:
                _server_ips[host] = socket.gethostbyname(host)
            except OSError:
                pass
    return _node_servers


# ---------- 订阅管理（proxy-providers） ----------
def parse_providers(path):
    """从 config.yaml 读 proxy-providers 段：{name: {url, interval, ...}}。
    不引入 PyYAML，按 '  <name>:' 切块取 url/interval。"""
    try:
        with open(path, encoding="utf-8") as f:
            txt = f.read()
    except OSError:
        return {}
    m = re.search(r"^proxy-providers:\s*$(.+?)^proxy-groups:", txt, re.S | re.M)
    if not m:
        return {}
    out = {}
    # 每个 provider 是 "  <name>:\n    type: ...\n    url: ..."
    for block in re.split(r"\n  (?=[\w-]+:\s*\n)", m.group(1))[1:]:
        nm = re.match(r"\s*([\w-]+):", block)
        if not nm:
            continue
        name = nm.group(1)
        u = re.search(r'\n\s*url:\s*"?([^"\n]+)"?', block)
        iv = re.search(r'\n\s*interval:\s*(\d+)', block)
        ty = re.search(r'\n\s*type:\s*"?(\w+)"?', block)
        out[name] = {
            "name": name,
            "type": ty.group(1) if ty else "http",
            "url": u.group(1).strip() if u else "",
            "interval": int(iv.group(1)) if iv else None,
        }
    return out




def _validate_config(new_txt):
    """写回前校验 config.yaml：必须是合法 YAML、顶层是映射、且 proxy-providers / proxy-groups 段结构完好。
    返回 (ok, err)。重复键会让 yaml.safe_load 抛错，在这里被挡住，不会落盘。"""
    try:
        import yaml
    except ImportError:
        # 镜像里应当带 PyYAML；万一缺失，退化为只检查「重复的同缩进键」
        return _dup_key_fallback(new_txt)
    try:
        # PyYAML 默认允许重复键（后者覆盖前者），而 mihomo（go-yaml v3）会直接拒绝加载。
        # 这里用严格的构造器，让校验口径与 mihomo 一致。
        class _StrictLoader(yaml.SafeLoader):
            pass

        def _no_dup_mapping(loader, node, deep=False):
            seen = set()
            for k_node, _ in node.value:
                key = loader.construct_object(k_node, deep=True)
                if key in seen:
                    raise yaml.constructor.ConstructorError(
                        None, None, "mapping key %r is duplicated" % key, k_node.start_mark)
                seen.add(key)
            return yaml.SafeLoader.construct_mapping(loader, node, deep)

        _StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_dup_mapping)
        d = yaml.load(new_txt, Loader=_StrictLoader)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = "（第 %s 行）" % (mark.line + 1) if mark else ""
        return False, "拒绝写入：配置不是合法 YAML%s：%s" % (where, (getattr(e, "problem", "") or str(e))[:80])
    if not isinstance(d, dict):
        return False, "拒绝写入：配置顶层不是键值结构"
    pv = d.get("proxy-providers")
    if pv is None:
        pv = {}
    if not isinstance(pv, dict) or any(not isinstance(v, dict) for v in pv.values()):
        return False, "拒绝写入：proxy-providers 段结构不正确"
    for g in d.get("proxy-groups") or []:
        if not isinstance(g, dict) or not g.get("name"):
            return False, "拒绝写入：proxy-groups 段结构不正确"
        for k in ("use", "proxies"):
            v = g.get(k)
            if v is not None and (not isinstance(v, list) or len(v) != len(set(v))):
                return False, "拒绝写入：策略组 %s 的 %s 列表有重复项" % (g.get("name"), k)
    return True, ""


def _dup_key_fallback(text):
    """无 PyYAML 时的退化校验：按缩进找重复的 `key:`。列表项里的键（- name:）按其内容缩进处理。"""
    bad, stack = [], []
    for i, raw in enumerate(text.splitlines(), 1):
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        body = s[1:].lstrip() if s.startswith("-") else s
        ind = len(raw) - len(body) if False else (len(raw) - len(raw.lstrip()) + (2 if s.startswith("-") else 0))
        m = re.match(r"([\w\"'-]+):(\s|$)", body)
        if not m:
            continue
        key = m.group(1).strip("\"'")
        while stack and stack[-1][0] >= ind:
            stack.pop()
        if not stack:
            stack.append((ind, set()))
        if key in stack[-1][1]:
            bad.append((i, key))
        stack[-1][1].add(key)
    if bad:
        return False, "拒绝写入：第 %s 行的 %s 重复" % (bad[0][0], bad[0][1])
    return True, ""


def _write_config(new_txt):
    ok, err = _validate_config(new_txt)
    if not ok:
        return False, err
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            f.write(new_txt)
        return True, ""
    except OSError as e:
        return False, f"写配置失败: {e}"


def update_subscription_url(name, url):
    """更新 config.yaml 里 provider <name> 的 url，返回 (ok, err)。"""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            txt = f.read()
    except OSError as e:
        return False, f"读配置失败: {e}"
    m = re.search(r"^proxy-providers:\s*\n(.*?)^proxy-groups:", txt, re.S | re.M)
    if not m:
        return False, "配置里没有 proxy-providers 段"
    prov_block = m.group(1)
    # 定位目标 provider 子块（含名字行本身）
    block_m = re.search(r"(^\s{2}" + re.escape(name) + r":\s*\n.*?)(?=^\s{2}[\w-]+:|\Z)", prov_block, re.S | re.M)
    if not block_m:
        return False, f"找不到 provider: {name}"
    old_block = block_m.group(1)
    def _rep(u_m):
        return u_m.group(1) + json.dumps(url, ensure_ascii=False)
    new_block, n = re.subn(r"(^(\s*)url:\s*)\"?[^\"]*\"?\s*$", _rep, old_block, count=1, flags=re.M)
    if n == 0:
        return False, f"provider {name} 没有 url 字段"
    abs_start = m.start(1) + block_m.start(1)
    new_txt = txt[:abs_start] + new_block + txt[abs_start + len(old_block):]
    return _write_config(new_txt)


def next_provider_name(existing):
    i = 1
    while ("airport%d" % i) in existing:
        i += 1
    return "airport%d" % i


def add_subscription(url, name=None, interval=86400):
    """新增机场订阅：写 proxy-providers 块 + 追加到所有 use 列表。返回 (ok, name_or_err)。"""
    if name:
        name = name.strip()
        if not re.fullmatch(r"[\w-]{1,40}", name):
            return False, "名称只允许字母/数字/_/-，且 1-40 字符"
    else:
        name = next_provider_name(set(parse_providers(CONFIG_PATH)))
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            txt = f.read()
    except OSError as e:
        return False, f"读配置失败: {e}"
    m = re.search(r"^proxy-providers:\s*\n(.*?)^proxy-groups:", txt, re.S | re.M)
    if not m:
        return False, "配置里没有 proxy-providers 段"
    if re.search(r"^\s{2}" + re.escape(name) + r":", m.group(1), re.M):
        return False, f"provider 已存在: {name}"
    block = ("  %s:\n"
             "    type: http\n"
             "    url: %s\n"
             "    interval: %d\n"
             "    path: ./providers/%s.yaml\n"
             "    health-check:\n"
             "      enable: true\n"
             "      url: \"https://cp.cloudflare.com/generate_204\"\n"
             "      interval: 31536000\n"
             "      lazy: false\n"
             "    override:\n"
             "      additional-prefix: \"\"\n") % (name, json.dumps(url, ensure_ascii=False), interval, name)
    mp = re.search(r"^proxy-providers:[ \t]*\n", txt, re.M)
    if not mp:
        return False, "找不到 proxy-providers 段"
    new_txt = txt[:mp.end()] + block.lstrip("\n") + txt[mp.end():]
    use_re = re.compile(r"(^(\s*)use:\s*\n(?:\2  - (?:\"[^\"]+\"|[\w-]+)\n)+)", re.M)
    def _add_use(mm):
        blk = mm.group(1)
        # 归一化去重：剥掉引号后比较，避免同一 provider 因引号差异被追加两次
        existing = {re.sub(r"^\s*-\s*", "", line).split("#", 1)[0].strip().strip('"').strip("'")
                    for line in blk.splitlines() if line.strip().startswith('-')}
        if name in existing:
            return mm.group(0)
        return blk + mm.group(2) + '  - "%s"\n' % name
    new_txt, cnt = use_re.subn(_add_use, new_txt)
    if cnt == 0:
        # 删光订阅后会留下空的 "use:" 行：把它当作已存在的列表，直接填入这一项。
        empty_re = re.compile(r"^(    )use:[ \t]*\n", re.M)
        new_txt, n_empty = empty_re.subn(lambda m: m.group(1) + "use:\n" + m.group(1) + '  - "%s"\n' % name, new_txt)
        cnt = n_empty
    # 给仍然缺少 use 行的组各新建一个（初始配置、或清空后部分组丢了 use 行的情况）。
    # 与上面的填空行步骤互不排斥：可能一组有空 use 行、另一组连 use 行都没有。
    # 只在 proxy-groups 段内就地插入，不重排文件的其它部分。
    lines = new_txt.splitlines(keepends=True)
    pg = next((i for i, l in enumerate(lines) if re.match(r"^proxy-groups:\s*$", l)), None)
    if pg is None:
        return False, "找不到 proxy-groups 段"
    end = next((i for i in range(pg + 1, len(lines)) if re.match(r"^\S", lines[i])), len(lines))
    starts = [i for i in range(pg + 1, end) if re.match(r"^  - \s*name:", lines[i])]
    if not starts:
        return False, "proxy-groups 里没有可用的策略组，无法挂载订阅（需手动配置）"
    stops = starts[1:] + [end]
    insert = "    use:\n      - \"%s\"\n" % name
    need = []
    for n_, (s, e) in enumerate(zip(starts, stops)):
        # 这一组是否还没有 use 行？只要组内出现 "    use:"（含空行）就算有
        if not any(re.match(r"^    use:", lines[k]) for k in range(s, e)):
            need.append(e)
    # 从后往前插，行号才不会错位
    for e in sorted(need, reverse=True):
        k = e
        while k > pg + 1 and (not lines[k - 1].strip() or lines[k - 1].lstrip().startswith("#")):
            k -= 1
        lines.insert(k, insert)
    new_txt = "".join(lines)
    return _write_config(new_txt)


def remove_subscription(name):
    """删除订阅：移除 provider 块 + use 引用（若 use 变空则连 use 行一起删）。返回 (ok, err)。"""
    name = name.strip()
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            txt = f.read()
    except OSError as e:
        return False, f"读配置失败: {e}"
    # 按 proxy-providers 段的缩进逐行删除该 provider 块（"  <name>:" 以及其后缩进更深的行）。
    # 不用正则跨行匹配：重新添加的块可能与上一个块紧挨着，跨行匹配会吃掉上一个块的最后一行。
    lines = txt.splitlines(keepends=True)
    n1 = 0
    # 只在 proxy-providers 段内查找（该段的直接子键固定为 2 空格缩进，到下一个顶格键为止）
    pp = next((i for i, l in enumerate(lines) if re.match(r"^proxy-providers:\s*$", l)), None)
    if pp is None:
        return False, "配置里没有 proxy-providers 段"
    pp_end = next((i for i in range(pp + 1, len(lines)) if re.match(r"^\S", lines[i])), len(lines))
    for i in range(pp + 1, pp_end):
        ln = lines[i]
        if re.match(r"^  " + re.escape(name) + r":\s*(#.*)?$", ln.rstrip("\n")):
            j = i + 1
            while j < len(lines) and (lines[j].startswith("    ") or lines[j].strip() == ""):
                # 空行只有在其后仍是更深缩进时才属于本块
                if lines[j].strip() == "" and not (j + 1 < len(lines) and lines[j + 1].startswith("    ")):
                    break
                j += 1
            removed_block = lines[i:j]
            del lines[i:j]
            n1 = 1
            break
    if n1 == 0:
        return False, f"找不到 provider: {name}"
    new_txt = "".join(lines)
    new_txt, n2 = re.subn(r"^(\s*)  - \"" + re.escape(name) + r"\"\s*\n", "", new_txt, flags=re.M)
    if n2 == 0:
        return False, f"provider {name} 不在任何 use 列表"
    # 某个组的 use 列表被删空时，把空的 "use:" 行一并删掉（mihomo 对空 use 列表的处理不可靠）
    new_txt, _ = re.subn(r"^(    )use:[ \t]*\n(?![ \t]*-[ \t])", "", new_txt, flags=re.M)
    ok, err = _write_config(new_txt)
    if not ok:
        return False, err
    # 同时删掉该订阅的缓存文件：否则同名重新添加时 mihomo 会直接复用旧缓存，不重新拉取
    removed_txt = "".join(removed_block)
    pm = re.search(r'^ {4}path:\s*["\']?([^"\'\n#]+)', removed_txt, re.M)
    cache_rel = (pm.group(1).strip() if pm else "./providers/%s.yaml" % name)
    try:
        os.remove(os.path.join(os.path.dirname(CONFIG_PATH), cache_rel))
    except OSError:
        pass
    return True, ""


def rename_subscription(name, new_name):
    """重命名订阅：改 provider 键名 + path + use 引用，重命名缓存文件。返回 (ok, err/warn)。"""
    name = name.strip()
    new_name = new_name.strip()
    if not re.fullmatch(r"[\w-]{1,40}", new_name):
        return False, "名称只允许字母/数字/_/-，且 1-40 字符"
    if new_name == name:
        return False, "新名称与原名称相同"
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            txt = f.read()
    except OSError as e:
        return False, "读配置失败: %s" % e
    providers = parse_providers(CONFIG_PATH)
    if name not in providers:
        return False, "找不到订阅: %s" % name
    if new_name in providers:
        return False, "订阅已存在: %s" % new_name
    new_txt, n1 = re.subn(r"(^\s{2})" + re.escape(name) + r":(\s*\n)",
                           lambda m: m.group(1) + new_name + ":" + m.group(2), txt, count=1, flags=re.M)
    if n1 == 0:
        return False, "找不到 provider: %s" % name
    new_txt, n2 = re.subn(r"(^(\s*)path:\s*\./providers/)" + re.escape(name) + r"(\.yaml\s*$)",
                          lambda m: m.group(1) + new_name + m.group(3), new_txt, count=1, flags=re.M)
    if n2 == 0:
        return False, "provider %s 缺少 path 字段" % name
    new_txt, n3 = re.subn(r'(^(\s*)  - "?)' + re.escape(name) + r'("?\s*$)',
                          lambda m: m.group(1) + new_name + m.group(3), new_txt, flags=re.M)
    if n3 == 0:
        return False, "provider %s 不在任何 use 列表" % name
    ok, err = _write_config(new_txt)
    if not ok:
        return False, err
    prov_dir = os.path.join(os.path.dirname(CONFIG_PATH), "providers")
    old_cache = os.path.join(prov_dir, name + ".yaml")
    new_cache = os.path.join(prov_dir, new_name + ".yaml")
    if os.path.exists(old_cache):
        try:
            if os.path.exists(new_cache):
                os.remove(new_cache)
            os.rename(old_cache, new_cache)
            return True, ""
        except OSError as e:
            return True, "缓存文件改名失败（mihomo 将重新拉取）: %s" % e
    return True, ""


def set_active_provider(name):
    """订阅切换：把目标 provider 加进所有 use 列表（若不在则追加），保留已有 provider。
    这样所有订阅的节点都保留在 PROXY/AUTO 组里，切换出口时都能选中。
    （旧版是“只保留目标”，会把其他订阅移出 use 导致 proxy not exist）"""
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError as e:
        return False, "读取配置失败: %s" % e
    out = []
    i, n, found_use, appended = 0, len(lines), False, False
    while i < n:
        ln = lines[i]
        m = re.match(r"^([ \t]*)use:[ \t]*\n$", ln)
        if m:
            found_use = True
            indent = m.group(1)
            item_ind = indent + "  "
            out.append(ln)
            i += 1
            # 收集当前 use 列表里的所有条目
            existing = []
            while i < n:
                cand = lines[i]
                if not cand.strip():
                    out.append(cand); i += 1; continue
                cm = re.match(r"^([ \t]*)", cand)
                cind = cm.group(1) if cm else ""
                if len(cind) < len(indent):
                    break
                if not re.match(r"^[ \t]*-([ \t]|$)", cand):
                    break
                mm = re.match(r"^[ \t]*-[ \t]*(.+?)\s*$", cand)
                if mm:
                    # 归一化：去掉引号与行尾注释再比较，否则 "a" 与 a 会被当成两个不同的订阅
                    existing.append(mm.group(1).split("#", 1)[0].strip().strip('"').strip("'"))
                out.append(cand)
                i += 1
            # 若目标不在列表里，追加（保留已有全部）
            if name not in existing:
                out.append(item_ind + "- " + name + "\n")
                appended = True
            continue
        out.append(ln)
        i += 1
    if not found_use:
        return False, "配置中未找到 use 列表"
    if not appended:
        return True, "ok"  # 目标已在所有 use 列表里，无需改动
    return _write_config("".join(out))


def reload_config(
):
    """让 mihomo 热重载 config.yaml（新 provider url 生效）。"""
    return api("/configs?force=true", "PUT", {"path": MIHOMO_CONFIG_IN_CONTAINER})


def measure_tcp(name, timeout_ms=3000):
    """TCP 握手到机场入口服务器（不经 mihomo 代理）。
    这就是 Clash 客户端「TCP 握手 Ping」显示的数字：只反映本机到入口机房的
    网络距离，不代表境外出口质量。

    单次采样会被 SYN 丢失拖到 ~1100ms（内核首个 RTO 是 1 秒），所以取 2 次的最小值，
    与 Clash 反复点击取最优的做法一致。"""
    srv = node_servers().get(name)
    if not srv:
        return name, None
    host, port = srv
    ip = _server_ips.get(host, host)
    best = None
    for _ in range(2):
        t0 = time.time()
        try:
            s = socket.create_connection((ip, port), timeout=max(1.0, timeout_ms / 1000))
            s.close()
            ms = max(1, round((time.time() - t0) * 1000))
            if best is None or ms < best:
                best = ms
        except OSError:
            continue
    return name, best



def api(path, method="GET", body=None, timeout=8):
    """调用 mihomo RESTful API，返回 (status, parsed_or_raw)"""
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if SECRET:
        headers["Authorization"] = "Bearer " + SECRET
    req = urllib.request.Request(API + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw) if raw else None
            except json.JSONDecodeError:
                return r.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return e.code, raw.decode("utf-8", "replace")
    except Exception as e:  # 连不上 mihomo
        return 502, {"message": f"无法连接 mihomo 控制端口: {e}"}


def node_traffic():
    """按节点聚合实时速率：两次 /connections 快照做差值。

    每条活跃连接带 chains（chains[0] = 真实出口节点）与累计 upload/download，
    差值 ÷ 间隔 = 该节点一秒内的上下行速率。纯本地读 mihomo 控制端口，
    不产生任何代理流量。
    """
    global _TRAFFIC_SNAP
    st, c = api("/connections", timeout=4)
    if st != 200 or not isinstance(c, dict):
        return {"ok": False, "error": "读取连接失败"}
    now = time.time()
    per_node = {}
    for x in (c.get("connections") or []):
        chains = x.get("chains") or []
        if not chains:
            continue
        # 从叶子往根找第一个真实节点（跳过 DIRECT/REJECT 等内置）
        node = chains[0]
        if node in ("DIRECT", "REJECT", "REJECT-DROP", "PASS", "COMPATIBLE"):
            continue
        acc = per_node.setdefault(node, {"up": 0, "down": 0, "conns": 0})
        acc["up"] += x.get("upload") or 0
        acc["down"] += x.get("download") or 0
        acc["conns"] += 1
    prev = _TRAFFIC_SNAP
    _TRAFFIC_SNAP = {"t": now, "per_node": per_node}
    if not prev or (now - prev["t"]) <= 0.5:
        return {"ok": True, "first": True, "traffic": {}}
    dt = now - prev["t"]
    traffic = {}
    for node, acc in per_node.items():
        pacc = prev["per_node"].get(node)
        if pacc:
            traffic[node] = {
                "up": max(0, round((acc["up"] - pacc["up"]) / dt)),
                "down": max(0, round((acc["down"] - pacc["down"]) / dt)),
                "conns": acc["conns"],
            }
        else:
            # 上一秒没有的节点：整段差值不可靠（起点未知），只给连接数
            traffic[node] = {"up": None, "down": None, "conns": acc["conns"]}
    return {"ok": True, "first": False, "traffic": traffic}


_TRAFFIC_SNAP = None

# 出口 IP 校验缓存：node -> {"ip": ..., "at": epoch}。同一节点验证过一次
# 「查询 IP = 节点出口」后，短期内的相同 IP 不再要求重新抓连接（防竞态误报）。
_EXITIP_CACHE = {}

def build_state():
    st, proxies = api("/proxies")
    if st != 200 or not isinstance(proxies, dict):
        return 502, {"ok": False, "error": "读取节点列表失败", "detail": proxies}
    p = proxies.get("proxies", {})
    _, cfg = api("/configs")
    _, ver = api("/version")
    mode = (cfg or {}).get("mode", "rule") if isinstance(cfg, dict) else "rule"
    # 连接数
    conns = 0
    st2, c = api("/connections")
    if st2 == 200 and isinstance(c, dict):
        conns = len(c.get("connections") or [])

    groups, nodes = [], {}
    # 先收集 provider 节点（订阅节点不在 /proxies 顶层，在 /providers/proxies 里）
    st3, prov = api("/providers/proxies")
    if st3 == 200 and isinstance(prov, dict):
        for pv in (prov.get("providers") or {}).values():
            for pn in (pv.get("proxies") or []):
                nm = pn.get("name")
                if not nm:
                    continue
                hist = pn.get("history") or []
                d = hist[-1].get("delay") if hist else None
                nodes[nm] = {
                    "type": pn.get("type"),
                    "udp": bool(pn.get("udp")),
                    "delay": d if isinstance(d, int) and d > 0 else None,
                    "delay_at": history_ms(hist),
                    "alive": pn.get("alive", True),
                    "provider": pn.get("provider-name") or pv.get("name"),
                }
    for name, v in p.items():
        if v.get("type") in GROUP_TYPES:
            hist = v.get("history") or []
            groups.append({
                "name": name,
                "type": v.get("type"),
                "now": v.get("now"),
                "all": v.get("all") or [],
                "selectable": v.get("type") == "Selector",
                "delay": ((v.get("history") or [{}])[-1].get("delay") or None) if v.get("history") else None,
                "delay_at": history_ms(hist),
            })
        else:
            hist = v.get("history") or []
            d = hist[-1].get("delay") if hist else None
            nodes[name] = {
                "type": v.get("type"),
                "udp": bool(v.get("udp")),
                # mihomo 把失败也写进 history，delay<=0 视为未知
                "delay": d if isinstance(d, int) and d > 0 else None,
                "delay_at": history_ms(hist),
                "alive": v.get("alive", True),
                "provider": None,
            }
    # 主选择器优先：PROXY 最前，GLOBAL 最后
    def gorder(g):
        if g["name"] == "PROXY":
            return (0, 0)
        if g["name"] == "GLOBAL":
            return (2, 0)
        return (1, -len(g["all"]))
    groups.sort(key=gorder)
    return 200, {
        "ok": True,
        "version": (ver or {}).get("version") if isinstance(ver, dict) else None,
        "mode": mode,
        "connections": conns,
        "groups": groups,
        "nodes": nodes,
    }


def history_ms(hist):
    """history 末项的时间戳转毫秒 epoch；无则 None。用于判断数字有多旧。"""
    if not hist:
        return None
    t = hist[-1].get("time")
    if not isinstance(t, str):
        return None
    try:
        s = t.replace("Z", "")
        if "." in s:
            head, frac = s.split(".", 1)
            s = head + "." + frac[:6]
        dt = datetime.datetime.fromisoformat(s)
        return int(dt.replace(tzinfo=datetime.timezone.utc).timestamp() * 1000)
    except ValueError:
        return None


def exit_ip_info(node=None, timeout=15):
    """查当前出口的真实公网 IP + 归属地。

    强制走 7897 代理（即当前 mihomo 出口），并抓 /connections 验证这条查询
    连接的 chains 是否真的穿过所选节点——否则面板会把「直连得到自己的家宽 IP」
    当出口 IP 展示，完全误导。"""
    import threading
    seen = []
    stop = False

    def watch():
        while not stop:
            st, c = api("/connections", timeout=4)
            if st == 200 and isinstance(c, dict):
                for x in (c.get("connections") or []):
                    md = x.get("metadata") or {}
                    h = (md.get("host") or "") + (md.get("destinationIP") or "")
                    if "ip-api" in h or "ipify" in h or "ipinfo" in h or "ip.sb" in h:
                        k = (md.get("host"), md.get("destinationIP"), tuple(x.get("chains") or []))
                        if k not in seen:
                            seen.append(k)
            time.sleep(0.05)

    th = threading.Thread(target=watch, daemon=True)
    th.start()
    payload = None
    try:
        op = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": PROXY_URL, "https": PROXY_URL}))
        req = urllib.request.Request(EXIT_IP_URL, headers={"User-Agent": "mihomo-ui/1.0"})
        with op.open(req, timeout=timeout) as r:
            payload = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        payload = {"_err": str(e)}
    finally:
        stop = True
        th.join(timeout=3)

    chains = []
    for _, _, ch in seen:
        if ch and list(ch) not in chains:
            chains.append(list(ch))
    via_node = any(node and node in ch for ch in chains) if node else None

    ip = payload.get("query") if isinstance(payload, dict) else None
    # 竞态兜底：查询连接只存在几百毫秒，watcher 采样可能整个错过（chains=[]），
    # 会被误判「未走节点」。同一节点此前验证过「IP=节点出口」且这次 IP 相同，
    # 则必然还是走节点（家宽直连不可能碰巧返回同一个境外 IP）。
    via_cached = False
    if via_node is False and node and ip:
        cached = _EXITIP_CACHE.get(node)
        if cached and cached["ip"] == ip and (time.time() - cached["at"]) < 600:
            via_node = True
            via_cached = True
    if via_node and node and ip:
        _EXITIP_CACHE[node] = {"ip": ip, "at": time.time()}

    if not isinstance(payload, dict) or payload.get("status") != "success":
        return {"ok": False, "ip": ip, "chains": chains, "via": via_node,
                "error": (payload or {}).get("_err") or (payload or {}).get("message") or "查询失败"}
    return {
        "ok": True,
        "ip": ip,
        "country": payload.get("country"),
        "country_code": payload.get("countryCode"),
        "region": payload.get("regionName"),
        "city": payload.get("city"),
        "isp": payload.get("isp") or payload.get("org"),
        "chains": chains,
        "via": via_node,
        "via_cached": via_cached,
    }


def measure(name, timeout_ms=8000, mode="full"):
    if mode == "tcp":
        return measure_tcp(name)
    # full：mihomo delay API 对 provider 动态节点恒 404（节点不在 /proxies 顶层），
    # 用 reload 触发 provider 全量 health-check（真实穿透出口），再读 history 延迟。
    api("/configs?force=true", "PUT", {"path": MIHOMO_CONFIG_IN_CONTAINER})
    deadline = time.time() + 20
    while time.time() < deadline:
        st, body = api("/providers/proxies")
        if st == 200 and isinstance(body, dict):
            for pv in ((body.get("providers") or {})).values():
                for pn in (pv.get("proxies") or []):
                    if pn.get("name") == name:
                        h = pn.get("history") or []
                        if h and isinstance(h[-1].get("delay"), int) and h[-1]["delay"] > 0:
                            return name, h[-1]["delay"]
        time.sleep(2)
    return name, None

class Handler(BaseHTTPRequestHandler):
    server_version = "mihomo-ui/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静音访问日志，避免刷 journal
        pass

    def _authorized(self):
        """PANEL_password 非空时，要求 Cookie 会话或 Basic Auth。"""
        if not PANEL_password:
            return True
        for k, v in self.headers.items():
            if k.lower() == "cookie":
                for part in v.split(";"):
                    n, _, val = part.strip().partition("=")
                    if n == "mihomo_panel_session" and _check_session(val):
                        return True
        return _check_basic(self.headers.get("Authorization", ""))

    def _deny(self):
        self._send(401, {"ok": False, "error": "unauthorized"})

    # ---------- helpers ----------
    def _send(self, code, payload, ctype="application/json; charset=utf-8"):
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload, ensure_ascii=False).encode()
        elif isinstance(payload, str):
            payload = payload.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n))
        except Exception:
            return {}

    def _send_with_cookie(self, code, payload, cookie):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", cookie)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_file(self, name):
        path = os.path.join(HERE, name)
        if not os.path.isfile(path):
            return self._send(404, {"error": "not found"})
        ctype = "text/html; charset=utf-8" if name.endswith(".html") else "text/plain; charset=utf-8"
        with open(path, "rb") as f:
            self._send(200, f.read(), ctype)

    # ---------- routes ----------
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        # /api/health 只回答「面板进程活着、能连上 mihomo」，不泄露任何配置，保持免鉴权（部署脚本用它探活）
        if not self._authorized() and u.path != "/api/health":
            if u.path in ("/", "/index.html"):
                return self._serve_file("login.html")
            return self._deny()
        if u.path in ("/", "/index.html"):
            return self._serve_file("index.html")
        if u.path == "/api/state":
            code, payload = build_state()
            return self._send(code, payload)
        if u.path == "/api/delay":
            name = (q.get("name") or [""])[0]
            mode = (q.get("mode") or ["full"])[0]
            if not name:
                return self._send(400, {"ok": False, "error": "缺少 name"})
            n, d = measure(name, mode=mode)
            return self._send(200, {"ok": d is not None, "name": n, "delay": d, "mode": mode})
        if u.path == "/api/exitip":
            # 先取当前出口节点名，用于校验查询连接是否真的穿过它
            node = None
            st, px = api("/proxies/PROXY", timeout=6)
            if st == 200 and isinstance(px, dict):
                node = px.get("now")
            return self._send(200, exit_ip_info(node))
        if u.path == "/api/node-traffic":
            # 每次调用取一次快照并与上一快照做差；前端 2s 轮询一次
            return self._send(200, node_traffic())
        if u.path == "/api/health":
            st, _ = api("/version")
            return self._send(200 if st == 200 else 503, {"ok": st == 200})
        if u.path == "/api/subscriptions":
            provs = parse_providers(CONFIG_PATH)
            st4, prov = api("/providers/proxies")
            live = {}
            active_prov = None
            if st4 == 200 and isinstance(prov, dict):
                pvs = prov.get("providers") or {}
                for pv in pvs.values():
                    live[pv.get("name")] = {
                        "node_count": len(pv.get("proxies") or []),
                        "updated_at": pv.get("updatedAt"),
                        "vehicle_type": pv.get("vehicleType"),
                    }
                # 当前出口叶子节点所属的 provider = 正在使用的订阅
                st5, px = api("/proxies/PROXY", timeout=6)
                now = px.get("now") if (st5 == 200 and isinstance(px, dict)) else None
                if now:
                    st6, pg = api("/proxies/" + urllib.parse.quote(now, safe=""), timeout=6)
                    if st6 == 200 and isinstance(pg, dict) and isinstance(pg.get("now"), str):
                        now = pg.get("now")
                if now:
                    for pv in pvs.values():
                        for pn in (pv.get("proxies") or []):
                            if pn.get("name") == now:
                                active_prov = pv.get("name")
                                break
                        if active_prov:
                            break
            for n, p in provs.items():
                p.update(live.get(n, {}))
                p["active"] = (n == active_prov)
            return self._send(200, {"ok": True, "subscriptions": list(provs.values())})
        # 单个订阅的节点列表：GET /api/subscriptions/<name>/nodes
        m_sub = re.match(r"^/api/subscriptions/([^/]+)/nodes$", u.path)
        if m_sub:
            sname = urllib.parse.unquote(m_sub.group(1))
            st7, prov = api("/providers/proxies")
            if st7 != 200 or not isinstance(prov, dict):
                return self._send(502, {"ok": False, "error": "读取 provider 失败", "detail": prov})
            pv = next((v for v in (prov.get("providers") or {}).values() if v.get("name") == sname), None)
            if pv is None:
                return self._send(404, {"ok": False, "error": "订阅不存在: " + sname})
            nodes = []
            # 当前出口叶子节点：PROXY 若选的是 AUTO，要再下钻一层
            st8, px = api("/proxies/PROXY", timeout=6)
            leaf = px.get("now") if (st8 == 200 and isinstance(px, dict)) else None
            if leaf:
                st9, pg = api("/proxies/" + urllib.parse.quote(leaf, safe=""), timeout=6)
                if st9 == 200 and isinstance(pg, dict) and isinstance(pg.get("now"), str):
                    leaf = pg.get("now")
            for pn in (pv.get("proxies") or []):
                nm = pn.get("name")
                if not nm:
                    continue
                hist = pn.get("history") or []
                d = hist[-1].get("delay") if hist else None
                nodes.append({
                    "name": nm,
                    "type": pn.get("type"),
                    "udp": bool(pn.get("udp")),
                    "delay": d if isinstance(d, int) and d > 0 else None,
                    "alive": pn.get("alive", True),
                    "current": nm == leaf,
                })
            return self._send(200, {"ok": True, "name": sname, "nodes": nodes, "current": leaf})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/login":
            if not PANEL_password:
                return self._send(200, {"ok": True})
            body = self._body()
            pw = body.get("password") or ""
            if not hmac.compare_digest(pw, PANEL_password):
                time.sleep(0.5)  # 拖慢暴力尝试
                return self._send(401, {"ok": False, "error": "密码错误"})
            exp = int(time.time()) + SESSION_TTL
            cookie = "mihomo_panel_session=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Strict" % (
                _session_token(exp), SESSION_TTL)
            return self._send_with_cookie(200, {"ok": True}, cookie)
        if u.path == "/api/logout":
            cookie = "mihomo_panel_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
            return self._send_with_cookie(200, {"ok": True}, cookie)
        if not self._authorized():
            return self._deny()
        if u.path == "/api/delays":
            body = self._body()
            names = [n for n in (body.get("names") or []) if isinstance(n, str)][:200]
            mode = body.get("mode") or "full"
            if not names:
                return self._send(400, {"ok": False, "error": "缺少 names"})
            out = {}
            if mode == "tcp":
                # TCP 握手不占机场出口带宽，可较高并发；但 8 并发时 SYN 重传概率上升，
                # 用 5 并发更稳。每节点取 2 次最小值，30 节点约 2-3 秒。
                with ThreadPoolExecutor(max_workers=5) as ex:
                    for name, d in ex.map(lambda n: measure(n, mode="tcp"), names):
                        out[name] = d
                return self._send(200, {"ok": True, "delays": out, "mode": mode})
            # full：mihomo delay API 对 provider 节点恒 404，改为一次 reload 触发
            # provider 全量 health-check（真实穿透出口），等完成后从 history 读全部延迟。
            api("/configs?force=true", "PUT", {"path": MIHOMO_CONFIG_IN_CONTAINER})
            deadline = time.time() + 20
            known = {}
            while time.time() < deadline:
                st, body = api("/providers/proxies")
                if st == 200 and isinstance(body, dict):
                    for pv in ((body.get("providers") or {})).values():
                        for pn in (pv.get("proxies") or []):
                            nm = pn.get("name")
                            if nm in names and nm not in known:
                                h = pn.get("history") or []
                                dl = h[-1].get("delay") if h else None
                                if isinstance(dl, int) and dl > 0:
                                    known[nm] = dl
                if all(n in known for n in names):
                    break
                time.sleep(2)
            out = {n: known.get(n) for n in names}
            return self._send(200, {"ok": True, "delays": out, "mode": mode})
        if u.path == "/api/subscriptions":
            body = self._body()
            name = (body.get("name") or "").strip()
            url = (body.get("url") or "").strip()
            action = body.get("action") or "update"
            if action == "switch":
                if not name:
                    return self._send(400, {"ok": False, "error": "缺少 name"})
                # 1) 所有 use 列表只保留目标 provider（节点隔离）
                ok_cfg, err_cfg = set_active_provider(name)
                if not ok_cfg:
                    return self._send(400, {"ok": False, "error": err_cfg})
                # 2) 热重载配置
                st, resp = reload_config()
                if st not in (200, 204):
                    return self._send(400, {"ok": False, "error": "配置热重载失败: %s" % st, "detail": resp})
                # 3) 从 provider 当前节点中取第一个真实节点，作为 PROXY 组新出口
                st, prov = api("/providers/proxies", timeout=8)
                pvs = prov.get("providers") if (st == 200 and isinstance(prov, dict)) else {}
                pv = next((v for v in pvs.values() if v.get("name") == name), None)
                proxies = (pv or {}).get("proxies") or []
                if not proxies:
                    return self._send(400, {"ok": False, "error": "订阅未加载或没有可用节点"})
                # 跳过机场信息节点（剩余流量/套餐到期/过滤提示等），取第一个真实节点
                import re as _re
                _skip = _re.compile(r"剩余流量|套餐到期|过滤掉|到期|流量|已用|HISTORY|INFO|重置|剩余|有效期|过期|官网|订阅|套餐|工单|电报|群组|流量重置", _re.I)
                node = None
                for _pr in proxies:
                    _nm = _pr.get("name") or ""
                    if _skip.search(_nm):
                        continue
                    node = _nm
                    break
                if not node:
                    node = proxies[0].get("name")
                if not node:
                    return self._send(400, {"ok": False, "error": "订阅节点为空"})
                st2, resp2 = api("/proxies/PROXY", "PUT", {"name": node}, timeout=6)
                ok = st2 in (200, 204)
                return self._send(200 if ok else 400, {"ok": ok, "node": node, "status": st2, "detail": resp2})
            if action == "rename":
                if not name:
                    return self._send(400, {"ok": False, "error": "缺少 name"})
                new_name = (body.get("new_name") or "").strip()
                if not new_name:
                    return self._send(400, {"ok": False, "error": "缺少 new_name"})
                ok, err = rename_subscription(name, new_name)
                if not ok:
                    return self._send(400, {"ok": False, "error": err})
                st, resp = reload_config()
                if st not in (200, 204):
                    return self._send(400, {"ok": False, "error": "配置热重载失败: " + str(st), "detail": resp})
                st2, resp2 = api("/providers/proxies/" + urllib.parse.quote(new_name, safe=""), "PUT")
                ok2 = st2 in (200, 204)
                return self._send(200, {"ok": True, "name": new_name, "reload": st, "refresh": st2, "detail": resp2, "warn": err})

            if action == "refresh":
                if not name:
                    return self._send(400, {"ok": False, "error": "缺少 name"})
                st, resp = api("/providers/proxies/" + urllib.parse.quote(name, safe=""), "PUT")
                ok = st in (200, 204)
                return self._send(200 if ok else 400, {"ok": ok, "status": st, "detail": resp})
            if action == "add":
                if not url or not url.startswith("http"):
                    return self._send(400, {"ok": False, "error": "订阅链接必须是 http(s):// 开头"})
                ok, out = add_subscription(url, name or None)
                if not ok:
                    return self._send(400, {"ok": False, "error": out})
                new_name = out
                st, resp = reload_config()
                if st not in (200, 204):
                    return self._send(400, {"ok": False, "error": f"配置热重载失败: {st}", "detail": resp})
                st2, resp2 = api("/providers/proxies/" + urllib.parse.quote(new_name, safe=""), "PUT")
                ok2 = st2 in (200, 204)
                return self._send(200, {"ok": True, "name": new_name, "reload": st, "refresh": st2, "detail": resp2})
            if action == "remove":
                if not name:
                    return self._send(400, {"ok": False, "error": "缺少 name"})
                ok, err = remove_subscription(name)
                if not ok:
                    return self._send(400, {"ok": False, "error": err})
                st, resp = reload_config()
                ok_r = st in (200, 204)
                return self._send(200 if ok_r else 400, {"ok": ok_r, "status": st, "detail": resp})
            # action=update: 更换订阅链接
            name = name or "airport1"
            if not url or not url.startswith("http"):
                return self._send(400, {"ok": False, "error": "订阅链接必须是 http(s):// 开头"})
            ok, err = update_subscription_url(name, url)
            if not ok:
                return self._send(400, {"ok": False, "error": err})
            st, resp = reload_config()
            if st not in (200, 204):
                return self._send(400, {"ok": False, "error": f"配置热重载失败: {st}", "detail": resp})
            st2, resp2 = api("/providers/proxies/" + urllib.parse.quote(name, safe=""), "PUT")
            ok2 = st2 in (200, 204)
            return self._send(200 if ok2 else 400, {"ok": ok2, "reload": st, "refresh": st2, "detail": resp2})
        return self._send(404, {"error": "not found"})

    def do_PUT(self):
        u = urllib.parse.urlparse(self.path)
        if not self._authorized():
            return self._deny()
        body = self._body()
        if u.path == "/api/select":
            group, name = body.get("group"), body.get("name")
            if not group or not name:
                return self._send(400, {"ok": False, "error": "缺少 group/name"})
            st, resp = api("/proxies/" + urllib.parse.quote(group, safe=""), "PUT", {"name": name})
            ok = st in (200, 204)
            return self._send(200 if ok else 400, {"ok": ok, "status": st, "detail": resp})
        if u.path == "/api/mode":
            mode = body.get("mode")
            if mode not in ("rule", "global", "direct"):
                return self._send(400, {"ok": False, "error": "mode 非法"})
            st, resp = api("/configs", "PATCH", {"mode": mode})
            ok = st in (200, 204)
            return self._send(200 if ok else 400, {"ok": ok, "status": st, "detail": resp})
        return self._send(404, {"error": "not found"})


if __name__ == "__main__":
    print(f"mihomo-ui on http://{BIND}:{PORT}  -> {API}", flush=True)
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()
