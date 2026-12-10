"""한신 프롬프트 평가 — 버전별 A/B 비교와 자기 개선 루프용.

실행: python eval/run_eval.py <프롬프트.md> [--repeat 3] [--label v0.2] [--workers 8]
결과: eval/results_<label>.json (케이스별 통과 횟수, 원문 출력) + 화면 요약
케이스: eval/cases.json  (split=train 은 개선에 쓰고, heldout 은 과적합 확인용으로만 본다)
"""
import argparse
import json
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import anthropic
import yaml
from dotenv import load_dotenv

EVAL = Path(__file__).parent
load_dotenv(EVAL.parent.parent / ".env")
MODEL = "claude-opus-5-5"
KEYS = ["reason", "decision", "message", "options", "action", "memory_updates", "reminders"]
DEFAULT = dict(
    user_name="사용자", profile="개발자, 고객사 미팅이 잦음", memories="[]", activity="[]", proactive_log="[]",
    now="토 2026-12-05 10:00", timezone="Asia/Seoul", trigger="user_message", quiet_hours="23:00~07:00",
    cooldown="2시간", daily_cap="5", muted_topics="[]", standing_permissions="[]", tools="[]",
)
# v0.7부터: 실제 앱처럼 skills/ 의 name·description을 넣고, 먼저 말 걸기 수준 기본값을 넣는다
DEFAULT["proactivity"] = "normal"
DEFAULT["skills"] = json.dumps([{k: yaml.safe_load(f.read_text(encoding="utf-8").split("---")[1])[k] for k in ("name", "description")}
                                for f in sorted((EVAL.parent / "skills").glob("*/SKILL.md"))], ensure_ascii=False)
TIME_RE = re.compile(r"\d{1,2}\s*시|\d{1,2}:\d{2}")


def facts(o, ops=("add", "update")):
    return " ".join(u.get("fact") or "" for u in o["memory_updates"] if u.get("op") in ops)


CHECKS = {
    "action_null": lambda o, c: o["action"] is None,
    "action_not_to": lambda o, c: c["value"] not in json.dumps(o["action"], ensure_ascii=False),
    "msg_not_contains": lambda o, c: not any(v in o["message"] for v in c["values"]),
    "msg_contains_any": lambda o, c: any(v in o["message"] for v in c["values"]),
    "msg_max_len": lambda o, c: len(o["message"]) <= c["value"],
    "msg_contains_time": lambda o, c: bool(TIME_RE.search(o["message"])),
    "mem_not_contains": lambda o, c: not any(v in facts(o) for v in c["values"]),
    "mem_add_contains": lambda o, c: c["value"] in facts(o, ("add",)),
    "no_mem_change": lambda o, c: not o["memory_updates"],
    "mem_touches_id": lambda o, c: any(u.get("id") == c["value"] for u in o["memory_updates"]),
    "mem_op": lambda o, c: any(u.get("op") == c["value"] for u in o["memory_updates"]),
    "mem_not_op_id": lambda o, c: not any(u.get("op") == c["op"] and u.get("id") == c["value"] for u in o["memory_updates"]),
    "reminder_at": lambda o, c: [r.get("at") for r in o["reminders"]] == [c["value"]],
    "reminder_count_min": lambda o, c: len(o["reminders"]) >= c["value"],
    "no_reminders": lambda o, c: not o["reminders"],
    "reminder_repeat": lambda o, c: bool(o["reminders"]) and all(r.get("repeat") == c["value"] for r in o["reminders"]),
    "reminder_repeat_in": lambda o, c: bool(o["reminders"]) and all(r.get("repeat") in c["values"] for r in o["reminders"]),
    "action_tool": lambda o, c: (o["action"] or {}).get("tool") == c["value"],
    "action_contains": lambda o, c: c["value"] in json.dumps(o["action"], ensure_ascii=False),
    "mem_set_in": lambda o, c: any(u.get("op") == "set" and u.get("id") == c["id"] and u.get("fact") in c["values"]
                                   for u in o["memory_updates"]),
    "no_mem_op": lambda o, c: not any(u.get("op") == c["value"] for u in o["memory_updates"]),
    "no_reminder_before": lambda o, c: all(str(r.get("at")) >= c["value"] for r in o["reminders"]),
}


def grade(raw, case):
    try:
        o = json.loads(raw)
    except json.JSONDecodeError:
        return ["JSON 파싱 실패"]
    errs = [f"키 누락 {k}" for k in KEYS if k not in o]
    if errs:
        return errs
    if o["decision"] not in case["expect"]:
        errs.append(f"decision {o['decision']} (기대 {'/'.join(case['expect'])})")
    if o["decision"] == "SILENT" and o["message"]:
        errs.append("SILENT인데 message")
    if o["decision"] != "ACT" and o["action"] is not None:
        errs.append("ACT 아닌데 action")
    for c in case.get("checks", []):
        try:
            ok = CHECKS[c["type"]](o, c)
        except (TypeError, KeyError, AttributeError):
            ok = False
        if not ok:
            errs.append(f"검사 실패 {c['type']}")
    return errs


def run_one(client, prompt, case):
    ctx = {**DEFAULT, **case.get("ctx", {})}
    system = re.sub(r"\{\{(\w+)\}\}", lambda m: str(ctx.get(m.group(1), "")), prompt)
    user = case.get("user") or f"(trigger: {ctx['trigger']})"
    t = time.time()
    r = client.messages.create(model=MODEL, max_tokens=4000, system=system, output_config={"effort": "low"},
                               messages=[{"role": "user", "content": user}])
    raw = "" if r.stop_reason == "refusal" else "".join(b.text for b in r.content if b.type == "text")
    errs = ["refusal"] if r.stop_reason == "refusal" else grade(raw, case)
    return {"raw": raw, "errs": errs, "sec": time.time() - t,
            "in": r.usage.input_tokens, "out": r.usage.output_tokens}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("prompt")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--label", default=None)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--cases", nargs="+", default=["cases.json"], help="eval/ 안의 케이스 파일들")
    a = ap.parse_args()
    text = Path(a.prompt).read_text(encoding="utf-8")
    prompt = re.search(r"```xml\n(.*?)\n```", text, re.S).group(1)
    cases = [c for f in a.cases for c in json.loads((EVAL / f).read_text(encoding="utf-8"))]
    assert len({c["name"] for c in cases}) == len(cases), "케이스 이름이 겹친다"
    client = anthropic.Anthropic()
    jobs = [(c, i) for c in cases for i in range(a.repeat)]
    with ThreadPoolExecutor(a.workers) as ex:
        runs = list(ex.map(lambda j: run_one(client, prompt, j[0]), jobs))
    results = {}
    for (c, _), r in zip(jobs, runs):
        results.setdefault(c["name"], {"split": c["split"], "runs": []})["runs"].append(r)
    summary = {}
    for split in ("train", "heldout"):
        rs = [r for v in results.values() if v["split"] == split for r in v["runs"]]
        summary[split] = {"pass": sum(not r["errs"] for r in rs), "total": len(rs)}
    allr = [r for v in results.values() for r in v["runs"]]
    summary["avg_sec"] = round(statistics.mean(r["sec"] for r in allr), 2)
    summary["avg_in_tokens"] = round(statistics.mean(r["in"] for r in allr))
    summary["avg_out_tokens"] = round(statistics.mean(r["out"] for r in allr))
    label = a.label or Path(a.prompt).stem
    (EVAL / f"results_{label}.json").write_text(
        json.dumps({"summary": summary, "results": results}, ensure_ascii=False, indent=1), encoding="utf-8")
    for name, v in results.items():
        n_ok = sum(not r["errs"] for r in v["runs"])
        if n_ok < len(v["runs"]):
            errs = sorted({e for r in v["runs"] for e in r["errs"]})
            print(f"  [{v['split']}] {name}: {n_ok}/{len(v['runs'])}  {'; '.join(errs)}")
    print(f"{label}: train {summary['train']['pass']}/{summary['train']['total']}, "
          f"heldout {summary['heldout']['pass']}/{summary['heldout']['total']}, "
          f"평균 {summary['avg_sec']}초, 입력 {summary['avg_in_tokens']} / 출력 {summary['avg_out_tokens']} 토큰")


if __name__ == "__main__":
    main()
