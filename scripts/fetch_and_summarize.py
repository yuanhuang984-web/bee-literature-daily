#!/usr/bin/env python3
"""
Daily Literature Pipeline for Bee Biology, Bee Products, and Social Insects.
- Stage 1 (Fresh Online): Broad bee + bee products + social insects papers published online recently
  (fresh_window_days=4 to cover yesterday 08:30 -> today 08:30 CST + database indexing delay),
  filtered for CNS & sub-journals + JCR Q1 journals, strictly deduplicated against seen_dois.json.
- Stage 2 (CNS Deep-Dive Mode): If NO fresh papers were published/indexed today (fresh_count == 0),
  automatically selects 2 unseen papers from CNS & flagship sub-journals (queried directly via OpenAlex ISSN filter)
  and generates an in-depth 5-part breakdown:
    1) Background & Scientific Question
    2) Research Approach & Methodology
    3) Key Results & Conclusions
    4) Scientific Significance
    5) CNS Conception & Storytelling Breakdown
  plus verified first/corresponding author research lineage.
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

USER_AGENT = "BeeLitDaily/1.3 (https://github.com/; mailto:research-digest@example.com)"
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": USER_AGENT})


def load_config() -> Dict[str, Any]:
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_seen_registry() -> Dict[str, Any]:
    if not ARCHIVE_INDEX_PATH.exists():
        return {"dois": {}, "titles": {}}
    raw = json.loads(ARCHIVE_INDEX_PATH.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "dois" in raw and isinstance(raw["dois"], dict):
        raw.setdefault("titles", {})
        return raw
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
    req_params = dict(params or {})
    if url.startswith(OPENALEX_BASE):
        oa_key = os.environ.get("OPENALEX_API_KEY", "").strip()
        if oa_key and "api_key" not in req_params:
            req_params["api_key"] = oa_key
    for attempt in range(retries):
        try:
            resp = SESSION.get(url, params=req_params, timeout=30)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 ** attempt)
                continue
            print(f"[WARN] GET {url} returned {resp.status_code}: {resp.text[:200]}", file=sys.stderr)
            return None
        except requests.RequestException as e:
            print(f"[WARN] GET {url} error: {e}", file=sys.stderr)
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
    if citedness >= cfg.get("min_journal_2yr_citedness", 3.0) and h_index >= cfg.get("min_journal_h_index", 40):
        return "JCR 1区 (指标达标)", 24

    return None, 0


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
    time.sleep(0.1)
    return metrics


def match_categories(title: str, abstract: str, cfg: Dict[str, Any]) -> List[str]:
    text = f"{title} {abstract}".lower()
    matched = []
    for cat_key, cat_info in cfg["categories"].items():
        for kw in cat_info["match_keywords"]:
            if re.search(r"\b" + re.escape(kw.lower()) + r"\b", text):
                matched.append(cat_key)
                break
    return matched


def is_domain_relevant(title: str, abstract: str, cfg: Dict[str, Any]) -> bool:
    text = f"{title} {abstract}".lower()
    return any(
        re.search(r"\b" + re.escape(kw.lower()) + r"\b", text)
        for kw in cfg.get("cns_required_keywords", [])
    )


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
    if len(abstract) < 100:
        return None

    if cns_only and not is_domain_relevant(title, abstract, cfg):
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
        "pick_label": "🆕 今日最新上线" if pick_type == "fresh" else "🏛️ CNS 顶刊深度精读",
    }


def fetch_fresh_candidates(
    bj_today: dt.date,
    fresh_window_days: int,
    cfg: Dict[str, Any],
    source_cache: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    min_pub_date = bj_today - dt.timedelta(days=fresh_window_days)
    from_date_str = min_pub_date.isoformat()
    candidates: Dict[str, Dict[str, Any]] = {}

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

    # PubMed supplement (strictly enforcing OpenAlex publication_date >= min_pub_date)
    extra_dois: List[str] = []
    mindate = from_date_str.replace("-", "/")
    maxdate = bj_today.strftime("%Y/%m/%d")

    for cat_info in cfg["categories"].values():
        params = {
            "db": "pubmed",
            "term": cat_info["pubmed_query"],
            "datetype": "edat",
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
        cand = build_candidate_from_openalex(
            w, cfg, source_cache, min_pub_date=min_pub_date,
            pick_type="fresh", source_api="PubMed+OpenAlex", cns_only=False,
        )
        if cand:
            candidates[cand["doi"]] = cand
        time.sleep(0.12)

    return list(candidates.values())


def fetch_cns_deep_dive_papers(
    needed: int,
    cfg: Dict[str, Any],
    registry: Dict[str, Any],
    batch_dois: Set[str],
    batch_titles: Set[str],
    source_cache: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Directly filters OpenAlex by verified CNS & flagship sub-journal Source IDs
    (Nature, Science, Cell, Nature Communications, Science Advances, Current Biology)
    one journal at a time so queries are fast, clean, and NEVER return 0.
    """
    if needed <= 0:
        return []

    collected: List[Dict[str, Any]] = []
    source_ids = cfg.get("cns_source_ids") or [
        "S137773608", "S3880285", "S110447773", "S64187185", "S2737427234", "S128425624"
    ]
    queries = cfg.get("cns_deep_dive_queries") or ["honey bee", "bumblebee", "social insect"]

    # Rotate journal order by day of year so different CNS journals get featured across days
    day_offset = dt.date.today().timetuple().tm_yday % len(source_ids)
    rotated_sources = source_ids[day_offset:] + source_ids[:day_offset]

    search_plans = [
        ("from_publication_date:2018-01-01", "cited_by_count:desc"),
        ("from_publication_date:2022-01-01", "publication_date:desc"),
        ("", "cited_by_count:desc"),
    ]

    for date_clause, sort_mode in search_plans:
        if len(collected) >= needed:
            break
        for sid in rotated_sources:
            if len(collected) >= needed:
                break
            for query in queries:
                if len(collected) >= needed:
                    break
                filter_parts = [f"primary_location.source.id:{sid}", "type:article|review", "has_abstract:true"]
                if date_clause:
                    filter_parts.append(date_clause)
                params = {
                    "search": query,
                    "filter": ",".join(filter_parts),
                    "sort": sort_mode,
                    "per-page": 20,
                    "page": 1,
                }
                data = safe_get_json(f"{OPENALEX_BASE}/works", params=params)
                if not data or not data.get("results"):
                    continue
                for w in data["results"]:
                    if len(collected) >= needed:
                        break
                    cand = build_candidate_from_openalex(
                        w, cfg, source_cache, min_pub_date=None,
                        pick_type="cns_deep_dive", source_api="OpenAlex-CNS", cns_only=True,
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
                "temperature": 0.3,
                "responseMimeType": "application/json",
            },
        }
        for attempt in range(3):
            try:
                resp = requests.post(url, json=payload, timeout=90)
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
            "temperature": 0.3,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": "你是一位资深的蜂类生物、蜂产品与社会性昆虫领域顶刊编辑与审稿人，擅长精炼文献核心、客观梳理学者脉络，以及深度拆解 CNS 顶刊的选题构思与讲故事逻辑。请始终输出合法 JSON。"},
                {"role": "user", "content": prompt},
            ],
        }
        for attempt in range(3):
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=90)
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


def summarize_fresh_paper(paper: Dict[str, Any], first_prof: Dict[str, Any], corr_prof: Dict[str, Any]) -> Dict[str, Any]:
    prompt = f"""请阅读以下最新发表的英文论文信息与一作/通讯作者的真实历史发表记录，输出严格符合结构的简体中文 JSON 速览。

【论文信息】
- 英文标题：{paper['title']}
- 期刊：{paper['journal']} ({paper['journal_tier']})
- 发表日期：{paper['publication_date']}
- 摘要：{paper['abstract']}

【第一作者真实画像（OpenAlex）】
{json.dumps(first_prof, ensure_ascii=False)}

【通讯/末位作者真实画像（OpenAlex）】
{json.dumps(corr_prof, ensure_ascii=False)}

请返回严格 JSON：
{{
  "title_zh": "准确、专业的中文标题",
  "one_sentence_takeaway": "一句话核心结论（40-70字，直接说清科学发现或技术突破）",
  "key_points": [
    "研究背景与方法：简明交代研究对象、核心实验或分析手段",
    "关键实验结果：用具体发现或机制说明核心结果",
    "学术或应用价值：对蜂类生物/蜂产品/社会性昆虫领域的启发或意义"
  ],
  "author_lineage": "基于真实历史代表作（top_works）与 h_index 梳理通讯作者或第一作者的研究脉络（80-140字）。若一作与通讯为同一人只介绍一次；严禁编造不存在的论文。"
}}
"""
    res = call_llm_json(prompt)
    if res and isinstance(res, dict) and res.get("title_zh"):
        return {
            "title_zh": res.get("title_zh", paper["title"]),
            "one_sentence_takeaway": res.get("one_sentence_takeaway", ""),
            "key_points": res.get("key_points", [])[:3],
            "author_lineage": res.get("author_lineage", ""),
            "deep_dive": None,
        }

    return _fallback_summary(paper, first_prof, corr_prof, is_deep_dive=False)


def summarize_cns_deep_dive(paper: Dict[str, Any], first_prof: Dict[str, Any], corr_prof: Dict[str, Any]) -> Dict[str, Any]:
    prompt = f"""你是一位经验丰富的 Nature/Science/Cell 领域审稿人与科研导师。今天没有新发表的蜂学文献，因此请对这篇发表在 {paper['journal']} 的高水平论文进行【深度精读与顶刊讲故事拆解】，帮助科研人员深入理解并学习顶刊写作构思。

【论文信息】
- 英文标题：{paper['title']}
- 期刊：{paper['journal']}
- 发表日期：{paper['publication_date']}（总被引：{paper.get('cited_by_count', 0)}）
- 摘要：{paper['abstract']}

【第一作者真实画像（OpenAlex）】
{json.dumps(first_prof, ensure_ascii=False)}

【通讯/末位作者真实画像（OpenAlex）】
{json.dumps(corr_prof, ensure_ascii=False)}

请基于摘要与科学逻辑进行严谨、有深度的中文解读（严禁编造摘要未提及的具体实验数字），返回严格 JSON：
{{
  "title_zh": "准确、有学术张力的中文标题",
  "one_sentence_takeaway": "一句话高度凝练这篇文章最核心的突破（50-80字）",
  "deep_dive": {{
    "background_and_question": "1. 背景与科学问题的提出（150-220字）：交代领域长期悬而未决的痛点或知识空白，以及本文是如何精准切入并提出核心科学问题的。",
    "approach_and_methods": "2. 研究思路与方法（150-220字）：拆解作者的整体研究设计逻辑、模式物种/样本选择与关键技术手段，说明为什么这套方法能回答上述科学问题。",
    "results_and_conclusions": "3. 重要结果与核心结论（150-240字）：按逻辑层次提炼本文获得的关键发现、机制揭示与最终核心结论。",
    "significance": "4. 研究的意义与启示（120-180字）：评价该研究对蜂类生物/蜂产品/社会性昆虫乃至更广泛生态/进化/生命科学领域的理论突破或应用价值。",
    "storytelling_breakdown": "5. 顶刊如何构思与讲故事（180-260字）：从顶刊编辑和审稿人视角，拆解这篇文章的『讲故事』技巧——例如：如何用大问题包装具体蜂类现象、如何制造认知反差或悬念、如何层层递进组织证据链、以及对我们自己构思高水平论文的可借鉴之处。"
  }},
  "author_lineage": "基于上面提供的真实历史代表作（top_works）与 h_index，梳理通讯作者或第一作者在该领域的深耕脉络（100-150字）。若一作与通讯为同一人只介绍一次；严禁编造不存在的论文。"
}}
"""
    res = call_llm_json(prompt)
    if res and isinstance(res, dict) and res.get("title_zh") and isinstance(res.get("deep_dive"), dict):
        dd = res["deep_dive"]
        return {
            "title_zh": res.get("title_zh", paper["title"]),
            "one_sentence_takeaway": res.get("one_sentence_takeaway", ""),
            "key_points": [],
            "author_lineage": res.get("author_lineage", ""),
            "deep_dive": {
                "background_and_question": dd.get("background_and_question", ""),
                "approach_and_methods": dd.get("approach_and_methods", ""),
                "results_and_conclusions": dd.get("results_and_conclusions", ""),
                "significance": dd.get("significance", ""),
                "storytelling_breakdown": dd.get("storytelling_breakdown", ""),
            },
        }

    return _fallback_summary(paper, first_prof, corr_prof, is_deep_dive=True)


def _fallback_summary(
    paper: Dict[str, Any],
    first_prof: Dict[str, Any],
    corr_prof: Dict[str, Any],
    is_deep_dive: bool,
) -> Dict[str, Any]:
    short_abs = paper["abstract"][:320] + ("..." if len(paper["abstract"]) > 320 else "")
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
                f"{role} {prof['name']}（{prof['institution'] or '单位未详'}，h-index={prof['h_index']}，总被引 {prof['cited_by_count']}）代表作：{works_str}。"
            )
    return {
        "title_zh": paper["title"],
        "one_sentence_takeaway": "（大模型调用未返回结果，当前展示英文摘要）" + short_abs,
        "key_points": [f"发表于 {paper['journal']}（{paper['publication_date']}）。"],
        "author_lineage": " ".join(lineage_parts) if lineage_parts else "详见 OpenAlex 作者档案。",
        "deep_dive": None if not is_deep_dive else {
            "background_and_question": short_abs,
            "approach_and_methods": "请检查大模型 API Key/配额后重新运行以生成完整五维精读。",
            "results_and_conclusions": "",
            "significance": "",
            "storytelling_breakdown": "",
        },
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

    max_papers = int(cfg.get("daily_max_papers", 15))
    fresh_window_days = int(cfg.get("fresh_window_days", 4))
    cns_deep_dive_count = int(cfg.get("cns_deep_dive_count", 2))

    source_cache: Dict[str, Dict[str, Any]] = {}
    batch_dois: Set[str] = set()
    batch_titles: Set[str] = set()

    # Stage 1: Fresh online papers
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

    # Stage 2: If 0 fresh papers today, switch to CNS Deep-Dive Mode (2 unseen CNS papers)
    mode = "daily_fresh"
    if fresh_count == 0:
        mode = "cns_deep_dive"
        print(f"[INFO] Stage 2: No fresh papers today. Selecting {cns_deep_dive_count} unseen CNS papers for deep-dive analysis...")
        selected = fetch_cns_deep_dive_papers(
            cns_deep_dive_count, cfg, registry, batch_dois, batch_titles, source_cache
        )
        print(f"[INFO] Stage 2 selected {len(selected)} CNS deep-dive papers.")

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

        if p["pick_type"] == "cns_deep_dive":
            summary = summarize_cns_deep_dive(p, first_prof, corr_prof)
        else:
            summary = summarize_fresh_paper(p, first_prof, corr_prof)

        enriched_papers.append({
            "id": f"{today_str}-{idx:02d}",
            "doi": p["doi"],
            "url": p["url"],
            "title_en": p["title"],
            "title_zh": summary["title_zh"],
            "journal": p["journal"],
            "journal_tier": p["journal_tier"],
            "publication_date": p["publication_date"],
            "cited_by_count": p.get("cited_by_count", 0),
            "pick_type": p["pick_type"],
            "pick_label": p["pick_label"],
            "categories": p["categories"],
            "category_labels": [cfg["categories"][c]["label"] for c in p["categories"]],
            "one_sentence_takeaway": summary["one_sentence_takeaway"],
            "key_points": summary["key_points"],
            "deep_dive": summary["deep_dive"],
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
        time.sleep(1.5)

    deep_dive_count = sum(1 for p in enriched_papers if p["pick_type"] == "cns_deep_dive")
    digest_payload = {
        "date": today_str,
        "mode": mode,
        "generated_at": bj_now.strftime("%Y-%m-%d %H:%M CST"),
        "count": len(enriched_papers),
        "fresh_count": fresh_count,
        "deep_dive_count": deep_dive_count,
        "papers": enriched_papers,
    }

    dated_js = DATA_DIR / f"{today_str}.js"
    write_json_and_js(dated_json, dated_js, "BEE_LIT_CURRENT_DAY", digest_payload)
    write_json_and_js(DATA_DIR / "latest.json", DATA_DIR / "latest.js", "BEE_LIT_LATEST", digest_payload)

    cns_count = sum(1 for p in enriched_papers if "CNS" in p["journal_tier"])
    update_manifest(
        today_str,
        {
            "date": today_str,
            "mode": mode,
            "count": len(enriched_papers),
            "fresh_count": fresh_count,
            "deep_dive_count": deep_dive_count,
            "cns_count": cns_count,
            "file": f"data/{today_str}.json",
            "js_file": f"data/{today_str}.js",
        },
    )
    save_seen_registry(registry)
    print(f"[DONE] Mode={mode}. Saved {len(enriched_papers)} papers to {dated_json}")


if __name__ == "__main__":
    main()


