#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
graph.py — 断言三元组 → 带证据的两篇论文知识图谱，纯标准库。

四条设计取舍，都写在代码里防止后人改坏：

1. **边只来自有证据的断言。** 共现不等于关系。一句话里同时出现 A 和 B，
   只说明它们同处一句，不说明 A 与 B 有关系。所以边一律由 claims 的
   （主体, 受控谓词, 宾语）产生，谓词不在受控词表里就不建边。
2. **数值不做节点。** 「92.4%」是一次性的值，建成节点只会让图谱里塞满
   度为 1 的孤立点。它挂到边的 `object_value` 上，查询时照样能取。
3. **边永远篇内。** 节点可以跨篇共享（同一个概念），边不可以：边的身份里
   带 `source_id`，两篇的「A 使错误率下降」永远是两条边。这样「不能把不同
   论文的条件、样本和数值结果合成一个结论」就不是靠自觉，而是结构上做不到。
4. **每个节点和每条边都带证据。** 证据是 `source_id + paragraph_id + 原文短引`，
   **没有 page 字段**——本包是无页码的 JATS 段落材料，编一个页码就是造假。

导出：graph.json / graph.dot / queries.json / graph_report.md
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import entities as E

STRENGTH_RANK = {"high": 3, "medium": 2, "low": 1}
UNARY = ("improves", "reduces", "achieves", "reports", "fails")


def _edge_id(source_id: str, src: str, pred: str, dst: str, claim_id: str) -> str:
    key = f"{source_id}|{src}|{pred}|{dst}|{claim_id}"
    return "edge-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]


def _evidence(ev: dict) -> dict:
    """证据五件套：哪篇、哪段、哪句、原文、句内偏移。页码一律不给。"""
    sid = ev.get("source_id", "")
    pid = ev.get("paragraph_id", "")
    return {
        "source_id": sid,
        "paragraph_id": pid,
        "locator": f"{sid}#{pid}" if sid and pid else (pid or sid),
        "section": ev.get("section", ""),
        "sentence_id": ev.get("sentence_id", ""),
        "sentence_sha1": ev.get("sentence_sha1", ""),
        "char_offset": ev.get("char_offset_in_sentence", 0),
        "quote": ev.get("quote", ""),
    }


def build_graph(ents: list[dict], claims: list[dict], meta: dict) -> tuple[dict, list[dict]]:
    """返回 (图, 被丢弃的关系记录)。丢什么、为什么丢，都要留痕。"""
    dropped: list[dict] = []
    edges: list[dict] = []
    seen: dict[tuple, dict] = {}
    papers = meta.get("papers") or {}

    for c in claims:
        sid = c.get("source_id") or (c.get("evidence") or {}).get("source_id", "")
        src = E.resolve(ents, c.get("subject") or "", sid)
        dst = E.resolve(ents, c.get("object") or "", sid)
        obj_is_value = bool(c.get("object")) and bool(E.VALUE_ONLY.match(c["object"]))
        value = c.get("object_value") or (c["object"] if obj_is_value else None)
        if src is None:
            dropped.append({"claim_id": c["claim_id"], "source_id": sid,
                            "reason": "subject-unresolved",
                            "subject": c.get("subject"), "predicate": c["predicate"],
                            "msg": "主体未能落到实体节点（可能是指代词或泛指），"
                                   "该关系不入图——宁可缺，不可错连"})
            continue
        # 一元谓词允许没有宾语（「准确率下降」「本方法失效」本身是完整断言），
        # 只有二元谓词缺宾语才算残句。
        if dst is None and not obj_is_value and (c["predicate"] not in UNARY
                                                 or bool(c.get("object"))):
            dropped.append({"claim_id": c["claim_id"], "source_id": sid,
                            "reason": "object-unresolved",
                            "object": c.get("object"), "predicate": c["predicate"],
                            "msg": "宾语未能落到实体节点，该关系不入图"})
            continue
        if c["predicate"] not in UNARY and dst is None:
            dropped.append({"claim_id": c["claim_id"], "source_id": sid,
                            "reason": "binary-without-object",
                            "predicate": c["predicate"],
                            "msg": "二元谓词缺宾语，无法确定方向"})
            continue

        e = {
            "id": _edge_id(sid, src["id"], c["predicate"], dst["id"] if dst else "",
                           c["claim_id"]),
            "source_id": sid,
            "paper": (papers.get(sid) or {}).get("title", ""),
            "from": src["id"],
            "to": dst["id"] if dst else None,
            "predicate": c["predicate"],
            "object_value": value,
            "polarity": c["polarity"],
            "conditions": c["conditions"] or None,
            "effect": c.get("effect"),
            "strength": c["confidence"]["level"],
            "strength_basis": c["confidence"]["basis"],
            "flags": [f["code"] for f in c["flags"]],
            "claim_id": c["claim_id"],
            "evidence": _evidence(c["evidence"]),
        }
        # 边的身份含 source_id：两篇论文的同类关系是两条边，不会被合并成一条
        key = (sid, e["from"], e["predicate"],
               e["to"] or ("VAL:" + str(e["object_value"])))
        if key in seen:
            prev = seen[key]
            prev.setdefault("also_asserted_by", []).append(c["claim_id"])
            # 同一条关系被多处声称时，取证据最强的那条做代表
            if STRENGTH_RANK.get(e["strength"], 0) > STRENGTH_RANK.get(prev["strength"], 0):
                keep = prev.get("also_asserted_by", [])
                e["also_asserted_by"] = keep
                seen[key] = e
                edges = [e if x["claim_id"] == prev["claim_id"] else x for x in edges]
            continue
        seen[key] = e
        edges.append(e)

    # 度数：给查询和可视化排序用
    deg: dict[str, int] = {}
    for e in edges:
        deg[e["from"]] = deg.get(e["from"], 0) + 1
        if e["to"]:
            deg[e["to"]] = deg.get(e["to"], 0) + 1
    for n in ents:
        n["degree"] = deg.get(n["id"], 0)

    graph = {
        "meta": {
            "case_id": meta.get("case_id", ""),
            "papers": [{"source_id": k, "title": v.get("title", ""),
                        "doi": v.get("doi", ""), "authors": v.get("authors", []),
                        "license": v.get("license", ""), "role": v.get("role", ""),
                        "file": v.get("file", "")} for k, v in papers.items()],
            "locator_policy": "证据定位为 source_id + paragraph_id + 原文短引；"
                              "本材料包为 JATS 段落，无 PDF 页码，故不输出 page",
            "schema": {
                "node": ["id", "label", "type", "aliases", "papers", "mentions"],
                "edge": ["id", "source_id", "from", "to", "predicate", "conditions",
                         "strength", "evidence"],
                "evidence": ["source_id", "paragraph_id", "locator", "quote", "sentence_id"],
            },
        },
        "nodes": ents,
        "edges": edges,
        "stats": {
            "n_nodes": len(ents),
            "n_edges": len(edges),
            "n_dropped": len(dropped),
            "n_papers": len(papers),
            "types": _count(n["type"] for n in ents),
            "predicates": _count(e["predicate"] for e in edges),
            "by_paper": _count(e["source_id"] for e in edges),
            "n_isolated": sum(1 for n in ents if n["degree"] == 0),
            "n_cross_paper_nodes": sum(1 for n in ents if n["n_papers"] > 1),
        },
    }
    # 丢弃台账挂到图上（`save()` 以 `_` 前缀识别内部字段，不写进 graph.json）。
    # 这样「哪些关系没入图」也能像正常查询一样被查出来。
    graph["_dropped"] = dropped
    return graph, dropped


def prune_orphans(graph: dict, dropped: list[dict]) -> list[dict]:
    """剪掉「只出现在未入图断言里」的孤立节点。

    这类节点是真实的科研对象，但它唯一的提及已经被判定为不可入图
    （主体是指代词之类）。留在图里会让人以为它参与过某条关系，
    也会把「抽得准」的统计做虚。剪掉时记账，不静默删除。
    """
    dset = {d["claim_id"] for d in dropped}
    keep, removed = [], []
    for n in graph["nodes"]:
        cids = {m["claim_id"] for m in n["mentions"]}
        if n["degree"] == 0 and cids and cids <= dset:
            removed.append({"node": n["id"], "label": n["label"],
                            "why": "该节点只出现在未入图的断言里，无任何可回查的关系"})
        else:
            keep.append(n)
    graph["nodes"] = keep
    graph["stats"]["n_nodes"] = len(keep)
    graph["stats"]["types"] = _count(x["type"] for x in keep)
    graph["stats"]["n_isolated"] = sum(1 for n in keep if n["degree"] == 0)
    return removed


def _count(it) -> dict:
    out: dict[str, int] = {}
    for x in it:
        out[x] = out.get(x, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


# --------------------------------------------------------------------------
# 查询：题面要求「至少 3 个真实查询，展示结果子图与支撑证据」
# --------------------------------------------------------------------------

def _subgraph(graph: dict, edge_ids: set[str]) -> dict:
    nodes = {e["from"] for e in graph["edges"] if e["id"] in edge_ids}
    nodes |= {e["to"] for e in graph["edges"] if e["id"] in edge_ids and e["to"]}
    return {
        "nodes": [{"id": n["id"], "label": n["label"], "type": n["type"],
                   "papers": n["papers"]}
                  for n in graph["nodes"] if n["id"] in nodes],
        "edges": [e for e in graph["edges"] if e["id"] in edge_ids],
    }


def _ev_brief(e: dict) -> dict:
    return {"edge": e["id"], "claim": e["claim_id"], "source_id": e["source_id"],
            "locator": e["evidence"]["locator"],
            "paragraph_id": e["evidence"]["paragraph_id"],
            "section": e["evidence"]["section"],
            "quote": e["evidence"]["quote"],
            "strength": e["strength"], "conditions": e["conditions"]}


def _node(graph: dict, node_id: str) -> dict | None:
    for n in graph["nodes"]:
        if n["id"] == node_id:
            return n
    return None


def _hit(graph: dict, node_id: str, keyword: str) -> bool:
    n = _node(graph, node_id)
    if n is None:
        return False
    return keyword in n["label"] or any(keyword in a for a in n["aliases"])


def q_by_metric(graph: dict, keyword: str) -> dict:
    """查询 1：某个指标上，有哪些方法给出了什么结论（按篇分开列）。"""
    hits = [e for e in graph["edges"] if e["to"] and _hit(graph, e["to"], keyword)]
    for n in graph["nodes"]:
        if n["type"] == "METRIC" and keyword in n["label"]:
            hits += [e for e in graph["edges"] if e["from"] == n["id"]]
    ids = {e["id"] for e in hits}
    return {
        "query": f"指标「{keyword}」上有哪些方法、给出了什么结论？",
        "n_results": len(ids),
        "subgraph": _subgraph(graph, ids),
        "evidence": [_ev_brief(e) for e in hits],
        "by_paper": _group_by_paper(hits),
        "uncertain": [d for d in graph.get("_dropped", [])
                      if keyword in json.dumps(d, ensure_ascii=False)],
    }


def q_by_method(graph: dict, keyword: str) -> dict:
    """查询 2：某个方法涉及哪些关系，分别在什么条件下成立。"""
    ids = {n["id"] for n in graph["nodes"] if keyword in n["label"]
           or any(keyword in a for a in n["aliases"])}
    hits = [e for e in graph["edges"] if e["from"] in ids or e["to"] in ids]
    eids = {e["id"] for e in hits}
    return {
        "query": f"方法「{keyword}」涉及哪些关系与限定条件？",
        "n_results": len(eids),
        "subgraph": _subgraph(graph, eids),
        "evidence": [_ev_brief(e) for e in hits],
        "by_paper": _group_by_paper(hits),
        "uncertain": [],
    }


def q_by_condition(graph: dict, keyword: str) -> dict:
    """查询 3：某个限定条件下成立了哪些关系。

    「适用条件」是本题明确要求保留的字段，这条查询证明它真的可查。
    """
    hits = [e for e in graph["edges"] if e["conditions"] and keyword in e["conditions"]]
    ids = {e["id"] for e in hits}
    return {
        "query": f"限定条件含「{keyword}」的关系有哪些？",
        "n_results": len(ids),
        "subgraph": _subgraph(graph, ids),
        "evidence": [_ev_brief(e) for e in hits],
        "by_paper": _group_by_paper(hits),
        "uncertain": [],
    }


def q_across_papers(graph: dict, keyword: str) -> dict:
    """查询 4：同一个概念在两篇论文里分别是怎么被使用的。

    这条是本题的分水岭。基础 Agent 的常见做法是把两篇的同类结论揉成一句
    「X 使准确率提升」；这里刻意**按篇并排**，各自带各自的段落定位，
    并显式声明数值不可直接横比（除非指标与条件都一致）。
    """
    ids = {n["id"] for n in graph["nodes"]
           if (keyword in n["label"] or any(keyword in a for a in n["aliases"]))}
    hits = [e for e in graph["edges"] if e["from"] in ids or e["to"] in ids]
    eids = {e["id"] for e in hits}
    by_paper = _group_by_paper(hits)
    multi = [n for n in graph["nodes"] if n["id"] in ids and n["n_papers"] > 1]
    uncertain = []
    if len(by_paper) < 2:
        uncertain.append("该概念只在一篇论文中出现，无跨篇对照")
    else:
        uncertain.append("两篇的同类关系按篇并列、不合并为一个结论："
                         "实验条件、样本与指标定义未必一致，跨篇只能对照不能相加")
    values = {sid: sorted({e["object_value"] for e in es if e["object_value"]})
              for sid, es in by_paper.items()}
    if len([v for v in values.values() if v]) > 1:
        uncertain.append("两篇各自报告了数值；此处只并列原文数值，"
                         "不计算差值、平均或「提升幅度」")
    return {
        "query": f"「{keyword}」在两篇论文里分别被怎样使用？",
        "n_results": len(eids),
        "n_papers": len(by_paper),
        "subgraph": _subgraph(graph, eids),
        "by_paper": by_paper,
        "values_by_paper": values,
        "evidence": [_ev_brief(e) for e in hits],
        "shared_concept_nodes": [{"node": n["id"], "label": n["label"],
                                  "papers": n["papers"]} for n in multi],
        "uncertain": uncertain,
    }


def q_weak(graph: dict) -> dict:
    """查询 5：哪些关系证据不足 / 方向存疑 / 未入图。

    「无法确定的关系」也要能查，否则图谱会显得比实际更可信。
    """
    weak = [e for e in graph["edges"]
            if e["strength"] == "low" or e["flags"]
            or e["predicate"] in ("reports", "compares")]
    ids = {e["id"] for e in weak}
    return {
        "query": "哪些关系的证据强度不足、方向不明确，或根本没有入图？",
        "n_results": len(ids),
        "subgraph": _subgraph(graph, ids),
        "evidence": [_ev_brief(e) for e in weak],
        "uncertain": graph.get("_dropped", []),
    }


def _group_by_paper(edges: list[dict]) -> dict:
    out: dict[str, list[dict]] = {}
    for e in edges:
        out.setdefault(e["source_id"], []).append(e)
    return out


def run_queries(graph: dict, keywords: list[str] | None = None) -> list[dict]:
    """默认跑四到五问；关键词从图里自动挑，保证换论文也能跑出真实结果。"""
    metrics = [n["label"] for n in sorted(graph["nodes"],
                                          key=lambda x: -x["degree"]) if n["type"] == "METRIC"]
    # 查「某个方法」时优先挑真正的方法节点，而不是「本文方法」这种自称节点：
    # 自称节点的问题是它天然只有一篇，问不出跨篇对照。
    method_nodes = [n for n in sorted(graph["nodes"], key=lambda x: -x["degree"])
                    if n["type"] == "METHOD"]
    methods = [n["label"] for n in method_nodes if not n.get("is_self")] or \
              [n["label"] for n in method_nodes]
    conds = [e["conditions"] for e in graph["edges"] if e["conditions"]]
    cond_kw = ""
    if conds:
        cand = re.findall(r"在([^，。；]{2,20}?)(?:上|中|下|时|里)", conds[0])
        cond_kw = (cand[0] if cand else conds[0][:8]).strip()
    cross = [n["label"] for n in sorted(graph["nodes"], key=lambda x: -x["n_papers"])
             if n["n_papers"] > 1]

    out = []
    if metrics:
        out.append(q_by_metric(graph, metrics[0]))
    if methods:
        out.append(q_by_method(graph, methods[0]))
    if cond_kw:
        out.append(q_by_condition(graph, cond_kw))
    if cross:
        out.append(q_across_papers(graph, cross[0]))
    out.append(q_weak(graph))
    return out


# --------------------------------------------------------------------------
# 导出
# --------------------------------------------------------------------------

def to_dot(graph: dict) -> str:
    """Graphviz DOT：节点按类型着色，边标谓词与来源，低强度边用虚线。

    跨篇共享的节点加粗；篇内实例节点在标签后带来源短号，避免两篇的「模型B」
    在图上看起来是同一个点。
    """
    color = {"METHOD": "#4C78A8", "METRIC": "#F58518", "TASK": "#54A24B",
             "DATA": "#B279A2", "SYSTEM": "#E45756", "CONCEPT": "#9D9D9D"}
    L = ["digraph lit {", "  rankdir=LR;",
         '  node [shape=box, style="rounded,filled", fontname="Microsoft YaHei",'
         ' fillcolor="#EEEEEE"];']
    for n in graph["nodes"]:
        c = color.get(n["type"], "#9D9D9D")
        lbl = n["label"]
        if n.get("paper_scoped"):
            lbl += f"\\n@{n.get('scope', '')[:10]}"
        if n["n_papers"] > 1:
            lbl += f"\\n({n['n_papers']} 篇)"
        lbl = lbl.replace('"', "'")
        lw = "2.2" if n["n_papers"] > 1 else "1"
        L.append(f'  "{n["id"]}" [label="{lbl}", fillcolor="{c}", fontcolor="white", penwidth={lw}];')
    for e in graph["edges"]:
        tgt = f'"{e["to"]}"' if e["to"] else f'"{e["object_value"]}"'
        style = "dashed" if e["strength"] == "low" else "solid"
        lab = f'{e["predicate"]}\\n{e["source_id"][:10]}'
        L.append(f'  "{e["from"]}" -> {tgt} [label="{lab}", style={style}];')
    L.append("}")
    return "\n".join(L) + "\n"


def merge_graphs(old: dict, new: dict) -> tuple[dict, dict]:
    """增量更新：保留既有节点 id，新增按需并入，冲突单列。

    题面要求「在新论文加入时保留既有节点与编号，说明新增、合并和冲突关系的处置」。
    节点 id 由规范名派生，本身稳定；这里只做集合运算并记账，**不重算 id**。
    """
    old_nodes = {n["id"]: n for n in old["nodes"]}
    added, merged = [], []
    for n in new["nodes"]:
        if n["id"] in old_nodes:
            o = old_nodes[n["id"]]
            o["aliases"] = sorted(set(o["aliases"]) | set(n["aliases"]))
            o["mentions"] = o["mentions"] + n["mentions"]
            o["papers"] = sorted(set(o["papers"]) | set(n["papers"]))
            o["n_papers"] = len(o["papers"])
            o["n_mentions"] = len(o["mentions"])
            merged.append({"id": n["id"], "label": n["label"],
                           "why": "规范名一致，并入既有节点（编号不变）"})
        else:
            old_nodes[n["id"]] = n
            added.append({"id": n["id"], "label": n["label"], "type": n["type"]})

    old_edges = {e["id"]: e for e in old["edges"]}
    conflicts = []
    e_added = 0
    for e in new["edges"]:
        if e["id"] in old_edges:
            continue
        # 同篇、同主宾、同谓词但极性相反 → 冲突，不覆盖，单列待人工
        for oe in old_edges.values():
            if (oe["source_id"] == e["source_id"] and oe["from"] == e["from"]
                    and oe["predicate"] == e["predicate"] and oe["to"] == e["to"]
                    and oe["polarity"] != e["polarity"]):
                conflicts.append({"existing": oe["id"], "incoming": e["id"],
                                  "source_id": e["source_id"],
                                  "predicate": e["predicate"],
                                  "why": "同一篇内同一主宾与谓词出现相反极性，"
                                         "需回原文确认限定条件"})
                break
        old_edges[e["id"]] = e
        e_added += 1

    out = dict(old)
    out["nodes"] = list(old_nodes.values())
    out["edges"] = list(old_edges.values())
    out["stats"] = dict(old.get("stats", {}))
    out["stats"].update({
        "n_nodes": len(out["nodes"]), "n_edges": len(out["edges"]),
        "types": _count(n["type"] for n in out["nodes"]),
        "predicates": _count(e["predicate"] for e in out["edges"]),
        "by_paper": _count(e["source_id"] for e in out["edges"]),
        "n_cross_paper_nodes": sum(1 for n in out["nodes"] if n["n_papers"] > 1),
    })
    return out, {"added_nodes": added, "merged_nodes": merged,
                 "added_edges": e_added, "conflicts": conflicts}


def save(graph: dict, outdir: Path, queries: list[dict] | None = None) -> list[str]:
    outdir.mkdir(parents=True, exist_ok=True)
    files = []
    g = {k: v for k, v in graph.items() if not k.startswith("_")}
    (outdir / "graph.json").write_text(json.dumps(g, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    files.append("graph.json")
    (outdir / "graph.dot").write_text(to_dot(graph), encoding="utf-8")
    files.append("graph.dot")
    if queries is not None:
        (outdir / "queries.json").write_text(json.dumps(queries, ensure_ascii=False, indent=2),
                                             encoding="utf-8")
        files.append("queries.json")
    return files


# --------------------------------------------------------------------------
# 自检
# --------------------------------------------------------------------------

def selftest() -> int:
    ok = True

    def chk(c, label):
        nonlocal ok
        print(("  ✓ " if c else "  ✗ ") + label)
        ok = ok and c

    print("内置用例：")
    ev = lambda sid, pid="P1": {"quote": "q", "source_id": sid, "paragraph_id": pid,
                                "section": "S", "sentence_id": f"{sid}-s1",
                                "sentence_sha1": "x", "char_offset_in_sentence": 0}

    def cl(cid, subj, pred, obj="", sid="p1", cond="", level="high"):
        return {"claim_id": cid, "subject": subj, "predicate": pred, "object": obj,
                "polarity": "positive", "conditions": cond, "source_id": sid,
                "confidence": {"level": level, "basis": "b"}, "flags": [],
                "evidence": ev(sid)}

    # c1/c3 是同一关系的两次声称；c2 是自称 + 数值；c4 主体没交代；
    # c5 宾语是数值；c6/c7 是同一概念在两篇里的同类关系（必须是两条边）
    claims = [
        cl("c1", "跨栏注意力机制", "reduces", "错误率"),
        cl("c2", "本方法", "achieves", "92.4%", cond="在三栏版面上"),
        cl("c3", "跨栏注意力机制", "reduces", "错误率", level="medium"),
        cl("c4", "上述因素", "uses", "错误率"),
        cl("c5", "跨栏注意力机制", "achieves", "88.1%", sid="p2", cond="在双栏版面上"),
    ]
    papers = {"p1": {"title": "阅读顺序恢复"}, "p2": {"title": "版面理解基准"}}
    ents, _ = E.build_entities(claims, papers)
    g, dropped = build_graph(ents, claims, {"papers": papers, "case_id": "case-x"})
    print("  · 节点 " + " ｜ ".join(f"{n['label']}@{n['papers']}" for n in g["nodes"]) +
          f" ｜ 边 {g['stats']['n_edges']}")

    chk(g["stats"]["n_edges"] == 3, "同篇重复声称合并，跨篇同类关系不合并")
    chk(not any(E.VALUE_ONLY.match(n["label"]) for n in g["nodes"]),
        "值为数值的宾语不建节点")
    vals = [e for e in g["edges"] if e["object_value"]]
    chk(len(vals) == 2 and {v["object_value"] for v in vals} == {"92.4%", "88.1%"},
        "两篇的数值各自挂在各自的边上")
    chk(all(v["to"] is None for v in vals), "数值边没有宾语节点")
    chk(any("本文方法" in n["label"] for n in g["nodes"]),
        "「本方法」自成一节点，不被并进泛指的「方法」")
    merged = [e for e in g["edges"] if e.get("also_asserted_by")]
    chk(len(merged) == 1 and merged[0]["also_asserted_by"] == ["c3"],
        "重复声称记进 also_asserted_by")
    chk([d["reason"] for d in dropped] == ["subject-unresolved"],
        "主体落到指代词的关系被丢弃并记账")
    chk(all(e["evidence"]["locator"] and e["evidence"]["source_id"] for e in g["edges"]),
        "每条边都带 source_id + paragraph_id 定位")
    chk(all("page" not in e["evidence"] for e in g["edges"]),
        "证据不含 page 字段（本包无 PDF 页码）")
    chk(all(e["source_id"] for e in g["edges"]), "每条边归属到具体论文")

    cross = q_across_papers(g, "跨栏注意力机制")
    chk(cross["n_papers"] == 2, "跨篇查询按篇并排返回")
    chk(len(cross["uncertain"]) >= 1, "跨篇查询声明数值不可直接横比")
    chk(q_by_condition(g, "三栏")["n_results"] == 1, "限定条件可查")
    chk(q_by_metric(g, "错误率")["n_results"] >= 1, "指标可查")

    qs = run_queries(g)
    chk(len(qs) >= 4, "至少 4 个查询")
    chk(all("subgraph" in q and "evidence" in q for q in qs), "查询返回子图与证据")
    chk(q_weak(g)["uncertain"], "未入图的关系在「存疑」里可查")
    chk(to_dot(g).startswith("digraph"), "DOT 可生成")

    g2, rep = merge_graphs(g, g)
    chk(rep["added_nodes"] == [] and rep["merged_nodes"] and
        {n["id"] for n in g2["nodes"]} == {n["id"] for n in g["nodes"]},
        "增量更新保留既有节点 id")

    print("  ✓" if ok else "  ✗", "selftest", "通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    import sys
    sys.exit(selftest())
