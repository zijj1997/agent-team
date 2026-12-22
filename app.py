"""Streamlit + LangChain：输入网址 → 抓取正文（可人工编辑）→ 一键抽取关键信息。

运行：
    pip install -r requirements.txt
    set LLM_API_KEY=sk-xxx
    streamlit run app.py

设计要点：
    1. 抓取与解析分离：先取正文，用户确认/删改后再解析；
    2. 解析只用文本框里的内容（用户提供的内容），不回头读网页；
    3. LangChain 负责提示词模板 + 模型调用 + JSON 解析，Streamlit 负责交互与展示。
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime

import requests
import streamlit as st
from bs4 import BeautifulSoup
from langchain_core.output_parsers import JsonOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI

# ----------------------------------------------------------------------------
# 抓取相关常量
# ----------------------------------------------------------------------------
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

BODY_SELECTORS = [
    "#articleContent",
    "div.article-content",
    "div[class*='article-content']",
    "div[class*='articleContent']",
    "div.content",
    "article",
    "#content",
]

NOISE_RE = re.compile(
    "|".join(
        [
            r"^点击展开", r"^打开汽车之家", r"^扫码", r"^相关阅读", r"^数据加载中",
            r"^发条有爱评论", r"^举报", r"^纠错", r"^收藏$", r"^分享$", r"^评论$",
            r"^点赞$", r"^作者$", r"^图片\s*\d+\s*张$", r"^看车系$", r"^询底价$",
        ]
    )
)

# ----------------------------------------------------------------------------
# 抽取 Schema（可被侧栏覆盖，仅作默认值）
# ----------------------------------------------------------------------------
DEFAULT_SCHEMA = {
    "车型名称": "例：全新比亚迪秦PLUS DM-i",
    "品牌车系": "例：比亚迪 / 秦PLUS",
    "上市时间": "YYYY-MM-DD，未知填 null",
    "价格": {
        "官方指导价区间": "例：7.99-10.09 万元",
        "限时或权益价": "例：7.69-9.79 万元",
        "在售车型数": 3,
    },
    "车身尺寸": {
        "长_mm": 4840,
        "宽_mm": 1900,
        "高_mm": 1498,
        "轴距_mm": 2800,
        "相比上代变化": "例：车长+60mm、轴距+82mm",
    },
    "动力与续航": {
        "动力形式": "例：1.5L 插电式混合动力",
        "发动机功率_kW": 74,
        "电机功率_kW": 120,
        "电池容量_kWh": [16.2, 24.3],
        "纯电续航_CLTC_km": [140, 220],
        "综合续航_km": 2290,
        "补能与油箱": "例：30%-80% 最快 23 分钟，油箱 65L",
    },
    "智能座舱": "例：DiLink 150，8.8 英寸仪表 + 10.1/12.8 英寸中控",
    "辅助驾驶": "例：可选装天神之眼B，支持 CNOA/HNOA/全场景泊车",
    "设计与配置亮点": ["按原文归纳，3-6 条"],
    "空间数据": {"储物空间_处": 0, "后备箱容积_L": 0},
    "竞品车型": ["按原文列出的竞品"],
    "一句话总结": "不超过 60 字的结论",
    "原文缺失或存疑": ["原文没有写、但该级别车型通常关注的信息"],
}

SYSTEM_PROMPT = (
    "你是汽车资讯结构化抽取引擎。只依据用户给出的一段内容抽取信息，内容中没有的必须填 null 或空数组，"
    "严禁编造、严禁引入外部知识或常识补全。数字用数值类型，不要带单位。"
    "只输出一个 JSON 对象，不要输出解释、Markdown 代码块或多余文字。"
)

HUMAN_PROMPT = """原文标题：{title}
原文链接：{url}
补充要求：{requirement}

请严格按照下面的 Schema 抽取关键信息（保持字段名与层级完全一致；示例值只是格式说明，不是答案；未知填 null，列表无内容填空数组）：

{schema}

以下是本次唯一可信的信息来源（可能经过用户编辑，以它为准；不要臆测网页上的其他内容）：
<<<
{content}
>>>"""


# ----------------------------------------------------------------------------
# 抓取与正文抽取
# ----------------------------------------------------------------------------
def fetch_html(url: str, timeout: int = 20) -> str:
    resp = requests.get(url, headers=HEADERS, timeout=timeout)
    resp.raise_for_status()
    if not resp.encoding or resp.encoding.lower() in ("iso-8859-1", "ascii"):
        resp.encoding = resp.apparent_encoding or "utf-8"
    return resp.text


def extract_meta(soup: BeautifulSoup, raw_html: str) -> dict:
    title = ""
    og = soup.find("meta", attrs={"property": "og:title"})
    if og and og.get("content"):
        title = og["content"]
    if not title and soup.h1:
        title = soup.h1.get_text(strip=True)
    if not title and soup.title:
        title = soup.title.get_text(strip=True)
    title = re.sub(r"^【[^】]*】", "", title or "").strip()
    title = re.sub(r"[_\-|]\s*汽车之家.*$", "", title).strip()

    published = ""
    meta_pub = soup.find("meta", attrs={"property": "article:published_time"})
    if meta_pub and meta_pub.get("content"):
        published = meta_pub["content"]
    if not published:
        m = re.search(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})日?\s*(\d{1,2}):(\d{2})", raw_html)
        if m:
            y, mo, d, h, mi = m.groups()
            published = f"{y}-{int(mo):02d}-{int(d):02d} {int(h):02d}:{mi}"
    return {"title": title, "published": published}


def pick_body(soup: BeautifulSoup):
    best, best_len = None, 0
    for selector in BODY_SELECTORS:
        try:
            nodes = soup.select(selector)
        except Exception:
            continue
        for node in nodes:
            length = len(node.get_text("", strip=True))
            if length > best_len:
                best, best_len = node, length
    if best is not None and best_len >= 200:
        return best

    # 回退：<p> 文本最集中的父节点
    counter: dict[int, int] = {}
    for p in soup.find_all("p"):
        if p.parent is None:
            continue
        counter[id(p.parent)] = counter.get(id(p.parent), 0) + len(p.get_text(strip=True))
    if counter:
        target = max(counter, key=counter.get)
        for p in soup.find_all("p"):
            if p.parent is not None and id(p.parent) == target:
                return p.parent
    return soup.body or soup


def extract_body(soup: BeautifulSoup, max_chars: int) -> str:
    body = pick_body(soup)
    for tag in body.find_all(
        ["script", "style", "noscript", "iframe", "img", "figure", "video", "aside", "nav"]
    ):
        tag.decompose()
    for tag in body.find_all(attrs={"class": re.compile(r"ad|advert|share|related|comment", re.I)}):
        tag.decompose()

    lines = []
    for raw in body.get_text("\n", strip=True).splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        if line and not NOISE_RE.search(line):
            lines.append(line)
    text = "\n".join(lines)
    if len(text) > max_chars:
        cut = text[:max_chars]
        for sep in ("。", "！", "？", "\n"):
            idx = cut.rfind(sep)
            if idx > max_chars * 0.6:
                text = cut[: idx + 1]
                break
        else:
            text = cut
    return text


# ----------------------------------------------------------------------------
# LangChain 链
# ----------------------------------------------------------------------------
@st.cache_resource(show_spinner=False)
def get_chain(api_key: str, base_url: str, model: str, temperature: float):
    llm = ChatOpenAI(
        model=model,
        api_key=api_key,
        base_url=base_url or None,
        temperature=temperature,
        timeout=120,
        max_retries=2,
    )
    prompt = ChatPromptTemplate.from_messages(
        [("system", SYSTEM_PROMPT), ("human", HUMAN_PROMPT)]
    )
    return prompt | llm | JsonOutputParser()


def parse_schema(text: str) -> dict:
    try:
        schema = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Schema 不是合法 JSON：{exc}") from exc
    if not isinstance(schema, dict):
        raise ValueError("Schema 顶层必须是 JSON 对象")
    return schema


# ----------------------------------------------------------------------------
# 结果渲染
# ----------------------------------------------------------------------------
def flatten_rows(obj, prefix: str = ""):
    rows = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            rows.extend(flatten_rows(value, f"{prefix} / {key}" if prefix else str(key)))
    elif isinstance(obj, list):
        if not obj:
            rows.append({"字段": prefix, "内容": "（无）"})
        elif all(not isinstance(item, (dict, list)) for item in obj):
            rows.append({"字段": prefix, "内容": "、".join(str(item) for item in obj)})
        else:
            for index, item in enumerate(obj, 1):
                rows.extend(flatten_rows(item, f"{prefix}[{index}]"))
    else:
        shown = "未提及" if obj in (None, "") else str(obj)
        rows.append({"字段": prefix, "内容": shown})
    return rows


def to_markdown(data: dict, meta: dict, url: str) -> str:
    lines = [f"# {data.get('车型名称') or meta.get('title') or '解析结果'}", ""]
    lines.append(f"- 原文标题：{meta.get('title') or '未知'}")
    lines.append(f"- 发布时间：{meta.get('published') or '未知'}")
    lines.append(f"- 来源链接：{url or '未提供'}")
    lines.append(f"- 解析时间：{datetime.now():%Y-%m-%d %H:%M:%S}")
    lines.append("")
    for key, value in data.items():
        if key == "车型名称":
            continue
        lines.append(f"## {key}")
        if isinstance(value, dict):
            for sub_key, sub_value in value.items():
                lines.append(f"- {sub_key}：{fmt_value(sub_value)}")
        elif isinstance(value, list):
            if not value:
                lines.append("- 未提及")
            for item in value:
                if isinstance(item, dict):
                    lines.append("- " + "；".join(f"{k}：{fmt_value(v)}" for k, v in item.items()))
                else:
                    lines.append(f"- {fmt_value(item)}")
        else:
            lines.append(f"- {fmt_value(value)}")
        lines.append("")
    return "\n".join(lines)


def fmt_value(value) -> str:
    if value is None or value == "" or value == [] or value == {}:
        return "未提及"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


# ----------------------------------------------------------------------------
# 页面
# ----------------------------------------------------------------------------
st.set_page_config(page_title="网页关键信息抽取", page_icon="🔎", layout="wide")

for key, default in (
    ("content", ""),
    ("url", ""),
    ("meta", {}),
    ("source_url", ""),
    ("result", None),
    ("result_meta", {}),
):
    if key not in st.session_state:
        st.session_state[key] = default

st.title("🔎 网页关键信息抽取")
st.caption("输入网址 → 抓取正文（可编辑）→ 一键解析 → 结构化结果。解析只使用文本框中的内容。")

with st.sidebar:
    st.header("模型设置")
    api_key = st.text_input("API Key", type="password", value=os.getenv("LLM_API_KEY", ""))
    base_url = st.text_input("Base URL", value=os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1"))
    model = st.text_input("模型", value=os.getenv("LLM_MODEL", "deepseek-chat"))
    temperature = st.slider("温度", 0.0, 1.0, 0.0, 0.1)

    st.divider()
    st.header("抓取设置")
    timeout = st.number_input("请求超时（秒）", 5, 60, 20, 1)
    max_chars = st.number_input("正文上限（字）", 2000, 30000, 12000, 1000)

    st.divider()
    st.header("抽取字段")
    with st.expander("自定义 Schema（JSON）", expanded=False):
        schema_text = st.text_area(
            "schema",
            value=json.dumps(DEFAULT_SCHEMA, ensure_ascii=False, indent=2),
            height=280,
            label_visibility="collapsed",
        )
    st.caption("字段可增删；解析结果会严格按此结构返回。")

    st.divider()
    if st.button("清空本次结果", use_container_width=True):
        st.session_state.content = ""
        st.session_state.url = ""
        st.session_state.meta = {}
        st.session_state.source_url = ""
        st.session_state.result = None
        st.rerun()

url = st.text_input(
    "网址链接",
    key="url",
    placeholder="https://www.autohome.com.cn/news/202610/1317999.html",
)
st.caption("示例：https://www.autohome.com.cn/news/202610/1317999.html")

if st.button("① 抓取正文", use_container_width=False):
    if not re.match(r"^https?://", url.strip()):
        st.error("请输入以 http:// 或 https:// 开头的网址")
    else:
        with st.spinner("正在抓取并抽取正文…"):
            try:
                html = fetch_html(url.strip(), timeout=int(timeout))
                soup = BeautifulSoup(html, "lxml")
                meta = extract_meta(soup, html)
                body = extract_body(soup, int(max_chars))
                if len(re.findall(r"[\u4e00-\u9fff]", body)) < 80:
                    st.error("正文抽取过短，页面可能改版、被反爬拦截，或需要 App 打开。可直接在下框粘贴正文。")
                else:
                    st.session_state.content = body
                    st.session_state.meta = meta
                    st.session_state.source_url = url.strip()
                    st.session_state.result = None
                    st.success(f"已抓取正文 {len(body)} 字，可在下方核对或删改后解析。")
            except Exception as exc:  # noqa: BLE001
                st.error(f"抓取失败：{exc}\n可在下方空白框中直接粘贴正文后解析。")

meta = st.session_state.meta
if meta:
    st.markdown(
        f"**{meta.get('title') or '未识别标题'}**　·　发布时间 {meta.get('published') or '未识别'}"
    )

content = st.text_area(
    "页面正文（可直接编辑，解析只使用这里的内容）",
    key="content",
    height=320,
    placeholder="抓取失败或需要手工整理时，可直接把正文粘贴到这里。",
)
st.caption(f"当前正文 {len(content)} 字")

requirement = st.text_input(
    "补充抽取要求（可选）",
    placeholder="例如：重点提取价格、动力参数与智驾配置，忽略外观颜色描述",
)

if st.button("② 一键解析", type="primary", disabled=not content.strip()):
    if not api_key:
        st.error("请先在左侧填写 API Key")
    else:
        try:
            schema = parse_schema(schema_text)
        except ValueError as exc:
            st.error(str(exc))
        else:
            with st.spinner("正在调用大模型抽取关键信息…"):
                try:
                    chain = get_chain(api_key, base_url, model, float(temperature))
                    result = chain.invoke(
                        {
                            "title": meta.get("title", ""),
                            "url": st.session_state.source_url or url,
                            "requirement": requirement.strip() or "无",
                            "schema": json.dumps(schema, ensure_ascii=False, indent=2),
                            "content": content,
                        }
                    )
                    if not isinstance(result, dict):
                        raise ValueError("模型返回的不是 JSON 对象")
                    st.session_state.result = result
                    st.session_state.result_meta = {
                        "title": meta.get("title", ""),
                        "published": meta.get("published", ""),
                        "url": st.session_state.source_url or url,
                        "chars": len(content),
                    }
                except Exception as exc:  # noqa: BLE001
                    st.error(f"解析失败：{exc}")

result = st.session_state.result
if result:
    st.divider()
    st.subheader(result.get("车型名称") or "解析结果")
    if result.get("一句话总结"):
        st.success(result["一句话总结"])

    tab_info, tab_table, tab_json = st.tabs(["关键信息", "字段表", "原始 JSON"])
    with tab_info:
        st.markdown(to_markdown(result, st.session_state.result_meta, st.session_state.result_meta.get("url", "")))
    with tab_table:
        st.dataframe(flatten_rows(result), use_container_width=True, hide_index=True)
    with tab_json:
        st.json(result)

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    col_json, col_md = st.columns(2)
    col_json.download_button(
        "下载 JSON",
        data=json.dumps(
            {"meta": st.session_state.result_meta, "data": result}, ensure_ascii=False, indent=2
        ),
        file_name=f"extract-{stamp}.json",
        mime="application/json",
        use_container_width=True,
    )
    col_md.download_button(
        "下载 Markdown",
        data=to_markdown(result, st.session_state.result_meta, st.session_state.result_meta.get("url", "")),
        file_name=f"extract-{stamp}.md",
        mime="text/markdown",
        use_container_width=True,
    )
    st.caption(f"解析基于用户内容 {st.session_state.result_meta.get('chars', 0)} 字，非网页原始全文。")
