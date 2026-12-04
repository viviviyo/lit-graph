#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
entities.py — 实体抽取、类型判定、别名归一、跨篇对齐，纯标准库。

图谱最贵的两个错误方向相反、代价一样：**重复节点**让同一个对象被统计两次，
**错误合并**让两个对象被永久混为一谈。本题的材料是两篇**独立论文**，
于是第三个坑冒出来：把两篇里同名的通用术语当成同一个东西。

题面把这条写得很硬：

> 相同通用方法/材料术语不代表两篇使用了相同物理样品、模型实例、数据集或实验条件。

所以节点分两层：

- **概念节点**（concept）跨篇共享：`跨栏注意力机制` 在两篇里都是同一个概念，
  合成一个节点，mention 里各自带 `source_id`，谁说的、在哪段，一目了然；
- **实例节点**（paper-scoped）篇内唯一：「模型B」「数据集A」这类带编号的对象，
  在两篇里是两个不同的东西，id 里带来源前缀，永远不合并，并单独记
  `same-name-different-object`，说明「同名不等于同一物」。

合并判据三级，每级留依据；拿不准一律不合并。id 由**规范名**派生，
所以同一篇论文跑两次，节点编号完全一致——这是增量更新能成立的前提。
"""
from __future__ import annotations

import hashlib
import re

#: 实体类型。顺序即优先级：指标要先于任务判，否则「阅读顺序恢复准确率」
#: 会因为含「恢复」被误判成任务。
ENT_TYPES: list[tuple[str, tuple[str, ...]]] = [
    ("METRIC", ("准确率", "精确率", "召回率", "错误率", "f1", "延迟", "吞吐", "耗时",
                "速度", "准确度", "性能", "accuracy", "precision", "recall", "latency",
                "throughput", "bleu", "rouge", "auc", "loss")),
    ("DATA", ("数据集", "语料库", "语料", "样本集", "测试集", "标杆", "dataset", "corpus",
              "benchmark")),
    ("SYSTEM", ("系统", "平台", "工具", "工具箱", "system", "platform", "toolkit", "pipeline")),
    ("METHOD", ("方法", "模型", "机制", "算法", "网络", "框架", "基线", "策略", "模块",
                "method", "model", "mechanism", "algorithm", "network", "framework",
                "baseline", "module", "attention", "注意力", "transformer", "bert", "gpt",
                "lstm", "cnn", "gnn")),
    ("TASK", ("任务", "识别", "检测", "解析", "分类", "翻译", "抽取", "恢复", "生成",
              "分割", "标注", "排序", "问答", "task", "recognition", "detection",
              "parsing", "classification", "translation", "extraction", "generation")),
    ("CONCEPT", ()),
]

#: 实体名前缀/后缀的噪声。不清掉会让「本文方法」和「方法」变成两个节点。
#: 名词化动词。「引入跨栏注意力机制」在论文里指的是「跨栏注意力机制」，
#: 动词留在节点名上会让同一个对象在不同句子里长出好几个节点。
LEAD_VERB = re.compile(r"^(?:引入|采用|使用|利用|借助|提出|构建|建立|设计|开发|"
                       r"结合|通过|基于|针对|面向|加入|增加|删除|替换)\s*")
LEAD_NOISE = re.compile(r"^(?:本文|该文|该研究|该作者|我们|本研究|此项|这项|该|本|其|"
                        r"the|this|our|we)\s*", re.I)
TAIL_NOISE = re.compile(r"(?:的|了|着|地|得)\s*$")
#: 全称（缩写） / 缩写（全称）
ABBR_BRACKET = re.compile(r"^(?P<full>[^（(]{2,60})[（(]\s*(?P<inside>[^)）]{1,60})[)）]$")
ABBR_BRACKET_REV = re.compile(r"^(?P<abbr>[A-Za-z][\w\-]{1,15})\s*[（(](?P<full>[^)）]{2,60})[)）]$")

#: 合并判据的置信度，写进 merge_evidence 供复核。
MERGE_RULES = {
    "same-normalized": ("同一来源内规范化后完全一致（去空格、标点、大小写）", 1.0),
    "abbr-full": ("缩写与全称对应（括号标注或首字母拼合）", 0.9),
    "substring-same-type": ("同类型且一方包含另一方（短名 ≥4 字，长度比 ≥0.6）", 0.7),
    "cross-paper-concept": ("跨篇规范化名完全一致，按共享概念对齐但结论不合并", 1.0),
}

#: 指代词。「上述因素」「这一现象」指的是上文某个东西，但它本身不是实体。
#: 把它建成节点，图谱里就多出一个谁都能连上去的空壳，度数还很高。
ANAPHOR = re.compile(r"^(?:上述|前述|上文|前文|这一|这些|这个|那些|其中|它们?|此|该|其|"
                     r"such\b|this\b|these\b|those\b|it\b)", re.I)

#: 自称。「本方法」指这篇文章自己的贡献，不是泛指的「方法」。
SELF_REF = re.compile(r"^(?:本文(?:的)?(?:方法|模型|系统|框架|工作|研究)?|本方法|本研究|"
                      r"本系统|本框架|该模型|该方法|该系统|提出的方法|我们提出|"
                      r"our\s+method|the\s+proposed\s+\w+)", re.I)
#: 自称词后面还跟着实质名词，就不是自称，而是「本方法的 X」——仍指 X。
SELF_TAIL = re.compile(r"^(?:的)?(?:方法|模型|系统|框架|研究|工作|思路|方案|结果|性能)?$")

#: 带编号的实例名：「模型B」「数据集A」「方案二」。
#: 这类名字在两篇论文里几乎必然指两个不同的东西，必须篇内唯一。
INSTANCE = re.compile(r"(?:数据集|语料|样本|模型|系统|平台|方案|组|版本|变体|"
                      r"dataset|model|system|setting)\s*[-_#]?\s*[A-Za-z0-9一二三四五六七八九十]{1,3}\s*$",
                      re.I)

VALUE_ONLY = re.compile(r"^[\d\s.,%％\-–~±+]+$"
                        r"|^\d+(?:\.\d+)?\s*(?:个百分点|百分点|倍|pp|ms|秒|分)$")


def norm(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"[\s　]+", "", s)
    s = re.sub(r"[，,。；;：:、·\-—_（）()\[\]【】\"'“”‘’]", "", s)
    return s


def clean_name(s: str) -> str:
    """把「本方法的阅读顺序恢复准确率」收敛成「阅读顺序恢复准确率」。"""
    s = (s or "").strip().strip("，,。；;：:、 ")
    for _ in range(2):
        t = LEAD_VERB.sub("", LEAD_NOISE.sub("", s))
        if t == s:
            break
        s = t
    # 「A 的 B」取 B：论文里的核心对象通常在「的」后面
    if "的" in s:
        tail = s.split("的")[-1].strip()
        if len(tail) >= 3:
            s = tail
    for _ in range(3):
        new = TAIL_NOISE.sub("", s)
        if new == s:
            break
        s = new
    return s.strip("，,。；;：:、 ")


def split_abbr(name: str) -> tuple[str, list[str]]:
    """从「跨栏注意力（cross-column attention, CCA）」里拆出全称与缩写候选。"""
    m = ABBR_BRACKET.match(name)
    if m:
        # 括号里通常写「cross-column attention, CCA」：取最后一个拉丁词当缩写
        tokens = re.findall(r"[A-Za-z][\w\-]{1,15}", m.group("inside"))
        abbr = [tokens[-1]] if tokens else []
        return m.group("full").strip(), abbr
    m = ABBR_BRACKET_REV.match(name)
    if m:
        return m.group("full").strip(), [m.group("abbr")]
    return name, []


def type_of(name: str) -> tuple[str, float, str]:
    """按线索词判类型。返回 (类型, 置信度, 依据线索)；无线索则 CONCEPT。"""
    low = (name or "").lower()
    for etype, cues in ENT_TYPES:
        for cue in cues:
            if cue in low:
                return etype, 0.85, f"含类型线索词「{cue}」"
    if re.search(r"\d+(?:\.\d+)?\s*(?:%|％)", name or ""):
        return "METRIC", 0.6, "以百分比数值呈现，按指标处理"
    return "CONCEPT", 0.5, "无线索词，按概念处理"


def ent_id(canonical: str, source_id: str = "") -> str:
    """id 由**规范名**（+ 实例节点的来源）派生。

    先过 `clean_name`，否则「本方法的X」和「X」会拿到两个 id。
    """
    key = norm(clean_name(canonical))
    if source_id:
        key = f"{source_id}|{key}"
    return "ent-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]


def is_anaphor(name: str) -> bool:
    return bool(ANAPHOR.match((name or "").strip()))


def is_self_ref(name: str) -> bool:
    """「本方法」是自称；「本方法的错误率」不是，它指错误率。"""
    n = (name or "").strip()
    m = SELF_REF.match(n)
    if not m:
        return False
    return bool(SELF_TAIL.match(n[m.end():].strip()))


def is_instance_name(name: str) -> bool:
    return bool(INSTANCE.search((name or "").strip()))


def self_label(meta: dict | None) -> str:
    title = (meta or {}).get("title", "") or ""
    title = re.sub(r"^#+\s*", "", title).strip()
    title = re.sub(r"[（(][^)）]{0,40}[)）]\s*$", "", title).strip()
    if "：" in title or ":" in title:
        title = re.split(r"[：:]", title)[-1].strip() or title
    short = title[:24] if title else "未命名论文"
    return f"{short}·本文方法"


def _paper_of(claim: dict) -> str:
    return (claim.get("source_id")
            or (claim.get("evidence") or {}).get("source_id")
            or "unlabeled")


def build_entities(claims: list[dict], papers: dict | None = None) -> tuple[list[dict], list[dict]]:
    """从断言的 subject/object 抽实体并归并。返回 (实体列表, 合并日志)。

    `papers` 是 {source_id: {"title": ...}}，用来给「本方法」这类自称定位到
    具体是哪篇论文的方法——两篇论文各有自己的「本方法」，绝不能合成一个。

    纯数值（「92.4%」）不当实体：它是值，不是科研对象。这类值挂到边的
    `object_value` 上，避免图谱里长出一堆一次性数字节点。
    """
    papers = papers or {}
    raw: list[dict] = []
    for c in claims:
        sid = _paper_of(c)
        ev = c.get("evidence") or {}
        for role in ("subject", "object"):
            name = (c.get(role) or "").strip()
            if len(name) < 2 or VALUE_ONLY.match(name):
                continue
            self_ref = is_self_ref(name)
            if not self_ref and is_anaphor(name):
                # 指代词不入图。关系会在 build_graph 里以 subject-unresolved
                # 记进 dropped：宁可缺一条边，也不指错一个对象。
                continue
            meta = papers.get(sid) or {}
            core = clean_name(self_label(meta) if self_ref else name)
            if len(core) < 2:
                continue
            full, abbrs = split_abbr(core)
            # 自称与带编号的实例都篇内唯一
            scoped = self_ref or is_instance_name(full)
            raw.append({
                "name": name, "core": clean_name(full),
                "abbrs": [a.lower() for a in abbrs], "is_self": self_ref,
                "source_id": sid, "scoped": scoped,
                "claim": c["claim_id"], "role": role, "evidence": ev,
            })

    # ---- 第一级：规范化后同名（概念节点跨篇，实例节点限篇内） ----
    groups: dict[str, dict] = {}
    logs: list[dict] = []
    for r in raw:
        key = norm(r["core"]) + (f"|{r['source_id']}" if r["scoped"] else "")
        g = groups.get(key)
        if g is None:
            etype, conf, why = type_of(r["core"])
            groups[key] = g = {
                "id": ent_id(r["core"], r["source_id"] if r["scoped"] else ""),
                "label": r["core"], "type": etype,
                "type_confidence": conf, "type_basis": why,
                "aliases": {r["name"]}, "abbrs": set(r["abbrs"]),
                "norm_key": norm(r["core"]), "is_self": r["is_self"],
                "paper_scoped": r["scoped"],
                "scope": r["source_id"] if r["scoped"] else None,
                "papers": {r["source_id"]},
                "mentions": [],
            }
        else:
            g["is_self"] = g.get("is_self") or r["is_self"]
            g["papers"].add(r["source_id"])
            if r["name"] not in g["aliases"]:
                g["aliases"].add(r["name"])
                if len(g["papers"]) == 1:
                    logs.append({"rule": "same-normalized",
                                 "confidence": MERGE_RULES["same-normalized"][1],
                                 "kept": g["label"], "merged": r["name"],
                                 "why": MERGE_RULES["same-normalized"][0]})
            g["abbrs"].update(r["abbrs"])
        g["mentions"].append({
            "claim_id": r["claim"], "role": r["role"], "surface": r["name"],
            "source_id": r["source_id"],
            "paragraph_id": r["evidence"].get("paragraph_id", ""),
            "section": r["evidence"].get("section", ""),
            "quote": r["evidence"].get("quote", ""),
            "sentence_id": r["evidence"].get("sentence_id", ""),
            "sentence_sha1": r["evidence"].get("sentence_sha1", ""),
        })

    ents = list(groups.values())
    ents, more = _merge_abbrev(ents)
    logs.extend(more)
    ents, more = _merge_substring(ents)
    logs.extend(more)

    for e in ents:
        e["aliases"] = sorted(e["aliases"])
        e["abbrs"] = sorted(e["abbrs"])
        e["papers"] = sorted(e["papers"])
        e["n_mentions"] = len(e["mentions"])
        e["n_papers"] = len(e["papers"])
        e["degree"] = 0
    return ents, logs


def _can_merge(a: dict, b: dict) -> bool:
    """实例节点只在同一来源内可合并；概念节点可跨篇合并。"""
    if a["paper_scoped"] != b["paper_scoped"]:
        return False
    if a["paper_scoped"]:
        return a["scope"] == b["scope"]
    return True


def _do_merge(host: dict, loser: dict, rule: str, why: str, abbr: str = "") -> None:
    host["aliases"] = sorted(set(host["aliases"]) | set(loser["aliases"]))
    host["mentions"] += loser["mentions"]
    host["papers"] |= loser["papers"]
    if abbr:
        host["abbrs"] = sorted(set(host["abbrs"]) | set(loser["abbrs"]) | {abbr})
    else:
        host["abbrs"] = sorted(set(host["abbrs"]) | set(loser["abbrs"]))
    host["is_self"] = host.get("is_self") or loser.get("is_self")
    host["n_mentions"] = len(host["mentions"])
    host["n_papers"] = len(host["papers"])


def _merge_abbrev(ents: list[dict]) -> tuple[list[dict], list[dict]]:
    """第二级：全称与缩写对应。只认括号标注或西文首字母拼合，不猜中文缩写。"""
    logs: list[dict] = []
    by_key = {e["norm_key"]: e for e in ents}
    dead: set[str] = set()
    for e in ents:
        if e["norm_key"] in dead:
            continue
        for ab in list(e["abbrs"]):
            cand = by_key.get(norm(ab))
            if not cand or cand is e or cand["norm_key"] in dead:
                continue
            if not _can_merge(e, cand):
                logs.append({"rule": "scope-rejected", "confidence": 0.0,
                             "kept": e["label"], "merged": cand["label"],
                             "why": "缩写一致但分属两篇论文的实例，拒绝跨篇合并"})
                continue
            if cand["type"] != e["type"]:
                # 缩写本身判不出类型时按「概念」处理，这不是真实冲突，
                # 让全称的类型覆盖它；只有双方都判出了具体类型才算冲突。
                if cand["type"] == "CONCEPT" and cand["type_confidence"] <= 0.5:
                    cand["type"] = e["type"]
                    cand["type_confidence"] = e["type_confidence"]
                    cand["type_basis"] = f"随全称「{e['label']}」判定"
                else:
                    logs.append({"rule": "type-conflict", "confidence": 0.0,
                                 "kept": e["label"], "merged": cand["label"],
                                 "why": f"缩写一致但类型不同（{e['type']} vs {cand['type']}），拒绝合并"})
                    continue
            _do_merge(e, cand, "abbr-full", MERGE_RULES["abbr-full"][0], abbr=ab)
            dead.add(cand["norm_key"])
            logs.append({"rule": "abbr-full", "confidence": MERGE_RULES["abbr-full"][1],
                         "kept": e["label"], "merged": cand["label"],
                         "why": MERGE_RULES["abbr-full"][0]})
    return [e for e in ents if e["norm_key"] not in dead], logs


def _merge_substring(ents: list[dict]) -> tuple[list[dict], list[dict]]:
    """第三级：同类型且一方包含另一方。

    这一级最容易误合并（「识别」包含于「表格识别」），所以设了三道闸：
    类型必须相同、短名 ≥4 字、长度比 ≥0.6。超出这个范围的一律只记录不合并。
    """
    logs: list[dict] = []
    ents = sorted(ents, key=lambda e: -len(e["label"]))
    kept: list[dict] = []
    for e in ents:
        host = None
        for k in kept:
            if k["type"] != e["type"] or not _can_merge(k, e):
                continue
            a, b = norm(e["label"]), norm(k["label"])
            short, long_ = (a, b) if len(a) <= len(b) else (b, a)
            if short not in long_:
                continue
            if len(short) < 4:
                logs.append({"rule": "substring-rejected", "confidence": 0.0,
                             "kept": k["label"], "merged": e["label"],
                             "why": f"短名仅 {len(short)} 字（<4），粒度过粗，不合并"})
                continue
            if len(short) / max(1, len(long_)) < 0.6:
                logs.append({"rule": "substring-rejected", "confidence": 0.0,
                             "kept": k["label"], "merged": e["label"],
                             "why": f"包含关系但长度比 {len(short) / len(long_):.2f} < 0.6，疑似不同粒度，不合并"})
                continue
            host = k
            break
        if host is None:
            kept.append(e)
            continue
        _do_merge(host, e, "substring-same-type", MERGE_RULES["substring-same-type"][0])
        logs.append({"rule": "substring-same-type", "confidence": MERGE_RULES["substring-same-type"][1],
                     "kept": host["label"], "merged": e["label"],
                     "why": MERGE_RULES["substring-same-type"][0]})
    for e in kept:
        e["aliases"] = sorted(e["aliases"])
        e["n_mentions"] = len(e["mentions"])
        e["n_papers"] = len(e["papers"])
    return kept, logs


def align(ents: list[dict]) -> tuple[list[dict], list[dict]]:
    """跨篇对齐账：哪些节点是共享概念，哪些同名但绝不能合并。

    题面要求「记录跨篇候选同一概念的合并依据与不得合并的冲突/不同对象；
    不能强迫每个别名都合并」。这里产出两份清单，各自带依据。
    """
    shared, conflicts = [], []
    by_label: dict[str, list[dict]] = {}
    for e in ents:
        if e.get("paper_scoped"):
            by_label.setdefault(norm(e["label"]), []).append(e)
        elif e["n_papers"] > 1:
            shared.append({
                "node": e["id"], "label": e["label"], "type": e["type"],
                "papers": e["papers"],
                "rule": "cross-paper-concept",
                "confidence": MERGE_RULES["cross-paper-concept"][1],
                "basis": "两篇的规范名完全一致",
                "note": "只对齐「概念」，不合并结论：两篇的条件、样本与数值仍各自挂在"
                        "本篇的边上，任何一条边都只属于一篇论文",
            })
    for label, group in by_label.items():
        if len(group) < 2:
            continue
        conflicts.append({
            "label": group[0]["label"],
            "nodes": [{"id": g["id"], "scope": g["scope"]} for g in group],
            "rule": "same-name-different-object",
            "confidence": 1.0,
            "basis": f"带编号的实例名「{group[0]['label']}」在两篇里分别是两个对象",
            "why": "通用术语相同不代表同一物理样品 / 模型实例 / 数据集 / 实验条件，"
                   "故按篇分列，不合并",
        })
    return shared, conflicts


def resolve(ents: list[dict], name: str, source_id: str = "") -> dict | None:
    """把断言里的一个名称映射回实体节点。

    三道顺序，各有理由：

    1. **自称先判**。`clean_name("本方法")` 会剥成「方法」，拿这个 key 查表必然
       落空，于是「本方法 achieves 92.4%」这条最核心的关系会被当成
       `subject-unresolved` 丢掉。而且两篇各有自己的「本方法」，必须按来源挑。
    2. **篇内实例优先**。同一个「模型B」在两篇里是两个节点，按 `source_id` 挑。
    3. **再按规范名 / 别名**做概念级匹配。
    """
    if is_self_ref(name):
        for e in ents:
            if e.get("is_self") and (not source_id or source_id in e["papers"]):
                return e
    # 断言里的名称可能带缩写括号（「引入X（cross-column attention, CCA）」），
    # 建库时按全称建节点，所以查表也要走同一套拆分，否则永远对不上。
    full, _ = split_abbr(clean_name(name))
    key = norm(full)
    if not key:
        return None
    if source_id:
        for e in ents:
            if e.get("paper_scoped") and e["scope"] == source_id and e["norm_key"] == key:
                return e
    for e in ents:
        if e.get("paper_scoped"):
            continue
        if e["norm_key"] == key:
            return e
        if key in {norm(a) for a in e["aliases"]}:
            return e
    return None


# --------------------------------------------------------------------------
# 自检
# --------------------------------------------------------------------------

def selftest() -> int:
    ok = True

    def chk(c, label):
        nonlocal ok
        print(("  ✓ " if c else "  ✗ ") + label)
        ok = ok and c

    def cl(cid, subj, obj, sid="p1"):
        return {"claim_id": cid, "subject": subj, "object": obj, "source_id": sid,
                "evidence": {"quote": "q", "paragraph_id": "P1", "section": "S",
                             "sentence_id": f"{sid}-s1", "sentence_sha1": "x"}}

    print("内置用例：")
    claims = [
        cl("c1", "本方法的阅读顺序恢复准确率", "92.4%"),
        cl("c2", "阅读顺序恢复准确率", "跨栏注意力机制"),
    ]
    ents, logs = build_entities(claims)
    labels = [e["label"] for e in ents]
    print("  · " + " ｜ ".join(f"{e['label']}[{e['type']}]" for e in ents))
    chk("阅读顺序恢复准确率" in labels, "「本方法的X」被收敛为「X」")
    chk(len([e for e in ents if e["label"] == "阅读顺序恢复准确率"]) == 1,
        "同一对象不产生重复节点")
    metric = next(e for e in ents if e["label"] == "阅读顺序恢复准确率")
    chk(metric["type"] == "METRIC", "含「准确率」判为 METRIC（优先于 TASK）")
    chk(len(metric["mentions"]) == 2, "两次提及都记到同一节点")
    chk(metric["id"] == ent_id("阅读顺序恢复准确率"), "id 由规范名派生，可复现")
    chk(ent_id("阅读顺序恢复准确率") == ent_id("本方法的阅读顺序恢复准确率"),
        "规范化忽略前缀差异")
    chk(metric["mentions"][0]["paragraph_id"] == "P1"
        and metric["mentions"][0]["source_id"] == "p1", "mention 带来源与段落号")

    e2, _ = build_entities([
        cl("c3", "跨栏注意力（CCA）", "错误率"),
        cl("c4", "CCA", "错误率"),
    ])
    chk(len([x for x in e2 if "注意力" in x["label"] or x["label"] == "CCA"]) <= 1,
        "缩写与全称合并为一个节点")

    e3, logs3 = build_entities([
        cl("c5", "表格识别", "准确率"),
        cl("c6", "识别", "准确率"),
    ])
    chk(any(x["rule"] == "substring-rejected" for x in logs3),
        "长度比不足的包含关系被拒绝合并")

    e4, _ = build_entities([cl("c7", "本方法", "错误率")],
                           {"p1": {"title": "阅读顺序恢复"}})
    chk(any("本文方法" in x["label"] for x in e4),
        "「本方法」独立成节点，不并入泛指的「方法」")
    chk(resolve(e4, "本方法", "p1") is not None, "resolve 能把自称映射回该节点")
    chk(not is_self_ref("本方法的错误率"), "「本方法的 X」不是自称，仍指 X")

    e5, _ = build_entities([cl("c8", "上述因素", "错误率")])
    chk(not any("上述" in x["label"] for x in e5), "指代词不建成实体节点")

    # 跨篇：概念共享、实例分列
    e6, _ = build_entities([
        cl("c9", "跨栏注意力机制", "错误率", "p1"),
        cl("c10", "跨栏注意力机制", "准确率", "p2"),
        cl("c11", "模型B", "准确率", "p1"),
        cl("c12", "模型B", "准确率", "p2"),
    ])
    concept = next(x for x in e6 if x["label"] == "跨栏注意力机制")
    chk(concept["n_papers"] == 2 and not concept["paper_scoped"],
        "同一概念跨篇合成一个节点")
    inst = [x for x in e6 if x["label"] == "模型B"]
    chk(len(inst) == 2 and all(x["paper_scoped"] for x in inst),
        "带编号的实例按篇分列，不跨篇合并")
    chk(len({x["id"] for x in inst}) == 2, "同名实例的 id 不同，不会互相覆盖")
    chk(resolve(e6, "模型B", "p2")["scope"] == "p2", "同名实例按来源解析")

    shared, conflicts = align(e6)
    chk(any(x["label"] == "跨栏注意力机制" for x in shared)
        and all("不合并结论" in x["note"] for x in shared),
        "跨篇共享概念单列，并注明不合并结论")
    chk(len(conflicts) == 1 and conflicts[0]["label"] == "模型B",
        "同名不同物单独记账")

    print("  ✓" if ok else "  ✗", "selftest", "通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    import sys
    sys.exit(selftest())
