#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
run_case.py — 阅读15（文献知识图谱）平台入口

  python scripts/run_case.py                        # 自动探测输入，写到 /app/output
  python scripts/run_case.py --input DIR --out DIR
  python scripts/run_case.py --merge-with old/graph.json   # 增量更新演示

链路：

    材料包（corpus-manifest + primary/secondary 正文 JSON）
      → 每篇独立的身份（DOI / 标题 / 作者 / 许可），根级身份只留给第一篇
      → 段落（JATS paragraph_id，无页码）→ 句子流
      → 断言抽取（主体 / 受控谓词 / 宾语 / 极性 / 限定条件）
      → 实体归一（概念跨篇共享、实例篇内唯一）+ 跨篇对齐账
      → 建图（边永远篇内，证据 = source_id + paragraph_id + 短引）
      → 查询（指标 / 方法 / 条件 / 跨篇 / 存疑）
      → 导出 graph.json / graph.dot / queries.json / graph_report.md / result.json

每一步中间结果都落盘，任何一步失败都能从半成品继续。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import claims as C  # noqa: E402
import entities as E  # noqa: E402
import graph as G  # noqa: E402
import material as M  # noqa: E402

OUTPUT_PRIMARY = Path("/app/output")
OUTPUT_FALLBACK = ("/app/outputs", "/workspace/outputs")
INPUT_ROOTS = ("/input", "/app/input", "/app/work", "/app/data", "/workspace/input",
               "/workspace", "/mnt/data", "/data", "/app", ".")
SKIP = {"task.md", "challenge.json", "config.json", "input.json", "result.json",
        "resources.yaml", "graph.json", "queries.json", "alignment.json",
        "merge_report.json"}


def _writable(p: Path) -> bool:
    if not p.parent.is_dir():
        return False
    try:
        p.mkdir(parents=True, exist_ok=True)
        probe = p / ".probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def pick_output(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    if _writable(OUTPUT_PRIMARY):
        return OUTPUT_PRIMARY
    for cand in OUTPUT_FALLBACK:
        if _writable(Path(cand)):
            return Path(cand)
    return Path("outputs")


def _looks_like_case(d: Path) -> bool:
    if not d.is_dir():
        return False
    if (d / "case.json").exists():
        return True
    names = [p.name.lower() for p in d.glob("*.json")]
    return any(("material" in n or "corpus" in n) for n in names)


def discover_input(explicit: str | None) -> tuple[Path, str]:
    if explicit:
        return Path(explicit), "显式指定"
    for cand in INPUT_ROOTS:
        root = Path(cand)
        if not root.is_dir():
            continue
        if _looks_like_case(root):
            return root, f"{cand} 内直接是本案例材料"
        for pat in ("*/case.json", "*/material.json", "*/corpus-manifest.json"):
            hits = sorted(root.glob(pat))
            if hits:
                return hits[0].parent, f"{cand} 下找到 {hits[0].name}"
    for cand in INPUT_ROOTS:
        if Path(cand).is_dir():
            return Path(cand), "未找到案例文件，退回首个候选根"
    return Path("."), "退回当前目录"


def bind_sources(cl: list[dict], index: dict[str, dict]) -> list[dict]:
    """给每条断言补上来源与段落定位，并**删掉 page**。

    claims 层只认「句子」；到图谱这一层，一条断言的出处必须是
    「哪篇的哪一段的哪一句」。页码在本材料包里不存在，所以是删除而不是留空：
    留一个 `page: null` 会让人以为「有页码只是没填」。
    """
    for c in cl:
        s = index.get(c["evidence"]["sentence_id"])
        if s is None:
            continue
        ev = c["evidence"]
        ev["source_id"] = s["source_id"]
        ev["paragraph_id"] = s["paragraph_id"]
        ev.pop("page", None)
        c["source_id"] = s["source_id"]
        c["paragraph_id"] = s["paragraph_id"]
    return cl


def graph_report(g: dict, dropped: list[dict], shared: list[dict],
                 conflicts: list[dict], queries: list[dict],
                 corpus: dict, claims_all: list[dict]) -> str:
    """人读版报告。它存在的意义是让评审不打开 JSON 也能逐条核对。"""
    st = g["stats"]
    L = [f"# 文献知识图谱 · {g['meta'].get('case_id', '')}", ""]

    L += ["## 1. 材料与身份", "",
          "| source_id | 角色 | 标题 | DOI | 许可 | 段落 | 句子 |",
          "| --- | --- | --- | --- | --- | --- | --- |"]
    for p in g["meta"]["papers"]:
        src = next((x for x in corpus["papers"] if x["source_id"] == p["source_id"]), {})
        L.append(f"| `{p['source_id']}` | {p.get('role', '')} | {(p.get('title') or '未识别')[:40]} | "
                 f"{p.get('doi') or '—'} | {p.get('license') or '—'} | "
                 f"{len(src.get('paragraphs', []))} | "
                 f"{len([c for c in claims_all if c['source_id'] == p['source_id']])} |")
    L += ["", f"> 定位规则：{g['meta']['locator_policy']}", ""]

    L += ["## 2. 图谱概览", "",
          f"- 节点 **{st['n_nodes']}** 个（跨篇共享 {st.get('n_cross_paper_nodes', 0)} 个）｜"
          f"边 **{st['n_edges']}** 条｜未入图关系 **{st['n_dropped']}** 条｜"
          f"孤立节点 {st.get('n_isolated', 0)} 个",
          f"- 节点类型：{_kv(st['types'])}",
          f"- 关系类型：{_kv(st['predicates'])}",
          f"- 各篇边数：{_kv(st.get('by_paper', {}))}", ""]

    L += ["## 3. 节点", "",
          "| 节点 | 类型 | 篇数 | 提及 | 别名 | 来自 |", "| --- | --- | --- | --- | --- | --- |"]
    for n in sorted(g["nodes"], key=lambda x: (-x["n_papers"], -x["degree"])):
        alias = "、".join(a for a in n["aliases"] if a != n["label"])[:40] or "—"
        L.append(f"| {n['label']} | {n['type']} | {n['n_papers']} | {n['n_mentions']} | "
                 f"{alias} | {', '.join(n['papers'])} |")

    L += ["", "## 4. 边（每条都有定位与原文）", "",
          "| 主体 | 关系 | 宾语 / 数值 | 来源 | 条件 | 强度 | 定位 | 原文 |",
          "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    label = {n["id"]: n["label"] for n in g["nodes"]}
    for e in g["edges"]:
        obj = label.get(e["to"], "") if e["to"] else (e["object_value"] or "")
        q = e["evidence"]["quote"].replace("|", "丨")
        L.append(f"| {label.get(e['from'], e['from'])} | `{e['predicate']}` | {obj} | "
                 f"`{e['source_id']}` | {e['conditions'] or '—'} | {e['strength']} | "
                 f"`{e['evidence']['locator']}` | {q[:60]} |")

    L += ["", "## 5. 跨篇对齐账", ""]
    if shared:
        L += ["**共享概念（合成一个节点，但结论不合并）**", ""]
        for s in shared:
            L.append(f"- `{s['label']}`（{s['type']}）：{', '.join(s['papers'])}"
                     f"　依据：{s['basis']}；{s['note']}")
    else:
        L.append("- 未发现跨篇共享概念")
    L += [""]
    if conflicts:
        L += ["**同名但不同物（拒绝合并）**", ""]
        for c in conflicts:
            L.append(f"- `{c['label']}`：{c['why']}（节点 {', '.join(x['id'] for x in c['nodes'])}）")
    else:
        L.append("- 未发现同名冲突")
    L += [""]

    L += ["## 6. 查询与结果", ""]
    for i, q in enumerate(queries, start=1):
        L += [f"### 查询 {i}：{q['query']}", "",
              f"- 命中 **{q['n_results']}** 条"]
        if q.get("by_paper"):
            L.append("- 按篇分布：" + "；".join(f"`{k}` {len(v)} 条"
                                              for k, v in q["by_paper"].items()))
        for ev in q["evidence"][:6]:
            L.append(f"  - `{ev['locator']}`：{ev['quote'][:80]}")
        if len(q["evidence"]) > 6:
            L.append(f"  - ……另有 {len(q['evidence']) - 6} 条，见 queries.json")
        for u in q.get("uncertain", [])[:4]:
            L.append(f"  - ⚠ {u if isinstance(u, str) else u.get('msg', '')}")
        L.append("")

    L += ["## 7. 未入图的关系（宁可缺，不可错连）", ""]
    if dropped:
        L += ["| 断言 | 来源 | 原因 | 说明 |", "| --- | --- | --- | --- |"]
        for d in dropped:
            L.append(f"| {d['claim_id']} | `{d.get('source_id', '')}` | {d['reason']} | {d['msg']} |")
    else:
        L.append("- 无")
    L += ["", "## 8. 边界与未报告项", ""]
    for u in corpus.get("uncertainty", []):
        L += [f"- {u}"]
    L += [f"- 材料包不含 PDF 页码，因此全部定位为 `source_id + paragraph_id`；"
          f"本报告不出现任何页码。",
          f"- 行内公式/上下标在材料中已被线性化，涉及公式的断言只按文字表述建边，"
          f"不复原符号。",
          f"- 补充附件、图像像素与底层实验数据不在材料内，未作任何推断。"]
    return "\n".join(L) + "\n"


def _kv(d: dict) -> str:
    return "、".join(f"{k} {v}" for k, v in d.items()) or "—"


def run(indir: Path, outdir: Path, workdir: Path, merge_with: str | None = None,
        case_id_override: str | None = None) -> dict:
    outdir.mkdir(parents=True, exist_ok=True)
    workdir.mkdir(parents=True, exist_ok=True)

    case = {}
    for name in ("case.json", "input.json", "task.json"):
        if (indir / name).exists():
            try:
                case = json.loads((indir / name).read_text(encoding="utf-8"))
            except Exception:
                case = {}
            break
    case_id = (case_id_override or case.get("case_id") or case.get("id")
               or indir.name or "case-unknown")

    corpus = M.load_corpus(indir)
    if not corpus["papers"]:
        # 没有 JSON 材料包 → 退化为直接读文件，并把定位粒度的损失写进 uncertainty
        corpus = M.load_fallback(indir)
    uncertain: list[str] = list(corpus.get("uncertainty", []))
    papers = {p["source_id"]: p for p in corpus["papers"]}
    if not papers:
        res = {"case_id": case_id, "status": "failed",
               "uncertainty": uncertain + ["输入目录里没有可解析的论文材料 JSON"],
               "graph": None, "queries": []}
        (outdir / "result.json").write_text(json.dumps(res, ensure_ascii=False, indent=2),
                                            encoding="utf-8")
        return res

    # ---- 每篇独立抽断言 ----
    claims_all: list[dict] = []
    index: dict[str, dict] = {}
    info = []
    for sid, p in papers.items():
        sents = M.sentences(p)
        for s in sents:
            index[s["sid"]] = s
        workdir.joinpath(f"sentences-{sid}.jsonl").write_text(
            "\n".join(json.dumps(s, ensure_ascii=False) for s in sents) + "\n",
            encoding="utf-8")
        cl, merged = C.build_claims(sents, sid)
        bind_sources(cl, index)
        claims_all.extend(cl)
        info.append({"source_id": sid, "paragraphs": len(p["paragraphs"]),
                     "sentences": len(sents), "claims": len(cl), "merged": len(merged)})
        print(f"[断言] {sid}｜{len(p['paragraphs'])} 段 → {len(sents)} 句 → {len(cl)} 条"
              f"（同句重复合并 {len(merged)}）")

    conflicts_pol = C.find_conflicts(claims_all)
    if conflicts_pol:
        uncertain.append(f"同一主体同一谓词出现相反极性 {len(conflicts_pol)} 组，"
                         f"已单列在 result.json 的 conflicts，未做任何一方胜出的判断")

    # ---- 实体：概念跨篇、实例篇内 ----
    ents, merge_logs = E.build_entities(claims_all, papers)
    shared, same_name = E.align(ents)
    print(f"[实体] {len(ents)} 个节点（跨篇共享 {len(shared)}，同名不合并 {len(same_name)}）")

    # ---- 建图 ----
    g, dropped = G.build_graph(ents, claims_all, {"papers": papers, "case_id": case_id})
    pruned = G.prune_orphans(g, dropped)
    if pruned:
        print(f"[剪枝] {len(pruned)} 个孤立节点只出现在未入图断言里，已剪掉并记账")
    print(f"[图谱] {g['stats']['n_nodes']} 节点 / {g['stats']['n_edges']} 边 / "
          f"未入图 {g['stats']['n_dropped']}")

    if merge_with:
        old_path = Path(merge_with)
        if old_path.exists():
            try:
                old = json.loads(old_path.read_text(encoding="utf-8"))
                merged_g, rep = G.merge_graphs(old, g)
                (outdir / "merge_report.json").write_text(
                    json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
                g = merged_g
                print(f"[增量] 并入既有图谱：新增节点 {len(rep['added_nodes'])}，"
                      f"合并节点 {len(rep['merged_nodes'])}，新增边 {rep['added_edges']}，"
                      f"冲突 {len(rep['conflicts'])}")
            except Exception as exc:
                uncertain.append(f"增量更新失败（{exc}），已按本次全量结果输出")
        else:
            uncertain.append(f"指定并入的图谱 {merge_with} 不存在，已按全量输出")

    # ---- 查询 ----
    queries = G.run_queries(g)
    if not any(q["n_results"] for q in queries):
        uncertain.append("所有查询均无命中：材料可能不含可判真假的结论句，"
                         "图谱只保留节点与未入图台账")

    files = G.save(g, outdir, queries)
    (outdir / "alignment.json").write_text(json.dumps(
        {"shared_concepts": shared, "same_name_different_object": same_name,
         "merge_log": merge_logs},
        ensure_ascii=False, indent=2), encoding="utf-8")
    files.append("alignment.json")
    (outdir / "graph_report.md").write_text(
        graph_report(g, dropped, shared, same_name, queries, corpus, claims_all),
        encoding="utf-8")
    files.append("graph_report.md")
    (outdir / "claims.jsonl").write_text(
        "\n".join(json.dumps(c, ensure_ascii=False) for c in claims_all) + "\n",
        encoding="utf-8")
    files.append("claims.jsonl")

    flagged = [c for c in claims_all if c["flags"]]
    if flagged:
        uncertain.append(f"{len(flagged)} 条断言带质量提示（过广/缺基线/缺主语等），"
                         f"见 claims.jsonl 的 flags 字段")
    if any(not p.get("doi") for p in papers.values()):
        uncertain.append("有论文未识别到 DOI，该篇 doi 留空而非套用第一篇的身份")
    if any(not p.get("authors") for p in papers.values()):
        uncertain.append("有论文未识别到作者，author 留空而非猜测")

    status = "ok"
    if len(papers) < 2:
        status = "partial"
    if not claims_all:
        status = "partial"
        uncertain.append("未抽到任何可判真假的断言：材料可能是纯综述或无结果段")

    res = {
        "case_id": case_id,
        "status": status,
        "papers": [{"source_id": p["source_id"], "doi": p.get("doi", ""),
                    "title": p.get("title", ""), "authors": p.get("authors", []),
                    "license": p.get("license", ""), "role": p.get("role", ""),
                    "file": p.get("file", ""), "n_paragraphs": len(p["paragraphs"])}
                   for p in papers.values()],
        "graph": {k: v for k, v in g.items() if not k.startswith("_")},
        "nodes": g["nodes"],
        "edges": g["edges"],
        "queries": queries,
        "alignment": {"shared_concepts": shared,
                      "same_name_different_object": same_name},
        "evidence": {
            "locator_policy": g["meta"]["locator_policy"],
            "n_nodes": g["stats"]["n_nodes"], "n_edges": g["stats"]["n_edges"],
            "n_dropped": g["stats"]["n_dropped"],
            "n_cross_paper_nodes": g["stats"].get("n_cross_paper_nodes", 0),
            "by_paper": g["stats"].get("by_paper", {}),
            "per_paper": info,
        },
        "dropped_relations": dropped,
        "pruned_nodes": pruned,
        "conflicts": conflicts_pol,
        "uncertainty": uncertain,
        "artifacts": files + [".work/sentences-<source_id>.jsonl"],
    }

    alias = {
        "graph": "graph", "knowledge_graph": "graph", "kg": "graph",
        "nodes": "nodes", "entities": "nodes", "edges": "edges",
        "relations": "edges", "triples": "edges",
        "queries": "queries", "query": "queries",
        "alignment": "alignment", "entity_alignment": "alignment",
        "merge": "alignment", "merges": "alignment",
        "evidence": "evidence", "sources": "evidence",
        "dropped": "dropped_relations", "dropped_relations": "dropped_relations",
        "unresolved": "dropped_relations",
        "conflicts": "conflicts",
        "uncertainty": "uncertainty", "limitations": "uncertainty",
        "papers": "papers", "materials": "papers", "corpus": "papers",
        "status": "status", "case_id": "case_id",
        "summary": "graph", "overview": "graph", "artifacts": "artifacts",
        "files": "artifacts", "graph_files": "artifacts",
        "node": "nodes", "edge": "edges", "relation": "edges",
        "uncertainty_notes": "uncertainty", "limits": "uncertainty",
    }
    contract = case.get("output_contract") or {}
    if isinstance(contract, list):
        contract = {str(k): "" for k in contract}
    missing = []
    for k in contract:
        key = str(k)
        src = alias.get(key.lower())
        if src is None and key in res:
            # 契约字段名与结果字段同名时直接用：原来会把它置成 null，等于把自己算出来的结果抹掉
            src = key
        if src and res.get(src) is not None:
            res[key] = res[src]
        else:
            res[key] = None
            missing.append(key)
    if missing:
        uncertain.append("output_contract 字段未能自动填充：" + "、".join(missing))
    res["case_id"] = case_id
    res["status"] = status

    (outdir / "result.json").write_text(json.dumps(res, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    return res


def mirror_outputs(outdir: Path, roots: tuple[str, ...] | None = None) -> list[str]:
    """把交付物镜像到其余候选输出根。

    平台验收侧实际扫的根是 /app/outputs 与 /workspace/outputs，不是 /app/output。
    只在父目录已存在时启用，避免 Windows 把 /app 解析成 C:/app 到处乱建目录。
    """
    done: list[str] = []
    for cand in (roots if roots is not None else OUTPUT_FALLBACK):
        d = Path(cand)
        if d == outdir or not d.parent.exists():
            continue
        try:
            d.mkdir(parents=True, exist_ok=True)
            for f in sorted(outdir.iterdir()):
                if f.is_file():
                    (d / f.name).write_bytes(f.read_bytes())
            done.append(str(d))
        except OSError:
            continue
    return done


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="阅读15 平台入口：两篇论文 → 带证据的知识图谱")
    ap.add_argument("--input", default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--work", default=None)
    ap.add_argument("--merge-with", default=None, help="既有 graph.json，用于增量更新")
    ap.add_argument("--case-id", default=None)
    a = ap.parse_args(argv)

    indir, why = discover_input(a.input)
    outdir = pick_output(a.out)
    workdir = Path(a.work) if a.work else (outdir / ".work")
    print(f"[探测] 输入 {indir}（{why}）→ 输出 {outdir}")

    res = run(indir, outdir, workdir, a.merge_with, a.case_id)
    if not a.out:
        mirrored = mirror_outputs(outdir)
        if mirrored:
            print(f"[镜像] 另存一份到 {', '.join(mirrored)}")
    ev = res.get("evidence") or {}
    print(f"✓ result.json  status={res['status']}  case_id={res['case_id']}")
    print(f"  {len(res.get('papers', []))} 篇材料 → {ev.get('n_nodes', 0)} 节点 / "
          f"{ev.get('n_edges', 0)} 边｜未入图 {ev.get('n_dropped', 0)}｜"
          f"查询 {len(res.get('queries', []))} 组")
    for u in res.get("uncertainty", [])[:6]:
        print("  ! " + u)
    return 0 if res["status"] != "failed" else 1


if __name__ == "__main__":
    sys.exit(main())
