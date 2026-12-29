#!/usr/bin/env python3
"""
Daily Literature Pipeline for Bee Biology, Bee Products, and Social Insects.
- Stage 1 (Fresh Online): Papers published online in the last ~24-48h (covering yesterday 08:30 to today 08:30 CST)
  from CNS & sub-journals + JCR Q1 journals across Bee Biology, Bee Products, and Social Insects.
  Strictly validates publication_date so old papers never leak into the fresh feed.
- Stage 2 (CNS Bee Classics Backfill): If fewer than daily_min_papers (10) fresh papers exist,
  backfills unseen high-impact Bee papers previously published in CNS & sub-journals.
- Strict Deduplication: Tracks both normalized DOI and normalized title in data/seen_dois.json.
- Author Lineage: Fetches verified h-index, citations, and top-cited works from OpenAlex Author API.
- Summarization: Google Gemini API (default gemini-3.5-flash-lite) or OpenAI / OpenAI-compatible API.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config" / "journals_and_keywords.json"
DATA_DIR = ROOT_DIR / "data"
ARCHIVE_INDEX_PATH = DATA_DIR / "seen_dois.json"

OPENALEX_BASE = "https://api.openalex.org"
PUBMED_ESEARCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
PUBMED_EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"

USER_AGENT = "BeeLitDaily/1.2 (https://github.com/; mailto:research-digest@example.com)"
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": USER_AGENT})


def load_config() -> Dict[str, Any]:
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_seen_registry() -> Dict[str, Any]:
    """
    Supports both legacy flat {doi: date} format and upgraded {"dois": {...}, "titles": {...}} format.
    """
    if not ARCHIVE_INDEX_PATH.exists():
        return {"dois": {}, "titles": {}}
    raw = json.loads(ARCHIVE_INDEX_PATH.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "dois" in raw and isinstance(raw["dois"], dict):
        raw.setdefault("titles", {})
        return raw
    # Upgrade legacy flat dict
    return {"dois": raw if isinstance(raw, dict) else {}, "titles": {}}


def save_seen_registry(registry: Dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with ARCHIVE_INDEX_PATH.open("w", encoding="utf-8") as f:
        json.dump(registry, f, ensure_ascii=False, indent=2)


def normalize_doi(doi: Optional[str]) -> str:
    if not doi:
        return ""
    doi = doi.strip().lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if doi.startswith(prefix):
            doi = doi[len(prefix):]
    return doi.strip()


def normalize_title(title: Optional[str]) -> str:
    if not title:
        return ""
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def normalize_journal_name(name: Optional[str]) -> str:
    if not name:
        return ""
    return re.sub(r"\s+", " ", name.strip()).lower()


def is_seen(doi: str, title: str, registry: Dict[str, Any], batch_dois: Set[str], batch_titles: Set[str]) -> bool:
    norm_t = normalize_title(title)
    if doi and (doi in registry["dois"] or doi in batch_dois):
        return True
    if norm_t and (norm_t in registry["titles"] or norm_t in batch_titles):
        return True
    return False


def parse_iso_date(date_str: Optional[str]) -> Optional[dt.date]:
    if not date_str:
        return None
    try:
        return dt.date.fromisoformat(date_str[:10])
    except ValueError:
        return None


def reconstruct_abstract(inverted_index: Optional[Dict[str, List[int]]]) -> str:
    if not inverted_index:
        return ""
    words: List[Tuple[int, str]] = []
    for word, positions in inverted_index.items():
        for pos in positions:
            words.append((pos, word))
    words.sort(key=lambda x: x[0])
    return " ".join(w for _, w in words)


def safe_get_json(url: str, params: Optional[Dict[str, Any]] = None, retries: int = 3) -> Optional[Dict[str, Any]]:
    for attempt in range(retries):
        try:
            resp = SESSION.get(url, params=params, timeout=30)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 ** attempt)
                continue
            return None
        except requests.RequestException:
            time.sleep(2 ** attempt)
    return None


def classify_journal(
    journal_name: str,
    source_metrics: Dict[str, Any],
    cfg: Dict[str, Any],
) -> Tuple[Optional[str], int]:
    norm = normalize_journal_name(journal_name)
    if not norm:
        return None, 0

    for excl in cfg.get("excluded_journal_keywords", []):
        if excl.lower() in norm:
            return None, 0

    cns_set = {normalize_journal_name(j) for j in cfg.get("cns_journals", [])}
    if norm in cns_set:
        return "CNS及子刊", 40

    q1_set = {normalize_journal_name(j) for j in cfg.get("q1_whitelist_journals", [])}
    if norm in q1_set:
        return "JCR 1区", 30

    citedness = float(source_metrics.get("2yr_mean_citedness") or 0)
    h_index = int(source_metrics.get("h_index") or 0)
    if citedness >= cfg.get("min_journal_2yr_citedness", 3.8) and h_index >= cfg.get("min_journal_h_index", 55):
        return "JCR 1区 (指标达标)", 24

    return None, 0


def is_cns_journal(journal_name: str, cfg: Dict[str, Any]) -> bool:
    norm = normalize_journal_name(journal_name)
    cns_set = {normalize_journal_name(j) for j in cfg.get("cns_journals", [])}
    return norm in cns_set


def fetch_source_metrics(source_id: str, cache: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    if not source_id:
        return {}
    short_id = source_id.rstrip("/").split("/")[-1]
    if short_id in cache:
        return cache[short_id]
    data = safe_get_json(f"{OPENALEX_BASE}/sources/{short_id}")
    metrics = {}
    if data:
        summary = data.get("summary_stats") or {}
        metrics = {
            "2yr_mean_citedness": summary.get("2yr_mean_citedness", 0),
            "h_index": summary.get("h_index", 0),
            "works_count": data.get("works_count", 0),
        }
    cache[short_id] = metrics
    time.sleep(0.12)
    return metrics


def match_categories(title: str, abstract: str, cfg: Dict[str, Any]) -> List[str]:
    text = f"{title} {abstract}".lower()
    matched = []
    for cat_key, cat_info in cfg["categories"].items():
        for kw in cat_info["match_keywords"]:
            if kw.lower() in text:
                matched.append(cat_key)
                break
    return matched


def is_bee_related(title: str, abstract: str, cfg: Dict[str, Any]) -> bool:
    text = f"{title} {abstract}".lower()
    return any(kw.lower() in text for kw in cfg.get("cns_bee_required_keywords", []))


def is_excluded_title(title: str, cfg: Dict[str, Any]) -> bool:
    t = title.lower()
    return any(bad.lower() in t for bad in cfg.get("excluded_title_keywords", []))


def extract_authorships(w: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], str]:
    authorships = w.get("authorships") or []
    first_author = None
    corr_author = None
    all_author_names = []

    for idx, a in enumerate(authorships):
        author_obj = a.get("author") or {}
        name = author_obj.get("display_name") or ""
        aid = author_obj.get("id") or ""
        insts = [i.get("display_name") for i in (a.get("institutions") or []) if i.get("display_name")]
        entry = {"name": name, "openalex_id": aid, "institution": insts[0] if insts else ""}
        if name:
            all_author_names.append(name)
        if idx == 0:
            first_author = entry
        if a.get("is_corresponding"):
            corr_author = entry

    if not corr_author and authorships:
        last_a = authorships[-1]
        author_obj = last_a.get("author") or {}
        insts = [i.get("display_name") for i in (last_a.get("institutions") or []) if i.get("display_name")]
        corr_author = {
            "name": author_obj.get("display_name") or "",
            "openalex_id": author_obj.get("id") or "",
            "institution": insts[0] if insts else "",
        }

    preview = ", ".join(all_author_names[:6]) + (" et al." if len(all_author_names) > 6 else "")
    return first_author, corr_author, preview


def build_candidate_from_openalex(
    w: Dict[str, Any],
    cfg: Dict[str, Any],
    source_cache: Dict[str, Dict[str, Any]],
    min_pub_date: Optional[dt.date],
    pick_type: str,
    source_api: str,
    cns_only: bool = False,
) -> Optional[Dict[str, Any]]:
    title = (w.get("title") or "").strip()
    if not title or is_excluded_title(title, cfg):
        return None
    doi = normalize_doi(w.get("doi"))
    if not doi:
        return None

    pub_date_str = w.get("publication_date") or ""
    pub_date_obj = parse_iso_date(pub_date_str)
    if min_pub_date is not None:
        if not pub_date_obj or pub_date_obj < min_pub_date:
            return None

    primary_loc = w.get("primary_location") or {}
    source = primary_loc.get("source") or {}
    journal_name = source.get("display_name") or ""
    source_id = source.get("id") or ""
    if not journal_name:
        return None

    if cns_only:
        if not is_cns_journal(journal_name, cfg):
            return None
        tier_label, tier_score = "CNS及子刊", 40
        metrics = {}
    else:
        norm_j = normalize_journal_name(journal_name)
        if any(excl.lower() in norm_j for excl in cfg.get("excluded_journal_keywords", [])):
            return None
        cns_set = {normalize_journal_name(j) for j in cfg.get("cns_journals", [])}
        q1_set = {normalize_journal_name(j) for j in cfg.get("q1_whitelist_journals", [])}
        metrics = {}
        if norm_j not in cns_set and norm_j not in q1_set:
            metrics = fetch_source_metrics(source_id, source_cache)
        tier_label, tier_score = classify_journal(journal_name, metrics, cfg)
        if not tier_label:
            return None

    abstract = reconstruct_abstract(w.get("abstract_inverted_index"))
    if len(abstract) < 120:
        return None

    if cns_only and not is_bee_related(title, abstract, cfg):
        return None

    matched_cats = match_categories(title, abstract, cfg)
    if not matched_cats:
        if cns_only:
            matched_cats = ["bee_biology"]
        else:
            return None

    first_author, corr_author, authors_preview = extract_authorships(w)
    cited_by = int(w.get("cited_by_count") or 0)
    score = tier_score + len(matched_cats) * 8 + min(cited_by, 20)

    return {
        "doi": doi,
        "url": f"https://doi.org/{doi}",
        "title": title,
        "abstract": abstract,
        "journal": journal_name,
        "journal_tier": tier_label,
        "journal_2yr_citedness": round(float(metrics.get("2yr_mean_citedness") or 0), 2),
        "publication_date": pub_date_str,
        "cited_by_count": cited_by,
        "categories": matched_cats,
        "score": score,
        "first_author": first_author,
        "corresponding_author": corr_author,
        "authors_preview": authors_preview,
        "source_api": source_api,
        "pick_type": pick_type,
        "pick_label": "🆕 今日最新上线" if pick_type == "fresh" else "🏛️ CNS 经典蜂学回顾",
    }


def fetch_fresh_candidates(
    bj_today: dt.date,
    fresh_window_days: int,
    cfg: Dict[str, Any],
    source_cache: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Fetch genuinely fresh papers published online within [bj_today - fresh_window_days, bj_today].
    Covers yesterday 08:30 -> today 08:30 CST plus cross-timezone indexing buffer,
    while strictly rejecting any paper whose publication_date is older than min_pub_date.
    """
    min_pub_date = bj_today - dt.timedelta(days=fresh_window_days)
    from_date_str = min_pub_date.isoformat()
    candidates: Dict[str, Dict[str, Any]] = {}

    # 1. OpenAlex (by publication_date and created_date)
    for cat_info in cfg["categories"].values():
        for query in cat_info["openalex_queries"]:
            params = {
                "search": query,
                "filter": f"from_publication_date:{from_date_str},type:article|review,has_abstract:true",
                "sort": "publication_date:desc",
                "per-page": 50,
            }
            data = safe_get_json(f"{OPENALEX_BASE}/works", params=params)
            if not data:
                continue
            for w in data.get("results", []):
                cand = build_candidate_from_openalex(
                    w, cfg, source_cache, min_pub_date=min_pub_date,
                    pick_type="fresh", source_api="OpenAlex", cns_only=False,
                )
                if cand and (cand["doi"] not in candidates or cand["score"] > candidates[cand["doi"]]["score"]):
                    candidates[cand["doi"]] = cand
            time.sleep(0.15)

    # 2. PubMed supplement (strictly enforcing OpenAlex publication_date >= min_pub_date)
    extra_dois: List[str] = []
    mindate = from_date_str.replace("-", "/")
    maxdate = bj_today.strftime("%Y/%m/%d")

    for cat_info in cfg["categories"].values():
        params = {
            "db": "pubmed",
            "term": cat_info["pubmed_query"],
            "datetype": "edat",  # Entrez date (when it went online in PubMed)
            "mindate": mindate,
            "maxdate": maxdate,
            "retmax": 25,
            "retmode": "json",
            "sort": "pub+date",
        }
        res = safe_get_json(PUBMED_ESEARCH, params=params)
        if not res:
            continue
        pmids = res.get("esearchresult", {}).get("idlist", [])
        if not pmids:
            continue
        try:
            xml_resp = SESSION.get(
                PUBMED_EFETCH,
                params={"db": "pubmed", "id": ",".join(pmids), "retmode": "xml"},
                timeout=30,
            )
            if xml_resp.status_code != 200:
                continue
            root = ET.fromstring(xml_resp.text)
            for article in root.findall(".//PubmedArticle"):
                for aid in article.findall(".//ArticleId"):
                    if aid.attrib.get("IdType") == "doi" and aid.text:
                        d = normalize_doi(aid.text)
                        if d and d not in candidates and d not in extra_dois:
                            extra_dois.append(d)
        except Exception:
            continue
        time.sleep(0.35)

    for doi in extra_dois[:30]:
        w = safe_get_json(f"{OPENALEX_BASE}/works/https://doi.org/{doi}")
        if not w:
            continue
        # Strictly require publication_date >= min_pub_date so old re-indexed PubMed records NEVER slip in!
        cand = build_candidate_from_openalex(
            w, cfg, source_cache, min_pub_date=min_pub_date,
            pick_type="fresh", source_api="PubMed+OpenAlex", cns_only=False,
        )
        if cand:
            candidates[cand["doi"]] = cand
        time.sleep(0.12)

    return list(candidates.values())


def fetch_cns_bee_backfill(
    needed: int,
    cfg: Dict[str, Any],
    registry: Dict[str, Any],
    batch_dois: Set[str],
    batch_titles: Set[str],
    source_cache: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    When fresh papers < daily_min_papers, backfill unseen bee papers previously published in CNS & sub-journals.
    Pages through OpenAlex (sorted by cited_by_count desc, then publication_date desc) so we never run out
    and never repeat a previously pushed paper.
    """
    if needed <= 0:
        return []

    collected: List[Dict[str, Any]] = []
    queries = cfg.get("cns_bee_backfill_queries") or ["\"honey bee\" OR \"Apis mellifera\" OR \"bumblebee\""]

    # Alternate between recent CNS bee papers and high-impact classic CNS bee papers
    sort_modes = ["publication_date:desc", "cited_by_count:desc"]
    for sort_mode in sort_modes:
        if len(collected) >= needed:
            break
        for page in range(1, 6):
            if len(collected) >= needed:
                break
            for query in queries:
                if len(collected) >= needed:
                    break
                params = {
                    "search": query,
                    "filter": "type:article|review,has_abstract:true",
                    "sort": sort_mode,
                    "per-page": 50,
                    "page": page,
                }
                data = safe_get_json(f"{OPENALEX_BASE}/works", params=params)
                if not data or not data.get("results"):
                    continue
                for w in data["results"]:
                    if len(collected) >= needed:
                        break
                    cand = build_candidate_from_openalex(
                        w, cfg, source_cache, min_pub_date=None,
                        pick_type="cns_classic", source_api="OpenAlex-CNS", cns_only=True,
                    )
                    if not cand:
                        continue
                    if is_seen(cand["doi"], cand["title"], registry, batch_dois, batch_titles):
                        continue
                    collected.append(cand)
                    batch_dois.add(cand["doi"])
                    batch_titles.add(normalize_title(cand["title"]))
                time.sleep(0.15)

    return collected


def enrich_author_profile(author: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not author or not author.get("openalex_id"):
        return {
            "name": (author or {}).get("name", "未知"),
            "institution": (author or {}).get("institution", ""),
            "works_count": 0,
            "cited_by_count": 0,
            "h_index": 0,
            "is_established": False,
            "top_works": [],
        }

    short_id = author["openalex_id"].rstrip("/").split("/")[-1]
    data = safe_get_json(f"{OPENALEX_BASE}/authors/{short_id}")
    if not data:
        return {
            "name": author.get("name", "未知"),
            "institution": author.get("institution", ""),
            "works_count": 0,
            "cited_by_count": 0,
            "h_index": 0,
            "is_established": False,
            "top_works": [],
        }

    summary = data.get("summary_stats") or {}
    works_count = int(data.get("works_count") or 0)
    cited_by_count = int(data.get("cited_by_count") or 0)
    h_index = int(summary.get("h_index") or 0)
    is_established = h_index >= 12 or works_count >= 25 or cited_by_count >= 800

    top_works: List[Dict[str, Any]] = []
    if is_established:
        works_data = safe_get_json(
            f"{OPENALEX_BASE}/works",
            params={
                "filter": f"author.id:{short_id}",
                "sort": "cited_by_count:desc",
                "per-page": 5,
            },
        )
        if works_data:
            for w in works_data.get("results", []):
                src = (w.get("primary_location") or {}).get("source") or {}
                top_works.append({
                    "title": w.get("title") or "",
                    "year": w.get("publication_year"),
                    "journal": src.get("display_name") or "",
                    "cited_by_count": w.get("cited_by_count") or 0,
                })
        time.sleep(0.12)

    inst = author.get("institution") or ""
    if not inst:
        last_insts = data.get("last_known_institutions") or []
        if last_insts:
            inst = last_insts[0].get("display_name") or ""

    return {
        "name": data.get("display_name") or author.get("name", "未知"),
        "institution": inst,
        "works_count": works_count,
        "cited_by_count": cited_by_count,
        "h_index": h_index,
        "is_established": is_established,
        "top_works": top_works,
    }


def call_llm_json(prompt: str) -> Optional[Dict[str, Any]]:
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()

    if gemini_key:
        model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.25,
                "responseMimeType": "application/json",
            },
        }
        for attempt in range(3):
            try:
                resp = requests.post(url, json=payload, timeout=60)
                if resp.status_code == 200:
                    text = resp.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
                    if text.startswith("```"):
                        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()
                    return json.loads(text)
                if resp.status_code in (429, 500, 502, 503, 504):
                    wait_sec = 5 * (attempt + 1)
                    print(f"[WARN] Gemini API returned {resp.status_code}, retrying in {wait_sec}s...", file=sys.stderr)
                    time.sleep(wait_sec)
                    continue
                print(f"[WARN] Gemini API returned {resp.status_code}: {resp.text[:300]}", file=sys.stderr)
                break
            except Exception as e:
                print(f"[WARN] Gemini API error: {e}", file=sys.stderr)
                time.sleep(3)

    if openai_key:
        base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        model = os.environ.get("OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
        url = f"{base_url}/chat/completions"
        headers = {"Authorization": f"Bearer {openai_key}", "Content-Type": "application/json"}
        payload = {
            "model": model,
            "temperature": 0.25,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": "你是一位严谨的蜂类生物、蜂产品与社会性昆虫领域科研编辑，擅长提炼高水平英文论文核心并客观梳理学者研究脉络。请始终输出合法 JSON。"},
                {"role": "user", "content": prompt},
            ],
        }
        for attempt in range(3):
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=60)
                if resp.status_code == 200:
                    text = resp.json()["choices"][0]["message"]["content"].strip()
                    if text.startswith("```"):
                        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()
                    return json.loads(text)
                if resp.status_code in (429, 500, 502, 503, 504):
                    wait_sec = 5 * (attempt + 1)
                    print(f"[WARN] OpenAI API returned {resp.status_code}, retrying in {wait_sec}s...", file=sys.stderr)
                    time.sleep(wait_sec)
                    continue
                print(f"[WARN] OpenAI API returned {resp.status_code}: {resp.text[:300]}", file=sys.stderr)
                break
            except Exception as e:
                print(f"[WARN] OpenAI API error: {e}", file=sys.stderr)
                time.sleep(3)

    return None


def summarize_paper(paper: Dict[str, Any], first_prof: Dict[str, Any], corr_prof: Dict[str, Any]) -> Dict[str, Any]:
    prompt = f"""请阅读以下英文论文信息与一作/通讯作者的真实历史发表记录，输出严格符合结构的简体中文 JSON 摘要。

【论文信息】
- 英文标题：{paper['title']}
- 期刊：{paper['journal']} ({paper['journal_tier']})
- 发表日期：{paper['publication_date']}
- 收录类型：{paper['pick_label']}
- 摘要：{paper['abstract']}

【第一作者真实画像（OpenAlex）】
{json.dumps(first_prof, ensure_ascii=False)}

【通讯/末位作者真实画像（OpenAlex）】
{json.dumps(corr_prof, ensure_ascii=False)}

请返回严格 JSON，字段如下：
{{
  "title_zh": "准确、专业的中文标题",
  "one_sentence_takeaway": "一句话核心结论（40-70字，直接说清科学发现或技术突破，不要空话）",
  "key_points": [
    "研究背景与方法：简明交代研究对象、核心实验或分析手段",
    "关键实验结果：用具体发现或机制说明核心结果",
    "学术或应用价值：对蜂类生物/蜂产品/社会性昆虫领域的启发或意义"
  ],
  "author_lineage": "基于上面提供的真实历史代表作（top_works）与 h_index，简要梳理通讯作者或第一作者在该领域的研究脉络（80-140字）。如果第一作者和通讯作者为同一人，只介绍一次即可。如果两位作者的 is_established 均为 false 或历史代表作与本领域关联不明显，请如实写明其单位与方向，严禁编造不存在的论文或头衔。"
}}
"""
    res = call_llm_json(prompt)
    if res and isinstance(res, dict) and res.get("title_zh"):
        return {
            "title_zh": res.get("title_zh", paper["title"]),
            "one_sentence_takeaway": res.get("one_sentence_takeaway", ""),
            "key_points": res.get("key_points", [])[:3],
            "author_lineage": res.get("author_lineage", ""),
            "summarized_by_llm": True,
        }

    short_abs = paper["abstract"][:260] + ("..." if len(paper["abstract"]) > 260 else "")
    lineage_parts = []
    seen_names = set()
    for role, prof in (("通讯作者", corr_prof), ("第一作者", first_prof)):
        if prof.get("is_established") and prof.get("name") not in seen_names:
            seen_names.add(prof.get("name"))
            works_str = "；".join(
                f"《{w['title']}》({w['journal']}, {w['year']})"
                for w in prof.get("top_works", [])[:2]
                if w.get("title")
            )
            lineage_parts.append(
                f"{role} {prof['name']}（{prof['institution'] or '单位未详'}，h-index={prof['h_index']}，总被引 {prof['cited_by_count']}）长期深耕相关领域，代表作包括：{works_str}。"
            )
    return {
        "title_zh": paper["title"],
        "one_sentence_takeaway": "（大模型调用未返回结果，当前展示英文摘要节选）" + short_abs,
        "key_points": [
            f"发表于 {paper['journal']}（{paper['journal_tier']}），发表日期 {paper['publication_date']}。",
            "请检查 GitHub Secrets/Variables 中的大模型 API Key 与模型名配置。",
        ],
        "author_lineage": " ".join(lineage_parts) if lineage_parts else "详见 OpenAlex 作者档案。",
        "summarized_by_llm": False,
    }


def write_json_and_js(json_path: Path, js_path: Path, global_var: str, payload: Any) -> None:
    json_text = json.dumps(payload, ensure_ascii=False, indent=2)
    json_path.write_text(json_text, encoding="utf-8")
    js_path.write_text(f"window.{global_var} = {json_text};\n", encoding="utf-8")


def update_manifest(today_str: str, digest_summary: Dict[str, Any]) -> None:
    manifest_json = DATA_DIR / "manifest.json"
    manifest_js = DATA_DIR / "manifest.js"

    if manifest_json.exists():
        manifest = json.loads(manifest_json.read_text(encoding="utf-8"))
    else:
        manifest = {"updated_at": "", "dates": []}

    dates = [d for d in manifest.get("dates", []) if d.get("date") != today_str]
    dates.insert(0, digest_summary)
    dates.sort(key=lambda x: x["date"], reverse=True)
    dates = dates[:180]

    manifest = {
        "updated_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M CST"),
        "dates": dates,
    }
    write_json_and_js(manifest_json, manifest_js, "BEE_LIT_MANIFEST", manifest)


def main() -> None:
    cfg = load_config()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    registry = load_seen_registry()

    bj_now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    bj_today = bj_now.date()
    today_str = bj_today.isoformat()

    dated_json = DATA_DIR / f"{today_str}.json"
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip()
    if event_name == "schedule" and dated_json.exists():
        try:
            existing = json.loads(dated_json.read_text(encoding="utf-8"))
            if existing.get("count", 0) > 0:
                print(f"[INFO] Digest for {today_str} already exists ({existing['count']} papers). Skipping backup cron run.")
                return
        except Exception:
            pass

    min_papers = int(cfg.get("daily_min_papers", 10))
    max_papers = int(cfg.get("daily_max_papers", 15))
    fresh_window_days = int(cfg.get("fresh_window_days", 2))

    source_cache: Dict[str, Dict[str, Any]] = {}
    batch_dois: Set[str] = set()
    batch_titles: Set[str] = set()

    # Stage 1: Fresh online papers (yesterday 08:30 -> today 08:30 CST, with timezone buffer)
    print(f"[INFO] Stage 1: Fetching fresh papers online within last {fresh_window_days} days...")
    fresh_raw = fetch_fresh_candidates(bj_today, fresh_window_days, cfg, source_cache)
    fresh_raw.sort(key=lambda x: (x["score"], x["publication_date"]), reverse=True)

    selected: List[Dict[str, Any]] = []
    for c in fresh_raw:
        if len(selected) >= max_papers:
            break
        if is_seen(c["doi"], c["title"], registry, batch_dois, batch_titles):
            continue
        selected.append(c)
        batch_dois.add(c["doi"])
        batch_titles.add(normalize_title(c["title"]))

    fresh_count = len(selected)
    print(f"[INFO] Stage 1 selected {fresh_count} fresh online papers.")

    # Stage 2: If fewer than min_papers (10), backfill unseen CNS bee papers
    if len(selected) < min_papers:
        needed = min_papers - len(selected)
        print(f"[INFO] Stage 2: Backfilling {needed} unseen CNS bee papers...")
        backfill = fetch_cns_bee_backfill(needed, cfg, registry, batch_dois, batch_titles, source_cache)
        selected.extend(backfill)
        print(f"[INFO] Stage 2 added {len(backfill)} CNS bee classic papers. Total: {len(selected)}.")

    enriched_papers: List[Dict[str, Any]] = []
    for idx, p in enumerate(selected, 1):
        print(f"[INFO] ({idx}/{len(selected)}) [{p['pick_type']}] Enriching & summarizing: {p['title'][:65]}...")
        first_prof = enrich_author_profile(p.get("first_author"))
        if (
            p.get("corresponding_author")
            and p.get("first_author")
            and p["corresponding_author"].get("openalex_id") == p["first_author"].get("openalex_id")
        ):
            corr_prof = first_prof
        else:
            corr_prof = enrich_author_profile(p.get("corresponding_author"))

        summary = summarize_paper(p, first_prof, corr_prof)
        enriched_papers.append({
            "id": f"{today_str}-{idx:02d}",
            "doi": p["doi"],
            "url": p["url"],
            "title_en": p["title"],
            "title_zh": summary["title_zh"],
            "journal": p["journal"],
            "journal_tier": p["journal_tier"],
            "publication_date": p["publication_date"],
            "pick_type": p["pick_type"],
            "pick_label": p["pick_label"],
            "categories": p["categories"],
            "category_labels": [cfg["categories"][c]["label"] for c in p["categories"]],
            "one_sentence_takeaway": summary["one_sentence_takeaway"],
            "key_points": summary["key_points"],
            "author_lineage": summary["author_lineage"],
            "authors_preview": p["authors_preview"],
            "first_author": {
                "name": first_prof["name"],
                "institution": first_prof["institution"],
                "h_index": first_prof["h_index"],
                "cited_by_count": first_prof["cited_by_count"],
                "is_established": first_prof["is_established"],
            },
            "corresponding_author": {
                "name": corr_prof["name"],
                "institution": corr_prof["institution"],
                "h_index": corr_prof["h_index"],
                "cited_by_count": corr_prof["cited_by_count"],
                "is_established": corr_prof["is_established"],
            },
            "source_api": p["source_api"],
        })
        registry["dois"][p["doi"]] = today_str
        norm_t = normalize_title(p["title"])
        if norm_t:
            registry["titles"][norm_t] = today_str
        # Gentle pacing to avoid Gemini free-tier RPM spikes
        time.sleep(1.2)

    classic_count = sum(1 for p in enriched_papers if p["pick_type"] == "cns_classic")
    digest_payload = {
        "date": today_str,
        "generated_at": bj_now.strftime("%Y-%m-%d %H:%M CST"),
        "count": len(enriched_papers),
        "fresh_count": fresh_count,
        "classic_count": classic_count,
        "papers": enriched_papers,
    }

    dated_json = DATA_DIR / f"{today_str}.json"
    dated_js = DATA_DIR / f"{today_str}.js"
    write_json_and_js(dated_json, dated_js, "BEE_LIT_CURRENT_DAY", digest_payload)
    write_json_and_js(DATA_DIR / "latest.json", DATA_DIR / "latest.js", "BEE_LIT_LATEST", digest_payload)

    cns_count = sum(1 for p in enriched_papers if "CNS" in p["journal_tier"])
    update_manifest(
        today_str,
        {
            "date": today_str,
            "count": len(enriched_papers),
            "fresh_count": fresh_count,
            "classic_count": classic_count,
            "cns_count": cns_count,
            "file": f"data/{today_str}.json",
            "js_file": f"data/{today_str}.js",
        },
    )
    save_seen_registry(registry)
    print(f"[DONE] Saved {len(enriched_papers)} papers ({fresh_count} fresh + {classic_count} CNS bee classics) to {dated_json}")


if __name__ == "__main__":
    main()

