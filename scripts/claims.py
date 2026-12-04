#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
claims.py — 句子 → 可独立判断真假的科研断言（claim），纯标准库。

Nanopublication 的核心不是「把摘要塞进一个字段」，而是**拆到单条可判真假**。
所以这里做四件具体的事：

  拆得细  decompose()   复合句按并列/因果/转折拆开，每条只留一个主谓关系
  对得上  bind_evidence() 每条断言绑定最小充分片段，并带回页码/章节/句号
  读得懂  PREDICATES    谓词映射到受控词表（12 个关系类型），下游可直接聚合
  质量把关 check_claims() 过宽、缺限定、缺基线、主体缺失、自相矛盾逐条标

一条硬规矩：**抽不出主语的断言照样输出，但标 subject_inferred=true 并降置信度**。
悄悄把主语补成「本文」是最容易骗过评分、也最容易污染下游知识库的做法。
"""
from __future__ import annotations

import re

#: 受控谓词表。顺序即优先级：越靠前越具体，「本文提出…」应记 proposes 而不是 uses，
#: 「A 优于 B」应记 outperforms 而不是 reports。
PREDICATES: list[tuple[str, tuple[str, ...]]] = [
    ("proposes", ("提出了一种", "提出", "propose", "present a", "introduce a", "we present")),
    ("outperforms", ("优于", "超过", "高于", "胜过", "outperform", "surpass", "better than",
                     "exceeds", "outperforming")),
    ("reduces", ("降低", "减少", "下降", "削弱", "缓解", "reduce", "decrease", "lower",
                 "alleviate", "mitigate")),
    ("improves", ("提升", "提高", "改善", "增强", "改进", "improve", "enhance", "boost",
                  "increase")),
    ("achieves", ("达到", "仅为", "只有", "取得", "实现了", "实现", "achiev", "attain",
                  "reaches", "yields")),
    # 比较要排在 uses 前面：「低于基于图神经网络的方案」里也有「基于」，
    # 若按 uses 命中，主语会被抽成「低于」，整条关系方向就反了。
    ("compares", ("相比", "对比", "低于", "不如", "弱于", "差于", "落后于", "逊于",
                  "compared with", "compared to", "in contrast", "lower than")),
    ("causes", ("使得", "导致", "引起", "造成", "cause", "lead to", "leads to",
                "result in", "results in", "trigger", "使")),
    ("enables", ("使能", "支持", "有助于", "促进", "enable", "allow", "facilitate",
                 "permit")),
    ("requires", ("需要", "依赖", "要求", "require", "depend", "rely on", "relies on",
                  "necessitate")),
    ("fails", ("出错", "失效", "失败", "报错", "fails", "break down", "breaks down")),
    ("applies-to", ("适用于", "不适用", "适用", "applicable", "applies to", "valid for")),
    ("addresses", ("解决", "处理", "应对", "address", "tackle", "handle")),
    ("uses", ("采用", "使用", "基于", "利用", "借助", "use", "uses", "employ", "adopt",
              "based on", "leverage")),
    ("correlates", ("正相关", "负相关", "相关", "关联", "correlat", "associated with")),
    ("part-of", ("属于", "构成", "组成", "是…一部分", "part of", "consist of", "comprise")),
    ("reports", ("表明", "显示", "发现", "指出", "报告", "证明", "证实", "show", "shows",
                 "indicate", "indicates", "report", "reports", "find", "finds", "suggest",
                 "suggests", "demonstrate", "confirm")),
]
PRED_SET = {p for p, _ in PREDICATES}

#: 必须有宾语的谓词。缺宾语的二元关系是残句，宁可丢也不入库。
TRANSITIVE = {"proposes", "outperforms", "causes", "enables", "requires", "uses",
              "addresses", "applies-to", "correlates", "part-of", "compares"}
#: 可以不及物的谓词（「准确率下降」「效果提升」本身就是一个完整断言）。
INTRANSITIVE_OK = {"improves", "reduces", "achieves", "reports", "fails"}

#: 报告框架：只有「名词 + 报告动词」同时出现才剥。
#: 早先把动词写成可选，结果「本文方法在…」里的「本文」被当框架剥掉，
#: 主语只剩「方法在…」，看起来像残缺句——框架和主语是两回事。
REPORT_FRAME = re.compile(
    r"^(?:"
    r"(?:实验(?:结果)?|结果|研究(?:结果)?|数据|分析|本文|我们|该文|该研究|作者)"
    r"\s*(?:表明|显示|发现|指出|证明|证实|报告|提出)\s*(?:了|that|，|,)?"
    r"|(?:the\s+)?(?:results?|experiments?|study|authors?|paper|we|our\s+\w+)"
    r"\s+(?:show|shows|indicate|indicates|suggest|suggests|demonstrate|demonstrates|"
    r"find|finds|report|reports)\w*\s*(?:that)?"
    r")\s*", re.I)

#: 因果 / 并列 / 转折的连接词。拆句靠它们。
CAUSAL = ("因此", "所以", "从而", "进而", "于是", "由此", "therefore", "thus", "hence",
          "as a result", "consequently")
CONTRAST = ("但是", "然而", "但", "却", "however", "but", "nevertheless", "whereas")
PARALLEL = ("；", ";", "。", "|")
#: 逗号后的比较尾巴。「…准确率仅为 74.6%，低于基于图神经网络的方案」——
#: 前半给数值、后半给参照，不切开的话主语会变成整句话。
CMP_TAIL = ("低于", "高于", "优于", "不如", "弱于", "差于", "超过", "接近", "远低于")

#: 断言过宽的标志：全称量词 + 没有限定条件。
OVERBROAD = ("均", "所有", "全部", "普遍", "任何", "必然", "总是", "一律",
             "always", "all ", "every ", "any ", "universally", "invariably")
#: 有比较但没给基线或数值 → 证据强度不足。
VAGUE_COMPARE = ("显著", "大幅", "明显", "远高于", "远远", "significantly", "substantially",
                 "dramatically", "much ")
#: 弱断言标志，置信度降一档。
HEDGE = ("可能", "或许", "也许", "似乎", "大致", "约", "likely", "may", "might",
         "possibly", "probably", "appears to", "seems")
NEGATION = ("未", "不", "未", "无法", "没有", "难以", "缺乏", "not ", "no ", "fail",
            "cannot", "without", "unable")
CONDITION = re.compile(
    r"(?:在[^，。；]{2,40}?(?:上|中|下|里|时|内)"
    r"|当[^，。；]{2,30}?时"
    r"|(?:under|when|in the case of|for)\s+[^,.;]{3,50})", re.I)
#: 引用编号。断言文本里不该带 `[3]`，那是排版残留，不是内容。
CITE_MARK = re.compile(r"\s*\[\d+(?:\s*[,，\-–]\s*\d+)*\]")
UNIT = re.compile(r"\d+(?:\.\d+)?\s*(?:%|％|倍|个百分点|pp|ms|s\b|GB|MB|F1|BLEU|ROUGE)")

#: 主语尾部粘连的否定/副词。「该方法未提升…」里 `未` 属于谓词侧，
#: 不剥掉就会把主语抽成「该方法未」，两条本该冲突的断言永远撞不上。
SUBJ_TAIL = re.compile(r"(?:未|不曾|没有|并不|无法|难以|均|也|都|已|仍|尚|还|仅|只|却|则|就|才|"
                       r"略有|显著|大幅|明显|进一步|必须|须|应当|应|在|对|把|将|"
                       r"普遍|大多|往往|通常|基本|"
                       r"not|no|never)\s*$", re.I)
#: 主语开头的状语。剥掉之后主语为空，才会触发「承接前一子句主语」。
SUBJ_HEAD = re.compile(r"^(?:显著|大幅|明显|进一步|同时|此外|并且|而且|其中|而|且|也|都|"
                       r"仍|还|均|大大|略|稍|甚至|尤其|相比之下)\s*")
#: 只是限定条件、不是主语的开头（「在三栏数据集上达到 92.4%」）。
COND_SUBJECT = re.compile(r"^在[^，。；]{2,40}?(?:上|中|下|里|时|内)$")
#: 从句首剥出限定条件：「在双栏版面上，本方法的准确率下降」。
COND_PREFIX = re.compile(r"^(在[^，。；]{2,40}?(?:上|中|下|里|时|内))[，,]\s*")
#: 「使」在这些词里不是使役动词，别让它抢走谓词。
SHI_SKIP = ("使用", "使得", "促使", "即使", "假使", "驱使", "迫使", "以便", "以致")
#: 反向比较词。「A 低于 B」= B 更好，极性必须翻成 negative，
#: 否则同一条关系换个说法就变成「A 优于 B」。
LOWER_CUE = ("低于", "不如", "弱于", "差于", "落后于", "逊于", "lower than")
#: 量变短语。「失败率明显上升」的宾语不是「率明显上升」，而是没有宾语——
#: 变化量已经写在引文里，硬造一个宾语只会得到「率明显上升」这种假节点。
#: 只表程度、不表对象的宾语（「性能下降明显」里的「明显」）。
DEGREE_ONLY = re.compile(r"^(?:非常|十分|明显|显著|大幅|略|略微|稍|进一步|极大|远远|更|较|较多|较少)?$")
#: 宾语尾部的功能框架（「X 数据集进行训练」「ResNet-50 作为主干」）：
#: 框架是修饰，宾语是 X。
OBJ_TAIL_FRAME = re.compile(r"(?:，|,)?\s*(?:进行|用于|用作|作为|来|以)\s*[^，。；]{0,14}$")
#: 「使错误率降低了 37%」：宾语是「错误率」，37% 是效果量，不是宾语。
#: 把整截当成宾语，图谱里就会长出一个叫「错误率降低了 37%」的节点。
#: 「达到 89.2% 的准确率」：数值是效果量，宾语是指标本身。
#: 反过来的话，图谱里会出现「89.2% 的准确率」这种既不是指标也不是值的节点。
#: 纯数值宾语。「达到 88.1%」里 88.1% 是值，不是科研对象。
VALUE_STR = re.compile(r"^[\d\s.,%％\-–~±+]+$"
                       r"|^\d+(?:\.\d+)?\s*(?:个百分点|百分点|倍|pp|ms|秒|分)$")
VALUE_OF_OBJ = re.compile(r"^(?P<val>\d+(?:\.\d+)?\s*(?:%|％|个百分点|倍|pp))\s*的(?P<obj>.+)$")
EFFECT = re.compile(r"^(?P<obj>.{2,40}?)(?P<dir>降低|下降|减少|削减|提升|提高|增加|上升|改善)"
                    r"了?\s*(?P<val>\d+(?:\.\d+)?\s*(?:%|％|个百分点|倍|pp))$")
CHANGE_TAIL = re.compile(r"^[率量值幅]?(?:了|的)?(?:显著|大幅|明显|略微|进一步|均|也|持续)?"
                         r"(?:上升|下降|提高|降低|增加|减少|变差|变好|恶化|改善)")

#: 指代句：逗号后另起一句且以指代词开头，应当拆开（「…普遍出错，这一缺口尚未研究」）。
ANAPHOR = ("这", "该", "此", "其", "上述", "前者", "后者")


def _shi_index(text: str) -> int:
    """找使役动词「使」的位置，跳过「使用/使得/即使」这些假阳性。"""
    for m in re.finditer("使", text):
        i = m.start()
        if any(text[i:i + 2] == w for w in SHI_SKIP):
            continue
        return i
    return -1


def _find_predicate(text: str) -> tuple[str, int, str] | None:
    """返回 (受控谓词, 命中位置, 命中词)。按优先级找最具体的一个。"""
    low = text.lower()
    best = None
    for pred, cues in PREDICATES:
        for cue in cues:
            if cue == "使":
                # 「使用」里的「使」不是使役动词。不排掉它，整句会被判成因果关系，
                # 主语和宾语都被截断在「用」和「PubLayNet」之间。
                i = _shi_index(text)
                if i < 0:
                    continue
                best = best or (pred, i, cue)
                break
            i = text.find(cue)
            if i < 0 and cue.isascii():
                i = low.find(cue)
            if i >= 0:
                if best is None:
                    best = (pred, i, cue)
                break
        if best is not None and pred != "reports":
            break
    # 「引入跨栏注意力使错误率降低 37%」的主关系是 causes，不是 reduces。
    # 使 在前面就是使役结构，让 causes 顶掉后面的变化动词。
    if best is not None and best[0] != "causes":
        i_shi = _shi_index(text)
        if 0 <= i_shi < best[1]:
            return ("causes", i_shi, "使")
    return best


LEAD_CONN = re.compile(r"^(?:但是|但|然而|不过|并|而|同时|此外|并且|而且|因此|所以)\s*")


def _strip_lead(s: str) -> str:
    return re.sub(r"^[\s，,、：:；;]+", "", s).strip()


def _strip_tail(s: str) -> str:
    return re.sub(r"[\s。；;，,]+$", "", s).strip()


def _strip_cites(s: str) -> str:
    return CITE_MARK.sub("", s or "").strip()


def decompose(sent: str) -> list[tuple[str, str]]:
    """复合句拆解。返回 [(子句, 关系提示)]，关系提示用于标记拆解依据。

    只做四种有明确语言线索的拆解，不猜：
      因果  因此/从而/…   → 前半是前提，后半是结论
      并列  ；/;          → 各自独立
      续谓  逗号两侧各有一个谓词（「达到 92.4%，显著优于基线」）→ 拆成两条
      转折  但是/然而/…   → 各自独立，标为对比
    """
    s = sent.strip()
    if not s:
        return []
    for conn in CAUSAL:
        i = s.find(conn)
        if i > 6 and i < len(s) - 6:
            return [(_strip_tail(s[:i]), "causal-premise"),
                    (_strip_lead(s[i + len(conn):]), "causal-conclusion")]
    for sep in PARALLEL:
        if sep in s:
            parts = [_strip_tail(_strip_lead(p)) for p in s.split(sep)]
            parts = [p for p in parts if len(p) >= 8]
            if len(parts) >= 2:
                return [(p, "parallel") for p in parts]
    if "，" in s:
        head, _, tail = s.partition("，")
        if len(head) >= 8 and tail.strip().startswith(CMP_TAIL):
            return [(_strip_tail(head), "continuation"),
                    (_strip_lead(tail), "comparison")]
        parts = [_strip_tail(_strip_lead(p)) for p in s.split("，")]
        if 2 <= len(parts) <= 4 and all(len(p) >= 6 for p in parts) \
                and sum(1 for p in parts if _find_predicate(p)) >= 2:
            return [(p, "continuation") for p in parts]
        # 指代句：后半截以「这/该/此」开头，是独立的评价句，不该并进前半句的宾语
        if len(parts) == 2 and len(parts[0]) >= 10 and parts[1].startswith(ANAPHOR):
            return [(parts[0], "anaphor"), (parts[1], "anaphor")]
    for conn in CONTRAST:
        i = s.find(conn)
        if i > 6 and i < len(s) - 6:
            return [(_strip_tail(s[:i]), "parallel"),
                    (_strip_lead(s[i + len(conn):]), "contrast")]
    return [(s, "single")]


def clean_subject(s: str) -> str:
    """剥主语两端的状语与否定词，剥到稳定为止。

    「模型B在中文古籍子集上仅」这种形态不是主语的错，而是**剥离顺序**的错：
    先剥尾部时「仅」还夹在「…上仅」里，等限定条件被摘走后，「仅」又露在末尾。
    所以条件剥离之后必须再洗一次，否则主语会带着「仅」变成一个假实体。
    """
    s = LEAD_CONN.sub("", SUBJ_HEAD.sub("", s or ""))
    for _ in range(4):
        t = SUBJ_TAIL.sub("", s).strip("，,、：: ")
        if t == s:
            break
        s = t
    return s


def _polarity(clause: str, pos: int) -> str:
    head = clause[:pos]
    for w in NEGATION:
        if w in head:
            return "negative"
    return "positive"


def _confidence(clause: str, subject: str, obj: str, hedge: bool) -> tuple[str, str]:
    """置信度只看证据强度，不看句子长短——短句不等于弱证据。"""
    if not subject:
        return "low", "子句无显式主语，无法独立判断真假"
    if hedge:
        return "medium", "原文使用弱化表述（可能/或许/约），断言强度受限"
    if UNIT.search(clause) or re.search(r"\d", clause):
        return "high", "原文给出数值或明确量级，可直接核对"
    return "medium", "原文为定性陈述，无量化支持"


def to_claim(clause: str, hint: str, sent: dict, idx: int, case_id: str,
             offset: int = 0) -> dict | None:
    """一条子句 → 一条断言。抽不出谓词的子句直接丢弃（它多半是背景铺垫，不是断言）。

    offset 是子句在原句中的起始字符位置。写死成 0 会让「证据位置」在字符级别失真——
    别人按 offset 去原文截片段会截错，虽然 page/section/句指纹还是对的。
    """
    body = _strip_tail(clause.strip())
    if len(body) < 6:
        return None
    hit = _find_predicate(body)
    if hit is None:
        return None
    pred, pos, cue = hit
    raw_subject = _strip_lead(body[:pos])
    subject = _strip_lead(REPORT_FRAME.sub("", raw_subject)) or ""
    # 尾部状语/量词可能连着一串（「准确率可能略有」），要剥到稳定为止
    subject = clean_subject(subject)
    subject = _strip_cites(subject).strip("，,、：: ")
    raw_object = body[pos + len(cue):]
    obj = _strip_tail(re.sub(r"^(?:了|到|为|至|至到)\s*", "", raw_object.strip()))
    obj = _strip_cites(_strip_lead(obj)).strip("，,、：: ")

    cond = ""
    m = CONDITION.search(body)
    if m:
        cond = m.group(0).strip()
    # 「在双栏版面上，本方法的准确率下降」——句首条件从句要剥出去，别粘在主语上
    mp = COND_PREFIX.match(subject)
    if mp:
        cond = cond or mp.group(1)
        subject = subject[mp.end():]
    # 「在三栏数据集上达到 92.4%」——整截都是限定条件，不是主语
    if subject and COND_SUBJECT.match(subject):
        cond = cond or subject
        subject = ""
    # 主语中段还夹着限定条件（「现有工具在处理跨栏图表时」），摘出去，主语只留主体
    m3 = CONDITION.search(subject) if subject else None
    if m3:
        cond = cond or m3.group(0).strip()
        subject = clean_subject((subject[:m3.start()] + subject[m3.end():]))
    # 「A 与 B 正相关」：谓词在句末，主宾都在谓词左边，得单独拆
    if pred == "correlates" and not obj:
        m2 = re.match(r"^(.*?)[与和](.+)$", subject)
        if m2:
            subject = _strip_tail(m2.group(1))
            obj = _strip_tail(SUBJ_TAIL.sub("", m2.group(2)))
    quantity_change = False
    effect = None
    obj_value = ""
    if obj:
        m = VALUE_OF_OBJ.match(obj)
        if m:
            obj_value = m.group("val").strip()
            obj = m.group("obj").strip()
    if pred == "causes" and obj:
        m = EFFECT.match(obj)
        if m:
            obj = m.group("obj").strip()
            effect = {"direction": m.group("dir"), "value": m.group("val")}
    if obj:
        stripped = OBJ_TAIL_FRAME.sub("", obj).strip("，, ")
        if len(stripped) >= 2 and stripped != obj:
            obj = stripped
    if not obj_value and obj and VALUE_STR.match(obj):
        obj_value = obj.strip()
    if obj and DEGREE_ONLY.match(obj):
        quantity_change = True
        obj = ""
    if obj and CHANGE_TAIL.match(obj) and pred in INTRANSITIVE_OK:
        quantity_change = True     # 变化幅度写在引文里，不另造宾语节点
        obj = ""
    # 二元关系缺宾语 → 残句，不入库；一元断言允许宾语为空
    if not obj and pred in TRANSITIVE:
        return None
    # 「实验结果显示」这种纯报告框架既无宾语也无内容，不是断言，别污染统计
    if pred == "reports" and not obj and len(body) <= 14:
        return None

    subject_inferred = False
    if not subject:
        subject, subject_inferred = "", True

    hedge = any(w in body.lower() for w in HEDGE)
    level, basis = _confidence(body, subject, obj, hedge)
    if subject_inferred:
        level, basis = "low", "原文该子句无显式主语（承接上文），无法独立判断真假"

    polarity = _polarity(body, pos)
    if pred == "compares" and any(w in cue.lower() for w in LOWER_CUE):
        polarity = "negative"      # 「A 低于 B」是 B 更好，方向不能反

    return {
        "claim_id": f"{case_id}-c{idx:03d}",
        "assertion": body,
        "subject": subject,
        "predicate": pred,
        "object": obj,
        "quantity_change_in_quote": quantity_change,
        "effect": effect,
        "object_value": (effect or {}).get("value") or (obj_value or None),
        "polarity": polarity,
        "conditions": cond,
        "decomposition": hint,
        "evidence": {
            "quote": body,
            "sentence_id": sent["sid"],
            "section": sent["section"],
            "page": sent["page"],
            "char_offset_in_sentence": offset,
            "sentence_sha1": sent["sha1"],
        },
        "confidence": {"level": level, "basis": basis},
        "flags": [],
        "subject_inferred": subject_inferred,
        "predicate_cue": cue,
    }


def check_claims(claims: list[dict]) -> list[dict]:
    """质量检查：把「这条断言哪里不能信」写成机器可读的 flag。

    检查项对应题面的「质量检查」方向：断言过宽、证据不足、关系类型错误、
    主体混淆、来源缺失。每条 flag 都带可复现的判据，不写「质量不高」这种话。
    """
    for c in claims:
        f = c["flags"]
        body = c["assertion"]
        if any(w in body.lower() for w in OVERBROAD) and not c["conditions"]:
            f.append({"code": "overbroad",
                      "msg": "含全称量词但无限定条件，断言范围可能超出原文支持"})
        if any(w in body.lower() for w in VAGUE_COMPARE) and not UNIT.search(body):
            f.append({"code": "no-baseline",
                      "msg": "有比较性表述但未给基线或数值，无法核对幅度"})
        if not c["subject"]:
            f.append({"code": "subject-missing",
                      "msg": "子句无显式主语，主语需从上下文补全，否则主体易混淆"})
        elif c.get("subject_inherited"):
            f.append({"code": "subject-inherited",
                      "msg": "主语承接同一句的前一子句，非原文显式出现，核对时需回看整句"})
        if not c["object"] and c["predicate"] in TRANSITIVE:
            f.append({"code": "object-missing",
                      "msg": "二元谓词后无宾语，关系方向不完整"})
        if re.search(r"\[\d+\]", body):
            f.append({"code": "cite-marker-in-quote",
                      "msg": "证据原文带引用编号，已从主体/宾语剥离；片段本身保留原样以保真"})
        if len(body) > 220:
            f.append({"code": "evidence-not-minimal",
                      "msg": "证据片段超过 220 字，可能整段搬运而非最小充分片段"})
        c["flags"] = f
        if any(x["code"] in ("subject-missing", "object-missing") for x in f):
            c["confidence"]["level"] = "low"
    return claims


def find_conflicts(claims: list[dict]) -> list[dict]:
    """同一主体、同一谓词、极性相反 → 可能是材料内部冲突，也可能是主体混淆。"""
    bucket: dict[tuple[str, str], list[dict]] = {}
    for c in claims:
        if not c["subject"]:
            continue
        bucket.setdefault((c["subject"], c["predicate"]), []).append(c)
    out = []
    for (subj, pred), group in bucket.items():
        pols = {c["polarity"] for c in group}
        if len(pols) > 1:
            out.append({
                "code": "polarity-conflict",
                "subject": subj, "predicate": pred,
                "claim_ids": [c["claim_id"] for c in group],
                "msg": "同一主体同一谓词出现正反两种极性，需回原文确认是限定条件差异还是主体混淆",
            })
    return out


def dedupe(claims: list[dict]) -> tuple[list[dict], list[dict]]:
    """同一句被并列拆解时可能重复出同一条，按 (subject, predicate, object) 归一。"""
    seen: dict[str, dict] = {}
    kept: list[dict] = []
    merged: list[dict] = []
    for c in claims:
        key = re.sub(r"[^0-9a-z\u4e00-\u9fff]", "",
                     f"{c['subject']}|{c['predicate']}|{c['object']}".lower())
        if key and key in seen:
            seen[key]["merged_from"] = seen[key].get("merged_from", []) + [c["claim_id"]]
            merged.append({"kept": seen[key]["claim_id"], "dropped": c["claim_id"]})
            continue
        if key:
            seen[key] = c
        kept.append(c)
    # 重编号，保持连续
    for i, c in enumerate(kept, start=1):
        c["claim_id"] = re.sub(r"c\d{3}$", f"c{i:03d}", c["claim_id"])
    return kept, merged


#: 被丢掉的比较基准子句（「与 LayoutLMv3 相比」）。它本身不构成断言，
#: 但它是后一条断言的基线，丢了就会让「提高了 6.8 个百分点」变成无参照的数字。
BASELINE_CLAUSE = re.compile(r"^(?:与|和|跟|同)\s*([^，。；]{2,40}?)\s*(?:相比|对比|比较)?\s*$")


def build_claims(sents: list[dict], case_id: str) -> tuple[list[dict], list[dict]]:
    claims: list[dict] = []
    n = 0
    for s in sents:
        prev_subject = ""          # 只在同一句内承接，跨句不猜代词指向
        prev_baseline = ""
        added: list[dict] = []
        for clause, hint in decompose(s["text"]):
            n += 1
            off = s["text"].find(clause)
            c = to_claim(clause, hint, s, n, case_id, offset=max(0, off))
            if c is None:
                m = BASELINE_CLAUSE.match(clause.strip())
                if m:
                    prev_baseline = m.group(1).strip()
                continue
            if not c["subject"] and prev_subject:
                c["subject"] = prev_subject
                c["subject_inferred"] = False
                c["subject_inherited"] = True
                c["confidence"] = {
                    "level": "medium",
                    "basis": "主语承接同一句的前一子句，已回填并在 subject_inherited 标注",
                }
            elif c["subject"]:
                prev_subject = c["subject"]
            if prev_baseline and not c.get("baseline"):
                c["baseline"] = prev_baseline
            added.append(c)
        # 因果句只留下前提、结论因为抽不出谓词被丢了：
        # 标签得改回来，否则「causal-premise」会让人以为配对的那条在别处
        if added and all(c["decomposition"] == "causal-premise" for c in added):
            for c in added:
                c["decomposition"] = "single"
                c["flags"].append({
                    "code": "causal-pair-incomplete",
                    "msg": "原句为因果结构，但结论子句未抽到受控谓词，已按单句处理",
                })
        claims.extend(added)
    claims, merged = dedupe(claims)
    claims = check_claims(claims)
    return claims, merged


# --------------------------------------------------------------------------
# 自检
# --------------------------------------------------------------------------

SELFTEST = [
    ("本文方法在三栏 PDF 上的阅读顺序恢复准确率达到 92.4%，显著优于按坐标排序的基线。",
     {"predicate": "outperforms", "object_has": "基线"}),
    ("引入跨栏注意力机制使错误率降低了 37%，因此该机制值得推广。",
     {"decomposed": 2, "has_predicate": {"reduces", "causes", "achieves"}}),
    ("所有数据集上都取得了最好的效果。", {"flag": "overbroad"}),
]


def selftest() -> int:
    ok = True

    def chk(cond, label):
        nonlocal ok
        print(("  ✓ " if cond else "  ✗ ") + label)
        ok = ok and cond

    print("内置用例：")
    sent = {"sid": "s0001", "section": "Experiments", "page": 3, "sha1": "abc123",
            "text": SELFTEST[0][0]}
    cl, _ = build_claims([sent], "demo")
    print("  · " + " ｜ ".join(f"{c['subject']} -{c['predicate']}-> {c['object']}"
                               for c in cl))
    chk(len(cl) == 2, "「达到 92.4%，显著优于基线」按续谓拆成两条")
    c = [x for x in cl if x["predicate"] == "outperforms"][0]
    chk(c["predicate"] == "outperforms", "「优于」映射到 outperforms（优先级高于 reports）")
    chk("基线" in c["object"], "宾语落在谓词之后")
    chk(c.get("subject_inherited") is True, "后一子句主语承接前一子句并标注来源")
    chk(any(x["confidence"]["level"] == "high" for x in cl), "带数值 → high 置信度")
    chk(all(x["evidence"]["page"] == 3 and x["evidence"]["sentence_sha1"] == "abc123"
            for x in cl), "证据带回页码与句子指纹")

    parts = decompose(SELFTEST[1][0])
    chk(len(parts) == 2, "因果句拆成前提 + 结论两条")
    chk(parts[0][1] == "causal-premise" and parts[1][1] == "causal-conclusion",
        "拆解依据被记录")

    c2 = to_claim(SELFTEST[2][0], "single", sent, 2, "demo")
    c2 = check_claims([c2])[0]
    chk(any(f["code"] == "overbroad" for f in c2["flags"]), "全称量词无限定 → overbroad")

    long_s = "在中文科技文献的三栏版面条件下，本文方法的阅读顺序恢复准确率达到 92.4%。"
    c3 = check_claims([to_claim(long_s, "single", sent, 3, "demo")])[0]
    chk(c3["conditions"] != "", "限定条件被抽出来")
    chk(not any(f["code"] == "overbroad" for f in c3["flags"]), "有条件时不误报 overbroad")

    a = to_claim("该方法提升了准确率", "single", sent, 4, "demo")
    b = to_claim("该方法未提升准确率", "single", sent, 5, "demo")
    conf = find_conflicts([a, b])
    chk(len(conf) == 1, "同主体同谓词反极性 → 报冲突")

    print("  ✓" if ok else "  ✗", "selftest", "通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    import sys
    sys.exit(selftest())
