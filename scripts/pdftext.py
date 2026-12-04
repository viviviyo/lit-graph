#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pdftext.py — 把论文变成「带位置指纹的句子流」，纯标准库。

Nanopublication 的第一性要求是**每条断言都能回到原文**，所以这里不产出「笔记」，
只产出句子 + 它自己的坐标（第几页、哪一节、句内偏移、整串哈希）。

四级降级，保证镜像里没有 pymupdf 也能跑：
    1. pdftotext（poppler，-layout 保版面）
    2. pypdf
    3. 直接解压 FlateDecode 流，抽 Tj/TJ 字符串
    4. 输入本身是 .md/.txt/.docx 时直接读，不经过 PDF
一条都走不通时不抛异常，返回空列表并在 warnings 里说清楚缺什么。
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import sys
import zipfile
import zlib
from pathlib import Path

HEAD_NUM = re.compile(r"^\s*(\d{1,2}(?:\.\d{1,2})*)\s+([A-Z][^\n]{2,70})$")
HEAD_CAP = re.compile(r"^\s*((?:Abstract|Introduction|Related Work|Background|Method|Methods|"
                      r"Materials and Methods|Experiments?|Results?|Discussion|Conclusion|"
                      r"Conclusions|References|Acknowledg\w*|Evaluation|Limitations)\b[^\n]{0,40})$",
                      re.I)

#: 句子切分。中英文混排的论文两种标点都会出现，一起切。
SENT_SPLIT = re.compile(r"(?<=[。！？；])|(?<=[.])\s+(?=[A-Z\u4e00-\u9fff])|(?<=[!?])\s+")


def _pdftotext(pdf: Path) -> list[str] | None:
    exe = shutil.which("pdftotext")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "-layout", str(pdf), "-"], capture_output=True,
                             text=True, encoding="utf-8", errors="ignore", timeout=180)
        if out.returncode != 0 or not out.stdout.strip():
            return None
        return out.stdout.split("\f")
    except Exception:
        return None


def _pypdf(pdf: Path) -> list[str] | None:
    try:
        from pypdf import PdfReader  # noqa: WPS433
    except Exception:
        return None
    try:
        return [pg.extract_text() or "" for pg in PdfReader(str(pdf)).pages]
    except Exception:
        return None


def _raw_streams(pdf: Path) -> list[str] | None:
    try:
        data = pdf.read_bytes()
    except Exception:
        return None
    chunks: list[str] = []
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", data, re.S):
        raw = m.group(1)
        try:
            raw = zlib.decompress(raw)
        except Exception:
            continue
        parts = re.findall(rb"\((?:\\.|[^()\\])*\)", raw)
        if not parts:
            continue
        text = " ".join(p[1:-1].decode("latin-1", "ignore") for p in parts)
        if text.strip():
            chunks.append(text)
    return chunks or None


def _docx_text(path: Path) -> str:
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    try:
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml")
    except Exception:
        return ""
    import xml.etree.ElementTree as ET
    root = ET.fromstring(xml)
    return "\n\n".join("".join(t.text or "" for t in p.iter(f"{ns}t"))
                       for p in root.iter(f"{ns}p"))


def extract_pages(path: Path) -> tuple[list[str], str, list[str]]:
    """返回 (每页文本, 引擎名, 告警)。非 PDF 直接读文本，按「一页 = 8000 字」粗分。"""
    warnings: list[str] = []
    suf = path.suffix.lower()
    if suf in (".md", ".markdown", ".txt"):
        txt = path.read_text(encoding="utf-8", errors="ignore")
        return _paginate(txt), "plain-text", warnings
    if suf == ".docx":
        txt = _docx_text(path)
        return _paginate(txt), "docx", warnings
    for fn, name in ((_pdftotext, "pdftotext"), (_pypdf, "pypdf"), (_raw_streams, "raw-streams")):
        pages = fn(path)
        if pages and any(p.strip() for p in pages):
            return pages, name, warnings
    warnings.append("PDF 无法提取文本：可能是扫描件、加密或字体丢失，需要 OCR 或人工接管。")
    return [], "none", warnings


def _paginate(txt: str, per: int = 8000) -> list[str]:
    if not txt.strip():
        return []
    return [txt[i:i + per] for i in range(0, len(txt), per)]


def _clean(s: str) -> str:
    s = s.replace("\u00ad", "")
    s = re.sub(r"-\n(?=[a-z])", "", s)          # 断词连字符
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def sections_from_pages(pages: list[str]) -> list[dict]:
    """按「编号 + 标题」或常见章节名切分，锚点用真实页码。"""
    secs: list[dict] = []
    cur = {"heading": "前置（标题/摘要）", "page": 1, "lines": []}
    for pno, raw in enumerate(pages, start=1):
        for line in _clean(raw).split("\n"):
            s = line.strip()
            if not s:
                continue
            # Markdown 稿件的标题带 `##` 前缀，先剥掉再认章节，
            # 否则整篇会被判成「只有一节」，页码锚点也就废了。
            probe = re.sub(r"^#{1,6}\s*", "", s)
            m = HEAD_NUM.match(probe) or HEAD_CAP.match(probe)
            if m and len(probe) < 80:
                if cur["lines"]:
                    secs.append(cur)
                title = (m.group(2) if m.re is HEAD_NUM else m.group(1)).strip()
                cur = {"heading": title, "page": pno, "lines": []}
                continue
            cur["lines"].append(s)
    if cur["lines"]:
        secs.append(cur)
    return secs


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in SENT_SPLIT.split(text) if s.strip()]


def sentence_stream(path: Path) -> tuple[list[dict], dict, list[str]]:
    """核心产出：句子流 + 运行信息 + 告警。

    每个句子带：sid / section / page / para / text / offset / sha1。
    sha1 是「同一条证据」的稳定指纹，重复运行时不会漂移，下游去重靠它。
    """
    pages, engine, warnings = extract_pages(path)
    if not pages:
        return [], {"engine": engine, "n_pages": 0, "n_sections": 0, "n_sentences": 0}, warnings

    secs = sections_from_pages(pages)
    out: list[dict] = []
    offset = 0
    for si, sec in enumerate(secs, start=1):
        for pi, para in enumerate(sec["lines"], start=1):
            for sent in split_sentences(para):
                if len(sent) < 8:
                    continue
                out.append({
                    "sid": f"s{len(out) + 1:04d}",
                    "section": sec["heading"],
                    "section_index": si,
                    "page": sec["page"],
                    "para": pi,
                    "text": sent,
                    "offset": offset,
                    "sha1": hashlib.sha1(sent.encode("utf-8")).hexdigest()[:12],
                })
                offset += len(sent) + 1
    info = {"engine": engine, "n_pages": len(pages), "n_sections": len(secs),
            "n_sentences": len(out)}
    if len(secs) <= 1:
        warnings.append("未识别出章节标题，全部内容归入「前置」一节；"
                        "定位只能靠段落序号与句序。")
    return out, info, warnings


def doc_meta(path: Path, sents: list[dict]) -> dict:
    """从文本里捞标题/年份/DOI。捞不到就留空，绝不猜。"""
    head = " ".join(s["text"] for s in sents[:6]) if sents else ""
    title = ""
    for s in sents[:3]:
        t = s["text"].strip()
        if 12 <= len(t) <= 200 and not t.endswith("。"):
            title = t
            break
    doi = ""
    m = re.search(r"(10\.\d{4,9}/[^\s,;）)]+)", head)
    if m:
        doi = m.group(1).rstrip(".")
    year = ""
    m = re.search(r"\b(19|20)\d{2}\b", head)
    if m:
        year = m.group(0)
    return {"title": title or path.stem, "year": year, "doi": doi,
            "source_file": path.name}


def main(argv=None) -> int:
    """调试用：只看句子流与位置，不产出断言。"""
    import argparse
    import json
    ap = argparse.ArgumentParser(description="论文 → 带位置的句子流")
    ap.add_argument("paper")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--limit", type=int, default=20)
    a = ap.parse_args(argv)

    path = Path(a.paper)
    if not path.exists():
        print(f"✗ 找不到 {path}", file=sys.stderr)
        return 2
    sents, info, warns = sentence_stream(path)
    if a.json:
        print(json.dumps({"info": info, "warnings": warns, "sentences": sents[:a.limit]},
                         ensure_ascii=False, indent=2))
        return 0
    print(f"{path.name}：引擎 {info['engine']}｜{info['n_pages']} 页｜"
          f"{info['n_sections']} 节｜{info['n_sentences']} 句")
    for w in warns:
        print(f"  ⚠ {w}")
    for s in sents[:a.limit]:
        print(f"  [{s['sid']}] §{s['section']} p.{s['page']}  {s['text'][:70]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
