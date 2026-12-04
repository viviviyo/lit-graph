#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
material.py — 读「两篇论文的 JSON 材料」，不读 PDF，纯标准库。

这个模块的存在理由，是题面里那句话：

> 位置是组织方 JATS 段落 ID，不是实际 PDF 页码；本包无 PDF 页码，
> 不得把自建页面 1 称原 PDF 页。

所以整条链路里**没有 page 这个字段**。定位一律是
`source_id + paragraph_id + 原文短引`。宁可少一个字段，也不编一个页码。

第二个理由是同一段话里的一句：

> 根 DOI/title/authors 属于第一篇，不得套到第二篇。

材料包是「一份索引 + 两篇正文」的结构，索引根部挂着第一作者的 DOI 和标题。
天真地 `meta = json["doi"]` 会把第一篇的身份贴到两篇论文头上——这是本题
最容易犯、也最容易被评审一眼看穿的错。这里把 manifest 解析成**每篇一条**
记录，按 doi / 文件名角色 / 顺序 三级匹配，匹配不上就留空并记 uncertainty。

输入形态未知（三个固定案例的 JSON 结构未必一致），所以段落抽取写成
递归嗅探：只要有「像正文的字符串字段 + 像编号的字段」就收，
不从字段名硬编码推断结构。
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

#: 可能是正文的字段名（小写比较）
TEXT_KEYS = ("text", "content", "paragraph", "para", "raw", "sentence",
             "snippet", "abstract_text")
#: 「body」既可能是正文容器（JATS）也可能是正文字段，所以不在上表里，
#: 由 walk_paragraphs 的字面量分支按类型自行判断。
#: 可能是段落编号的字段名
ID_KEYS = ("paragraph_id", "para_id", "pid", "p_id", "id", "n", "num", "key",
           "xml_id", "eid")
#: 可能是章节名的字段名
SECTION_KEYS = ("section", "section_title", "section_name", "heading", "title",
                "part", "chapter")
#: 材料包里的角色词
ROLE_HINTS = (("primary", ("primary", "main", "original", "原文", "第一篇")),
              ("secondary", ("secondary", "new", "added", "新增", "第二篇")))

#: 这些键装的是元数据，不是正文。不排除的话，一篇论文根部的 doi 字符串
#: 会被当成一个「段落」，图谱里就多出一条以 DOI 为主体的边。
SKIP_KEYS = {"doi", "title", "license", "licence", "authors", "author", "note",
             "file", "filename", "path", "source_id", "role", "sha256", "hash",
             "url", "href", "version", "date", "year"}
MIN_PARA_CHARS = 12          # 短于此的「段落」多半是标题或字段值，不当正文
#: 这些是平台/案例自带的描述文件，不是论文正文。不排除的话，case.json 里的
#: 任务说明会被当成「第三篇论文」——它的字符串字段足够长，能骗过段落嗅探。
NOT_MATERIAL = {"case.json", "input.json", "task.json", "config.json",
                "challenge.json", "resources.yaml", "result.json", "graph.json",
                "queries.json", "alignment.json", "merge_report.json"}
SENT_END = re.compile(r"(?<=[。！？；!?;])\s*|(?<=[.])\s+(?=[A-Z\u4e00-\u9fff])")


def _sha1(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:12]


def looks_like_body(s: str) -> bool:
    """判断一个字符串是否像正文，而不是 DOI / 路径 / 哈希 / 文件名。"""
    t = (s or "").strip()
    if len(t) < MIN_PARA_CHARS:
        return False
    if DOI_RE.search(t) and len(t) < 80:
        return False
    if re.match(r"^https?://", t, re.I):
        return False
    if re.match(r"^[\w\-./]+\.(?:json|xml|pdf|md|txt|csv|yaml|yml)$", t, re.I):
        return False
    if re.match(r"^[0-9a-f]{16,64}$", t, re.I):
        return False
    if " " not in t and "，" not in t and "。" not in t and len(t) < 40:
        # 无空格无标点的短串：编号、路径、字段值，都不像正文
        return False
    return True


def _first_str(d: dict, keys: tuple[str, ...]) -> str:
    for k in keys:
        v = d.get(k)
        if isinstance(v, (str, int)) and str(v).strip():
            return str(v).strip()
    return ""


def _as_list(x) -> list:
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


# --------------------------------------------------------------------------
# 段落抽取：递归嗅探，不假设结构
# --------------------------------------------------------------------------

def walk_paragraphs(obj, section: str = "", path: str = "") -> list[dict]:
    """从任意 JSON 结构里抽出段落。返回 [{paragraph_id, section, text, path}]。

    两条规则：
    - 一个 dict 只要自己有正文字段，就当段落，不再往里递归（避免父子重复收录）；
    - 正文字段是**成串的列表**时（`{"paragraphs": ["...", "..."]}`），
      逐条展开，编号按序号补 `p0001`。
    """
    out: list[dict] = []
    if isinstance(obj, dict):
        sec = section
        for k in SECTION_KEYS:
            v = obj.get(k)
            if isinstance(v, str) and v.strip() and len(v) <= 80:
                sec = v.strip()
                break

        text = _first_str(obj, TEXT_KEYS)
        if text and looks_like_body(text):
            pid = _first_str(obj, ID_KEYS) or f"p{_sha1(path + text)[:6]}"
            out.append({"paragraph_id": pid, "section": sec, "text": text,
                        "path": path, "declared_id": bool(_first_str(obj, ID_KEYS))})
            return out

        for k, v in obj.items():
            if (k in TEXT_KEYS or k in ID_KEYS or k in SECTION_KEYS
                    or str(k).lower() in SKIP_KEYS):
                continue
            if isinstance(v, str):
                if looks_like_body(v):
                    out.append({"paragraph_id": f"p{_sha1(path + k + v)[:6]}",
                                "section": sec, "text": v, "path": f"{path}.{k}",
                                "declared_id": False})
                continue
            if isinstance(v, list) and v and all(isinstance(x, str) for x in v):
                for i, s in enumerate(v, start=1):
                    if looks_like_body(s):
                        out.append({"paragraph_id": f"p{i:04d}", "section": sec,
                                    "text": s, "path": f"{path}.{k}[{i}]",
                                    "declared_id": False})
                continue
            out.extend(walk_paragraphs(v, sec, f"{path}.{k}"))
    elif isinstance(obj, list):
        for i, v in enumerate(obj, start=1):
            out.extend(walk_paragraphs(v, section, f"{path}[{i}]"))
    return out


def dedupe_paragraphs(paras: list[dict]) -> tuple[list[dict], int]:
    """同一段正文在索引和正文文件里各出现一次时只留一条。

    判据是正文的 sha1：两篇论文正文完全相同，说明拿到的是同一份材料的两种
    包装，题面里「同篇多种格式不算跨篇证据」讲的正是这件事。
    """
    seen: dict[str, dict] = {}
    kept: list[dict] = []
    dup = 0
    for p in paras:
        k = _sha1(p["text"])
        if k in seen:
            dup += 1
            continue
        seen[k] = p
        kept.append(p)
    # 编号去重：不同段落的声明编号撞车时补后缀，保证 paragraph_id 唯一
    used: dict[str, int] = {}
    for p in kept:
        pid = p["paragraph_id"]
        if pid in used:
            used[pid] += 1
            p["paragraph_id"] = f"{pid}-{used[pid]}"
        else:
            used[pid] = 0
    return kept, dup


# --------------------------------------------------------------------------
# manifest：每篇论文一条身份记录
# --------------------------------------------------------------------------

DOI_RE = re.compile(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+")


def _collect_manifest_entries(obj, depth: int = 0) -> list[dict]:
    """在 manifest 里找「像一篇论文身份」的 dict：有 doi 或 title，且带哈希/许可/作者之一。"""
    out: list[dict] = []
    if depth > 6:
        return out
    if isinstance(obj, dict):
        doi = _first_str(obj, ("doi", "DOI", "paper_doi"))
        title = _first_str(obj, ("title", "paper_title", "name"))
        has_meta = any(k in obj for k in ("sha256", "hash", "license", "licence",
                                          "authors", "author", "source_id"))
        if (doi or title) and has_meta:
            out.append(obj)
            return out
        for v in obj.values():
            out.extend(_collect_manifest_entries(v, depth + 1))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_collect_manifest_entries(v, depth + 1))
    return out


def parse_manifest(raw: dict | list | None) -> list[dict]:
    entries = _collect_manifest_entries(raw) if raw is not None else []
    out, seen = [], set()
    for e in entries:
        doi = _first_str(e, ("doi", "DOI", "paper_doi"))
        if doi:
            m = DOI_RE.search(doi)
            if m:
                doi = m.group(0)
        authors = e.get("authors") or e.get("author") or []
        if isinstance(authors, list):
            authors = [a if isinstance(a, str) else _first_str(a, ("name", "full_name"))
                       for a in authors]
            authors = [a for a in authors if a]
        else:
            authors = [str(authors)]
        key = doi or _first_str(e, ("title", "paper_title", "name"))
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "source_id": _first_str(e, ("source_id", "id", "paper_id", "key")) or "",
            "doi": doi,
            "title": _first_str(e, ("title", "paper_title", "name")),
            "authors": authors,
            "license": _first_str(e, ("license", "licence", "rights")),
            "sha256": _first_str(e, ("sha256", "hash", "checksum", "file_hash")),
            "file": _first_str(e, ("file", "filename", "path", "material", "href")),
            "role": _first_str(e, ("role", "kind", "type", "order")),
        })
    return out


def _role_of(entry: dict, fname: str) -> str:
    blob = f"{entry.get('role', '')} {entry.get('file', '')} {fname}".lower()
    for role, cues in ROLE_HINTS:
        if any(c in blob for c in cues):
            return role
    return ""


def split_paper_units(data) -> list[dict]:
    """一个文件里塞了多篇论文时，按「自带 doi / source_id 的子树」切开。

    官方材料的形态未必如注释所写：很可能 `material.json` 本身就是
    `{"papers": [{doi, paragraphs}, {doi, paragraphs}]}`。整份当一个文件读，
    两篇会被合成同一个 source_id——那正好踩中「不同论文的来源不得混同」。
    """
    units: list[dict] = []

    def walk(obj, depth: int = 0):
        if isinstance(obj, dict):
            marked = (_first_str(obj, ("doi", "DOI", "paper_doi"))
                      or _first_str(obj, ("source_id", "paper_id")))
            if depth > 0 and marked:
                paras, _ = dedupe_paragraphs(walk_paragraphs(obj))
                if paras:
                    units.append({"meta": obj, "paras": paras})
                    return
            for v in obj.values():
                walk(v, depth + 1)
        elif isinstance(obj, list):
            for v in obj:
                walk(v, depth + 1)

    walk(data)
    return units


def _authors(ent: dict | None, data) -> list[str]:
    """作者：manifest > 正文根部 > front 里的 authors。列表与字符串都收。"""
    cands = []
    if ent:
        cands.append(ent.get("authors"))
    if isinstance(data, dict):
        cands += [data.get("authors"), data.get("author")]
        front = ((data.get("article") or {}).get("front") or {})
        if isinstance(front, dict):
            cands.append(front.get("authors") or front.get("author"))
    for c in cands:
        if isinstance(c, str) and c.strip():
            return [c.strip()]
        if isinstance(c, list):
            out = [x if isinstance(x, str) else _first_str(x, ("name", "full_name"))
                   for x in c]
            out = [x for x in out if x]
            if out:
                return out
    return []


def _paper_title(ent: dict | None, data) -> str:
    """标题的三级来源：manifest 记录 > 文件根部 > 文件里的 front/title。"""
    t = (ent or {}).get("title", "")
    if t or not isinstance(data, dict):
        return t
    t = _first_str(data, ("title", "paper_title", "name"))
    if t:
        return t
    front = (data.get("article") or {}).get("front") or {}
    return _first_str(front, ("title", "article-title")) if isinstance(front, dict) else ""


def load_corpus(indir: Path) -> dict:
    """读一个案例目录，返回 {papers: [...], uncertainty: [...], files: [...]}。"""
    uncertainty: list[str] = []
    files = sorted(p for p in indir.rglob("*") if p.is_file()
                   and p.suffix.lower() == ".json"
                   and p.name.lower() not in NOT_MATERIAL)
    manifest_raw, manifest_file = None, ""
    body_files: list[tuple[Path, dict]] = []
    for p in files:
        try:
            data = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            uncertainty.append(f"{p.name} 不是合法 JSON，已跳过")
            continue
        name = p.name.lower()
        if "manifest" in name or ("corpus" in name and manifest_raw is None):
            manifest_raw, manifest_file = data, p.name
            continue
        body_files.append((p, data))

    entries = parse_manifest(manifest_raw)

    # 正文文件：文件名里带 primary/secondary 的先定角色，其余按顺序补
    body_files.sort(key=lambda t: (0 if _role_of({}, t[0].name) == "primary" else
                                   1 if _role_of({}, t[0].name) == "secondary" else 2,
                                   t[0].name))

    # 先各自抽段落，再跨文件去重：material.json 这类汇总索引会把两篇正文
    # 再包一遍，如果当成第三篇，图谱里就会凭空多出一篇「论文」。
    raws = []
    for p, data in body_files:
        units = split_paper_units(data)
        if len(units) >= 2:
            uncertainty.append(f"{p.name} 内含 {len(units)} 篇各自带 DOI 的论文，已按来源切开")
            for i, u in enumerate(units, start=1):
                raws.append({"file": p, "data": u["meta"], "paras": u["paras"],
                             "suffix": f"u{i}"})
            continue
        paras, dup = dedupe_paragraphs(walk_paragraphs(data))
        if dup:
            uncertainty.append(f"{p.name} 内有 {dup} 段完全重复，已按正文指纹去重")
        raws.append({"file": p, "data": data, "paras": paras, "suffix": ""})

    seen_text: set[str] = set()
    kept: list[dict] = []
    for r in raws:
        if not r["paras"]:
            continue
        hashes = {_sha1(x["text"]) for x in r["paras"]}
        fresh = hashes - seen_text
        if seen_text and len(fresh) / max(1, len(hashes)) < 0.5:
            uncertainty.append(
                f"{r['file'].name} 的 {len(hashes) - len(fresh)}/{len(hashes)} 段与其它文件重复，"
                f"按汇总索引处理，不另算一篇论文")
            continue
        seen_text |= hashes
        kept.append(r)

    papers: list[dict] = []
    for idx, r in enumerate(kept):
        p, data, paras = r["file"], r["data"], r["paras"]
        tag = r.get("suffix") or ""
        fname = f"{p.name}#{tag}" if tag else p.name
        own_doi = _first_str(data, ("doi", "DOI")) if isinstance(data, dict) else ""
        role = _role_of({}, fname) or ("primary" if idx == 0 else "secondary")
        ent = None
        if own_doi:
            # 同一条 manifest 记录只能认领一个文件；汇总索引会重复同一 DOI，
            # 让第二个文件也认领它，就会出现两个 source_id 相同的「论文」
            ent = next((e for e in entries
                        if e["doi"] and e["doi"].lower() == own_doi.lower()
                        and "_used" not in e), None)
        if ent is None:
            ent = next((e for e in entries
                        if _role_of(e, fname) == role and "_used" not in e), None)
        if ent is not None:
            ent["_used"] = ent      # 标记已认领，一篇 manifest 只对应一个文件
        if ent is None and entries:
            # 顺序兜底：只在数量吻合时用，否则宁可留空
            free = [e for e in entries if "_used" not in e]
            if len(free) == len(kept) - idx:
                ent = free[0]
                ent["_used"] = ent
                uncertainty.append(f"{p.name} 未能按 doi 或角色匹配 manifest，"
                                   f"按剩余顺序认领「{ent.get('title', '')[:24]}」，此对应关系需人工确认")

        source_id = ((ent or {}).get("source_id")
                     or _first_str(data, ("source_id", "paper_id"))
                     or f"{role}-{_sha1(fname)[:6]}")
        own_doi2 = _first_str(data, ("doi", "DOI")) if isinstance(data, dict) else ""
        if ent is None and not own_doi2:
            uncertainty.append(f"{fname} 在 manifest 里找不到对应条目，也没有自带 DOI；"
                               f"该篇身份留空，不套用第一篇的")
        if ent and ent.get("sha256"):
            calc = hashlib.sha256(p.read_bytes()).hexdigest()
            if not calc.startswith(ent["sha256"][:12]):
                uncertainty.append(f"{p.name} 的 sha256 与 manifest 记录不一致，"
                                   f"可能材料已被替换，已按实际文件内容处理")

        papers.append({
            "source_id": source_id,
            "role": role,
            "file": fname,
            "doi": (ent or {}).get("doi", "") or _first_str(data, ("doi", "DOI")),
            "title": _paper_title(ent, data),
            "authors": _authors(ent, data),
            "license": ((ent or {}).get("license", "")
                        or _first_str(data, ("license", "licence")) if isinstance(data, dict)
                        else (ent or {}).get("license", "")),
            "sha256": (ent or {}).get("sha256", ""),
            "paragraphs": paras,
        })

    # 根级身份只属于第一篇：这是题面点名的坑，单独显式记一笔
    root_doi = _first_str(manifest_raw, ("doi", "DOI")) if isinstance(manifest_raw, dict) else ""
    if root_doi and len(papers) >= 2:
        first = papers[0]
        if not first["doi"]:
            first["doi"] = root_doi
            uncertainty.append(f"manifest 根级 DOI（{root_doi}）只回填给第一篇 {first['file']}，"
                               f"未套用到其余 {len(papers) - 1} 篇")
        else:
            uncertainty.append("manifest 根级 DOI 与第一篇自身的 DOI 一致，其余篇保持各自身份")

    if len(papers) < 2:
        uncertainty.append("只识别到 1 篇材料；题面要求两篇独立论文，"
                           "跨篇对齐部分将为空，结果需人工确认")
    return {"papers": papers, "uncertainty": uncertainty,
            "files": [p.name for p in files], "manifest_file": manifest_file}


# --------------------------------------------------------------------------
# 退化模式：输入不是 JSON 材料包时，直接读 PDF / Word / Markdown / 纯文本
# --------------------------------------------------------------------------

def load_fallback(indir: Path) -> dict:
    """没有 JSON 材料包时的退化路径。

    题面这种案例给的是结构化的两篇材料，但真实文献大多是 PDF。退化的代价写清楚：
    定位从「JATS 段落 ID」退到「文件 + 页内段落序号」，并且**照样不给 PDF 页码**——
    页码只在能确证时才有意义，这里只保证「回到这个文件的这一段」。
    """
    import pdftext as P

    uncertainty = ["输入里没有可解析的 JSON 材料包，已退化为文件直读模式："
                   "定位粒度从 JATS 段落 ID 降到「文件内段落序号」，请核对后再引用"]
    papers: list[dict] = []
    exts = (".pdf", ".md", ".markdown", ".txt", ".docx")
    files = sorted(p for p in indir.rglob("*") if p.is_file() and p.suffix.lower() in exts)
    for f in files:
        sents, info, warns = P.sentence_stream(f)
        uncertainty.extend(f"{f.name}：{w}" for w in warns)
        if not sents:
            uncertainty.append(f"{f.name} 读不出文本，已跳过")
            continue
        meta = P.doc_meta(f, sents)
        # 段落按「章节」归并，编号是顺序号而不是页码——把 PDF 页码写进
        # paragraph_id，等于换个字段名继续给页码，那正是题面禁止的。
        buckets: dict[str, list[str]] = {}
        for s in sents:
            key = (s.get("section") or "") + f"|{len(buckets):03d}"
            buckets.setdefault(key, []).append(s["text"])
        papers.append({
            "source_id": f"{f.stem[:16]}-{_sha1(f.name)[:4]}",
            "role": "primary" if not papers else "secondary",
            "file": f.name,
            "doi": meta.get("doi", ""),
            "title": meta.get("title", f.stem),
            "authors": [],
            "license": "",
            "sha256": "",
            "paragraphs": [{"paragraph_id": f"seg-{i:03d}",
                            "section": k.split("|")[0], "text": "".join(v)}
                           for i, (k, v) in enumerate(buckets.items(), start=1)],
        })
    return {"papers": papers, "uncertainty": uncertainty,
            "files": [p.name for p in files], "manifest_file": ""}


# --------------------------------------------------------------------------
# 段落 → 句子流
# --------------------------------------------------------------------------

def split_sents(text: str) -> list[str]:
    parts = [s.strip() for s in SENT_END.split(text or "") if s and s.strip()]
    return [p for p in parts if p]


def sentences(paper: dict) -> list[dict]:
    """每个句子带 source_id / paragraph_id / 句内偏移 / 句指纹。

    **没有 page。** 这个包是无页码的 JATS 段落材料，编一个 page=1 会直接
    违反题面的定位要求。
    """
    out: list[dict] = []
    order = 0
    for para in paper["paragraphs"]:
        cursor = 0
        for s in split_sents(para["text"]):
            idx = para["text"].find(s, cursor)
            cursor = idx + len(s) if idx >= 0 else cursor
            order += 1
            out.append({
                "sid": f"{paper['source_id']}-s{order:04d}",
                "source_id": paper["source_id"],
                "paragraph_id": para["paragraph_id"],
                "section": para.get("section", ""),
                "page": None,                     # 本包无 PDF 页码，字段保留但为空
                "text": s,
                "char_offset_in_paragraph": max(0, idx),
                "sha1": _sha1(s),
                "order": order,
            })
    return out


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
    # 1) 三种常见包装都要能抽出段落
    a = walk_paragraphs({"paragraphs": [{"id": "P1", "text": "这是一段足够长的正文，用来测试抽取。"}]})
    chk(len(a) == 1 and a[0]["paragraph_id"] == "P1" and a[0]["declared_id"],
        "显式 {id, text} 段落被识别，编号取原文 id")

    b = walk_paragraphs({"body": {"sec1": ["第一段足够长的正文内容在这里。",
                                          "第二段足够长的正文内容在这里。"]}})
    chk(len(b) == 2 and b[0]["paragraph_id"] == "p0001", "字符串列表展开为多段")

    c = walk_paragraphs({"data": {"article": {"sections": [
        {"title": "引言", "content": "引言部分的正文，长度足够被当作段落。"}]}}})
    chk(len(c) == 1 and c[0]["section"] == "引言", "章节名从最近的 title 继承")

    d = walk_paragraphs({"x": "太短"})
    chk(d == [], "过短的字符串不当正文")

    # 2) 去重
    dup, n = dedupe_paragraphs([
        {"paragraph_id": "P1", "section": "", "text": "完全一样的正文段落内容。"},
        {"paragraph_id": "P2", "section": "", "text": "完全一样的正文段落内容。"},
        {"paragraph_id": "P1", "section": "", "text": "另一段不同的正文内容。"},
    ])
    chk(len(dup) == 2 and n == 1, "同文异号按正文指纹去重")
    chk(len({p["paragraph_id"] for p in dup}) == 2, "编号撞车时自动改号，保持唯一")

    # 3) manifest：两篇各有身份，根级 doi 不串
    man = {"doi": "10.1000/root.first", "title": "根级标题",
           "papers": [{"doi": "10.1000/a.1", "title": "甲文", "authors": ["张三"],
                       "license": "CC-BY-4.0", "sha256": "aa", "role": "primary"},
                      {"doi": "10.1000/b.2", "title": "乙文", "authors": ["李四"],
                       "license": "CC-BY-4.0", "sha256": "bb", "role": "secondary"}]}
    ents = parse_manifest(man)
    chk(len(ents) == 2 and ents[0]["doi"] == "10.1000/a.1", "manifest 拆成每篇一条身份记录")
    chk(ents[1]["title"] == "乙文" and ents[1]["authors"] == ["李四"], "第二篇拿自己的标题与作者")
    e2 = next(e for e in ents if e["doi"] == "10.1000/b.2")
    chk(e2["doi"] != "10.1000/root.first", "根级 DOI 没有盖到第二篇")

    # 4) 句子流：有 source_id / paragraph_id，没有 page
    paper = {"source_id": "primary-abc", "paragraphs": [
        {"paragraph_id": "P1", "section": "方法", "text": "第一句。第二句更长一些。"}]}
    ss = sentences(paper)
    chk(len(ss) == 2 and ss[0]["paragraph_id"] == "P1", "句子继承段落编号")
    chk(all(s["page"] is None for s in ss), "句子不带页码（本包无 PDF 页码）")
    chk(all(s["source_id"] == "primary-abc" for s in ss), "句子带来源 source_id")
    chk(len({s["sid"] for s in ss}) == 2, "句子编号唯一")

    print("  ✓" if ok else "  ✗", "selftest", "通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    import sys
    sys.exit(selftest())
