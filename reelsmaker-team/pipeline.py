#!/usr/bin/env python3
"""Reelsmaker team pipeline.

Marketer -> Reelsmaker -> Strategist (QA) -> Editor (storyboard).

Without ANTHROPIC_API_KEY the pipeline runs in dry-run mode: every stage
returns a stub, so the flow and file outputs can be checked end to end.
With the key set, each stage calls the model with the matching agent prompt.

Usage:
  python3 pipeline.py                 # dry run, 5 topics
  ANTHROPIC_API_KEY=... python3 pipeline.py --live --brief "..." --trends trends.txt
"""
import argparse
import json
import os
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent
OUT = ROOT / "out"
MODEL = os.environ.get("REELS_MODEL", "claude-sonnet-5-5")
MAX_REVISIONS = 2


def load_agent(name: str) -> str:
    return (ROOT / "agents" / f"{name}.md").read_text(encoding="utf-8")


def load_json(path):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


def extract_json(text: str):
    """Pull the first JSON object or array out of a model reply."""
    m = re.search(r"(\[.*\]|\{.*\})", text, re.S)
    if not m:
        raise ValueError(f"no JSON in reply: {text[:200]!r}")
    return json.loads(m.group(1))


def ask(agent: str, user: str, live: bool, stub):
    """One model call with the agent prompt as system. Dry run returns stub."""
    if not live:
        return stub
    import anthropic  # imported lazily so dry run needs no SDK

    client = anthropic.Anthropic()
    reply = client.messages.create(
        model=MODEL,
        max_tokens=2500,
        system=load_agent(agent),
        messages=[{"role": "user", "content": user}],
    )
    return extract_json(reply.content[0].text)


def shingles(text: str, n: int = 3) -> set:
    words = re.findall(r"\w+", text.lower())
    return {" ".join(words[i : i + n]) for i in range(max(0, len(words) - n + 1))}


def similarity(a: str, b: str) -> float:
    """Jaccard overlap of word trigrams. Cheap, deterministic copy check."""
    sa, sb = shingles(a), shingles(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def script_text(script: dict) -> str:
    parts = [script.get("hook", "")]
    parts += [b.get("voice", "") + " " + b.get("text", "") for b in script.get("beats", [])]
    parts.append(script.get("cta", ""))
    return " ".join(parts)


def stub_topics(n: int):
    return [
        {"id": f"t{i+1}", "idea": f"Тестовая мысль {i+1}", "type": "базовый" if i % 2 == 0 else "на грани",
         "goal": "доверие", "copy_risk": "low", "needs_check": False}
        for i in range(n)
    ]


def stub_script(topic: dict, rev: int = 0):
    return {
        "id": topic["id"],
        "hook": f"Заглушка хука для {topic['id']} (rev {rev})",
        "beats": [
            {"t": "0:00–0:03", "visual": "крупный план", "text": "текст 1", "voice": "фраза 1"},
            {"t": "0:03–0:10", "visual": "общий план", "text": "текст 2", "voice": "фраза 2"},
        ],
        "cta": "напиши «ТЕСТ»",
        "claims_used": [],
    }


def stub_review():
    return {"ok": True, "reason": "none", "issues": [], "fix": ""}


def stub_storyboard(script: dict):
    return {
        "id": script["id"],
        "total_seconds": 10,
        "shots": [
            {"n": 1, "t_start": 0, "t_end": 3, "source": "text_card", "visual": "фон", "overlay": "текст 1", "asset_needed": None},
            {"n": 2, "t_start": 3, "t_end": 10, "source": "real_footage", "visual": "общий план", "overlay": "текст 2", "asset_needed": "съёмка"},
        ],
        "voiceover_text": "фраза 1 фраза 2",
    }


def run(live: bool, n_topics: int, brief: str, trends: str, history: list, brand_path: str):
    brand = load_json(brand_path)
    OUT.mkdir(exist_ok=True)
    run_dir = OUT / "run"
    run_dir.mkdir(exist_ok=True)

    # 1. Marketer
    topics = ask(
        "marketer",
        f"Бриф бренда:\n{json.dumps(brand, ensure_ascii=False)}\n\nДополнительный бриф:\n{brief}\n\n"
        f"Тренды конкурентов:\n{trends}\n\nНужно {n_topics} тем. Верни JSON-массив.",
        live,
        stub_topics(n_topics),
    )
    (run_dir / "01_topics.json").write_text(json.dumps(topics, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[marketer] тем: {len(topics)}")

    results = []
    for topic in topics:
        # 2. Reelsmaker, with QA loop
        script = ask(
            "reelsmaker",
            f"Тема:\n{json.dumps(topic, ensure_ascii=False)}\n\nБриф:\n{json.dumps(brand, ensure_ascii=False)}\n\n"
            f"Чужие и прошлые тексты (не повторять):\n" + "\n---\n".join(history[-30:]) +
            "\n\nНапиши сценарий. Верни JSON-объект.",
            live,
            stub_script(topic),
        )

        review = None
        for rev in range(MAX_REVISIONS + 1):
            # 3. Strategist: uniqueness first (deterministic), then model review
            # In dry run the stub texts are near-identical by design, so the copy check is skipped there;
            # it is covered by `--selftest`.
            sim = max((similarity(script_text(script), h) for h in history), default=0.0) if live else 0.0
            if live and sim >= brand["uniqueness_threshold"]:
                review = {"ok": False, "reason": "copy", "issues": [f"совпадение {sim:.2f} с прошлым текстом"],
                          "fix": "Переписать хук и биты своими словами, сохранив мысль."}
            else:
                review = ask(
                    "strategist",
                    f"Сценарий:\n{json.dumps(script, ensure_ascii=False)}\n\nБриф:\n{json.dumps(brand, ensure_ascii=False)}\n\n"
                    f"Прошлые тексты:\n" + "\n---\n".join(history[-30:]) + "\n\nВерни JSON.",
                    live,
                    stub_review(),
                )
            if review.get("ok"):
                break
            if rev == MAX_REVISIONS:
                break
            # revise with the strategist's fix
            script = ask(
                "reelsmaker",
                f"Перепиши сценарий по замечанию.\nСценарий:\n{json.dumps(script, ensure_ascii=False)}\n"
                f"Замечание:\n{json.dumps(review, ensure_ascii=False)}\nВерни JSON-объект.",
                live,
                stub_script(topic, rev + 1),
            )

        status = "approved" if review.get("ok") else "needs_human"
        if review.get("ok"):
            history.append(script_text(script))

        # 4. Editor
        board = ask(
            "editor",
            f"Сценарий:\n{json.dumps(script, ensure_ascii=False)}\n\nБриф:\n{json.dumps(brand, ensure_ascii=False)}\n\n"
            "Сделай раскадровку, верни JSON-объект.",
            live,
            stub_storyboard(script),
        )

        item = {"topic": topic, "script": script, "review": review, "status": status, "storyboard": board}
        results.append(item)
        (run_dir / f"{topic['id']}.json").write_text(json.dumps(item, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[{topic['id']}] {status}  reason={review.get('reason')}")

    (OUT / "history.json").write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
    approved = sum(1 for r in results if r["status"] == "approved")
    print(f"готово: {approved}/{len(results)} одобрено, остальное нужно проверить человеку")
    print(f"файлы: {run_dir}")
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="call the model (needs ANTHROPIC_API_KEY)")
    ap.add_argument("--brand", default=str(ROOT / "brands" / "bazar.json"), help="brand brief JSON")
    ap.add_argument("--topics", type=int, default=5)
    ap.add_argument("--brief", default="Неделя SREDA: лиды и первые продажи.")
    ap.add_argument("--trends", default="(тренды не переданы)")
    ap.add_argument("--trends-file", default=None)
    ap.add_argument("--selftest", action="store_true", help="check the copy detector and exit")
    args = ap.parse_args()

    if args.selftest:
        same = "Ты не устал. Ты просто живёшь не там. Напиши ТЕСТ."
        other = "Бакуриани зимой: снег, тишина и работа из дома без пробок."
        s_same, s_other = similarity(same, same), similarity(same, other)
        print(f"same={s_same:.2f} other={s_other:.2f}")
        assert s_same == 1.0 and s_other < 0.25, "copy detector misbehaves"
        print("selftest ok")
        return

    live = args.live
    if live and not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("--live requires ANTHROPIC_API_KEY")
    trends = pathlib.Path(args.trends_file).read_text(encoding="utf-8") if args.trends_file else args.trends

    history_path = OUT / "history.json"
    history = json.loads(history_path.read_text(encoding="utf-8")) if history_path.exists() else []
    mode = "LIVE" if live else "DRY-RUN (заглушки, модель не вызывается)"
    print(f"режим: {mode}, модель: {MODEL}")
    run(live, args.topics, args.brief, trends, history, args.brand)


if __name__ == "__main__":
    main()
