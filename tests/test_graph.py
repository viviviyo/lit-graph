#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_graph.py — 回归测试，不依赖 pytest。

  python tests/test_graph.py

覆盖六层，每层都对着题面的一句话：
  材料层  根 DOI 不串到第二篇；汇总索引不另算一篇；没有页码
  断言层  因果效果量、反向比较的极性、主语清洗、基线承接
  实体层  概念跨篇共享、实例篇内唯一、指代词不入图、合并三道闸
  图谱层  边永远篇内、证据五件套、丢弃台账、剪枝、增量更新
  查询层  指标/方法/条件/跨篇/存疑五问都能返回子图与证据
  交付层  result.json 字段齐、artifacts 落盘、报告里没有页码
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import claims as C          # noqa: E402
import entities as E        # noqa: E402
import graph as G           # noqa: E402
import material as M        # noqa: E402
import run_case as R        # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "corpus"
CASES: list[tuple[str, bool, str]] = []


def chk(cond, name: str, detail: str = "") -> None:
    CASES.append((name, bool(cond), detail))


def sent(text: str, sid: str = "p1", pid: str = "P1") -> dict:
    return {"sid": f"{sid}-s1", "source_id": sid, "paragraph_id": pid, "section": "S",
            "page": None, "text": text, "char_offset_in_paragraph": 0, "sha1": "x",
            "order": 1}


# ---------------------------------------------------------------- 材料层
def test_material():
    c = M.load_corpus(FIX)
    chk(len(c["papers"]) == 2, "两篇独立材料被识别为两篇，而不是三篇",
        f"实际 {len(c['papers'])}")
    a, b = c["papers"]
    chk(a["doi"] == "10.5555/jdla.2024.0117", "第一篇拿到自己的 DOI")
    chk(b["doi"] == "10.9999/layoutbench.2023.0042", "第二篇拿到自己的 DOI")
    chk(b["doi"] != a["doi"], "根级 DOI 没有盖到第二篇")
    chk(b["authors"] == ["孙立", "李慧"], "第二篇拿自己的作者")
    chk(a["authors"] == ["赵一鸣", "钱学敏"], "第一篇的作者没被覆盖")
    chk(any("汇总索引" in u or "重复" in u for u in c["uncertainty"]),
        "material.json 被判为汇总索引并留痕")
    chk(all(p["paragraphs"] for p in c["papers"]), "两篇都有正文段落")
    chk(not any(x["text"].startswith("10.") for p in c["papers"]
               for x in p["paragraphs"]), "DOI 字符串没有被当成正文段落")

    sents = M.sentences(a)
    chk(all(s["page"] is None for s in sents), "句子不带页码")
    chk(all(s["source_id"] == a["source_id"] for s in sents), "句子带 source_id")
    chk(len({s["sid"] for s in sents}) == len(sents), "句子编号唯一")

    paras = M.walk_paragraphs({"paragraphs": [{"id": "X1", "text": "这是一段足够长的正文内容。"}]})
    chk(paras and paras[0]["paragraph_id"] == "X1", "显式 id 被沿用为 paragraph_id")
    chk(M.walk_paragraphs({"x": "10.1000/abc.2020.1"}) == [], "DOI 形态的串不当正文")
    chk(M.walk_paragraphs({"x": "短"}) == [], "过短的串不当正文")


def test_inline_corpus():
    """一个文件里放两篇论文：必须切成两篇，不能合成一篇。"""
    c = M.load_corpus(FIX.parent / "corpus_inline")
    chk(len(c["papers"]) == 2, "单文件里的两篇论文被切开")
    chk(c["papers"][0]["doi"] != c["papers"][1]["doi"], "切开后各持自己的 DOI")
    chk(c["papers"][0]["authors"] == ["周原"], "切开后各持自己的作者")
    chk(c["papers"][1]["title"].startswith("表格识别的端到端评测"), "切开后各持自己的标题")
    ids = {p["source_id"] for p in c["papers"]}
    chk(len(ids) == 2, "切开后 source_id 不重复")

    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "out"
        res = R.run(FIX.parent / "corpus_inline", out, Path(td) / "w")
        chk(res["status"] == "ok", "inline 材料端到端 ok")
        g = json.loads((out / "graph.json").read_text(encoding="utf-8"))
        metric = [n for n in g["nodes"] if n["label"] == "单元格准确率"]
        chk(metric and metric[0]["n_papers"] == 2, "同一指标跨篇共享一个节点")
        vals = {(e["source_id"], e["object_value"]) for e in g["edges"] if e["object_value"]}
        chk(("X-1", "91.3%") in vals and ("Y-2", "74.6%") in vals,
            "两篇的数值各挂各的边，没有合并")
        chk(not any(n["label"].startswith("单元格准确率仅为") for n in g["nodes"]),
            "「仅为 74.6%」没有被当成主语节点")


def test_fallback():
    """输入不是 JSON 材料包时退化读文件，且不许把页码塞进 paragraph_id。"""
    fb = FIX.parent / "fallback"
    c = M.load_fallback(fb)
    chk(len(c["papers"]) == 1, "没有 JSON 时退化为按文件读")
    p = c["papers"][0]
    chk(p["paragraphs"], "退化路径仍抽出段落")
    ids = [x["paragraph_id"] for x in p["paragraphs"]]
    chk(all(i.startswith("seg-") for i in ids), "退化定位是顺序号，不是页码",
        str(ids))
    chk(c["uncertainty"], "退化模式明确写出定位粒度损失")

    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "out"
        res = R.run(fb, out, Path(td) / "w")
        chk(res["status"] in ("ok", "partial"), "退化路径不崩", res["status"])
        g = json.loads((out / "graph.json").read_text(encoding="utf-8"))
        chk(all("page" not in e["evidence"] for e in g["edges"]),
            "退化路径的证据里也没有 page")


# ---------------------------------------------------------------- 断言层
def claim_of(text: str, sid: str = "p1") -> dict | None:
    cl, _ = C.build_claims([sent(text, sid)], sid)
    return cl[0] if cl else None


def test_claims():
    c = claim_of("引入跨栏注意力机制（cross-column attention, CCA）使错误率降低了 37%。")
    chk(c is not None and c["predicate"] == "causes", "「使」判为使役因果")
    chk(c and c["object"] == "错误率", "效果量不被当成宾语")
    chk(c and c["object_value"] == "37%", "效果量写进 object_value")
    chk(c and c["effect"] == {"direction": "降低", "value": "37%"}, "效果方向被记录")

    c = claim_of("跨栏注意力机制在双栏版面上的准确率达到 88.1%，低于基于图神经网络的方案。")
    cl, _ = C.build_claims([sent("跨栏注意力机制在双栏版面上的准确率达到 88.1%，"
                                 "低于基于图神经网络的方案。")], "p1")
    low = [x for x in cl if x["predicate"] == "compares"]
    chk(low and low[0]["polarity"] == "negative", "「低于」的极性是 negative")
    chk(cl and cl[0]["object_value"] == "88.1%", "「88.1%」是值不是宾语节点")

    c = claim_of("本方法在低质量扫描件上失败率明显上升。")
    chk(c and c["object"] == "", "量变短语不当宾语")
    chk(c and c["quantity_change_in_quote"], "量变被标记在引文里")

    c = claim_of("模型B在中文古籍子集上仅达到 71.5% 的准确率。")
    chk(c and c["subject"] == "模型B", "主语尾部的「仅」被剥掉")
    chk(c and c["object"] == "准确率" and c["object_value"] == "71.5%",
        "「71.5% 的准确率」拆成值与指标")

    cl, _ = C.build_claims([sent("与 LayoutLMv3 相比，本方法在中文古籍文档上的"
                                 "准确率提高了 6.8 个百分点。")], "p1")
    base = [x for x in cl if x.get("baseline")]
    chk(base and "LayoutLMv3" in base[0]["baseline"], "比较基准被承接而不是丢弃")

    cl, _ = C.build_claims([sent("本文方法使用 PubLayNet 数据集进行训练。")], "p1")
    chk(cl and cl[0]["predicate"] == "uses", "「使用」不被误判为使役")
    chk(cl and "进行训练" not in cl[0]["object"], "宾语尾部的功能框架被剥掉")


# ---------------------------------------------------------------- 实体层
def test_entities():
    ev = {"quote": "q", "source_id": "p1", "paragraph_id": "P1", "section": "S",
          "sentence_id": "p1-s1", "sentence_sha1": "x"}
    cl = [
        {"claim_id": "a1", "subject": "跨栏注意力机制", "object": "错误率",
         "source_id": "p1", "evidence": dict(ev)},
        {"claim_id": "a2", "subject": "跨栏注意力机制", "object": "准确率",
         "source_id": "p2", "evidence": dict(ev, source_id="p2")},
        {"claim_id": "a3", "subject": "模型B", "object": "准确率", "source_id": "p1",
         "evidence": dict(ev)},
        {"claim_id": "a4", "subject": "模型B", "object": "准确率", "source_id": "p2",
         "evidence": dict(ev, source_id="p2")},
        {"claim_id": "a5", "subject": "上述现象", "object": "权重", "source_id": "p1",
         "evidence": dict(ev)},
        {"claim_id": "a6", "subject": "本方法", "object": "准确率", "source_id": "p1",
         "evidence": dict(ev)},
    ]
    papers = {"p1": {"title": "甲文"}, "p2": {"title": "乙文"}}
    ents, _ = E.build_entities(cl, papers)
    concept = [e for e in ents if e["label"] == "跨栏注意力机制"]
    chk(len(concept) == 1 and concept[0]["n_papers"] == 2, "同一概念跨篇合成一个节点")
    chk(concept and not concept[0]["paper_scoped"], "概念节点不是篇内实例")
    inst = [e for e in ents if e["label"] == "模型B"]
    chk(len(inst) == 2, "带编号的实例按篇分列")
    chk(len({x["id"] for x in inst}) == 2, "同名实例 id 不同")
    chk(all(x["paper_scoped"] for x in inst), "实例节点标记为篇内唯一")
    chk(not any("上述" in e["label"] for e in ents), "指代词不建成节点")
    selfs = [e for e in ents if e["is_self"]]
    chk(len(selfs) == 1 and selfs[0]["paper_scoped"], "「本方法」按篇独立")
    chk(concept and any(m["paragraph_id"] == "P1" for m in concept[0]["mentions"]),
        "mention 带段落定位")
    chk(E.resolve(ents, "模型B", "p2") is not None
        and E.resolve(ents, "模型B", "p2")["scope"] == "p2", "同名实例按来源解析")
    shared, conflicts = E.align(ents)
    chk(any(x["label"] == "跨栏注意力机制" for x in shared), "共享概念单列")
    chk(all("不合并结论" in x["note"] for x in shared), "共享概念声明不强合并结论")
    chk(any(x["label"] == "模型B" for x in conflicts), "同名不同物单列")

    chk(E.ent_id("本方法的错误率") == E.ent_id("错误率"), "id 由规范名派生")
    chk(E.ent_id("模型B", "p1") != E.ent_id("模型B", "p2"), "实例 id 带来源前缀")
    chk(E.is_instance_name("数据集A") and not E.is_instance_name("跨栏注意力机制"),
        "实例名判据只认带编号的对象")
    chk(E.clean_name("引入跨栏注意力机制") == "跨栏注意力机制", "名词化动词被剥掉")
    chk(E.split_abbr("跨栏注意力机制（cross-column attention, CCA）")[1] == ["CCA"],
        "括号里的英文全称+缩写能拆出缩写")


# ---------------------------------------------------------------- 图谱层
def build_fixture_graph():
    c = M.load_corpus(FIX)
    papers = {p["source_id"]: p for p in c["papers"]}
    index, claims = {}, []
    for sid, p in papers.items():
        ss = M.sentences(p)
        for s in ss:
            index[s["sid"]] = s
        cl, _ = C.build_claims(ss, sid)
        R.bind_sources(cl, index)
        claims.extend(cl)
    ents, _ = E.build_entities(claims, papers)
    g, dropped = G.build_graph(ents, claims, {"papers": papers, "case_id": "t"})
    return g, dropped, claims


def test_graph():
    g, dropped, claims = build_fixture_graph()
    chk(g["stats"]["n_papers"] == 2, "图上记着两篇材料")
    chk(all(e["source_id"] for e in g["edges"]), "每条边都归属到一篇论文")
    chk(len({(e["source_id"], e["from"], e["predicate"], e["to"]) for e in g["edges"]})
        == len(g["edges"]), "边身份含来源，两篇的同类关系不会合并")
    chk(all("page" not in e["evidence"] for e in g["edges"]), "证据里没有 page 字段")
    chk(all(e["evidence"]["locator"].count("#") == 1 for e in g["edges"]),
        "定位是 source_id#paragraph_id 形态")
    chk(all(e["evidence"]["quote"] for e in g["edges"]), "每条边都有原文短引")
    chk(all(d["reason"] and d["msg"] for d in dropped), "被丢弃的关系带原因与说明")
    chk(g["meta"]["locator_policy"].find("page") > 0, "定位策略写进图元数据")

    vals = [e for e in g["edges"] if e["object_value"]]
    chk(len(vals) >= 3, "数值挂在边上")
    chk(not any(E.VALUE_ONLY.match(n["label"]) for n in g["nodes"]), "数值不建节点")
    chk(any(e["effect"] for e in g["edges"]), "因果效果量被保留在边上")

    before = len(g["nodes"])
    pruned = G.prune_orphans(g, dropped)
    chk(len(g["nodes"]) == before - len(pruned), "剪枝数量与记账一致")
    chk(all("why" in x for x in pruned), "剪掉的节点带原因")

    qs = G.run_queries(g)
    chk(len(qs) >= 4, "至少四个查询")
    chk(all(q["subgraph"] and "evidence" in q for q in qs), "查询返回子图与证据")
    chk(all(q["evidence"] or q["n_results"] == 0 for q in qs), "命中数与证据一致")
    cross = [q for q in qs if "分别" in q["query"]]
    chk(bool(cross), "跨篇查询被执行")
    chk(cross and cross[0]["n_papers"] == 2, "跨篇查询按篇并排")
    chk(cross and cross[0]["uncertain"], "跨篇查询声明不可横比")
    chk(G.q_weak(g)["uncertain"] == dropped, "未入图关系可从查询取回")

    dot = G.to_dot(g)
    chk(dot.startswith("digraph") and "->" in dot, "DOT 可生成")
    chk(all(n["id"] in dot for n in g["nodes"]), "DOT 含全部节点")

    g2, rep = G.merge_graphs(g, g)
    chk({n["id"] for n in g2["nodes"]} == {n["id"] for n in g["nodes"]},
        "增量更新保留既有节点 id")
    chk(rep["added_nodes"] == [] and rep["merged_nodes"], "重复并入记为合并而非新增")
    chk(isinstance(rep["conflicts"], list), "冲突字段存在")

    # 反向极性：同篇同主宾谓词、极性相反 → 冲突单列
    fake = json.loads(json.dumps(g))
    e0 = fake["edges"][0]
    dup = dict(e0, id="edge-x", polarity="negative", claim_id="zz")
    fake["edges"] = fake["edges"] + [dup]
    _, rep2 = G.merge_graphs(g, fake)
    chk(rep2["conflicts"], "同篇内极性相反的关系被记为冲突")


# ---------------------------------------------------------------- 交付层
def test_delivery():
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "out"
        work = Path(td) / "work"
        res = R.run(FIX, out, work)
        chk(res["status"] == "ok", "端到端状态为 ok", res.get("status", ""))
        for f in ("result.json", "graph.json", "graph.dot", "queries.json",
                  "alignment.json", "graph_report.md", "claims.jsonl"):
            chk((out / f).exists(), f"产出 {f}")
        saved = json.loads((out / "result.json").read_text(encoding="utf-8"))
        for k in ("case_id", "status", "graph", "nodes", "edges", "queries",
                  "alignment", "evidence", "uncertainty"):
            chk(k in saved, f"result.json 含字段 {k}")
        chk(all(k in saved for k in ("graph", "nodes", "edges", "queries",
                                     "alignment", "evidence", "uncertainty")),
            "output_contract 的字段都填上了")
        chk(saved["uncertainty"], "不确定性没有被吞掉")
        rep = (out / "graph_report.md").read_text(encoding="utf-8")
        chk("page" not in rep.lower().replace("output", "").replace("runtime", "")
            or "无 PDF 页码" in rep, "报告不谎称页码")
        chk("source_id + paragraph_id" in rep, "报告写明定位规则")
        chk("未入图" in rep, "报告列出未入图的关系")
        chk("同名" in rep or "拒绝合并" in rep, "报告记录同名冲突处置")
        g = json.loads((out / "graph.json").read_text(encoding="utf-8"))
        chk(g["stats"]["n_edges"] > 0, "图谱非空")
        chk(g["meta"]["papers"] and len(g["meta"]["papers"]) == 2, "图元数据含两篇身份")
        chk(g["meta"]["papers"][0]["doi"] != g["meta"]["papers"][1]["doi"],
            "两篇 DOI 在图上也是分开的")

        # 增量更新：拿上一次的图当既有图谱
        out2 = Path(td) / "out2"
        res2 = R.run(FIX, out2, work, merge_with=str(out / "graph.json"))
        chk(res2["status"] == "ok", "带既有图谱重跑仍 ok")
        chk((out2 / "merge_report.json").exists(), "增量更新产出 merge_report.json")
        rep2 = json.loads((out2 / "merge_report.json").read_text(encoding="utf-8"))
        chk(rep2["added_nodes"] == [], "同一批材料重复并入不新增节点")
        chk(rep2["merged_nodes"], "重复并入记为合并")

        # 异常：目录里没有材料
        empty = Path(td) / "empty"
        empty.mkdir()
        res3 = R.run(empty, Path(td) / "out3", Path(td) / "work3")
        chk(res3["status"] == "failed", "没有材料时明确失败")
        chk(res3["uncertainty"], "失败原因写进 uncertainty")


# ---------------------------------------------------------------- 资源限制
def test_limits():
    files = [p for p in (ROOT).rglob("*") if p.is_file() and p.suffix in
             (".py", ".md", ".json", ".txt")]
    texts = [p for p in files if p.suffix in (".py", ".md", ".json", ".txt")]
    chk(len(texts) <= 50, "文本文件数 ≤ 50", f"实际 {len(texts)}")
    big = [(p.name, p.stat().st_size) for p in texts if p.stat().st_size > 500 * 1024]
    chk(not big, "单文件 ≤ 500KB", str(big))
    total = sum(p.stat().st_size for p in texts)
    chk(total <= 2 * 1024 * 1024, "总量 ≤ 2MB", f"{total / 1024:.0f}KB")
    chk((ROOT / "SKILL.md").exists(), "SKILL.md 存在")
    if (ROOT / "SKILL.md").exists():
        sk = (ROOT / "SKILL.md").read_text(encoding="utf-8")
        head = sk.split("---")
        chk(len(head) > 2 and "name:" in head[1] and "description:" in head[1],
            "SKILL.md 有合法 frontmatter")
        chk("示例" in sk, "示例输出标明为示例")



def test_contract_alias():
    """契约字段名与结果字段同名（或写成复数）时，不许把已经算出来的结果置成 null。"""
    import shutil
    with tempfile.TemporaryDirectory() as td:
        case = Path(td) / "case"
        shutil.copytree(FIX, case)
        (case / "case.json").write_text(
            json.dumps({"case_id": "alias-1",
                        "output_contract": ["summary", "graph_files", "nodes", "edges"]},
                       ensure_ascii=False), encoding="utf-8")
        out = Path(td) / "out"
        res = R.run(case, out, Path(td) / "work")
        chk(res.get("summary") is not None, "同名契约字段 summary 没被置空")
        chk(res.get("graph_files") is not None, "契约字段 graph_files 落到了 artifacts")
        chk(res.get("nodes") is not None and res.get("edges") is not None,
            "契约字段 nodes/edges 有值")
        chk(not any("未能自动填充" in u for u in res.get("uncertainty", [])),
            "不再报「契约字段未能自动填充」", str(res.get("uncertainty"))[:80])


def main() -> int:
    print("== 材料层 ==")
    test_material()
    print("== 单文件多篇 ==")
    test_inline_corpus()
    print("== 退化路径 ==")
    test_fallback()
    print("== 断言层 ==")
    test_claims()
    print("== 实体层 ==")
    test_entities()
    print("== 图谱层 ==")
    test_graph()
    print("== 交付层 ==")
    test_delivery()
    print("== 契约字段 ==")
    test_contract_alias()
    print("== 资源限制 ==")
    test_limits()

    bad = [c for c in CASES if not c[1]]
    print(f"\n共 {len(CASES)} 项，通过 {len(CASES) - len(bad)}，失败 {len(bad)}")
    for name, _, detail in bad:
        print(f"  ✗ {name}" + (f"（{detail}）" if detail else ""))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
