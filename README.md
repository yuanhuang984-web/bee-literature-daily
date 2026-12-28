# 🐝 蜂学与社会性昆虫 · 每日顶刊文献速览

自动追踪 **蜂类生物、蜂产品、社会性昆虫** 三个领域的最新高水平文献（严格筛选 **CNS 及子刊** 与 **JCR 1区**），自动补充**一作/通讯作者学术画像与研究脉络**，并生成本地与在线双兼容的阅读窗口。

---

## ✨ 功能特点

- **双源检索 + 严格质控**：每天自动检索 OpenAlex 与 PubMed，结合 CNS 及子刊白名单 + 昆虫学/生态学/食品科学 JCR Q1 白名单 + 期刊指标过滤，剔除低质量期刊与勘误，每天精选 **5–10 篇**。
- **作者研究脉络溯源**：通过 OpenAlex Author API 自动抓取第一作者与通讯作者的 h-index、总被引与历史高被引代表作，由大模型提炼客观的研究脉络（基于真实发表记录，不凭空编造）。
- **本地 + 在线双兼容**：
  - **本地阅读**：直接双击 `index.html` 即可在浏览器中查看（内置本地离线数据兼容，无跨域报错）。
  - **在线阅读**：托管至 GitHub Actions + GitHub Pages 后，电脑、平板、手机打开同一个网址即可每天看最新更新。
- **大模型双引擎**：支持 **Google Gemini** 或 **OpenAI**（以及所有兼容 OpenAI 接口的模型），填任意一个 API Key 即可工作。

---

## 🚀 托管到 GitHub Actions + Pages 完整步骤（5 分钟搞定）

### 第 1 步：创建 GitHub 仓库
1. 登录 [GitHub](https://github.com/)，点击右上角 `+` → **New repository**。
2. 仓库名称填 `bee-literature-daily`（或你喜欢的英文名）。
3. 可见性选择 **Public**（GitHub 免费账号开启 Pages 在线网页需要 Public；API Key 会放在加密的 Secrets 里，绝对不会泄露）。
4. 点击 **Create repository**。

### 第 2 步：上传本文件夹里的所有文件
- **方式 A（最简单，无需装 Git）**：在新建的空仓库页面点击 **uploading an existing file**，将本目录下的 `index.html`、`requirements.txt`、`README.md`、`config/`、`scripts/`、`data/`、`.github/` 上传并点击 **Commit changes**。
  > ⚠️ 注意：通过网页拖拽上传时，请确认隐藏文件夹 `.github/workflows/daily_digest.yml` 也已上传；如果网页没识别隐藏文件夹，可以在 GitHub 网页点 **Add file → Create new file**，文件名直接输入 `.github/workflows/daily_digest.yml` 并把内容粘贴进去。
- **方式 B（使用 GitHub Desktop / Git）**：将本目录推送到 `main` 分支即可。

### 第 3 步：配置大模型 API Key（二选一即可）
1. 进入仓库的 **Settings** → 左侧 **Secrets and variables** → **Actions**。
2. 点击 **New repository secret**：
   - 如果用 **Gemini**：Name 填 `GEMINI_API_KEY`，Secret 填你的 Gemini API Key（默认使用 `gemini-2.5-flash`）。
   - 如果用 **OpenAI**：Name 填 `OPENAI_API_KEY`，Secret 填你的 OpenAI API Key（默认使用 `gpt-4o-mini`）。
3. *(可选)* 如需自定义模型名或中转地址，可在 **Variables** 标签页添加 `GEMINI_MODEL`、`OPENAI_MODEL` 或 `OPENAI_BASE_URL`。

### 第 4 步：开启 GitHub Pages（获得你的专属在线阅读网址）
1. 进入仓库的 **Settings** → 左侧 **Pages**。
2. 在 **Build and deployment → Branch** 中选择 `main`，文件夹选 `/ (root)`，点击 **Save**。
3. 等待约 1 分钟刷新页面，顶部会出现你的专属阅读网址：
   `https://<你的GitHub用户名>.github.io/bee-literature-daily/`
   以后换任何电脑或手机，打开这个链接就能直接看！

### 第 5 步：立即手动测试一次
1. 点击仓库顶部的 **Actions** 标签页。
2. 在左侧选择 **Daily Bee & Social Insects Literature Digest**。
3. 点击右侧 **Run workflow** 按钮，等待约 1–2 分钟跑完（变成绿色勾 ✅），刷新你的 Pages 网址即可看到当天最新抓取的真实文献！
4. 之后无需任何人工操作，系统会在**每天北京时间早上 08:30** 自动更新。

---

## ⚙️ 自定义配置

如需增减关键词、补充你特别关注的期刊、或修改每天推荐篇数，直接编辑 [`config/journals_and_keywords.json`](config/journals_and_keywords.json) 即可（在 GitHub 网页上也能直接点铅笔图标在线修改并保存）。
