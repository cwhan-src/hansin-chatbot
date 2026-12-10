"""한신 PoC 웹앱 — 로컬 전용 (http://127.0.0.1:8765).

hansin_chat.py 의 기억·일정·선제 알림 로직을 그대로 쓰고, 화면만 브라우저로 옮겼다.
- 앱을 열면 한신이 먼저 말을 걸지 판단한다 (trigger=event).
- 백그라운드에서 비정기적으로(HANSIN_CHECK_SEC 기본 60초의 0.5~2.5배 간격) 일정·무응답을 보고 선제 알림을 판단한다.
- 대화에서 "몇 시에 / 끝나면 알려줘"라고 하면 예약해 두었다가 그 시각에 먼저 말한다.
- 화면은 5초마다 새 알림을 가져온다. 탭이 숨어 있으면 브라우저 알림으로도 띄운다.

실행: .venv/Scripts/python.exe hansin_app.py [--test]   → 브라우저에서 http://127.0.0.1:8765
--test: 30초~2분 30초 사이 무작위 간격으로 주제를 바꿔 먼저 질문한다 (하루 상한·중복 규칙 끔).
"""
import json
import os
import re
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# hansin_chat 이 읽기 전에 정해야 한다
if "--test" in sys.argv:
    os.environ["HANSIN_TEST_MODE"] = "1"  # 주제를 바꿔 자주 먼저 질문 (hansin_chat.TEST_BLOCK)
os.environ.setdefault("HANSIN_CHECK_SEC", "60")

import anthropic  # noqa: E402

import hansin_chat as core  # noqa: E402

HERE = Path(__file__).parent
PAGE = (HERE / "hansin_app.html").read_bytes()
PORT = 8765

events, events_lock = [], threading.Lock()  # 선제 판단 결과 (SILENT 포함, 화면의 판단 근거 패널용)
history = core.load_history()  # 지난 실행의 최근 대화를 이어 쓴다


def push(out, trigger):
    with events_lock:
        events.append({"id": len(events) + 1, "at": datetime.now().strftime("%H:%M:%S"), "trigger": trigger,
                       "decision": out.get("decision"), "message": core.announce(out) or "",
                       "options": out.get("options") or [], "reason": out.get("reason", "")})


def history_view():
    """화면 복원용 말풍선 목록. 내부 메시지(ACT·스킬 결과)는 빼고, 답변 JSON에서 message·근거·스킬을 꺼낸다."""
    rows, skill = [], None
    with core.lock:
        saved = list(history)
    for m in saved:
        c = m["content"]
        if m["role"] == "user":
            c = re.sub(r"^(<tool_result[^>]*>.*?</tool_result>|\(ACT 결과:[^\n]*\))\n?", "", c, flags=re.S)  # 괄호형은 v0.6 기록
            if c and not c.startswith(("<skill_instructions", "(load_skill 결과)")):
                rows.append({"role": "me", "text": c})
            continue
        try:
            o = json.loads(c)
        except json.JSONDecodeError:
            rows.append({"role": "bot", "text": c.strip()})
            continue
        if o.get("decision") == "ACT" and (o.get("action") or {}).get("tool") == "load_skill":
            skill = (o["action"].get("args") or {}).get("skill_name")
            continue
        rows.append({"role": "bot", "text": o.get("message", ""), "decision": o.get("decision"),
                     "reason": o.get("reason", ""), "skill": skill})
        skill = None
    return rows


def snapshot(mem):
    now = datetime.now()
    return {"memories": mem["memories"], "muted_topics": mem["muted_topics"],
            "schedule": [{"at": f"{t:%H:%M}", "title": title} for t, title in core.upcoming(mem, now)],
            "reminders": [{"id": r["id"], "at": r["at"][5:].replace("T", " "), "text": r["text"] + {"daily": " (매일)", "weekly": " (매주)"}.get(r.get("repeat"), "") + (" (멈춤)" if r.get("paused") else "")}
                          for r in sorted(mem["reminders"], key=lambda r: r["at"])],
            "proactive_log": mem["proactive_log"][-10:], "sent_today": core.sent_today(mem, now),
            "daily_cap": core.daily_cap(mem), "proactivity": mem["settings"]["proactivity"], "check_sec": core.CHECK_SEC, "idle_min": core.IDLE_MIN, "test_mode": core.TEST_MODE}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        core.get_log().info(core.mask("http " + fmt % args))

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 20_000:
            raise ValueError("too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        if self.path == "/":
            return self.send(200, PAGE, "text/html; charset=utf-8")
        if self.path == "/api/history":
            return self.send(200, history_view())
        if self.path == "/api/state":
            return self.send(200, snapshot(self.server.mem))
        if self.path.startswith("/api/events"):
            since = int(self.path.partition("since=")[2] or 0)
            with events_lock:
                return self.send(200, [e for e in events if e["id"] > since])
        self.send(404, {"error": "not found"})

    def do_POST(self):
        mem, client = self.server.mem, self.server.client
        try:
            data = self.body()
            if self.path == "/api/chat":
                text = str(data.get("text", "")).strip()[:2000]
                if not text:
                    return self.send(400, {"error": "빈 메시지"})
                msg, out = core.reply(client, mem, history, text)
                return self.send(200, {"message": msg, "decision": (out or {}).get("decision"),
                                       "reason": (out or {}).get("reason", ""), "skill": (out or {}).get("skill")})
            if self.path in ("/api/open", "/api/tick"):
                event = "사용자가 방금 한신 앱을 열었다" if self.path == "/api/open" else None
                for r in core.due_reminders(mem):
                    push(r, "예약 알림")
                out = core.proactive_check(client, mem, force=True, event=event)
                if out:
                    push(out, "event" if event else "수동 확인")
                return self.send(200, {"called": out is not None})
            if self.path == "/api/schedule":
                at = core.add_schedule(mem, str(data.get("time", "")), str(data.get("title", "")))
                return self.send(200 if at else 400, snapshot(mem) if at else {"error": "시간(HH:MM)과 제목을 확인해 주세요"})
            if self.path == "/api/reminder/delete":
                with core.lock:
                    mem["reminders"] = [r for r in mem["reminders"] if r["id"] != data.get("id")]
                    core.save_mem(mem)
                return self.send(200, snapshot(mem))
            if self.path == "/api/memory/delete":
                with core.lock:
                    mem["memories"] = [m for m in mem["memories"] if m["id"] != data.get("id")]
                    core.save_mem(mem)
                return self.send(200, snapshot(mem))
            self.send(404, {"error": "not found"})
        except (ValueError, json.JSONDecodeError) as e:
            core.get_log().warning(core.mask(f"잘못된 요청 {self.path}: {e!r}"))
            self.send(400, {"error": "잘못된 요청"})
        except anthropic.AuthenticationError:
            self.send(401, {"error": "API 키가 맞지 않아요. .env 의 ANTHROPIC_API_KEY 를 확인해 주세요."})
        except anthropic.APIError as e:
            core.get_log().error(core.mask(f"모델 호출 실패 {self.path}: {e.__class__.__name__}"))
            self.send(502, {"error": f"모델 호출 실패: {e.__class__.__name__}"})


def main():
    core.ensure_key()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)  # 로컬에서만 열린다
    server.client, server.mem = anthropic.Anthropic(), core.load_mem()
    stop = threading.Event()
    threading.Thread(target=core.proactive_loop, daemon=True,
                     args=(server.client, server.mem, stop,
                           lambda out: push(out, "예약 알림" if out.get("decision") == "REMINDER" else "자동 확인"))).start()
    print(f"한신 PoC: http://127.0.0.1:{PORT}  (종료: Ctrl+C)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()


if __name__ == "__main__":
    main()
