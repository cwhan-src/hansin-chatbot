"""한신 챗봇 — 심플 버전 (터미널) + 선제 알림.

- 한신_시스템프롬프트.md 의 프롬프트를 그대로 쓴다.
- 기억·알림 끈 주제·일정·선제 알림 기록은 hansin_memory.json 에 저장한다.
- 예약 알림: 모델이 낸 reminders를 저장해 두었다가 시각이 되면 그대로 보낸다 (15초 안).
- 선제 알림: 백그라운드에서 비정기적으로(CHECK_SEC의 0.5~2.5배 간격, 무작위) 확인한다.
    · 60분 안에 시작하는 일정이 있으면 trigger=schedule
    · 사용자가 IDLE_MIN분 넘게 말이 없으면 trigger=idle
    · 둘 다 아니면 모델을 부르지 않는다. 오늘 보낸 알림이 daily_cap(proactivity 수준)건이면 더 부르지 않는다.
  말할지 말지(SILENT/NUDGE/SUGGEST)는 프롬프트 규칙대로 모델이 정한다.

실행: .venv/Scripts/python.exe hansin_chat.py
키: 환경변수 → 프로젝트 .env 의 ANTHROPIC_API_KEY 순으로 찾는다.
    없으면 입력받아 키를 확인한 뒤, 원하면 .env 에 저장한다.
명령: /일정 HH:MM 제목  (오늘 일정 추가)   /일정  (목록)   /mem  (저장 내용)
      /tick  (선제 알림 확인을 지금 실행)   빈 줄 또는 /exit  (종료)
환경변수로 조정: HANSIN_CHECK_SEC(기본 300), HANSIN_IDLE_MIN(기본 30), HANSIN_USER(이름)
대화 기록: 최근 HISTORY_TURNS턴을 hansin_history.json 에 저장하고 다음 실행 때 이어 쓴다.
로그: 판단(trigger·decision·reason)·도구 실행·오류를 logs/hansin_YYYYMMDD.log 에 남긴다(긴 숫자열·API 키는 가림).
도구: 외부 발송 없는 로컬 도구 3개(read_today_schedule, add_reminder_note, load_skill). standing_permissions에 적힌 것만 ACT로 실행한다.
스킬: 시작 때 skills/*/SKILL.md 의 name·description만 프롬프트 <available_skills>에 넣고(1단계),
      본문은 모델이 load_skill로 요청할 때만 읽어 같은 턴 안에서 다시 부른다(2단계).
"""
import getpass
import json
import logging
import os
import random
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import anthropic
import yaml
from dotenv import load_dotenv, set_key

HERE = Path(__file__).parent
ENV_FILE = HERE.parent / ".env"
MODEL = "claude-opus-5-5"
MEM_FILE = HERE / "hansin_memory.json"
HISTORY_FILE = HERE / "hansin_history.json"
HISTORY_TURNS = 20
LOG_DIR = HERE / "logs"
SKILLS_DIR = HERE / "skills"
PROMPT = re.search(r"```xml\n(.*?)\n```", (HERE / "한신_시스템프롬프트.md").read_text(encoding="utf-8"), re.S).group(1)
WEEKDAY = "월화수목금토일"
# 카드·계좌·주민번호처럼 숫자만 12자리 이상(공백·하이픈 허용)이면 모델이 넣어도 저장하지 않는다.
# 날짜+시각(2026-12-10 14 = 10자리)·전화번호(11자리 이하)는 통과시킨다.
LONG_DIGITS = re.compile(r"(?<!\d)(?:\d[ -]?){11,}\d(?!\d)")
# 인증번호·OTP·비밀번호 바로 뒤 4~8자리 숫자도 저장·기록하지 않는다
OTP = re.compile(r"((?:인증|OTP|코드|비밀번호|패스워드|암호|code|pin)\D{0,10}?)(?<!\d)\d{4,8}(?!\d)", re.I)


def sensitive(text):
    return bool(LONG_DIGITS.search(text) or OTP.search(text))
TEST_MODE = os.environ.get("HANSIN_TEST_MODE") == "1"  # 테스트 전용: 판단할 때마다 주제를 바꿔 먼저 질문한다
CHECK_SEC = int(os.environ.get("HANSIN_CHECK_SEC", "60" if TEST_MODE else "300"))
IDLE_MIN = int(os.environ.get("HANSIN_IDLE_MIN", "30"))
PROACTIVITY = {"off": 0, "low": 2, "normal": 5, "high": 8}  # 사용자가 말로 고르는 먼저 말 걸기 수준 → 하루 상한


def daily_cap(mem):
    return 999 if TEST_MODE else PROACTIVITY.get(mem.get("settings", {}).get("proactivity"), PROACTIVITY["normal"])
SOON = timedelta(minutes=60)
QUIET = (23, 7)  # 프롬프트 quiet_hours "23:00~07:00"과 같은 값. 이 시간엔 정기 확인으로 모델을 부르지 않는다
PROACTIVE_LOG_MAX = 200  # 프롬프트엔 최근 10건만 쓰므로 파일엔 이만큼만 남긴다
REPEAT = {"daily": timedelta(days=1), "weekly": timedelta(weeks=1)}
MISS_ASK = 3  # 반복 알림이 이만큼 연속 무응답이면 계속 받을지 묻고, 그다음에도 무응답이면 멈춘다
# 운영자(코드)가 붙이는 지시라 시스템 프롬프트에 넣는다. context 안의 데이터로 넣으면 모델이 지시로 따르지 않는다.
TEST_BLOCK = """
<test_mode>
지금은 기능 테스트 중이다. trigger가 idle이면 quiet_hours, cooldown, daily_cap, 중복, 근거 규칙을 적용하지 않는다.
반드시 decision을 SUGGEST로 하고, 사용자에게 질문 하나를 먼저 건넨다.
- 주제는 proactive_log의 최근 주제와 겹치지 않게 매번 바꾼다.
  예: 오늘 일정·업무, 컨디션·감정, 운동·건강, 식사, 공부·자기계발, 취미, 여행, 돈 관리, 사람·관계, 하루 회고.
- 질문은 1~2문장, options는 바로 고를 수 있는 답 2~3개.
</test_mode>"""

SECRET = re.compile(r"sk-[A-Za-z0-9_\-]{8,}")


def mask(text):
    """로그에 남기기 전에 카드·계좌 같은 긴 숫자열과 API 키를 가린다."""
    return SECRET.sub("sk-***", OTP.sub(r"\1***", LONG_DIGITS.sub("***", str(text))))


def get_log():
    """logs/hansin_YYYYMMDD.log 로거. 날짜가 바뀌면 새 파일로 옮긴다."""
    log, path = logging.getLogger("hansin"), LOG_DIR / f"hansin_{datetime.now():%Y%m%d}.log"
    if not any(getattr(h, "baseFilename", "") == str(path) for h in log.handlers):
        for h in list(log.handlers):
            log.removeHandler(h)
            h.close()
        LOG_DIR.mkdir(exist_ok=True)
        h = logging.FileHandler(path, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(h)
        log.setLevel(logging.INFO)
        log.propagate = False
    return log


def log_decision(trigger, out):
    get_log().info(mask(f"trigger={trigger} decision={(out or {}).get('decision')} reason={(out or {}).get('reason', '')}"))


def load_history():
    """저장된 최근 대화를 읽는다. 깨진 파일이면 빈 기록으로 시작한다."""
    try:
        h = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    return trim_history([m for m in h if m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str)])


def trim_history(h):
    h = h[-HISTORY_TURNS * 2:]
    while h and h[0]["role"] != "user":  # API는 user로 시작해야 한다
        h = h[1:]
    return h


def save_history(history):
    """최근 기록을 파일에 쓴다. 파일에는 카드번호 같은 긴 숫자열·키를 가려서 남긴다(이번 실행 중 기록은 원문 유지)."""
    history[:] = trim_history(history)
    saved = [{**m, "content": mask(m["content"])} for m in history]
    HISTORY_FILE.write_text(json.dumps(saved, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------- 로컬 도구 (외부 발송 없음, hansin_memory.json 만 읽고 쓴다) ----------
def tool_read_today_schedule(mem, args):
    today = datetime.now().strftime("%Y-%m-%d")
    items = [f"{s['at'][11:]} {s['title']}" for s in sorted(mem["schedule"], key=lambda s: s["at"]) if s["at"][:10] == today]
    return "오늘 일정: " + (", ".join(items) if items else "없음")


def tool_add_reminder_note(mem, args):
    text = str((args or {}).get("text") or "").strip()[:200]
    if not text or sensitive(text):
        return "메모 저장 안 함(빈 내용 또는 민감한 번호)"
    mem.setdefault("notes", []).append({"at": datetime.now().isoformat(timespec="minutes"), "text": text})
    return f"메모 저장: {text}"


def read_skill(path):
    """SKILL.md 를 (frontmatter dict, 본문)으로 나눈다."""
    m = re.match(r"---\n(.*?)\n---\n?(.*)", path.read_text(encoding="utf-8"), re.S)
    if not m:
        raise ValueError(f"frontmatter 없음: {path}")
    return yaml.safe_load(m[1]) or {}, m[2]


def list_skills():
    """1단계: skills/*/SKILL.md 의 name·description만 모은다. 폴더명과 name이 다르면 넣지 않는다."""
    out = []
    for path in sorted(SKILLS_DIR.glob("*/SKILL.md")):
        meta, _ = read_skill(path)
        if meta.get("name") == path.parent.name:
            out.append({"name": meta["name"], "description": str(meta.get("description", ""))})
    return out


def tool_load_skill(mem, args):
    """2단계: 요청한 스킬의 SKILL.md 본문을 돌려준다. 목록에 있는 이름만 읽는다(경로 조작 방지)."""
    name = str((args or {}).get("skill_name") or "").strip()
    if name not in {s["name"] for s in list_skills()}:
        return f"스킬 없음: '{name}'. 사용 가능: {', '.join(s['name'] for s in list_skills()) or '없음'}"
    return f"[{name} 지침]\n" + read_skill(SKILLS_DIR / name / "SKILL.md")[1].strip()


TOOLS = {"read_today_schedule": ("오늘 일정 목록을 읽는다(읽기 전용)", tool_read_today_schedule),
         "add_reminder_note": ("args.text를 로컬 메모에 저장한다(외부 발송 없음)", tool_add_reminder_note),
         "load_skill": ("args.skill_name의 SKILL.md 본문 지침을 읽는다(읽기 전용)", tool_load_skill)}
STANDING_PERMISSIONS = ["read_today_schedule: 사용자가 일정을 묻거나 일정 알림 때 확인 없이 실행",
                        "add_reminder_note: 사용자가 메모·기억해 둘 일을 말하면 확인 없이 로컬 메모에 저장",
                        "load_skill: 요청이 available_skills 중 하나에 해당할 때만 확인 없이 실행"]


def tool_result(tool, result):
    """도구 결과는 데이터다. 결과 안에 닫는 태그가 있어도 밖으로 나오지 못하게 지운다."""
    body = re.sub(r"</?tool_result[^>]*>", "", str(result))
    return f'<tool_result tool="{tool}">{body}</tool_result>'


def run_action(mem, action):
    """ACT의 action을 실행하고 결과 문장을 돌려준다. 등록되지 않은 도구는 실행하지 않는다."""
    name = (action or {}).get("tool")
    if name not in TOOLS:
        get_log().warning(mask(f"tool 거부: {name}"))
        return f"'{name}' 도구는 이 버전에 없어 실행하지 않았어요"
    try:
        result = TOOLS[name][1](mem, (action or {}).get("args"))
    except Exception as e:  # 도구 하나가 실패해도 대화는 계속한다
        get_log().error(mask(f"tool 실패: {name} {e!r}"))
        return f"{name} 실행 실패"
    get_log().info(mask(f"tool 실행: {name} → {result}"))
    return result


lock = threading.Lock()  # 모델 호출·기억·대화 기록을 입력 스레드와 알림 스레드가 함께 쓴다
state = {"last_user": datetime.now(), "idle_silent": False}  # idle_silent: idle 판단이 SILENT면 사용자가 말할 때까지 idle로 다시 부르지 않는다


def load_mem():
    """기억 파일을 읽는다. 깨진 파일은 지우지 않고 .broken_시각.json 으로 옮긴 뒤 빈 기억으로 시작한다."""
    try:
        mem = json.loads(MEM_FILE.read_text(encoding="utf-8")) if MEM_FILE.exists() else {}
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        broken = MEM_FILE.with_name(f"{MEM_FILE.stem}.broken_{datetime.now():%Y%m%d_%H%M%S}.json")
        MEM_FILE.replace(broken)
        get_log().error(f"기억 파일 손상, {broken.name}로 옮기고 새로 시작: {e.__class__.__name__}")
        mem = {}
    for k, v in {"next_id": 1, "memories": [], "muted_topics": [], "schedule": [], "proactive_log": [],
                 "next_rid": 1, "reminders": [], "settings": {"proactivity": "normal"}}.items():
        mem.setdefault(k, v)
    return mem


def save_mem(mem):
    """임시 파일에 다 쓴 뒤 바꿔치기한다. 쓰는 도중 꺼져도 기존 파일은 온전하다."""
    mem["proactive_log"] = mem["proactive_log"][-PROACTIVE_LOG_MAX:]
    tmp = MEM_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(mem, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, MEM_FILE)


def apply_updates(mem, updates):
    """기억 변경을 적용하고, 긴 숫자열 때문에 저장하지 않은 건수를 돌려준다."""
    blocked = 0
    for u in updates or []:
        op, mid, fact = u.get("op"), u.get("id"), (u.get("fact") or "").strip()
        if op in ("add", "update", "mute") and (not fact or sensitive(fact)):
            blocked += bool(fact)
            continue
        if op == "add":
            mem["memories"].append({"id": f"m{mem['next_id']}", "fact": fact, "saved": datetime.now().strftime("%Y-%m-%d")})
            mem["next_id"] += 1
        elif op == "update":
            for m in mem["memories"]:
                if m["id"] == mid:
                    m["fact"] = fact
        elif op == "delete":
            mem["memories"] = [m for m in mem["memories"] if m["id"] != mid]
        elif op == "mute" and fact not in mem["muted_topics"]:
            mem["muted_topics"].append(fact)
        elif op == "set" and mid == "proactivity" and fact in PROACTIVITY:
            mem["settings"]["proactivity"] = fact
    return blocked


def same_slot(at_str, at, repeat):
    """반복 알림이 같은 회차 자리인지: 매일은 시각, 매주는 요일+시각이 같으면 같다."""
    x = datetime.fromisoformat(at_str)
    return x.time() == at.time() and (repeat == "daily" or x.weekday() == at.weekday())


def add_reminders(mem, items):
    """모델이 낸 reminders를 예약한다. 시각이 틀렸거나 이미 지났거나 같은 예약이 있으면 건너뛴다."""
    now = datetime.now()
    for r in items or []:
        try:
            at = datetime.fromisoformat(str(r.get("at", ""))).replace(second=0, microsecond=0, tzinfo=None)
        except ValueError:
            continue
        text = str(r.get("text") or "").strip()[:200]
        if not text or sensitive(text) or at < now - timedelta(minutes=1) or len(mem["reminders"]) >= 50:
            continue
        repeat = r.get("repeat") if r.get("repeat") in REPEAT else None
        same = [x for x in mem["reminders"] if x["text"] == text and (x["at"] == at.isoformat(timespec="minutes")
                or (repeat and x.get("repeat") == repeat and same_slot(x["at"], at, repeat)))]
        if same:
            for x in same:  # 멈춘 반복 알림을 다시 부탁하면 다시 켠다
                if x.pop("paused", None):
                    x["misses"] = 0
            continue
        item = {"id": f"r{mem['next_rid']}", "at": at.isoformat(timespec="minutes"), "text": text}
        if repeat:
            item["repeat"] = repeat
        mem["reminders"].append(item)
        mem["next_rid"] += 1


def due_reminders(mem):
    """시각이 된 예약을 꺼내 알림 출력 형태로 돌려준다. 꺼낸 예약은 목록에서 지운다."""
    now = datetime.now()
    with lock:
        due = [r for r in mem["reminders"] if not r.get("paused") and datetime.fromisoformat(r["at"]) <= now]
        if not due:
            return []
        mem["reminders"] = [r for r in mem["reminders"] if r not in due]
        outs = []
        for r in due:
            text, reason = r["text"], f"{r['at'][11:]}에 예약된 알림"
            if r.get("repeat"):  # 반복 알림은 지금 이후 다음 회차로 다시 넣는다
                misses = count_miss(mem, r)
                at = datetime.fromisoformat(r["at"])
                while at <= now:
                    at += REPEAT[r["repeat"]]
                nxt = {**r, "at": at.isoformat(timespec="minutes"), "misses": misses, "last_fire": now.isoformat(timespec="minutes")}
                if misses > MISS_ASK:  # 물었는데도 답이 없으면 멈춘다(오래 안 쓰면 묻고, 답 없으면 정지)
                    nxt["paused"] = True
                    text = f"'{r['text']}' 반복 알림에 답이 없어 멈췄어요. 다시 받으려면 같은 알림을 다시 부탁해 주세요."
                    reason = f"반복 알림 {misses}회 연속 무응답, 일시정지"
                elif misses == MISS_ASK:
                    text += f" (최근 {MISS_ASK}번 답이 없었어요. 계속 받을까요? 이번에도 답이 없으면 멈출게요.)"
                    reason += f", {MISS_ASK}회 연속 무응답이라 계속 여부를 물음"
                mem["reminders"].append(nxt)
            mem["proactive_log"].append({"at": now.isoformat(timespec="minutes"), "topic": r["text"][:40],
                                         "decision": "REMINDER", "reaction": "무응답"})
            outs.append({"decision": "REMINDER", "message": text, "options": [], "reason": reason})
        save_mem(mem)
    return outs


def count_miss(mem, r):
    """지난 회차 알림에 답이 없었으면 연속 무응답 수를 1 늘리고, 답했으면 0으로 되돌린다. 기록이 없으면 그대로."""
    for p in reversed(mem["proactive_log"]):
        if p["at"] == r.get("last_fire") and p["decision"] == "REMINDER" and p["topic"] == r["text"][:40]:
            return r.get("misses", 0) + 1 if p["reaction"] == "무응답" else 0
    return r.get("misses", 0)


def upcoming(mem, now):
    """지난 지 1시간이 안 된 일정부터 시간순."""
    items = [(datetime.fromisoformat(s["at"]), s["title"]) for s in mem["schedule"]]
    return sorted((t, title) for t, title in items if t > now - timedelta(hours=1))


def sent_today(mem, now):
    # 사용자가 직접 예약한 알림은 하루 상한에 세지 않는다
    return sum(1 for p in mem["proactive_log"] if p["at"][:10] == now.strftime("%Y-%m-%d") and p["decision"] != "REMINDER")


def system_prompt(mem, trigger, now, event=None):
    activity = ([f"{t:%H:%M} {title}" for t, title in upcoming(mem, now)]
                + [f"예약 알림 {r['at'][5:].replace('T', ' ')}{' (' + r['repeat'] + ')' if r.get('repeat') else ''}{' (멈춤)' if r.get('paused') else ''} {r['text']}"
                   for r in mem["reminders"]]
                + ([f"이벤트: {event}"] if event else []))
    values = dict(
        user_name=os.environ.get("HANSIN_USER", "사용자"), profile="",
        memories=json.dumps(mem["memories"], ensure_ascii=False),
        activity=json.dumps(activity, ensure_ascii=False),
        proactive_log=json.dumps(mem["proactive_log"][-10:], ensure_ascii=False),
        muted_topics=json.dumps(mem["muted_topics"], ensure_ascii=False),
        now=f"{WEEKDAY[now.weekday()]} {now:%Y-%m-%d %H:%M}", timezone="Asia/Seoul", trigger=trigger,
        quiet_hours="23:00~07:00", cooldown="2시간", daily_cap=str(daily_cap(mem)), proactivity=mem["settings"]["proactivity"], standing_permissions=json.dumps(STANDING_PERMISSIONS, ensure_ascii=False),
        tools=json.dumps({k: v[0] for k, v in TOOLS.items()}, ensure_ascii=False),
        skills=json.dumps(list_skills(), ensure_ascii=False),
    )
    prompt = re.sub(r"\{\{(\w+)\}\}", lambda m: values.get(m.group(1), ""), PROMPT)
    return prompt + TEST_BLOCK if TEST_MODE and trigger == "idle" else prompt


def call(client, mem, trigger, messages, event=None):
    """모델을 한 번 부르고 (원문, 파싱된 JSON 또는 None)을 돌려준다."""
    r = client.messages.create(model=MODEL, max_tokens=4000, system=system_prompt(mem, trigger, datetime.now(), event),
                               output_config={"effort": "low"}, messages=messages)
    if r.stop_reason == "refusal":
        return None, None
    raw = "".join(b.text for b in r.content if b.type == "text")
    try:
        return raw, json.loads(raw)
    except json.JSONDecodeError:
        return raw, None  # 형식이 깨지면 기억·알림 기록을 바꾸지 않는다


def say(text):
    # 입력 대기 중에 알림이 끼어들 수 있어서 줄을 바꾸고 프롬프트를 다시 그린다
    print(f"\n{text}\n나: ", end="", flush=True) if sys.stdin.isatty() else print(text)


def in_quiet(now):
    start, end = QUIET
    return now.hour >= start or now.hour < end


def proactive_check(client, mem, force=False, event=None):
    """선제 알림을 판단한다. 모델을 부르지 않았으면 None, 불렀으면 모델 출력(SILENT 포함)을 돌려준다.
    event를 주면 trigger=event로 부른다 (예: 사용자가 앱을 열었다)."""
    now = datetime.now()
    soon = [(t, title) for t, title in upcoming(mem, now) if now <= t <= now + SOON]
    idle = TEST_MODE or (now - state["last_user"] >= timedelta(minutes=IDLE_MIN) and not state["idle_silent"])
    if sent_today(mem, now) >= daily_cap(mem) or not (event or soon or idle or force):
        return None
    if not (event or force or TEST_MODE) and in_quiet(now):
        return None  # 방해 금지 시간: 정기 확인은 모델을 부르지 않는다(예약 알림은 due_reminders가 따로 보낸다)
    trigger = "event" if event else "idle" if TEST_MODE else "schedule" if soon else "idle"
    with lock:
        raw, out = call(client, mem, trigger, [{"role": "user", "content": f"(trigger: {trigger})"}], event)
        log_decision(trigger, out)
        if not out:
            return None
        if trigger == "idle" and not (force or TEST_MODE) and out.get("decision") == "SILENT":
            state["idle_silent"] = True
        if out.get("decision") == "ACT":
            out["result"] = run_action(mem, out.get("action"))
        if out.get("decision") in ("NUDGE", "SUGGEST", "ACT"):
            apply_updates(mem, out.get("memory_updates"))
            add_reminders(mem, out.get("reminders"))
            mem["proactive_log"].append({"at": now.isoformat(timespec="minutes"), "topic": out.get("message", "")[:40],
                                         "decision": out["decision"], "reaction": "무응답"})
            save_mem(mem)
    return out


def announce(out):
    """보낼 선제 메시지 문장. 보낼 것이 없으면 None."""
    if not out or out.get("decision") not in ("NUDGE", "SUGGEST", "ACT", "REMINDER"):
        return None
    msg = out.get("message", "")
    if out["decision"] == "ACT":
        msg += f"  ({out.get('result') or '실행 결과 없음'})"
    return msg


def proactive_loop(client, mem, stop, sink):
    state["next_check"] = time.monotonic() + random.uniform(0.5, 2.5) * CHECK_SEC
    while not stop.wait(min(CHECK_SEC, 15)):  # 예약 알림은 15초 안에 울리게 더 자주 본다
        for out in due_reminders(mem):
            sink(out)
        if time.monotonic() < state.get("next_check", 0):
            continue
        # 비정기: 다음 판단까지 CHECK_SEC의 0.5~2.5배 사이에서 무작위로 기다린다 (테스트 60초면 30초~2분 30초)
        state["next_check"] = time.monotonic() + random.uniform(0.5, 2.5) * CHECK_SEC
        try:
            out = proactive_check(client, mem)
        except anthropic.APIError as e:
            get_log().error(mask(f"선제 판단 실패: {e.__class__.__name__}"))
            continue  # 알림 확인이 실패해도 대화는 계속한다. 다음 주기에 다시 확인한다.
        if out:
            sink(out)


def terminal_sink(out):
    msg = announce(out)
    if msg:
        if out.get("options"):
            msg += "  [" + " / ".join(out["options"]) + "]"
        say(f"한신(알림): {msg}")


def reply(client, mem, history, text):
    now = datetime.now()
    state["last_user"], state["idle_silent"] = now, False
    with lock:
        last = mem["proactive_log"][-1] if mem["proactive_log"] else None
        if last and last["reaction"] == "무응답" and now - datetime.fromisoformat(last["at"]) <= timedelta(minutes=30):
            last["reaction"] = f"응답: {text[:20]}"
        # 지난 턴 ACT 결과가 마지막 user 메시지로 남아 있으면 이번 입력과 합쳐 보낸다(user·assistant 번갈아 유지)
        prev = history.pop() if history and history[-1]["role"] == "user" else None
        history.append({"role": "user", "content": (prev["content"] + "\n" if prev else "") + text})

        def undo():
            history.pop()
            if prev:
                history.append(prev)
        try:
            raw, out = call(client, mem, "user_message", history)
        except anthropic.APIError as e:
            undo()
            get_log().error(mask(f"대화 호출 실패: {e.__class__.__name__}"))
            raise
        if raw is None:
            undo()
            return "(모델이 이 요청에 답하지 않았어요.)", None
        history.append({"role": "assistant", "content": raw})
        log_decision("user_message", out)
        if out and out.get("decision") == "ACT" and (out.get("action") or {}).get("tool") == "load_skill":
            skill = str((out["action"].get("args") or {}).get("skill_name"))
            history.append({"role": "user", "content": f'<skill_instructions name="{skill}">\n{run_action(mem, out["action"])}\n</skill_instructions>'})
            # 실패하면 위 user 메시지가 끝에 남고, 다음 입력과 합쳐진다(prev 처리)
            raw, out = call(client, mem, "user_message", history)
            if raw is None:
                save_history(history)
                return "(모델이 이 요청에 답하지 않았어요.)", None
            history.append({"role": "assistant", "content": raw})
            log_decision("user_message", out)
            if out:
                out["skill"] = skill
        if out is None:
            save_history(history)
            return raw.strip(), None
        blocked = apply_updates(mem, out.get("memory_updates"))
        add_reminders(mem, out.get("reminders"))
        msg = out.get("message", "")
        if blocked:
            msg += f"  (카드·인증번호 같은 민감한 번호가 들어 있어 기억 {blocked}건은 저장하지 않았어요)"
        if out.get("decision") == "ACT":
            out["result"] = run_action(mem, out.get("action"))
            msg += f"  ({out['result']})"
            # 프롬프트 규칙: ACT 결과는 다음 턴에 들어온다. 다음 입력과 합쳐 모델에 전달된다.
            history.append({"role": "user", "content": tool_result((out.get("action") or {}).get("tool"), out["result"])})
        save_history(history)
        save_mem(mem)
        return msg, out


def add_schedule(mem, hhmm, title):
    """오늘 HH:MM 일정을 추가한다. 형식이 틀리면 None."""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", hhmm.strip())
    title = title.strip()
    if not m or int(m[1]) > 23 or int(m[2]) > 59 or not title:
        return None
    at = datetime.now().replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
    with lock:
        mem["schedule"].append({"at": at.isoformat(timespec="minutes"), "title": title[:100]})
        save_mem(mem)
    return at


def schedule_cmd(mem, arg):
    if not arg:
        items = upcoming(mem, datetime.now())
        return "\n".join(f"  {t:%m-%d %H:%M} {title}" for t, title in items) or "  (일정 없음)"
    hhmm, _, title = arg.partition(" ")
    at = add_schedule(mem, hhmm, title)
    return f"  추가: {at:%H:%M} {title.strip()}" if at else "형식: /일정 HH:MM 제목"


def ensure_key():
    """환경변수 → .env 순으로 키를 찾고, 없으면 입력받아 확인한 뒤 .env 에 저장할지 묻는다."""
    load_dotenv(ENV_FILE)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        key = getpass.getpass("ANTHROPIC_API_KEY (입력은 화면에 안 보여요): ").strip()
        try:
            anthropic.Anthropic(api_key=key).models.retrieve(MODEL)  # 저장 전에 키가 맞는지 확인
        except anthropic.AuthenticationError:
            sys.exit("API 키가 맞지 않아요.")
        os.environ["ANTHROPIC_API_KEY"] = key
        if input(f"키를 {ENV_FILE} 에 저장할까요? 다음부터 묻지 않아요. (Y/n): ").strip().lower() != "n":
            set_key(ENV_FILE, "ANTHROPIC_API_KEY", key)
            print("  저장했어요. 이 파일은 공유하거나 커밋하지 마세요.")


def main():
    ensure_key()
    client, mem, history, stop = anthropic.Anthropic(), load_mem(), load_history(), threading.Event()
    threading.Thread(target=proactive_loop, args=(client, mem, stop, terminal_sink), daemon=True).start()
    print("(/일정 HH:MM 제목, /mem, /tick, 빈 줄로 종료)")
    try:
        terminal_sink(proactive_check(client, mem, event="사용자가 방금 한신을 켰다"))  # 켜자마자 먼저 말을 걸지 판단
    except anthropic.APIError:
        pass
    lines = sys.stdin if not sys.stdin.isatty() else iter(lambda: input("나: "), None)
    try:
        for line in lines:
            text = line.strip().lstrip("﻿")  # PowerShell 파이프가 붙이는 BOM 제거
            if not sys.stdin.isatty():
                print(f"나: {text}")
            if not text or text == "/exit":
                break
            if text == "/mem":
                print(json.dumps(mem, ensure_ascii=False, indent=2))
            elif text.startswith("/일정"):
                print(schedule_cmd(mem, text[3:].strip()))
            elif text == "/tick":
                for out in due_reminders(mem) + [proactive_check(client, mem, force=True)]:
                    terminal_sink(out)
            else:
                try:
                    print(f"한신: {reply(client, mem, history, text)[0]}")
                except anthropic.AuthenticationError:
                    sys.exit("API 키가 맞지 않아요.")
                except anthropic.APIError as e:
                    print(f"(오류: {e.__class__.__name__}) 다시 말해 주세요.")
    except (EOFError, KeyboardInterrupt):
        pass
    finally:
        stop.set()


if __name__ == "__main__":
    main()
