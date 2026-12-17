"""Run with python -m benchmarks.text_to_sql from the repository root."""

import argparse
import csv
import hashlib
import json
import math
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from functools import partial
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError

from flask import Flask, g

import config
from blueprints import agent


BANK = Path(__file__).with_name("text_to_sql_48.json")
RESULTS = BANK.parent.parent / "benchmark_results"
STAGES = "ABCD"
PAIRS = ("AB", "BC", "CD", "AD")


def snapshot(source, db):
    """Avoid create_app(), which seeds users in the original database."""
    uri = Path(source).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as original:
        original.backup(db)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only = ON")
    # Interrupt runaway model queries, including unbounded recursive CTEs.
    db.set_progress_handler(lambda: 1, 5_000_000)


def score_sql(db, sql, expected, limit):
    """Only a single finite numeric cell can answer these 48 questions."""
    result = {"sql": sql, "value": None, "correct": False, "executed": False}
    try:
        query = agent._ensure_limit(agent._validate_readonly_sql(sql), limit)
    except ValueError as exc:
        return dict(result, status="rejected", error=str(exc))

    result["sql"] = query
    try:
        with closing(db.execute(query)) as cursor:
            rows = cursor.fetchmany(2)
    except sqlite3.Error as exc:
        return dict(result, status="sql_error", error=str(exc))

    result["executed"] = True
    if len(rows) != 1 or len(rows[0]) != 1:
        return dict(result, status="wrong_shape")
    value = rows[0][0]
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return dict(result, status="non_numeric")
    correct = math.isclose(value, expected, rel_tol=0, abs_tol=1e-6)
    return dict(result, value=value, correct=correct, status="correct" if correct else "wrong_value")


def load_questions(db, limit):
    """Check the workbook's reference values before spending any API credits."""
    bank = json.loads(BANK.read_text(encoding="utf-8"))
    if len(bank) != 16 or any(len(item["questions"]) != 3 for item in bank):
        raise ValueError("题库应包含 16 个意图，每个意图 3 个问法。")
    questions = []
    for item in bank:
        reference = score_sql(db, item["sql"], item["expected"], limit)
        if not reference["correct"]:
            raise ValueError(
                f"第 {item['id']} 组参考答案不符，预期 {item['expected']}，"
                f"查询得到 {reference['value']} ({reference['status']})。"
                "请用 --database 指定与评测表一致的示例库。"
            )
        for suffix, question in zip("abc", item["questions"]):
            questions.append({
                "id": item["id"] + suffix, "domain": item["domain"],
                "question": question, "expected": item["expected"],
            })
    return questions


def build_contexts(db):
    # A and B reproduce the pre-BI schema layouts. C is the live Agent prompt context.
    tables = db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )
    lines = []
    for (name,) in tables:
        columns = db.execute("SELECT name, type FROM pragma_table_info(?) ORDER BY cid", (name,))
        fields = ", ".join(f"{col} {kind or 'TEXT'}" for col, kind in columns)
        lines.append(f"{name}: {fields}")
    bare = "\n".join(lines)
    enums = agent._get_enum_values_by_column(db)
    rules = "\n\n".join([
        bare, agent._get_business_semantic_context(), agent._format_enum_value_context(enums),
    ])
    return {"A": bare, "B": rules, "C": agent._get_database_schema()}, enums


def baseline_payload(question, schema, model):
    """Freeze the ac3f588 prompts so A gets no business hints, even on JSON repair."""
    contract = (
        "Return exactly one JSON object with keys sql and rationale. "
        "The sql must be a single read-only SQLite SELECT or WITH query. "
        "Do not use PRAGMA or any mutation statement.\n\n"
        f"Database schema:\n{schema}\n\nQuestion: {question}"
    )
    raw = agent._call_openrouter(
        "You are a database analyst for an elder care foundation MIS.\n" + contract,
        max_tokens=700, temperature=0.1, model=model,
    )
    try:
        return agent._extract_json_object(raw)
    except ValueError:
        repair = (
            "The previous model output did not follow the required SQL JSON format.\n"
            "Do not include markdown, prose, or any text outside the JSON object. "
            f"{contract}\n\nPrevious model output:\n{raw}"
        )
        return agent._extract_json_object(
            agent._call_openrouter(repair, max_tokens=700, temperature=0, model=model)
        )


def evaluate_candidate(db, generate, expected, limit):
    failure = {"sql": None, "value": None, "correct": False, "executed": False}
    try:
        payload = generate()
        if not isinstance(payload, dict) or not isinstance(payload.get("sql"), str):
            raise ValueError("Missing SQL")
    except HTTPError as exc:
        if exc.code in (400, 401, 402, 403, 404, 429):
            raise RuntimeError(f"OpenRouter HTTP {exc.code}，已暂停评测。") from exc
        return None, dict(failure, status="api_error", error=f"HTTP {exc.code}")
    except (OSError, HTTPException) as exc:
        return None, dict(failure, status="api_error", error=type(exc).__name__)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        return None, dict(failure, status="format_error", error=type(exc).__name__)
    return payload, score_sql(db, payload["sql"], expected, limit)


def evaluate_question(db, case, contexts, enums, model, limit):
    question, expected = case["question"], case["expected"]
    row = dict(case, repair_issues=[])

    def draft(stage, generate):
        request = partial(generate, question, contexts[stage], model=model)
        return evaluate_candidate(db, request, expected, limit)

    _, row["A"] = draft("A", baseline_payload)
    _, row["B"] = draft("B", agent._generate_sql_payload)
    c_payload, row["C"] = draft("C", agent._generate_sql_payload)

    # Only C's original payload and the observed enums determine whether D runs.
    # No execution feedback, expected value or reference SQL enters either prompt.
    if c_payload is not None:
        row["repair_issues"] = agent._find_unknown_enum_filters(c_payload["sql"], enums)
    if row["repair_issues"]:
        repair = partial(
            agent._repair_sql_semantics_if_needed, question, contexts["C"], c_payload, model=model
        )
        _, row["D"] = evaluate_candidate(db, repair, expected, limit)
    else:
        row["D"] = row["C"].copy()
    return row


def percent(numerator, denominator):
    return round(100 * numerator / denominator, 2) if denominator else None


def summarize(rows):
    total = len(rows)
    stages, changes = {}, {}
    for stage in STAGES:
        groups = defaultdict(list)
        for row in rows:
            groups[row["round"], row["id"][:-1]].append(row[stage]["correct"])
        complete = [scores for scores in groups.values() if len(scores) == 3]
        robust = sum(all(scores) for scores in complete)
        correct = sum(row[stage]["correct"] for row in rows)
        executed = sum(row[stage]["executed"] for row in rows)
        stages[stage] = {
            "questions": total, "correct": correct, "accuracy_pct": percent(correct, total),
            "executed": executed, "execution_pct": percent(executed, total),
            "intents": len(complete), "all_three_correct": robust,
            "robustness_pct": percent(robust, len(complete)),
            "statuses": dict(Counter(row[stage]["status"] for row in rows)),
        }
    for before, after in PAIRS:
        fixed = sum(not r[before]["correct"] and r[after]["correct"] for r in rows)
        lost = sum(r[before]["correct"] and not r[after]["correct"] for r in rows)
        changes[f"{before}->{after}"] = {
            "paired": total, "fixed": fixed, "regressed": lost,
            "delta_pp": percent(fixed - lost, total),
        }
    triggered = [r for r in rows if r["repair_issues"]]
    originally_wrong = sum(not r["C"]["correct"] for r in triggered)
    repaired = changes["C->D"]["fixed"]
    return {
        "stages": stages, "changes": changes,
        "repair": {
            "triggered": len(triggered), "originally_wrong": originally_wrong,
            "fixed": repaired, "regressed": changes["C->D"]["regressed"],
            "success_pct": percent(repaired, originally_wrong),
        },
    }


def save_json(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def write_report(folder, rows):
    report = summarize(rows)
    rounds = sorted({row["round"] for row in rows})
    if len(rounds) > 1:
        report["rounds"] = {
            str(n): summarize([r for r in rows if r["round"] == n]) for n in rounds
        }
    save_json(folder / "summary.json", report)
    with (folder / "scores.csv").open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow(["轮次", "题号", "领域", "问题", "参考值", *STAGES, "已触发修复"])
        for row in rows:
            values = [row[s]["value"] if row[s]["value"] is not None else "失败" for s in STAGES]
            writer.writerow([
                row["round"], row["id"], row["domain"], row["question"], row["expected"],
                *values, "是" if row["repair_issues"] else "否",
            ])

    for stage, m in report["stages"].items():
        print(
            f"{stage}  答对 {m['correct']}/{m['questions']}  正确率 {m['accuracy_pct']}%  "
            f"执行成功率 {m['execution_pct']}%  三问全对率 {m['robustness_pct']}%  "
            f"接口异常 {m['statuses'].get('api_error', 0)} 题"
        )
    for pair, m in report["changes"].items():
        print(f"{pair}  {m['delta_pp']:+.2f} 个百分点  错变对 {m['fixed']}  对变错 {m['regressed']}")
    repair = report["repair"]
    rate = "无适用样本" if repair["success_pct"] is None else f"{repair['success_pct']}%"
    print(f"触发语义修复 {repair['triggered']} 次，修复成功率 {rate}")


def run(args):
    if not config.OPENROUTER_API_KEY:
        raise ValueError("请先设置 OPENROUTER_API_KEY。")
    if args.repeats < 1 or config.AGENT_ROW_LIMIT < 1:
        raise ValueError("--repeats 和 AGENT_ROW_LIMIT 必须为正整数。")

    app = Flask(__name__)
    app.config.from_object(config)
    with app.app_context(), closing(sqlite3.connect(":memory:")) as db:
        snapshot(args.database, db)
        g.db = db  # Let the live Agent helpers read exactly the snapshot used for scoring.
        model = agent._select_agent_model({"model": args.model})
        limit = app.config["AGENT_ROW_LIMIT"]
        questions = load_questions(db, limit)
        contexts, enums = build_contexts(db)
        settings = {
            "model": model, "repeats": args.repeats, "row_limit": limit,
            "database_sha256": hashlib.sha256("\n".join(db.iterdump()).encode()).hexdigest(),
            "bank_sha256": hashlib.sha256(BANK.read_bytes()).hexdigest(),
            "code_sha256": hashlib.sha256(
                Path(__file__).read_bytes() + Path(agent.__file__).read_bytes()
                + contexts["C"].encode()
            ).hexdigest(),
        }
        folder = args.resume or RESULTS / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        checkpoint = folder / "details.json"
        if args.resume:
            saved = json.loads(checkpoint.read_text(encoding="utf-8"))
            if saved["settings"] != settings:
                raise ValueError("模型、轮数、行数限制、数据或代码已变化，请重新开始评测。")
            rows = saved["rows"]
        else:
            folder.mkdir(parents=True, exist_ok=False)
            rows = []
            save_json(checkpoint, {"settings": settings, "rows": rows})

        total = len(questions) * args.repeats
        print(f"模型 {model}，共 {total} 题次。输出目录 {folder}", flush=True)
        for index in range(len(rows), total):
            turn, position = divmod(index, len(questions))
            case = questions[position]
            print(f"[{index + 1}/{total}] 第 {turn + 1} 轮 {case['id']}", flush=True)
            row = evaluate_question(db, case, contexts, enums, model, limit)
            rows.append(dict(row, round=turn + 1))
            save_json(checkpoint, {"settings": settings, "rows": rows})
        write_report(folder, rows)


def main():
    parser = argparse.ArgumentParser(description="Evergreen Text-to-SQL 四组消融评测")
    parser.add_argument("--database", type=Path, default=config.DATABASE, help="只读示例库路径")
    parser.add_argument("--model", choices=config.OPENROUTER_MODEL_OPTIONS, help="默认使用 AI Agent 的模型")
    parser.add_argument("--repeats", type=int, default=1, help="重复轮数，默认 1")
    parser.add_argument("--resume", type=Path, help="从上次输出目录继续，其他参数须与上次相同")
    try:
        run(parser.parse_args())
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"{exc}\n")
    except KeyboardInterrupt:
        parser.exit(130, "评测已中断，可用 --resume 和此前输出目录继续。\n")


if __name__ == "__main__":
    main()
