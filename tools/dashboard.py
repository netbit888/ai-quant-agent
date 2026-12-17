"""运行状态面板：本地 HTTP 服务 + 浏览器轮询

用法：
    python -m tools.dashboard            # 默认 127.0.0.1:8765，自动打开浏览器
    python -m tools.dashboard --port 9000 --no-open

数据来源：
    data/current_state.json   —— 由 agent/core.py 每轮实时写入
    若文件不存在，页面显示「未连接」/「暂无数据」

写入口（都是显式 POST；除 /api/autotrade/prefs 外都必须带 confirm）：
    /api/advice            生成账户级 AI 复盘（花钱）
    /api/session_advice    生成场次级 AI 复盘（花钱）
    /api/autotrade/start   启动 AI 实时做单线程（花钱 + 可能下单）
    /api/autotrade/stop    停止 AI 并平掉所有持仓（会下单）
    /api/autotrade/signal  回答一条待确认信号（确认下单模式；approve 会下单）
    /api/autotrade/reset   重置战绩（旧流水归档，不删除；会停掉 AI；**经验保留**）
    /api/autotrade/reset_lessons  只清 AI 攒的经验（教训库），战绩不动（面板无入口，仅供 CLI/脚本）
    /api/lesson_packs/rename      重命名经验包（面板无入口，仅供 CLI/脚本；2026-11-18 复核）
    /api/autotrade/prefs   记住面板上的交易参数（品种/模式/间隔/手数；不下单、不花钱）
    /api/llm/switch        换模型供应商/模型（真调一次验证，进程内即时生效）

所有接口（含 GET）都过 Host 校验：只认 127.0.0.1 / localhost / [::1]，
域名一律 403——那挡的是 DNS rebinding（恶意网页把域名解析到本机，读走账本）。

只读接口里要留意的两个：
    /api/autotrade         AI 做单状态 + 战绩
    /api/llm               当前模型配置（key 只返回尾 4 位）

除上面几个和备注类接口外全是只读：GET 一律不产生费用、不下单。
"""

from __future__ import annotations

import json
import os
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse, urlsplit

from app_version import APP_VERSION
from live import appdirs, uiparts

# 两种路径，别混：模板走 bundle（冻结后是 _MEIPASS/_internal，只读），
# 数据走 app_root（冻结后是 exe 同级，可写）。混了会出两种事故：
# 模板 500，或者账本写进临时目录随进程消失。
ROOT = appdirs.app_root()


class Server(ThreadingHTTPServer):
    """单实例、端口不共享的 HTTP 服务。

    `allow_reuse_address` 必须显式设 False。标准库 `HTTPServer` 默认把它设成 1，
    而 Windows 上 `SO_REUSEADDR` 的语义是"允许第二个进程绑上同一个端口"——
    表现是「两份都在跑，请求随机落到其中一个」，不报错。对这套东西是灾难：
    AI 做单线程和实盘记账线程写的是同一个 `autotrade_state.json` / `deals.jsonl`，
    两个进程会互相覆盖状态、重复下单。
    """

    daemon_threads = True
    allow_reuse_address = False


def _probe_instance(host: str, port: int, timeout: float = 0.6) -> dict | None:
    """探活：只有当对方**也是这个面板**时才算「已有一份在跑」。

    只判断端口有没有被占用是不够的——那可能是别的软件，换端口才是正确反应。
    """
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/app/info",
                                    timeout=timeout) as resp:
            data = json.loads(resp.read())
        return data if data.get("app") == "aqa-dashboard" else None
    except Exception:  # noqa: BLE001
        return None


def _start_server(host: str, want: int):
    """起服务，返回 (server, port, existing)。

    `existing` 非空 = 已经有一份在跑（pid 在里头），调用方应该只打开浏览器
    然后退出，**不要再起一个进程**。
    """
    for port in range(want, want + 8):
        inst = _probe_instance(host, port)
        if inst:
            return None, port, inst
        try:
            return Server((host, port), Handler), port, None
        except OSError:
            continue                    # 被别的软件占了：换下一个
    raise SystemExit(f"端口 {want}~{want + 7} 都被占用了，请用 --port 指定一个空闲端口")


# 源码态的单实例互斥体。打包版由 aqa_launcher 持同名互斥体（`Global\AIQuantDashboard`），
# 所以在 dashboard 里只在**源码态**抢它：打包版是 launcher → import dashboard.main
# 同进程，自己再抢一次会看到"已存在"而误判成多开。
_DEV_MUTEX = None


def _acquire_instance_mutex() -> bool:
    """源码态防多开（2026-11-18）。返回 False = 已有一份在跑。

    为什么必须管：`allow_reuse_address=False` 只防"同一个端口被绑两次"。
    `python -m tools.dashboard --port 9000` 可以绕开端口探活，于是两个进程
    同时写 `autotrade_state.json` / `deals.jsonl`——互相覆盖状态、重复下单。
    打包版有 launcher 的互斥体兜底，源码态以前什么都没有。
    """
    global _DEV_MUTEX
    if os.name != "nt" or appdirs.is_frozen():
        return True
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        handle = k32.CreateMutexW(None, False, "Global\\AIQuantDashboard")
        if not handle:
            return True                 # 拿不到互斥体不该阻止启动
        if k32.GetLastError() == 183:   # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return False
        _DEV_MUTEX = handle             # 故意持有到进程退出
        return True
    except Exception:  # noqa: BLE001
        return True


def _host_guard(args) -> str:
    """`--host` 非回环时要求显式确认。返回空串 = 可以启动。"""
    host = (getattr(args, "host", "") or "").strip()
    if host in ("", "127.0.0.1", "localhost", "::1"):
        return ""
    if getattr(args, "i_know_network_risk", False):
        return ""
    return (f"--host {host} 会把面板绑到非回环地址：同一局域网的任何机器都能读到"
            "账户余额、逐笔成交、教训库、API 用量；写接口会因 Origin 校验回 403"
            "（面板半残）。确实需要就加 --i-know-network-risk 再启动。")


class Handler(BaseHTTPRequestHandler):
    server_version = f"QuantDashboard/{APP_VERSION}"

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        """写响应。**客户端提前断开不算错误。**

        浏览器切标签页、刷新、探活超时（`_probe_instance` 只等 0.6 秒）
        都会让 wfile 写到一半就 ConnectionAborted。不吞掉的话，
        每发生一次就往控制台刷一段几十行的 traceback——面板一天要被轮询
        十几万次，这个噪音会把真正的问题淹掉。
        """
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            return

    def _json(self, status: int, payload) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False, default=str).encode(),
                   "application/json; charset=utf-8")

    # 回环主机名白名单。Host 头只允许这几个：面板只该从本机被打开。
    _LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")

    def _host_allowed(self) -> bool:
        """**所有**请求的 Host 校验（2026-11-18，承接上轮审计 A2）。

        为什么 GET 也要管：`_origin_allowed()` 只保护写接口，而 DNS rebinding
        攻击根本不需要跨站——恶意页面把自己的域名解析到 127.0.0.1，浏览器
        就认为"同源"，`fetch('/api/live')` 里带的是它自己的 Origin，
        但也带一个 `Host: evil.example` 头。所以判据只能是 Host：
        服务只认 127.0.0.1 / localhost / [::1]，域名一律 403。

        代价：写接口本来就挡住了丢钱，这个洞丢的是**账本**——余额、逐笔成交、
        教训库、API 用量都能被读走。所以它值得单独一条。

        Host 缺失（HTTP/1.0、某些老客户端、curl --http1.0）放行：那种请求
        不可能来自浏览器（浏览器必带 Host），挡它只会挡掉本机的脚本。
        """
        host = self.headers.get("Host")
        if not host:
            return True
        try:
            name = (urlsplit("//" + host.strip()).hostname or "").lower()
        except ValueError:
            return False
        allowed = set(self._LOOPBACK_HOSTS)
        # 显式绑到非回环地址时（--host + --i-know-network-risk），用那个地址
        # 访问是用户的明确选择，放行；但**域名仍然一律拒**——那正是
        # DNS rebinding 的入口。
        try:
            bound = str(self.server.server_address[0] or "").lower()
            if bound:
                allowed.add(bound)
        except Exception:  # noqa: BLE001
            pass
        return name in allowed

    def do_GET(self) -> None:  # noqa: N802
        if not self._host_allowed():
            self._json(403, {"ok": False, "error": "Host 不在本机回环地址内，已拒绝"})
            return
        parsed = urlparse(self.path)

        if parsed.path == "/":
            # 模板是 tools/ui/ 下的分片，每次请求按 mtime 缓存拼装：
            # 改完分片刷新即生效，不用重启面板。
            try:
                page = uiparts.load_template()
            except uiparts.TemplateMissing:
                self._send(500, b"template missing", "text/plain; charset=utf-8")
                return
            self._send(200, page, "text/html; charset=utf-8")
            return

        if parsed.path == "/api/accounts":
            # 账户列表 + 终端当前登录的是哪个。不读 MT5 历史，只问账户号。
            try:
                from live import paths
                from live.journal import probe_login

                cur = probe_login()
                rows = paths.list_accounts()
                if cur is not None:
                    paths.set_login(cur)
                    for r in rows:
                        r["current"] = str(r.get("login")) == str(cur)
                # 删除确认要显示「这个账户有多少笔」，顺手数一下账本行数
                for r in rows:
                    ledger = paths.account_dir(r.get("login")) / "deals.jsonl"
                    try:
                        r["deals"] = (sum(1 for line in ledger.read_text(encoding="utf-8").splitlines()
                                          if line.strip()) if ledger.exists() else 0)
                    except OSError:
                        r["deals"] = None
                payload = {"ok": True, "current": cur, "accounts": rows}
            except Exception as exc:  # noqa: BLE001
                payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "accounts": []}
            self._send(200, json.dumps(payload, ensure_ascii=False, default=str).encode(), "application/json; charset=utf-8")
            return

        if parsed.path == "/api/live":
            # 实盘账本：账户 + 持仓 + 逐笔统计 + 近期质量
            # ?force=1 跳过 15 秒缓存重新读 MT5
            # ?account=<login> 看归档的历史账户（离线读磁盘，不同步 MT5）
            # ?range=session|today|7d|30d|all 复盘台的时间范围（只影响 window 字段）
            #
            # 注意：这里**绝不调用 LLM**。GET 不能产生费用，
            # AI 复盘只在缓存命中时返回，否则 need_confirm=True 等用户确认。
            qs = parse_qs(parsed.query)
            force = "1" in (qs.get("force") or [])
            want = (qs.get("account") or [""])[0].strip()
            rng = (qs.get("range") or ["all"])[0].strip()
            try:
                from live import paths
                from live import reconcile
                from live.advisor import advise, api_call_summary, load_session_cache
                from live.journal import collect, collect_offline
                from live.stats import compute, risk_flags, window_stats

                offline = False
                if want:
                    from live.journal import probe_login

                    live_login = probe_login()
                    if live_login is not None and str(live_login) == want:
                        info = collect(force=force)
                    else:
                        info = collect_offline(want)
                        offline = True
                else:
                    info = collect(force=force)
                if not info.get("ok"):
                    self._send(
                        200,
                        json.dumps({"ok": False, "error": info.get("error")}, ensure_ascii=False).encode(),
                        "application/json; charset=utf-8",
                    )
                    return
                stats = compute(info["trades"], info["account"], info["deposits"], info.get("flows"))
                flags = risk_flags(stats)
                login = info.get("login") or want or None
                # 时间范围：stats 保持全账户口径不动（advice / flags / scoring
                # 都吃它），窗口结果单独放 window，由复盘台 KPI 与图表消费。
                window = window_stats(info["trades"], info["account"],
                                      info["deposits"], info.get("flows"),
                                      rng, info.get("sessions"))
                # 口径对账：全账户口径，不随窗口变——它解释的是"三套数字包含谁"。
                recon = reconcile.build(info, stats, login)
                # 逐笔进场理由：AI 复盘的输入之一，也随结果一起回给面板
                trade_notes = paths.read_trade_notes(login)
                # 人工标签（2026-11-20）：做单台能打标，复盘台却看不到——
                # 标签按 ticket 存在 trade_labels.json，复盘表的行是**券商账本**
                # （journal.build_trades，按月/按场上限截断），两条数据源之间
                # 原来没有任何 join。一次算好整张表，前端按 position_id 对。
                from live import labels as trade_labels

                label_map = trade_labels.label_map(login)

                advice = advise(stats, flags, info["trades"], allow_call=False,
                                scoring=info.get("scoring"), login=login, notes=trade_notes,
                                labels=label_map)

                # 场次复盘：只放最近 30 场，账本长期累积后不至于把响应撑爆
                from live import rules
                from live.sessions import mark_summary

                sessions = (info.get("sessions") or [])[:30]
                # 行为标记累计要用**全部**场次（截断前），否则累计数会随窗口漂移
                marks = mark_summary(info.get("sessions") or [])
                note_map = paths.read_notes(login)
                rule = rules.load(login).get("rule")
                # 已生成过的场次 AI 一起带上，避免每次刷新都显示「未生成」
                sid_set = {s["id"] for s in sessions}
                cached_sess = load_session_cache(login)
                session_advice = {
                    k: {"advice": v.get("advice"), "generated_at": v.get("generated_at")}
                    for k, v in cached_sess.items() if k in sid_set
                }
                payload = {
                    "ok": True,
                    "login": login,
                    "offline": offline,
                    "account": info["account"],
                    "positions": info["positions"],
                    "stats": stats,
                    "window": window,
                    "range": window.get("range"),
                    "reconcile": recon,
                    "flags": flags,
                    "advice": advice,
                    # 花钱的总数跟账户无关，汇总看；离线时不重复计数
                    "api_calls": api_call_summary(None if offline else login),
                    "sync": info["sync"],
                    # 只给最近 200 笔，账本长期累积后不至于把响应撑大
                    "trades": info["trades"][-200:],
                    "account_daily": info.get("account_daily") or [],
                    "quality": info.get("quality") or {},
                    "scoring": info.get("scoring") or {},
                    "sessions": sessions,
                    "mark_summary": marks,
                    "trade_notes": {k: (v or {}).get("note", "") for k, v in trade_notes.items()},
                    # 人工标签：{position_id: "趋势单 · 顺势突破"}。复盘表按它加一列，
                    # 手工单在券商账本里和程序单长得一样，没有这一列就分不出
                    # "走早了是执行问题"还是"这套打法本来就这么跑的"。
                    "trade_labels": label_map,
                    "sessions_error": info.get("sessions_error"),
                    "session_notes": note_map,
                    "session_advice": session_advice,
                    "rule": rule,
                    "rule_check": rules.summarize(rule, sessions),
                    "updated_at": info["updated_at"],
                }
            except Exception as exc:  # noqa: BLE001
                payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            self._send(200, json.dumps(payload, ensure_ascii=False, default=str).encode(), "application/json; charset=utf-8")
            return

        if parsed.path == "/api/autotrade":
            # AI 实时做单：只读状态，绝不在这里下单。
            # 启动/停止一律走 POST，且必须带 confirm。
            qs = parse_qs(parsed.query)
            want = (qs.get("account") or [""])[0].strip()
            try:
                from live import autotrade

                payload = autotrade.summary(want or None)
            except Exception as exc:  # noqa: BLE001
                payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            self._send(200, json.dumps(payload, ensure_ascii=False, default=str).encode(),
                       "application/json; charset=utf-8")
            return

        if parsed.path == "/api/lessons":
            # 教训库（跨场次）：只读，不花钱。为什么单独一个接口而不是塞进
            # /api/autotrade —— 它要扫所有归档流水数平仓笔，比状态查询重，
            # 面板轮询不该每 15 秒跑一次，改成用户点开时才拉。
            qs = parse_qs(parsed.query)
            want = (qs.get("account") or [""])[0].strip()
            try:
                from tools import lesson_stats

                rep = lesson_stats.build_report(want or None)
                payload = {"ok": True, "report": rep,
                           "text": lesson_stats.render(rep)}
            except Exception as exc:  # noqa: BLE001
                payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            self._send(200, json.dumps(payload, ensure_ascii=False, default=str).encode(),
                       "application/json; charset=utf-8")
            return

        if parsed.path == "/api/trade":
            # 单笔交易溯源：原料（K线/tick）→ 结构（ER/位置判定）→
            # 程序建议 vs 模型判断 → 执行结果 → 复盘。只读日志，
            # 终端在线时补拉历史行情重建当时的 14 根窗口，不调模型、不花钱。
            qs = parse_qs(parsed.query)
            want = (qs.get("account") or [""])[0].strip()
            ticket = (qs.get("ticket") or [""])[0].strip()
            if not ticket.isdigit():
                self._json(400, {"ok": False, "error": "缺 ticket 参数"})
                return
            try:
                from live import autotrade

                payload = autotrade.trade_detail(int(ticket), want or None)
            except Exception as exc:  # noqa: BLE001
                payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            self._send(200, json.dumps(payload, ensure_ascii=False, default=str).encode(),
                       "application/json; charset=utf-8")
            return

        if parsed.path == "/api/llm":
            # 当前模型配置：只读。key 只给尾 4 位，整串永不出服务端。
            try:
                from agent.llm import current_config
                from tools.switch_llm import (PROVIDERS, provider_of,
                                              variant_index_of, variants_of)

                cfg = current_config()
                pid = provider_of(cfg["base_url"])
                # 面板是两级下拉：供应商 → 模型。DeepSeek 的两项模型名相同，
                # 只能靠 thinking 区分，所以回填要给**下标**而不是模型名。
                payload = {
                    "ok": True,
                    "provider": pid,
                    "provider_name": (PROVIDERS[pid].get("label")
                                      or PROVIDERS[pid]["name"]) if pid else "自定义 / 未知",
                    "variant_index": (variant_index_of(pid, cfg["model"],
                                                       bool(cfg.get("thinking")))
                                      if pid else -1),
                    **cfg,
                    "providers": [
                        {
                            "id": k,
                            "name": v["name"],
                            "label": v.get("label") or v["name"],
                            "base_url": v["base_url"],
                            "default_model": v["model"],
                            "models": v.get("models") or [v["model"]],
                            # 模型下拉的选项：{model, thinking, label}
                            "variants": variants_of(k),
                            "note": v.get("note", ""),
                        }
                        for k, v in PROVIDERS.items()
                    ],
                }
            except Exception as exc:  # noqa: BLE001
                payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            self._send(200, json.dumps(payload, ensure_ascii=False, default=str).encode(),
                       "application/json; charset=utf-8")
            return

        if parsed.path == "/api/app/info":
            self._json(200, {
                "app": "aqa-dashboard",
                "frozen": appdirs.is_frozen(),
                "shell": _SHELL,
                "native_window": _WINDOW is not None,
                "pid": os.getpid(),
                "port": self.server.server_address[1],
                "data_root": str(appdirs.app_root()),
                "bundle_root": str(appdirs.bundle_root()),
                "env_file": str(appdirs.env_file()),
            })
            return

        if parsed.path == "/api/app/quit-preview":
            self._json(200, _quit_preview())
            return

        if parsed.path == "/api/app/update/check":
            # ?fresh=1 手动检查（绕过 60 秒节流）；前端启动时的自动检查不带。
            from tools import updater
            qs = parse_qs(parsed.query)
            self._json(200, updater.start_check(force="1" in (qs.get("fresh") or [])))
            return

        if parsed.path == "/api/app/update/progress":
            # check + download 两块状态一起回，前端一个轮询端点吃到底。
            from tools import updater
            self._json(200, updater.snapshot())
            return

        if parsed.path == "/api/app/version":
            # header 常驻显示当前版本号。轻端点：不碰网络，只读常量。
            from tools import updater
            self._json(200, {"ok": True,
                             "version": APP_VERSION,
                             "mode": updater.ui_mode()})
            return

        if parsed.path == "/api/setup":
            from agent.llm import current_config

            self._json(200, {
                "ok": True,
                "needed": setup_needed(),
                "frozen": appdirs.is_frozen(),
                "env_file": str(appdirs.env_file()),
                "env_exists": appdirs.env_file().is_file(),
                "config": current_config(),
            })
            return

        if parsed.path == "/api/lesson_packs":
            # 经验库包列表。读盘数行数不重（234 行 < 100KB），但也不放进
            # 每秒轮询——选择器只在打开/切换时拉。
            from live import lesson_packs
            self._json(200, {"ok": True, "active": lesson_packs.active_id(),
                             "packs": lesson_packs.list_packs()})
            return

        if parsed.path == "/api/lesson_packs/scan":
            # 扫 import/ 目录，列出用户放进来的 .jsonl。内容解析在导入时做。
            from live import lesson_packs
            self._json(200, {"ok": True, "files": lesson_packs.scan_import(),
                             "import_dir": str(lesson_packs.import_dir())})
            return

        self._send(404, b"not found", "text/plain; charset=utf-8")

    def _origin_allowed(self) -> bool:
        """写接口的跨站护栏：Origin/Referer 必须指向本面板（127.0.0.1 / localhost）。

        本地回环服务最大的攻击面不是"外人连进来"（127.0.0.1 只能本机访问），
        而是**用户浏览器里的任意网页**：它们可以朝 127.0.0.1:8765 随便发请求，
        body 想写什么写什么——confirm=true 只是 body 里的一个字段，攻击者
        照抄即可。一次成功的 POST /api/autotrade/start 就是真金白银的单。

        浏览器跨站请求一定带 Origin（fetch/XHR）或 Referer（表单提交）；
        同源请求（原生窗口 WebView2、--web 模式开的浏览器页）的 Origin
        是本面板自己的地址。所以判定规则：
          - Origin/Referer 缺失 → 放行。curl、脚本、单测、CLI 都没有这两个头，
            它们是本机进程的合法调用方。
          - 存在且指向 127.0.0.1 / localhost（端口不限，自动换端口也是自己）→ 放行。
          - 存在且指向其它任意源 → 403。这就是跨站请求伪造（CSRF）。
        """
        for header in ("Origin", "Referer"):
            value = self.headers.get(header)
            if not value:
                continue
            parsed = urlparse(value.strip())
            if parsed.scheme not in ("http", "https"):
                return False
            if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
                return False
        return True

    def do_POST(self) -> None:  # noqa: N802
        """写入口：场次备注 / 场次 AI / 删除账户 / 账户级 AI。

        两类约束不能破：
          1. 会花钱的（/api/advice、/api/session_advice）必须带 {"confirm": true}；
          2. 归档账户不能生成新的复盘——它连不上了，生成了也没法验证。
        备注和删账户不花钱，但仍然只接受显式 POST。
        """
        if not self._host_allowed():
            self._json(403, {"ok": False, "error": "Host 不在本机回环地址内，已拒绝"})
            return
        if not self._origin_allowed():
            self._json(403, {"ok": False, "error": "跨站请求被拒绝（Origin/Referer 不在本面板）"})
            return
        parsed = urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "bad json"})
            return

        routes = {
            "/api/session_note": self._post_session_note,
            "/api/session_advice": self._post_session_advice,
            "/api/trade_note": self._post_trade_note,
            "/api/accounts/delete": self._post_account_delete,
            "/api/rule": self._post_rule,
            "/api/advice": self._post_advice,
            "/api/autotrade/start": self._post_autotrade_start,
            "/api/autotrade/prefs": self._post_autotrade_prefs,
            "/api/trade_label": self._post_trade_label,
            "/api/autotrade/stop": self._post_autotrade_stop,
            "/api/autotrade/ack": self._post_autotrade_ack,
            "/api/autotrade/signal": self._post_autotrade_signal,
            "/api/autotrade/reset": self._post_autotrade_reset,
            "/api/autotrade/reset_lessons": self._post_autotrade_reset_lessons,
            "/api/llm/switch": self._post_llm_switch,
            "/api/app/quit": self._post_app_quit,
            "/api/app/update/apply": self._post_update_apply,
            "/api/app/update/download": self._post_update_download,
            "/api/setup": self._post_setup,
            "/api/lesson_packs/select": self._post_lesson_pack_select,
            "/api/lesson_packs/create": self._post_lesson_pack_create,
            "/api/lesson_packs/import": self._post_lesson_pack_import,
            "/api/lesson_packs/import_path": self._post_lesson_pack_import_path,
            "/api/lesson_packs/export": self._post_lesson_pack_export,
            "/api/lesson_packs/rename": self._post_lesson_pack_rename,
            "/api/lesson_packs/delete": self._post_lesson_pack_delete,
        }
        handler = routes.get(parsed.path)
        if handler is None:
            self._json(404, {"ok": False, "error": "not found"})
            return
        handler(body)

    # ---------------------------------------------------------- 各写入入口

    def _post_advice(self, body: dict) -> None:
        if body.get("account"):
            self._json(400, {"ok": False, "error": "归档账户无法生成新的 AI 复盘"})
            return
        if not body.get("confirm"):
            self._json(400, {"ok": False, "error": "缺少 confirm=true，拒绝调用付费 API"})
            return
        try:
            from live import labels as trade_labels
            from live import paths
            from live.advisor import advise, api_call_summary
            from live.journal import collect
            from live.stats import compute, risk_flags

            info = collect(force=True)
            if not info.get("ok"):
                payload = {"ok": False, "error": info.get("error")}
            else:
                stats = compute(info["trades"], info["account"], info["deposits"], info.get("flows"))
                flags = risk_flags(stats)
                result = advise(
                    stats, flags, info["trades"],
                    force=bool(body.get("force")), allow_call=True,
                    scoring=info.get("scoring"), login=info.get("login"),
                    notes=paths.read_trade_notes(info.get("login")),
                    # 标签也是复盘输入（2026-11-20）：不传的话 AI 复盘看到的
                    # "走早了"是混着所有打法的平均值，归因全归到执行上。
                    labels=trade_labels.label_map(info.get("login")),
                )
                payload = {"ok": result.get("ok", False), "advice": result, "api_calls": api_call_summary()}
                if not payload["ok"]:
                    payload["error"] = result.get("error")
        except Exception as exc:  # noqa: BLE001
            payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        self._json(200, payload)

    def _post_trade_label(self, body: dict) -> None:
        """给一笔单打标签：这笔为什么进、走的哪套打法。

        纯记录层——不挂单、不拦单、不动仓位。`clear=true` 撤销标签。
        校验全在 `live.labels.set_label` 里（regime 与 tag 必须成套），
        这里只负责把它翻成 400/200：**不在路由层写第二份合法值清单**，
        否则加一个标签要改两个地方，漏一处就是"界面能选、保存报错"。
        """
        from live import labels

        account = str(body.get("account") or "").strip() or None
        if body.get("clear"):
            cleared = labels.clear_label(body.get("ticket"), account)
            self._json(200, {"ok": True, "cleared": bool(cleared), "label": None})
            return
        try:
            item = labels.set_label(body.get("ticket"), body.get("regime"),
                                    body.get("tag"), account,
                                    note=str(body.get("note") or ""))
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            return
        self._json(200, {"ok": True, "label": item})

    def _post_autotrade_prefs(self, body: dict) -> None:
        """记住面板上的交易参数（品种 / 模式 / 间隔 / 纸面演练）。

        **不需要 confirm**：这是「下次打开时帮我填好」，不是「现在按这个跑」。
        真跑起来那一步仍然走 /api/autotrade/start 的确认弹窗，所以记住
        「真实做单」不会让任何一笔单绕过授权。也不碰 MT5、不调模型。
        """
        try:
            from live import autotrade, prefs

            res = prefs.save_prefs(body or {}, symbols=autotrade.TRADABLE_SYMBOLS)
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        # 一律 200：前端把这条当"顺手记一下"，200 里的 ok 字段才决定要不要提示。
        # 用 4xx 会让浏览器控制台红一片，而它并不影响任何操作。
        self._json(200, res)

    def _post_autotrade_start(self, body: dict) -> None:
        """启动 AI 做单。会真下单、会花钱调模型，所以 confirm 是硬要求。"""
        if not body.get("confirm"):
            self._json(400, {"ok": False, "error": "缺少 confirm=true，拒绝启动"})
            return
        try:
            from live import autotrade, paths
            from live.journal import probe_login

            login = probe_login()
            if login is None:
                self._json(200, {"ok": False,
                                 "error": "MT5 未连接或未登录，无法启动"})
                return
            want = str(body.get("account") or "").strip()
            if want and want != str(login):
                self._json(400, {"ok": False,
                                 "error": "只能对终端当前登录的账户做单，归档账户不行"})
                return
            paths.set_login(login)

            # 参数收敛统一走 autotrade.cfg_from_start_body：谁能改写在
            # autotrade.PANEL_FIELDS 里，别在这里再手写一遍字段映射。原来那
            # 份 14 个字段的手写清单正是不该存在的债——Cfg 有 49 个字段，
            # 漏掉的不报错、只是静默回落默认值，于是"调过又变回去"。
            try:
                cfg = autotrade.cfg_from_start_body(body)
            except ValueError as exc:
                # 类型错 / 改了不该改的参数：这是调用方的错，400 比 200 诚实。
                self._json(400, {"ok": False, "error": str(exc)})
                return
            # 间隔太短等于把点差当水喝；冷却只是防连环单的下限，无上限——
            # 「1 分钟内重开」的硬需求已删，教训库和刚平仓提醒管节奏。
            # 这些是逻辑约束，启动时就说清楚，别让它跑起来再悄悄违约。
            issues = autotrade.validate_cfg(cfg)
            if issues:
                self._json(400, {"ok": False, "error": "；".join(issues),
                                 "errors": issues})
                return
            # 真单先体检：最常见的失败是终端「算法交易」按钮没点开，
            # 提前查出来直接告诉用户去点按钮，比让他看一串「开仓失败」强。
            check = autotrade.precheck(cfg)
            if not check["ok"]:
                self._json(200, {"ok": False,
                                 "error": "；".join(check["errors"]),
                                 "errors": check["errors"]})
                return
            result = autotrade.WORKER.start(cfg, login=login)
            result["login"] = login
            if result.get("ok"):
                # 真跑起来的参数就是下次的默认值。前端 onchange 也会存一份，
                # 但那条路会因为页面刷新/请求失败漏掉；以实际启动的 cfg 为准，
                # 这样哪怕用户从没碰过控件、只点了一次「开始」，下次也记得住。
                try:
                    from live import prefs

                    prefs.save_prefs(prefs.prefs_from_cfg(cfg),
                                     symbols=autotrade.TRADABLE_SYMBOLS)
                except Exception:  # noqa: BLE001
                    pass   # 记不住默认值不该让已经起飞的线程报错
            self._json(200, result)
        except Exception as exc:  # noqa: BLE001
            self._json(200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def _post_autotrade_stop(self, body: dict) -> None:
        """停止 AI 并（默认）平掉所有持仓。

        `flatten` 默认为 True：用户点的是「关闭」，不是「暂停」。
        但平仓会动到他手动开的单，所以必须带 confirm。
        """
        if not body.get("confirm"):
            self._json(400, {"ok": False, "error": "缺少 confirm=true，拒绝平仓"})
            return
        try:
            from live import autotrade, paths
            from live.journal import probe_login

            login = probe_login()
            if login is not None:
                paths.set_login(login)
            flatten = bool(body.get("flatten", True))
            result = autotrade.WORKER.stop(login=login, flatten=flatten)
            result["login"] = login
            self._json(200, result)
        except Exception as exc:  # noqa: BLE001
            self._json(200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def _post_autotrade_ack(self, body: dict) -> None:
        """确认「停止时没平掉的仓位」已经处理过。

        只清标记，不下单、不平仓，所以不要 confirm——误点的代价只是红条没了，
        而不是动钱。真正动钱的入口在 `/stop` 与 `/signal`。
        """
        try:
            from live import autotrade, paths
            from live.journal import probe_login

            login = probe_login()
            if login is not None:
                paths.set_login(login)
            result = autotrade.ack_unmanaged(login=login)
            result["login"] = login
            self._json(200, result)
        except Exception as exc:  # noqa: BLE001
            self._json(200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def _post_autotrade_signal(self, body: dict) -> None:
        """回答一条待确认信号（AI 辅助模式）。

        这是**唯一一个"点一下就可能真下单"**的接口，所以两道门槛：
          · approve=True 必须带 confirm=true（前端本来就在同一次点击里发，
            但少一层校验就多一次误触的机会）；
          · 不在这里做冷却/锁——答复本身是幂等的，`answer_signal` 会校验
            id 与时限，过期的答复一律拒绝并说明原因。
        """
        sid = str(body.get("id") or "").strip()
        approve = bool(body.get("approve"))
        if approve and not body.get("confirm"):
            self._json(400, {"ok": False, "error": "缺少 confirm=true，拒绝下单"})
            return
        try:
            from live import autotrade, paths
            from live.journal import probe_login

            login = probe_login()
            if login is not None:
                paths.set_login(login)
            want = str(body.get("account") or "").strip()
            if want and login is not None and want != str(login):
                self._json(400, {"ok": False,
                                 "error": "只能回答当前登录账户的信号"})
                return
            result = autotrade.answer_signal(sid, approve, login=login)
            self._json(200, result)
        except Exception as exc:  # noqa: BLE001
            self._json(200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def _post_autotrade_reset(self, body: dict) -> None:
        """重置战绩（归档旧流水，不删）。**经验默认保留**，所以必须带 confirm。

        以前这里连经验一起清：教训挂在流水上，一归档就跟着消失。现在教训
        独立存 lessons.jsonl，清经验是另一个动作（`/reset_lessons`）。
        想连经验一起清，显式传 clear_lessons=true。
        """
        if not body.get("confirm"):
            self._json(400, {"ok": False, "error": "缺少 confirm=true，拒绝重置"})
            return
        try:
            from live import autotrade, paths
            from live.journal import probe_login

            login = probe_login()
            if login is not None:
                paths.set_login(login)
            want = str(body.get("account") or "").strip()
            if want and login is not None and want != str(login):
                self._json(400, {"ok": False,
                                 "error": "只能重置终端当前登录账户的 AI 流水"})
                return
            result = autotrade.reset_history(
                login=login, clear_lessons=bool(body.get("clear_lessons")))
            result["login"] = login
            self._json(200, result)
        except Exception as exc:  # noqa: BLE001
            self._json(200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def _post_autotrade_reset_lessons(self, body: dict) -> None:
        """只清 AI 攒的经验（教训库），战绩和持仓一律不动。

        **面板上已经没有入口了（2026-11-17）**：它和「删除这个包」语义重复，而且
        清完会留下一个名字不变、看着在用、实际为空的废包。接口留着给 CLI / 脚本用，
        面板的清理动作统一走 `/api/lesson_packs/delete`（软删除进 `_trash/`）。
        """
        if not body.get("confirm"):
            self._json(400, {"ok": False, "error": "缺少 confirm=true，拒绝清空经验"})
            return
        try:
            from live import autotrade, paths
            from live.journal import probe_login

            login = probe_login()
            if login is not None:
                paths.set_login(login)
            result = autotrade.reset_lessons(login=login)
            result["login"] = login
            self._json(200, result)
        except Exception as exc:  # noqa: BLE001
            self._json(200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def _post_llm_switch(self, body: dict) -> None:
        """换模型供应商：写 .env + 真调一次验证 + 进程内即时生效。

        为什么要 confirm：这会真花一次调用，而且换错了模型/供应商，
        下一轮决策就会失败（表现为「模型调用失败」，不会误下单，但白等一轮）。
        key 可以留空 = 沿用当前 key（只换模型时不必重填）。
        """
        if not body.get("confirm"):
            self._json(400, {"ok": False, "error": "缺少 confirm=true，拒绝切换"})
            return
        try:
            from agent.llm import current_config
            from tools.switch_llm import PROVIDERS, switch

            provider = str(body.get("provider") or "").strip()
            if provider not in PROVIDERS:
                self._json(400, {"ok": False,
                                 "error": f"不认识的供应商：{provider or '（空）'}"})
                return
            key = str(body.get("key") or "").strip()
            model = str(body.get("model") or "").strip()
            # 换供应商却没给 key = 拿老供应商的 key 去调新家，必然 401。
            # 这里先拦住，免得白花一次调用（还会把 .env 写脏再回滚）。
            if not key:
                cur = current_config()
                same = (cur["base_url"].rstrip("/")
                        == PROVIDERS[provider]["base_url"].rstrip("/"))
                if not same or not cur["key_set"]:
                    self._json(200, {
                        "ok": False,
                        "error": "换供应商必须填 key（当前 key 只对原来的供应商有效）",
                        "need_key": True,
                    })
                    return

            result = switch(provider, key or None, model or None,
                            thinking=bool(body.get("thinking")))
            if result.get("ok"):
                result["current"] = current_config()
                result["note"] = ("已生效，下一次决策就用它。"
                                  if result.get("verified") else "已写入，未验证。")
            self._json(200, result)
        except Exception as exc:  # noqa: BLE001
            self._json(200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def _post_app_quit(self, body: dict) -> None:
        """退出程序。这是**唯一可控的退出路径**。

        为什么不能靠关控制台窗口：Windows 给 CTRL_CLOSE_EVENT 的处理时限约 5 秒
        （conhost 硬编码），弹窗要人读、要点、要等平仓单回来，根本来不及；
        超时直接 TerminateProcess，裸仓就留在券商那边了。所以主路径放在这里，
        控制台 X 只做「尽力平仓」的兜底。

        `flatten=True` 会先市价平掉所有仓位再退出；False 则只停线程。
        """
        if not body.get("confirm"):
            self._json(400, {"ok": False, "error": "缺少 confirm=true"})
            return
        if _QUITTING.is_set():
            self._json(200, {"ok": True, "exiting": True, "note": "已经在退出"})
            return
        _QUITTING.set()
        res = _shutdown(bool(body.get("flatten", True)))
        self._json(200, {**res, "exiting": True, "shell": _SHELL})
        if _SHELL == "native":
            # 窗口模式：让窗口优雅消失，而不是把进程连窗口一起砍掉
            # （那样用户看到的和"崩溃"没法区分）。
            _schedule_window_quit(0.35)
        else:
            # 浏览器模式：原样保留。响应必须先把 JSON 写出去再让进程死，
            # 0.4s 留给浏览器读完。
            threading.Thread(target=lambda: (time.sleep(0.4), os._exit(0)),
                             name="quit", daemon=True).start()

    def _post_update_apply(self, body: dict) -> None:
        """一键升级：spawn 延迟安装链 → 本进程走正常退出链 → Setup 接管。

        与 quit 共用同一份退出实现和同一个 `_QUITTING` 事件——升级退出就是
        退出，不另写一条关停路径（两条实现迟早对不上账）。
        """
        if not body.get("confirm"):
            self._json(400, {"ok": False, "error": "缺少 confirm=true，拒绝升级"})
            return
        from tools import updater

        pre = updater.prepare_apply()
        if not pre.get("ok"):
            self._json(400, {"ok": False, "error": pre.get("error")})
            return
        preview = _quit_preview()
        if preview.get("count"):
            # 裸仓升级的风险不在文件（data/ 会保留），在「AI 线程死了没人管仓」。
            # 强制先平仓，和退出弹窗同一口径。
            self._json(400, {"ok": False,
                             "error": f"账户上还有 {preview['count']} 笔持仓，"
                                      "请先平仓或走退出流程后再升级"})
            return
        if _QUITTING.is_set():
            self._json(200, {"ok": True, "exiting": True, "note": "已经在退出"})
            return
        _QUITTING.set()
        try:
            updater.spawn_setup_then_quit()
        except Exception as exc:  # noqa: BLE001
            # 安装链没起来就不能退出：清掉退出标志，留在当前版本继续用。
            # 否则用户看到的是「程序自己没了、新版也没装上」。
            _QUITTING.clear()
            self._json(500, {"ok": False,
                             "error": f"启动安装程序失败，已继续使用当前版本 v{APP_VERSION}："
                                      f"{type(exc).__name__}: {exc}"})
            return
        self._json(200, {"ok": True, "exiting": True})
        if _SHELL == "native":
            _schedule_window_quit(0.35)
        else:
            threading.Thread(target=lambda: (time.sleep(0.4), os._exit(0)),
                             name="update-apply", daemon=True).start()

    def _post_update_download(self, body: dict) -> None:
        """开始下载安装包。只落一个文件到 data/update/，没有破坏性副作用，
        不强制 confirm——真正的动作门槛在 apply（confirm + 无持仓）。"""
        from tools import updater
        self._json(200, updater.start_download())

    def _post_setup(self, body: dict) -> None:
        """首启配置向导。写 .env + 真调一次验证 + 进程内生效。

        逻辑全部复用 `switch_llm.switch()`，不另写一套——它已经做了
        「备份 → 写 → 验证 → 失败回滚文件+进程环境」四件事，而且是全项目
        唯一被测试覆盖的配置写入路径。

        `skip=true` 只是记一个「别再来烦我」的标记，不动配置。
        """
        if body.get("skip"):
            try:
                appdirs.config_dir().mkdir(parents=True, exist_ok=True)
                appdirs.setup_marker().touch()
            except OSError as exc:
                self._json(200, {"ok": False, "error": f"写入标记失败：{exc}"})
                return
            self._json(200, {"ok": True, "skipped": True})
            return

        if not body.get("confirm"):
            self._json(400, {"ok": False, "error": "缺少 confirm=true（会真调一次模型）"})
            return
        try:
            from agent.llm import current_config
            from tools.switch_llm import ENV_FILE, PROVIDERS, switch

            provider = str(body.get("provider") or "").strip()
            key = str(body.get("key") or "").strip()
            model = str(body.get("model") or "").strip()
            if provider not in PROVIDERS:
                self._json(400, {"ok": False, "error": f"不认识的供应商：{provider or '（空）'}"})
                return
            if not key:
                self._json(400, {"ok": False, "error": "还没有填 key"})
                return

            existed_before = ENV_FILE.is_file()
            res = switch(provider, key, model or None, verify=True,
                         thinking=bool(body.get("thinking")))
            if res.get("ok"):
                appdirs.config_dir().mkdir(parents=True, exist_ok=True)
                appdirs.setup_marker().touch()
                res["current"] = current_config()
            elif not existed_before:
                # 首次配置失败 → 把半截 .env 删掉，别留一个「看着像配好了」的文件
                try:
                    ENV_FILE.unlink(missing_ok=True)
                except OSError:
                    pass
            self._json(200, res)
        except Exception as exc:  # noqa: BLE001
            self._json(200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    # ---------------------------------------------------------- 经验库包

    def _lesson_pack_action(self, body: dict, fn) -> None:
        """包操作的公共壳：取参数、调 lesson_packs、统一错误格式。"""
        try:
            from live import lesson_packs
            self._json(200, fn(lesson_packs))
        except Exception as exc:  # noqa: BLE001
            self._json(200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def _post_lesson_pack_select(self, body: dict) -> None:
        pid = str(body.get("id") or "").strip()
        if not pid:
            self._json(400, {"ok": False, "error": "缺少 id"})
            return
        self._lesson_pack_action(body, lambda lp: lp.select(pid))

    def _post_lesson_pack_create(self, body: dict) -> None:
        name = str(body.get("name") or "").strip()
        if not name:
            self._json(400, {"ok": False, "error": "请给经验库起个名字"})
            return
        self._lesson_pack_action(body, lambda lp: lp.create_empty(name))

    def _post_lesson_pack_import(self, body: dict) -> None:
        """file 必须是 /scan 返回的 name（不是任意路径）——后端从 import 目录拼接，
        防路径穿越。"""
        from live import lesson_packs
        fname = str(body.get("file") or "").strip()
        name = str(body.get("name") or "").strip()
        if not fname:
            self._json(400, {"ok": False, "error": "缺少 file（先扫描再导入）"})
            return
        # Path(name).name != name 挡掉任何带目录的写法（../ 也含 / 或 \）
        if Path(fname).name != fname:
            self._json(400, {"ok": False, "error": "file 只能是文件名"})
            return
        src = lesson_packs.import_dir() / fname
        if not src.is_file():
            self._json(400, {"ok": False, "error": f"import 目录里没有 {fname}"})
            return
        self._json(200, lesson_packs.import_from(src, name or src.stem))

    def _post_lesson_pack_import_path(self, body: dict) -> None:
        """原生窗口文件选择器的配套入口：body.path 是用户在系统对话框里
        **亲自选**的绝对路径。校验只留两道硬线（.jsonl 后缀 + 文件存在），
        不做更多设防——用户能用鼠标选中的文件就是他的明确意图。"""
        self._json(200, _import_lesson_pack_from_path(
            body.get("path"), str(body.get("name") or "").strip()))

    def _post_lesson_pack_export(self, body: dict) -> None:
        pid = str(body.get("id") or "").strip()
        if not pid:
            self._json(400, {"ok": False, "error": "缺少 id"})
            return
        # path 是用户在系统「另存为」对话框里亲手选的绝对路径。没给就落 export/
        # 目录——浏览器模式（拿不到原生对话框）靠这条降级，不能丢。
        dest = str(body.get("path") or "").strip()
        self._lesson_pack_action(body, lambda lp: lp.export_to(pid, dest or None))

    def _post_lesson_pack_rename(self, body: dict) -> None:
        pid = str(body.get("id") or "").strip()
        name = str(body.get("name") or "").strip()
        if not pid or not name:
            self._json(400, {"ok": False, "error": "缺少 id 或 name"})
            return
        self._lesson_pack_action(body, lambda lp: lp.rename(pid, name))

    def _post_lesson_pack_delete(self, body: dict) -> None:
        pid = str(body.get("id") or "").strip()
        if not body.get("confirm"):
            self._json(400, {"ok": False, "error": "缺少 confirm=true（经验删了心疼）"})
            return
        if not pid:
            self._json(400, {"ok": False, "error": "缺少 id"})
            return
        self._lesson_pack_action(body, lambda lp: lp.delete(pid))

    def _post_session_note(self, body: dict) -> None:
        """场次备注：一句话 + 可选标签。不花钱，所以不需要 confirm。"""
        from live import paths

        sid = str(body.get("session_id") or "").strip()
        if not sid:
            self._json(400, {"ok": False, "error": "缺少 session_id"})
            return
        try:
            notes = paths.write_note(
                sid, body.get("note") or "", body.get("tags") or [],
                login=body.get("account") or None,
            )
            self._json(200, {"ok": True, "session_notes": notes})
        except Exception as exc:  # noqa: BLE001
            self._json(200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def _post_trade_note(self, body: dict) -> None:
        """逐笔进场理由：为什么开这一单。不花钱，所以不需要 confirm。

        这是 AI 复盘唯一能看到「动机」的输入——只看价格和盈亏，
        模型只能给出「减少交易频率」这类正确但没用的话。
        """
        from live import paths

        pid = body.get("position_id")
        if pid in (None, ""):
            self._json(400, {"ok": False, "error": "缺少 position_id"})
            return
        try:
            data = paths.write_trade_note(
                pid, body.get("note") or "", login=body.get("account") or None
            )
            row = data.get(str(pid)) or {}
            self._json(200, {"ok": True, "position_id": str(pid), "note": row.get("note", "")})
        except Exception as exc:  # noqa: BLE001
            self._json(200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def _post_session_advice(self, body: dict) -> None:
        """本场 AI 分析（付费）。生成成功后顺手落一条「下一场规则」。"""
        if body.get("account"):
            self._json(400, {"ok": False, "error": "归档账户无法生成新的 AI 分析"})
            return
        if not body.get("confirm"):
            self._json(400, {"ok": False, "error": "缺少 confirm=true，拒绝调用付费 API"})
            return
        sid = str(body.get("session_id") or "").strip()
        try:
            from live import paths, rules
            from live.advisor import advise_session, api_call_summary
            from live.journal import collect

            info = collect(force=True)
            if not info.get("ok"):
                self._json(200, {"ok": False, "error": info.get("error")})
                return
            sessions = info.get("sessions") or []
            sess = next((s for s in sessions if s.get("id") == sid), None)
            if sess is None:
                self._json(404, {"ok": False, "error": "找不到这一场（可能刚被刷新掉）"})
                return
            prev = next((s for s in sessions if s.get("index") == sess["index"] - 1), None)
            login = info.get("login")
            rule = rules.load(login).get("rule")
            # 逐笔进场理由随场次一起喂给模型（只读，不改原对象）
            sess = dict(sess, trade_notes=paths.read_trade_notes(login))
            res = advise_session(
                sess, prev_session=prev,
                note=(paths.read_notes(login) or {}).get(sid),
                ctx={"rule": rule, "rule_check": rules.check(rule, sess)},
                allow_call=True, force=bool(body.get("force")), login=login,
            )
            payload = {
                "ok": bool(res.get("ok")),
                "advice": res,
                "api_calls": api_call_summary(),
                "rule": rules.load(login).get("rule"),
            }
            if not payload["ok"]:
                payload["error"] = res.get("error")
        except Exception as exc:  # noqa: BLE001
            payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        self._json(200, payload)

    def _post_account_delete(self, body: dict) -> None:
        """删除归档账户。默认软删除——目录移到 _trash/，可以手动移回来。"""
        if not body.get("confirm"):
            self._json(400, {"ok": False, "error": "缺少 confirm=true"})
            return
        login = str(body.get("login") or "").strip()
        if not login:
            self._json(400, {"ok": False, "error": "缺少 login"})
            return
        try:
            from live import paths
            from live.journal import probe_login

            cur = None
            try:
                cur = probe_login()
            except Exception:  # noqa: BLE001
                cur = None
            res = paths.delete_account(login, current=cur, hard=bool(body.get("hard")))
            if res.get("ok") and paths.current_login() == login:
                paths.set_login(None)   # 内存里的当前账户上下文也要清掉
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        self._json(200, res)

    def _post_rule(self, body: dict) -> None:
        """规则管理：目前只有「清掉当前规则」。"""
        from live import rules

        if body.get("action") != "clear":
            self._json(400, {"ok": False, "error": "unknown action"})
            return
        try:
            rules.clear(body.get("account") or None)
            self._json(200, {"ok": True, "rule": None})
        except Exception as exc:  # noqa: BLE001
            self._json(200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def log_message(self, fmt: str, *args) -> None:  # 静默，避免刷屏
        return


# ------------------------------------------------------------------ 配置向导

def setup_needed() -> bool:
    """要不要弹首启配置向导。

    判据是「模型能不能真调」，不是「.env 文件存不存在」——文件可能是空模板
    或者半截配置，那种情况恰恰最需要引导。
    `config/.setup_done` 存在 = 用户点过「稍后设置」，就不再拦他。
    """
    try:
        if appdirs.setup_marker().is_file():
            return False
        from agent.llm import current_config

        return not current_config().get("key_set")
    except Exception:  # noqa: BLE001
        return False                # 判定本身失败绝不能卡住面板


# ------------------------------------------------------------------ 退出

# 经验包单文件导入上限。正常包几十 KB；10 MB 足够最重的历史积累，
# 同时挡住"给个几 GB 的 jsonl 让面板读进内存"这种资源滥用。
_MAX_PACK_IMPORT_BYTES = 10 * 1024 * 1024

_QUITTING = threading.Event()


def _resolve_import_path(raw) -> tuple["Path | None", "str | None"]:
    """把文件选择器返回的绝对路径解析成可导入的源文件。返回 (path, error)。"""
    # 注意先对**原串**判空再交给 Path：Path("") 会变成 "."，空串判断就失效了
    cleaned = str(raw or "").strip().strip('"').strip()
    if not cleaned:
        return None, "缺少 path"
    src = Path(cleaned)
    if src.suffix.lower() != ".jsonl":
        return None, "只能导入 .jsonl 文件"
    if not src.is_file():
        return None, f"文件不存在：{src}"
    try:
        if src.stat().st_size > _MAX_PACK_IMPORT_BYTES:
            return None, f"文件超过 {_MAX_PACK_IMPORT_BYTES // 1024 // 1024} MB，拒绝导入"
    except OSError as exc:
        return None, f"无法读取文件：{exc}"
    return src, None


def _import_lesson_pack_from_path(raw, name: str) -> dict:
    """文件选择器导入的完整流程（校验 + 落盘），handler 与测试共用。"""
    from live import lesson_packs
    src, err = _resolve_import_path(raw)
    if err:
        return {"ok": False, "error": err}
    return lesson_packs.import_from(src, name or src.stem)

# 窗口模式的状态。`_SHELL` 是唯一区分「原生窗口 / 浏览器」的开关，
# 所有新分支都挂在它上面，保证 --web 的代码路径与加窗口之前逐字节一致。
_SHELL = "browser"                  # "browser" | "native"
_WINDOW = None                      # pywebview.Window，仅 native
_exit_allowed = threading.Event()   # 置位 = 这次关闭是程序自己发起的，放行
_last_close_ask = 0.0               # 防连点 X 弹两次
_fullscreen = False
_over_top = False
_raise_seq = 0                      # raise_window 的代次，防旧定时器撤掉新置顶

# ---------------------------------------------------------------- 窗口置顶
# 为什么这两件事要自己调 Win32，而不用 pywebview 的 restore() / on_top：
#
#   · restore() 的实现是「无条件 WindowState = Normal」。最大化窗口被信号
#     叫醒一次就掉成小窗，用户每收一次信号都要手动再最大化一次。
#     实机复现 12/12 次（每轮 maximize → restore，WindowState 全部变成
#     Normal），不是偶发。
#   · on_top 是**直接给 WinForms 控件属性赋值**，而这些桥方法跑在 js_api 的
#     工作线程上。跨线程改 Form 属性是未定义行为（WinForms 只在 Debug 编译
#     里检查），Win32 这一层由系统投递，不经过托管层的控件状态。
#
# 所以：只动 z 序，只在真的最小化时才还原，窗口的 Max/Normal 状态一个字节
# 都不碰。
_SW_RESTORE = 9
_HWND_TOPMOST = -1
_HWND_NOTOPMOST = -2
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010
_SWP_NOOWNERZORDER = 0x0200
_WM_NULL = 0
_SMTO_BLOCK = 0x0001
_SMTO_ABORTIFHUNG = 0x0002

_u32_ready = False


def _user32():
    """取 user32 并显式声明参数类型。

    不声明的话 ctypes 会把句柄当 C int 传，64 位下靠"值足够小"侥幸不出错；
    而 HWND_TOPMOST 是 -1，必须走 c_void_p 才能正确传成 0xFFFFFFFFFFFFFFFF。
    """
    global _u32_ready
    import ctypes
    from ctypes import wintypes

    u = ctypes.windll.user32
    if not _u32_ready:
        u.IsIconic.argtypes = [wintypes.HWND]
        u.IsIconic.restype = wintypes.BOOL
        u.IsZoomed.argtypes = [wintypes.HWND]
        u.IsZoomed.restype = wintypes.BOOL
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.ShowWindow.restype = wintypes.BOOL
        u.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.UINT]
        u.SetWindowPos.restype = wintypes.BOOL
        u.SendMessageTimeoutW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
            wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
        u.SendMessageTimeoutW.restype = wintypes.LPARAM
        _u32_ready = True
    return u


def _window_hwnd() -> int:
    """宿主窗口句柄；拿不到返回 0（浏览器模式、窗口没建好、已经销毁）。

    走 `win.native.Handle` 是为了快（信号路径上每来一次都调）。**窗口已经
    卡死时这条读不到**——窗口过程不回消息，读句柄本身就会挂住。需要探活
    的地方一律用 `_find_main_hwnd()`。
    """
    w = _WINDOW
    if w is None:
        return 0
    try:
        h = int(w.native.Handle.ToInt32() or 0)
    except Exception:  # noqa: BLE001
        return 0
    return h if h > 0 else 0


def _find_main_hwnd() -> int:
    """纯 Win32 枚举出本进程的主窗口句柄——**窗口卡死时也能返回**。

    两个坑都实测踩过：
      · `win.native.Handle` 跨线程读 Form 属性，窗口一睡死就一起挂住；
      · `GetWindowTextLengthW` 同进程内是**发消息**问窗口的（WM_GETTEXTLENGTH），
        一样会挂。所以这里只读窗口样式位（GetWindowLong 是直接读内存），
        一个消息都不发。
    """
    import ctypes
    from ctypes import wintypes

    u = _user32()
    if not getattr(u, "_aqa_enum_ready", False):
        u.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetWindowThreadProcessId.restype = wintypes.DWORD
        u.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        u.GetWindowLongW.restype = ctypes.c_long
        u._aqa_enum_ready = True

    pid = os.getpid()
    hit: list[int] = []
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    GWL_STYLE, GWL_EXSTYLE = -16, -20
    WS_CAPTION, WS_VISIBLE = 0x00C00000, 0x10000000
    WS_EX_TOOLWINDOW = 0x00000080

    def _cb(hwnd, _lp):
        wpid = wintypes.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
        if wpid.value != pid:
            return True
        style = u.GetWindowLongW(hwnd, GWL_STYLE)
        if (style & WS_VISIBLE) != WS_VISIBLE:
            return True
        if (style & WS_CAPTION) != WS_CAPTION:      # 无标题栏的辅助窗口不算
            return True
        if u.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
            return True
        hit.append(int(hwnd))
        return False

    try:
        u.EnumWindows(proc(_cb), 0)
    except Exception:  # noqa: BLE001
        return 0
    return hit[0] if hit else 0


def _is_minimized(h: int) -> bool:
    try:
        return bool(_user32().IsIconic(h))
    except Exception:  # noqa: BLE001
        return False


def _set_topmost(h: int, on: bool) -> None:
    """只改 z 序：不动位置、不动尺寸、不抢焦点。

    SWP_NOACTIVATE 是刻意的——抢焦点会打断用户正在别处输入的东西，
    信号需要的是「看得见」，不是「抢走键盘」。
    """
    from ctypes import wintypes

    _user32().SetWindowPos(
        wintypes.HWND(h),
        wintypes.HWND(_HWND_TOPMOST if on else _HWND_NOTOPMOST),
        0, 0, 0, 0,
        _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_NOOWNERZORDER)


# ------------------------------------------------------------- 卡死取证
# 2026-10-29 00:04 真的卡死过一次（Windows 事件日志 AppHangB1 / python.exe），
# 事件日志只有"停止响应"，不带任何线程栈，事后完全没法定位。
# 所以常驻一个探针：每 2 秒问窗口一次"你还在吗"，连续两次没回应就把**所有
# 线程的 Python 栈**落到 data/logs/ui_hang_*.log。下次卡死有据可查。
#
# 用 SendMessageTimeout(SMTO_ABORTIFHUNG) 而不是普通 SendMessage：目标线程
# 已经卡住时它立刻返回 0，不会把探针自己一起搭进去。
_hang_dump_lock = threading.Lock()
_last_hang_dump = 0.0


def _ui_responsive(h: int, timeout_ms: int = 700) -> bool:
    import ctypes
    from ctypes import wintypes

    res = ctypes.c_size_t(0)
    try:
        rc = _user32().SendMessageTimeoutW(
            wintypes.HWND(h), _WM_NULL, 0, 0,
            _SMTO_ABORTIFHUNG | _SMTO_BLOCK, timeout_ms, ctypes.byref(res))
    except Exception:  # noqa: BLE001
        return True                  # 探不了就当没事，绝不误报
    return bool(rc)


def _dump_ui_hang(tag: str) -> str | None:
    """把所有线程的 Python 栈写进 data/logs/，返回文件路径。

    只在卡死/恢复时各写一次，且有 10 分钟冷却——探针自己不能变成刷盘源。
    """
    global _last_hang_dump
    if not _hang_dump_lock.acquire(blocking=False):
        return None
    try:
        if tag == "hung":
            now = time.time()
            if now - _last_hang_dump < 600:
                return None
            _last_hang_dump = now
        import faulthandler

        from live import appdirs

        d = appdirs.data_dir() / "logs"
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"ui_hang_{time.strftime('%Y%m%d-%H%M%S')}_{tag}.log"
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"# {time.strftime('%Y-%m-%d %H:%M:%S')} {tag} "
                    f"pid={os.getpid()}\n")
            faulthandler.dump_traceback(file=f, all_threads=True)
        return str(p)
    except Exception:  # noqa: BLE001
        return None
    finally:
        _hang_dump_lock.release()


def _start_ui_watchdog() -> None:
    """窗口线程的响应看门狗（只在 native 模式起，daemon 线程）。"""

    def loop() -> None:
        h = 0
        for _ in range(120):          # 最多等 30 秒让窗口建好
            # 用 EnumWindows：窗口已经卡住时 `win.native.Handle` 会一起挂住，
            # 那种情况下更要拿到句柄（否则永远等不到第一次探测）。
            h = _find_main_hwnd()
            if h:
                break
            time.sleep(0.25)
        if not h:
            return
        bad = 0
        since = 0.0
        while True:
            time.sleep(2.0)
            if not _find_main_hwnd():
                return                # 窗口没了，探针跟着退
            if _ui_responsive(h):
                if bad >= 2:
                    _dump_ui_hang(f"recovered_after_{int(time.time() - since)}s")
                bad = 0
                since = 0.0
                continue
            bad += 1
            if bad == 2:              # 连续两次 = 约 4 秒无响应，够 Windows 判 hung
                since = time.time()
                _dump_ui_hang("hung")

    threading.Thread(target=loop, name="ui-watchdog", daemon=True).start()


# pywebview 的对话框 id：OPEN=10 / FOLDER=20 / SAVE=30（2.x 起没变过）。
# 没装 pywebview 时用它兜底。为什么需要兜底：_dialog_type 只是**一次常量查询**，
# 不该因为一个可选依赖缺失就抛异常——调用方（_Bridge.pick_export_path）会把
# 异常包成 ok=False，于是"没有 pywebview 的机器"上这批用例永远红着（CI 就是
# 没装 pywebview 的环境，10-29 连续 10 次 tests 失败里有 6 条是这么来的）。
# 真没有 pywebview 就没有窗口对象，这组数字不会被送进任何真实对话框。
_DIALOG_IDS = {"OPEN": 10, "FOLDER": 20, "SAVE": 30}


def _dialog_type(name: str) -> int:
    """取 pywebview 的对话框类型常量（"OPEN" / "SAVE" / "FOLDER"）。

    pywebview 6 起 ``OPEN_DIALOG`` / ``SAVE_DIALOG`` 这些模块常量全部标了废弃，
    而且它们是 module_property——**每访问一次就打一行 warning**。用户在「导入」
    点几次，控制台就刷几行，看着像程序有毛病。优先用 ``FileDialog`` 枚举，
    只有在老版本 pywebview 上才回落到旧常量（那时也只能忍着那行 warning）。
    """
    try:
        import webview
    except ImportError:
        # 可选依赖缺失不等于"这个功能坏了"：常量是稳定的，按已知值返回，
        # 调用方有没有窗口对象由它自己判（_WINDOW is None）。
        return _DIALOG_IDS[name]

    fd = getattr(webview, "FileDialog", None)
    val = getattr(fd, name, None) if fd is not None else None
    if val is not None:
        return int(val)
    return int(getattr(webview, f"{name}_DIALOG"))


class _Bridge:
    """暴露给页面 JS 的接口（pywebview 的 js_api）。

    三条规矩：
      · 参数和返回值都必须是 JSON 能表达的；
      · 全部 try/except 包住——桥里抛异常在页面上只是一句看不懂的
        Promise rejection，比没有还难查；
      · 这些方法跑在 pywebview 的工作线程里，不要在这里做超过几百毫秒的事。
    """

    def ping(self):
        return {"ok": True, "native": True, "shell": _SHELL}

    def pick_lesson_file(self):
        """弹系统「打开文件」对话框选一个 .jsonl 经验包。

        桥里唯一一个允许长时间阻塞的方法：模态对话框本来就是在等用户
        操作，不是慢代码。浏览器模式没有窗口对象，前端会降级回
        import 目录的老流程。
        """
        if _WINDOW is None:
            return {"ok": False, "error": "仅窗口模式支持文件选择"}
        try:
            files = _WINDOW.create_file_dialog(
                _dialog_type("OPEN"), allow_multiple=False,
                file_types=("经验库文件 (*.jsonl)", "所有文件 (*.*)"))
            p = files[0] if files else None
            return {"ok": True, "path": p,
                    "name": Path(p).stem if p else None}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def pick_export_path(self, default_name=None):
        """弹系统「另存为」对话框，让用户决定经验库导到哪里。

        和 pick_lesson_file 一样是允许阻塞的方法（模态框本来就在等用户）。
        浏览器模式没有窗口对象，返回 ok=False，前端据此降级回 export/ 目录。
        """
        if _WINDOW is None:
            return {"ok": False, "error": "仅窗口模式支持文件选择"}
        try:
            import re

            # 文件名清洗只在 Python 这一侧做一次：经验库名可能带 / \ : * ? " < > |
            # 这类字符，直接塞给 save_filename 在 Windows 上是非法文件名。
            # 前端只管把库名原样递过来，别让它再写一份清洗规则。
            name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_",
                          str(default_name or "lesson_pack"))[:60].strip(" .")
            if not name:
                name = "lesson_pack"
            if not name.lower().endswith(".jsonl"):
                name += ".jsonl"
            # 起始目录显式给：winforms 那边 directory 为空会去读 HOMEPATH，
            # 而 HOMEPATH 是不带盘符的（\Users\xxx），WinForms 认不了。
            home = Path.home()
            start = home / "Downloads"
            files = _WINDOW.create_file_dialog(
                _dialog_type("SAVE"),
                directory=str(start if start.is_dir() else home),
                save_filename=name,
                file_types=("经验库文件 (*.jsonl)", "所有文件 (*.*)"))
            p = files[0] if files else None
            return {"ok": True, "path": p,
                    "name": Path(p).name if p else None}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def quit_dismissed(self):
        """用户在退出弹窗上点了「取消」。目前只需让他点得通。"""
        return {"ok": True}

    def quit_now(self, flatten=True):
        """兜底：HTTP 服务已经死掉、页面还活着时还能退。

        正常路径一律走 `POST /api/app/quit`——**只有一份退出实现**，
        别让两条路分叉。
        """
        if _QUITTING.is_set():
            return {"ok": True, "exiting": True}
        _QUITTING.set()
        threading.Thread(
            target=lambda: (_shutdown(bool(flatten)), _schedule_window_quit(0.1)),
            name="bridge-quit", daemon=True).start()
        return {"ok": True, "exiting": True}

    def set_fullscreen(self, on):
        """真全屏：让宿主窗口铺满显示器并盖住任务栏。

        DOM 的 requestFullscreen 在 WebView2 里只铺满控件边界，标题栏还在，
        所以窗口模式下改走这里；拿不到窗口对象就返回 False 让前端降级。
        """
        global _fullscreen
        on = bool(on)
        if _WINDOW is None:
            return {"ok": False}
        if on == _fullscreen:
            return {"ok": True, "fullscreen": _fullscreen}
        try:
            _WINDOW.toggle_fullscreen()
            _fullscreen = on
            return {"ok": True, "fullscreen": on}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def set_on_top(self, on):
        """用户手动的「窗口置顶」开关。

        走 Win32 SetWindowPos 而不是 `_WINDOW.on_top = ...`：pywebview 的
        on_top 是**直接给 WinForms 控件属性赋值**，而这里跑在 js_api 的
        工作线程上——跨线程改 Form 属性是未定义行为（WinForms 只在 Debug
        编译里检查它），最坏把消息泵搅坏。SetWindowPos 由系统投递，不经过
        托管层的控件状态。
        """
        global _over_top
        h = _window_hwnd()
        if not h:
            return {"ok": False, "on_top": _over_top}
        try:
            _set_topmost(h, bool(on))
            _over_top = bool(on)
            return {"ok": True, "on_top": _over_top}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                    "on_top": _over_top}

    def state(self):
        return {"native": _WINDOW is not None, "shell": _SHELL,
                "fullscreen": _fullscreen, "on_top": _over_top}

    def raise_window(self, hold_sec=5):
        """把窗口叫到前台并短暂置顶——AI 辅助模式的信号弹窗用它喊人。

        **窗口的 Max / Normal 状态不参与判定，只在真的最小化时才还原。**
        这是修 bug，不是优化：`_WINDOW.restore()` 无论如何都会把窗口设成
        Normal，于是每收一次信号，最大化的面板就掉成小窗。

        为什么不是永久置顶：那是用户自己按的开关（set_on_top），弹窗借用
        几秒后就还回去。为什么不是只响铃：面板被最小化或被压在其他窗口后面
        时，光有声音找不到窗口，而信号 90 秒就作废了。
        """
        h = _window_hwnd()
        if not h:
            return {"ok": False, "error": "仅窗口模式支持"}
        try:
            prev_on_top = bool(_over_top)
            was_min = _is_minimized(h)
            if was_min:
                # SW_RESTORE 由系统恢复到「最小化之前」的状态：原本最大化就
                # 回最大化。这和 pywebview 的 restore() 是两回事。
                _user32().ShowWindow(h, _SW_RESTORE)
            if not prev_on_top:          # 本来就置顶着，不用再抬一次
                _set_topmost(h, True)
            hold = max(1.0, min(60.0, float(hold_sec or 5)))

            # 代次号：连续两次信号时，第一次的定时器会把第二次刚设上的置顶
            # 撤掉（实测：hold=1 的 Timer 在 1 秒后正好抹掉下一次的 topmost）。
            # 只有最新一次的定时器有权撤销。
            global _raise_seq
            _raise_seq += 1
            my_seq = _raise_seq

            def _release():
                if prev_on_top:
                    return               # 用户自己开的置顶，别替他关
                if my_seq != _raise_seq:
                    return               # 后面还有更新的 raise，交给它收尾
                try:
                    _set_topmost(h, False)
                except Exception:  # noqa: BLE001
                    pass

            threading.Timer(hold, _release).start()
            return {"ok": True, "hold_sec": hold,
                    "restored_to": prev_on_top, "was_minimized": was_min,
                    "seq": my_seq}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _register_window(win) -> None:
    global _WINDOW
    _WINDOW = win
    _start_ui_watchdog()


def _on_window_closing() -> bool:
    """窗口 X 被点时调用，**在 GUI 线程里**。

    这里绝不允许阻塞——阻塞就等于窗口卡死。所以绝不等用户选完再返回：
    先拦下（False），起个线程让页面去弹自己的确认框，选完走
    `POST /api/app/quit`。那条路会置 `_exit_allowed` 再 destroy，
    于是 closing 第二次触发时直接放行。

    好处是「用户点取消」时 Python 侧没有任何等待中的对象要清理，
    连点 X 也只是重来一次，没有死锁的可能。
    """
    if _exit_allowed.is_set():
        return True                       # 自己发起的 destroy，放行
    if _QUITTING.is_set():
        return False                      # 退出流程已在跑，等它 destroy
    global _last_close_ask
    now = time.time()
    if now - _last_close_ask < 2.0:       # 连点 X：弹窗已经开着，忽略
        return False
    _last_close_ask = now
    threading.Thread(target=_ask_close, name="close-ask", daemon=True).start()
    return False                          # 先拦住，问完再说


def _ask_close() -> None:
    try:
        if _WINDOW is not None:
            _WINDOW.evaluate_js(
                "window.aqaNative && window.aqaNative.onCloseRequested()")
            return
    except Exception:  # noqa: BLE001
        pass
    _native_fallback_quit()               # 页面挂了也得有出口


def _native_fallback_quit() -> None:
    """JS 完全失联时的最后一条路：Win32 对话框，不依赖任何前端代码。"""
    from tools import desktop

    p = _quit_preview()
    n = int(p.get("count") or 0)
    if not n:
        _shutdown(flatten=False)
        _schedule_window_quit(0.1)
        return
    f = float(p.get("float_pnl") or 0)
    # 早先这里写「本策略不挂止盈止损」——错了。开仓成交后 _attach_entry_sl 会把
    # 硬止损挂到券商端（只不挂 TP），所以「选否」并不等于裸奔。但挂载失败的那笔
    # 确实没有，两种情形要分开说，别让用户照着一个过期前提做决定。
    bare = int(p.get("bare_count") or 0)
    prot = ("券商端止损仍在生效，只是不挂止盈"
            if not bare else f"其中 {bare} 笔没有券商端止损")
    yes = desktop.message_box(
        f"账户上还有 {n} 笔持仓，浮动盈亏 {f:+.2f} USD。\n\n"
        "「是」= 先市价平掉所有仓位再退出\n"
        f"「否」= 强制退出，仓位会留在券商那边（{prot}，之后没人看着）",
        style=desktop.MB_YESNO | desktop.MB_ICONWARNING,
    )
    _shutdown(flatten=bool(yes))
    _schedule_window_quit(0.1)


def _schedule_window_quit(delay: float = 0.35) -> None:
    """先让 JSON 读完、页面画出「正在退出」，再关窗。

    destroy() 会再触发一次 closing —— 那时 `_exit_allowed` 已置位，直接放行。
    万一 destroy 不生效（WinForms 的 Close 不是严格线程安全），5 秒后硬退：
    此时仓位已经处理过，硬退是安全的。
    """
    def run() -> None:
        time.sleep(delay)
        _exit_allowed.set()
        try:
            if _WINDOW is not None:
                _WINDOW.destroy()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(5.0)
        os._exit(0)

    threading.Thread(target=run, name="window-quit", daemon=True).start()


def _quit_preview() -> dict:
    """退出前体检：**只读**，不下单、不启动终端。

    `allow_launch=False` 是关键：用户可能已经把 MT5 关了，这时候去
    initialize() 会白等 60 秒，点个退出按钮卡一分钟。
    """
    out = {"ok": True, "positions": [], "count": 0, "float_pnl": 0.0,
           "running": False, "dry_run": None, "mt5": False, "error": None,
           # 有几笔**没有**券商端止损。退出确认要说真话：早先这里写死
           # 「本策略不挂止盈止损」，而 send_open 现在的 _attach_entry_sl 每笔
           # 都往券商端挂 SL（只不挂 TP）。用户据此判断「选否=裸奔」，实际
           # 还有一条保护位在券商那边；反过来挂载失败的那笔也确实是裸的，
           # 得让他知道是哪一种。默认 0 = 不制造假警报。
           "bare_count": 0, "sl_count": 0}
    try:
        from live import autotrade

        st = autotrade.load_state()
        out["running"] = bool(st.get("running")) and autotrade.WORKER.alive()
        out["dry_run"] = (st.get("cfg") or {}).get("dry_run")
    except Exception:  # noqa: BLE001
        pass
    try:
        from live.journal import open_positions

        pos = open_positions(allow_launch=False)
        # positions_get 的 sl 是 0.0 表示没挂。挂载失败的笔在 open 行留
        # sl_broker=0（见 _attach_entry_sl），这里按券商端实际状态数，不按日志。
        with_sl = sum(1 for p in pos if float(p.get("sl") or 0) > 0)
        out.update(mt5=True, positions=pos, count=len(pos),
                   float_pnl=round(sum(float(p.get("profit") or 0) for p in pos), 2),
                   sl_count=with_sl, bare_count=len(pos) - with_sl)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


def _shutdown(flatten: bool) -> dict:
    """停 AI（必要时清仓）→ 断开 MT5。任何异常都必须返回：退出不能被它挡住。"""
    res: dict = {"ok": True, "count": 0, "failed": []}
    try:
        from live import autotrade

        res = autotrade.WORKER.stop(flatten=flatten)
    except Exception as exc:  # noqa: BLE001
        res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    try:
        from live.journal import disconnect

        disconnect()
    except Exception:  # noqa: BLE001
        pass
    return res


# 回调对象必须留模块级引用：被 GC 之后系统再调就是野指针，直接崩。
_CTRL_REF = None


def _emergency_flatten(deadline: float = 4.0) -> dict:
    """控制台被关时的兜底平仓。**时限 4 秒**，因为 Windows 只给约 5 秒。

    不用 `WORKER.stop()`：它内部 `join(timeout=15)`，必然超时。
    只发平仓单（每笔实测 < 300ms）是唯一来得及的做法。
    不弹窗、不 initialize——弹窗会阻塞 handler 导致被强杀，initialize 要 60 秒。
    """
    from live import autotrade

    box: dict = {}

    def run() -> None:
        try:
            cfg = autotrade.cfg_from_state() or autotrade.Cfg()
            box["r"] = autotrade.close_all(cfg, why="控制台被关闭，自动清仓")
        except Exception as exc:  # noqa: BLE001
            box["e"] = f"{type(exc).__name__}: {exc}"

    t = threading.Thread(target=run, name="emergency-flatten", daemon=True)
    t.start()
    t.join(deadline)
    box["finished"] = not t.is_alive()
    try:
        appdirs.logs_dir().mkdir(parents=True, exist_ok=True)
        with (appdirs.logs_dir() / "quit.log").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": int(time.time()), **box},
                                ensure_ascii=False, default=str) + "\n")
    except Exception:  # noqa: BLE001
        pass
    return box


def _install_console_guard() -> None:
    """关控制台窗口时尽力平仓。

    **故意不弹窗**：handler 在 5 秒内不返回就会被 TerminateProcess，
    MessageBoxW 是同步阻塞，弹了也只会闪一下然后连仓一起被杀。
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
        def _handler(event: int) -> bool:
            if event in (2, 5, 6):          # CTRL_CLOSE / LOGOFF / SHUTDOWN
                try:
                    _emergency_flatten(4.0)
                except Exception:  # noqa: BLE001
                    pass
            return True                      # 交回系统按默认规则退出

        global _CTRL_REF
        _CTRL_REF = _handler
        ctypes.windll.kernel32.SetConsoleCtrlHandler(_CTRL_REF, True)
    except Exception:  # noqa: BLE001
        pass


def _live_recorder(interval_s: int = 300, allow_launch: bool = True) -> None:
    """后台线程：定时同步实盘账本并写每日快照。

    为什么放在面板进程里：面板是唯一「会一直开着」的常驻进程。
    这样即使没人看页面，账本和每日余额也一直在记。
    用 daemon 线程，主进程退出时自动结束。

    `allow_launch=True` 时如果发现 MT5 没开，会尝试把它拉起来。
    这个只有面板自己是由资源管理器/bat 启动时才有效——从 agent 进程树里
    拉 MT5 会 0xC0000139，所以不要指望在别处调 collect 也能自动启动。
    """

    def loop() -> None:
        ok = False
        while True:
            try:
                from live.journal import collect

                info = collect(force=True, allow_launch=allow_launch)
                ok = bool(info.get("ok"))
                if not ok:
                    print(f"[live] 同步失败: {info.get('error')}")
            except Exception as exc:  # noqa: BLE001
                ok = False
                print(f"[live] 同步异常: {type(exc).__name__}: {exc}")
            # 连上了就按正常间隔；没连上就 20 秒重试一次，别让人等 5 分钟
            time.sleep(interval_s if ok else min(20, interval_s))

    t = threading.Thread(target=loop, name="live-recorder", daemon=True)
    t.start()


def _parse_args(argv=None):
    import argparse

    p = argparse.ArgumentParser(description="SeatOne 状态面板")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--host", default="127.0.0.1",
                   help="监听地址。默认只回环；非回环地址需要 --i-know-network-risk")
    p.add_argument("--i-know-network-risk", action="store_true",
                   help="确认知道风险后才允许 --host 绑到非回环地址（账本会对局域网开放）")
    p.add_argument("--no-open", action="store_true",
                   help="不起任何界面（只跑服务，给脚本/测试用）")
    p.add_argument("--web", action="store_true",
                   help="用浏览器打开（调试 / 多屏看板），不创建原生窗口")
    p.add_argument("--native", action="store_true",
                   help="强制开原生窗口（源码态调试窗口用；打包版默认就是窗口）")
    p.add_argument("--no-live", action="store_true", help="不启动实盘后台同步线程")
    p.add_argument("--no-launch", action="store_true", help="MT5 没开时不要尝试自动启动它")
    p.add_argument("--live-interval", type=int, default=300, help="实盘同步间隔（秒）")
    return p.parse_args(argv)


def _print_banner(url: str, args, port: int) -> None:
    print(f"面板地址: {url}")
    if port != args.port:
        print(f"注意：{args.port} 被别的程序占用，已自动改用 {port}")
    print(f"数据目录: {appdirs.app_root()}")


def _start_background_work(args) -> None:
    """实盘同步线程。

    只在「本进程拥有服务端」时启动——attach 到别人那台的第二个窗口
    绝不能起，否则两份同时写账本。
    """
    if args.no_live:
        return
    _live_recorder(args.live_interval, allow_launch=not args.no_launch)
    auto = "关" if args.no_launch else "开"
    print(f"实盘记录: 每 {args.live_interval}s 同步一次 -> data/live/  (自动启动 MT5: {auto})")


def _run_headless(server, url: str, args) -> int:
    """加原生窗口之前的**全部**行为，一行没改。

    `--web` / `--no-open` / 源码态直跑都走这里。这是调试入口，
    也是 WebView2 出问题时的退路，所以它必须永远和今天一致。
    """
    _install_console_guard()
    print("Ctrl+C 停止")
    if appdirs.is_frozen() and not args.web:
        print("[!] 这是无界面模式（--no-open）。要开窗口请直接双击程序。")
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        server.server_close()
    return 0


def _run_windowed(server, url: str, args) -> int:
    """原生窗口：HTTP 进子线程，窗口占主线程。

    `webview.start()` 必须占主线程（WinForms 消息循环），所以顺序和
    无界面模式是反的：窗口关掉之后才轮到 server 收尾。
    """
    from tools import desktop

    if not desktop.webview2_version():
        # 缺运行时：给下载页，或者退回浏览器模式。完全不弹框会让用户
        # 以为程序坏了；直接崩更糟。
        return desktop.prompt_missing_webview2(
            lambda: _run_headless(server, url, args))

    global _SHELL
    _SHELL = "native"

    http = threading.Thread(target=server.serve_forever,
                            kwargs={"poll_interval": 0.25},
                            name="http", daemon=True)
    http.start()
    try:
        desktop.run_window(
            url=url,
            title="SeatOne — 实盘账本",
            js_api=_Bridge(),
            on_window=_register_window,
            on_closing=_on_window_closing,
            storage_path=appdirs.data_dir() / "webview",
        )
    except Exception as exc:  # noqa: BLE001
        desktop.message_box(
            f"窗口启动失败：{type(exc).__name__}: {exc}\n\n"
            "可以先用浏览器模式打开：\n"
            f"  {url}\n"
            "或给程序加 --web 参数。")
        return 1
    finally:
        server.shutdown()
        server.server_close()
        http.join(2)
    return 0


def _run_attach(args, url: str, existing: dict) -> int:
    """已经有一份在跑。本进程**不拥有服务端**：不起服务、不起 live 线程、
    关窗不碰对方的进程。"""
    print(f"已经有一份在跑（pid={existing.get('pid')}）：{url}")
    print("同一个账户只允许一个面板实例——两份会互相覆盖状态、重复下单。")
    if args.no_open:
        return 0
    if args.web:
        webbrowser.open(url)          # --web：行为与加窗口之前一致
        return 0

    from tools import desktop

    if not desktop.webview2_version():
        webbrowser.open(url)          # 没有运行时：退回浏览器，别拿错误糊人
        return 0
    try:
        desktop.run_window(
            url=url,
            title="SeatOne — 实盘账本（已有一份在运行）",
            js_api=None,              # attach 窗口不能有任何写入口
            on_window=_register_window_attach,
            on_closing=lambda: True,  # 点 X 直接关，不影响主进程
            storage_path=None,
            attach=True,
        )
        return 0
    except Exception:  # noqa: BLE001
        webbrowser.open(url)
        return 0


def _register_window_attach(win) -> None:
    """attach 窗口不接管全局 _WINDOW / _SHELL —— 它只是对方进程上的一个看板。

    但要在页面里打个标记，好让「退出程序」按钮知道自己是老二，
    免得它 POST 到对方进程把真正在跑的那份关掉。
    """
    def mark() -> None:
        time.sleep(0.8)
        try:
            win.evaluate_js("window.__AQA_ATTACH__ = true")
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=mark, name="attach-mark", daemon=True).start()


def main(argv=None) -> int:
    args = _parse_args(argv)

    # 两条启动前置检查，都在建目录/起线程之前：
    #   · 非回环 host 必须显式确认（账本会对局域网开放）；
    #   · 源码态只允许一份（两份会写同一个状态文件、重复下单）。
    guard = _host_guard(args)
    if guard:
        print(f"[!] {guard}")
        if appdirs.is_frozen() and not args.no_open:
            from tools import desktop
            desktop.message_box(guard, style=desktop.MB_ICONERROR)
        return 2
    if not _acquire_instance_mutex():
        print("[!] 已经有一份面板在运行。同一台机器只允许一份——"
              "两份会写同一个 autotrade_state.json、重复下单。")
        return 2

    # 可写目录先建好。放到 Program Files 这类只读位置时这里就报错，
    # 而不是等用户第一次点「开始做单」才 500——那时候根本看不出是权限问题。
    appdirs.ensure_writable_dirs()

    # 经验库：index 为空时把各账户现有的 lessons.jsonl 提取成包（原文件保留）。
    # 放在起服务/窗口之前——面板和 AI 做单读的都是 active 包，得先把包建出来。
    # 幂等：index 已有包就什么都不做。
    try:
        from live import lesson_packs
        lesson_packs.ensure_first_run()
        lesson_packs.absorb_scratch()
    except Exception as exc:  # noqa: BLE001
        # 迁移失败绝不能挡住面板启动——教训还在原文件里，没丢
        print(f"[!] 经验库迁移失败（不影响启动）：{type(exc).__name__}: {exc}")

    # 更新器：进入软件时自动检查新版本，同时判定上次升级的结局。
    # auto_check_on_start 自己吞掉所有异常并降级返回「继续用当前版本」，
    # 外层再兜一层只是双保险——github.com 连不上是常态，检测绝不能拖慢启动。
    try:
        from tools import updater
        r = updater.auto_check_on_start()
        if r.get("degraded"):
            print(f"[!] 自动检查更新失败，继续使用当前版本：{r.get('error')}")
        elif r.get("last_upgrade") and not r["last_upgrade"]["ok"]:
            print(f"[!] 上次升级未完成，继续使用 v{APP_VERSION}")
    except Exception as exc:  # noqa: BLE001
        print(f"[!] 更新器初始化失败（不影响启动）：{type(exc).__name__}: {exc}")

    # 账本日切备份：data/live/accounts/<login>/ 是唯一副本，MT5 历史有保留期，
    # 写坏了没有任何地方能恢复。启动即备份一次，后台线程每 30 分钟检查一次
    # （面板可能连着开几天，只备份一次的话跨天就没有新快照）。
    # 只读源目录、只写 data/backups/，失败不影响启动。
    try:
        from live import backup

        backup.start_daily()
    except Exception as exc:  # noqa: BLE001
        print(f"[!] 备份轮转启动失败（不影响启动）：{type(exc).__name__}: {exc}")

    # 信号提醒：AI 辅助模式出信号时，把窗口还原并短暂置顶。
    # 注册要早（在起服务之前）：回调在 worker 线程里被调，只判 _WINDOW 是否为
    # None，窗口创建前就注册好，信号来了才不至于漏。没窗口（headless/CLI）
    # 时 raise_window 自己返回 ok:False，无害。
    try:
        from live import autotrade as _at

        def _signal_raise(sig):
            # _Bridge 无实例状态，临时实例即可；raise_window 内部只读全局
            # _WINDOW，无窗口（headless）时返回 ok:False，无害。
            threading.Thread(target=_Bridge().raise_window,
                             kwargs={"hold_sec": 5}, daemon=True).start()

        _at.register_signal_notifier(_signal_raise)
    except Exception as exc:  # noqa: BLE001
        print(f"[!] 信号提醒注册失败（不影响启动）：{type(exc).__name__}: {exc}")

    try:
        server, port, existing = _start_server(args.host, args.port)
    except SystemExit as exc:
        # 端口全被占满。窗口模式没有控制台可看，必须弹出来。
        if args.web or not appdirs.is_frozen():
            raise
        from tools import desktop

        desktop.message_box(str(exc), style=desktop.MB_ICONERROR)
        return 1

    url = f"http://{args.host}:{port}"

    if existing:
        return _run_attach(args, url, existing)

    _print_banner(url, args, port)

    # 窗口模式的判据：打包版默认开窗；源码态默认浏览器（方便刷新和 DevTools），
    # 想调试窗口就加 --native。
    want_window = (args.native or appdirs.is_frozen()) and not (args.web or args.no_open)

    if not want_window:
        _start_background_work(args)
        return _run_headless(server, url, args)

    _start_background_work(args)
    if appdirs.is_frozen():
        print("[!] 窗口会在启动后打开。退出请用窗口里的「退出程序」，"
              "或直接点窗口右上角 X（有持仓会先问你）。")
    return _run_windowed(server, url, args)


if __name__ == "__main__":
    import sys

    sys.exit(main())
